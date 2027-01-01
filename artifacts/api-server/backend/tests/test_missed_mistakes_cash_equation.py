"""Fills, holdings and the cash sum that says whether our books match Alpaca's (12-31 deliberate-mistake run)."""
from __future__ import annotations

from datetime import UTC, datetime, timedelta
from decimal import Decimal
from types import SimpleNamespace

import pytest

from app.models.stock_paper import (
    StockPaperAccount,
    StockPaperBrokerActivity,
    StockPaperFill,
    StockPaperLedgerEvent,
    StockPaperOrder,
    StockPaperPosition,
)
from app.services import stock_paper_ledger as ledger
from app.services.stock_paper_ledger import StockPaperError
from tests.test_entry_protections import sqlite_db  # noqa: F401  (fixture)

D = Decimal
NOW = datetime(2026, 1, 9, 15, tzinfo=UTC)
FILL = {"id": "f", "activity_type": "FILL", "transaction_time": "2026-01-08T15:00:00+00:00", "symbol": "SPY", "side": "buy", "qty": "2", "price": "100",
        "order_id": "o"}


@pytest.fixture()
def books(sqlite_db):  # noqa: F811
    db = sqlite_db

    def account(name):
        row = StockPaperAccount(broker_account_id=name, cash=D("1000"), buying_power=D("1000"), equity=D("1000"), last_equity=D("1000"),
                                status="reconciled", raw_payload={})
        db.add(row)
        db.flush()
        return row

    def bought(name, owner, **values):
        row = StockPaperOrder(**{"account_id": owner.id, "client_order_id": name, "broker_order_id": name, "symbol": "SPY", "side": "buy",
                                 "quantity": D("2"), "status": "filled",
                                 "source": "scheduled_paper_signal"} | values)
        db.add(row)
        db.flush()
        return row

    mine = account("mine")
    books = SimpleNamespace(db=db, mine=mine, other=account("other"), bought=bought, order=bought("o", mine),
                            take=lambda *rows: ledger._upsert_fills(db, mine, list(rows), NOW))
    books.fill = lambda: db.query(StockPaperFill).filter_by(broker_activity_id="f").one()
    return books


# ---------------------------------------------------------- fills

def test_a_fill_is_stored_once_with_its_order_time_and_fee(books):
    assert books.take(FILL) == set()
    books.db.flush()
    row = books.fill()
    assert (row.order_id, row.quantity, row.price, row.fee, row.cost_known) == (books.order.id, 2, 100, None, False)
    assert ledger._utc(row.filled_at) == datetime(2026, 1, 8, 15, tzinfo=UTC)
    assert books.take(FILL) == set()
    assert books.take(FILL | {"id": "paid", "commission": "0.02"}) == set()
    books.db.flush()
    paid = books.db.query(StockPaperFill).filter_by(broker_activity_id="paid").one()
    assert (paid.fee, paid.cost_known) == (D("0.02"), True) and books.db.query(StockPaperFill).count() == 2


@pytest.mark.parametrize("change", [{"qty": "3"}, {"price": "101"}, {"symbol": "QQQ"}, {"side": "sell"}, {"order_id": None}, {"order_id": "elsewhere"},
                                    {"transaction_time": "2026-01-08T15:00:01+00:00"}, {"new_field": "x"}])
def test_a_stored_fill_may_not_change(books, change):
    books.take(FILL)
    books.db.flush()
    with pytest.raises(StockPaperError):
        books.take(FILL | change)


def test_a_fee_may_be_added_once_and_then_not_change(books):
    books.take(FILL)
    books.db.flush()
    assert books.take(FILL | {"commission": "0.02"}) == {"f"}
    assert (books.fill().fee, books.fill().cost_known, books.fill().raw_payload["commission"]) == (D("0.02"), True, "0.02")
    assert books.take(FILL | {"commission": "0.02"}) == set()
    for changed in ({"commission": "0.03"}, {}, {"commission": "0.02", "qty": "3"}):
        with pytest.raises(StockPaperError):
            books.take(FILL | changed)


def test_a_fee_may_not_hide_another_change(books):
    books.take(FILL)
    books.db.flush()
    with pytest.raises(StockPaperError):
        books.take(FILL | {"commission": "0.02", "price": "101"})


def test_the_streams_labels_may_be_added_to_a_stored_fill(books):
    books.take(FILL)
    books.db.flush()
    labelled = FILL | {"activity_source": ledger.STREAM_SOURCE, "activity_event_id": "7", "net_amount": "-200"}
    assert books.take(labelled) == set()
    assert books.fill().raw_payload == labelled and books.fill().fee is None
    with pytest.raises(StockPaperError):
        books.take(labelled | {"price": "101"})


@pytest.mark.parametrize("change,words", [({"id": " "}, "missing an identifier"), ({"side": "short"}, "unsupported side"),
                                          ({"symbol": "QQQ"}, "does not match its order"), ({"side": "sell"}, "does not match its order"),
                                          ({"order_id": "theirs"}, "another ledger account's order")])
def test_a_first_fill_must_fit_its_order(books, change, words):
    books.bought("theirs", books.other)
    with pytest.raises(StockPaperError, match=words):
        books.take(FILL | change)


def test_a_fill_or_activity_of_another_account_is_refused(books):
    books.db.add(StockPaperBrokerActivity(account_id=books.other.id, broker_activity_id="cash", activity_type="CSD", raw_payload={}, occurred_at=NOW))
    books.take(FILL)
    books.db.flush()
    with pytest.raises(StockPaperError, match="activity belongs to another"):
        books.take({"id": "cash", "activity_type": "CSD", "net_amount": "1", "date": "2026-01-08"})
    books.fill().account_id = books.other.id
    books.db.flush()
    with pytest.raises(StockPaperError, match="fill belongs to another"):
        books.take(FILL)


def test_a_fill_does_not_move_to_another_order(books):
    books.take(FILL)
    books.db.flush()
    other = books.bought("o2", books.mine)
    books.order.broker_order_id, other.broker_order_id = "o-old", "o"
    books.db.flush()
    with pytest.raises(StockPaperError, match="order link conflicts"):
        books.take(FILL)


def test_a_fill_finds_its_order_later(books):
    early = FILL | {"id": "early", "order_id": "late-order"}
    books.take(early)
    books.db.flush()
    row = books.db.query(StockPaperFill).filter_by(broker_activity_id="early").one()
    assert row.order_id is None and row.broker_order_id == "late-order"
    found = books.bought("late-order", books.mine)
    books.take(early)
    books.db.flush()
    assert row.order_id == found.id
    books.take(early)
    assert books.db.query(StockPaperLedgerEvent).filter_by(event_type="fill_order_link_recovered").count() == 1


def test_cash_that_is_not_a_fill_makes_no_fill_and_may_not_change(books):
    fee = {"id": "fee", "activity_type": "FEE", "date": "2026-01-08", "net_amount": "-0.02"}
    books.take(fee)
    books.db.flush()
    assert books.db.query(StockPaperFill).count() == 0
    with pytest.raises(StockPaperError):
        books.take(fee | {"net_amount": "-0.03"})
    with pytest.raises(StockPaperError):  # a fee has no commission to be filled in later
        books.take(fee | {"commission": "0.01"})
    books.take(fee | {"activity_source": ledger.STREAM_SOURCE, "activity_event_id": "9", "net_amount": "-0.020"})


def test_only_cash_rows_the_stream_alone_reported_are_removed(books):
    stream = {"activity_source": ledger.STREAM_SOURCE}
    for name, kind, raw in (("gone", "FEE", stream), ("listed", "FEE", stream), ("rest", "FEE", {}), ("fill", "FILL", stream)):
        books.db.add(StockPaperBrokerActivity(account_id=books.mine.id, broker_activity_id=name, activity_type=kind, raw_payload=raw, occurred_at=NOW))
    books.db.add(StockPaperBrokerActivity(account_id=books.other.id, broker_activity_id="theirs", activity_type="FEE", raw_payload=stream, occurred_at=NOW))
    books.db.flush()
    assert ledger._remove_unmatched_sse_cash_duplicates(books.db, books.mine, {"listed"}) == 1
    books.db.flush()
    assert {row.broker_activity_id for row in books.db.query(StockPaperBrokerActivity)} == {"listed", "rest", "fill", "theirs"}
    assert ledger._remove_unmatched_sse_cash_duplicates(books.db, books.mine, {"listed"}) == 0
    events = books.db.query(StockPaperLedgerEvent).filter_by(event_type="sse_duplicate_cleanup").all()
    assert [row.payload for row in events] == [{"removed_count": 1}]


# ---------------------------------------------------------- holdings

def _held(symbol, qty, value):
    return {"symbol": symbol, "qty": qty, "market_value": value}


def test_holdings_follow_alpaca_and_every_difference_is_named(books):
    def sync(*rows, **kw):
        found = ledger._sync_positions(books.db, books.mine, list(rows), NOW, **{"detect_drift": True} | kw)
        books.db.flush()
        return found

    books.db.add(StockPaperPosition(account_id=books.other.id, symbol="XOM", quantity=D("1"), observed_at=NOW, raw_payload={}))
    assert sync(_held("SPY", "2", "200"), _held("QQQ", "1", None), detect_drift=False) == []
    assert sync(_held("SPY", "2", "210"), _held("QQQ", "1", None)) == []  # only the price moved
    assert sync(_held("SPY", "3", "300"), _held("IWM", "1", "100")) == ["IWM", "QQQ", "SPY"]
    assert {(row.symbol, row.quantity) for row in books.db.query(StockPaperPosition).filter_by(account_id=books.mine.id)} == {("SPY", 3), ("IWM", 1)}
    assert books.db.query(StockPaperPosition).filter_by(account_id=books.other.id).count() == 1


@pytest.mark.parametrize("equity,worth,found", [("1000", "1000", []), ("1000", "1000.01", ["LEVERAGE"]), ("0", "1", [])])
def test_holding_more_than_the_account_is_worth_is_noticed(books, equity, worth, found):
    books.mine.equity = D(equity)
    assert ledger._sync_positions(books.db, books.mine, [_held("SPY", "2", worth)], NOW, detect_drift=False) == found


# ---------------------------------------------------------- does the cash add up?

SINCE = datetime(2026, 1, 8, tzinfo=UTC)
PAID = FILL | {"commission": "0.02"}


def _sum(rows, before, after, had=None, has=(("SPY", "2"),), **kw):
    return ledger._equation_failure(rows, D(before), D(after), {k: D(v) for k, v in (had or {}).items()},
                                    [{"symbol": k, "quantity": D(v)} for k, v in has], kw.pop("since", SINCE), **kw)


def test_cash_and_shares_that_add_up_are_accepted():
    assert _sum([PAID], "1000", "799.98") is None
    assert _sum([FILL], "1000", "800") is None
    assert _sum([PAID | {"side": "sell", "qty": "1"}], "0", "99.98", had={"SPY": "3"}) is None
    assert _sum([PAID | {"qty": "1"}, PAID | {"id": "g", "qty": "1"}], "1000", "799.96") is None
    assert _sum([PAID, {"activity_type": "CSD", "date": "2026-01-01", "net_amount": "50"}], "1000", "849.98") is None
    assert _sum([{"activity_type": "FEE", "date": "2026-01-08", "net_amount": "-1", "commission": "0"}], "10", "9", has=()) is None
    assert _sum([], "5", "5", had={"SPY": "2"}) is None
    assert _sum([PAID | {"side": "sell"}], "0", "199.98", had={"SPY": "2"}, has=()) is None


@pytest.mark.parametrize("rows,before,after,kw,words", [
    ([PAID], "1000", "799.99", {}, "does not reconcile to reported fills"), ([FILL], "1000", "799.99", {}, "unverified residual"),
    ([PAID], "1000", "799.98", {"has": (("SPY", "3"),)}, "quantity does not reconcile for SPY"),
    ([PAID], "1000", "799.98", {"has": (("SPY", "2"), ("XOM", "1"))}, "quantity does not reconcile for XOM"),
    ([PAID], "1000", "799.98", {"had": {"XOM": "1"}}, "quantity does not reconcile for XOM"),
    ([PAID], "1000", "799.98", {"has": ()}, "quantity does not reconcile for SPY"),
    ([], "5", "6", {"has": ()}, "cash changed without"), ([], "5", "5", {}, "positions changed without"),
    ([{"activity_type": "SPLIT", "date": "2026-01-08"}], "1", "1", {}, "Unsupported .*SPLIT"),
    ([{"id": "x", "side": "buy"}], "1", "1", {}, "lacks a stable"),
    ([{"activity_type": "CSD", "date": "2026-01-08"}], "1", "1", {"has": ()}, "lacks a valid net amount"),
    ([PAID | {"side": "x"}], "1", "1", {}, "incomplete equation fields"), ([PAID | {"symbol": ""}], "1", "1", {}, "incomplete equation fields")])
def test_cash_or_shares_that_do_not_add_up_are_named(rows, before, after, kw, words):
    import re

    assert re.search(words, _sum(rows, before, after, **kw))


def test_a_fill_from_before_the_last_comparison_needs_a_person_unless_it_was_allowed():
    at = datetime.fromisoformat(FILL["transaction_time"])
    assert "Late broker fill" in _sum([PAID], "1000", "799.98", since=at)
    assert _sum([PAID], "1000", "799.98", since=at - timedelta(seconds=1)) is None
    assert _sum([PAID], "1000", "799.98", since=None) is None
    assert _sum([PAID], "1000", "799.98", since=at, allowed_late_activity_ids={"f"}) is None
    assert "Late broker fill" in _sum([PAID], "1000", "799.98", since=at, allowed_late_activity_ids={"g"})


# ---------------------------------------------------------- a fee told later that explains the missing cents

@pytest.fixture()
def owed(books):
    """The last comparison stopped trading over two missing cents beside fill ``f``; its fee has now arrived."""
    books.take(PAID)
    books.halted = lambda **payload: books.db.add(StockPaperLedgerEvent(account_id=books.mine.id, event_type="reconcile", status="halted",
                                                                       reason="r", payload=payload)) or books.db.flush()
    books.halted(cash_residual="-0.02", activity_ids=["f"])

    def settles(ids=("f",), before="800", after="800", has="2"):
        return ledger._enriched_fill_resolves_residual(books.db, books.mine, set(ids), D(before), D(after), {"SPY": D("2")},
                                                       [{"symbol": "SPY", "quantity": D(has)}])

    books.settles = settles
    return books


def test_a_late_fee_settles_exactly_the_cents_that_were_missing(owed):
    assert owed.settles() is True
    assert not owed.settles(ids=()) and not owed.settles(after="799.99") and not owed.settles(has="3") and not owed.settles(ids={"f", "g"})
    owed.halted(note="another reason")  # says nothing about cash: the one before still counts
    owed.halted(cash_residual="-0.05", activity_ids=[])
    assert owed.settles() is True
    owed.halted(cash_residual="-0.03", activity_ids=["f"])  # the newest is what has to be explained
    assert owed.settles() is False


def test_without_a_recorded_difference_a_late_fee_settles_nothing(owed):
    owed.db.query(StockPaperLedgerEvent).update({"account_id": owed.other.id})
    assert owed.settles() is False
