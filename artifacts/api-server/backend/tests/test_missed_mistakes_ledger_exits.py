"""Order-ledger checks that deliberate mistakes slipped past: stops and targets (12-31 run).

The prices of a new stop and target, attaching Alpaca's stop orders to the
right position, and which live exits belong to which strategy.
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from app.core.config import settings
from app.models import StockLearningCycle, StockPaperTrial, Strategy
from app.models.stock_paper import StockPaperLedgerEvent, StockPaperOrder, StockPaperTrialLot
from app.services import stock_paper_ledger as ledger
from tests.test_entry_protections import _seed_account, sqlite_db  # noqa: F401  (fixture)

D = Decimal


def _order(db, account, key, **values):
    row = StockPaperOrder(**{"account_id": account.id, "client_order_id": key, "symbol": "SPY", "side": "buy",
                             "quantity": D("10"), "limit_price": D("100"), "status": "accepted", "time_in_force": "gtc",
                             "source": "stock_paper", "raw_payload": {}, **values})
    db.add(row)
    db.commit()
    return row


# ---------------------------------------------------------------- new stop and target

@pytest.mark.parametrize("price,stop,take,expected", [
    ("100", "0.05", "0.10", ("bracket", "95", "110")),
    ("100", "0.05", None, ("oto", "95", None)),
    ("100", None, "0.10", ("oto", None, "110")),
    # At least one tick from the entry price, on the right side of it.
    ("100", "0.00001", "0.00001", ("bracket", "99.99", "100.01")),
    ("0.5", "0.00001", "0.00001", ("bracket", "0.4999", "0.5001")),
    ("100.005", "0.00001", "0.00001", ("bracket", "99.99", "100.02")),
])
def test_stop_and_target_prices(price, stop, take, expected):
    plan = ledger.build_exit_plan(D(price), stop_loss_pct=stop, take_profit_pct=take)
    assert (plan["order_class"], *(plan[key] and str(plan[key].normalize()) for key in ("stop_price", "take_profit_price"))) == (
        expected[0], *(value and str(D(value).normalize()) for value in expected[1:]))


@pytest.mark.parametrize("stop,take", [("1", "0.1"), ("-0.01", "0.1"), ("0.05", "-0.01"), ("-0.01", None), (None, "-0.01"),
                                       ("nan", "0.1"), ("0.05", "nan"), ("0.05", "inf"), ("-inf", "0.1"), ("x", "0.1")])
def test_impossible_percentages_are_refused(stop, take):
    with pytest.raises(ledger.StockPaperError, match="percentages are invalid"):
        ledger.build_exit_plan(D("100"), stop_loss_pct=stop, take_profit_pct=take)


@pytest.mark.parametrize("price,message", [("0", "positive entry price"), ("-1", "positive entry price"), ("0.0001", "rounds to zero")])
def test_a_price_that_leaves_no_room_for_a_stop_is_refused(price, message):
    with pytest.raises(ledger.StockPaperError, match=message):
        ledger.build_exit_plan(D(price), stop_loss_pct="0.05", take_profit_pct="0.1")


# ---------------------------------------------------------------- which exits belong to whom

def test_live_exits_can_be_asked_for_one_stock_and_one_strategy(sqlite_db):  # noqa: F811
    db = sqlite_db
    account = _seed_account(db)
    db.add_all([Strategy(id=n, name=f"s{n}", strategy_type="rsi_mean_reversion", parameters={}) for n in (51, 52)])
    db.commit()
    mine = _order(db, account, "mine", side="sell", leg_role="stop_loss", strategy_id=51)
    other = _order(db, account, "other", side="sell", leg_role="stop_loss", strategy_id=52)
    elsewhere = _order(db, account, "elsewhere", side="sell", leg_role="stop_loss", strategy_id=51, symbol="QQQ")
    _order(db, account, "ended", side="sell", leg_role="stop_loss", strategy_id=51, status="filled")

    def ids(*args, **kwargs):
        return {row.id for row in ledger.live_exit_orders(db, account.id, *args, **kwargs)}

    assert ids() == {mine.id, other.id, elsewhere.id}
    assert ids("SPY") == {mine.id, other.id}
    assert ids("SPY", strategy_ids={51}) == {mine.id}
    assert ids("SPY", strategy_ids=set()) == set()


def test_one_order_is_cancelled_when_every_stop_of_a_position_is_still_waiting():
    legs = [SimpleNamespace(id=n, broker_order_id=f"b-{n}", leg_role=role, parent_order_id=1, status=status, order_class="bracket")
            for n, role, status in ((2, "take_profit", "held"), (3, "stop_loss", "held"))]
    assert [row.id for row in ledger.exit_cancel_targets(legs)] == [2]
    legs[1].status = "new"  # the working one is the one Alpaca will cancel
    assert [row.id for row in ledger.exit_cancel_targets(legs)] == [3]


# ---------------------------------------------------------------- attaching Alpaca's stop to its entry

def _leg(**values):
    return {"id": "leg-1", "client_order_id": "c-1", "type": "stop", "side": "sell", "symbol": "SPY", "qty": "10",
            "stop_price": "95", "time_in_force": "GTC", "status": "new", **values}


@pytest.fixture
def entry(sqlite_db):  # noqa: F811
    account = _seed_account(sqlite_db)
    sqlite_db.add_all([Strategy(id=n, name=f"s{n}", strategy_type="rsi_mean_reversion", parameters={}) for n in (51, 52)])
    sqlite_db.commit()
    return _order(sqlite_db, account, "entry", status="filled", strategy_id=51, broker_order_id="entry-1", order_class="bracket")


def test_a_stop_is_attached_with_its_own_price_and_the_entrys_owner(sqlite_db, entry):  # noqa: F811
    row = ledger._exit_leg_row(sqlite_db, entry, _leg())
    assert (row.leg_role, row.parent_order_id, row.strategy_id, row.source) == ("stop_loss", entry.id, 51, "stock_paper")
    assert (row.symbol, row.side, row.quantity, row.stop_price, row.limit_price) == ("SPY", "sell", 10, 95, None)
    assert (row.status, row.time_in_force, row.reserved_cash) == ("new", "gtc", 0)


def test_fields_alpaca_leaves_out_come_from_the_entry(sqlite_db, entry):  # noqa: F811
    row = ledger._exit_leg_row(sqlite_db, entry, _leg(symbol=None, qty=None, time_in_force=None, status=None, client_order_id=None))
    assert (row.symbol, row.quantity, row.time_in_force, row.status) == ("SPY", 10, "gtc", "held")
    assert row.client_order_id == "broker-leg-1"


@pytest.mark.parametrize("wrong", [{"id": None}, {"type": "market"}, {"symbol": "QQQ"}, {"side": "buy"}, {"qty": "0"}])
def test_an_order_that_cannot_be_the_entrys_exit_is_not_attached(sqlite_db, entry, wrong):  # noqa: F811
    assert ledger._exit_leg_row(sqlite_db, entry, _leg(**wrong)) is None
    sqlite_db.flush()
    assert sqlite_db.query(StockPaperOrder).count() == 1


def test_a_stop_first_seen_as_an_unknown_order_is_adopted(sqlite_db, entry):  # noqa: F811
    seen = _order(sqlite_db, SimpleNamespace(id=entry.account_id), "c-1", side="sell", broker_order_id="leg-1", source="broker_import")
    row = ledger._exit_leg_row(sqlite_db, entry, _leg())
    assert row.id == seen.id
    assert (row.parent_order_id, row.leg_role, row.strategy_id, row.source) == (entry.id, "stop_loss", 51, "stock_paper")


def test_an_order_of_another_position_is_not_taken_over(sqlite_db, entry):  # noqa: F811
    other = _order(sqlite_db, SimpleNamespace(id=entry.account_id), "other-entry", status="filled")
    account = SimpleNamespace(id=entry.account_id)
    linked = _order(sqlite_db, account, "c-1", side="sell", broker_order_id="leg-1", source="broker_import", parent_order_id=other.id)
    with pytest.raises(ledger.StockPaperError, match="already linked"):
        ledger._exit_leg_row(sqlite_db, entry, _leg())
    linked.parent_order_id, linked.source = None, "manual"  # one of the app's own sales
    sqlite_db.commit()
    with pytest.raises(ledger.StockPaperError, match="already linked"):
        ledger._exit_leg_row(sqlite_db, entry, _leg())


def test_an_entry_without_a_strategy_does_not_erase_the_stops_strategy(sqlite_db, entry):  # noqa: F811
    entry.strategy_id = None
    _order(sqlite_db, SimpleNamespace(id=entry.account_id), "c-1", side="sell", broker_order_id="leg-1", source="broker_import",
           strategy_id=52)
    assert ledger._exit_leg_row(sqlite_db, entry, _leg()).strategy_id == 52


# ---------------------------------------------------------------- the approval behind a trial's order

def _approval_db(*, trial="t", source="c-1", sessions=1, cycle=True, approval=True):
    """Trial "t", reached directly or through lot 7. Any other lookup finds nothing."""
    rows = {(StockPaperTrialLot, 7): SimpleNamespace(trial_id=trial),
            (StockPaperTrial, "t"): SimpleNamespace(source_cycle_id=source, policy={"regular_sessions": sessions}),
            (StockLearningCycle, "c-1"): SimpleNamespace(cycle_id="c-1", evidence={}) if cycle else None}
    return SimpleNamespace(get=lambda model, key: rows.get((model, key)), scalar=lambda _query: SimpleNamespace() if approval else None)


def _trial_order(trial_id=None, lot=None):
    return SimpleNamespace(trial_id=trial_id, trial_lot_id=lot)


def test_an_order_outside_any_trial_needs_no_run_approval():
    assert ledger._approved_trial_context(_approval_db(), _trial_order()) is None


@pytest.mark.parametrize("order", [_trial_order("t"), _trial_order(lot=7), _trial_order("t", lot=8)])
@pytest.mark.parametrize("missing", [{"cycle": False}, {"approval": False}])
def test_a_one_day_run_without_its_approval_is_refused(order, missing):
    with pytest.raises(ledger.StockPaperError, match="requires a current immutable run approval"):
        ledger._approved_trial_context(_approval_db(**missing), order)
    # A longer trial has its own approval rules and is not refused here.
    assert ledger._approved_trial_context(_approval_db(sessions=20, **missing), order) is None


@pytest.mark.parametrize("db", [_approval_db(source=None), _approval_db(trial="unknown")])
def test_a_trial_that_leads_nowhere_is_refused(db):
    with pytest.raises(ledger.StockPaperError, match="no governed trial"):
        ledger._approved_trial_context(db, _trial_order(lot=7))


# ---------------------------------------------------------------- an approved run's hours, fees, repeated notices

def test_an_approved_run_starts_and_ends_on_the_minute():
    start = datetime(2027, 1, 4, 14, 30, tzinfo=timezone.utc)
    end = start + timedelta(hours=6)
    approval = SimpleNamespace(schedule={"start_at": start.isoformat(), "end_at": end.isoformat()})
    second = timedelta(seconds=1)
    allowed = [ledger._approved_entry_window(approval, now)[0] for now in (start - second, start, end - second, end)]
    assert allowed == [False, True, True, False]
    assert ledger._approved_entry_window(SimpleNamespace(schedule={"start_at": start.isoformat()}), start) == (
        False, "Paper approval has invalid durable session boundaries")


@pytest.mark.parametrize("listed,streamed,kept", [(None, "0.02", "0.02"), ("0.01", "0.02", "0.01"), ("0.01", None, "0.01")])
def test_a_streamed_fee_fills_a_gap_but_never_replaces_a_listed_one(listed, streamed, kept):
    client = object.__new__(ledger.AlpacaPaperClient)
    row = {"id": "20270104::abc", "activity_type": "FILL", "qty": "1", **({"commission": listed} if listed else {})}
    with patch.object(settings, "alpaca_activity_sse_enabled", True), \
            patch.object(client, "_activity_pages", return_value=[row], create=True), \
            patch.object(client, "_activity_sse", return_value=[{}], create=True), \
            patch.object(client, "_sse_activity_to_legacy", return_value={"id": "abc", "qty": "9", "commission": streamed}, create=True):
        merged = client._activity_history()
    assert merged == [{"id": "20270104::abc", "activity_type": "FILL", "qty": "1", "commission": kept}]


def test_the_same_notice_is_stored_once_and_a_different_one_again(sqlite_db):  # noqa: F811
    db = sqlite_db
    account = _seed_account(db)
    for args in (("fee", "listed", "a", {"n": 1}), ("fee", "listed", "a", {"n": 1}), ("fee", "listed", "a", {"n": 2}),
                 ("fee", "listed", "b", {"n": 1}), ("fee", "charged", "a", {"n": 1}), ("tax", "listed", "a", {"n": 1}),
                 ("fee", "listed", "c", None), ("fee", "listed", "c", None)):
        ledger._event_once(db, account, *args)
        db.flush()
    assert db.query(StockPaperLedgerEvent).filter(StockPaperLedgerEvent.event_type.in_(("fee", "tax"))).count() == 6


def test_only_a_missing_listing_means_alpaca_does_not_know_the_stock():
    client = object.__new__(ledger.AlpacaPaperClient)
    for status in (404, 429, 503, None):
        with patch.object(client, "_request", side_effect=ledger.StockPaperUnavailable("no answer", status_code=status), create=True):
            if status == 404:
                assert client.asset("spy") is None
            else:  # not knowing is not the same as "not tradable"
                with pytest.raises(ledger.StockPaperUnavailable):
                    client.asset("spy")


@pytest.mark.parametrize("kind,group", [(None, "fill"), ("fill", "fill"), ("DIV", "dividend"), ("SPLIT", "corporate_action"), ("FEE", "fee"),
                                        ("CSD", "transfer_or_cash_movement"), ("JNLC", "broker_adjustment"), ("NEW", "unsupported")])
def test_what_kind_of_account_activity_it_is(kind, group):
    assert ledger._activity_classification({"activity_type": kind}) == group
