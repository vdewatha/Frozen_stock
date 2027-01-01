"""Order-ledger checks that deliberate mistakes slipped past: reserving and sending (12-31 run).

Cash already promised to other buys, the cap per stock, the cap on open
positions, the approved hours and amounts of a trial, and closing a holding.
"""
from __future__ import annotations

import hashlib
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from sqlalchemy.orm import Session

from app.core.config import settings
from app.models import RiskRule
from app.models.stock_paper import (
    StockPaperAccount,
    StockPaperOrder,
    StockPaperPosition,
)
from app.services import stock_paper_ledger as ledger
from tests.test_entry_protections import _seed_account, sqlite_db  # noqa: F401  (fixture)

D = Decimal
NOON = datetime(2026, 10, 27, 16, 0, tzinfo=UTC)  # a Tuesday, 12:00 in New York
CLOSE = NOON.replace(hour=20)


class Desk:
    """One account, no signal or price checks of its own, and an Alpaca that accepts everything."""

    def __init__(self, db):
        self.db, self.now, self.sent, self.keys = db, NOON, [], 0
        self.account = _seed_account(db)
        self.account.source_timestamp, self.account.reconciliation_required = NOON, False
        self.other = StockPaperAccount(broker_account_id="someone-else", cash=D("1"), buying_power=D("1"), equity=D("1"),
                                       last_equity=D("1"), status="reconciled", raw_payload={})
        self.rule = RiskRule(name="desk", value={"max_open_positions": 3, "max_symbol_exposure": 0.10})
        db.add_all([self.other, self.rule])
        db.commit()

    def holds(self, symbol, quantity="1", price="100", account=None):
        self.db.add(StockPaperPosition(account_id=(account or self.account).id, symbol=symbol, quantity=D(quantity),
                                       current_price=price and D(price), market_value=D(quantity) * D(price or 0),
                                       observed_at=self.now, raw_payload={}))
        self.db.commit()

    def order(self, symbol, cash="0", *, side="buy", status="accepted", account=None, **values):
        self.keys += 1
        row = StockPaperOrder(**{"account_id": (account or self.account).id, "client_order_id": f"k{self.keys}", "symbol": symbol,
                                 "side": side, "quantity": D("1"), "limit_price": D("100"), "reserved_cash": D(cash),
                                 "status": status, "source": "manual_control_room", "time_in_force": "day", "order_type": "limit",
                                 "raw_payload": {}, **values})
        self.db.add(row)
        self.db.commit()
        return row

    def reserve(self, symbol="SPY", quantity="1", *, side="buy", source="manual_control_room", price="100", **values):
        self.keys += 1
        return ledger.reserve_stock_paper_order(self.db, symbol=symbol, side=side, quantity=D(quantity), reference_price=D(price),
                                                idempotency_key=f"n{self.keys}", source=source, **values)

    def submit_order(self, payload):
        self.sent.append((payload["side"], payload["symbol"], D(payload["qty"])))
        return {"id": f"b{len(self.sent)}", "status": "accepted"}

    def send(self, row):
        return ledger.dispatch_reserved_order(self.db, row.id, self)


@pytest.fixture()
def desk(sqlite_db):  # noqa: F811
    desk = Desk(sqlite_db)

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return desk.now

    signal = (SimpleNamespace(strategy_id=None, id=None), SimpleNamespace(evidence_id=None))
    with patch.object(ledger, "datetime", Clock), patch.object(ledger, "active_paper_account", return_value=desk.account), \
            patch.object(ledger, "_require_order_market_data"), patch.object(ledger, "_validate_signal_buy", return_value=signal), \
            patch.object(ledger, "_validate_exploration_buy", return_value=signal[0]), \
            patch("app.services.stock_learning_cycle.evaluate_launch_admission_prerequisites", return_value={}), \
            patch.object(ledger, "_book_symbols_or_empty", return_value={"VOO"}), \
            patch.object(ledger, "_lane_book", return_value={"LANE1", "LANE2", "LANE3"}):
        yield desk


def refused(message):
    return pytest.raises(ledger.StockPaperError, match=message)


# ---------------------------------------------------------------- cash

def _cash_desk(desk):
    desk.account.cash = D("1000")
    desk.order("QQQ", "600")  # still open: its cash is promised
    desk.order("QQQ", "500", status="filled")
    desk.order("QQQ", "900", account=desk.other)
    return desk


def test_a_buy_may_use_only_the_cash_no_open_buy_has_claimed(desk):
    _cash_desk(desk)
    with refused("unavailable cash"):
        desk.reserve(quantity="4.01")
    row = desk.reserve(quantity="4")  # the last 400, to the cent
    assert (row.status, row.reserved_cash) == ("reserved", 400)
    with refused("unavailable cash"):
        desk.reserve(quantity="0.01")


@pytest.mark.parametrize("quantity,fits", [("4", True), ("4.01", False)])
def test_cash_is_counted_again_when_the_order_is_sent(desk, quantity, fits):
    _cash_desk(desk)
    row = desk.order("SPY", str(D(quantity) * 100), status="reserved", quantity=D(quantity))
    if fits:
        assert desk.send(row).status == "accepted" and desk.sent == [("buy", "SPY", 4)]
    else:
        with refused("exceeds current cash"):
            desk.send(row)
        assert desk.sent == [] and row.status == "reserved"


# ---------------------------------------------------------------- one stock

@pytest.mark.parametrize("quantity,fits", [("4", True), ("4.01", False)])
def test_shares_held_and_shares_on_order_share_one_cap_per_stock(desk, quantity, fits):
    desk.account.equity = D("10000")  # 10%: at most 1,000 in one stock
    desk.holds("SPY", "3")
    desk.order("SPY", "300")
    desk.order("QQQ", "800")
    desk.order("SPY", "700", status="canceled")
    desk.order("SPY", "700", account=desk.other)
    row = desk.order("SPY", str(D(quantity) * 100), status="reserved", quantity=D(quantity))
    if fits:
        assert desk.send(row).status == "accepted"
    else:
        with refused("symbol exposure"):
            desk.send(row)
    row.status = "canceled"
    desk.db.commit()
    if fits:
        assert desk.reserve(quantity=quantity).status == "reserved"
    else:
        with refused("symbol risk limit"):
            desk.reserve(quantity=quantity)


# ---------------------------------------------------------------- open positions

def test_the_open_position_cap_counts_this_accounts_slot_holdings_only(desk):
    desk.holds("AAA"), desk.holds("BBB")
    desk.holds("SOLD", "0"), desk.holds("VOO"), desk.holds("LANE1")  # sold, slow book, exploration lane
    desk.holds("ELSE", account=desk.other), desk.holds("ELS2", account=desk.other)
    assert desk.reserve("CCC").status == "reserved"  # two of three
    desk.holds("CCC")
    with refused("open-position risk limit"):
        desk.reserve("DDD")
    assert desk.reserve("AAA").status == "reserved"  # more of a stock it already holds opens no position


def test_the_exploration_lane_has_its_own_places(desk):
    with patch.object(settings, "exploration_max_open", 2):
        for symbol in ("AAA", "BBB", "CCC", "LANE1"):  # the other places are all taken
            desk.holds(symbol)
        with refused("learning-sized exploration entries only"):
            desk.reserve("LANE2")
        assert desk.reserve("LANE2", source=ledger.EXPLORATION_SOURCE).status == "reserved"
        desk.holds("LANE2")
        with refused("lane slots are full"):
            desk.reserve("LANE3", source=ledger.EXPLORATION_SOURCE)
        assert desk.reserve("LANE2", source=ledger.EXPLORATION_SOURCE).status == "reserved"


# ---------------------------------------------------------------- what an order must look like

@pytest.mark.parametrize("values", [{"side": "short"}, {"quantity": "0"}, {"quantity": "-1"}, {"price": "0"}, {"price": "-5"}])
def test_an_impossible_order_is_refused(desk, values):
    desk.holds("SPY", "10")
    with refused("Only positive long"):
        desk.reserve(**values)
    assert desk.db.query(StockPaperOrder).count() == 0


@pytest.mark.parametrize("at,open_", [
    (NOON.replace(hour=13, minute=30), True), (NOON.replace(hour=13, minute=29), False), (CLOSE, False),
    (CLOSE - timedelta(seconds=1), True), (NOON + timedelta(days=4), False),  # a Saturday
])
def test_orders_only_during_the_session(desk, at, open_):
    desk.now = desk.account.source_timestamp = at
    desk.db.commit()
    waiting = desk.order("SPY", "100", status="reserved")
    if open_:
        assert desk.reserve().status == "reserved" and desk.send(waiting).status == "accepted"
        return
    with refused("outside the regular market session"):
        desk.reserve()
    with refused("outside the regular market session"):
        desk.send(waiting)


@pytest.mark.parametrize("age,fresh", [(ledger.MAX_BROKER_SNAPSHOT_AGE, True), (ledger.MAX_BROKER_SNAPSHOT_AGE + timedelta(seconds=1), False), (None, False)])
def test_no_order_on_an_old_or_missing_view_of_the_account(desk, age, fresh):
    waiting = desk.order("SPY", "100", status="reserved")
    desk.account.source_timestamp = age and NOON - age
    desk.db.commit()
    if fresh:
        assert desk.reserve().status == "reserved" and desk.send(waiting).status == "accepted"
        return
    with refused("snapshot is stale"):
        desk.reserve()
    with refused("stale broker account snapshot"):
        desk.send(waiting)


@pytest.mark.parametrize("values", [{"side": "sell"}, {"source": "manual_control_room"}, {"trial_id": "t1"}])
def test_alpaca_held_exits_belong_to_the_apps_own_entries_only(desk, values):
    desk.holds("SPY", "5")
    plan = ledger.build_exit_plan(D("100"), stop_loss_pct="0.05", take_profit_pct="0.10")
    assert desk.reserve("QQQ", source=ledger.EXPLORATION_SOURCE, exit_plan=plan).order_class == "bracket"
    with patch.object(ledger, "_approved_trial_context", return_value=values.get("trial_id") and _approval()), \
            refused("attach only to scheduled or exploration entries"):
        desk.reserve("SPY", exit_plan=plan, **{"source": ledger.EXPLORATION_SOURCE, **values})


@pytest.mark.parametrize("quantity,same", [("1", True), ("2", False)])
def test_two_processes_asking_at_once_make_one_order(desk, quantity, same):
    """The other process writes its order after this one looked and before this one saves."""
    real = ledger._event

    def other_process_first(*args, **kwargs):
        with Session(desk.db.get_bind()) as other, patch.object(ledger, "_event", real):
            other.add(StockPaperOrder(account_id=1, client_order_id=key, symbol="SPY", side="buy", quantity=D(quantity),
                                      limit_price=D("100"), status="reserved", source="manual_control_room"))
            other.commit()
        return real(*args, **kwargs)

    key = "sp-" + hashlib.sha256(b"n1").hexdigest()[:45]
    with patch.object(ledger, "_event", side_effect=other_process_first):
        if same:
            assert desk.reserve().client_order_id == key
        else:
            with refused("conflicted; no broker request"):
                desk.reserve()
    row = desk.db.query(StockPaperOrder).one()
    assert (row.quantity, row.status) == (D(quantity), "reserved") and desk.sent == []


@pytest.mark.parametrize("values", [{"strategy_id": None}, {"trial_id": "t"}, {"signal_id": 1}, {"exit_plan": {"order_class": "oto"}}])
def test_a_slow_book_order_names_its_sleeve_and_nothing_else(desk, values):
    with refused("names its sleeve"):
        desk.reserve("VOO", source=ledger.TARGET_WEIGHT_SOURCE, **{"strategy_id": 1, **values})


# ---------------------------------------------------------------- closing and reducing by hand

@pytest.mark.parametrize("held", [None, ("0", "100"), ("5", None), ("5", "0")])
def test_nothing_to_close_without_shares_and_a_price(desk, held):
    if held:
        desk.holds("SPY", *held)
    with refused("available to close"):
        ledger.reserve_full_close(desk.db, "SPY", "close")
    with refused("available to reduce"):
        ledger.reserve_position_reduction(desk.db, "SPY", D("0.5"), "reduce")


def test_close_sells_every_share_and_no_more(desk):
    desk.holds("SPY", "7.5", "100")
    desk.holds("QQQ", "99", "50")
    row = ledger.reserve_full_close(desk.db, " spy ", "close")
    assert (row.symbol, row.side, row.quantity, row.limit_price, row.reserved_cash) == ("SPY", "sell", D("7.5"), 100, 0)
    with refused("short position"):
        ledger.reserve_position_reduction(desk.db, "SPY", D("0.1"), "again")


@pytest.mark.parametrize("part", ["0", "-0.1", "1.0001"])
def test_a_reduction_is_more_than_nothing_and_at_most_everything(desk, part):
    desk.holds("SPY", "8")
    with refused("greater than zero and at most one"):
        ledger.reserve_position_reduction(desk.db, "SPY", D(part), "reduce")
    assert ledger.reserve_position_reduction(desk.db, "SPY", D("1"), "all").quantity == 8


# ---------------------------------------------------------------- a trial's approval

LIMITS = {"max_order_notional": "500", "max_symbol_notional": "700", "max_aggregate_notional": "1000"}


def _approval(start=-60, end=60, limits=LIMITS, pending="cancel", remaining="hold"):
    return (SimpleNamespace(id="t1"), SimpleNamespace(
        schedule={"start_at": (NOON + timedelta(minutes=start)).isoformat(), "end_at": (NOON + timedelta(minutes=end)).isoformat()},
        exposure_limits=limits, pending_order_treatment=pending, remaining_position_policy=remaining))


@pytest.fixture()
def trial(desk):
    desk.approval = _approval()
    with patch.object(ledger, "_approved_trial_context", side_effect=lambda *a, **k: desk.approval):
        yield desk


def _trial_money(desk):
    desk.order("SPY", "300", trial_id="t1")
    desk.order("QQQ", "300", trial_id="t1")
    desk.order("SPY", "9000", trial_id="another")
    desk.order("SPY", "9000", trial_id="t1", status="canceled")
    desk.order("SPY", "9000", trial_id="t1", account=desk.other)
    desk.account.equity = D("1000000")


@pytest.mark.parametrize("symbol,quantity,message", [
    ("NEW", "4", None), ("NEW", "4.01", "aggregate exposure cap"), ("NEW", "5.01", "per-order exposure cap"),
])
def test_a_trial_stays_within_its_approved_amounts_when_reserving(trial, symbol, quantity, message):
    _trial_money(trial)
    if message is None:
        assert trial.reserve(symbol, quantity, trial_id="t1").trial_id == "t1"
        return
    with refused(message):
        trial.reserve(symbol, quantity, trial_id="t1")


def test_an_order_of_exactly_the_approved_amount_is_allowed(trial):
    assert trial.reserve("NEW", "5", trial_id="t1").reserved_cash == 500


def test_a_trials_own_cap_per_stock_replaces_the_general_one(trial):
    trial.account.equity = D("1000")  # the general 10% would allow only 100
    trial.holds("SPY", "3")
    assert trial.reserve("SPY", "4", trial_id="t1").status == "reserved"
    with refused("symbol risk limit"):
        trial.reserve("SPY", "0.01", trial_id="t1")


@pytest.mark.parametrize("symbol,quantity,bound", [
    ("NEW", "4", None), ("NEW", "4.01", "max_aggregate_notional"), ("NEW", "5.01", "max_order_notional"),
    ("SPY", "4.01", "max_symbol_notional"),
])
def test_a_trials_amounts_are_checked_again_when_sending(trial, symbol, quantity, bound):
    _trial_money(trial)
    row = trial.order(symbol, str(D(quantity) * 100), status="reserved", quantity=D(quantity), trial_id="t1")
    if bound is None:
        assert trial.send(row).status == "accepted"
        return
    with refused("exposure cap"):
        trial.send(row)
    assert trial.sent == [] and row.status not in ("accepted", "submitting")
    event = trial.db.query(ledger.StockPaperLedgerEvent).order_by(ledger.StockPaperLedgerEvent.id.desc()).first()
    assert bound in str(event.payload)


@pytest.mark.parametrize("start,end", [(1, 60), (-60, 0)])
def test_a_trial_buys_only_during_its_approved_hours(trial, start, end):
    trial.holds("AAA", "5")
    for treatment, status, cash in (("cancel", "cancelled", 0), ("keep", "reserved", 100)):
        trial.approval = _approval(start, end, pending=treatment)
        with refused("not started|expired"):
            trial.reserve(trial_id="t1")
        row = trial.order("SPY", "100", status="reserved", trial_id="t1")
        with refused("not started|expired"):
            trial.send(row)
        trial.db.expire_all()
        assert (row.status, row.reserved_cash) == (status, cash)
    assert trial.sent == []


@pytest.mark.parametrize("inside,policy,allowed", [(True, "hold", True), (False, "hold", False), (False, "reduce", True), (False, "flatten", True)])
def test_what_a_trial_may_sell_after_its_hours(trial, inside, policy, allowed):
    trial.approval = _approval(-60, 60 if inside else 0, remaining=policy)
    trial.holds("AAA", "5")
    row = trial.reserve("AAA", "5", side="sell", trial_id="t1")
    if allowed:
        assert trial.send(row).status == "accepted" and trial.sent == [("sell", "AAA", 5)]
        return
    with refused("does not authorize this sell"):
        trial.send(row)
    assert trial.sent == [] and row.status == "reserved"


@pytest.mark.parametrize("minutes,inside", [(-61, False), (-60, True), (59, True), (60, False)])
def test_approved_hours_start_on_time_and_end_on_time(minutes, inside):
    assert ledger._approved_entry_window(_approval()[1], NOON + timedelta(minutes=minutes))[0] is inside


@pytest.mark.parametrize("schedule", [None, {}, {"start_at": "soon", "end_at": "later"}])
def test_unreadable_hours_are_never_open(schedule):
    assert ledger._approved_entry_window(SimpleNamespace(schedule=schedule), NOON)[0] is False
