"""Mistakes in the trading cycle and the recovery path that the existing tests did not notice (12-31 run).

The cycle's own tests use a stand-in database that ignores every filter, so
a query that read the wrong rows (an inactive risk rule, another account)
looked fine.  These use a real one.
"""
from __future__ import annotations

from datetime import timedelta
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from sqlalchemy.exc import OperationalError

from app.core.config import settings
from app.models import RiskRule, StockMonitoringSnapshot, StockPaperRecoveryState
from app.models.stock_paper import StockPaperOrder, StockPaperPosition
from app.services import stock_paper_autotrader as cycle
from app.services import stock_recovery as recovery
from app.services.stock_paper_ledger import StockPaperError
from tests.test_entry_protections import NOW, _seed_account, sqlite_db  # noqa: F401
from tests.test_stock_paper_autotrader import _MA, _ModelDb, _run, _stop_position

pytestmark = pytest.mark.usefixtures("legacy_technical_exits")


def test_the_cycle_uses_the_active_risk_rules_not_a_retired_set(sqlite_db):  # noqa: F811
    sqlite_db.add_all([
        RiskRule(name="retired", value={"position_stop_loss_pct": 0}, is_active=False),
        RiskRule(name="active", value={"position_stop_loss_pct": "0.05"}, is_active=True)])
    sqlite_db.commit()

    class RealRules(_ModelDb):
        def query(self, model):
            return sqlite_db.query(model) if model is RiskRule else super().query(model)

    # 9.1% under water: the active 5% stop sells; the retired set has the stop switched off.
    _result, reserve = _run(RealRules([_MA], {"StockPaperPosition": [_stop_position("110")]}),
                            {"moving_average_crossover": "HOLD"}, {})
    assert reserve.call_count == 1 and reserve.call_args.kwargs["side"] == "sell"


def _order(db, account, symbol, *, side="buy", status="accepted", at=NOW, **extra):
    row = StockPaperOrder(account_id=account.id, client_order_id=f"{symbol}-{side}-{db.query(StockPaperOrder).count()}",
                          symbol=symbol, side=side, quantity=Decimal(1), status=status, source=cycle.SCHEDULED_SOURCE,
                          created_at=at, updated_at=at, **extra)
    db.add(row)
    db.flush()
    return row


def test_the_sector_limit_counts_this_accounts_holdings_and_open_buys(sqlite_db):  # noqa: F811
    account = _seed_account(sqlite_db)
    for number, (owner, symbol, quantity) in enumerate([
            (account.id, "AAPL", 1), (account.id, "MSFT", 0), (account.id + 1, "NVDA", 1)]):
        sqlite_db.add(StockPaperPosition(id=number + 1, account_id=owner, symbol=symbol, quantity=Decimal(quantity),
                                         average_entry_price=Decimal(1), observed_at=NOW,
                                         raw_payload={}))
    _order(sqlite_db, account, "JPM")
    _order(sqlite_db, account, "XOM", side="sell")
    _order(sqlite_db, account, "CVX", status="filled")
    groups = cycle._sector_exposure(sqlite_db, account.id)
    assert set().union(*groups.values()) == {"AAPL", "JPM"}


@pytest.mark.parametrize("price,quantity,expected,why", [
    ("59", 1, Decimal(59), None), ("0", 1, None, "no broker mark"), (None, 1, None, "no broker mark"), ("59", 0, None, None)])
def test_an_exit_is_never_priced_at_nothing(price, quantity, expected, why):
    position = SimpleNamespace(symbol="NFLX", quantity=Decimal(quantity), observed_at=NOW,
                               current_price=None if price is None else Decimal(price))
    db = SimpleNamespace(info={"stock_paper_cycle_reads": {"account_id": 1, "positions": {"NFLX": position}}})
    got, reason = cycle._exit_fallback_price(db, SimpleNamespace(id=1), "NFLX", NOW)
    assert got == expected and (why in reason if why else reason is None)


def test_an_exit_sell_is_sent_again_eight_times_and_waits_after_a_rejection(sqlite_db):  # noqa: F811
    account = _seed_account(sqlite_db)
    wait = timedelta(minutes=settings.paper_exit_reject_retry_minutes)
    row = _order(sqlite_db, account, "QQQ", side="sell", status="rejected", at=NOW, submission_attempted_at=NOW)
    with pytest.raises(StockPaperError, match="rejected the last exit sell"):
        cycle._sell_key(sqlite_db, account.id, "QQQ", "base", NOW + wait - timedelta(seconds=1))
    later = NOW + wait
    assert cycle._sell_key(sqlite_db, account.id, "QQQ", "base", later) == cycle.sell_retry_key("base", 1)
    row.status = "cancelled"
    for _ in range(cycle.SELL_RETRY_LIMIT - 1):
        _order(sqlite_db, account, "QQQ", side="sell", status="cancelled", submission_attempted_at=NOW)
    assert cycle._sell_key(sqlite_db, account.id, "QQQ", "base", later) == cycle.sell_retry_key("base", 8)
    _order(sqlite_db, account, "QQQ", side="sell", status="cancelled", submission_attempted_at=NOW)
    with pytest.raises(StockPaperError, match="re-issued 8 times"):
        cycle._sell_key(sqlite_db, account.id, "QQQ", "base", later)


# ---------------------------------------------------------------- recovery

class DeadlockDetected(Exception):
    pass


@pytest.mark.parametrize("failures,error,calls,paused", [
    (0, DeadlockDetected, 1, True), (2, DeadlockDetected, 3, True),
    (3, DeadlockDetected, 3, False), (1, ValueError, 1, False)])
def test_a_stop_button_that_loses_a_deadlock_is_pressed_again(failures, error, calls, paused):
    tried = []

    def pause(_db, **_):
        tried.append(1)
        if len(tried) <= failures:
            raise OperationalError("UPDATE", {}, error())
        return "paused"

    with patch.object(recovery, "enter_stock_recovery", side_effect=pause):
        db = SimpleNamespace(rollback=lambda: None)
        if paused:
            assert recovery.enter_operator_pause(db, actor="t", reason="t") == "paused"
        else:
            with pytest.raises(OperationalError):
                recovery.enter_operator_pause(db, actor="t", reason="t")
    assert len(tried) == calls


@pytest.mark.parametrize("key,status,extra,clear", [
    ("execution.fill_divergence", "unknown", {"message": "No broker fills yet"}, True),
    ("execution.fill_divergence", "unknown", {"message": "the check failed"}, False),
    ("execution.fill_divergence", "breach", {"message": "No broker fills yet"}, False),
    ("risk.concentration", "unknown", {"details": {"position_count": 0}}, True),
    ("risk.concentration", "unknown", {"details": {"position_count": 1}}, False),
    ("risk.concentration", "breach", {"details": {"position_count": 0}}, False),
])
def test_only_a_check_with_nothing_to_measure_may_be_unknown(sqlite_db, key, status, extra, clear):  # noqa: F811
    account = _seed_account(sqlite_db)
    account.last_reconciled_at = NOW
    sqlite_db.add(StockMonitoringSnapshot(monitor_key="stock_continuous_monitor", generated_at=NOW,
                                          status="breach" if status == "breach" else "warning",
                                          checks=[{"key": key, "status": status, **extra}], actions=[], source="t"))
    sqlite_db.commit()
    with patch.object(recovery, "active_paper_account", return_value=account):
        got, why = recovery._fresh_monitoring_is_clear(sqlite_db, NOW)
    assert got is clear, why


@pytest.mark.parametrize("change,refusal", [
    ({"accounting_verified": False}, "Complete broker accounting"),
    ({"costs_known": False}, "Complete broker accounting"),
    ({"digest": "an earlier review"}, "review evidence is stale"),
    ({"unexplained_residual": True}, "residual remains unresolved"),
    ({}, "passed every accounting check"),
])
def test_trading_resumes_only_on_a_review_of_the_current_books(sqlite_db, change, refusal):  # noqa: F811
    account = _seed_account(sqlite_db)
    account.activity_contract, account.last_reconciled_at, account.reconciliation_required = "alpaca-activities-v2", NOW, False
    account.accounting_verified = change.get("accounting_verified", True)
    account.costs_known = change.get("costs_known", True)
    account.unexplained_residual = change.get("unexplained_residual", False)
    state = StockPaperRecoveryState(id=1, status="revalidation_required", flatten_policy="none", updated_by="t",
                                    accounting_review_required=True, accounting_reviewed_at=NOW, accounting_reviewed_by="t")
    sqlite_db.add(state)
    sqlite_db.flush()
    state.accounting_review_digest = change.get("digest") or recovery._accounting_review_digest(account, sqlite_db)
    sqlite_db.commit()
    with patch.object(recovery, "_now", return_value=NOW), \
         patch.object(recovery, "_account_after_state", return_value=account), \
         patch.object(recovery, "_paper_research_policy_ready", return_value=False), \
         patch.object(recovery, "in_flight_orders", side_effect=StockPaperError("passed every accounting check")), \
         pytest.raises(StockPaperError, match=refusal):
        recovery.resume_stock_paper_after_revalidation(sqlite_db, actor="operator", reason="checked")


def test_no_strategy_buys_a_stock_while_its_stop_is_selling_it():
    # The BUY comes from a strategy that holds none of it, so only the stop stands in its way.
    db = _ModelDb([_MA], {"StockPaperPosition": [_stop_position("110")]})
    result, reserve = _run(db, {"moving_average_crossover": "BUY"}, {"macd_momentum": Decimal("4")})
    assert [call.kwargs["side"] for call in reserve.call_args_list] == ["sell"]
    refused = next(row for row in result["results"] if row["strategy"] == "moving_average_crossover")
    assert refused["reason"] == "protective stop is exiting this symbol"
