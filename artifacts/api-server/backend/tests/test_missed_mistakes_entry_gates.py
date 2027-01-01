"""What holds one purchase back, with everything else in order (1 January deliberate-mistake run)."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from decimal import Decimal as D
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from app.models import AuditLog, StrategySignal
from app.services import stock_paper_autotrader as cycle, stock_paper_ledger as ledger
from tests.test_loss_feedback_loop import _strategy, db  # noqa: F401  (fixture)

NOW = datetime(2027, 1, 4, 16, 0, tzinfo=timezone.utc)
KINDS = {1: "a", 2: "b"}


def _order(side="buy", strategy_id=2, leg=None):
    return SimpleNamespace(side=side, strategy_id=strategy_id, leg_role=leg)


def _ask(*, mode=None, holdings=None, pending=(), exiting=False, held=frozenset(), **more):
    """Ask for strategy "a" to buy SPY; returns (reason or None, notes, what the limits were asked)."""
    asked = []

    def check(symbol, signal, *, exploring):
        asked.append(exploring)

    gates = SimpleNamespace(**{
        "type_by_id": KINDS, "news_exits_only": set(), "held_exits_only": set(), "lane_book": set(), "lane_admitted": {}, "cycle_buyers": {},
        "entry_limits": SimpleNamespace(held=set(held), check=check), "protections": SimpleNamespace(check=lambda *_: None), "now": NOW,
        "market_events": [], "sector_groups": {}, "sector_cap": 0, "date_caps": SimpleNamespace(check=lambda *_: None), "lane_sectors": {},
        "meta_label": SimpleNamespace(allows_buy=lambda *_: (True, ""))} | more)
    with patch.object(cycle, "earnings_blackout", return_value=None), patch.object(cycle, "earnings_known", return_value=more.get("known", True)):
        block, notes = cycle._entry_refusal(gates, "SPY", SimpleNamespace(strategy_type="a", parameters={}), {}, mode=mode,
                                            holdings={k: D(v) for k, v in (holdings or {}).items()}, pending=list(pending), exiting=exiting)
    return (block or {}).get("reason"), notes, asked


def test_with_nothing_in_the_way_a_purchase_goes_on():
    assert _ask() == (None, {}, [False])
    assert _ask(mode="explore") == (None, {}, [True])
    assert _ask(known=False)[1] == {"earnings_unknown": True}
    assert _ask(market_events=None)[1] == {"event_calendar_unknown": True}


@pytest.mark.parametrize("case,words", [
    ({"holdings": {"b": "3"}}, "b already holds"), ({"pending": [_order()]}, "b already holds"), ({"pending": [_order(strategy_id=9)]}, "an unattributed order"),
    ({"held": {"SPY"}}, "an unattributed position"), ({"cycle_buyers": {"SPY": {"b"}}}, "b already holds"),
    ({"holdings": {"a": "3"}}, "no pyramiding"), ({"pending": [_order(strategy_id=1)]}, "no pyramiding")])
def test_one_strategy_in_one_stock(case, words):
    assert words in _ask(**case)[0]


@pytest.mark.parametrize("case", [{"holdings": {"b": "0", "a": "0"}}, {"cycle_buyers": {"QQQ": {"b"}}}, {"cycle_buyers": {"SPY": {"a"}}}])
def test_shares_sold_or_another_stock_hold_nothing_back(case):
    assert _ask(**case)[0] is None


def test_a_waiting_sale_or_stop_is_no_second_buyer():
    assert cycle._other_holders("SPY", "a", {}, [_order("sell"), _order("sell", leg="stop_loss"), _order(leg="take_profit")], KINDS, {}, set()) == []


def test_a_purchase_held_overnight_keeps_clear_of_the_next_mornings_news():
    with patch.object(cycle, "event_blackout", lambda _events, _now, *, holds_overnight: {"reason": "Fed tomorrow"} if holds_overnight else None):
        assert _ask()[0] == "Fed tomorrow"


@pytest.mark.parametrize("pending,exiting", [([], False), ([_order("sell")], True), ([_order("sell", leg="stop_loss")], False), ([_order("buy")], False)])
def test_before_the_learning_budget_is_given_out_a_sale_under_way_counts(pending, exiting):
    seen = []

    def refuse(*_args, **kwargs):
        seen.append(kwargs["exiting"])
        return {"reason": "already held"} if exiting else None, {}

    row = SimpleNamespace(strategy_type="a", current_status="research")
    with patch.multiple(cycle, _strategy_holdings=lambda *_: ({}, True), _pending_orders=lambda *_: pending, _entry_refusal=refuse,
                        pending_entries=lambda *_: [{"symbol": "SPY", "strategy_type": "a"}]):
        out = cycle._gate_refused_learning_buys(None, SimpleNamespace(id=1), SimpleNamespace(type_by_id={}), {("SPY", "a"): {}}, [row], {}, {})
    assert seen == [exiting] and out == ({("SPY", "a"): "already held"} if exiting else {})


# ------------------------------------------------------------------------ the record

def test_a_note_on_a_signal_keeps_what_was_there(db):  # noqa: F811
    row = StrategySignal(strategy_id=_strategy(db, "a").id, symbol="SPY", signal_time=NOW, action="BUY", features={"atr": 2})
    db.add(row)
    db.flush()
    cycle._tag_signal(db, row.id, "sizing", {"mode": "x"})
    assert row.features == {"atr": 2, "sizing": {"mode": "x"}}
    cycle._tag_signal_news(db, row.id, {"articles": 3})
    assert row.features["news_context"]["discovered"] is True and row.features["news_context"]["articles"] == 3 and row.features["atr"] == 2
    cycle._tag_signal(db, row.id + 1, "sizing", {})  # no such signal: nothing happens


def test_what_became_of_the_buys_is_counted_and_marked_as_paper(db):  # noqa: F811
    rows = [{"symbol": s, "strategy": "a", "signal_action": "BUY", "status": status} for s, status in (("A", "skipped"), ("B", "skipped"), ("C", None))]
    cycle._record_buy_outcomes(db, rows, NOW)
    saved = db.query(AuditLog).filter_by(action=cycle.BUY_OUTCOME_ACTION).one().payload
    assert saved["counts"] == {"skipped": 2, "unknown": 1} and saved["paper_only"] is True


# --------------------------------------------------- a held stock outside today's list

def _held(**rows):
    return SimpleNamespace(info={"stock_paper_cycle_reads": {"account_id": 1, "positions": {
        name: SimpleNamespace(symbol=name, quantity=quantity, current_price=D("50"), observed_at=NOW) for name, quantity in rows.items()}}})


def test_only_a_stock_with_shares_comes_back_into_the_round():
    account = SimpleNamespace(id=1)
    assert cycle._held_outside_cycle(_held(AAA=D("2"), BBB=D("0"), CCC=None, DDD=D("-1")), account, set(), frozenset()) == {"AAA"}
    for name, price in (("AAA", D("50")), ("BBB", None), ("CCC", None), ("DDD", None)):
        found = cycle._exit_fallback_price(_held(AAA=D("2"), BBB=D("0"), CCC=None, DDD=D("-1")), account, name, NOW)
        assert found == (price, None)
    edge = ledger.EXIT_BROKER_MARK_MAX_AGE
    assert cycle._exit_fallback_price(_held(AAA=D("2")), account, "AAA", NOW + edge)[0] == D("50")
    assert cycle._exit_fallback_price(_held(AAA=D("2")), account, "AAA", NOW + edge + timedelta(seconds=1))[0] is None


def test_its_minute_price_may_skip_quiet_minutes():
    def observation(_db, symbol, *, allow_session_gaps):
        if not allow_session_gaps:
            raise ValueError("a minute is missing")
        return {"close": 12.5}

    with patch("app.services.trusted_data.trusted_intraday_observation", observation):
        assert cycle._minute_price(SimpleNamespace(rollback=lambda: None), "AAA") == D("12.5")
