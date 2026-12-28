"""Live cash is explained by the reported activities, in the shape Alpaca documents.

A FILL has no commission field; fees arrive later as separate FEE activities.
https://docs.alpaca.markets/reference/getaccountactivitiesbyactivitytype-1
"""
from decimal import Decimal

import pytest

from app.models import LiveBrokerFill, LiveBrokerLedgerEvent
from app.services.live_broker import live_broker_status
from tests.test_live_reconcile_unflushed_reads import (  # noqa: F401 - fixture
    PRICE, FakeGateway, _account, _assert_clear, _assert_halted, _own_order, _reconcile, _review, _start, db,
)

CASH = "Live broker cash"


def _documented_fill(db, gateway, side="buy", quantity="1", *, symbol="SPY") -> dict:
    """An own fill with exactly the documented fields, and cash of quantity times price."""
    number = len(gateway.activity_rows) + 1
    _own_order(db, number, symbol, side, quantity, broker_order_id=f"order-{number}")
    gateway.fill(symbol, side, quantity, commission=None)
    row = gateway.activity_rows[-1]
    row.update({"id": f"20260915110100000::fill-{number}", "type": "fill", "cum_qty": quantity,
                "leaves_qty": "0", "order_status": "filled"})
    return row


def _cash_activity(gateway, kind: str, net_amount: str, *, cash: str | None = None, **fields) -> dict:
    """A documented non-trade activity; ``cash`` is what really moved."""
    number = len(gateway.activity_rows) + 1
    row = {"id": f"20260916000000000::cash-{number}", "activity_type": kind, "date": "2026-09-16",
           "created_at": "2026-09-16T04:10:00.123456Z", "net_amount": net_amount, "currency": "USD",
           "description": "", "status": "executed", **fields}
    gateway.activity_rows.append(row)
    gateway.cash += Decimal(net_amount if cash is None else cash)
    return row


def test_documented_fills_reconcile_and_so_does_the_later_fee(db):
    gateway = _start(db)
    _documented_fill(db, gateway, "buy", "2")
    _assert_clear(_reconcile(db, gateway))
    _documented_fill(db, gateway, "sell", "1")
    _assert_clear(_reconcile(db, gateway))
    _assert_clear(_reconcile(db, gateway))
    _cash_activity(gateway, "FEE", "-0.02", activity_sub_type="TAF")
    _cash_activity(gateway, "FEE", "-0.01", activity_sub_type="REG")
    _assert_clear(_reconcile(db, gateway))


def test_a_commission_that_was_not_reported_stays_visible(db):
    gateway = _start(db)
    _documented_fill(db, gateway)
    _reconcile(db, gateway)
    assert db.query(LiveBrokerFill).one().fee is None
    assert live_broker_status(db)["fills"][0]["fee"] is None
    event = db.query(LiveBrokerLedgerEvent).order_by(LiveBrokerLedgerEvent.id.desc()).first()
    assert event.payload["fills_without_commission"] == 1


@pytest.mark.parametrize("wrong", ["-0.01", "0.01", "-5000"])
def test_cash_a_fill_does_not_explain_halts(db, wrong):
    gateway = _start(db)
    _documented_fill(db, gateway)
    gateway.cash += Decimal(wrong)
    assert _reconcile(db, gateway).status == "halted"
    _review(db)
    _assert_clear(_reconcile(db, gateway))


@pytest.mark.parametrize("kind, net_amount", [
    ("DIV", "1.00"), ("FEE", "-0.02"), ("CSD", "250.00"), ("CSW", "-250.00"), ("JNLC", "-3.50"),
])
def test_cash_activities_are_checked_against_the_cash_change(db, kind, net_amount):
    gateway = _start(db)
    _cash_activity(gateway, kind, net_amount)
    _assert_clear(_reconcile(db, gateway))

    _cash_activity(gateway, kind, net_amount, cash="-5000")
    _assert_halted(_reconcile(db, gateway), CASH)


def test_cash_missing_beside_a_dividend_and_a_correct_fill_halts(db):
    gateway = _start(db)
    _documented_fill(db, gateway)
    _cash_activity(gateway, "DIV", "1.00", symbol="SPY", qty="1", per_share_amount="1.00")
    _assert_clear(_reconcile(db, gateway))
    _documented_fill(db, gateway)
    _cash_activity(gateway, "DIV", "1.00", cash="-4999")
    assert _reconcile(db, gateway).status == "halted"


def test_a_fee_that_moved_no_cash_halts(db):
    gateway = _start(db)
    _cash_activity(gateway, "FEE", "-0.02", cash="0")
    _assert_halted(_reconcile(db, gateway), CASH)


@pytest.mark.parametrize("net_amount", ["not a number", "NaN", ""])
def test_an_unreadable_amount_halts_once_and_can_be_reviewed(db, net_amount):
    gateway = _start(db)
    _cash_activity(gateway, "DIV", net_amount, cash="0")
    _assert_halted(_reconcile(db, gateway), "amount is unreadable")
    _review(db)
    _assert_clear(_reconcile(db, gateway))


def test_an_activity_without_an_amount_explains_no_cash(db):
    gateway = _start(db, SPY="2")
    row = _cash_activity(gateway, "SPIN", "0", symbol="SPY")
    del row["net_amount"]
    _assert_clear(_reconcile(db, gateway))
    row = _cash_activity(gateway, "SPIN", "0", cash="4", symbol="SPY")
    del row["net_amount"]
    _assert_halted(_reconcile(db, gateway), CASH)


def test_cash_with_more_decimals_than_the_column_does_not_halt(db):
    gateway = _start(db)
    gateway.cash = Decimal("10000.09751111286868")
    _reconcile(db, gateway)
    _review(db)
    _assert_clear(_reconcile(db, gateway))
    _documented_fill(db, gateway)
    db.expire_all()
    _assert_clear(_reconcile(db, gateway))


# --- a commission that is reported still works ------------------------------

@pytest.mark.parametrize("charged, status", [("0.50", "reconciled"), ("0", "halted"), ("0.40", "halted")])
def test_a_commission_reported_with_the_fill(db, charged, status):
    gateway = _start(db)
    fill = _documented_fill(db, gateway)
    fill["commission"] = "0.50"
    gateway.cash -= Decimal(charged)
    assert _reconcile(db, gateway).status == status


@pytest.mark.parametrize("charged, status", [("0.50", "reconciled"), ("0", "halted"), ("0.40", "halted")])
def test_a_commission_reported_and_charged_later(db, charged, status):
    # The fill itself reconciled without it, so the commission needs its own cash.
    gateway = _start(db)
    fill = _documented_fill(db, gateway)
    _assert_clear(_reconcile(db, gateway))
    fill["commission"] = "0.50"
    gateway.cash -= Decimal(charged)
    account = _reconcile(db, gateway)
    assert account.status == status
    if status == "halted":
        assert CASH in account.halt_reason
        assert _reconcile(db, gateway).status == "halted"


def test_one_late_commission_is_not_used_twice(db):
    # The first commission belongs to cash that is already missing. The same
    # amount goes missing again with the next fill.
    gateway = _start(db)
    first = _documented_fill(db, gateway)
    gateway.cash -= Decimal("0.50")
    assert _reconcile(db, gateway).status == "halted"
    first["commission"] = "0.50"
    _documented_fill(db, gateway)
    gateway.cash -= Decimal("0.50")
    assert _reconcile(db, gateway).status == "halted"
    assert _reconcile(db, gateway).status == "halted"


def test_a_commission_for_cash_that_was_reviewed_does_not_halt_again(db):
    gateway = _start(db)
    fill = _documented_fill(db, gateway)
    gateway.cash -= Decimal("0.50")
    assert _reconcile(db, gateway).status == "halted"
    _review(db)
    fill["commission"] = "0.50"
    _assert_clear(_reconcile(db, gateway))


def test_a_commission_that_differs_from_the_reviewed_cash_halts(db):
    gateway = _start(db)
    fill = _documented_fill(db, gateway)
    gateway.cash -= Decimal("0.50")
    _reconcile(db, gateway)
    _review(db)
    fill["commission"] = "0.75"
    assert _reconcile(db, gateway).status == "halted"
    _review(db)
    _assert_clear(_reconcile(db, gateway))
    assert _account(db).cash == 10000 - PRICE - Decimal("0.50")
