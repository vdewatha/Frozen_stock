"""One buy-and-sell round with the real decisions in it (1 January deliberate-mistake run).

The signals, the reservation and the broker are stand-ins; what the round
decides between them is the app's own.
"""
from __future__ import annotations

from contextlib import ExitStack
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from app.core.config import settings
from app.services import stock_paper_autotrader as cycle
from app.services.stock_paper_autotrader import run_stock_paper_signal_cycle
from tests.test_stock_paper_autotrader import _account, _ModelDb

pytestmark = pytest.mark.usefixtures("legacy_technical_exits")

MA, MACD = "moving_average_crossover", "macd_momentum"


def _row(number, kind, **more):
    return SimpleNamespace(id=number, strategy_type=kind, **more)


def _leg(number, strategy_id):
    """A stop resting at the broker."""
    return SimpleNamespace(id=number, side="sell", strategy_id=strategy_id, leg_role="stop_loss")


class Round:
    """Runs one round for SPY at 100 and keeps what it reserved, sent, cancelled and noted."""

    def __init__(self, rows, actions, *, held="0", holdings=None, attributed=True, pending=(), account=None, sent="accepted",
                 cancel=None, due=(), overrides=None, legs=(), rules=None, signal=None, symbols=("SPY",), position=True):
        self.reserved, self.dispatched, self.notes, self.cancelled, self.asked, self.released, self.seen = [], [], [], [], [], [], {}
        tables = {"StockPaperPosition": [SimpleNamespace(quantity=Decimal(held), symbol="SPY", average_entry_price=Decimal("100"))]
                  if position else []}
        if rules is not None:
            tables["RiskRule"] = [SimpleNamespace(value=rules)]
        db = _ModelDb(rows, tables)
        db.commit = lambda: None

        def signals(_db, names, strategies, **kwargs):
            self.seen = {"strategies": strategies, **kwargs}
            return {(name, row.strategy_type): {"signal_id": row.id, "signal_action": actions[row.strategy_type],
                                                "reference_price": "100", **(signal or {})}
                    for name in names for row in strategies}, {}

        def reserve(_db, **kwargs):
            self.reserved.append(kwargs)
            return SimpleNamespace(id=40 + len(self.reserved), status="reserved")

        def dispatch(_db, number):
            self.dispatched.append(number)
            return SimpleNamespace(id=number, status=sent)

        def exits(_db, _account_id, _symbol, strategy_ids=None):
            self.asked.append(strategy_ids)
            return [leg for leg in legs if strategy_ids is None or leg.strategy_id in strategy_ids]

        def cancel_legs(_db, orders):
            self.cancelled += [row.id for row in orders]
            return {"cancelled_order_ids": [row.id for row in orders], "leg_filled": False, "clear": True} | (cancel or {})

        real_feedback = cycle._loss_feedback_context

        def feedback(*args):
            out = real_feedback(*args)
            return out | {"overrides": overrides} if overrides else out

        swaps = {
            "active_paper_account": lambda _db: account or _account(), "_is_regular_session": lambda _now: True,
            "generate_cycle_signals": signals, "reserve_stock_paper_order": reserve, "dispatch_reserved_order": dispatch,
            "live_exit_orders": exits, "cancel_broker_exit_orders": cancel_legs, "_pending_orders": lambda *_: [*pending, *legs],
            "release_unsubmitted_reservation": lambda _db, number, _why: self.released.append(number),
            "_strategy_holdings": lambda *_: ({k: Decimal(v) for k, v in (holdings or {}).items()}, attributed),
            "_policy_exits": lambda *_: [(row, {"rule": "time stop"}) for row in due],
            "_strategy_lots": lambda *_: {"owner_ids": {row.strategy_type: row.id for row in rows}},
            "_tag_signal": lambda _db, number, key, value: self.notes.append((number, key)),
            "_loss_feedback_context": feedback,
            "_sell_key": lambda _db, _a, _s, base, _now: base, "_buy_key": lambda _db, _a, _s, base, _ids, _now: base,
        }
        with ExitStack() as stack:
            stack.enter_context(patch.object(settings, "paper_execution_symbols", list(symbols)))
            for name, stand_in in swaps.items():
                stack.enter_context(patch.object(cycle, name, stand_in))
            self.result = run_stock_paper_signal_cycle(db)

    @property
    def sides(self):
        return [order["side"] for order in self.reserved]

    def row(self, kind):
        return next(row for row in self.result["results"] if row["strategy"] == kind)


# ------------------------------------------------------------- may this round trade at all

@pytest.mark.parametrize("wrong", [{"status": "halted"}, {"reconciliation_required": True}, {"unexplained_residual": Decimal("0.01")}])
def test_any_one_sign_of_an_unsettled_account_stops_the_round(wrong):
    account = _account()
    for name, value in wrong.items():
        setattr(account, name, value)
    ran = Round([_row(1, MA)], {MA: "BUY"}, account=account)
    assert ran.result["status"] == "skipped" and "not reconciled" in ran.result["reason"] and not ran.reserved
    assert ran.result["paper_only"] is True and ran.result["live_trading"] is False
    assert Round([_row(1, MA)], {MA: "BUY"}).sides == ["buy"]


def test_an_adopted_setting_reaches_the_signals():
    overrides = {MA: {"short_window": 5}}
    with patch("app.services.parameter_application.overlay", lambda row, _overrides: row):
        assert Round([_row(1, MA)], {MA: "HOLD"}, overrides=overrides).seen["parameter_overrides"] == overrides
    assert Round([_row(1, MA)], {MA: "HOLD"}).seen["parameter_overrides"] is None


# ---------------------------------------------------------------- what may be sold, and by whom

def test_a_strategy_that_no_longer_trades_sells_its_own_lot_and_nothing_else():
    shadow = _row(3, MACD, current_status="shadow")
    own = Round([shadow], {MACD: "SELL"}, held="5", holdings={MACD: "5"})
    assert own.sides == ["sell"] and own.reserved[0]["quantity"] == Decimal("5")
    for ran in (Round([shadow], {MACD: "SELL"}, held="5", holdings={MA: "5"}),          # another strategy's lot
                Round([shadow], {MACD: "SELL"}, held="5", holdings={MACD: "0"}),
                Round([shadow], {MACD: "SELL"}, held="5", holdings={MACD: "5"}, attributed=False),  # nobody knows whose
                Round([shadow], {MACD: "BUY"})):
        assert not ran.reserved and ran.row(MACD)["shadow"] is True


@pytest.mark.parametrize("case", [{"position": False}, {"held": "0"}])
def test_a_sell_signal_without_shares_sells_nothing(case):
    ran = Round([_row(3, MACD)], {MACD: "SELL"}, holdings={MACD: "5"}, **case)
    assert not ran.reserved and ran.row(MACD)["reason"] == "sell signal has no long position"


def test_a_sale_takes_away_only_the_stop_of_the_lot_it_sells():
    legs = [_leg(7, 1), _leg(8, 3)]
    ran = Round([_row(1, MA), _row(3, MACD)], {MA: "HOLD", MACD: "SELL"}, held="8", holdings={MA: "5", MACD: "3"}, legs=legs)
    assert ran.asked == [{3}] and ran.cancelled == [8]
    assert ran.reserved[0]["quantity"] == Decimal("3") and ran.reserved[0]["replacing_exit_order_ids"] == {8}
    assert ran.reserved[0]["strategy_id"] == 3


def test_an_exit_that_is_due_replaces_that_strategys_buy_and_leaves_the_others_sale():
    rows = [_row(1, MA), _row(3, MACD)]
    ran = Round(rows, {MA: "BUY", MACD: "SELL"}, held="8", holdings={MA: "5", MACD: "3"}, due=[rows[0]])
    assert ran.sides == ["sell", "sell"]
    assert sorted((order["strategy_id"], order["quantity"]) for order in ran.reserved) == [(1, Decimal("5")), (3, Decimal("3"))]
    assert ran.row(MA)["superseded_signal"] == "BUY"


@pytest.mark.parametrize("answer,status,released", [
    ({"clear": False}, "deferred", []),                       # Alpaca has not confirmed that the stop is gone
    ({"leg_filled": True}, "skipped", [41]),                  # the stop sold it first
])
def test_while_a_sale_waits_for_its_stop_nobody_buys_the_stock(answer, status, released):
    rows = [_row(1, MA), _row(3, MACD)]
    ran = Round(rows, {MA: "BUY", MACD: "SELL"}, held="3", holdings={MACD: "3"}, legs=[_leg(8, 3)], cancel=answer)
    assert ran.row(MACD)["status"] == status and ran.released == released and ran.dispatched == []
    assert ran.sides == ["sell"] and "no same-cycle re-entry" in ran.row(MA)["reason"]


# --------------------------------------------------------------------- what is bought

def test_a_size_of_zero_is_no_order():
    with patch.object(cycle, "_sized_quantity", return_value=(Decimal("0"), {})), patch.object(cycle, "_quantity_for_buy", return_value=Decimal("0")):
        ran = Round([_row(1, MA)], {MA: "BUY"})
    assert not ran.reserved and ran.row(MA)["reason"] == "risk-sized quantity rounded to zero"


@pytest.mark.parametrize("sent,status", [("accepted", "submitted"), ("filled", "submitted"), ("unknown", "blocked"), ("cancelled", "blocked")])
def test_the_round_says_what_became_of_an_order(sent, status):
    ran = Round([_row(1, MA)], {MA: "BUY"}, sent=sent)
    assert ran.row(MA)["status"] == status and ran.row(MA)["order_status"] == sent
    assert ("reason" in ran.row(MA)) is (status == "blocked")
    assert (ran.result["submitted_count"], ran.result["blocked_count"]) == ((1, 0) if status == "submitted" else (0, 1))


def _limits_told(rows, actions, **more):
    told = []
    with patch.object(cycle._EntryLimits, "record_buy", lambda self, symbol, *, exploring=False: told.append((symbol, exploring))):
        Round(rows, actions, **more)
    return told


def test_only_a_sent_purchase_takes_a_place_and_a_learning_one_a_learning_place():
    assert _limits_told([_row(1, MA)], {MA: "BUY"}) == [("SPY", False)]
    assert _limits_told([_row(1, MA)], {MA: "BUY"}, sent="unknown") == [("SPY", False)]  # it may be at Alpaca
    assert _limits_told([_row(1, MA)], {MA: "BUY"}, sent="cancelled") == []
    assert _limits_told([_row(3, MACD)], {MACD: "SELL"}, held="3", holdings={MACD: "3"}) == []
    learning = _row(1, MA, current_status="paper_trading_candidate")
    with patch.object(settings, "paper_exploration_enabled", True):
        assert _limits_told([learning], {MA: "BUY"}) == [("SPY", True)]


def test_what_a_purchase_was_sized_with_is_noted_on_its_signal_and_nothing_on_a_sale():
    scheduled = {key for _n, key in Round([_row(1, MA)], {MA: "BUY"}).notes}
    assert scheduled == {"market_context", "allocation", "sizing"}
    with patch.object(settings, "paper_exploration_enabled", True):
        learning = Round([_row(1, MA, current_status="paper_trading_candidate")], {MA: "BUY"})
    assert learning.sides == ["buy"] and {key for _n, key in learning.notes} == {"market_context", "exploration"}
    assert Round([_row(3, MACD)], {MACD: "SELL"}, held="3", holdings={MACD: "3"}).notes == []


# ------------------------------------------------------------------ what is written down

def test_a_buy_the_strategys_own_gate_held_back_is_written_down_as_that():
    gated = {"gated_action": "BUY", "gate_reason": "VIX above 20"}
    for more, status in (({}, "skipped"), ({"current_status": "research"}, "observed"), ({"current_status": "shadow"}, "observed")):
        row = Round([_row(1, MA, **more)], {MA: "HOLD"}, signal=gated).row(MA)
        assert row["gated_action"] == "BUY" and row["status"] == status
        assert row["reason"] == "VIX above 20" or more.get("current_status") == "shadow"
        plain = Round([_row(1, MA, **more)], {MA: "HOLD"}).row(MA)
        assert "gated_action" not in plain
    unnamed = Round([_row(1, MA)], {MA: "HOLD"}, signal={"gated_action": "BUY", "gate_reason": None}).row(MA)
    assert unnamed["reason"] == "strategy gate withheld the BUY"


def test_a_missed_entry_time_is_noted_for_strategies_that_could_have_bought():
    missed = {"entry_window_missed": True}
    assert Round([_row(1, MA)], {MA: "HOLD"}, signal=missed).row(MA)["entry_window_missed"] is True
    assert "entry_window_missed" not in Round([_row(1, MA, current_status="research")], {MA: "HOLD"}, signal=missed).row(MA)
    assert "entry_window_missed" not in Round([_row(1, MA)], {MA: "HOLD"}).row(MA)
