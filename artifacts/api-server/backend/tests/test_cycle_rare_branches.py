"""Parts of the trading round and of order sending that no other test ran.

Each one decides whether shares are sold, stay protected or are bought twice
when something else in the round fails.  Nothing reaches a broker.
"""
from contextlib import ExitStack
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from sqlalchemy.orm import Session

from app.models.stock_paper import StockPaperAccount, StockPaperOrder, StockPaperPosition
from app.services import stock_paper_autotrader as trader
from app.services.stock_exit_rearm import rearm_broker_exits
from app.services.stock_paper_ledger import StockPaperError, dispatch_reserved_order
from tests import test_stock_exit_rearm as rearm_tests, test_stock_paper_bracket_exits as bracket_tests
from tests.test_stock_paper_autotrader import _ModelDb
from tests.test_strategy_execution_policy import NOW, _PausedDb, _cycle, _position, _rising_frame, _rsi2, _signal

UTC = timezone.utc
AGES_AGO = datetime(2026, 1, 2, 15, 0, tzinfo=UTC)


def _rsi2_held(opened_at=AGES_AGO):
    return dict(holdings={"rsi2_pullback": Decimal("2")},
                lots={"opened_at": {"rsi2_pullback": opened_at}, "buyers": {"rsi2_pullback"}}, now=NOW)


def _db(*strategies):
    return _ModelDb(list(strategies or [_rsi2()]), {"StockPaperPosition": [_position("2")]})


# ------------------------------------------------------- the round's exits

def test_a_lot_held_too_long_is_sold_when_its_daily_prices_cannot_be_read():
    def broken(_db, _symbol):
        raise ValueError("no trusted daily history")

    real = trader._policy_exits

    def without_bars(*args, **kwargs):
        with patch.object(trader, "_daily_frame", side_effect=broken):
            return real(*args, **kwargs)

    with patch.object(trader, "_policy_exits", side_effect=without_bars):
        result, calls, _ = _cycle(_db(), _signal("HOLD"), frame=_rising_frame(), **_rsi2_held())
    row = next(item for item in result["results"] if item.get("exit_policy"))
    assert row["exit_policy"]["reason"] == "time_stop"
    assert calls.reserve.call_args.kwargs["side"] == "sell"


def test_a_failed_exit_check_on_one_stock_leaves_the_next_stock_its_exit():
    real = trader._policy_exits

    def fails_on_the_first(db, account, symbol, *args):
        if symbol == "QQQ":
            raise RuntimeError("unreadable lot")
        return real(db, account, symbol, *args)

    with patch.object(trader, "_policy_exits", side_effect=fails_on_the_first):
        result, calls, _ = _cycle(_db(), _signal("HOLD"), symbols=("QQQ", "SPY"), frame=_rising_frame(),
                                  **_rsi2_held())
    failed = next(item for item in result["results"] if item["strategy"] == "exit_policy")
    assert (failed["symbol"], failed["status"]) == ("QQQ", "failed") and "unreadable lot" in failed["reason"]
    assert [call.kwargs["symbol"] for call in calls.reserve.call_args_list] == ["SPY"]


@pytest.mark.parametrize("cleanup", ["cancel_stale_exit_entries", "cancel_aged_open_exits"])
def test_exits_run_when_the_broker_refuses_the_rounds_clean_up(cleanup):
    with patch.object(trader, cleanup, side_effect=StockPaperError("broker did not answer")):
        if cleanup == "cancel_stale_exit_entries":   # the harness replaces this one itself
            with patch("tests.test_strategy_execution_policy.patch", side_effect=_keep(cleanup)):
                result, calls, _ = _cycle(_db(), _signal("HOLD"), frame=_rising_frame(), **_rsi2_held())
        else:
            result, calls, _ = _cycle(_db(), _signal("HOLD"), frame=_rising_frame(), **_rsi2_held())
    key = "stale_entry_cancellations" if cleanup == "cancel_stale_exit_entries" else "stale_exit_cancellations"
    assert result[key] == {"status": "blocked", "reason": "broker did not answer"}
    assert calls.reserve.call_args.kwargs["side"] == "sell"


def _keep(name):
    """The harness's ``patch``, leaving ``name`` as this test set it."""
    def chosen(target, *args, **kwargs):
        if target.endswith("." + name):
            return patch.dict({}, {})
        return patch(target, *args, **kwargs)
    chosen.object = patch.object
    return chosen


def test_a_sell_with_nothing_held_is_not_sent():
    legacy = SimpleNamespace(id=1, strategy_type="legacy_bracket", current_status="paper_trading_candidate",
                             is_active=True, parameters={})
    result, calls, _ = _cycle(_ModelDb([legacy], {}), _signal("SELL"), now=NOW)
    calls.reserve.assert_not_called()
    assert result["results"][0]["reason"] == "sell signal has no long position"


@pytest.mark.parametrize("holdings, attributed, sold", [
    ({"legacy_bracket": Decimal("2")}, True, True),      # its own shares
    ({"rsi2_pullback": Decimal("2")}, True, False),      # another strategy's
    ({}, False, False),                                  # nobody knows whose
])
def test_a_strategy_moved_to_shadow_still_sells_its_own_shares_and_only_those(holdings, attributed, sold):
    shadow = SimpleNamespace(id=1, strategy_type="legacy_bracket", current_status=trader.SHADOW_STATUS,
                             is_active=True, parameters={})

    def signal(db, symbol, strategy_type):
        return _signal("SELL" if strategy_type == "legacy_bracket" else "HOLD")(db, symbol, strategy_type)

    result, calls, _ = _cycle(_db(shadow, _rsi2()), signal, holdings=holdings, attributed=attributed, now=NOW)
    rows = [item for item in result["results"] if item["strategy"] == "legacy_bracket"]
    assert calls.reserve.call_count == int(sold)
    assert len(rows) == 1 and rows[0]["status"] == ("submitted" if sold else "observed")


def test_an_applied_parameter_set_rules_the_entry_stop_and_the_time_stop():
    override = {"rsi2_pullback": {"parameters": {**_rsi2().parameters, "stop_loss_pct": 0.05, "max_holding_sessions": 3},
                                  "parameter_set_id": 9, "version": 2}}
    feedback = {"overrides": override, "enforced_types": set(), "weights": {}, "allocation_features": {}, "summary": {}}
    with patch.object(trader, "_loss_feedback_context", return_value=feedback):
        _result, calls, _ = _cycle(_ModelDb([_rsi2()], {}), _signal("BUY"), now=NOW)
        assert calls.reserve.call_args.kwargs["exit_plan"]["stop_price"] == Decimal("95.00")   # its row says 10%
        four_days = NOW - timedelta(days=6)   # four sessions; its row allows ten
        flat = _rising_frame().assign(close=100.0)
        result, calls, _ = _cycle(_db(), _signal("HOLD"), frame=flat, **_rsi2_held(four_days))
    row = next(item for item in result["results"] if item.get("exit_policy"))
    assert row["exit_policy"]["reason"] == "time_stop" and calls.reserve.call_args.kwargs["side"] == "sell"


def test_an_applied_parameter_set_also_rules_the_time_stop_of_a_paused_strategy():
    """The strategy is out of the round; the shares it bought keep the exits they were bought with."""
    applied = {"parameters": {**_rsi2().parameters, "max_holding_sessions": 3}, "parameter_set_id": 9, "version": 2}
    feedback = {"overrides": {"rsi2_pullback": applied}, "enforced_types": set(), "weights": {},
                "allocation_features": {}, "summary": {}}
    db = _PausedDb([_rsi2()], {"StockPaperPosition": [
        SimpleNamespace(symbol="SPY", current_price=Decimal("100"), observed_at=NOW, **vars(_position("2")))]})
    with patch.object(trader, "_loss_feedback_context", return_value=feedback):
        _result, calls, _ = _cycle(db, _signal("HOLD"), frame=_rising_frame().assign(close=100.0),
                                   **_rsi2_held(NOW - timedelta(days=6)))   # four sessions; its row allows ten
    assert calls.reserve.call_args.kwargs["side"] == "sell"


# ------------------------------------------------------- an answer without an order number

def test_a_purchase_answered_without_a_number_is_held_as_uncertain_and_never_sent_twice():
    class Nameless(bracket_tests.BracketGateway):
        def submit_order(self, payload):
            return {**super().submit_order(payload), "id": None}

    case = bracket_tests.BracketLedgerTests("test_reserve_rejects_fractional_bracket_quantity")
    case.setUp()
    try:
        with Session(case.engine) as db, ExitStack() as stack:
            case.gates(stack)
            _strategy, signal = case.seed(db)
            order_id, gateway = case.reserve_entry(db, signal).id, Nameless()
            for _attempt in range(2):
                try:
                    dispatch_reserved_order(db, order_id, gateway)
                except StockPaperError:
                    db.rollback()
            order = db.get(StockPaperOrder, order_id)
            assert gateway.calls == 1 and order.uncertain_submission is True and order.reserved_cash > 0
            assert db.query(StockPaperAccount).one().reconciliation_required is True
    finally:
        case.tearDown()


def test_a_stop_answered_without_a_number_stops_the_run_and_is_not_sent_twice():
    class Nameless(rearm_tests.RearmGateway):
        def submit_order(self, payload):
            return {**super().submit_order(payload), "id": ""}

    case = rearm_tests.ExitRearmTests("test_stop_disabled_skips")
    case.setUp()
    try:
        with Session(case.engine) as db:
            case.legacy(db)
            gateway = Nameless(positions=[rearm_tests._position()])
            for _attempt in range(2):
                rearm_broker_exits(db, gateway=gateway, now=case.now)
            stop = db.query(StockPaperOrder).filter_by(side="sell").one()
            assert gateway.calls == 1 and stop.uncertain_submission is True
            assert db.query(StockPaperPosition).one().quantity == 10
    finally:
        case.tearDown()
