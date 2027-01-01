"""Broker-side exit re-arm (OCO / GTC stop) for uncovered long shares.

Every test uses fake Alpaca gateways; nothing reaches a broker.
"""
import contextlib
import tempfile
import unittest
from contextlib import ExitStack
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path
from unittest.mock import patch
from zoneinfo import ZoneInfo

from sqlalchemy import create_engine
from sqlalchemy.orm import Session

import app.models  # noqa: F401  register all tables
from app.core.config import settings
from app.db.base import Base
from app.models import IntradayBar, MarketPrice, RiskRule, StockPaperRecoveryState, Strategy, StrategySignal
from app.models.stock_paper import (
    StockPaperAccount,
    StockPaperFill,
    StockPaperLedgerEvent,
    StockPaperOrder,
    StockPaperPosition,
)
from app.services.intraday_data import MARKET_DATA_PROVIDER
from app.services.stock_exit_rearm import exit_percentages, rearm_broker_exits
from app.services.stock_paper_autotrader import _strategy_holdings
from app.services.stock_paper_ledger import (
    EXPLORATION_SOURCE,
    StockPaperError,
    StockPaperUnavailable,
    broker_stop_coverage,
    build_exit_plan,
    cancel_broker_exit_orders,
    dispatch_reserved_order,
    exit_cancel_targets,
    initialize_stock_paper_account,
    reconcile_stock_paper_account,
    reserve_stock_paper_order,
)
from tests.test_stock_paper_bracket_exits import PARENT, SL_LEG, TP_LEG, BracketGateway, _leg, _parent
from tests.test_stock_paper_ledger import FakeAlpaca

ROOT = "oco-root-1"
CHILD = "oco-stop-1"


def _account_row(cash="100000", equity="100000"):
    return {"id": "paper-account", "currency": "USD", "status": "ACTIVE", "cash": cash,
            "buying_power": "200000", "equity": equity, "last_equity": equity,
            "updated_at": "2026-01-01T15:00:00Z"}


def _position(qty="10", *, available=None, price="101", avg="100", symbol="SPY"):
    return {"symbol": symbol, "qty": qty, "qty_available": qty if available is None else available,
            "avg_entry_price": avg, "current_price": price,
            "market_value": str(Decimal(qty) * Decimal(price))}


def _oco_root(client_order_id, *, qty="10", take="103.00", status="new", legs=True, stop="97.00"):
    row = {"id": ROOT, "client_order_id": client_order_id, "symbol": "SPY", "side": "sell", "qty": qty,
           "filled_qty": "0", "type": "limit", "limit_price": take, "time_in_force": "gtc",
           "status": status, "order_class": "oco", "submitted_at": "2026-01-02T15:00:00Z"}
    if legs:
        row["legs"] = [_oco_child(qty=qty, stop=stop)]
    return row


def _oco_child(*, qty="10", stop="97.00", status="held", filled_qty="0"):
    return {"id": CHILD, "client_order_id": "alpaca-oco-stop-1", "symbol": "SPY", "side": "sell", "qty": qty,
            "filled_qty": filled_qty, "type": "stop", "stop_price": stop, "limit_price": None,
            "time_in_force": "gtc", "status": status, "order_class": "oco",
            "submitted_at": "2026-01-02T15:00:00Z"}


class RearmGateway(FakeAlpaca):
    """Accepts one exit POST and echoes Alpaca's OCO response shape."""

    supports_bracket_orders = True

    def __init__(self, *, reject_status=None, names_id=False, timeout=False, **kwargs):
        super().__init__(**kwargs)
        self.payloads = []
        self.names_id = names_id
        self.reject_status = reject_status
        self.timeout = timeout

    def submit_order(self, payload):
        self.calls += 1
        self.payloads.append(payload)
        if self.reject_status:
            raise StockPaperUnavailable("rejected", status_code=self.reject_status,
                                        names_client_order_id=self.names_id)
        if self.timeout:
            raise TimeoutError("network lost")
        if payload.get("order_class") == "oco":
            return _oco_root(payload["client_order_id"], qty=payload["qty"],
                             take=payload["take_profit"]["limit_price"],
                             stop=payload["stop_loss"]["stop_price"])
        return {"id": f"stop-{self.calls}", "client_order_id": payload["client_order_id"], "symbol": "SPY",
                "side": "sell", "qty": payload["qty"], "type": payload["type"], "stop_price": payload.get("stop_price"),
                "time_in_force": payload["time_in_force"], "status": "new", "order_class": "simple"}


class ExitRearmTests(unittest.TestCase):
    def setUp(self):
        self.patches = [
            patch.object(settings, "active_paper_broker", "alpaca_paper"),
            patch.object(settings, "paper_broker_account_id", ""),
            patch.object(settings, "paper_exploration_enabled", True),
            patch.object(settings, "paper_exit_rearm_enabled", True),
            patch.object(settings, "paper_exit_rearm_while_halted", True),
        ]
        for item in self.patches:
            item.start()
        self.tmp = tempfile.TemporaryDirectory()
        self.engine = create_engine("sqlite:///" + str(Path(self.tmp.name) / "rearm.sqlite"))
        Base.metadata.create_all(self.engine)
        self.now = datetime.now(timezone.utc)

    def tearDown(self):
        for item in reversed(self.patches):
            item.stop()
        self.engine.dispose()
        self.tmp.cleanup()

    # ----------------------------------------------------------- helpers
    def legacy(self, db, qty="10", **position):
        """A position imported before bracket exits existed (no fills, no legs)."""
        initialize_stock_paper_account(db, FakeAlpaca(account=_account_row(), positions=[_position(qty, **position)]))
        db.add(RiskRule(name="rearm", value={"max_open_positions": 10}))
        db.commit()
        account = db.query(StockPaperAccount).one()
        account.status, account.reconciliation_required = "reconciled", False
        db.commit()
        return account

    def rearm(self, db, gateway, **kwargs):
        return rearm_broker_exits(db, gateway, now=kwargs.pop("now", self.now))

    def gates(self, stack):
        now = self.now
        for item in (
            patch("app.services.stock_paper_ledger.session_bounds",
                  return_value=(now - timedelta(hours=1), now + timedelta(hours=1))),
            patch("app.services.stock_paper_ledger.feed_status", return_value={"status": "ready"}),
            patch("app.services.stock_paper_ledger._validate_reference_price"),
            patch("app.services.stock_learning_cycle.evaluate_launch_admission_prerequisites",
                  return_value={"all": {"status": "pass"}}),
        ):
            stack.enter_context(item)

    def set_rules(self, db, **values):
        rule = db.query(RiskRule).filter(RiskRule.is_active.is_(True)).order_by(RiskRule.id).first()
        rule.value = dict(rule.value or {}) | values
        db.commit()

    # ------------------------------------------------- legacy positions
    def test_legacy_position_gets_a_whole_share_oco_and_is_then_covered(self):
        with Session(self.engine) as db:
            account = self.legacy(db)
            gateway = RearmGateway(positions=[_position("10")])
            result = self.rearm(db, gateway)
            self.assertEqual(result["submitted_count"], 1, result)
            payload = gateway.payloads[0]
            self.assertEqual(payload["order_class"], "oco")
            self.assertEqual(payload["type"], "limit")
            self.assertEqual(payload["side"], "sell")
            self.assertEqual(payload["time_in_force"], "gtc")
            self.assertEqual(payload["qty"], "10")
            self.assertEqual(payload["take_profit"], {"limit_price": "103.00"})
            self.assertEqual(payload["stop_loss"], {"stop_price": "97.00"})
            self.assertTrue(payload["client_order_id"].startswith("rearm-"))
            root = db.query(StockPaperOrder).filter_by(broker_order_id=ROOT).one()
            child = db.query(StockPaperOrder).filter_by(broker_order_id=CHILD).one()
            self.assertEqual((root.order_class, root.leg_role, root.parent_order_id), ("oco", "take_profit", None))
            self.assertEqual((child.leg_role, child.parent_order_id, child.side), ("stop_loss", root.id, "sell"))
            self.assertEqual(child.stop_price, Decimal("97.00"))
            self.assertEqual(broker_stop_coverage(db, account.id, "SPY"), Decimal("10"))
            # One DELETE cancels the whole OCO group.
            self.assertEqual([row.id for row in exit_cancel_targets([root, child])], [root.id])

            again = self.rearm(db, RearmGateway(positions=[_position("10", available="0")]))
            self.assertEqual(again["submitted_count"], 0)
            self.assertEqual(again["results"][0]["status"], "covered")

    def test_open_cost_probe_position_is_left_to_the_probe(self):
        # 2026-11-10: re-arm put an OCO on the QQQ probe share, and the probe's
        # own sell was then refused as "would create a short position".
        with Session(self.engine) as db:
            self.legacy(db)
            with patch("app.services.cost_probes.open_probe_symbols", return_value={"SPY"}):
                gateway = RearmGateway(positions=[_position("10")])
                result = self.rearm(db, gateway)
            self.assertEqual(result["submitted_count"], 0, result)
            self.assertEqual(gateway.payloads, [])
            self.assertEqual(result["results"][0]["reason"], "open cost probe; it sells its own share")
            # Once the probe is closed the position is protected as usual.
            with patch("app.services.cost_probes.open_probe_symbols", return_value=set()):
                again = self.rearm(db, RearmGateway(positions=[_position("10")]))
            self.assertEqual(again["submitted_count"], 1, again)

    def test_oco_holds_inventory_so_an_app_sell_cannot_double_sell(self):
        with Session(self.engine) as db, ExitStack() as stack:
            self.legacy(db)
            self.rearm(db, RearmGateway(positions=[_position("10")]))
            self.gates(stack)
            with self.assertRaisesRegex(StockPaperError, "short"):
                reserve_stock_paper_order(
                    db, symbol="SPY", side="sell", quantity=Decimal("1"), reference_price=Decimal("101"),
                    idempotency_key="manual-exit", source="manual_close",
                )

    def test_fractional_remainder_is_reported_not_covered(self):
        with Session(self.engine) as db:
            self.legacy(db, qty="10.5")
            gateway = RearmGateway(positions=[_position("10.5")])
            result = self.rearm(db, gateway)
            self.assertEqual(gateway.payloads[0]["qty"], "10")
            self.assertEqual(result["results"][0]["fractional_uncovered"], "0.5")

    def test_sub_share_position_is_left_to_the_app_side_stop(self):
        with Session(self.engine) as db:
            self.legacy(db, qty="0.4")
            gateway = RearmGateway(positions=[_position("0.4")])
            result = self.rearm(db, gateway)
            self.assertEqual(gateway.calls, 0)
            lot = result["results"][0]["lots"][0]
            self.assertEqual(lot["status"], "skipped")
            self.assertIn("fractional", lot["reason"])

    def test_price_already_through_the_stop_is_left_to_the_protective_stop(self):
        with Session(self.engine) as db:
            self.legacy(db, price="96")
            gateway = RearmGateway(positions=[_position("10", price="96")])
            result = self.rearm(db, gateway)
            self.assertEqual(gateway.calls, 0)
            self.assertIn("app-side protective stop", result["results"][0]["lots"][0]["reason"])

    def test_price_above_take_profit_arms_a_stop_only_order(self):
        with Session(self.engine) as db:
            account = self.legacy(db, price="104")
            gateway = RearmGateway(positions=[_position("10", price="104")])
            self.rearm(db, gateway)
            payload = gateway.payloads[0]
            self.assertEqual(payload["type"], "stop")
            self.assertEqual(payload["stop_price"], "97.00")
            self.assertNotIn("order_class", payload)
            self.assertEqual(broker_stop_coverage(db, account.id, "SPY"), Decimal("10"))

    def test_quantity_is_capped_by_broker_available_shares(self):
        with Session(self.engine) as db:
            self.legacy(db)
            gateway = RearmGateway(positions=[_position("10", available="4")])
            self.rearm(db, gateway)
            self.assertEqual(gateway.payloads[0]["qty"], "4")

    def test_ledger_broker_mismatch_skips(self):
        with Session(self.engine) as db:
            self.legacy(db)
            gateway = RearmGateway(positions=[_position("12")])
            result = self.rearm(db, gateway)
            self.assertEqual(gateway.calls, 0)
            self.assertIn("differ", result["results"][0]["reason"])

    def test_risk_rule_and_strategy_percentages(self):
        rules = {"position_stop_loss_pct": 0.05, "position_take_profit_pct": 0.08}
        self.assertEqual(exit_percentages(rules, None), (Decimal("0.05"), Decimal("0.08")))
        # Re-arm resolves exits exactly like the entry path: the declared
        # policy wins (rsi2_pullback: 10% catastrophe stop, no take-profit) ...
        rsi2 = Strategy(name="x", strategy_type="rsi2_pullback", parameters={})
        self.assertEqual(exit_percentages(rules, rsi2), (Decimal("0.1"), Decimal("0")))
        # ... with row-parameter overrides applied ...
        tuned = Strategy(name="y", strategy_type="rsi2_pullback", parameters={"stop_loss_pct": 0.05})
        self.assertEqual(exit_percentages(rules, tuned), (Decimal("0.05"), Decimal("0")))
        # ... and strategies without a declared policy keep the risk rules.
        plain = Strategy(name="z", strategy_type="legacy_bracket", parameters={})
        self.assertEqual(exit_percentages(rules, plain), (Decimal("0.05"), Decimal("0.08")))
        with Session(self.engine) as db:
            self.legacy(db)
            self.set_rules(db, position_stop_loss_pct=0.05, position_take_profit_pct=0.08)
            gateway = RearmGateway(positions=[_position("10")])
            self.rearm(db, gateway)
            self.assertEqual(gateway.payloads[0]["stop_loss"], {"stop_price": "95.00"})
            self.assertEqual(gateway.payloads[0]["take_profit"], {"limit_price": "108.00"})

    def test_stop_disabled_skips(self):
        with Session(self.engine) as db:
            self.legacy(db)
            self.set_rules(db, position_stop_loss_pct=0)
            gateway = RearmGateway(positions=[_position("10")])
            self.rearm(db, gateway)
            self.assertEqual(gateway.calls, 0)

    # ------------------------------------------- halts and recovery gates
    def test_runs_with_the_kill_switch_on_but_never_during_recovery(self):
        with Session(self.engine) as db:
            self.legacy(db)
            self.set_rules(db, kill_switch_enabled=True)
            db.add(StockPaperRecoveryState(id=1, status="cooldown", flatten_policy="none", updated_by="test"))
            db.commit()
            gateway = RearmGateway(positions=[_position("10")])
            result = self.rearm(db, gateway)
            self.assertEqual(result["status"], "skipped")
            self.assertIn("recovery", result["reason"])
            self.assertEqual(gateway.calls, 0)

            db.get(StockPaperRecoveryState, 1).status = "armed"
            db.commit()
            result = self.rearm(db, gateway)
            self.assertTrue(result["kill_switch"])
            self.assertEqual(result["submitted_count"], 1)

    def pause(self, db, actor, **changes):
        from app.services.stock_recovery import enter_stock_recovery

        enter_stock_recovery(db, reason="test pause", actor=actor, **changes)
        db.commit()

    def test_missing_stops_are_put_back_during_the_apps_own_pauses(self):
        for actors in (["stock_monitor"], ["stock_watchdog"], ["stock_recovery_automation"],
                       ["stock_monitor", "stock_watchdog"]):
            with self.subTest(actors), Session(self.engine) as db:
                db.query(StockPaperRecoveryState).delete()
                self.reset(db)
                for actor in actors:
                    self.pause(db, actor)
                gateway = RearmGateway(positions=[_position("10")])
                result = self.rearm(db, gateway)
                self.assertEqual(result["submitted_count"], 1, result)
                self.assertTrue(result["account_halted"] and result["kill_switch"])
                self.assertEqual(gateway.payloads[0]["side"], "sell")
                # Trading itself stays paused.
                self.assertEqual(db.get(StockPaperRecoveryState, 1).status, "cooldown")

    def minute_price(self, db, price, *, age=4, **changed):
        """The app's own newest minute bar, ``age`` minutes old at ``self.now``."""
        opened = self.now - timedelta(minutes=age)
        db.query(IntradayBar).delete()
        db.add(IntradayBar(**{"symbol": "SPY", "timeframe": "1m", "opened_at": opened, "open": Decimal("100"),
                              "high": Decimal("100"), "low": Decimal("1"), "close": Decimal(price), "volume": 1,
                              "provider": MARKET_DATA_PROVIDER, "feed_class": "iex", "exchange_timestamp": opened} | changed))
        db.commit()

    def below_stop(self, db, *, price="96", opened=True, minute="same", later=0, **position):
        """One run ``later`` minutes from now. ``minute`` is the app's own price; None leaves the stored bars alone."""
        if minute is not None:
            self.minute_price(db, price if minute == "same" else minute)
        now = self.now + timedelta(minutes=later)
        db.query(StockPaperAccount).one().source_timestamp = now
        db.commit()
        gateway = RearmGateway(positions=[_position("10", price=price, **position)])
        hours = timedelta(hours=1)
        session = (self.now - hours, now + hours) if opened else (now + hours, now + 2 * hours)
        with patch("app.services.stock_exit_rearm.session_bounds", return_value=session):
            return self.rearm(db, gateway, now=now), gateway.payloads

    def test_shares_already_below_a_missing_stop_are_sold_during_a_pause(self):
        def halt(db):
            db.query(StockPaperAccount).one().status = "halted"
            db.commit()

        for name, pause in (("monitor", lambda db: self.pause(db, "stock_monitor")),
                            ("operator halt", lambda db: self.pause(db, "user_op", context={"stops_kept": True})),
                            ("account halt", halt)):
            for price in ("97.00", "80"):                       # at the stop, and far below it
                with self.subTest(name, price=price), Session(self.engine) as db:
                    self.reset(db)
                    pause(db)
                    result, payloads = self.below_stop(db, price=price)
                    self.assertEqual(result["submitted_count"], 1, result)
                    payload, = payloads
                    self.assertEqual({key: payload[key] for key in ("side", "type", "time_in_force", "qty")},
                                     {"side": "sell", "type": "market", "time_in_force": "day", "qty": "10"})
                    self.assertFalse({"stop_price", "limit_price", "order_class"} & set(payload))
                    order = db.query(StockPaperOrder).one()
                    self.assertEqual((order.order_type, order.leg_role, order.stop_price, order.limit_price),
                                     ("market", "stop_loss", Decimal("97.00"), None))
                    # The working sale covers the shares: nothing sends a second one.
                    again, payloads = self.below_stop(db, price=price, available="0")
                    self.assertEqual((again["results"][0]["status"], payloads), ("covered", []))

    def test_a_pause_counts_even_after_the_account_has_cleared(self):
        """After an outage the account reconciles first; until the resume the app's own stop is still off."""
        with Session(self.engine) as db:
            self.reset(db)
            self.pause(db, "stock_monitor")
            account = db.query(StockPaperAccount).one()
            account.status, account.reconciliation_required, account.halt_reason = "reconciled", False, None
            self.set_rules(db, kill_switch_enabled=False)
            result, payloads = self.below_stop(db)
            self.assertEqual((result["account_halted"], result["kill_switch"]), (False, False))
            self.assertEqual([payload["type"] for payload in payloads], ["market"], result)

    def test_nothing_is_sold_directly_unless_the_apps_own_stop_is_off(self):
        """Trading on, a kill switch alone, a closed market, the setting off, or a price above the stop: no market sale."""
        paused = lambda db: self.pause(db, "stock_monitor")  # noqa: E731
        for name, prepare, options, changed, expected in (
            ("trading on", lambda db: None, {}, {}, "protective stop exits it"),
            ("kill switch only", lambda db: self.set_rules(db, kill_switch_enabled=True), {}, {}, "protective stop exits it"),
            ("market closed", paused, {"opened": False}, {}, "once trading resumes"),
            ("setting off", paused, {}, {"paper_sell_below_stop_while_paused": False}, "once trading resumes"),
        ):
            with self.subTest(name), Session(self.engine) as db:
                self.reset(db)
                prepare(db)
                with patch.multiple(settings, **changed) if changed else contextlib.nullcontext():
                    result, payloads = self.below_stop(db, **options)
                self.assertEqual(payloads, [], result)
                self.assertIn(expected, result["results"][0]["lots"][0]["reason"])
        with self.subTest("above the stop"), Session(self.engine) as db:
            self.reset(db)
            paused(db)
            _result, (payload,) = self.below_stop(db, price="97.01")
            self.assertEqual((payload["type"], payload["order_class"]), ("limit", "oco"))
        with self.subTest("a pause that cancels orders"), Session(self.engine) as db:
            self.reset(db)
            self.pause(db, "user_op")
            result, payloads = self.below_stop(db)
            self.assertEqual((payloads, "recovery is" in result["reason"]), ([], True))

    def doubt(self, db, **options):
        """Run once, expect no sale and no other order, and return the stated reason."""
        result, payloads = self.below_stop(db, **options)
        self.assertEqual((payloads, result["submitted_count"]), ([], 0), result)
        lot = result["results"][0]["lots"][0]
        self.assertTrue(lot["unconfirmed"])
        return lot["reason"]

    def test_one_wrong_broker_price_never_sells(self):
        with Session(self.engine) as db:
            self.legacy(db)
            self.pause(db, "stock_monitor")
            for later in (0, 5, 10):  # wrong for ten minutes, while the app's own prices are right
                self.minute_price(db, "100", age=4 - later)
                self.assertIn("newest minute price 100 is not", self.doubt(db, minute=None, later=later))
            self.assertEqual(db.query(StockPaperOrder).count(), 0)
            event = db.query(StockPaperLedgerEvent).filter_by(status="below_stop_unconfirmed").first()
            self.assertEqual((event.event_type, event.payload["symbol"], event.payload["price"], event.payload["other_price"]),
                             ("exit_rearm", "SPY", "96", "100.000000"))
            # The price is right again: the missing stop is put back instead.
            _result, (payload,) = self.below_stop(db, price="100", later=15)
            self.assertEqual(payload["order_class"], "oco")

    def test_without_a_minute_price_a_second_broker_reading_is_needed(self):
        for later, sold in ((2, False), (3, True), (5, True), (20, True), (21, False)):
            with self.subTest(later=later), Session(self.engine) as db:
                self.reset(db)
                self.pause(db, "stock_monitor")
                self.assertIn("a second reading is needed", self.doubt(db, minute=None))
                self.assertIn("a second reading is needed", self.doubt(db, minute=None))  # the same moment is not a second one
                if sold:
                    _result, (payload,) = self.below_stop(db, minute=None, later=later)
                    self.assertEqual((payload["type"], payload["qty"]), ("market", "10"))
                else:
                    self.doubt(db, minute=None, later=later)
        with self.subTest("another symbol's reading does not count"), Session(self.engine) as db:
            self.reset(db)
            self.pause(db, "stock_monitor")
            self.doubt(db, minute=None)
            event = db.query(StockPaperLedgerEvent).filter_by(status="below_stop_unconfirmed").one()
            event.payload = event.payload | {"symbol": "QQQ"}
            db.commit()
            self.doubt(db, minute=None, later=5)

    def test_a_doubtful_price_is_kept_for_the_next_run_and_noted_once_in_three_minutes(self):
        def kept(db):
            db.rollback()  # what the next run, in another process, can see
            return db.query(StockPaperLedgerEvent).filter_by(status="below_stop_unconfirmed").count()

        with Session(self.engine) as db:
            self.reset(db)
            self.pause(db, "stock_monitor")
            for later, count in ((0, 1), (1, 1), (2, 1)):
                self.doubt(db, minute=None, later=later)
                self.assertEqual(kept(db), count, f"{later} minutes later")
            self.doubt(db, minute="105", later=4)
            self.assertEqual(kept(db), 2)

    def test_only_a_usable_minute_price_confirms(self):
        for name, price, options in (
            ("too old", "96", {"age": 11}), ("from before the open", "96", {"age": 9}), ("zero", "0", {}),
            ("from the future", "96", {"age": -2}), ("another provider", "96", {"provider": "other"}),
            ("another symbol", "96", {"symbol": "QQQ"}), ("another timeframe", "96", {"timeframe": "5m"}),
        ):
            with self.subTest(name), Session(self.engine) as db:
                self.reset(db)
                self.pause(db, "stock_monitor")
                self.minute_price(db, price, **options)
                opening = (self.now - timedelta(minutes=8 if name == "from before the open" else 60),
                           self.now + timedelta(hours=1))
                gateway = RearmGateway(positions=[_position("10", price="96")])
                with patch("app.services.stock_exit_rearm.session_bounds", return_value=opening):
                    result = self.rearm(db, gateway)
                self.assertEqual(gateway.payloads, [])
                self.assertIn("no recent minute price", result["results"][0]["lots"][0]["reason"])

    def test_a_fall_the_size_of_a_split_is_left_to_a_person(self):
        """Both prices are right after a split; the broker's share count and entry price are what is out of date."""
        today = self.now.astimezone(ZoneInfo("America/New_York")).date()
        for name, price, close, days_ago, sells in (
            ("2:1", "50", None, 1, False), ("3:2 of the entry price", "66.67", None, 1, False),
            ("2:1 after a rise", "75", "150", 1, False), ("the largest fall believed", "70", "100", 1, True),
            ("an old close says nothing", "75", "150", 8, True), ("today's row says nothing", "75", "150", 0, True),
        ):
            with self.subTest(name), Session(self.engine) as db:
                self.reset(db)
                self.pause(db, "stock_monitor")
                if close:
                    db.add(MarketPrice(symbol="SPY", price_date=today - timedelta(days=days_ago), close=Decimal(close),
                                       source="yfinance"))
                    db.commit()
                if sells:
                    self.assertEqual(self.below_stop(db, price=price)[1][0]["type"], "market")
                    continue
                for later in (0, 5):
                    self.minute_price(db, price, age=4 - later)
                    self.assertIn("stock split", self.doubt(db, price=price, minute=None, later=later))

    def test_a_holding_left_for_a_person_is_named_in_one_critical_alert(self):
        from app.models import Notification
        from app.services.notifications import trading_blocking_critical_filter

        with Session(self.engine) as db:
            self.reset(db)
            db.query(Notification).delete()
            self.pause(db, "stock_monitor")
            alerts = lambda: db.query(Notification).filter_by(source="stock_exit_rearm").all()  # noqa: E731
            self.doubt(db, minute=None)  # one doubtful price: the next run settles it, no alert
            self.assertEqual(alerts(), [])
            for later in (5, 10):
                self.doubt(db, price="65", minute=None, later=later)
                alert, = alerts()
                self.assertEqual((alert.severity, alert.status, alert.payload), ("critical", "open", {"symbol": "SPY"}))
                self.assertIn("SPY is far below its stop", alert.title)
            self.assertEqual(db.query(Notification).filter(trading_blocking_critical_filter()).count(), 0)
            self.below_stop(db, price="65", minute=None, later=15, opened=False)  # the closed market settles nothing
            self.assertEqual(alerts()[0].status, "open")
            self.below_stop(db, price="99", minute=None, later=20)
            self.assertEqual(alerts()[0].status, "resolved")

    def test_shares_below_their_stop_are_sold_once_the_app_has_used_up_its_tries(self):
        """Each safety net used to leave the shares to the other for the rest of the day."""
        from app.services.entry_protections import SELL_RETRY_LIMIT

        def failed_sells(db, count):
            account = db.query(StockPaperAccount).one()
            for n in range(count):
                db.add(StockPaperOrder(
                    account_id=account.id, client_order_id=f"try{n}", broker_order_id=f"b-try{n}", symbol="SPY",
                    side="sell", order_type="limit", quantity=Decimal("10"), limit_price=Decimal("96"),
                    status="canceled", source="scheduled_paper_signal", raw_payload={}))
            db.commit()

        for count, opened, sold in ((SELL_RETRY_LIMIT, True, False), (SELL_RETRY_LIMIT + 1, True, True),
                                    (SELL_RETRY_LIMIT + 1, False, False)):
            with self.subTest(count=count, opened=opened), Session(self.engine) as db:
                self.reset(db)
                failed_sells(db, count)
                result, payloads = self.below_stop(db, opened=opened)
                self.assertEqual([(row["type"], row["qty"]) for row in payloads], [("market", "10")] if sold else [],
                                 result)

    def test_the_direct_sale_uses_regular_hours(self):
        from app.services.stock_exit_rearm import _session_open

        at = lambda day, hour, minute: datetime(2026, 11, day, hour, minute, tzinfo=timezone.utc)  # noqa: E731
        self.assertTrue(_session_open(at(5, 14, 30)) and _session_open(at(5, 20, 59)))
        self.assertFalse(_session_open(at(5, 14, 29)) or _session_open(at(5, 21, 0)))
        self.assertFalse(_session_open(at(7, 16, 0)) or _session_open(at(26, 16, 0)))       # Saturday, Thanksgiving
        self.assertFalse(_session_open(at(27, 18, 30)))                                      # after the 13:00 ET close

    def test_a_pause_that_cancels_or_sells_keeps_stops_off(self):
        for before, after in ((None, None), ("stock_monitor", None), (None, "stock_monitor")):
            for policy in ("none", "positions"):
                with self.subTest((before, after, policy)), Session(self.engine) as db:
                    self.reset(db)
                    if before:
                        self.pause(db, before)
                    self.pause(db, "user_op", flatten_policy=policy)
                    if after:
                        self.pause(db, after)
                    gateway = RearmGateway(positions=[_position("10")])
                    self.assertIn("recovery is", self.rearm(db, gateway)["reason"])
                    self.assertEqual(gateway.calls, 0)
        with self.subTest("a system pause that sells"), Session(self.engine) as db:
            self.reset(db)
            self.pause(db, "stock_monitor", flatten_policy="positions")
            self.assertIn("recovery is", self.rearm(db, RearmGateway(positions=[_position("10")]))["reason"])

    def reset(self, db):
        """A fresh account with one unprotected position, for the next case of a test."""
        for table in reversed(Base.metadata.sorted_tables):
            db.execute(table.delete())
        db.commit()
        return self.legacy(db)

    def test_a_stop_that_never_arrived_is_sent_again_at_once_but_a_refused_one_waits(self):
        from app.models.stock_paper import StockPaperLedgerEvent

        with Session(self.engine) as db:
            self.legacy(db)
            self.rearm(db, RearmGateway(positions=[_position("10")], timeout=True))
            row = db.query(StockPaperOrder).filter_by(status="unknown").one()
            row.submission_attempted_at = self.now - timedelta(minutes=6)
            db.commit()
            # The broker never heard of it: the ledger closes the order.
            reconcile_stock_paper_account(db, FakeAlpaca(account=_account_row(), positions=[_position("10")]))
            db.refresh(row)
            self.assertEqual(row.status, "rejected")
            self.assertEqual(db.query(StockPaperLedgerEvent).filter_by(event_type="order_resolution").count(), 1)
            again = self.rearm(db, RearmGateway(positions=[_position("10")]), now=datetime.now(timezone.utc))
            self.assertEqual(again["submitted_count"], 1, again)
        with Session(self.engine) as db:
            self.reset(db)
            self.rearm(db, RearmGateway(positions=[_position("10")], reject_status=422))
            waiting = self.rearm(db, RearmGateway(positions=[_position("10")]))
            self.assertEqual(waiting["submitted_count"], 0)
            self.assertIn("backing off", waiting["results"][0]["reason"])

    def test_an_operators_cancel_in_the_middle_of_a_run_stops_the_rest_of_it(self):
        from app.services.stock_recovery import enter_stock_recovery

        with Session(self.engine) as db:
            both = [_position("10"), _position("10", symbol="QQQ")]
            initialize_stock_paper_account(db, FakeAlpaca(account=_account_row(), positions=both))
            db.add(RiskRule(name="rearm", value={"max_open_positions": 10}))
            enter_stock_recovery(db, reason="test pause", actor="stock_monitor")
            shared = {"account_id": 1, "symbol": "IWM", "quantity": 1, "status": "filled", "source": "test"}
            entry = StockPaperOrder(client_order_id="iwm", side="buy", **shared)
            db.add(entry)
            db.flush()
            db.add(StockPaperOrder(client_order_id="iwm-stop", side="sell", parent_order_id=entry.id, **shared))
            db.commit()
            gateway = RearmGateway(positions=both)
            submit = gateway.submit_order

            def cancel_pressed_meanwhile(payload):
                with Session(self.engine) as other:
                    enter_stock_recovery(other, reason="cancel", actor="user_op")
                    other.commit()
                return submit(payload)

            gateway.submit_order = cancel_pressed_meanwhile
            cancelled = []
            gateway.cancel_order = cancelled.append
            result = self.rearm(db, gateway)
            self.assertEqual(gateway.calls, 1)
            # The one on its way when Cancel was pressed is taken back, with its stop leg.
            self.assertEqual(result["submitted_count"], 0)
            self.assertEqual(result["results"][0]["lots"][0]["status"], "withdrawn")
            self.assertEqual(cancelled, [ROOT])
            self.assertEqual({(row.symbol, row.status) for row in db.query(StockPaperOrder)},
                             {("QQQ", "pending_cancel"), ("IWM", "filled")})
            self.assertIn("fight cancel/flatten", result["results"][1]["lots"][0]["reason"])

    def test_a_cancel_that_already_has_the_new_stop_is_left_to_finish_it(self):
        from app.services.stock_exit_rearm import _withdraw_if_cancelled
        from app.services.stock_recovery import cancel_open_stock_orders

        with Session(self.engine) as db:
            self.legacy(db)
            self.rearm(db, RearmGateway(positions=[_position("10")]))
            root = db.query(StockPaperOrder).filter_by(leg_role="take_profit").one()
            account_id, root_id, requests = root.account_id, root.id, []
            db.commit()

            def cancel_once(broker_id):
                if broker_id in requests:
                    raise StockPaperError("already cancelled")
                requests.append(broker_id)

            repair, operator = (RearmGateway(positions=[_position("10")], account=_account_row()) for _ in range(2))
            repair.cancel_order = cancel_once

            def repair_checks_first(broker_id):
                with Session(self.engine) as other:
                    self.assertTrue(_withdraw_if_cancelled(other, repair, account_id, root_id))
                cancel_once(broker_id)

            operator.cancel_order = repair_checks_first
            result = cancel_open_stock_orders(db, actor="user_op", gateway=operator)
            self.assertEqual((result["failures"], requests), ([], [ROOT]))
            self.assertNotEqual(result["status"], "failed")

    def test_a_stop_the_broker_will_not_take_back_is_recorded(self):
        from app.models.stock_paper import StockPaperLedgerEvent

        with Session(self.engine) as db:
            self.legacy(db)
            gateway = RearmGateway(positions=[_position("10")])
            gateway.cancel_error = StockPaperUnavailable("no answer")
            submit = gateway.submit_order

            def cancel_pressed_meanwhile(payload):
                with Session(self.engine) as other:
                    self.pause(other, "user_op")
                return submit(payload)

            gateway.submit_order = cancel_pressed_meanwhile
            self.assertEqual(self.rearm(db, gateway)["submitted_count"], 1)
            event = db.query(StockPaperLedgerEvent).filter_by(event_type="exit_rearm", status="withdrawal_failed").one()
            self.assertEqual(event.payload["symbol"], "SPY")
            self.assertEqual(db.query(StockPaperOrder).filter_by(broker_order_id=ROOT).one().status, "new")

    def test_halt_policy_setting_can_block_rearm(self):
        with Session(self.engine) as db, patch.object(settings, "paper_exit_rearm_while_halted", False):
            self.legacy(db)
            self.set_rules(db, kill_switch_enabled=True)
            gateway = RearmGateway(positions=[_position("10")])
            result = self.rearm(db, gateway)
            self.assertEqual(result["status"], "skipped")
            self.assertEqual(gateway.calls, 0)

    def test_stale_broker_snapshot_and_disabled_setting_skip(self):
        with Session(self.engine) as db:
            self.legacy(db)
            gateway = RearmGateway(positions=[_position("10")])
            stale = self.rearm(db, gateway, now=self.now + timedelta(minutes=30))
            self.assertIn("stale", stale["reason"])
            with patch.object(settings, "paper_exit_rearm_enabled", False):
                self.assertEqual(self.rearm(db, gateway)["status"], "skipped")
            self.assertEqual(gateway.calls, 0)

    def test_tradier_gateway_is_never_used(self):
        with Session(self.engine) as db:
            self.legacy(db)
            gateway = RearmGateway(positions=[_position("10")])
            gateway.supports_bracket_orders = False
            self.assertEqual(self.rearm(db, gateway)["status"], "skipped")
            self.assertEqual(gateway.calls, 0)

    # ----------------------------------------------- submission outcomes
    def test_broker_rejection_is_recorded_without_halting_and_backs_off(self):
        with Session(self.engine) as db:
            account = self.legacy(db)
            gateway = RearmGateway(positions=[_position("10")], reject_status=422)
            result = self.rearm(db, gateway)
            self.assertEqual(result["results"][0]["lots"][0]["status"], "rejected")
            db.refresh(account)
            self.assertEqual(account.status, "reconciled")
            db.rollback()
            self.assertEqual(db.query(StockPaperLedgerEvent).filter_by(event_type="exit_rearm", status="rejected").count(), 1)
            again = self.rearm(db, gateway)
            self.assertEqual(gateway.calls, 1)
            self.assertIn("backing off", again["results"][0]["reason"])
            # Both runs leave the shares without a stop, so neither may close the alert about that.
            for run in (result, again):
                self.assertEqual(run["status"], "failed")
                self.assertIn("Alpaca refused the stop-loss for SPY", run["reason"])
                self.assertNotIn("may not trade", run["reason"])

    def test_a_refusal_for_shares_that_have_a_stop_by_now_is_no_failure(self):
        with Session(self.engine) as db:
            self.legacy(db)
            self.rearm(db, RearmGateway(positions=[_position("10")], reject_status=422))
            with patch("app.services.stock_exit_rearm.broker_stop_coverage", return_value=Decimal("10")):
                self.assertEqual(self.rearm(db, RearmGateway(positions=[_position("10")]))["status"], "complete")

    def test_an_account_alpaca_blocked_is_named_as_the_reason(self):
        with Session(self.engine) as db:
            account = self.legacy(db)
            account.raw_payload = {"status": "ACTIVE", "trading_blocked": True, "account_blocked": False}
            db.commit()
            result = self.rearm(db, RearmGateway(positions=[_position("10")], reject_status=403))
            self.assertIn("may not trade (trading_blocked)", result["reason"])

    def test_a_stop_the_broker_was_too_busy_to_take_is_sent_again_in_minutes_not_an_hour(self):
        for status, names_id in ((429, False), (409, False), (422, True)):
            with self.subTest(status=status, names_id=names_id), Session(self.engine) as db:
                self.reset(db)
                self.rearm(db, RearmGateway(positions=[_position("10")], reject_status=status, names_id=names_id))
                row = db.query(StockPaperOrder).one()
                self.assertEqual((row.status, row.uncertain_submission), ("unknown", True))
                # Six minutes on, the broker still has no such order.
                row.submission_attempted_at = self.now - timedelta(minutes=6)
                db.commit()
                reconcile_stock_paper_account(db, FakeAlpaca(account=_account_row(), positions=[_position("10")]))
                again = self.rearm(db, RearmGateway(positions=[_position("10")]), now=datetime.now(timezone.utc))
                self.assertEqual(again["submitted_count"], 1, again)
                self.assertFalse(again["account_halted"])

    def test_uncertain_submission_halts_and_reconciliation_adopts_the_oco(self):
        with Session(self.engine) as db:
            account = self.legacy(db)
            result = self.rearm(db, RearmGateway(positions=[_position("10")], timeout=True))
            self.assertEqual(result["status"], "halted")
            row = db.query(StockPaperOrder).filter_by(status="unknown").one()
            db.refresh(account)
            self.assertEqual(account.status, "halted")
            # Nothing more is armed for these shares while the outcome is uncertain.
            blocked = self.rearm(db, RearmGateway(positions=[_position("10")]))
            self.assertIn("uncertain", blocked["results"][0]["reason"])

            nested = _oco_root(row.client_order_id)
            gateway = FakeAlpaca(
                account=_account_row(), positions=[_position("10")],
                orders=[{**nested, "legs": None}, _oco_child()],
                lookup_rows={row.client_order_id: nested},
            )
            reconcile_stock_paper_account(db, gateway)
            self.assertEqual(db.query(StockPaperOrder).filter_by(source="broker_import").count(), 0)
            child = db.query(StockPaperOrder).filter_by(broker_order_id=CHILD).one()
            self.assertEqual(child.parent_order_id, row.id)
            db.refresh(account)
            self.assertNotIn("Externally submitted", account.halt_reason or "")

    # -------------------------------------- strategy lots and reconciliation
    def seed_strategy(self, db):
        initialize_stock_paper_account(db, FakeAlpaca(account=_account_row()))
        strategy = Strategy(name="Explorer", strategy_type="legacy_bracket", parameters={},
                            is_active=True, current_status="paper_trading_candidate")
        db.add(strategy)
        db.flush()
        signal = StrategySignal(strategy_id=strategy.id, symbol="SPY", signal_time=self.now, action="BUY",
                                probability_up=Decimal("0.8"), probability_down=Decimal("0.2"),
                                confidence=Decimal("0.8"), features={"test": True})
        db.add(signal)
        db.add(RiskRule(name="bracket", value={"max_open_positions": 10}))
        db.commit()
        return strategy, signal

    def bracket_lot(self, db):
        strategy, signal = self.seed_strategy(db)
        with ExitStack() as stack:
            self.gates(stack)
            plan = build_exit_plan(Decimal("100"), stop_loss_pct="0.03", take_profit_pct="0.03")
            order = reserve_stock_paper_order(
                db, symbol="SPY", side="buy", quantity=Decimal("2"), reference_price=Decimal("100"),
                idempotency_key="bracket-entry", source=EXPLORATION_SOURCE, signal_id=signal.id, exit_plan=plan,
            )
            parent = dispatch_reserved_order(db, order.id, BracketGateway())
        entry_fill = {"id": "fill-entry", "activity_type": "FILL", "order_id": PARENT, "symbol": "SPY",
                      "side": "buy", "qty": "2", "price": "100", "commission": "0",
                      "transaction_time": (self.now + timedelta(minutes=1)).isoformat()}
        position = {"symbol": "SPY", "qty": "2", "avg_entry_price": "100", "market_value": "200",
                    "current_price": "100"}
        reconcile_stock_paper_account(db, FakeAlpaca(
            account=_account_row(cash="99800"), positions=[position],
            orders=[_parent(parent.client_order_id, "filled", filled_qty="2"),
                    _leg(TP_LEG, "take_profit", "new"), _leg(SL_LEG, "stop_loss", "held")],
            activities=[entry_fill],
        ))
        return strategy, parent, entry_fill, position

    def test_live_bracket_legs_mean_nothing_to_rearm(self):
        with Session(self.engine) as db:
            _strategy, _parent_row, _fill, position = self.bracket_lot(db)
            gateway = RearmGateway(positions=[position | {"qty_available": "0"}])
            result = self.rearm(db, gateway)
            self.assertEqual(gateway.calls, 0)
            self.assertEqual(result["results"][0]["status"], "covered")

    def test_cancelled_legs_are_rearmed_for_the_owning_strategy_and_fills_attribute(self):
        """Gap (c): legs cancelled for an app-side SELL that never went out."""
        with Session(self.engine) as db:
            strategy, parent, entry_fill, position = self.bracket_lot(db)
            legs = db.query(StockPaperOrder).filter_by(parent_order_id=parent.id).all()
            cancel = cancel_broker_exit_orders(db, legs, FakeAlpaca(lookup_rows={
                leg.client_order_id: _leg(leg.broker_order_id, leg.leg_role, "canceled") for leg in legs
            }))
            self.assertTrue(cancel["clear"])
            self.assertEqual(broker_stop_coverage(db, parent.account_id, "SPY"), Decimal("0"))
            # The kill switch flips before the replacing sell is dispatched.
            self.set_rules(db, kill_switch_enabled=True)
            account = db.query(StockPaperAccount).one()
            account.source_timestamp = self.now
            db.commit()
            gateway = RearmGateway(positions=[position | {"qty_available": "2"}])
            result = self.rearm(db, gateway)
            self.assertEqual(result["submitted_count"], 1, result)
            root = db.query(StockPaperOrder).filter_by(broker_order_id=ROOT).one()
            child = db.query(StockPaperOrder).filter_by(broker_order_id=CHILD).one()
            for row in (root, child):
                self.assertEqual(row.strategy_id, strategy.id)
                self.assertEqual(row.source, EXPLORATION_SOURCE)
            self.assertEqual(gateway.payloads[0]["qty"], "2")

            canceled_legs = [_leg(TP_LEG, "take_profit", "canceled"), _leg(SL_LEG, "stop_loss", "canceled")]
            listed = [_parent(parent.client_order_id, "filled", filled_qty="2"), *canceled_legs,
                      _oco_root(root.client_order_id, qty="2", take="103.00", legs=False),
                      _oco_child(qty="2")]
            reconciled = reconcile_stock_paper_account(db, FakeAlpaca(
                account=_account_row(cash="99800"), positions=[position], orders=listed,
                activities=[entry_fill], lookup_rows={root.client_order_id: _oco_root(root.client_order_id, qty="2")},
            ))
            self.assertEqual(db.query(StockPaperOrder).filter_by(source="broker_import").count(), 0)
            self.assertNotIn("Externally submitted", reconciled.get("reason") or "")

            stopped = [_parent(parent.client_order_id, "filled", filled_qty="2"), *canceled_legs,
                       _oco_root(root.client_order_id, qty="2", status="canceled", legs=False),
                       _oco_child(qty="2", status="filled", filled_qty="2")]
            stop_fill = {"id": "fill-oco-stop", "activity_type": "FILL", "order_id": CHILD, "symbol": "SPY",
                         "side": "sell", "qty": "2", "price": "97", "commission": "0",
                         "transaction_time": (self.now + timedelta(minutes=9)).isoformat()}
            reconcile_stock_paper_account(db, FakeAlpaca(
                account=_account_row(cash="99994"), positions=[], orders=stopped,
                activities=[entry_fill, stop_fill],
            ))
            fill = db.query(StockPaperFill).filter_by(broker_activity_id="fill-oco-stop").one()
            self.assertEqual(db.get(StockPaperOrder, fill.order_id).strategy_id, strategy.id)
            holdings, attributed = _strategy_holdings(db, parent.account_id, "SPY", {strategy.id: "legacy_bracket"})
            self.assertTrue(attributed)
            self.assertEqual(holdings, {"legacy_bracket": Decimal("0")})

    def test_fresh_app_sell_reservation_defers_while_trading_is_enabled(self):
        with Session(self.engine) as db:
            self.legacy(db)
            db.add(StockPaperOrder(account_id=1, client_order_id="sp-reserved-sell", symbol="SPY", side="sell",
                                   quantity=Decimal("10"), order_type="limit", time_in_force="day",
                                   limit_price=Decimal("101"), reserved_cash=Decimal("0"), status="reserved",
                                   source="scheduled_paper_signal"))
            db.commit()
            gateway = RearmGateway(positions=[_position("10")])
            result = self.rearm(db, gateway)
            self.assertEqual(gateway.calls, 0)
            self.assertIn("reservation", result["results"][0]["reason"])
            # With the kill switch on the reservation cannot dispatch: arm.
            self.set_rules(db, kill_switch_enabled=True)
            self.rearm(db, gateway)
            self.assertEqual(gateway.calls, 1)

    def test_unsent_sell_reservation_past_its_grace_is_released_when_the_stop_is_restored(self):
        with Session(self.engine) as db:
            self.legacy(db)
            db.add(StockPaperOrder(account_id=1, client_order_id="sp-stuck-sell", symbol="SPY", side="sell",
                                   quantity=Decimal("10"), order_type="limit", time_in_force="day",
                                   limit_price=Decimal("101"), reserved_cash=Decimal("0"), status="reserved",
                                   source="scheduled_paper_signal",
                                   created_at=self.now - timedelta(minutes=30)))
            db.commit()
            gateway = RearmGateway(positions=[_position("10")])
            result = self.rearm(db, gateway)
            self.assertEqual(gateway.calls, 1)
            stuck = db.query(StockPaperOrder).filter_by(client_order_id="sp-stuck-sell").one()
            self.assertEqual(stuck.status, "cancelled")
            self.assertEqual(result["results"][0]["released_reservation_ids"], [stuck.id])
            # Nothing is left reserved against the shares, so only the new
            # exit group holds them and a later exit sell can replace it.
            reserved = db.query(StockPaperOrder).filter_by(symbol="SPY", status="reserved").count()
            self.assertEqual(reserved, 0)

    def test_partially_filled_entry_is_cancelled_after_grace_not_overlapped(self):
        """Gap (b): held legs never activate on a partial fill."""
        with Session(self.engine) as db:
            strategy, signal = self.seed_strategy(db)
            with ExitStack() as stack:
                self.gates(stack)
                plan = build_exit_plan(Decimal("100"), stop_loss_pct="0.03", take_profit_pct="0.03")
                order = reserve_stock_paper_order(
                    db, symbol="SPY", side="buy", quantity=Decimal("2"), reference_price=Decimal("100"),
                    idempotency_key="bracket-entry", source=EXPLORATION_SOURCE, signal_id=signal.id,
                    exit_plan=plan,
                )
                parent = dispatch_reserved_order(db, order.id, BracketGateway())
            fill_time = self.now - timedelta(minutes=10)
            position = {"symbol": "SPY", "qty": "1", "avg_entry_price": "100", "market_value": "100",
                        "current_price": "100"}
            reconcile_stock_paper_account(db, FakeAlpaca(
                account=_account_row(cash="99900"), positions=[position],
                orders=[_parent(parent.client_order_id, "partially_filled", filled_qty="1"),
                        _leg(TP_LEG, "take_profit", "held"), _leg(SL_LEG, "stop_loss", "held")],
                activities=[{"id": "fill-part", "activity_type": "FILL", "order_id": PARENT, "symbol": "SPY",
                             "side": "buy", "qty": "1", "price": "100", "commission": "0",
                             "transaction_time": fill_time.isoformat()}],
            ))
            account = db.query(StockPaperAccount).one()
            account.source_timestamp = self.now
            db.commit()
            gateway = RearmGateway(positions=[position | {"qty_available": "1"}])
            result = self.rearm(db, gateway)
            self.assertEqual(gateway.cancelled_order_ids, [PARENT])
            self.assertEqual(result["cancelled_partial_entries"], [parent.id])
            self.assertEqual(gateway.calls, 0)  # no OCO on top of held legs
            self.assertEqual(db.get(StockPaperOrder, parent.id).status, "pending_cancel")

            # Within the grace period nothing is cancelled.
            with patch.object(settings, "paper_exit_rearm_partial_entry_grace_minutes", 60):
                db.get(StockPaperOrder, parent.id).status = "partially_filled"
                db.commit()
                later = RearmGateway(positions=[position | {"qty_available": "1"}])
                self.rearm(db, later)
                self.assertEqual(later.cancelled_order_ids, [])
                self.assertEqual(later.calls, 0)


    def test_an_entry_the_broker_will_not_cancel_does_not_keep_the_stops_of_other_stocks_away(self):
        def run(db, error):
            self.reset(db)
            for symbol in ("IWM", "QQQ"):  # half filled for ten minutes
                db.add(StockPaperOrder(account_id=1, client_order_id=f"entry-{symbol}", broker_order_id=f"b-{symbol}", symbol=symbol,
                                       side="buy", status="partially_filled", order_class="bracket", quantity=Decimal("2"),
                                       source=EXPLORATION_SOURCE, submitted_at=self.now - timedelta(minutes=10)))
            db.commit()
            gateway = RearmGateway(positions=[_position("10")])
            accept = gateway.cancel_order

            def cancel(broker_order_id):
                if broker_order_id == "b-IWM":
                    raise error
                return accept(broker_order_id)

            gateway.cancel_order = cancel
            return gateway, lambda: self.rearm(db, gateway)

        with Session(self.engine) as db:
            self.legacy(db)
            gateway, go = run(db, StockPaperUnavailable("order is not cancelable", status_code=422))
            result = go()
            self.assertEqual(gateway.cancelled_order_ids, ["b-QQQ"])
            self.assertEqual((result["submitted_count"], [row["symbol"] for row in gateway.payloads]), (1, ["SPY"]))
            self.assertEqual(result["status"], "failed")  # IWM has no stop: the alert about that must not close
            self.assertIn("IWM: the rest of a purchase could not be cancelled", result["reason"])
            statuses = dict(db.query(StockPaperOrder.symbol, StockPaperOrder.status).filter_by(side="buy").all())
            self.assertEqual(statuses, {"IWM": "partially_filled", "QQQ": "pending_cancel"})
            for error in (StockPaperUnavailable("no answer"), StockPaperUnavailable("down", status_code=503),
                          StockPaperUnavailable("too many requests", status_code=429)):
                gateway, go = run(db, error)
                with self.subTest(str(error)), self.assertRaises(StockPaperUnavailable):
                    go()
                self.assertEqual(gateway.payloads, [])  # a stop sent to a silent broker could be lost

    def test_the_account_is_locked_again_after_a_refused_stop(self):
        from app.services import stock_exit_rearm

        with Session(self.engine) as db:
            self.legacy(db)
            with patch.object(stock_exit_rearm, "active_paper_account", wraps=stock_exit_rearm.active_paper_account) as locked:
                result = self.rearm(db, RearmGateway(positions=[_position("10")], reject_status=422))
            self.assertEqual(result["results"][0]["lots"][0]["status"], "rejected")
            self.assertEqual(locked.call_count, 2)

    # ------------------------------------------------ several lots, one symbol
    def lot(self, db, name, quantity, *, stop=0.03, side="buy", status="filled", **order):
        """A strategy's filled order: its share of the position, with its own stop distance and no broker stop."""
        strategy = db.query(Strategy).filter_by(name=name).one_or_none() if name else None
        if name and strategy is None:
            strategy = Strategy(name=name, strategy_type="rsi2_pullback", current_status="paper_trading_candidate",
                                is_active=True, parameters={"stop_loss_pct": stop})
            db.add(strategy)
            db.flush()
        number = db.query(StockPaperOrder).count() + 1
        row = StockPaperOrder(**{
            "account_id": 1, "client_order_id": f"lot-{number}", "symbol": "SPY", "side": side, "status": status,
            "quantity": Decimal(quantity), "source": f"source-{number}",
            "strategy_id": strategy.id if strategy else None} | order)
        db.add(row)
        db.flush()
        if status == "filled":
            db.add(StockPaperFill(account_id=1, order_id=row.id, broker_activity_id=f"fill-{number}", symbol="SPY",
                                  side=side, quantity=Decimal(quantity), price=Decimal("100"), fee=Decimal("0"), cost_known=True,
                                  filled_at=self.now - timedelta(hours=1), raw_payload={}))
        db.commit()
        return row

    def stop(self, db, quantity, strategy_id=None):
        """A live broker stop."""
        db.add(StockPaperOrder(
            account_id=1, client_order_id=f"resting-{db.query(StockPaperOrder).count()}", symbol="SPY", side="sell",
            quantity=Decimal(quantity), status="new", source="exit_rearm", strategy_id=strategy_id,
            leg_role="stop_loss", stop_price=Decimal("97")))
        db.commit()

    def sent(self, db, quantity="10", **position):
        """What one run sends: {strategy id: (shares, stop price)}, and the run's own report."""
        before = {row.id for row in db.query(StockPaperOrder)}
        gateway = RearmGateway(positions=[_position(quantity, **position)])
        result = self.rearm(db, gateway)
        rows = [row for row in db.query(StockPaperOrder) if row.id not in before and row.leg_role == "stop_loss"]
        self.assertEqual(sorted(p["qty"] for p in gateway.payloads), sorted(str(int(row.quantity)) for row in rows))
        return {row.strategy_id: (int(row.quantity), f"{row.stop_price.normalize():f}") for row in rows}, result

    def test_each_strategys_shares_get_their_own_stop(self):
        with Session(self.engine) as db:
            self.legacy(db)
            self.set_rules(db, position_take_profit_pct=0)
            first, second = self.lot(db, "first", 5), self.lot(db, "second", 3, stop=0.05)
            self.lot(db, "sold out", 4), self.lot(db, "sold out", 4, side="sell")
            sent, result = self.sent(db)
            # The two shares nobody bought are the account's own, at the account's distance.
            self.assertEqual(sent, {first.strategy_id: (5, "97"), second.strategy_id: (3, "95"), None: (2, "97")})
            # Named strategies come first, so they are covered before the leftover when shares are short.
            self.assertEqual([lot["strategy_id"] for lot in result["results"][0]["lots"]],
                             [first.strategy_id, second.strategy_id, None])
            self.assertNotIn("fractional_uncovered", result["results"][0])
            self.assertEqual(broker_stop_coverage(db, 1, "SPY"), Decimal("10"))

    def test_lots_never_add_up_to_more_than_the_position(self):
        with Session(self.engine) as db:
            self.legacy(db)
            first, second = self.lot(db, "first", 10), self.lot(db, "second", 4)
            sent, result = self.sent(db)
            self.assertEqual(sent, {first.strategy_id: (10, "97")})
            self.assertEqual(len(result["results"][0]["lots"]), 1)
            self.assertNotIn(second.strategy_id, sent)

    def test_shares_of_unknown_owner_are_protected_as_one_lot(self):
        for other, expected in ((4, {None: (10, "97")}), (0, None)):
            with self.subTest(other), Session(self.engine) as db:
                self.reset(db)
                self.set_rules(db, position_take_profit_pct=0)
                first = self.lot(db, "first", 12 - other, stop=0.05)
                if other:
                    self.lot(db, "second", other, stop=0.05)
                self.lot(db, None, 2, side="sell")
                # One holder: a sale with no owner can only have been that strategy's.
                self.assertEqual(self.sent(db)[0], expected or {first.strategy_id: (10, "95")})

    def test_an_old_sale_by_hand_does_not_hide_who_owns_the_shares_held_now(self):
        """The old holding was sold out by hand; today's two owners used to get the account's 3% stop, not their own."""
        with Session(self.engine) as db:
            self.reset(db)
            self.set_rules(db, position_take_profit_pct=0)
            self.lot(db, "old", 5)
            self.lot(db, None, 5, side="sell")
            first, second = self.lot(db, "first", 6, stop=0.10), self.lot(db, "second", 4, stop=0.05)
            self.assertEqual(self.sent(db)[0], {first.strategy_id: (6, "90"), second.strategy_id: (4, "95")})
        # Shares held since before the first recorded fill keep the holding open through such a sale.
        with Session(self.engine) as db:
            self.reset(db)
            self.set_rules(db, position_take_profit_pct=0)
            first = self.lot(db, "first", 5, stop=0.05)
            self.lot(db, None, 5, side="sell")
            self.assertEqual(self.sent(db)[0], {first.strategy_id: (5, "95"), None: (5, "97")})

    def test_a_partial_stop_leaves_only_the_rest_to_cover(self):
        with Session(self.engine) as db:
            self.legacy(db)
            self.set_rules(db, position_take_profit_pct=0)
            first = self.lot(db, "first", 6, stop=0.05)
            self.stop(db, 4, first.strategy_id)
            self.assertEqual(self.sent(db, available="6")[0],
                             {first.strategy_id: (2, "95"), None: (4, "97")})
        # A stop wider than its owner's lot already covers some of the unowned shares.
        with Session(self.engine) as db:
            self.reset(db)
            self.set_rules(db, position_take_profit_pct=0)
            first = self.lot(db, "first", 6, stop=0.05)
            self.stop(db, 8, first.strategy_id)
            sent, result = self.sent(db, available="2")
            self.assertEqual((sent, result["results"][0]["uncovered_quantity"]), ({None: (2, "97")}, "2"))
        # Two separate stops for one owner add up.
        with Session(self.engine) as db:
            self.reset(db)
            self.set_rules(db, position_take_profit_pct=0)
            self.stop(db, 4)
            self.stop(db, 3)
            self.assertEqual(self.sent(db, available="3")[1]["results"][0]["uncovered_quantity"], "3")
        # The broker says ten are free but four are already committed: never eight.
        with Session(self.engine) as db:
            self.reset(db)
            self.set_rules(db, position_take_profit_pct=0)
            self.stop(db, 4)
            self.assertEqual(self.sent(db, available="10")[0], {None: (6, "97")})

    def test_shares_held_by_a_lone_take_profit_are_not_sold_a_second_time(self):
        """Its stop is gone, and the broker's count of free shares is behind: wait, never sell twenty of ten."""
        with Session(self.engine) as db:
            self.legacy(db)
            self.stop(db, 10)
            row = db.query(StockPaperOrder).one()
            row.leg_role, row.order_type, row.stop_price, row.limit_price = "take_profit", "limit", None, Decimal("110")
            db.commit()
            sent, result = self.sent(db, available="10")
            self.assertEqual(sent, {})
            self.assertIn("no broker-available shares", result["results"][0]["lots"][0]["reason"])

    def test_the_newest_filled_entry_labels_the_stop(self):
        with Session(self.engine) as db:
            self.legacy(db)
            self.lot(db, "first", 6)
            entry = self.lot(db, "first", 6)
            self.lot(db, "first", 2, side="sell")
            self.lot(db, "first", 5, status="canceled")  # newer, but it bought nothing
            self.sent(db)
            row = db.query(StockPaperOrder).filter_by(leg_role="stop_loss").one()
            self.assertEqual((row.source, row.strategy_id), (entry.source, entry.strategy_id))

    def test_a_forward_trials_shares_are_left_to_its_approval(self):
        with Session(self.engine) as db:
            self.legacy(db)
            self.lot(db, "first", 10, trial_id="trial-1")
            sent, result = self.sent(db)
            self.assertEqual(sent, {})
            self.assertIn("forward-trial", result["results"][0]["lots"][0]["reason"])

    def test_short_of_shares_is_not_called_a_fraction(self):
        with Session(self.engine) as db:
            self.legacy(db, qty="1")
            lot = self.sent(db, "1", available="0")[1]["results"][0]["lots"][0]
            self.assertIn("no broker-available shares", lot["reason"])

    # --------------------------------------------------- prices and refusals
    def test_missing_or_zero_broker_figures_send_nothing(self):
        for field in ("qty_available", "current_price"):
            for value in (None, "", "0", "-1", "nan"):
                with self.subTest((field, value)), Session(self.engine) as db:
                    self.reset(db)
                    gateway = RearmGateway(positions=[_position("10") | {field: value}])
                    result = self.rearm(db, gateway)
                    self.assertEqual((gateway.calls, result["status"]), (0, "complete"))
                    if field == "current_price" or value not in ("0", "-1"):
                        self.assertIn("did not report", result["results"][0]["reason"])

    def test_the_brokers_entry_price_wins_and_the_ledgers_fills_in(self):
        for broker, ledger, expected in (("90", "100", "87.3"), (None, "100", "97"), (None, "0", None), ("0", "0", None)):
            with self.subTest((broker, ledger)), Session(self.engine) as db:
                self.reset(db)
                db.query(StockPaperPosition).one().average_entry_price = Decimal(ledger)
                db.commit()
                sent, result = self.sent(db, avg=broker)
                self.assertEqual(sent, {None: (10, expected)} if expected else {})
                if not expected:
                    self.assertIn("did not report", result["results"][0]["reason"])

    def test_a_price_exactly_at_the_stop_or_the_target(self):
        with Session(self.engine) as db:
            self.legacy(db)
            self.assertEqual(self.sent(db, price="97")[0], {})
        with Session(self.engine) as db:
            self.reset(db)
            gateway = RearmGateway(positions=[_position("10", price="103")])
            result = self.rearm(db, gateway)
            self.assertEqual((gateway.payloads[0]["type"], result["results"][0]["lots"][0]["take_profit_price"]),
                             ("stop", None))

    def test_the_run_and_its_record_name_the_prices_sent(self):
        from app.models.stock_paper import StockPaperLedgerEvent

        with Session(self.engine) as db:
            self.legacy(db)
            result = self.rearm(db, RearmGateway(positions=[_position("10")]))
            event = db.query(StockPaperLedgerEvent).filter_by(event_type="exit_rearm", status="submitted").one()
            for record in (event.payload, result["results"][0]["lots"][0]):
                self.assertEqual([Decimal(record[key]) for key in ("stop_price", "take_profit_price")], [97, 103])
            self.assertIs(result["paper_only"], True)

    def test_only_a_clear_refusal_is_treated_as_one(self):
        # Anything else may have reached the broker, so it halts until a lookup settles it.
        for status, outcome in ((400, "rejected"), (499, "rejected"), (408, "unknown"), (500, "unknown"),
                                (503, "unknown"), (302, "unknown")):
            with self.subTest(status), Session(self.engine) as db:
                self.reset(db)
                self.rearm(db, RearmGateway(positions=[_position("10")], reject_status=status))
                self.assertEqual(db.query(StockPaperOrder).one().status, outcome)
                self.assertEqual(db.query(StockPaperAccount).one().status,
                                 "halted" if outcome == "unknown" else "reconciled")

    def test_a_refusal_stops_that_symbol_and_the_next_still_gets_its_stop(self):
        with Session(self.engine) as db:
            both = [_position("10", symbol="QQQ"), _position("10")]
            initialize_stock_paper_account(db, FakeAlpaca(account=_account_row(), positions=both))
            db.add(RiskRule(name="rearm", value={"max_open_positions": 10}))
            account = db.query(StockPaperAccount).one()
            account.status, account.reconciliation_required = "reconciled", False
            db.commit()
            gateway = RearmGateway(positions=both)
            submit = gateway.submit_order

            def refuse_the_first(payload):
                if payload["symbol"] == "QQQ":
                    raise StockPaperUnavailable("rejected", status_code=422)
                return submit(payload)

            gateway.submit_order = refuse_the_first
            result = self.rearm(db, gateway)
            self.assertEqual([row["lots"][0]["status"] for row in result["results"]], ["rejected", "submitted"])

    def test_a_lost_answer_holds_up_only_its_own_symbol(self):
        """Every other stock waited for that one answer, and the next run could lose the next one."""
        with Session(self.engine) as db:
            rows = [_position("10", symbol=symbol) for symbol in ("DIA", "QQQ", "SPY")]
            initialize_stock_paper_account(db, FakeAlpaca(account=_account_row(), positions=rows))
            db.add(RiskRule(name="rearm", value={"max_open_positions": 10}))
            db.commit()
            gateway, sent = RearmGateway(positions=rows), []

            def submit(payload):
                sent.append(payload["symbol"])
                if payload["symbol"] == "DIA":
                    raise TimeoutError("network lost")
                if payload["symbol"] == "SPY" and sent.count("SPY") == 1:
                    raise StockPaperUnavailable("not this one", status_code=500)
                return {"id": f"stop-{payload['symbol']}", "client_order_id": payload["client_order_id"], "symbol": payload["symbol"],
                        "side": "sell", "qty": payload["qty"], "status": "new", "legs": []}

            gateway.submit_order = submit
            first = self.rearm(db, gateway)
            self.assertEqual((sent, first["status"], first["submitted_count"]), (["DIA", "QQQ", "SPY"], "halted", 1))
            self.assertEqual(db.query(StockPaperAccount).one().status, "halted")
            # SPY's order turns out never to have arrived; DIA's is still unanswered.
            db.query(StockPaperOrder).filter_by(symbol="SPY").one().status = "canceled"
            db.commit()
            second = self.rearm(db, gateway, now=self.now + timedelta(seconds=30))
            self.assertEqual(sent, ["DIA", "QQQ", "SPY", "SPY"])
            self.assertIn("uncertain for this symbol", second["results"][0]["reason"])

    def test_a_run_stops_when_the_broker_answers_nothing(self):
        """Each unclear order keeps "Cancel and flatten" from selling that stock for some minutes."""
        for answered, sent in ((set(), ["DIA", "IWM"]), ({"IWM"}, ["DIA", "IWM", "QQQ", "SPY"])):
            with self.subTest(answered=answered), Session(self.engine) as db:
                for table in reversed(Base.metadata.sorted_tables):
                    db.execute(table.delete())
                rows = [_position("10", symbol=symbol) for symbol in ("DIA", "IWM", "QQQ", "SPY", "XLE")]
                initialize_stock_paper_account(db, FakeAlpaca(account=_account_row(), positions=rows))
                db.add(RiskRule(name="rearm", value={"max_open_positions": 10}))
                db.commit()
                gateway, tried = RearmGateway(positions=rows), []

                def submit(payload):
                    tried.append(payload["symbol"])
                    if payload["symbol"] not in answered:
                        raise TimeoutError("network lost")
                    return {"id": "stop-1", "client_order_id": payload["client_order_id"], "symbol": payload["symbol"],
                            "side": "sell", "qty": payload["qty"], "status": "new", "legs": []}

                gateway.submit_order = submit
                self.rearm(db, gateway)
                self.assertEqual(tried, sent)

    # ------------------------------------------------------- what counts as halted
    def test_any_sign_of_a_halt_counts_as_one(self):
        for change in ({"status": "halted"}, {"reconciliation_required": True}, {"unexplained_residual": True}):
            with self.subTest(change), Session(self.engine) as db:
                self.reset(db)
                account = db.query(StockPaperAccount).one()
                for name, value in change.items():
                    setattr(account, name, value)
                db.commit()
                with patch.object(settings, "paper_exit_rearm_while_halted", False):
                    self.assertIn("halted", self.rearm(db, RearmGateway(positions=[_position("10")]))["reason"])
                self.assertTrue(self.rearm(db, RearmGateway(positions=[_position("10")]))["account_halted"])

    def test_a_sell_reservation_that_may_have_been_sent_is_not_released(self):
        for sent in ({"submission_attempted_at": datetime(2026, 1, 2, tzinfo=timezone.utc)}, {"broker_order_id": "x"}):
            with self.subTest(sent), Session(self.engine) as db:
                self.reset(db)
                db.add(StockPaperOrder(**{
                    "account_id": 1, "client_order_id": "sp-maybe-sent", "symbol": "SPY", "side": "sell",
                    "quantity": Decimal("10"), "status": "reserved", "source": "scheduled_paper_signal",
                    "created_at": self.now - timedelta(minutes=30)} | sent))
                db.commit()
                result = self.rearm(db, RearmGateway(positions=[_position("10")]))
                self.assertNotIn("released_reservation_ids", result["results"][0])
                self.assertEqual(db.query(StockPaperOrder).filter_by(client_order_id="sp-maybe-sent").one().status,
                                 "reserved")


if __name__ == "__main__":
    unittest.main()
