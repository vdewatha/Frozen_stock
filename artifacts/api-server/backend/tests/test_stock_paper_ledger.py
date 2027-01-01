import json
import tempfile
import unittest
from contextlib import ExitStack
from unittest.mock import patch
from datetime import datetime, timezone, timedelta
from decimal import Decimal
from pathlib import Path

import httpx
from fastapi import FastAPI
from fastapi.testclient import TestClient
from pydantic import SecretStr
from sqlalchemy import create_engine
from sqlalchemy.orm import Session

import app.models  # register all tables
from app.api.stock_paper import router
from app.core.config import Settings, settings
from app.core.security import AuthenticationMiddleware, required_role
from app.db.base import Base
from app.db.session import get_db
from app.models import RiskRule, StockPaperRecoveryState
from app.models import StockLearningCycle, StockPaperRunApproval, StockPaperTrial
from app.models.stock_paper import (
    StockPaperAccount,
    StockPaperBrokerActivity,
    StockPaperEquitySnapshot,
    StockPaperFill,
    StockPaperLedgerEvent,
    StockPaperOrder,
    StockPaperPosition,
)
from app.services.stock_paper_ledger import (
    AlpacaPaperClient,
    StockPaperError,
    StockPaperUnavailable,
    _approval_digest,
    TradierPaperClient,
    dispatch_reserved_order,
    create_stock_paper_signal,
    initialize_stock_paper_account,
    reconcile_stock_paper_account,
    reserve_stock_paper_order,
    stock_paper_status,
)
from app.services.stock_learning_cycle import ONE_SESSION_SYMBOLS
from app.services.stock_recovery import (
    _accounting_review_digest,
    acknowledge_stock_paper_accounting_review,
    attempt_automatic_stock_recovery,
    enter_stock_recovery,
    recovery_evidence,
    run_stock_watchdog,
    resume_stock_paper_after_revalidation,
)

RECOVERY_TEST_NOW = datetime(2026, 1, 2, 15, 0, tzinfo=timezone.utc)


def session_window_around(now):
    """A regular-session window that always contains ``now``, whatever the wall-clock hour.

    The earlier ``(now.replace(hour=0), now.replace(hour=23))`` closed the session
    at 23:00 UTC, so every reservation in the last hour of the UTC day was refused
    as "outside the regular market session" (the Backend tests check failed that
    way on three branches at 22:58 UTC on 2026-11-06).
    """
    return now - timedelta(hours=1), now + timedelta(hours=1)


class DeterministicRecoveryClock:
    def __init__(self, start: datetime):
        self.current = start

    def __call__(self) -> datetime:
        value = self.current
        self.current += timedelta(microseconds=1)
        return value


class FakeAlpaca:
    def __init__(self, positions=None, orders=None, activities=None, account=None, lookup_rows=None):
        self.position_rows = positions or []
        self.order_rows = orders or []
        self.activity_rows = activities or []
        self.account_row = account
        self.lookup_rows = lookup_rows or {}
        self.calls = 0
        self.lookups = 0
        self.orders_after = []
        self.fills_after = []
        self.cancelled_order_ids = []
        self.cancel_error = None

    def account(self):
        return self.account_row or {"id": "paper-account", "currency": "USD", "status": "ACTIVE",
                "cash": "1000.00000000", "buying_power": "2000.00000000",
                "equity": "1000.00000000", "last_equity": "999.00000000",
                "updated_at": "2026-01-01T15:00:00Z"}

    def positions(self):
        return self.position_rows

    def orders(self, after=None):
        self.orders_after.append(after)
        return self.order_rows

    def fills(self, after=None):
        self.fills_after.append(after)
        return self.activity_rows

    def submit_order(self, payload):
        self.calls += 1
        raise TimeoutError("network lost")

    def order_by_client_id(self, client_order_id):
        self.lookups += 1
        return self.lookup_rows.get(client_order_id)

    def cancel_order(self, broker_order_id):
        if self.cancel_error:
            raise self.cancel_error
        self.cancelled_order_ids.append(broker_order_id)


class StockPaperLedgerTests(unittest.TestCase):
    def setUp(self):
        self.active_broker_patch = patch.object(
            settings,
            "active_paper_broker",
            "alpaca_paper",
        )
        self.active_broker_patch.start()
        self.account_binding_patch = patch.object(settings, "paper_broker_account_id", "")
        self.account_binding_patch.start()
        self.tmp = tempfile.TemporaryDirectory()
        self.engine = create_engine("sqlite:///" + str(Path(self.tmp.name) / "ledger.sqlite"))
        Base.metadata.create_all(self.engine)

    def tearDown(self):
        self.engine.dispose()
        self.tmp.cleanup()
        self.account_binding_patch.stop()
        self.active_broker_patch.stop()

    @staticmethod
    def account_payload(*, cash="1000", equity="1000", last_equity="999"):
        return {"id": "paper-account", "currency": "USD", "status": "ACTIVE",
                "cash": cash, "buying_power": "2000", "equity": equity, "last_equity": last_equity,
                "updated_at": "2026-01-01T15:00:00Z"}

    def reserve_context(self, now):
        return patch("app.services.stock_paper_ledger.session_bounds", return_value=session_window_around(now)), \
            patch("app.services.stock_paper_ledger.feed_status", return_value={"status": "ready"}), \
            patch("app.services.stock_paper_ledger._validate_reference_price")

    def add_approved_signal(self, db, strategy, symbol, suffix, now):
        from app.models import StrategySignal, StockPaperStrategyEvidence
        if not db.query(StockPaperStrategyEvidence).filter_by(strategy_id=strategy.id).one_or_none():
            db.add(StockPaperStrategyEvidence(strategy_id=strategy.id, evidence_id=f"evidence-{strategy.id}",
                status="approved", verified_drawdown=Decimal("0.01"), consecutive_losses=0, observed_at=now,
                expires_at=now + timedelta(days=1), provenance={"kind": "forward_evidence"}))
        signal = StrategySignal(strategy_id=strategy.id, symbol=symbol, signal_time=now, action="BUY",
            probability_up=Decimal("0.8"), probability_down=Decimal("0.2"), confidence=Decimal("0.8"), features={"test": suffix})
        db.add(signal)
        db.flush()
        return signal

    def add_approved_one_session_trial(self, db, now, suffix, *, limits=None):
        from app.models import Strategy

        limits = limits or {
            "max_order_notional": "100",
            "max_symbol_notional": "100",
            "max_aggregate_notional": "100",
            "currency": "USD",
        }
        cycle = StockLearningCycle(
            cycle_id=f"cycle-{suffix}",
            request_sha256=f"{suffix}-request",
            trigger="manual",
            status="running_forward_trial",
            stage="forward_trial",
            requested_by="operator-test",
            symbols=list(ONE_SESSION_SYMBOLS),
            cutoff_date=now.date(),
            horizon_days=1,
            provider="test",
            seed=42,
            evidence={},
        )
        db.add(cycle)
        db.flush()
        schedule = {
            "trigger": "manual",
            "session_date": now.date().isoformat(),
            "start_at": (now - timedelta(minutes=1)).isoformat(),
            "end_at": (now + timedelta(hours=1)).isoformat(),
            "timezone": "America/New_York",
        }
        bounds = {
            "environment": "paper",
            "execution_provider": "alpaca_paper",
            "provider_switch": None,
            "symbols": list(ONE_SESSION_SYMBOLS),
            "exposure_limits": limits,
            "loss_limits": {
                "max_loss": "0.02",
                "unit": "fraction_of_baseline_equity",
                "currency": "USD",
            },
            "duration_sessions": 1,
            "schedule": schedule,
            "stop_conditions": ["live_authorized:false", "paper_only"],
            "stop_authority": "operator_and_system",
            "pending_order_treatment": "cancel",
            "remaining_position_policy": "hold",
        }
        cycle.evidence = {"paper_run_bounds": bounds}
        trial = StockPaperTrial(
            id=f"trial-{suffix}",
            binding_id=1,
            status="approved",
            actor="operator-test",
            source_cycle_id=cycle.cycle_id,
            policy={
                "regular_sessions": 1,
                "paper_session_date": now.date().isoformat(),
                "max_order_notional": limits["max_order_notional"],
                "max_symbol_notional": limits["max_symbol_notional"],
                "max_aggregate_notional": limits["max_aggregate_notional"],
                "max_loss": "0.02",
                "loss_unit": "fraction_of_baseline_equity",
                "stop_authority": "operator_and_system",
                "pending_order_treatment": "cancel",
                "remaining_position_policy": "hold",
            },
            lineage={"universe": list(ONE_SESSION_SYMBOLS)},
        )
        db.add(trial)
        approval = StockPaperRunApproval(
            cycle_id=cycle.cycle_id,
            environment="paper",
            execution_provider="alpaca_paper",
            provider_switch=None,
            symbols=list(ONE_SESSION_SYMBOLS),
            exposure_limits=limits,
            loss_limits=bounds["loss_limits"],
            duration_sessions=1,
            schedule=schedule,
            stop_conditions=bounds["stop_conditions"],
            stop_authority="operator_and_system",
            pending_order_treatment="cancel",
            remaining_position_policy="hold",
            approving_actors=["operator-test"],
            approval_sha256=_approval_digest({
                "cycle_id": cycle.cycle_id,
                **bounds,
                "approving_actors": ["operator-test"],
                "paper_only": True,
                "live_authorized": False,
            }),
            paper_only=True,
            live_authorized=False,
        )
        db.add(approval)
        strategy = Strategy(
            name=f"Governed dispatch {suffix}",
            strategy_type="moving_average_crossover",
            parameters={},
            is_active=True,
            current_status="paper_trading_active",
        )
        db.add(strategy)
        db.add(RiskRule(
            name=f"governed-dispatch-risk-{suffix}",
            value={
                "max_risk_per_trade": "0.20",
                "max_symbol_exposure": "1.0",
                "max_open_positions": 3,
            },
        ))
        db.flush()
        signal = self.add_approved_signal(db, strategy, "SPY", suffix, now)
        db.commit()
        return trial, signal, now

    def test_explicit_import_is_decimal_and_costs_unknown(self):
        with Session(self.engine) as db:
            result = initialize_stock_paper_account(db, FakeAlpaca())
            self.assertEqual(result["status"], "reconciled")
            self.assertEqual(result["account"]["cash"], "1000.00000000")
            self.assertFalse(result["costs_known"])
            self.assertTrue(result["legacy_nonqualifying"])
            with self.assertRaises(StockPaperError):
                initialize_stock_paper_account(db, FakeAlpaca())

    def null_history_tradier(self, stack):
        """Exercise HTTP decoding without credentials or external broker access."""
        stack.enter_context(patch.multiple(
            settings,
            active_paper_broker="tradier_sandbox",
            tradier_api_key=SecretStr("test-only-token"),
            tradier_account_id="paper-account",
            tradier_sandbox_url="https://sandbox.tradier.com/v1",
        ))
        requests = []
        payloads = {
            "balances": {"balances": {
                "account_number": "paper-account",
                "total_equity": "1000",
                "cash": {"cash_available": "1000"},
                "margin": {"stock_buying_power": "2000"},
            }},
            "positions": {"positions": None},
            "orders": {"orders": None},
            "history": None,
            "gainloss": None,
        }

        def respond(request):
            self.assertEqual(request.method, "GET")
            self.assertEqual(request.url.host, "sandbox.tradier.com")
            endpoint = request.url.path.removeprefix("/v1/accounts/paper-account/")
            self.assertIn(endpoint, payloads)
            requests.append(endpoint)
            return httpx.Response(
                200, content=json.dumps(payloads[endpoint]),
                headers={"Content-Type": "application/json"},
            )

        http_client = httpx.Client
        transport = httpx.MockTransport(respond)
        stack.enter_context(patch(
            "app.services.stock_paper_ledger.httpx.Client",
            side_effect=lambda **kwargs: http_client(transport=transport, **kwargs),
        ))
        return TradierPaperClient(), requests

    def assert_null_tradier_history(self, client):
        # These diagnostic endpoints are not used as ledger evidence: sandbox
        # success responses must not promote missing collections to completeness.
        for endpoint in ("history", "gainloss"):
            with self.subTest(endpoint=endpoint):
                raw = client._request("GET", f"/accounts/{client.account_id}/{endpoint}")
                self.assertIsNone(raw)
                self.assertEqual(client._one_or_many(raw), [])
                self.assertIs(client.evidence_complete, False)

    def test_tradier_http_success_null_history_and_gainloss_are_absent(self):
        with ExitStack() as stack:
            client, requests = self.null_history_tradier(stack)
            self.assert_null_tradier_history(client)
            self.assertEqual(requests, ["history", "gainloss"])

    def test_tradier_null_history_cannot_initialize_paper_account(self):
        with ExitStack() as stack, Session(self.engine) as db:
            client, requests = self.null_history_tradier(stack)
            self.assert_null_tradier_history(client)
            with self.assertRaisesRegex(StockPaperUnavailable, "complete historical reconciliation"):
                initialize_stock_paper_account(db, client)
            for model in (StockPaperAccount, StockPaperPosition, StockPaperOrder,
                          StockPaperFill, StockPaperBrokerActivity, StockPaperEquitySnapshot):
                self.assertEqual(db.query(model).count(), 0, model.__name__)
            self.assertIn("balances", requests)
            self.assertIn("orders", requests)

    def test_tradier_null_history_halts_existing_account_reconciliation(self):
        with Session(self.engine) as db:
            # Represent an already persisted account; Tradier initialization is
            # deliberately forbidden, so bootstrap the fixture with known data.
            initialize_stock_paper_account(db, FakeAlpaca())
            account = db.query(StockPaperAccount).one()
            account.broker = "tradier_sandbox"
            db.commit()
            prior_cash = account.cash
            prior_reconciled_at = account.last_reconciled_at
            prior_snapshots = db.query(StockPaperEquitySnapshot).count()
            with ExitStack() as stack:
                client, requests = self.null_history_tradier(stack)
                self.assert_null_tradier_history(client)
                result = reconcile_stock_paper_account(db, client)
            self.assertEqual(result["status"], "halted")
            self.assertIn("complete historical reconciliation", account.halt_reason)
            self.assertTrue(account.reconciliation_required)
            self.assertFalse(account.costs_known)
            self.assertFalse(account.accounting_verified)
            self.assertEqual(account.cash, prior_cash)
            self.assertEqual(account.last_reconciled_at, prior_reconciled_at)
            self.assertEqual(db.query(StockPaperEquitySnapshot).count(), prior_snapshots)
            self.assertEqual(db.query(StockPaperBrokerActivity).count(), 0)
            self.assertIn("balances", requests)
            self.assertIn("orders", requests)

    def test_short_and_position_drift_halt_account(self):
        short = FakeAlpaca([{"symbol": "SPY", "qty": "-1"}])
        with Session(self.engine) as db:
            with self.assertRaises(StockPaperError):
                initialize_stock_paper_account(db, short)
        initial = FakeAlpaca([{"symbol": "SPY", "qty": "1", "market_value": "100"}])
        changed = FakeAlpaca([{"symbol": "SPY", "qty": "2", "market_value": "200"}])
        with Session(self.engine) as db:
            initialize_stock_paper_account(db, initial)
            result = reconcile_stock_paper_account(db, changed)
            self.assertEqual(result["status"], "halted")
            self.assertTrue(result["account"]["reconciliation_required"])

    def test_broker_orders_and_activities_are_imported_without_inventing_costs(self):
        broker = FakeAlpaca(
            orders=[{"id": "broker-1", "client_order_id": "historical-1", "symbol": "SPY",
                     "side": "buy", "qty": "1", "type": "limit", "time_in_force": "day", "status": "filled"}],
            activities=[
                {"id": "fill-1", "activity_type": "FILL", "order_id": "broker-1", "symbol": "SPY",
                 "side": "buy", "qty": "1", "price": "100", "transaction_time": "2026-01-01T15:00:00Z"},
                {"id": "activity-1", "activity_type": "DIV", "transaction_time": "2026-01-01T16:00:00Z"},
            ],
        )
        with Session(self.engine) as db:
            result = initialize_stock_paper_account(db, broker)
            self.assertEqual(len(result["orders"]), 1)
            self.assertEqual(len(result["fills"]), 1)
            self.assertIsNone(result["fills"][0]["fee"])
            self.assertFalse(result["fills"][0]["cost_known"])
            from app.models.stock_paper import StockPaperBrokerActivity
            self.assertEqual(db.query(StockPaperBrokerActivity).count(), 2)

    def test_journal_activity_with_created_at_is_stable_across_reconciliation(self):
        activity = {
            "id": "journal-1",
            "activity_type": "JNLC",
            "created_at": "2026-01-01T14:30:00Z",
            "date": "2026-01-01",
            "net_amount": "1000",
            "description": "",
            "status": "executed",
            "currency": "USD",
        }
        first = FakeAlpaca(activities=[activity])
        second = FakeAlpaca(activities=[activity])
        with Session(self.engine) as db:
            self.assertEqual(initialize_stock_paper_account(db, first)["status"], "halted")
            result = reconcile_stock_paper_account(db, second)
            self.assertEqual(result["status"], "halted")
            self.assertEqual(second.fills_after, [None])

    def test_external_nonterminal_and_late_fill_are_fail_closed(self):
        external = FakeAlpaca(orders=[{"id": "external-1", "symbol": "SPY", "side": "buy", "qty": "1",
                                       "type": "limit", "time_in_force": "day", "status": "accepted"}])
        with Session(self.engine) as db:
            self.assertEqual(initialize_stock_paper_account(db, external)["status"], "halted")
        with Session(self.engine) as db:
            from app.models.stock_paper import (
                StockPaperAccount, StockPaperBrokerActivity, StockPaperEquitySnapshot,
                StockPaperFill, StockPaperLedgerEvent, StockPaperOrder, StockPaperPosition,
            )
            for model in (StockPaperLedgerEvent, StockPaperEquitySnapshot, StockPaperFill,
                          StockPaperBrokerActivity, StockPaperOrder, StockPaperPosition, StockPaperAccount):
                db.query(model).delete()
            db.commit()
            initialize_stock_paper_account(db, FakeAlpaca())
            late = FakeAlpaca(activities=[{"id": "late-fill", "activity_type": "FILL", "symbol": "SPY", "side": "buy",
                                            "qty": "1", "price": "100", "commission": "0", "transaction_time": "2000-01-01T00:00:00Z"}])
            self.assertEqual(reconcile_stock_paper_account(db, late)["status"], "halted")
            self.assertEqual(late.fills_after, [None])

    def test_alpaca_bare_order_lists_follow_until_cursor_without_dropping_evidence(self):
        client = AlpacaPaperClient()
        page_one = [{"id": f"order-{index}", "submitted_at": f"2026-01-01T00:{index // 60:02d}:{index % 60:02d}Z"}
                    for index in reversed(range(500))]
        page_two = [page_one[-1], {"id": "order-500", "submitted_at": "2025-12-31T23:59:59Z"}]
        requests = []

        def request(method, path, *, params=None, payload=None):
            requests.append((method, path, params))
            return page_one if len(requests) == 1 else page_two

        with patch.object(client, "_request", side_effect=request):
            rows = client.orders()
        self.assertEqual([row["id"] for row in rows], [f"order-{index}" for index in reversed(range(500))] + ["order-500"])
        self.assertEqual(requests[0][1:], ("/v2/orders", {"status": "all", "nested": "false", "direction": "desc", "limit": "500"}))
        self.assertEqual(requests[1][2]["until"], "2026-01-01T00:00:00.000000001+00:00")

    def test_activities_page_and_late_fill_are_fully_backfilled_not_lookback_filtered(self):
        client = AlpacaPaperClient()
        calls = []
        first_page = [{"id": f"activity-{index}", "activity_type": "FILL"} for index in range(100)]
        pages = iter([
            ({"activities": first_page, "next_page_token": "must-not-be-used"}, {}),
            ({"activities": [{"id": "activity-99", "activity_type": "FILL"},
                              {"id": "late", "activity_type": "FILL"}]}, {}),
        ])
        with patch.object(client, "_request_response", side_effect=lambda method, path, **kwargs: (calls.append(kwargs["params"]) or next(pages))):
            rows = client.fills(datetime(2026, 1, 1, tzinfo=timezone.utc))
        self.assertEqual(len(rows), 101)
        self.assertEqual(rows[0]["id"], "activity-0")
        self.assertEqual(rows[-1]["id"], "late")
        self.assertEqual(calls, [
            {"direction": "desc", "page_size": "100"},
            {"direction": "desc", "page_size": "100", "page_token": "activity-99"},
        ])

    def test_activity_pagination_rejects_missing_last_activity_cursor(self):
        client = AlpacaPaperClient()
        page = [{"id": f"activity-{index}", "activity_type": "FILL"} for index in range(99)]
        page.append({"activity_type": "FILL"})
        with patch.object(
            client,
            "_request_response",
            return_value=({"activities": page}, {}),
        ):
            with self.assertRaisesRegex(StockPaperUnavailable, "lacks an identifier"):
                client.fills()

    def test_activity_pagination_rejects_repeated_nonadvancing_cursor(self):
        client = AlpacaPaperClient()
        page = [{"id": f"activity-{index}", "activity_type": "FILL"} for index in range(100)]
        pages = iter([
            ({"activities": page}, {}),
            ({"activities": page}, {}),
        ])
        with patch.object(
            client,
            "_request_response",
            side_effect=lambda method, path, **kwargs: next(pages),
        ):
            with self.assertRaisesRegex(StockPaperUnavailable, "cursor did not advance"):
                client.fills()

    def test_partial_fill_explains_position_delta_without_claiming_unknown_costs(self):
        fill_time = (datetime.now(timezone.utc) + timedelta(minutes=1)).isoformat()
        initial = FakeAlpaca(positions=[{"symbol": "SPY", "qty": "1", "market_value": "100"}])
        updated = FakeAlpaca(
            positions=[{"symbol": "SPY", "qty": "2", "market_value": "200"}],
            activities=[{"id": "partial-fill", "activity_type": "FILL", "symbol": "SPY", "side": "buy",
                         "qty": "1", "price": "100", "commission": "0", "transaction_time": fill_time}],
            account=self.account_payload(cash="900", equity="1000", last_equity="999"),
        )
        with Session(self.engine) as db:
            initialize_stock_paper_account(db, initial)
            result = reconcile_stock_paper_account(db, updated)
            self.assertEqual(result["status"], "reconciled")
            self.assertFalse(result["costs_known"])
            self.assertFalse(result["account"]["accounting_verified"])
            self.assertEqual(result["positions"][0]["quantity"], "2.000000000")

    def test_missing_commission_never_bypasses_inventory_or_cash_reconciliation(self):
        fill_time = (datetime.now(timezone.utc) + timedelta(minutes=1)).isoformat()
        with Session(self.engine) as db:
            initialize_stock_paper_account(db, FakeAlpaca())
            wrong_inventory = FakeAlpaca(
                positions=[{"symbol": "SPY", "qty": "2", "market_value": "200"}],
                activities=[{"id": "unknown-fee-wrong-qty", "activity_type": "FILL", "symbol": "SPY", "side": "buy",
                             "qty": "1", "price": "100", "transaction_time": fill_time}],
                account=self.account_payload(cash="900", equity="1000", last_equity="999"),
            )
            result = reconcile_stock_paper_account(db, wrong_inventory)
            self.assertEqual(result["status"], "halted")
            self.assertIn("position quantity", result["reason"])
            self.assertTrue(result["account"]["unexplained_residual"])
        with Session(self.engine) as db:
            db.query(__import__("app.models.stock_paper", fromlist=["StockPaperAccount"]).StockPaperAccount).delete()
            db.commit()
            initialize_stock_paper_account(db, FakeAlpaca())
            cash_residual = FakeAlpaca(
                positions=[{"symbol": "SPY", "qty": "1", "market_value": "100"}],
                activities=[{"id": "unknown-fee-cash-residual", "activity_type": "FILL", "symbol": "SPY", "side": "buy",
                             "qty": "1", "price": "100", "transaction_time": fill_time}],
                account=self.account_payload(cash="899", equity="999", last_equity="999"),
            )
            result = reconcile_stock_paper_account(db, cash_residual)
            self.assertEqual(result["status"], "halted")
            self.assertIn("unverified residual", result["reason"])
            self.assertTrue(result["account"]["unexplained_residual"])

    def test_unexplained_residual_remains_halted_on_a_later_reconcile(self):
        residual = FakeAlpaca(account=self.account_payload(cash="999", equity="999", last_equity="999"))
        with Session(self.engine) as db:
            initialize_stock_paper_account(db, FakeAlpaca())
            first = reconcile_stock_paper_account(db, residual)
            self.assertEqual(first["status"], "halted")
            self.assertTrue(first["account"]["reconciliation_required"])
            self.assertTrue(first["account"]["unexplained_residual"])
            second = reconcile_stock_paper_account(db, residual)
            self.assertEqual(second["status"], "halted")
            self.assertTrue(second["account"]["reconciliation_required"])
            self.assertTrue(second["account"]["unexplained_residual"])
            self.assertEqual(
                second["reason"],
                "Prior unexplained cash or position residual requires manual accounting review",
            )


    def test_a_submission_lost_to_a_killed_worker_is_released_after_the_grace(self):
        from datetime import datetime, timedelta, timezone
        from app.models.stock_paper import StockPaperAccount, StockPaperOrder
        with Session(self.engine) as db:
            initialize_stock_paper_account(db, FakeAlpaca())
            account = db.query(StockPaperAccount).one()
            # The status is committed just before the POST; the worker died in between.
            db.add(StockPaperOrder(account_id=account.id, client_order_id="lost-1", symbol="SPY", side="buy",
                quantity=Decimal("1"), order_type="limit", time_in_force="day", limit_price=Decimal("100"),
                reserved_cash=Decimal("100"), status="submitting", source="manual",
                submission_attempted_at=datetime.now(timezone.utc) - timedelta(minutes=1)))
            db.commit()
            # Inside the grace the POST may still land: fail closed, release nothing.
            gateway = FakeAlpaca()
            self.assertEqual(reconcile_stock_paper_account(db, gateway)["status"], "halted")
            order = db.query(StockPaperOrder).one()
            self.assertEqual((order.status, order.reserved_cash), ("submitting", Decimal("100")))
            order.submission_attempted_at = datetime.now(timezone.utc) - timedelta(minutes=6)
            db.commit()
            # Past it, with the broker still not knowing the order, it is released.
            gateway = FakeAlpaca()
            self.assertEqual(reconcile_stock_paper_account(db, gateway)["status"], "reconciled")
            order = db.query(StockPaperOrder).one()
            self.assertEqual((order.status, order.reserved_cash), ("rejected", Decimal("0")))
            self.assertEqual(gateway.lookups, 1)

    def test_submitting_lookup_and_activity_pagination_are_read_only(self):
        with Session(self.engine) as db:
            initialize_stock_paper_account(db, FakeAlpaca())
            from app.models.stock_paper import StockPaperAccount, StockPaperOrder
            account = db.query(StockPaperAccount).one()
            db.add(StockPaperOrder(account_id=account.id, client_order_id="submitting-1", symbol="SPY", side="sell",
                quantity=Decimal("1"), order_type="limit", time_in_force="day", limit_price=Decimal("100"),
                reserved_cash=Decimal("0"), status="submitting", source="manual_close"))
            db.commit()
            gateway = FakeAlpaca()
            self.assertEqual(reconcile_stock_paper_account(db, gateway)["status"], "halted")
            self.assertEqual(gateway.lookups, 1)
        client = AlpacaPaperClient()
        pages = iter([
            {"activities": [{"id": "1"}, {"id": "2"}]},
            {"activities": [{"id": "3"}]},
        ])
        with patch.object(client, "_request_response", side_effect=lambda *_args, **_kwargs: (next(pages), {})):
            self.assertEqual(
                [row["id"] for row in client._activity_pages({"page_size": "2"})],
                ["1", "2", "3"],
            )

    def test_uncertain_post_halts_and_never_blind_retries(self):
        with Session(self.engine) as db:
            initialize_stock_paper_account(db, FakeAlpaca())
            # Set up a current position for sell; tests dispatch mechanics without
            # allowing an external broker POST to succeed.
            from app.models.stock_paper import StockPaperPosition
            from app.models.stock_paper import StockPaperAccount
            account = db.query(StockPaperAccount).one()
            db.add(StockPaperPosition(account_id=account.id, symbol="SPY", quantity=Decimal("1"),
                   observed_at=datetime.now(timezone.utc), raw_payload={}))
            db.commit()
            now = datetime.now(timezone.utc)
            with patch("app.services.stock_paper_ledger.session_bounds", return_value=session_window_around(now)), \
                 patch("app.services.stock_paper_ledger.feed_status", return_value={"status": "ready"}), \
                 patch("app.services.stock_paper_ledger._validate_reference_price"):
                order = reserve_stock_paper_order(db, symbol="SPY", side="sell", quantity=Decimal("1"),
                    reference_price=Decimal("100"), idempotency_key="exit-1", source="manual_close")
            gateway = FakeAlpaca()
            with patch("app.services.stock_paper_ledger.session_bounds", return_value=session_window_around(now)), \
                 patch("app.services.stock_paper_ledger.feed_status", return_value={"status": "ready"}), \
                 patch("app.services.stock_paper_ledger._validate_reference_price"):
                first = dispatch_reserved_order(db, order.id, gateway)
                second = dispatch_reserved_order(db, order.id, gateway)
            self.assertEqual(first.status, "unknown")
            self.assertEqual(second.status, "unknown")
            self.assertEqual(gateway.calls, 1)
            self.assertEqual(stock_paper_status(db)["status"], "halted")

    def _dispatch_with(self, db, failure):
        from app.models.stock_paper import StockPaperAccount, StockPaperPosition

        initialize_stock_paper_account(db, FakeAlpaca())
        account = db.query(StockPaperAccount).one()
        db.add(StockPaperPosition(account_id=account.id, symbol="SPY", quantity=Decimal("1"),
               observed_at=datetime.now(timezone.utc), raw_payload={}))
        db.commit()
        now = datetime.now(timezone.utc)
        gateway = FakeAlpaca()

        def refuse(payload):
            gateway.calls += 1
            raise failure

        gateway.submit_order = refuse
        with patch("app.services.stock_paper_ledger.session_bounds", return_value=session_window_around(now)), \
             patch("app.services.stock_paper_ledger.feed_status", return_value={"status": "ready"}), \
             patch("app.services.stock_paper_ledger._validate_reference_price"):
            order = reserve_stock_paper_order(db, symbol="SPY", side="sell", quantity=Decimal("1"),
                reference_price=Decimal("100"), idempotency_key="exit-reject-1", source="manual_close")
            first = dispatch_reserved_order(db, order.id, gateway)
            second = dispatch_reserved_order(db, order.id, gateway)
        return first, second, gateway

    def test_definite_broker_reject_is_rejected_without_halting(self):
        # 2026-11-04 16:37: Alpaca answered HTTP 422 and the bot halted for 16 minutes.
        with Session(self.engine) as db:
            failure = StockPaperUnavailable("Alpaca paper request failed with HTTP 422: potential wash trade",
                                            status_code=422)
            first, second, gateway = self._dispatch_with(db, failure)
            self.assertEqual(first.status, "rejected")
            self.assertFalse(first.uncertain_submission)
            self.assertEqual(first.reserved_cash, Decimal("0"))
            self.assertEqual(gateway.calls, 1)  # never retried
            self.assertNotEqual(stock_paper_status(db)["status"], "halted")

    def test_server_errors_stay_uncertain_and_halt(self):
        with Session(self.engine) as db:
            first, _second, _gateway = self._dispatch_with(
                db, StockPaperUnavailable("Alpaca paper request failed with HTTP 503", status_code=503))
            self.assertEqual(first.status, "unknown")
            self.assertTrue(first.uncertain_submission)
            self.assertEqual(stock_paper_status(db)["status"], "halted")

    def test_broker_error_code_is_kept_for_diagnosis(self):
        import httpx
        from app.services.stock_paper_ledger import AlpacaPaperClient

        def handler(request):
            return httpx.Response(422, json={"code": 40310000, "message": "potential wash trade detected"})

        real_client = httpx.Client
        with patch.object(AlpacaPaperClient, "_headers", return_value={}), \
             patch("app.services.stock_paper_ledger.httpx.Client",
                   side_effect=lambda **kwargs: real_client(transport=httpx.MockTransport(handler), **kwargs)):
            with self.assertRaises(StockPaperUnavailable) as raised:
                AlpacaPaperClient()._request("POST", "/v2/orders", payload={})
        self.assertEqual(raised.exception.status_code, 422)
        self.assertIn("broker code 40310000", str(raised.exception))
        self.assertNotIn("wash trade detected", str(raised.exception))  # bodies stay redacted

    def _stuck_uncertain_entry(self, db, minutes_ago, *, lookup=None):
        from app.models.stock_paper import StockPaperAccount, StockPaperOrder
        from app.services.stock_paper_ledger import _halt

        initialize_stock_paper_account(db, FakeAlpaca())
        account = db.query(StockPaperAccount).one()
        attempted = datetime.now(timezone.utc) - timedelta(minutes=minutes_ago)
        order = StockPaperOrder(account_id=account.id, client_order_id="sp-stuck-entry", symbol="JNJ", side="buy",
                                quantity=Decimal("3"), order_type="limit", time_in_force="gtc",
                                limit_price=Decimal("276.775"), order_class="bracket", reserved_cash=Decimal("830.325"),
                                status="unknown", uncertain_submission=True, submission_attempted_at=attempted,
                                source="scheduled_paper")
        db.add(order)
        _halt(account, "Nonterminal client order has no broker lookup result")
        db.commit()
        reconcile_stock_paper_account(db, FakeAlpaca(lookup_rows=lookup or {}))
        db.expire_all()
        return db.get(StockPaperOrder, order.id), db.query(StockPaperAccount).one()

    def test_uncertain_entry_the_broker_never_received_is_closed_and_unhalts(self):
        with Session(self.engine) as db:
            order, account = self._stuck_uncertain_entry(db, minutes_ago=10)
            self.assertEqual(order.status, "rejected")
            self.assertFalse(order.uncertain_submission)
            self.assertEqual(order.reserved_cash, Decimal("0"))
            self.assertEqual(account.status, "reconciled")
            self.assertIsNone(account.halt_reason)

    def test_uncertain_entry_inside_the_lookup_grace_stays_halted(self):
        with Session(self.engine) as db:
            order, account = self._stuck_uncertain_entry(db, minutes_ago=1)
            self.assertEqual(order.status, "unknown")
            self.assertEqual(account.status, "halted")
            self.assertEqual(account.halt_reason, "Nonterminal client order has no broker lookup result")

    def test_submitting_recovery_uses_lookup_and_never_repeats_post(self):
        raw_order = {"id": "recovered-1", "client_order_id": "submitting-1", "symbol": "SPY", "side": "sell",
                     "qty": "1", "type": "limit", "time_in_force": "day", "limit_price": "100", "status": "accepted"}
        with Session(self.engine) as db:
            initialize_stock_paper_account(db, FakeAlpaca())
            from app.models.stock_paper import StockPaperAccount, StockPaperOrder
            account = db.query(StockPaperAccount).one()
            db.add(StockPaperOrder(account_id=account.id, client_order_id="submitting-1", symbol="SPY", side="sell",
                quantity=Decimal("1"), order_type="limit", time_in_force="day", limit_price=Decimal("100"),
                reserved_cash=Decimal("0"), status="submitting", source="manual_close"))
            db.commit()
            gateway = FakeAlpaca(lookup_rows={"submitting-1": raw_order})
            result = reconcile_stock_paper_account(db, gateway)
            self.assertEqual(result["status"], "reconciled")
            recovered = db.query(StockPaperOrder).filter_by(client_order_id="submitting-1").one()
            self.assertEqual(recovered.broker_order_id, "recovered-1")
            self.assertEqual(recovered.status, "accepted")
            self.assertEqual(gateway.lookups, 1)
            self.assertEqual(gateway.calls, 0)

    def test_unsubmitted_sell_reservation_reconciles_then_dispatches_once_with_audited_actor(self):
        position = {"symbol": "SPY", "qty": "1", "market_value": "100"}
        with Session(self.engine) as db:
            initialize_stock_paper_account(db, FakeAlpaca(positions=[position]))
            now = datetime.now(timezone.utc)
            with ExitStack() as stack:
                for patcher in self.reserve_context(now):
                    stack.enter_context(patcher)
                order = reserve_stock_paper_order(
                    db, symbol="SPY", side="sell", quantity=Decimal("1"), reference_price=Decimal("100"),
                    idempotency_key="unsubmitted-sell-reservation", source="manual_close",
                )
            self.assertLessEqual(len(order.client_order_id), 48)
            self.assertTrue(order.client_order_id.startswith("sp-"))

            reconciliation_gateway = FakeAlpaca(positions=[position])
            result = reconcile_stock_paper_account(db, reconciliation_gateway)
            self.assertEqual(result["status"], "reconciled")
            self.assertEqual(reconciliation_gateway.lookups, 0)
            self.assertEqual(db.get(type(order), order.id).status, "reserved")

            dispatch_gateway = FakeAlpaca()
            dispatch_gateway.payloads = []

            def accept_submission(payload):
                dispatch_gateway.calls += 1
                dispatch_gateway.payloads.append(payload)
                return {"id": "accepted-sell-1", "status": "accepted"}

            dispatch_gateway.submit_order = accept_submission
            db.info["stock_paper_actor"] = "operator-test"
            with ExitStack() as stack:
                for patcher in self.reserve_context(now):
                    stack.enter_context(patcher)
                accepted = dispatch_reserved_order(db, order.id, dispatch_gateway)
            self.assertEqual(accepted.status, "accepted")
            self.assertEqual(dispatch_gateway.calls, 1)
            self.assertLessEqual(len(dispatch_gateway.payloads[0]["client_order_id"]), 48)

            from app.models.stock_paper import StockPaperLedgerEvent
            event = db.query(StockPaperLedgerEvent).filter_by(
                account_id=accepted.account_id, event_type="order_submission", status="accepted",
            ).one()
            self.assertEqual(event.actor, "operator-test")
            self.assertEqual(dispatch_reserved_order(db, order.id, dispatch_gateway).status, "accepted")
            self.assertEqual(dispatch_gateway.calls, 1)

    def test_reserved_sell_cannot_dispatch_after_external_terminal_sell_consumes_inventory(self):
        position = {"symbol": "SPY", "qty": "1", "market_value": "100"}
        external_order = {
            "id": "external-terminal-sell", "client_order_id": "external-sell", "symbol": "SPY", "side": "sell",
            "qty": "1", "type": "limit", "time_in_force": "day", "limit_price": "100", "status": "filled",
        }
        with Session(self.engine) as db:
            initialize_stock_paper_account(db, FakeAlpaca(positions=[position]))
            now = datetime.now(timezone.utc)
            with ExitStack() as stack:
                for patcher in self.reserve_context(now):
                    stack.enter_context(patcher)
                order = reserve_stock_paper_order(
                    db, symbol="SPY", side="sell", quantity=Decimal("1"), reference_price=Decimal("100"),
                    idempotency_key="inventory-consumed-before-dispatch", source="manual_close",
                )
            consumed = FakeAlpaca(
                orders=[external_order],
                activities=[{
                    "id": "external-terminal-sell-fill", "activity_type": "FILL", "order_id": external_order["id"],
                    "symbol": "SPY", "side": "sell", "qty": "1", "price": "100", "commission": "0",
                    "transaction_time": (now + timedelta(minutes=1)).isoformat(),
                }],
                account=self.account_payload(cash="1100"),
            )
            self.assertEqual(reconcile_stock_paper_account(db, consumed)["status"], "reconciled")
            self.assertEqual(db.get(type(order), order.id).status, "reserved")

            dispatch_gateway = FakeAlpaca()
            with ExitStack() as stack:
                for patcher in self.reserve_context(now):
                    stack.enter_context(patcher)
                with self.assertRaisesRegex(StockPaperError, "current inventory"):
                    dispatch_reserved_order(db, order.id, dispatch_gateway)
            self.assertEqual(dispatch_gateway.calls, 0)

    def test_dispatch_rechecks_current_cash_and_symbol_exposure_before_posting(self):
        def reserve_buy(db, suffix):
            from app.models import Strategy
            now = datetime.now(timezone.utc)
            strategy = Strategy(name=f"Dispatch recheck {suffix}", strategy_type="moving_average_crossover",
                                parameters={}, is_active=True, current_status="paper_trading_active")
            db.add(strategy)
            db.flush()
            signal = self.add_approved_signal(db, strategy, "SPY", suffix, now)
            db.add(RiskRule(name=f"dispatch-recheck-{suffix}", value={
                "max_risk_per_trade": "0.10", "max_symbol_exposure": "0.10", "max_open_positions": 3,
            }))
            db.commit()
            with ExitStack() as stack:
                for patcher in self.reserve_context(now):
                    stack.enter_context(patcher)
                order = reserve_stock_paper_order(
                    db, symbol="SPY", side="buy", quantity=Decimal("0.5"), reference_price=Decimal("100"),
                    idempotency_key=f"dispatch-recheck-{suffix}", source="manual_control_room", signal_id=signal.id,
                )
            return order, now

        with Session(self.engine) as db:
            initialize_stock_paper_account(db, FakeAlpaca())
            order, now = reserve_buy(db, "cash")
            from app.models.stock_paper import StockPaperAccount
            account = db.query(StockPaperAccount).one()
            account.cash = Decimal("40")
            db.commit()
            gateway = FakeAlpaca()
            with ExitStack() as stack:
                for patcher in self.reserve_context(now):
                    stack.enter_context(patcher)
                with self.assertRaisesRegex(StockPaperError, "current cash"):
                    dispatch_reserved_order(db, order.id, gateway)
            self.assertEqual(gateway.calls, 0)

            account.cash = Decimal("1000")
            db.commit()
            order, now = reserve_buy(db, "equity")
            account.equity = Decimal("400")
            db.commit()
            gateway = FakeAlpaca()
            with ExitStack() as stack:
                for patcher in self.reserve_context(now):
                    stack.enter_context(patcher)
                with self.assertRaisesRegex(StockPaperError, "symbol exposure"):
                    dispatch_reserved_order(db, order.id, gateway)
            self.assertEqual(gateway.calls, 0)

    def assert_governed_dispatch_cap_blocked(self, suffix, bound_name):
        expected_reason = {
            "max_order_notional": "per-order exposure",
            "max_symbol_notional": "symbol exposure",
            "max_aggregate_notional": "aggregate exposure",
        }[bound_name]
        with Session(self.engine) as db:
            initialize_stock_paper_account(db, FakeAlpaca())
            now = datetime.now(timezone.utc)
            trial, signal, now = self.add_approved_one_session_trial(db, now, suffix)
            # The service owns the dispatch clock, so keep the persisted signal
            # aligned with that clock after the isolated trial is committed.
            signal.signal_time = datetime.now(timezone.utc)
            db.commit()
            with ExitStack() as stack:
                for patcher in self.reserve_context(now):
                    stack.enter_context(patcher)
                order = reserve_stock_paper_order(
                    db,
                    symbol="SPY",
                    side="buy",
                    quantity=Decimal("0.05"),
                    reference_price=Decimal("100"),
                    idempotency_key=f"governed-dispatch-{suffix}",
                    source="manual_control_room",
                    signal_id=signal.id,
                    trial_id=trial.id,
                )

            if bound_name == "max_order_notional":
                # The queued reservation was within the approved bound;
                # another worker changed its final dispatch quantity.
                order.quantity = Decimal("1.1")
            elif bound_name == "max_symbol_notional":
                account = db.query(StockPaperAccount).one()
                db.add(StockPaperPosition(
                    account_id=account.id,
                    symbol="SPY",
                    quantity=Decimal("1"),
                    current_price=Decimal("96"),
                    market_value=Decimal("96"),
                    observed_at=now,
                    raw_payload={},
                ))
            else:
                account = db.query(StockPaperAccount).one()
                db.add(StockPaperOrder(
                    account_id=account.id,
                    client_order_id=f"pending-{suffix}",
                    symbol="AAPL",
                    side="buy",
                    quantity=Decimal("1"),
                    trial_id=trial.id,
                    order_type="limit",
                    time_in_force="day",
                    limit_price=Decimal("100"),
                    reserved_cash=Decimal("100"),
                    status="reserved",
                    source="manual_control_room",
                ))
            db.commit()

            gateway = FakeAlpaca()
            with ExitStack() as stack:
                for patcher in self.reserve_context(now):
                    stack.enter_context(patcher)
                dispatch_patches = []
                if bound_name == "max_symbol_notional":
                    dispatch_patches.append(patch(
                        "app.services.stock_paper_ledger._validate_signal_buy",
                        return_value=(signal, object()),
                    ))
                for patcher in dispatch_patches:
                    stack.enter_context(patcher)
                with self.assertRaisesRegex(StockPaperError, f"approved {expected_reason}"):
                    dispatch_reserved_order(db, order.id, gateway)

            self.assertEqual(gateway.calls, 0)
            event = db.query(StockPaperLedgerEvent).filter_by(
                account_id=order.account_id,
                event_type="order_dispatch",
                status="blocked",
            ).one()
            self.assertEqual(event.reason, f"Reserved buy exceeds the approved {expected_reason} cap")
            self.assertEqual(event.payload["order_id"], order.id)
            self.assertEqual(event.payload["trial_id"], trial.id)
            self.assertEqual(event.payload["approved_bound"]["name"], bound_name)
            self.assertEqual(event.payload["approved_bound"]["value"], "100")
            self.assertGreater(Decimal(event.payload["observed_exposure"]), Decimal("100"))
            self.assertEqual(db.get(StockPaperOrder, order.id).status, "reserved")

    def test_governed_dispatch_rechecks_approved_per_order_cap(self):
        self.assert_governed_dispatch_cap_blocked("per-order", "max_order_notional")

    def test_governed_dispatch_rechecks_approved_symbol_cap(self):
        self.assert_governed_dispatch_cap_blocked("symbol", "max_symbol_notional")

    def test_governed_dispatch_rechecks_approved_aggregate_cap(self):
        self.assert_governed_dispatch_cap_blocked("aggregate", "max_aggregate_notional")

    def test_unknown_cost_positions_do_not_publish_cost_basis_or_unrealized_pl(self):
        position = {
            "symbol": "SPY", "qty": "1", "avg_entry_price": "90", "current_price": "100", "market_value": "100",
            "cost_basis": "90", "unrealized_pl": "10",
        }
        with Session(self.engine) as db:
            result = initialize_stock_paper_account(db, FakeAlpaca(positions=[position]))
            self.assertEqual(result["positions"][0]["average_entry_price"], "90.00000000")
            self.assertEqual(result["positions"][0]["current_price"], "100.00000000")
            self.assertIsNone(result["positions"][0]["cost_basis"])
            self.assertIsNone(result["positions"][0]["unrealized_pl"])

    def test_old_client_order_terminal_transition_is_read_from_the_full_backfill(self):
        raw_order = {"id": "old-order", "client_order_id": "old-client", "symbol": "SPY", "side": "buy",
                     "qty": "1", "type": "limit", "time_in_force": "day", "limit_price": "100", "status": "canceled"}
        with Session(self.engine) as db:
            initialize_stock_paper_account(db, FakeAlpaca())
            from app.models.stock_paper import StockPaperAccount, StockPaperOrder
            account = db.query(StockPaperAccount).one()
            db.add(StockPaperOrder(account_id=account.id, client_order_id="old-client", broker_order_id="old-order",
                symbol="SPY", side="buy", quantity=Decimal("1"), order_type="limit", time_in_force="day",
                limit_price=Decimal("100"), reserved_cash=Decimal("100"), status="accepted",
                submitted_at=datetime.now(timezone.utc) - timedelta(days=7), source="manual_control_room"))
            db.commit()
            gateway = FakeAlpaca(orders=[raw_order], lookup_rows={"old-client": raw_order})
            result = reconcile_stock_paper_account(db, gateway)
            self.assertEqual(result["status"], "reconciled")
            self.assertEqual(db.query(StockPaperOrder).filter_by(client_order_id="old-client").one().status, "canceled")
            self.assertEqual(gateway.orders_after, [None, None])
            # The backfill holds this exact order (same client and broker id),
            # so the reconcile does not ask the broker for it a second time.
            self.assertEqual(gateway.lookups, 0)

    def test_stale_data_and_kill_switch_block_reservations(self):
        with Session(self.engine) as db:
            initialize_stock_paper_account(db, FakeAlpaca())
            now = datetime.now(timezone.utc)
            with patch("app.services.stock_paper_ledger.session_bounds", return_value=session_window_around(now)), \
                 patch("app.services.stock_paper_ledger.feed_status", return_value={"status": "stale"}):
                with self.assertRaisesRegex(StockPaperError, "stale"):
                    reserve_stock_paper_order(db, symbol="SPY", side="buy", quantity=Decimal("1"),
                        reference_price=Decimal("10"), idempotency_key="stale-key", source="test")
            db.add(RiskRule(name="test-kill", value={"kill_switch_enabled": True}))
            db.commit()
            with patch("app.services.stock_paper_ledger.session_bounds", return_value=session_window_around(now)), \
                 patch("app.services.stock_paper_ledger.feed_status", return_value={"status": "ready"}), \
                 patch("app.services.stock_paper_ledger._validate_reference_price"):
                with self.assertRaisesRegex(StockPaperError, "kill switch"):
                    reserve_stock_paper_order(db, symbol="SPY", side="buy", quantity=Decimal("1"),
                        reference_price=Decimal("10"), idempotency_key="kill-key", source="test")

    def test_same_idempotency_key_and_pending_sell_reservation_cannot_oversell(self):
        with Session(self.engine) as db:
            initialize_stock_paper_account(db, FakeAlpaca())
            from app.models.stock_paper import StockPaperAccount, StockPaperPosition
            account = db.query(StockPaperAccount).one()
            db.add(StockPaperPosition(account_id=account.id, symbol="SPY", quantity=Decimal("1"),
                   observed_at=datetime.now(timezone.utc), raw_payload={}))
            db.commit()
            now = datetime.now(timezone.utc)
            with patch("app.services.stock_paper_ledger.session_bounds", return_value=session_window_around(now)), \
                 patch("app.services.stock_paper_ledger.feed_status", return_value={"status": "ready"}), \
                 patch("app.services.stock_paper_ledger._validate_reference_price"):
                first = reserve_stock_paper_order(db, symbol="SPY", side="sell", quantity=Decimal("0.6"),
                    reference_price=Decimal("100"), idempotency_key="race-key-1", source="manual_close")
                self.assertEqual(reserve_stock_paper_order(db, symbol="SPY", side="sell", quantity=Decimal("0.6"),
                    reference_price=Decimal("100"), idempotency_key="race-key-1", source="manual_close").id, first.id)
                with self.assertRaisesRegex(StockPaperError, "short"):
                    reserve_stock_paper_order(db, symbol="SPY", side="sell", quantity=Decimal("0.5"),
                        reference_price=Decimal("100"), idempotency_key="race-key-2", source="manual_close")

    def test_a_closed_forward_experiment_row_takes_no_scheduled_or_manual_buy(self):
        from app.models import Strategy
        from app.services import forward_experiments as fx

        with Session(self.engine) as db:
            initialize_stock_paper_account(db, FakeAlpaca())
            now = datetime.now(timezone.utc)
            strategy = Strategy(name="Closed experiment row", strategy_type="rule_closed", parameters={},
                                is_active=True, current_status="paper_trading_active")
            other = Strategy(name="Open row", strategy_type="rule_open", parameters={}, is_active=True,
                             current_status="paper_trading_active")
            db.add_all([strategy, other])
            db.flush()
            signal = self.add_approved_signal(db, strategy, "SPY", "closed", now)
            open_signal = self.add_approved_signal(db, other, "QQQ", "open", now)
            db.add(RiskRule(name="closed-experiment", value={}))
            fx.close_candidate(db, {"candidate": 5, "sweep_id": "closed:vix_above_20", "strategy_id": strategy.id,
                                    "strategy_type": strategy.strategy_type, "mechanism": "rule_row"},
                               reason_kind="operator_closure", reasons=["closed for the test"], actor="test")
            db.commit()
            with ExitStack() as stack:
                for patcher in self.reserve_context(now):
                    stack.enter_context(patcher)
                stack.enter_context(patch("app.services.stock_learning_cycle.evaluate_launch_admission_prerequisites",
                                          return_value={"all": {"status": "pass"}}))
                for source in ("manual_control_room", "scheduled_paper_signal"):
                    with self.assertRaisesRegex(StockPaperError, "Forward experiment 5 is closed"):
                        reserve_stock_paper_order(db, symbol="SPY", side="buy", quantity=Decimal("0.1"),
                                                  reference_price=Decimal("100"), idempotency_key=f"closed-{source}",
                                                  source=source, signal_id=signal.id)
                # A row with no closure is untouched.
                order = reserve_stock_paper_order(db, symbol="QQQ", side="buy", quantity=Decimal("0.1"),
                                                  reference_price=Decimal("100"), idempotency_key="open-row",
                                                  source="manual_control_room", signal_id=open_signal.id)
            self.assertEqual(order.strategy_id, other.id)

    def test_pending_buys_apply_cumulative_symbol_notional_and_strategy_limits(self):
        with Session(self.engine) as db:
            initialize_stock_paper_account(db, FakeAlpaca())
            from app.models import Strategy
            now = datetime.now(timezone.utc)
            strategy = Strategy(name="Pending strategy", strategy_type="moving_average_crossover", parameters={},
                                is_active=True, current_status="paper_trading_active")
            db.add(strategy)
            db.flush()
            first_signal = self.add_approved_signal(db, strategy, "SPY", "one", now)
            second_signal = self.add_approved_signal(db, strategy, "SPY", "two", now)
            third_signal = self.add_approved_signal(db, strategy, "QQQ", "three", now)
            fourth_signal = self.add_approved_signal(db, strategy, "IWM", "four", now)
            db.add(RiskRule(name="pending-limits", value={"max_risk_per_trade": "0.02",
                "max_symbol_exposure": "0.015", "max_open_positions": 3, "max_open_positions_per_strategy": 2}))
            db.commit()
            with ExitStack() as stack:
                for patcher in self.reserve_context(now):
                    stack.enter_context(patcher)
                reserve_stock_paper_order(db, symbol="SPY", side="buy", quantity=Decimal("0.1"),
                    reference_price=Decimal("100"), idempotency_key="pending-spy-one",
                    source="manual_control_room", signal_id=first_signal.id)
                with self.assertRaisesRegex(StockPaperError, "symbol risk"):
                    reserve_stock_paper_order(db, symbol="SPY", side="buy", quantity=Decimal("0.1"),
                        reference_price=Decimal("100"), idempotency_key="pending-spy-two",
                        source="manual_control_room", signal_id=second_signal.id)
                reserve_stock_paper_order(db, symbol="QQQ", side="buy", quantity=Decimal("0.1"),
                    reference_price=Decimal("100"), idempotency_key="pending-qqq",
                    source="manual_control_room", signal_id=third_signal.id)
                with self.assertRaisesRegex(StockPaperError, "too many open positions"):
                    reserve_stock_paper_order(db, symbol="IWM", side="buy", quantity=Decimal("0.1"),
                        reference_price=Decimal("100"), idempotency_key="pending-iwm",
                        source="manual_control_room", signal_id=fourth_signal.id)

    def test_filled_and_pending_positions_count_by_strategy_and_unknown_attribution_blocks(self):
        with Session(self.engine) as db:
            initialize_stock_paper_account(db, FakeAlpaca())
            from app.models import Strategy
            from app.models.stock_paper import StockPaperAccount, StockPaperFill, StockPaperOrder, StockPaperPosition
            now = datetime.now(timezone.utc)
            strategy = Strategy(name="Owned fill strategy", strategy_type="moving_average_crossover", parameters={},
                                is_active=True, current_status="paper_trading_active")
            db.add(strategy)
            db.flush()
            signals = [self.add_approved_signal(db, strategy, symbol, symbol, now) for symbol in ("SPY", "QQQ", "IWM")]
            account = db.query(StockPaperAccount).one()
            filled = StockPaperOrder(account_id=account.id, strategy_id=strategy.id, signal_id=signals[0].id,
                client_order_id="owned-fill", broker_order_id="owned-fill-broker", symbol="SPY", side="buy",
                quantity=Decimal("1"), order_type="limit", time_in_force="day", limit_price=Decimal("100"),
                reserved_cash=Decimal("0"), status="filled", source="manual_control_room")
            db.add(filled)
            db.flush()
            db.add_all([
                StockPaperFill(account_id=account.id, order_id=filled.id, broker_activity_id="owned-fill-activity",
                    broker_order_id=filled.broker_order_id, symbol="SPY", side="buy", quantity=Decimal("1"),
                    price=Decimal("100"), fee=None, cost_known=False, filled_at=now, raw_payload={}),
                StockPaperPosition(account_id=account.id, symbol="SPY", quantity=Decimal("1"),
                    market_value=Decimal("100"), observed_at=now, raw_payload={}),
                # Its resting stop and target close this position; they are not two more.
                *(StockPaperOrder(account_id=account.id, strategy_id=strategy.id, client_order_id=f"owned-{role}",
                    broker_order_id=f"owned-{role}", symbol="SPY", side="sell", quantity=Decimal("1"),
                    order_type="limit", time_in_force="gtc", reserved_cash=Decimal("0"), status="new",
                    leg_role=role, source="manual_control_room") for role in ("stop_loss", "take_profit")),
                RiskRule(name="filled-plus-pending", value={"max_risk_per_trade": "0.02",
                    "max_open_positions": 3, "max_open_positions_per_strategy": 2}),
            ])
            db.commit()
            with ExitStack() as stack:
                for patcher in self.reserve_context(now):
                    stack.enter_context(patcher)
                reserve_stock_paper_order(db, symbol="QQQ", side="buy", quantity=Decimal("0.1"),
                    reference_price=Decimal("100"), idempotency_key="filled-pending-qqq",
                    source="manual_control_room", signal_id=signals[1].id)
                with self.assertRaisesRegex(StockPaperError, "too many open positions"):
                    reserve_stock_paper_order(db, symbol="IWM", side="buy", quantity=Decimal("0.1"),
                        reference_price=Decimal("100"), idempotency_key="filled-pending-iwm",
                        source="manual_control_room", signal_id=signals[2].id)
        with Session(self.engine) as db:
            from app.models.stock_paper import (
                StockPaperAccount, StockPaperBrokerActivity, StockPaperEquitySnapshot,
                StockPaperFill, StockPaperLedgerEvent, StockPaperOrder, StockPaperPosition,
            )
            for model in (StockPaperLedgerEvent, StockPaperEquitySnapshot, StockPaperFill,
                          StockPaperBrokerActivity, StockPaperOrder, StockPaperPosition, StockPaperAccount):
                db.query(model).delete()
            db.commit()
            initialize_stock_paper_account(db, FakeAlpaca())
            from app.models import Strategy
            from app.models.stock_paper import StockPaperAccount, StockPaperPosition
            now = datetime.now(timezone.utc)
            strategy = Strategy(name="Unknown ownership", strategy_type="rsi_mean_reversion", parameters={},
                                is_active=True, current_status="paper_trading_active")
            db.add(strategy)
            db.flush()
            signal = self.add_approved_signal(db, strategy, "QQQ", "unknown", now)
            account = db.query(StockPaperAccount).one()
            db.add(StockPaperPosition(account_id=account.id, symbol="SPY", quantity=Decimal("1"),
                market_value=Decimal("100"), observed_at=now, raw_payload={}))
            db.commit()
            with ExitStack() as stack:
                for patcher in self.reserve_context(now):
                    stack.enter_context(patcher)
                with self.assertRaisesRegex(StockPaperError, "unknown strategy attribution"):
                    reserve_stock_paper_order(db, symbol="QQQ", side="buy", quantity=Decimal("0.1"),
                        reference_price=Decimal("100"), idempotency_key="unknown-attribution",
                        source="manual_control_room", signal_id=signal.id)

    def test_generated_signal_ignores_stale_duplicate_strategy_rows(self):
        with Session(self.engine) as db:
            from app.models import Strategy, StrategySignal

            stale = Strategy(
                name="Stale duplicate strategy",
                strategy_type="moving_average_crossover",
                parameters={"window": 20},
                is_active=False,
                current_status="retired",
            )
            active = Strategy(
                name="Active duplicate strategy",
                strategy_type="moving_average_crossover",
                parameters={"window": 10},
                is_active=True,
                current_status="paper_trading_active",
            )
            db.add_all([stale, active])
            db.commit()

            generated = type(
                "GeneratedSignal",
                (),
                {
                    "action": "HOLD",
                    "probability_up": 0.5,
                    "probability_down": 0.5,
                    "confidence": 0.5,
                    "reason": "test",
                    "features": {},
                },
            )()
            observation_time = datetime(2026, 1, 2, 15, 0, tzinfo=timezone.utc)
            with patch(
                "app.services.stock_paper_ledger.trusted_history",
                return_value=(object(), "test"),
            ), patch(
                "app.services.stock_paper_ledger.trusted_intraday_observation",
                return_value={"close": 100, "exchange_timestamp": observation_time},
            ), patch(
                "app.services.stock_paper_ledger.get_strategy",
                return_value=type("StrategyStub", (), {"generate_signal": lambda *_: generated})(),
            ), patch("app.services.stock_paper_ledger._event"):
                result = create_stock_paper_signal(db, "SPY", "moving_average_crossover")

            signal = db.query(StrategySignal).one()
            self.assertEqual(result["signal_id"], signal.id)
            self.assertEqual(signal.strategy_id, active.id)

    def test_signal_bound_buy_requires_active_evidence_and_deterministic_policy(self):
        with Session(self.engine) as db:
            initialize_stock_paper_account(db, FakeAlpaca())
            from app.models import Strategy, StrategySignal, StockPaperStrategyEvidence
            now = datetime.now(timezone.utc)
            strategy = Strategy(name="Signal strategy", strategy_type="moving_average_crossover", parameters={},
                                is_active=True, current_status="paper_trading_active")
            db.add(strategy)
            db.flush()
            db.add(StockPaperStrategyEvidence(strategy_id=strategy.id, evidence_id="evidence-1", status="approved",
                verified_drawdown=Decimal("0.01"), consecutive_losses=0, observed_at=now,
                expires_at=now + timedelta(days=1), provenance={"kind": "forward_evidence"}))
            good = StrategySignal(strategy_id=strategy.id, symbol="SPY", signal_time=now, action="BUY",
                probability_up=Decimal("0.8"), probability_down=Decimal("0.2"), confidence=Decimal("0.8"), features={})
            db.add(good)
            db.commit()
            with patch("app.services.stock_paper_ledger.session_bounds", return_value=session_window_around(now)), \
                 patch("app.services.stock_paper_ledger.feed_status", return_value={"status": "ready"}), \
                 patch("app.services.stock_paper_ledger._validate_reference_price"):
                order = reserve_stock_paper_order(db, symbol="SPY", side="buy", quantity=Decimal("0.01"),
                    reference_price=Decimal("100"), idempotency_key="signal-buy-1", source="manual_control_room", signal_id=good.id)
                self.assertEqual(order.signal_id, good.id)
                strategy.current_status = "paused"
                db.commit()
                with self.assertRaisesRegex(StockPaperError, "not active"):
                    dispatch_reserved_order(db, order.id, FakeAlpaca())
                self.assertEqual(order.status, "reserved")
                strategy.current_status = "paper_trading_active"
                db.commit()
                low = StrategySignal(strategy_id=strategy.id, symbol="SPY", signal_time=now, action="BUY",
                    confidence=Decimal("0.1"), features={})
                db.add(low)
                db.commit()
                with self.assertRaisesRegex(StockPaperError, "Confidence"):
                    reserve_stock_paper_order(db, symbol="SPY", side="buy", quantity=Decimal("1"),
                        reference_price=Decimal("100"), idempotency_key="signal-buy-low", source="manual_control_room", signal_id=low.id)
                strategy.current_status = "paused"
                db.commit()
                with self.assertRaisesRegex(StockPaperError, "not active"):
                    reserve_stock_paper_order(db, symbol="SPY", side="buy", quantity=Decimal("1"),
                        reference_price=Decimal("100"), idempotency_key="signal-buy-paused", source="manual_control_room", signal_id=low.id)
                strategy.current_status = "paper_trading_active"
                db.query(StockPaperStrategyEvidence).filter_by(strategy_id=strategy.id).one().verified_drawdown = Decimal("0.5")
                drawdown_signal = StrategySignal(strategy_id=strategy.id, symbol="SPY", signal_time=now, action="BUY",
                    confidence=Decimal("0.8"), features={})
                db.add(drawdown_signal)
                db.commit()
                with self.assertRaisesRegex(StockPaperError, "drawdown"):
                    reserve_stock_paper_order(db, symbol="SPY", side="buy", quantity=Decimal("1"),
                        reference_price=Decimal("100"), idempotency_key="signal-buy-drawdown", source="manual_control_room", signal_id=drawdown_signal.id)


class StockPaperRecoveryTests(unittest.TestCase):
    def setUp(self):
        self.active_broker_patch = patch.object(
            settings,
            "active_paper_broker",
            "alpaca_paper",
        )
        self.active_broker_patch.start()
        self.account_binding_patch = patch.object(settings, "paper_broker_account_id", "")
        self.account_binding_patch.start()
        self.tmp = tempfile.TemporaryDirectory()
        self.engine = create_engine("sqlite:///" + str(Path(self.tmp.name) / "recovery.sqlite"))
        Base.metadata.create_all(self.engine)

    def tearDown(self):
        self.engine.dispose()
        self.tmp.cleanup()
        self.account_binding_patch.stop()
        self.active_broker_patch.stop()

    def test_recovery_evidence_export_is_identifier_only_and_digest_bound(self):
        observed = datetime(2026, 1, 2, 15, 0, tzinfo=timezone.utc)
        account_payload = {
            **StockPaperLedgerTests.account_payload(),
            "id": "broker-account",
            "api_key": "must-not-be-exported",
        }
        activity_payload = {
            "id": "broker-activity-1",
            "activity_type": "FILL",
            "order_id": "broker-order-1",
            "symbol": "SPY",
            "side": "buy",
            "qty": "1",
            "price": "100",
            "commission": "0.10",
            "transaction_time": observed.isoformat(),
            "APCA-API-SECRET-KEY": "must-not-be-exported",
        }
        with Session(self.engine) as db:
            account = StockPaperAccount(
                broker="alpaca_paper",
                broker_account_id="broker-account",
                currency="USD",
                cash=Decimal("1000"),
                buying_power=Decimal("2000"),
                equity=Decimal("1000"),
                last_equity=Decimal("999"),
                status="reconciled",
                costs_known=True,
                accounting_verified=True,
                reconciliation_required=False,
                raw_payload=account_payload,
                last_reconciled_at=observed,
            )
            db.add(account)
            db.flush()
            order = StockPaperOrder(
                account_id=account.id,
                client_order_id="client-order-1",
                broker_order_id="broker-order-1",
                symbol="SPY",
                side="buy",
                quantity=Decimal("1"),
                order_type="market",
                time_in_force="day",
                reserved_cash=Decimal("0"),
                status="filled",
                source="broker_import",
                raw_payload={"id": "broker-order-1", "api_key": "must-not-be-exported"},
            )
            db.add(order)
            db.flush()
            db.add_all([
                StockPaperPosition(
                    account_id=account.id,
                    symbol="SPY",
                    quantity=Decimal("1"),
                    average_entry_price=Decimal("100"),
                    current_price=Decimal("101"),
                    market_value=Decimal("101"),
                    cost_basis=Decimal("100"),
                    unrealized_pl=Decimal("1"),
                    observed_at=observed,
                    raw_payload={"symbol": "SPY", "current_price": "101"},
                ),
                StockPaperBrokerActivity(
                    account_id=account.id,
                    broker_activity_id="broker-activity-1",
                    activity_type="FILL",
                    occurred_at=observed,
                    raw_payload=activity_payload,
                ),
                StockPaperFill(
                    account_id=account.id,
                    order_id=order.id,
                    broker_activity_id="broker-activity-1",
                    broker_order_id="broker-order-1",
                    symbol="SPY",
                    side="buy",
                    quantity=Decimal("1"),
                    price=Decimal("100"),
                    fee=Decimal("0.10"),
                    cost_known=True,
                    filled_at=observed,
                    raw_payload=activity_payload,
                ),
                StockPaperEquitySnapshot(
                    account_id=account.id,
                    cash=Decimal("1000"),
                    equity=Decimal("1000"),
                    last_equity=Decimal("999"),
                    buying_power=Decimal("2000"),
                    observed_at=observed,
                    source="alpaca_paper",
                    raw_payload={"cash": "1000", "credential": "must-not-be-exported"},
                ),
            ])
            db.add(StockPaperRecoveryState(
                id=1,
                status="resumable",
                accounting_review_required=True,
                accounting_reviewed_at=observed,
                accounting_reviewed_by="operator-test",
                accounting_review_reason="Reviewed broker evidence",
                updated_by="operator-test",
            ))
            db.commit()

            initial = recovery_evidence(db)
            state = db.get(StockPaperRecoveryState, 1)
            expected_digest = _accounting_review_digest(account, db)
            state.accounting_review_digest = expected_digest
            db.commit()
            result = recovery_evidence(db)

            self.assertEqual(result["proof_digest_status"], "current")
            self.assertIsNone(initial["proof_digest"])
            self.assertEqual(result["accounting_review_digest"], expected_digest)
            self.assertEqual(result["evidence_identifiers"]["broker_account_id"], "broker-account")
            self.assertEqual(result["evidence_identifiers"]["broker_activity_ids"], ["broker-activity-1"])
            self.assertEqual(result["evidence_identifiers"]["broker_order_ids"], ["broker-order-1"])
            self.assertEqual(result["evidence_identifiers"]["client_order_ids"], ["client-order-1"])
            self.assertEqual(result["broker_evidence"]["fills"][0]["broker_activity_id"], "broker-activity-1")
            self.assertEqual(result["reconciliation"]["snapshot_database_id"], 1)
            serialized = json.dumps(result)
            self.assertNotIn("must-not-be-exported", serialized)
            self.assertNotIn("APCA-API-SECRET-KEY", serialized)
            self.assertNotIn('"cash"', serialized)
            self.assertNotIn("unrealized_pl", serialized)
            self.assertNotIn('"fee"', serialized)

    def test_independent_watchdog_pauses_when_monitor_evidence_is_missing(self):
        from app.models import StockPaperRecoveryState

        with Session(self.engine) as db:
            result = run_stock_watchdog(db)
            self.assertEqual(result["status"], "paused")
            state = db.get(StockPaperRecoveryState, 1)
            self.assertEqual(state.status, "cooldown")
            self.assertIn("heartbeat", state.pause_reason)

    def test_watchdog_pauses_on_future_dated_readiness_evidence(self):
        from app.services.stock_recovery import _state

        with patch("app.services.stock_recovery._now", return_value=RECOVERY_TEST_NOW), Session(self.engine) as db:
            initialize_stock_paper_account(db, FakeAlpaca())
            account = db.query(StockPaperAccount).one()
            state = _state(db)
            future = RECOVERY_TEST_NOW + timedelta(minutes=1)
            account.last_reconciled_at = future
            state.last_monitor_heartbeat_at = future
            db.commit()

            result = run_stock_watchdog(db)

            self.assertEqual(result["status"], "paused")
            self.assertIn("broker reconciliation heartbeat is future-dated", result["reasons"])
            self.assertIn("continuous monitor heartbeat is future-dated", result["reasons"])

    def test_watchdog_tolerates_a_heartbeat_written_seconds_after_its_clock_read(self):
        from app.services.stock_recovery import _state

        with patch("app.services.stock_recovery._now", return_value=RECOVERY_TEST_NOW), Session(self.engine) as db:
            initialize_stock_paper_account(db, FakeAlpaca())
            account = db.query(StockPaperAccount).one()
            state = _state(db)
            account.last_reconciled_at = RECOVERY_TEST_NOW + timedelta(seconds=5)
            state.last_monitor_heartbeat_at = RECOVERY_TEST_NOW
            db.commit()

            result = run_stock_watchdog(db)

            self.assertEqual(result["status"], "clear")
            self.assertEqual(result["reasons"], [])

    def test_watchdog_reads_its_clock_after_waiting_for_the_recovery_lock(self):
        # 2026-11-04 18:12: the watchdog read its clock, waited over 30 s for the
        # recovery row lock while reconciliation wrote a newer heartbeat, then
        # paused on a "future-dated" heartbeat.
        from app.services import stock_recovery
        from app.services.stock_recovery import _state

        with Session(self.engine) as db:
            initialize_stock_paper_account(db, FakeAlpaca())
            account = db.query(StockPaperAccount).one()
            state = _state(db)
            state.last_monitor_heartbeat_at = RECOVERY_TEST_NOW + timedelta(seconds=90)
            db.commit()
            clock = {"now": RECOVERY_TEST_NOW}
            real_state = stock_recovery._state

            def slow_lock(session, **kwargs):
                row = real_state(session, **kwargs)
                clock["now"] = RECOVERY_TEST_NOW + timedelta(seconds=95)  # the 95 s lock wait
                account.last_reconciled_at = RECOVERY_TEST_NOW + timedelta(seconds=90)
                return row

            with patch.object(stock_recovery, "_state", side_effect=slow_lock), \
                 patch.object(stock_recovery, "_now", side_effect=lambda: clock["now"]):
                result = run_stock_watchdog(db)

            self.assertEqual(result["reasons"], [])
            self.assertEqual(result["status"], "clear")

    def test_resume_requires_cooldown_and_fresh_monitoring_evidence(self):
        with Session(self.engine) as db:
            initialize_stock_paper_account(db, FakeAlpaca())
            run_stock_watchdog(db)
            with self.assertRaises(StockPaperError):
                resume_stock_paper_after_revalidation(db, actor="operator-test", reason="Retry after recovery evidence")

    def test_clean_reconciliation_clears_only_watchdog_halt_for_v2(self):
        from app.models import RiskRule

        with Session(self.engine) as db:
            db.add(RiskRule(name="watchdog-recovery-risk", value={"kill_switch_enabled": False}))
            db.commit()
            initialize_stock_paper_account(db, FakeAlpaca(), activity_contract="alpaca-activities-v2")
            run_stock_watchdog(db)
            result = reconcile_stock_paper_account(db, FakeAlpaca())

            account = db.query(StockPaperAccount).one()
            state = db.query(StockPaperRecoveryState).one()
            rules = db.query(RiskRule).filter(RiskRule.is_active.is_(True)).one()
            self.assertEqual(result["status"], "reconciled")
            self.assertEqual(account.status, "reconciled")
            self.assertFalse(account.reconciliation_required)
            self.assertEqual(state.status, "revalidation_required")
            self.assertTrue(rules.value["kill_switch_enabled"])
            self.assertFalse(account.accounting_verified)
            self.assertFalse(account.costs_known)
            state.cooldown_until = datetime.now(timezone.utc) - timedelta(minutes=1)
            db.commit()
            with self.assertRaisesRegex(StockPaperError, "Complete broker accounting"):
                resume_stock_paper_after_revalidation(
                    db, actor="operator-test", reason="Review fresh watchdog evidence"
                )

    def _transient_pause(self, db, *, prior_status="resumable", kill_switch=False):
        from app.services.stock_recovery import _state

        db.add(RiskRule(name="transient-heartbeat-risk", value={"kill_switch_enabled": kill_switch}))
        db.commit()
        initialize_stock_paper_account(db, FakeAlpaca(), activity_contract="alpaca-activities-v2")
        account = db.query(StockPaperAccount).one()
        state = _state(db)
        now = datetime.now(timezone.utc)
        state.status = prior_status
        state.last_monitor_heartbeat_at = now
        account.last_reconciled_at = now - timedelta(minutes=15)
        db.commit()
        result = run_stock_watchdog(db)
        self.assertEqual(result["reasons"], ["broker reconciliation heartbeat is stale"])
        db.query(StockPaperRecoveryState).one().last_monitor_heartbeat_at = datetime.now(timezone.utc)
        db.commit()

    def test_fresh_reconciliation_restores_a_transient_heartbeat_pause_on_a_flat_account(self):
        from app.models import StockPaperRecoveryEvent

        with Session(self.engine) as db:
            self._transient_pause(db)
            self.assertEqual(db.query(StockPaperRecoveryState).one().status, "cooldown")
            self.assertTrue(db.query(RiskRule).one().value["kill_switch_enabled"])

            reconcile_stock_paper_account(db, FakeAlpaca())

            state = db.query(StockPaperRecoveryState).one()
            self.assertEqual(state.status, "resumable")
            self.assertIsNone(state.cooldown_until)
            self.assertFalse(db.query(RiskRule).one().value["kill_switch_enabled"])
            self.assertEqual(db.query(StockPaperAccount).one().status, "reconciled")
            self.assertEqual(db.query(StockPaperRecoveryEvent).filter_by(action="automatic_restore").count(), 1)

    def test_transient_heartbeat_pause_needs_operator_when_not_previously_armed(self):
        with Session(self.engine) as db:
            self._transient_pause(db, prior_status="revalidation_required")
            reconcile_stock_paper_account(db, FakeAlpaca())
            self.assertEqual(db.query(StockPaperRecoveryState).one().status, "revalidation_required")
            self.assertTrue(db.query(RiskRule).one().value["kill_switch_enabled"])

    def test_transient_heartbeat_pause_needs_operator_when_kill_switch_was_on(self):
        with Session(self.engine) as db:
            self._transient_pause(db, kill_switch=True)
            reconcile_stock_paper_account(db, FakeAlpaca())
            self.assertEqual(db.query(StockPaperRecoveryState).one().status, "revalidation_required")

    def test_transient_heartbeat_pause_is_not_restored_with_an_open_position(self):
        from app.services.stock_recovery import restore_after_transient_heartbeat_pause

        with Session(self.engine) as db:
            self._transient_pause(db)
            account = db.query(StockPaperAccount).one()
            account.last_reconciled_at = datetime.now(timezone.utc)
            db.add(StockPaperPosition(account_id=account.id, symbol="SPY", quantity=Decimal("1"),
                                      average_entry_price=Decimal("100"), market_value=Decimal("100"),
                                      observed_at=datetime.now(timezone.utc), raw_payload={}))
            db.commit()
            self.assertFalse(restore_after_transient_heartbeat_pause(db, account))
            self.assertEqual(db.query(StockPaperRecoveryState).one().status, "cooldown")

    def test_research_only_cost_policy_allows_paper_recovery_without_claiming_costs(self):
        from app.models import StockPaperRecoveryEvent

        with patch("app.services.stock_recovery._paper_research_policy_ready", return_value=True), \
             patch("app.services.stock_recovery._fresh_monitoring_is_clear", return_value=(True, "fresh test evidence")), \
             patch("app.services.stock_recovery._now", return_value=RECOVERY_TEST_NOW), \
             Session(self.engine) as db:
            db.add(RiskRule(name="research-policy-risk", value={"kill_switch_enabled": True, "paper_only": True}))
            db.commit()
            initialize_stock_paper_account(db, FakeAlpaca(), activity_contract="alpaca-activities-v2")
            run_stock_watchdog(db)
            reconcile_stock_paper_account(db, FakeAlpaca())
            state = db.query(StockPaperRecoveryState).one()
            state.cooldown_until = RECOVERY_TEST_NOW - timedelta(minutes=1)
            state.accounting_review_required = True
            db.commit()

            resumed = resume_stock_paper_after_revalidation(
                db, actor="operator-test", reason="Approve paper research policy"
            )

            account = db.query(StockPaperAccount).one()
            self.assertEqual(resumed["status"], "resumable")
            self.assertFalse(account.accounting_verified)
            self.assertFalse(account.costs_known)
            self.assertFalse(db.query(StockPaperRecoveryState).one().accounting_review_required)
            event = db.query(StockPaperRecoveryEvent).filter_by(action="resume").one()
            self.assertEqual(event.payload["cost_policy"], "research_only")
            self.assertFalse(event.payload["all_in_costs_verified"])

    def test_clean_reconciliation_clears_only_transient_provider_halt_for_v2(self):
        with Session(self.engine) as db:
            initialize_stock_paper_account(db, FakeAlpaca(), activity_contract="alpaca-activities-v2")
            account = db.query(StockPaperAccount).one()
            account.status = "halted"
            account.halt_reason = "Alpaca paper broker is unavailable or returned invalid data"
            db.commit()

            result = reconcile_stock_paper_account(db, FakeAlpaca())

            account = db.query(StockPaperAccount).one()
            self.assertEqual(result["status"], "reconciled")
            self.assertEqual(account.status, "reconciled")
            self.assertIsNone(account.halt_reason)
            self.assertFalse(account.accounting_verified)
            self.assertFalse(account.costs_known)

    def test_monitoring_evidence_must_follow_current_pause_and_accounting_halt(self):
        from app.models import StockMonitoringSnapshot, StockPaperRecoveryEvent
        from app.models.stock_paper import StockPaperAccount
        from app.services.stock_recovery import recovery_status

        pause_at = RECOVERY_TEST_NOW - timedelta(minutes=20)
        halt_at = RECOVERY_TEST_NOW - timedelta(minutes=10)
        with patch("app.services.stock_recovery._now", new=DeterministicRecoveryClock(RECOVERY_TEST_NOW)), Session(self.engine) as db:
            initialize_stock_paper_account(db, FakeAlpaca())
            enter_stock_recovery(db, reason="Monitoring boundary test", actor="watchdog")
            pause_event = db.query(StockPaperRecoveryEvent).filter_by(action="pause").order_by(StockPaperRecoveryEvent.id.desc()).one()
            pause_event.created_at = pause_at
            account = db.query(StockPaperAccount).one()
            account.status = "reconciled"
            account.reconciliation_required = False
            account.halted_at = pause_at
            recovery_state = db.query(StockPaperRecoveryState).one()
            recovery_state.cooldown_until = RECOVERY_TEST_NOW - timedelta(minutes=1)
            db.commit()

            db.add(StockMonitoringSnapshot(
                monitor_key="stock_continuous_monitor",
                status="clear",
                generated_at=pause_at - timedelta(seconds=1),
                checks=[],
                actions=[],
                source="test",
            ))
            db.commit()
            with self.assertRaisesRegex(StockPaperError, "generated before the current recovery pause"):
                resume_stock_paper_after_revalidation(db, actor="operator-test", reason="Reject stale monitoring evidence")
            status = recovery_status(db)
            self.assertIn("generated before the current recovery pause", status["last_monitoring_preflight"]["reason"])

            # A clear snapshot after the pause still cannot satisfy a later
            # broker-account halt boundary.
            account.halted_at = halt_at
            db.add(StockMonitoringSnapshot(
                monitor_key="stock_continuous_monitor",
                status="clear",
                generated_at=pause_at + timedelta(minutes=5),
                checks=[],
                actions=[],
                source="test",
            ))
            db.commit()
            with self.assertRaisesRegex(StockPaperError, "generated before the current recovery pause"):
                resume_stock_paper_after_revalidation(db, actor="operator-test", reason="Reject pre-halt monitoring evidence")
            self.assertGreaterEqual(
                db.query(StockPaperRecoveryEvent).filter_by(action="monitoring_preflight", status="blocked").count(),
                2,
            )

            db.add(StockMonitoringSnapshot(
                monitor_key="stock_continuous_monitor",
                status="clear",
                generated_at=halt_at + timedelta(seconds=1),
                checks=[],
                actions=[],
                source="test",
            ))
            db.commit()
            resumed = resume_stock_paper_after_revalidation(db, actor="operator-test", reason="Accept fresh monitoring evidence")
            self.assertEqual(resumed["status"], "resumable")

    def test_partial_feed_gap_warning_does_not_block_resume_but_breach_does(self):
        from app.models import StockMonitoringSnapshot, StockPaperRecoveryEvent
        from app.services.stock_recovery import _fresh_monitoring_is_clear

        pause_at = RECOVERY_TEST_NOW - timedelta(minutes=20)
        with Session(self.engine) as db:
            initialize_stock_paper_account(db, FakeAlpaca())
            enter_stock_recovery(db, reason="Partial feed gap test", actor="watchdog")
            pause_event = db.query(StockPaperRecoveryEvent).filter_by(action="pause").order_by(StockPaperRecoveryEvent.id.desc()).one()
            pause_event.created_at = pause_at
            account = db.query(StockPaperAccount).one()
            account.halted_at = pause_at
            db.commit()

            def snapshot(status, minutes_ago):
                db.add(StockMonitoringSnapshot(
                    monitor_key="stock_continuous_monitor",
                    status=status,
                    generated_at=RECOVERY_TEST_NOW - timedelta(minutes=minutes_ago),
                    checks=[{"key": "data.freshness_provenance", "status": status,
                             "details": {"failures": {"DIA": "stale", "ABBV": "incomplete"}}}],
                    actions=[],
                    source="test",
                ))
                db.commit()

            snapshot("warning", 2)
            self.assertEqual(_fresh_monitoring_is_clear(db, RECOVERY_TEST_NOW)[0], True)
            snapshot("breach", 1)
            self.assertEqual(_fresh_monitoring_is_clear(db, RECOVERY_TEST_NOW)[0], False)

    def test_recovery_status_projects_later_clear_monitoring_evidence(self):
        from app.models import StockMonitoringSnapshot, StockPaperRecoveryEvent
        from app.models.stock_paper import StockPaperAccount
        from app.services.stock_recovery import recovery_status

        pause_at = RECOVERY_TEST_NOW - timedelta(minutes=20)
        blocked_at = RECOVERY_TEST_NOW - timedelta(minutes=5)
        # The projection must see evidence generated after the blocked
        # preflight's checked_at timestamp, not merely after its database row.
        clear_at = RECOVERY_TEST_NOW + timedelta(minutes=1)
        with patch("app.services.stock_recovery._now", new=DeterministicRecoveryClock(RECOVERY_TEST_NOW)), Session(self.engine) as db:
            initialize_stock_paper_account(db, FakeAlpaca())
            enter_stock_recovery(db, reason="Monitoring status changed", actor="watchdog")
            pause_event = db.query(StockPaperRecoveryEvent).filter_by(action="pause").order_by(StockPaperRecoveryEvent.id.desc()).one()
            pause_event.created_at = pause_at
            account = db.query(StockPaperAccount).one()
            account.status = "reconciled"
            account.reconciliation_required = False
            account.halted_at = pause_at
            state = db.query(StockPaperRecoveryState).one()
            state.cooldown_until = RECOVERY_TEST_NOW - timedelta(minutes=1)
            db.add(StockMonitoringSnapshot(
                monitor_key="stock_continuous_monitor",
                status="warning",
                generated_at=RECOVERY_TEST_NOW - timedelta(minutes=2),
                checks=[{"status": "warning"}],
                actions=[],
                source="test",
            ))
            db.commit()
            with self.assertRaisesRegex(StockPaperError, "not clear"):
                resume_stock_paper_after_revalidation(db, actor="operator-test", reason="Record blocked monitoring evidence")

            blocked = db.query(StockPaperRecoveryEvent).filter_by(
                action="monitoring_preflight",
                status="blocked",
            ).order_by(StockPaperRecoveryEvent.id.desc()).one()
            blocked.created_at = blocked_at
            db.add(StockMonitoringSnapshot(
                monitor_key="stock_continuous_monitor",
                status="clear",
                generated_at=clear_at,
                checks=[],
                actions=[],
                source="continuous_monitor",
            ))
            db.commit()

            projected = recovery_status(db)
            self.assertEqual(projected["last_monitoring_preflight"]["status"], "clear")
            self.assertEqual(projected["last_monitoring_preflight"]["actor"], "continuous_monitor")
            self.assertEqual(projected["last_monitoring_preflight"]["payload"]["checked_at"], clear_at.isoformat())
            self.assertGreater(clear_at, blocked.created_at.replace(tzinfo=timezone.utc))

    def test_repeated_recovery_attempt_requires_monitoring_after_new_pause(self):
        from app.models import StockMonitoringSnapshot, StockPaperRecoveryEvent
        from app.models.stock_paper import StockPaperAccount

        first_pause_at = RECOVERY_TEST_NOW - timedelta(minutes=8)
        second_pause_at = RECOVERY_TEST_NOW - timedelta(minutes=4)
        with patch("app.services.stock_recovery._now", new=DeterministicRecoveryClock(RECOVERY_TEST_NOW)), Session(self.engine) as db:
            initialize_stock_paper_account(db, FakeAlpaca())
            enter_stock_recovery(db, reason="First recovery attempt", actor="watchdog")
            first_pause = db.query(StockPaperRecoveryEvent).filter_by(action="pause").order_by(StockPaperRecoveryEvent.id.desc()).one()
            first_pause.created_at = first_pause_at
            account = db.query(StockPaperAccount).one()
            account.status = "reconciled"
            account.reconciliation_required = False
            account.halted_at = first_pause_at
            recovery_state = db.query(StockPaperRecoveryState).one()
            recovery_state.cooldown_until = RECOVERY_TEST_NOW - timedelta(minutes=1)
            db.add(StockMonitoringSnapshot(
                monitor_key="stock_continuous_monitor",
                status="clear",
                generated_at=first_pause_at + timedelta(seconds=1),
                checks=[],
                actions=[],
                source="test",
            ))
            db.commit()
            self.assertEqual(
                resume_stock_paper_after_revalidation(db, actor="operator-test", reason="Accept first recovery evidence")["status"],
                "resumable",
            )

            enter_stock_recovery(db, reason="Second recovery attempt", actor="watchdog")
            second_pause = db.query(StockPaperRecoveryEvent).filter_by(action="pause").order_by(StockPaperRecoveryEvent.id.desc()).first()
            second_pause.created_at = second_pause_at
            account.status = "reconciled"
            account.reconciliation_required = False
            account.halted_at = second_pause_at
            recovery_state.cooldown_until = RECOVERY_TEST_NOW - timedelta(minutes=1)
            db.commit()
            with self.assertRaisesRegex(StockPaperError, "generated before the current recovery pause"):
                resume_stock_paper_after_revalidation(db, actor="operator-test", reason="Reject evidence from prior pause")

            db.add(StockMonitoringSnapshot(
                monitor_key="stock_continuous_monitor",
                status="clear",
                generated_at=account.halted_at + timedelta(seconds=1),
                checks=[],
                actions=[],
                source="test",
            ))
            db.commit()
            self.assertEqual(
                resume_stock_paper_after_revalidation(db, actor="operator-test", reason="Accept evidence after second pause")["status"],
                "resumable",
            )

    def test_unexplained_residual_cannot_be_cleared_by_manual_accounting_review(self):
        from app.models import StockPaperRecoveryState
        from app.models.stock_paper import StockPaperAccount
        residual = FakeAlpaca(account=StockPaperLedgerTests.account_payload(cash="999", equity="999", last_equity="999"))
        with Session(self.engine) as db:
            initialize_stock_paper_account(db, FakeAlpaca())
            reconcile_stock_paper_account(db, residual)
            state = db.get(StockPaperRecoveryState, 1)
            self.assertTrue(state.accounting_review_required)
            enter_stock_recovery(db, reason="Residual requires controlled recovery", actor="watchdog")
            state.cooldown_until = datetime.now(timezone.utc) - timedelta(minutes=1)
            account = db.query(StockPaperAccount).one()
            account.status = "reconciled"
            account.reconciliation_required = False
            with self.assertRaisesRegex(StockPaperError, "accounting review"):
                resume_stock_paper_after_revalidation(db, actor="admin-test", reason="Review recovery gates")
            reviewed = acknowledge_stock_paper_accounting_review(
                db,
                actor="operator-test",
                reason="Reviewed the matching Alpaca account snapshot and activity history",
                confirm_residual_review=True,
            )
            self.assertEqual(reviewed["account_status"], "reconciled")
            self.assertTrue(db.query(StockPaperRecoveryState).one().accounting_review_required)
            self.assertTrue(db.query(StockPaperAccount).one().unexplained_residual)
            with self.assertRaisesRegex(StockPaperError, "accounting review"):
                resume_stock_paper_after_revalidation(db, actor="admin-test", reason="Review recovery gates again")

    def test_late_known_commission_automatically_reviews_and_requires_operator_resume(self):
        from app.models import StockPaperRecoveryState
        from app.models.stock_paper import StockPaperAccount

        transaction_time = (datetime.now(timezone.utc) + timedelta(minutes=1)).isoformat()
        fill_without_fee = {
            "id": "late-fee-fill",
            "activity_type": "FILL",
            "order_id": "broker-order-late-fee",
            "symbol": "SPY",
            "side": "buy",
            "qty": "1",
            "price": "100",
            "transaction_time": transaction_time,
        }
        fill_with_fee = {**fill_without_fee, "commission": "1"}
        residual_account = FakeAlpaca(
            positions=[{"symbol": "SPY", "qty": "1", "market_value": "100"}],
            activities=[fill_without_fee],
            account=StockPaperLedgerTests.account_payload(cash="899", equity="999", last_equity="999"),
        )
        enriched_account = FakeAlpaca(
            positions=[{"symbol": "SPY", "qty": "1", "market_value": "100"}],
            activities=[fill_with_fee],
            account=StockPaperLedgerTests.account_payload(cash="899", equity="999", last_equity="999"),
        )
        with Session(self.engine) as db:
            initialize_stock_paper_account(db, FakeAlpaca())
            first = reconcile_stock_paper_account(db, residual_account)
            self.assertEqual(first["status"], "halted")
            self.assertTrue(first["account"]["unexplained_residual"])

            second = reconcile_stock_paper_account(db, enriched_account)
            direct_waiting = attempt_automatic_stock_recovery(
                db,
                candidate=True,
                evidence={"enriched_activity_ids": ["late-fee-fill"]},
            )
            self.assertEqual(second["automatic_recovery"]["status"], "waiting")
            self.assertEqual(direct_waiting["status"], "waiting")
            self.assertEqual(second["automatic_recovery"], direct_waiting)
            self.assertEqual(set(second["automatic_recovery"]), {"status", "reason"})
            self.assertEqual(set(direct_waiting), {"status", "reason"})
            self.assertTrue(second["costs_known"])
            state = db.query(StockPaperRecoveryState).one()
            account = db.query(StockPaperAccount).one()
            self.assertFalse(state.accounting_review_required)
            self.assertEqual(state.accounting_reviewed_by, "stock_recovery_automation")
            self.assertEqual(state.status, "cooldown")
            self.assertFalse(account.unexplained_residual)
            self.assertEqual(account.status, "reconciled")

            state.cooldown_until = datetime.now(timezone.utc) - timedelta(minutes=1)
            db.commit()
            with patch("app.services.stock_recovery._fresh_monitoring_is_clear", return_value=(True, "clear")):
                third = reconcile_stock_paper_account(db, enriched_account)
                direct_awaiting = attempt_automatic_stock_recovery(
                    db,
                    candidate=True,
                    evidence={"enriched_activity_ids": ["late-fee-fill"]},
                )
            self.assertEqual(third["automatic_recovery"]["status"], "awaiting_operator_revalidation")
            self.assertEqual(direct_awaiting["status"], "awaiting_operator_revalidation")
            self.assertEqual(third["automatic_recovery"], direct_awaiting)
            self.assertEqual(set(third["automatic_recovery"]), {"status", "reason"})
            self.assertEqual(set(direct_awaiting), {"status", "reason"})
            self.assertEqual(db.query(StockPaperRecoveryState).one().status, "cooldown")
            self.assertEqual(db.query(StockPaperAccount).one().status, "reconciled")

            with patch("app.services.stock_recovery._fresh_monitoring_is_clear", return_value=(True, "clear")):
                resumed = resume_stock_paper_after_revalidation(db, actor="admin-test", reason="Approve fresh broker and monitor evidence")
            self.assertEqual(resumed["status"], "resumable")
            self.assertEqual(db.query(StockPaperRecoveryState).one().status, "resumable")

            with patch("app.services.stock_recovery._fresh_monitoring_is_clear", return_value=(True, "clear")):
                repeated = reconcile_stock_paper_account(db, enriched_account)
            direct_already_resumed = attempt_automatic_stock_recovery(
                db,
                candidate=True,
                evidence={"enriched_activity_ids": ["late-fee-fill"]},
            )
            self.assertEqual(repeated["automatic_recovery"]["status"], "already_resumed")
            self.assertEqual(direct_already_resumed["status"], "already_resumed")
            self.assertEqual(repeated["automatic_recovery"], direct_already_resumed)
            self.assertEqual(set(repeated["automatic_recovery"]), {"status"})
            self.assertEqual(set(direct_already_resumed), {"status"})
            self.assertTrue(repeated["costs_known"])
            self.assertEqual(db.query(StockPaperRecoveryState).one().status, "resumable")

    def test_automatic_recovery_rejects_monitoring_snapshot_before_pause_boundary(self):
        from app.models import Notification, StockMonitoringSnapshot, StockPaperRecoveryEvent
        from app.models.stock_paper import StockPaperAccount

        transaction_time = RECOVERY_TEST_NOW.isoformat()
        fill_without_fee = {
            "id": "automatic-boundary-fill",
            "activity_type": "FILL",
            "order_id": "broker-order-automatic-boundary",
            "symbol": "SPY",
            "side": "buy",
            "qty": "1",
            "price": "100",
            "transaction_time": transaction_time,
        }
        residual_account = FakeAlpaca(
            positions=[{"symbol": "SPY", "qty": "1", "market_value": "100"}],
            activities=[fill_without_fee],
            account=StockPaperLedgerTests.account_payload(cash="899", equity="999", last_equity="999"),
        )
        enriched_account = FakeAlpaca(
            positions=[{"symbol": "SPY", "qty": "1", "market_value": "100"}],
            activities=[{**fill_without_fee, "commission": "1"}],
            account=StockPaperLedgerTests.account_payload(cash="899", equity="999", last_equity="999"),
        )

        pause_at = RECOVERY_TEST_NOW - timedelta(minutes=20)
        halt_at = RECOVERY_TEST_NOW - timedelta(minutes=10)
        with patch("app.services.stock_recovery._now", new=DeterministicRecoveryClock(RECOVERY_TEST_NOW)), Session(self.engine) as db:
            initialize_stock_paper_account(db, FakeAlpaca())
            self.assertEqual(reconcile_stock_paper_account(db, residual_account)["status"], "halted")

            # The first accounting-review attempt creates its own blocked
            # notification. Resolve it here so the monitoring block below is
            # asserted as a newly persisted automatic-recovery notice.
            accounting_notice = db.query(Notification).filter_by(source="stock_recovery_automation").one()
            accounting_notice.status = "resolved"
            account = db.query(StockPaperAccount).one()
            account.halted_at = pause_at
            db.add(StockMonitoringSnapshot(
                monitor_key="stock_continuous_monitor",
                status="clear",
                generated_at=pause_at - timedelta(seconds=1),
                checks=[],
                actions=[],
                source="test",
            ))
            db.commit()

            waiting = reconcile_stock_paper_account(db, enriched_account)
            self.assertEqual(waiting["automatic_recovery"]["status"], "waiting")

            pause_event = db.query(StockPaperRecoveryEvent).filter_by(action="pause").order_by(StockPaperRecoveryEvent.id.desc()).one()
            pause_event.created_at = pause_at
            state = db.query(StockPaperRecoveryState).one()
            account = db.query(StockPaperAccount).one()
            account.halted_at = pause_at
            state.cooldown_until = RECOVERY_TEST_NOW - timedelta(minutes=1)
            db.commit()

            blocked = attempt_automatic_stock_recovery(
                db,
                candidate=True,
                evidence={"enriched_activity_ids": ["automatic-boundary-fill"]},
            )
            self.assertEqual(blocked["status"], "blocked")
            self.assertIn("generated before the current recovery pause", blocked["reason"])
            self.assertEqual(db.query(StockPaperAccount).one().status, "halted")

            preflight = db.query(StockPaperRecoveryEvent).filter_by(
                action="monitoring_preflight",
                status="blocked",
                actor="stock_recovery_automation",
            ).one()
            self.assertIn("generated before the current recovery pause", preflight.reason)
            notice = db.query(Notification).filter_by(
                source="stock_recovery_automation",
                status="open",
            ).one()
            self.assertIn("generated before the current recovery pause", notice.message)

            state.cooldown_until = RECOVERY_TEST_NOW - timedelta(minutes=1)
            account = db.query(StockPaperAccount).one()
            account.halted_at = halt_at
            db.add(StockMonitoringSnapshot(
                monitor_key="stock_continuous_monitor",
                status="clear",
                generated_at=halt_at + timedelta(seconds=1),
                checks=[],
                actions=[],
                source="test",
            ))
            db.commit()

            allowed = attempt_automatic_stock_recovery(
                db,
                candidate=True,
                evidence={"enriched_activity_ids": ["automatic-boundary-fill"]},
            )
            self.assertEqual(allowed["status"], "awaiting_operator_revalidation")
            self.assertEqual(db.query(StockPaperAccount).one().status, "reconciled")
            clear_preflight = db.query(StockPaperRecoveryEvent).filter_by(
                action="monitoring_preflight",
                status="clear",
                actor="stock_recovery_automation",
            ).one()
            self.assertEqual(clear_preflight.reason, "Monitoring evidence is fresh and clear")
            self.assertIn("checked_at", clear_preflight.payload)

    def test_created_at_is_a_stable_fill_timestamp_and_old_created_at_halts(self):
        fill_time = (datetime.now(timezone.utc) + timedelta(minutes=1)).isoformat()
        valid = FakeAlpaca(
            positions=[{"symbol": "SPY", "qty": "1", "market_value": "100"}],
            activities=[{
                "id": "created-at-fill",
                "activity_type": "FILL",
                "symbol": "SPY",
                "side": "buy",
                "qty": "1",
                "price": "100",
                "commission": "0",
                "created_at": fill_time,
            }],
            account=StockPaperLedgerTests.account_payload(cash="900"),
        )
        with Session(self.engine) as db:
            initialize_stock_paper_account(db, FakeAlpaca())
            self.assertEqual(reconcile_stock_paper_account(db, valid)["status"], "reconciled")

        old_fill = {**valid.activity_rows[0], "id": "old-created-at-fill", "created_at": "2000-01-01T00:00:00Z"}
        with Session(self.engine) as db:
            # The prior valid fill is already part of the baseline. The old
            # activity must not be accepted as a current-time observation.
            result = reconcile_stock_paper_account(
                db,
                FakeAlpaca(
                    positions=[{"symbol": "SPY", "qty": "2", "market_value": "200"}],
                    activities=[old_fill],
                    account=StockPaperLedgerTests.account_payload(cash="800"),
                ),
            )
            self.assertEqual(result["status"], "halted")
            self.assertIn("watermark", result["reason"].lower())

    def test_repeated_created_at_fill_keeps_immutable_timestamp(self):
        fill_time = (datetime.now(timezone.utc) + timedelta(minutes=1)).isoformat()
        fill = {
            "id": "repeated-created-at-fill",
            "activity_type": "FILL",
            "symbol": "SPY",
            "side": "buy",
            "qty": "1",
            "price": "100",
            "commission": "0",
            "created_at": fill_time,
        }
        gateway = FakeAlpaca(
            positions=[{"symbol": "SPY", "qty": "1", "market_value": "100"}],
            activities=[fill],
            account=StockPaperLedgerTests.account_payload(cash="900"),
        )
        with Session(self.engine) as db:
            initialize_stock_paper_account(db, FakeAlpaca())
            first = reconcile_stock_paper_account(db, gateway)
            second = reconcile_stock_paper_account(db, gateway)
            persisted = db.query(StockPaperFill).one()

        self.assertEqual(first["status"], "reconciled")
        self.assertEqual(second["status"], "reconciled")
        persisted_at = persisted.filled_at.replace(tzinfo=timezone.utc)
        self.assertEqual(persisted_at, datetime.fromisoformat(fill_time))

    def test_automatic_review_stays_blocked_for_unknown_fee_and_notifies_operator(self):
        from app.models import Notification, StockPaperRecoveryEvent

        residual = FakeAlpaca(
            positions=[{"symbol": "SPY", "qty": "1", "market_value": "100"}],
            activities=[{
                "id": "unknown-fee",
                "activity_type": "FILL",
                "symbol": "SPY",
                "side": "buy",
                "qty": "1",
                "price": "100",
                "transaction_time": "2026-01-01T16:00:00Z",
            }],
            account=StockPaperLedgerTests.account_payload(cash="899", equity="999", last_equity="999"),
        )
        with Session(self.engine) as db:
            initialize_stock_paper_account(db, FakeAlpaca())
            result = reconcile_stock_paper_account(db, residual)
            direct_blocked = attempt_automatic_stock_recovery(
                db,
                candidate=False,
                evidence={},
            )
            self.assertEqual(result["automatic_recovery"]["status"], "blocked")
            self.assertEqual(direct_blocked["status"], "blocked")
            self.assertEqual(result["automatic_recovery"], direct_blocked)
            self.assertEqual(set(result["automatic_recovery"]), {"status", "reason"})
            self.assertEqual(set(direct_blocked), {"status", "reason"})
            self.assertEqual(result["status"], "halted")
            self.assertTrue(result["account"]["unexplained_residual"])
            blocked_events = db.query(StockPaperRecoveryEvent).filter_by(
                action="automatic_accounting_review",
                status="blocked",
                actor="stock_recovery_automation",
            ).order_by(StockPaperRecoveryEvent.id).all()
            self.assertEqual(len(blocked_events), 2)
            self.assertEqual(
                [event.reason for event in blocked_events],
                [result["automatic_recovery"]["reason"], direct_blocked["reason"]],
            )
            self.assertEqual(db.query(Notification).filter_by(source="stock_recovery_automation").count(), 1)
            reconcile_stock_paper_account(db, residual)
            self.assertEqual(db.query(Notification).filter_by(source="stock_recovery_automation").count(), 1)

    def test_automatic_resume_does_not_bypass_monitoring_or_open_order_gates(self):
        from app.models import StockPaperRecoveryState
        from app.models.stock_paper import StockPaperAccount, StockPaperOrder

        transaction_time = (datetime.now(timezone.utc) + timedelta(minutes=1)).isoformat()
        fill_without_fee = {
            "id": "gate-fill",
            "activity_type": "FILL",
            "order_id": "broker-order-gate",
            "symbol": "SPY",
            "side": "buy",
            "qty": "1",
            "price": "100",
            "transaction_time": transaction_time,
        }
        base = FakeAlpaca()
        enriched = FakeAlpaca(
            positions=[{"symbol": "SPY", "qty": "1", "market_value": "100"}],
            activities=[{**fill_without_fee, "commission": "1"}],
            account=StockPaperLedgerTests.account_payload(cash="899", equity="999", last_equity="999"),
        )
        initial = FakeAlpaca(
            positions=[{"symbol": "SPY", "qty": "1", "market_value": "100"}],
            activities=[fill_without_fee],
            account=StockPaperLedgerTests.account_payload(cash="899", equity="999", last_equity="999"),
        )
        with Session(self.engine) as db:
            initialize_stock_paper_account(db, base)
            reconcile_stock_paper_account(db, initial)
            reconcile_stock_paper_account(db, enriched)
            state = db.query(StockPaperRecoveryState).one()
            state.cooldown_until = datetime.now(timezone.utc) - timedelta(minutes=1)
            account = db.query(StockPaperAccount).one()
            db.add(StockPaperOrder(
                account_id=account.id,
                client_order_id="auto-gate-order",
                broker_order_id="broker-auto-gate-order",
                symbol="SPY",
                side="sell",
                quantity=Decimal("1"),
                order_type="limit",
                time_in_force="day",
                limit_price=Decimal("100"),
                reserved_cash=Decimal("0"),
                status="accepted",
                source="manual_close",
            ))
            db.commit()
            with patch("app.services.stock_recovery._fresh_monitoring_is_clear", return_value=(True, "clear")):
                blocked = reconcile_stock_paper_account(db, enriched)
            self.assertEqual(blocked["automatic_recovery"]["status"], "blocked")
            self.assertEqual(db.query(StockPaperRecoveryState).one().status, "cooldown")
            self.assertEqual(db.query(StockPaperAccount).one().status, "halted")

    def test_broker_cancellation_outage_leaves_paper_account_halted(self):
        from app.models.stock_paper import StockPaperAccount, StockPaperOrder
        from app.services.stock_recovery import cancel_open_stock_orders

        with Session(self.engine) as db:
            initialize_stock_paper_account(db, FakeAlpaca())
            account = db.query(StockPaperAccount).one()
            db.add(StockPaperOrder(
                account_id=account.id,
                client_order_id="sp-cancel-outage",
                broker_order_id="broker-order-1",
                symbol="SPY",
                side="sell",
                quantity=Decimal("1"),
                order_type="limit",
                time_in_force="day",
                limit_price=Decimal("100"),
                reserved_cash=Decimal("0"),
                status="accepted",
                source="manual_close",
            ))
            db.commit()
            gateway = FakeAlpaca()
            gateway.cancel_error = StockPaperError("broker unavailable")
            result = cancel_open_stock_orders(db, actor="operator-test", gateway=gateway)
            self.assertEqual(result["status"], "failed")
            self.assertTrue(result["failures"])
            self.assertEqual(db.query(StockPaperAccount).one().status, "halted")


class StockPaperLegacyQuarantineTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.engine = create_engine("sqlite:///" + str(Path(self.tmp.name) / "legacy.sqlite"))
        Base.metadata.create_all(self.engine)

    def tearDown(self):
        self.engine.dispose()
        self.tmp.cleanup()

    def test_legacy_mutation_entrypoints_are_quarantined_without_database_writes(self):
        from app.models import Strategy, StrategyMemory
        from app.services.candidate_activation import review_candidate_activation
        from app.services.decision_journal import update_strategy_memory_from_journal
        from app.services.memory_replay import run_memory_replay_gate_monitor
        from app.tasks import jobs
        with Session(self.engine) as db:
            strategy = Strategy(name="Quarantined strategy", strategy_type="moving_average_crossover",
                                parameters={}, is_active=True, current_status="research")
            db.add(strategy)
            db.commit()
            self.assertEqual(update_strategy_memory_from_journal(db)["status"], "quarantined")
            self.assertEqual(run_memory_replay_gate_monitor(db)["status"], "quarantined")
            activation = review_candidate_activation(db, "SPY", strategy.strategy_type, "activate", "legacy test")
            self.assertEqual(activation["status"], "quarantined")
            self.assertEqual(db.get(Strategy, strategy.id).current_status, "research")
            self.assertEqual(db.query(StrategyMemory).count(), 0)
        with patch.object(jobs, "_run_job", side_effect=lambda _name, work: work(None)):
            self.assertEqual(jobs.risk_monitor_job()["status"], "quarantined")
            self.assertEqual(jobs.memory_replay_gate_monitor_job()["status"], "quarantined")


class StockPaperRoleTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.engine = create_engine("sqlite:///" + str(Path(self.tmp.name) / "api.sqlite"), connect_args={"check_same_thread": False})
        Base.metadata.create_all(self.engine)
        app = FastAPI()
        app.add_middleware(AuthenticationMiddleware, configuration=Settings(_env_file=None,
            auth_viewer_key="v" * 32, auth_researcher_key="r" * 32,
            auth_operator_key="o" * 32, auth_admin_key="a" * 32))
        app.include_router(router, prefix="/api")
        def db_session():
            with Session(self.engine) as db:
                yield db
        app.dependency_overrides[get_db] = db_session
        self.client = TestClient(app)

    def tearDown(self):
        self.client.close()
        self.engine.dispose()
        self.tmp.cleanup()

    def call(self, method, path, role="v", **kwargs):
        return getattr(self.client, method)("/api/stock-paper" + path, headers={"Authorization": "Bearer " + role * 32}, **kwargs)

    def test_role_matrix_and_uninitialized_status(self):
        self.assertEqual(required_role("GET", "/stock-paper/status"), "viewer")
        self.assertEqual(required_role("GET", "/stock-paper/venue-qualification"), "viewer")
        self.assertEqual(required_role("POST", "/stock-paper/venue-qualification"), "operator")
        self.assertEqual(required_role("POST", "/stock-paper/venue-activation"), "admin")
        self.assertEqual(required_role("GET", "/stock-paper/research-venue"), "viewer")
        self.assertEqual(required_role("POST", "/stock-paper/research-venue/qualification"), "operator")
        self.assertEqual(required_role("POST", "/stock-paper/research-venue/activation"), "admin")
        self.assertEqual(required_role("POST", "/stock-paper/recovery/transport-review"), "operator")
        self.assertEqual(required_role("POST", "/stock-paper/account-transition"), "admin")
        self.assertEqual(required_role("GET", "/stock-paper/recovery/evidence"), "operator")
        self.assertEqual(required_role("POST", "/stock-paper/initialize"), "admin")
        self.assertEqual(required_role("POST", "/stock-paper/reconcile"), "operator")
        self.assertEqual(required_role("POST", "/stock-paper/halt"), "operator")
        self.assertEqual(required_role("POST", "/stock-paper/resume"), "admin")
        self.assertEqual(required_role("POST", "/stock-paper/signal-cycle"), "operator")
        self.assertEqual(required_role("POST", "/stock-paper/orders"), "operator")
        self.assertEqual(required_role("POST", "/stock-paper/orders/1/dispatch"), "operator")
        self.assertEqual(required_role("POST", "/stock-paper/positions/SPY/close"), "operator")
        self.assertEqual(self.call("get", "/status").status_code, 200)
        self.assertEqual(self.call("post", "/initialize", "o").status_code, 403)
        self.assertEqual(self.call("post", "/reconcile", "v").status_code, 403)
        self.assertEqual(self.call("post", "/halt", "r", json={"reason": "test"}).status_code, 403)
        self.assertEqual(self.call("post", "/resume", "o").status_code, 403)
        self.assertEqual(self.call("get", "/recovery/evidence", "v").status_code, 403)
        self.assertEqual(self.call("get", "/recovery/evidence", "r").status_code, 403)
        self.assertEqual(self.call("get", "/recovery/evidence", "o").status_code, 200)
        self.assertEqual(self.call("get", "/recovery/evidence", "a").status_code, 200)
        self.assertEqual(self.call("get", "/research-venue", "v").status_code, 200)
        self.assertEqual(self.call("post", "/research-venue/qualification", "o").status_code, 409)
        self.assertEqual(self.call("post", "/research-venue/qualification", "v").status_code, 403)
        self.assertEqual(self.call("post", "/research-venue/activation", "a", json={"qualification_id": 1, "reason": "test"}).status_code, 409)
        self.assertEqual(self.call("post", "/recovery/transport-review", "o").status_code, 409)
        self.assertEqual(self.call("post", "/recovery/transport-review", "v").status_code, 403)
        self.assertEqual(self.call("post", "/orders", "v", json={
            "symbol": "SPY", "side": "buy", "quantity": "1", "reference_price": "1", "idempotency_key": "order-key",
        }).status_code, 403)


if __name__ == "__main__":
    unittest.main()
