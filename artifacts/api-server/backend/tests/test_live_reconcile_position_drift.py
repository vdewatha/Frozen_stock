"""A live position quantity may only change by reported fills.

Everything else (a vanished, new or resized position, a transfer, a split, the
holdings found by the first import) halts the account until a person reviews it.
"""
from decimal import Decimal

import pytest

from app.models import LiveBrokerLedgerEvent, LiveBrokerPosition
from tests.test_live_reconcile_unflushed_reads import (
    FakeGateway, _assert_clear, _assert_halted, _own_fill, _own_order, _reconcile, _review, _start, db,
)


MISMATCH = "Live broker position quantity does not reconcile for "


def _activity(gateway: FakeGateway, activity_type: str, **fields: str) -> None:
    number = len(gateway.activity_rows) + 1
    gateway.activity_rows.append({
        "id": f"activity-{number}", "activity_type": activity_type,
        "transaction_time": "2026-09-15T15:02:00Z", **fields,
    })


def _dividend(gateway: FakeGateway) -> None:
    gateway.cash += Decimal("1")
    _activity(gateway, "DIV", symbol="SPY", net_amount="1.00")


CHANGES = pytest.mark.parametrize("after, symbol", [
    ({}, "SPY"), ({"SPY": "1"}, "SPY"), ({"SPY": "3"}, "SPY"), ({"SPY": "2", "QQQ": "1"}, "QQQ"),
], ids=["vanished", "decreased", "increased", "appeared"])


@CHANGES
def test_position_change_without_any_activity_halts(db, after, symbol):
    gateway = _start(db, SPY="2")
    gateway.holdings = {name: Decimal(quantity) for name, quantity in after.items()}

    account = _reconcile(db, gateway)

    _assert_halted(account, MISMATCH + symbol)
    assert account.halt_reason.count(MISMATCH) == 1
    # Reading the same state again is not an explanation.
    assert _reconcile(db, gateway).status == "halted"


@CHANGES
def test_position_change_beside_only_a_dividend_halts(db, after, symbol):
    gateway = _start(db, SPY="2")
    _dividend(gateway)
    gateway.holdings = {name: Decimal(quantity) for name, quantity in after.items()}

    _assert_halted(_reconcile(db, gateway), MISMATCH + symbol)


@pytest.mark.parametrize("before, after", [({"QQQ": "3"}, {}), ({}, {"QQQ": "3"})], ids=["vanished", "appeared"])
def test_position_change_beside_a_fill_and_a_dividend_halts(db, before, after):
    gateway = _start(db, SPY="2", **before)
    _own_fill(db, gateway, "SPY", "sell", "1")
    _dividend(gateway)
    gateway.holdings = {"SPY": Decimal("1"), **{name: Decimal(quantity) for name, quantity in after.items()}}

    account = _reconcile(db, gateway)

    _assert_halted(account, MISMATCH + "QQQ")
    assert MISMATCH + "SPY" not in account.halt_reason


def test_fill_missing_from_the_position_halts_beside_a_dividend(db):
    gateway = _start(db, SPY="2")
    _own_fill(db, gateway, "SPY", "sell", "2")
    _dividend(gateway)
    gateway.holdings = {"SPY": Decimal("2")}

    _assert_halted(_reconcile(db, gateway), MISMATCH + "SPY")


def test_explained_changes_do_not_halt(db):
    gateway = _start(db, SPY="2")
    _assert_clear(_reconcile(db, gateway))
    _dividend(gateway)
    _assert_clear(_reconcile(db, gateway))
    _own_fill(db, gateway, "SPY", "sell", "2")
    _own_fill(db, gateway, "QQQ", "buy", "1")
    _dividend(gateway)
    _assert_clear(_reconcile(db, gateway))


@pytest.mark.parametrize("activity_type, after", [
    ("SPLIT", "4"), ("REORG", "1"), ("JNLS", "3"), ("ACATS", "0.5"),
])
def test_share_changing_activity_halts_for_review(db, activity_type, after):
    # The broker reports the reason, but the app does not book it: a person
    # confirms the new quantity.
    gateway = _start(db, SPY="2")
    _activity(gateway, activity_type, symbol="SPY", qty=after)
    gateway.holdings["SPY"] = Decimal(after)

    _assert_halted(_reconcile(db, gateway), MISMATCH + "SPY")


def test_split_without_an_activity_halts_and_the_review_sets_the_new_baseline(db):
    gateway = _start(db, SPY="2")
    gateway.holdings["SPY"] = Decimal("4")
    account = _reconcile(db, gateway)
    _assert_halted(account, MISMATCH + "SPY")
    event = db.query(LiveBrokerLedgerEvent).order_by(LiveBrokerLedgerEvent.id.desc()).first()
    assert {name: Decimal(value) for name, value in event.payload["quantity_residual"].items()} == {"SPY": Decimal("2")}

    _review(db)

    _assert_clear(_reconcile(db, gateway))


def test_first_import_with_holdings_halts_until_reviewed(db):
    gateway = FakeGateway(SPY="2", QQQ="1")

    account = _reconcile(db, gateway)

    _assert_halted(account, MISMATCH + "SPY")
    assert MISMATCH + "QQQ" in account.halt_reason
    assert "first import" in account.halt_reason
    _review(db)
    _assert_clear(_reconcile(db, gateway))


def test_first_import_of_an_empty_account_does_not_halt(db):
    _assert_clear(_reconcile(db, FakeGateway()))


def test_nine_decimal_quantities_are_compared_as_the_broker_reports_them(db):
    # The column keeps eight decimals. While a caller holds the rows, one side
    # of the comparison is the rounded value and the other the reported one.
    gateway = _start(db, SPY="2.123456789")
    held = db.query(LiveBrokerPosition).all()
    assert held[0].quantity == Decimal("2.12345679")

    _assert_clear(_reconcile(db, gateway))


def _late_fee(gateway: FakeGateway) -> None:
    gateway.activity_rows[0]["commission"] = "0.50"


def _fill_without_fee(db) -> FakeGateway:
    gateway = _start(db, QQQ="3")
    _own_order(db, 1, "SPY", "buy", "1", broker_order_id="order-1")
    gateway.fill("SPY", "buy", "1", commission=None)
    gateway.cash -= Decimal("0.50")
    return gateway


def test_late_fee_alone_still_clears_the_cash_residual(db):
    gateway = _fill_without_fee(db)
    assert _reconcile(db, gateway).status == "halted"
    _late_fee(gateway)
    _assert_clear(_reconcile(db, gateway))


@pytest.mark.parametrize("vanishes_in", ["fill-run", "run-between", "fee-run"])
def test_late_fee_does_not_clear_a_position_difference(db, vanishes_in):
    # The fee explains the cash. It says nothing about the vanished QQQ.
    gateway = _fill_without_fee(db)
    if vanishes_in == "fill-run":
        del gateway.holdings["QQQ"]
    assert _reconcile(db, gateway).status == "halted"
    if vanishes_in == "run-between":
        del gateway.holdings["QQQ"]
        assert _reconcile(db, gateway).status == "halted"
    _late_fee(gateway)
    if vanishes_in == "fee-run":
        del gateway.holdings["QQQ"]

    account = _reconcile(db, gateway)
    assert account.status == "halted"
    assert account.halt_reason
    assert account.accounting_review_required is True
    assert _reconcile(db, gateway).status == "halted"

    _review(db)
    _assert_clear(_reconcile(db, gateway))


def test_late_fee_clears_again_after_an_earlier_difference_was_reviewed(db):
    gateway = _start(db, QQQ="3", IWM="1")
    del gateway.holdings["IWM"]
    assert _reconcile(db, gateway).status == "halted"
    _review(db)
    _own_order(db, 1, "SPY", "buy", "1", broker_order_id="order-1")
    gateway.fill("SPY", "buy", "1", commission=None)
    gateway.cash -= Decimal("0.50")
    assert _reconcile(db, gateway).status == "halted"
    _late_fee(gateway)
    _assert_clear(_reconcile(db, gateway))
