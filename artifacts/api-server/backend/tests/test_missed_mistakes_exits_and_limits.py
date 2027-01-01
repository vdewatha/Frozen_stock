"""The app's own stop, whose shares a lot is, same-day retries and the entry limits.

Each test names a deliberate mistake that no test noticed on 1 January.
"""
from __future__ import annotations

from contextlib import nullcontext
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from app.core.config import settings
from app.services import stock_exit_rearm, stock_paper_autotrader as cycle
from app.services.stock_paper_autotrader import _EntryLimits, _buy_key, _never_sent, _pending_orders, _protective_stop, _sell_key
from tests.test_loss_feedback_loop import db  # noqa: F401  (fixture)
from tests.test_reentry_keys import BASE, NOW, _entry, book  # noqa: F401  (fixture)

UTC, D = timezone.utc, Decimal
MIDNIGHT = datetime(2026, 11, 6, 5, 0, tzinfo=UTC)  # 00:00 New York


# ------------------------------------------------------------------ orders under way

def test_only_this_stocks_open_orders_of_this_account_are_under_way(book):  # noqa: F811
    db, account, strategy, ledger = book  # noqa: F811
    mine = _entry(ledger, strategy, "accepted", NOW)
    _entry(ledger, strategy, "accepted", NOW, symbol="SPY")
    _entry(ledger, strategy, "filled", NOW)
    _entry(ledger, strategy, "accepted", NOW).account_id = account.id + 1
    db.flush()
    assert [row.id for row in _pending_orders(db, account.id, "DIA")] == [mine.id]


# ---------------------------------------------------------------- same-day retries

def test_the_day_begins_at_midnight_in_new_york(book):  # noqa: F811
    db, account, strategy, ledger = book  # noqa: F811
    _entry(ledger, strategy, "filled", MIDNIGHT - timedelta(seconds=1))
    assert _buy_key(db, account.id, "DIA", BASE, {strategy.id}, NOW) == BASE
    _entry(ledger, strategy, "filled", MIDNIGHT)
    assert _buy_key(db, account.id, "DIA", BASE, {strategy.id}, NOW) == f"{BASE}:retry1"
    sale = _entry(ledger, strategy, "cancelled", MIDNIGHT)
    sale.side = "sell"
    db.flush()
    assert _sell_key(db, account.id, "DIA", "base", NOW) == "base:retry1"


def test_buys_the_broker_never_saw_are_counted_apart_from_real_entries(book, monkeypatch):  # noqa: F811
    db, account, strategy, ledger = book  # noqa: F811
    monkeypatch.setattr(settings, "paper_max_entries_per_symbol_per_day", 100)
    for _ in range(7):
        row = _entry(ledger, strategy, "cancelled", NOW - timedelta(hours=1))
        row.broker_order_id = None
    _entry(ledger, strategy, "filled", NOW - timedelta(hours=2))
    db.flush()
    assert _buy_key(db, account.id, "DIA", BASE, {strategy.id}, NOW) == f"{BASE}:retry8"
    eighth = _entry(ledger, strategy, "cancelled", NOW - timedelta(hours=1))
    eighth.broker_order_id = None
    db.flush()
    with pytest.raises(cycle.EntryRetryBlocked, match="^8 BUYs in DIA were refused"):
        _buy_key(db, account.id, "DIA", BASE, {strategy.id}, NOW)


@pytest.mark.parametrize("status,tried,broker_id,never", [
    ("cancelled", None, None, True), ("expired", None, None, True), ("cancelled", NOW, None, False),
    ("cancelled", None, "b-1", False), ("cancelled", NOW, "b-1", False), ("filled", None, None, False), ("rejected", None, None, False)])
def test_never_sent_needs_all_three_signs(status, tried, broker_id, never):
    row = SimpleNamespace(status=status, submission_attempted_at=tried, broker_order_id=broker_id)
    assert _never_sent(row) is never


@pytest.mark.parametrize("key", ["buy", "sell"])
def test_the_wait_after_a_refusal_counts_from_the_refusal_and_ends_on_the_minute(book, key):  # noqa: F811
    db, account, strategy, ledger = book  # noqa: F811
    minutes = settings.paper_entry_reject_retry_minutes if key == "buy" else settings.paper_exit_reject_retry_minutes
    row = _entry(ledger, strategy, "rejected", NOW - timedelta(hours=3))  # written hours ago, refused just now
    row.side, row.updated_at = key, NOW
    db.flush()

    def ask(now):
        return _buy_key(db, account.id, "DIA", BASE, {strategy.id}, now) if key == "buy" else _sell_key(db, account.id, "DIA", BASE, now)

    with pytest.raises((cycle.EntryRetryBlocked, cycle.StockPaperError), match="retry after"):
        ask(NOW + timedelta(minutes=minutes, seconds=-1))
    assert ask(NOW + timedelta(minutes=minutes)) == f"{BASE}:retry1"


def test_an_unsent_buy_is_given_back_only_when_the_ledger_agrees():
    calls = []
    fake = SimpleNamespace(rollback=lambda: calls.append("rollback"))
    with patch.object(cycle, "release_unsubmitted_reservation", lambda _db, number, _why: calls.append(number)):
        assert cycle._release_unsent_buy(fake, 7, "why") is True
        assert cycle._release_unsent_buy(fake, None, "why") is False
    assert calls == [7]
    with patch.object(cycle, "release_unsubmitted_reservation", side_effect=RuntimeError("it is at the broker")):
        assert cycle._release_unsent_buy(fake, 8, "why") is False
    assert calls == [7, "rollback"]


# ----------------------------------------------------------------------- whose shares

def _lots(**more):
    return {"holdings": {"a": D("3"), "b": D("0")}, "attributed": True, "owner_ids": {"a": 11, "b": 12}, "opened_at": {"a": NOW, "b": NOW},
            "buyers": {"a", "b"}} | more


def test_a_sale_belongs_to_the_only_strategy_that_still_holds():
    with patch.object(cycle, "_strategy_lots", return_value=_lots()):
        assert cycle._sell_owner_id(None, 1, "SPY", {}, D("3")) == 11
        assert cycle._sell_owner_id(None, 1, "SPY", {}, D("4")) is None
    with patch.object(cycle, "_strategy_lots", return_value=_lots(holdings={"a": D("3"), "b": D("2")})):
        assert cycle._sell_owner_id(None, 1, "SPY", {}, D("2")) is None


@pytest.mark.parametrize("lots,due", [
    (_lots(), ["a"]),                                                  # b has sold its shares
    (_lots(attributed=False), []),                                     # two bought, and nobody knows whose the rest is
    (_lots(attributed=False, buyers={"b"}, holdings={}), ["b"]),       # one buyer only: it is b's
    (_lots(opened_at={}), []),
])
def test_a_timed_exit_is_asked_for_own_shares_only(lots, due):
    rows = [SimpleNamespace(strategy_type="a"), SimpleNamespace(strategy_type="b")]
    reads = []
    with patch.object(cycle, "_strategy_lots", return_value=lots), \
         patch.object(cycle, "_position", return_value=SimpleNamespace(quantity=D("3"))), \
         patch.object(cycle, "_daily_frame", lambda *_: reads.append(1)), \
         patch.object(cycle, "evaluate_policy_exit", lambda row, *_: {"rule": "time stop"}):
        out = cycle._policy_exits(None, SimpleNamespace(id=1), "SPY", NOW, rows, {})
    assert [row.strategy_type for row, _why in out] == due
    assert len(reads) == bool(due)


@pytest.mark.parametrize("position", [None, SimpleNamespace(quantity=None), SimpleNamespace(quantity=D("0")), SimpleNamespace(quantity=D("-2"))])
def test_no_timed_exit_without_shares(position):
    with patch.object(cycle, "_strategy_lots", return_value=_lots()), patch.object(cycle, "_position", return_value=position), \
         patch.object(cycle, "evaluate_policy_exit", return_value={"rule": "x"}), patch.object(cycle, "_daily_frame", return_value=None):
        assert cycle._policy_exits(None, SimpleNamespace(id=1), "SPY", NOW, [SimpleNamespace(strategy_type="a")], {}) == []


# -------------------------------------------------------------------- the app's own stop

def _stop(price, *, entry="100", quantity="4", covered="0", pending=(), rules=None, position=True):
    """What the app's own stop sells for a holding bought at ``entry``: (answer, orders)."""
    orders = []
    held = SimpleNamespace(symbol="SPY", quantity=D(quantity), average_entry_price=None if entry is None else D(entry),
                           current_price=None, observed_at=None) if position else None

    def reserve(_db, **kwargs):
        orders.append(kwargs)
        return SimpleNamespace(id=5)

    with patch.multiple(cycle, _position=lambda *_: held, stop_basis=lambda _db, _a, _s, _q, paid, _p, _now: paid, _pending_orders=lambda *_: list(pending), broker_stop_coverage=lambda *_: D(covered),
                        _sell_key=lambda _db, _a, _s, base, _now: base, reserve_stock_paper_order=reserve,
                        dispatch_reserved_order=lambda _db, number: SimpleNamespace(id=number, status="accepted")):
        answer = _protective_stop(None, SimpleNamespace(id=1), "SPY", None if price is None else D(price),
                                  rules or {"position_stop_loss_pct": 0.03}, "session")
    return answer, orders


def test_the_apps_own_stop_sells_at_the_stop_and_not_above_it():
    answer, orders = _stop("97.00")
    assert answer["status"] == "submitted" and orders[0]["quantity"] == D("4") and "broker_stop_quantity" not in answer
    assert _stop("97.01") == (None, [])


@pytest.mark.parametrize("case", [
    {"price": None}, {"price": "0"}, {"price": "-1"}, {"entry": "0"}, {"entry": None}, {"entry": "-5"}, {"quantity": "0"}, {"quantity": "-3"},
    {"position": False}, {"rules": {"position_stop_loss_pct": 0}}])
def test_the_apps_own_stop_never_sells_on_a_number_that_cannot_be(case):
    assert _stop(**{"price": "50", **case}) == (None, [])


def test_the_apps_own_stop_sells_what_the_broker_does_not_guard():
    answer, orders = _stop("90", covered="3")
    assert orders[0]["quantity"] == D("1") and answer["broker_stop_quantity"] == "3"
    answer, orders = _stop("90", covered="4")
    assert answer["status"] == "skipped" and not orders


def test_only_another_sale_under_way_holds_the_apps_own_stop_back():
    def order(side, leg=None):
        return SimpleNamespace(side=side, leg_role=leg)

    assert _stop("90", pending=[order("sell")])[1] == []
    for other in (order("buy"), order("sell", "stop_loss"), order("sell", "take_profit")):
        assert len(_stop("90", pending=[other])[1]) == 1


@pytest.mark.parametrize("age,bars,doubted", [
    (timedelta(0), (), True), (timedelta(minutes=10), (), True), (timedelta(minutes=10, seconds=1), (), False), (timedelta(seconds=-1), (), False),
    (timedelta(minutes=5), ("97", "97"), False),           # both minutes at the stop, the broker's price is older: the market moved on
    (timedelta(minutes=5), ("97.01", "97"), True), (timedelta(minutes=5), ("97",), True),
    (timedelta(minutes=2), ("97", "97"), True),            # the broker's price was read as that minute ended
])
def test_when_the_brokers_own_price_makes_a_minute_price_doubtful(age, bars, doubted):
    held = SimpleNamespace(symbol="SPY", current_price=D("99"), observed_at=NOW - age)
    rows = [SimpleNamespace(opened_at=NOW - timedelta(minutes=3 + n), close=D(close)) for n, close in enumerate(bars)]
    with patch.object(stock_exit_rearm, "recent_minute_closes", return_value=rows), patch.object(stock_exit_rearm, "record_unconfirmed"):
        why = cycle._stop_price_doubt(SimpleNamespace(commit=lambda: None), SimpleNamespace(id=1), held, D("96"), D("97"), NOW, False)
    assert bool(why) is doubted


# ------------------------------------------------------------------------ entry limits

def _limits(**more):
    values = {"held": {"AAA", "L1"}, "max_open": 2, "exploration_lots": 1, "max_lots": 2, "min_confidence": 0.5,
              "lane_book": {"L1", "L2"}, "lane_lots": 1, "lane_max": 2} | more
    return _EntryLimits(values.pop("held"), values.pop("max_open"), values.pop("exploration_lots"), values.pop("max_lots"),
                        values.pop("min_confidence"), **values)


def _ask(limits, symbol, confidence=0.9, exploring=True):
    return limits.check(symbol, {"confidence": confidence}, exploring=exploring)


def test_the_last_free_place_may_be_taken_and_no_more():
    limits = _limits()
    assert _ask(limits, "BBB", exploring=False) is None
    limits.record_buy("BBB", exploring=False)
    assert "open-position" in _ask(limits, "CCC", exploring=False)
    assert _ask(limits, "AAA", exploring=False) is None  # a stock already held takes no new place
    assert _ask(limits, "L2") is None                    # the learning list has places of its own


def test_the_learning_list_has_its_own_places():
    limits = _limits(lane_max=1, lane_lots=0)
    assert _ask(limits, "L2") == "Exploration lane slots are full"
    assert _ask(limits, "L1") is None
    assert _ask(_limits(held={"AAA"}, lane_max=1, lane_lots=0), "L2") is None


def test_each_learning_purchase_counts_in_its_own_list_only():
    limits = _limits(max_open=10)
    limits.record_buy("BBB", exploring=False)
    assert (limits.exploration_lots, limits.lane_lots) == (1, 1)
    limits.record_buy("L2", exploring=True)
    assert (limits.exploration_lots, limits.lane_lots) == (1, 2)
    assert _ask(limits, "L2") == "Exploration lane slots are full" and _ask(limits, "CCC") is None
    limits.record_buy("CCC", exploring=True)
    assert (limits.exploration_lots, limits.lane_lots) == (2, 2)
    assert _ask(limits, "DDD") == "Exploration lot limit reached" and _ask(limits, "DDD", exploring=False) is None


def test_an_unknown_count_is_left_to_the_reservation():
    limits = _limits(max_open=10, exploration_lots=None, lane_lots=None)
    assert _ask(limits, "BBB") is None and _ask(limits, "L2") is None
    limits.record_buy("L2", exploring=True)
    limits.record_buy("BBB", exploring=True)
    assert (limits.exploration_lots, limits.lane_lots) == (None, None)
    assert _limits(lane_book=None).lane_book == set()


@pytest.mark.parametrize("confidence,minimum,refused", [
    (0.5, 0.5, False), (0.49, 0.5, True), (float("nan"), 0.5, True), (float("inf"), 0.5, True), (None, 0.5, False), ("?", 0.5, False), (0.1, None, False)])
def test_a_learning_purchase_needs_the_least_confidence(confidence, minimum, refused):
    answer = _ask(_limits(min_confidence=minimum), "BBB", confidence)
    assert (answer == "Exploration signal confidence is below the minimum threshold") is refused
    assert _ask(_limits(min_confidence=minimum), "BBB", confidence, exploring=False) is None


# ------------------------------------------------------------- hours and size

@pytest.mark.parametrize("moment,is_open", [
    (datetime(2026, 11, 6, 14, 29, 59, tzinfo=UTC), False), (datetime(2026, 11, 6, 14, 30, tzinfo=UTC), True),
    (datetime(2026, 11, 6, 20, 59, 59, tzinfo=UTC), True), (datetime(2026, 11, 6, 21, 0, tzinfo=UTC), False),
    (datetime(2026, 11, 7, 16, 0, tzinfo=UTC), False), (datetime(2026, 11, 26, 16, 0, tzinfo=UTC), False)])  # Saturday, Thanksgiving
def test_orders_only_between_the_opening_and_the_closing_bell(moment, is_open):
    assert cycle._is_regular_session(moment) is is_open


def test_the_swing_of_a_stock_is_its_yearly_standard_deviation():
    closes = [100.0, 101.0, 99.0, 102.0]
    returns = [0.00995033, -0.02000067, 0.02985296]
    mean = sum(returns) / 3
    expected = (sum((r - mean) ** 2 for r in returns) / 2) ** 0.5 * 252 ** 0.5
    assert cycle.realized_volatility(closes, 3) == pytest.approx(expected, rel=1e-5)
    assert cycle.realized_volatility([5.0, *closes], 3) == cycle.realized_volatility(closes, 3)  # only the last ones count
    assert cycle.realized_volatility(closes, 4) is None


@pytest.mark.parametrize("bad", [0.0, -1.0, float("nan"), float("inf")])
def test_one_impossible_close_leaves_the_swing_unknown_and_the_size_small(bad):
    assert cycle.realized_volatility([100.0, bad, 99.0, 102.0], 3) is None
    closes = [100.0 + n % 2 for n in range(200)]
    assert cycle.volatility_size_scale(closes)["status"] == "ok"
    closes[-5] = bad
    small = cycle.volatility_size_scale(closes)
    assert small["status"] == "volatility_unavailable" and small["scale"] == float(settings.paper_vol_scale_floor)


def test_learned_weights_are_read_for_the_trading_strategies_only():
    asked = []

    def weights(_db, kinds, **_):
        asked.append(kinds)
        return {"a": SimpleNamespace(multiplier="0.8")}

    rows = [SimpleNamespace(strategy_type="a", current_status="paper_trading_active"), SimpleNamespace(strategy_type="b", current_status="shadow")]
    with patch("app.services.strategy_allocation.session_weight_rows", weights), \
         patch("app.services.strategy_allocation.allocation_features", lambda row: {}):
        out = cycle._loss_feedback_context(SimpleNamespace(begin_nested=nullcontext), rows, NOW)
    assert asked == [["a"]] and set(out["weights"]) == {"a"} and "allocation_weights_error" not in out["summary"]


@pytest.mark.parametrize("mode,enforced,read", [("fractional_kelly", {"a"}, 1), ("fractional_kelly", set(), 0), ("volatility_target", {"a"}, 0)])
def test_past_wins_and_losses_size_a_purchase_only_under_a_proven_filter(mode, enforced, read):
    asked = []
    with patch("app.services.position_sizing.strategy_payoff", lambda _db, kind: asked.append(kind) or {"trades": 0, "payoff_ratio": None}), \
         patch("app.services.position_sizing.size_notional", return_value={"notional": D("100"), "mode": mode}), \
         patch("app.services.position_sizing.sizing_features", return_value={}):
        cycle._sized_quantity(None, SimpleNamespace(equity=D("10000")), D("10"), {}, strategy_type="a",
                              sizing={"sizing_mode": mode, "risk_per_trade": 0.01}, policy=None, signal={}, feedback={"enforced_types": enforced},
                              payoff_by_type={}, size_scale=D("1"), allocation_weight=D("1"))
    assert len(asked) == read
