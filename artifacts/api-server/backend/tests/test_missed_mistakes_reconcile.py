"""Comparing the account with Alpaca: what must stop trading, and what must not (12-31 deliberate-mistake run)."""
from __future__ import annotations

from datetime import UTC, datetime
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from app.core.config import settings
from app.models.stock_paper import (
    StockPaperAccount,
    StockPaperLedgerEvent,
    StockPaperOrder,
)
from app.services import stock_paper_ledger as ledger_service
from app.services.stock_paper_ledger import (
    StockPaperError,
    reconcile_stock_paper_account,
)
from tests.test_alpaca_activity_ledger import initialize, ledger  # noqa: F401
from tests.test_false_halts import _own, order

D = Decimal
NOW = datetime(2026, 1, 9, tzinfo=UTC)


@pytest.fixture()
def book(ledger):  # noqa: F811
    """A compared account with 1,000 in cash and nothing else."""
    db, broker = ledger
    initialize(db, broker)
    assert reconcile_stock_paper_account(db, broker)["status"] == "reconciled"
    return SimpleNamespace(db=db, broker=broker, compare=lambda: reconcile_stock_paper_account(db, broker)["status"],
                           account=lambda: db.query(StockPaperAccount).one())


def test_an_open_order_alpaca_no_longer_knows_stops_trading(book):
    _own(book.db, book.broker, order("gone", "5", "0", None, status="new"))
    assert book.compare() == "reconciled"
    book.broker.order_rows.clear()  # neither in the history nor when asked for by name
    assert book.compare() == "halted"
    event = book.db.query(StockPaperLedgerEvent).filter_by(event_type="reconcile", status="halted").one()
    assert event.payload == {"unresolved_client_order_ids": ["client-gone"]}


def test_an_order_still_in_alpacas_list_is_enough_when_asking_for_it_fails(book):
    """Two rows with one name make the app ask; no answer is no problem while the order itself is listed."""
    _own(book.db, book.broker, order("here", "5", "0", None, status="new"))
    assert book.compare() == "reconciled"
    with patch.object(ledger_service, "_history_already_answers", return_value=False):
        assert book.compare() == "reconciled"


@pytest.mark.parametrize("configured,status", [("", "reconciled"), ("  ", "reconciled"), ("same", "reconciled"), ("another-account", "halted")])
def test_only_the_configured_alpaca_account_is_ever_compared(book, configured, status):
    with patch.object(settings, "paper_broker_account_id", book.account().broker_account_id if configured == "same" else configured):
        assert book.compare() == status
    if status == "halted":
        assert "configured account" in book.account().halt_reason


# ---------------------------------------------------------- reading what Alpaca sends

ACCOUNT = {"id": "a", "currency": "usd", "status": "active", "cash": "1", "buying_power": "2", "equity": "3", "last_equity": "4"}


def test_an_account_in_dollars_and_active_is_read(ledger):  # noqa: F811
    values = ledger_service._account_values(ACCOUNT, NOW)
    assert [values[k] for k in ("broker_account_id", "currency", "cash", "buying_power", "equity", "last_equity")] == ["a", "USD", 1, 2, 3, 4]
    for raw, words in ((None, "USD"), ([], "USD"), (ACCOUNT | {"currency": "EUR"}, "USD"), (ACCOUNT | {"status": "ACCOUNT_CLOSED"}, "ACTIVE"),
                       (ACCOUNT | {"id": " "}, "identifier"), (ACCOUNT | {"cash": "-1"}, "cash"), (ACCOUNT | {"equity": None}, "equity")):
        with pytest.raises(StockPaperError, match=words):
            ledger_service._account_values(raw, NOW)


def test_a_holding_is_read_and_a_short_one_refused():
    raw = {"symbol": " spy ", "qty": "2", "avg_entry_price": "10", "current_price": "11", "market_value": "22", "cost_basis": "20", "unrealized_pl": "-3"}
    values = ledger_service._position_values(raw, NOW)
    assert [values[k] for k in ("symbol", "quantity", "average_entry_price", "current_price", "market_value", "cost_basis", "unrealized_pl")] == [
        "SPY", 2, 10, 11, 22, 20, -3]
    bare = ledger_service._position_values({"symbol": "SPY", "qty": "0"}, NOW)
    assert bare["quantity"] == 0 and bare["observed_at"] == NOW
    assert [bare[k] for k in ("average_entry_price", "current_price", "market_value", "cost_basis", "unrealized_pl")] == [None] * 5
    with pytest.raises(StockPaperError, match="Short position"):
        ledger_service._position_values({"symbol": "SPY", "qty": "-1"}, NOW)
    with pytest.raises(StockPaperError, match="symbol"):
        ledger_service._position_values({"qty": "1"}, NOW)


@pytest.mark.parametrize("raw,expected", [
    ({"transaction_time": "2026-01-02T15:00:00Z", "created_at": "2026-01-03T00:00:00Z", "date": "2026-01-04"}, datetime(2026, 1, 2, 15, tzinfo=UTC)),
    ({"created_at": "2026-01-03T00:00:00Z", "date": "2026-01-04"}, datetime(2026, 1, 3, tzinfo=UTC)),
    ({"date": "2026-01-04"}, datetime(2026, 1, 4, tzinfo=UTC)), ({}, datetime(2026, 1, 9, tzinfo=UTC))])
def test_an_activity_keeps_alpacas_own_time(raw, expected):
    assert ledger_service._activity_timestamp(raw, datetime(2026, 1, 9, tzinfo=UTC)) == expected


@pytest.mark.parametrize("change,words", [
    ({"id": ""}, "missing an identifier"), ({"side": "short"}, "unsupported side"), ({"symbol": ""}, "incomplete"), ({"type": "odd"}, "incomplete"),
    ({"time_in_force": None}, "incomplete"), ({"symbol": "QQQ"}, "immutable"), ({"side": "sell"}, "immutable"), ({"qty": "6"}, "immutable"),
    ({"time_in_force": "gtc"}, "immutable"), ({"type": "limit", "limit_price": "9"}, "immutable")])
def test_an_order_that_changed_at_alpaca_stops_trading(book, change, words):
    row = order("mine", "5", "0", None, status="new")
    _own(book.db, book.broker, row)
    assert book.compare() == "reconciled"
    book.broker.order_rows[:] = [row | change]
    assert book.compare() == "halted" and words in book.account().halt_reason


def _leg(name, **values):
    return {"id": name, "client_order_id": f"alpaca-{name}", "symbol": "SPY", "side": "sell", "qty": "5", "type": "stop", "time_in_force": "gtc",
            "stop_price": "90", "status": "new", **values}


@pytest.fixture()
def protected(book):
    """A bought lot with its stop, both known."""
    account = book.account()
    entry = StockPaperOrder(account_id=account.id, client_order_id="client-entry", broker_order_id="entry", symbol="SPY", side="buy", quantity=D("5"),
                            order_type="limit", limit_price=D("100"), time_in_force="gtc", status="filled", source="scheduled_paper_signal", order_class="oto")
    book.db.add(entry)
    book.db.commit()
    book.row = {"id": "entry", "client_order_id": "client-entry", "symbol": "SPY", "side": "buy", "qty": "5", "type": "limit", "limit_price": "100",
                "time_in_force": "gtc", "status": "filled"}
    book.entry = entry

    def take(*rows, hints=None):
        ledger_service._upsert_orders(book.db, account, list(rows), hints)
        return {row.broker_order_id: row for row in book.db.query(StockPaperOrder).all()}

    book.take = take
    take(book.row, _leg("stop"), hints={"stop": "entry"})
    return book


def test_a_stop_follows_alpacas_size_price_and_state_but_nothing_else(protected):
    rows = protected.take(_leg("stop", qty="3", stop_price="91", status="canceled"))
    assert (rows["stop"].quantity, rows["stop"].stop_price, rows["stop"].status, rows["stop"].parent_order_id) == (3, 91, "canceled", protected.entry.id)
    assert protected.take(_leg("stop", stop_price=None))["stop"].stop_price == 91
    for change in ({"symbol": "QQQ"}, {"time_in_force": "day"}, {"type": "stop_limit"}, {"limit_price": "1"}):
        with pytest.raises(StockPaperError, match="exit leg immutable"):
            protected.take(_leg("stop", **change))


def test_a_stop_that_replaced_another_still_belongs_to_the_lot(protected):
    rows = protected.take(_leg("newer", replaces="stop"), _leg("stranger", replaces="nobody"), _leg("odd", replaces="entry"))
    assert (rows["newer"].parent_order_id, rows["newer"].leg_role, rows["newer"].source) == (protected.entry.id, "stop_loss", "scheduled_paper_signal")
    protected.take(_leg("seen"))  # first seen without a word about what it replaces
    assert protected.take(_leg("seen", replaces="stop"))["seen"].parent_order_id == protected.entry.id
    for name in ("stranger", "odd"):
        assert (rows[name].parent_order_id, rows[name].source) == (None, "broker_import")


def test_a_stop_without_a_strategy_takes_the_one_of_its_lot(protected):
    from app.models import Strategy

    protected.db.add(Strategy(id=51, name="s", strategy_type="t", parameters={}))
    protected.entry.strategy_id = 51
    protected.db.commit()
    assert protected.take(_leg("stop"))["stop"].strategy_id == 51


def test_the_stop_of_an_unknown_buy_is_not_taken_for_our_own(protected):
    outside = protected.row | {"id": "x", "client_order_id": "x"}
    rows = protected.take(outside, _leg("x-stop"), hints={"x-stop": "x"})
    assert (rows["x-stop"].parent_order_id, rows["x-stop"].source) == (None, "broker_import")


def test_an_order_of_another_account_is_never_taken_over(protected):
    other = StockPaperAccount(broker_account_id="other", cash=D("1"), buying_power=D("1"), equity=D("1"), last_equity=D("1"), status="reconciled", raw_payload={})
    protected.db.add(other)
    protected.db.flush()
    protected.entry.account_id = other.id
    protected.db.commit()
    with pytest.raises(StockPaperError, match="another ledger account"):
        protected.take(protected.row)


def test_the_answer_to_an_uncertain_order_settles_it(book):
    row = order("sent", "5", "0", None, status="accepted")
    _own(book.db, book.broker, row)
    mine = book.db.query(StockPaperOrder).filter_by(client_order_id="client-sent").one()
    mine.broker_order_id, mine.status, mine.uncertain_submission = None, "unknown", True
    book.db.commit()
    with patch.object(book.broker, "order_by_client_id", return_value=row):
        assert book.compare() == "reconciled"
    assert (mine.broker_order_id, mine.status, mine.uncertain_submission) == ("sent", "accepted", False)


def test_a_stop_listed_inside_its_buy_belongs_to_it(protected):
    rows = protected.take(protected.row | {"legs": [_leg("inside"), {}, None, {"symbol": "SPY"}]}, _leg("inside"))
    assert (rows["inside"].parent_order_id, rows["inside"].leg_role) == (protected.entry.id, "stop_loss")


@pytest.mark.parametrize("known_as,ours", [(None, True), ("another-order", False)])
def test_a_buy_learns_its_number_together_with_its_stop(protected, known_as, ours):
    """The buy was sent without an answer; the history now names it by our own name for it."""
    sent = StockPaperOrder(account_id=protected.entry.account_id, client_order_id="client-sent", broker_order_id=known_as, symbol="SPY", side="buy",
                           quantity=D("5"), order_type="limit", limit_price=D("100"), time_in_force="gtc", status="unknown", source="scheduled_paper_signal",
                           order_class="oto", uncertain_submission=True)
    protected.db.add(sent)
    protected.db.commit()
    parents = ledger_service._exit_leg_parents(protected.db, protected.account(),
                                               [protected.row | {"id": "sent", "client_order_id": "client-sent"}, {"id": "nameless"}], {"sent-stop": "sent", "x": "unheard-of"})
    assert parents == ({"sent-stop": sent} if ours else {})


def test_a_stop_first_seen_as_a_strangers_is_taken_in_once_its_buy_is_known(protected):
    assert protected.take(_leg("late"))["late"].source == "broker_import"
    taken = protected.take(_leg("late"), hints={"late": "entry"})["late"]
    assert (taken.parent_order_id, taken.leg_role, taken.source, taken.uncertain_submission) == (protected.entry.id, "stop_loss", "scheduled_paper_signal", False)
    assert protected.take(_leg("late"))["late"].parent_order_id == protected.entry.id


def test_our_own_sale_is_not_turned_into_a_stop_of_a_buy(protected):
    sale = StockPaperOrder(account_id=protected.entry.account_id, client_order_id="alpaca-sale", broker_order_id="sale", symbol="SPY", side="sell",
                           quantity=D("5"), order_type="stop", stop_price=D("90"), time_in_force="gtc", status="new", source="scheduled_paper_signal")
    protected.db.add(sale)
    protected.db.commit()
    protected.take(_leg("sale"), hints={"sale": "entry"})
    assert (sale.parent_order_id, sale.leg_role) == (None, None)


@pytest.mark.parametrize("sent,kept", [({"order_class": "OTO", "status": "held"}, ("oto", "held")), ({"order_class": "", "status": None}, ("simple", "unknown"))])
def test_a_strangers_order_is_kept_as_alpaca_describes_it(protected, sent, kept):
    row = protected.take(_leg("outside", **sent))["outside"]
    assert (row.order_class, row.status) == kept and (row.stop_price, row.reserved_cash, row.source) == (90, 0, "broker_import")


@pytest.mark.parametrize("first,second,same", [
    ({"id": "a", "qty": "1"}, {"id": "a", "qty": "1", "activity_event_id": "9", "net_amount": "5"}, True), ({"id": "a", "qty": "1"}, {"id": "a", "qty": "2"}, False),
    ({"activity_type": "FEE", "net_amount": "-1.0"}, {"activity_type": "FEE", "net_amount": "-1", "activity_source": "x"}, True),
    ({"activity_type": "FEE", "net_amount": "-1"}, {"activity_type": "FEE", "net_amount": "-2"}, False),
    ({"activity_type": "FEE", "net_amount": "odd"}, {"activity_type": "FEE", "net_amount": "odd"}, False)])
def test_two_reports_of_one_event_are_the_same_only_with_the_same_amounts(first, second, same):
    assert ledger_service._same_activity(first, second) is same


def test_only_labels_stored_with_the_same_event_are_put_back(book):
    from app.models.stock_paper import StockPaperBrokerActivity

    stream = {"activity_source": ledger_service.STREAM_SOURCE, "activity_event_id": "7", "commission": "0.02"}
    for name, kept in (("known", stream), ("plain", {}), ("changed", stream | {"qty": "9"})):
        book.db.add(StockPaperBrokerActivity(account_id=book.account().id, broker_activity_id=name, activity_type="FILL", occurred_at=NOW,
                                             raw_payload={"id": name, "qty": "1"} | kept))
    book.db.commit()
    rows = [{"id": name, "qty": "1"} for name in ("known", "plain", "changed", "new")] + [{"qty": "1"}, {"id": "known", "qty": "1", "commission": "0.03"}]
    assert ledger_service._with_stored_stream_labels(book.db, rows)[1:5] == rows[1:5]
    assert ledger_service._with_stored_stream_labels(book.db, rows[:1]) == [{"id": "known", "qty": "1"} | stream]
    assert ledger_service._with_stored_stream_labels(book.db, [rows[0] | {"commission": "0.02"}]) == [{"id": "known", "qty": "1"} | stream]
    assert ledger_service._with_stored_stream_labels(book.db, rows[-1:]) == rows[-1:]  # another fee than the one stored
