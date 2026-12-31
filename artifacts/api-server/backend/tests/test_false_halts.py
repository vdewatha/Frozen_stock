"""The false halts and unrepaired stops of the 30 December crisis scenarios.

An unfinished order or one failed read of the event stream is not a discrepancy, and a real cent still is.
"""
from datetime import datetime, timedelta, timezone

import pytest

from app.models.stock_paper import StockPaperBrokerActivity
from app.services.stock_paper_ledger import reconcile_stock_paper_account
from tests.test_alpaca_activity_ledger import cash_event, initialize, ledger, report  # noqa: F401

UTC = timezone.utc
LABELS = {"activity_source": "alpaca_activity_sse", "activity_event_id": "event", "net_amount": None}


def order(name, qty, filled, price, *, side="buy", status=None, minutes_ago=3, **changes):
    at = (datetime.now(UTC) - timedelta(minutes=minutes_ago)).isoformat()
    status = status or ("filled" if qty == filled else "partially_filled")
    # Alpaca leaves filled_at empty until the order is complete.
    return {"id": name, "client_order_id": f"client-{name}", "symbol": "SPY", "side": side, "qty": qty,
            "filled_qty": filled, "filled_avg_price": price, "filled_at": at if status == "filled" else None,
            "updated_at": at, "created_at": at, "status": status, "type": "market", "time_in_force": "day", **changes}


def fill(name, number, qty, price, side="buy"):
    return {"id": f"{name}-{number}", "activity_type": "FILL", "order_id": name, "symbol": "SPY", "side": side,
            "qty": qty, "price": price, "transaction_time": datetime.now(UTC).isoformat()}


def holding(broker, qty, cash):
    broker.cash = cash
    broker.position_rows = [{"symbol": "SPY", "qty": qty, "avg_entry_price": "100", "current_price": "100",
                             "market_value": str(float(qty) * 100)}]


@pytest.fixture
def fractional(ledger):  # noqa: F811
    """An account that holds 0.3333 shares: its cash is off by a fraction of a cent, which is explained."""
    db, broker = ledger
    initialize(db, broker)
    _own(db, broker, order("old", "0.3333", "0.3333", "100.01"))  # 33.333333 is charged as 33.33
    broker.rows.append(fill("old", 1, "0.3333", "100.01"))
    holding(broker, "0.3333", "966.67")
    assert reconcile_stock_paper_account(db, broker)["status"] == "reconciled"
    return db, broker


def _own(db, broker, row):
    """An order the app sent itself: an unknown open order at the broker rightly halts."""
    from app.models.stock_paper import StockPaperAccount, StockPaperOrder
    from decimal import Decimal

    db.add(StockPaperOrder(account_id=db.query(StockPaperAccount).one().id, client_order_id=row["client_order_id"],
                           symbol=row["symbol"], side=row["side"], quantity=Decimal(row["qty"]), order_type=row["type"],
                           time_in_force=row["time_in_force"], reserved_cash=Decimal("0"), status="new",
                           source="scheduled_paper_signal", broker_order_id=row["id"]))
    db.commit()
    broker.order_rows.append(row)


# ------------------------------------------------- 1. unfinished orders

@pytest.mark.parametrize("cash", ["766.67", "766.674", "766.666667"])  # rounded, not yet rounded, or partly
def test_a_part_filled_order_does_not_halt_an_account_with_a_fractional_share(fractional, cash):
    db, broker = fractional
    _own(db, broker, order("new", "5", "2", "100"))
    broker.rows.append(fill("new", 1, "2", "100"))
    holding(broker, "2.3333", cash)
    assert reconcile_stock_paper_account(db, broker)["status"] == "reconciled"
    assert report(db)["cash_precision_diagnostic"]["unfinished_orders"] == ["new"]
    # It completes: the ordinary rule applies again.
    broker.order_rows[-1] = order("new", "5", "5", "100")
    broker.rows.append(fill("new", 2, "3", "100"))
    holding(broker, "5.3333", "466.67")
    assert reconcile_stock_paper_account(db, broker)["status"] == "reconciled"
    assert "unfinished_orders" not in report(db)["cash_precision_diagnostic"]


@pytest.mark.parametrize("cash", ["766.66", "766.68", "766.65"])
def test_an_unfinished_order_never_hides_a_missing_cent(fractional, cash):
    db, broker = fractional
    _own(db, broker, order("new", "5", "2", "100"))
    broker.rows.append(fill("new", 1, "2", "100"))
    holding(broker, "2.3333", cash)
    assert reconcile_stock_paper_account(db, broker)["status"] == "halted"


def test_rounding_that_only_an_unfinished_order_could_explain_does_not_clear_a_halt(fractional):
    db, broker = fractional
    holding(broker, "0.3333", "966.674")  # unexplained: nothing is open
    assert reconcile_stock_paper_account(db, broker)["status"] == "halted"
    _own(db, broker, order("new", "5", "2", "100"))
    broker.rows.append(fill("new", 1, "2", "100"))
    holding(broker, "2.3333", "766.674")
    assert reconcile_stock_paper_account(db, broker)["status"] == "halted"
    holding(broker, "2.3333", "766.67")  # now every order's own rounding explains it
    assert reconcile_stock_paper_account(db, broker)["status"] == "reconciled"


@pytest.mark.parametrize("filled, posted", [("2", None), ("5", None), ("5", "2"), ("3", "1")])
def test_fills_that_post_late_are_held_with_a_fractional_share(fractional, filled, posted):
    db, broker = fractional
    _own(db, broker, order("new", "5", filled, "100.03"))
    if posted:
        broker.rows.append(fill("new", 1, posted, "100.01"))
    holding(broker, f"{int(filled)}.3333", str(round(966.67 - int(filled) * 100.03, 2)))
    assert reconcile_stock_paper_account(db, broker)["status"] == "reconciled"
    assert report(db)["late_activity"]["pending_fills"][0]["order_id"] == "new"


def test_late_fills_still_halt_after_the_grace_or_with_a_cent_missing(fractional):
    db, broker = fractional
    _own(db, broker, order("new", "5", "2", "100"))
    holding(broker, "2.3333", "766.66")
    assert reconcile_stock_paper_account(db, broker)["status"] == "halted"


def test_late_fills_past_the_grace_halt(fractional):
    db, broker = fractional
    _own(db, broker, order("new", "5", "2", "100", minutes_ago=180))
    holding(broker, "2.3333", "766.67")
    assert reconcile_stock_paper_account(db, broker)["status"] == "halted"


def test_a_fee_not_yet_charged_is_held_while_an_order_is_unfinished(fractional):
    db, broker = fractional
    _own(db, broker, order("new", "5", "2", "100"))
    broker.rows += [fill("new", 1, "2", "100"),
                    {"id": "fee", "activity_type": "FEE", "date": "2026-12-30", "net_amount": "-0.02"}]
    holding(broker, "2.3333", "766.67")
    assert reconcile_stock_paper_account(db, broker)["status"] == "reconciled"
    assert report(db)["fees_awaiting_debit"]["total"] == "0.02"


# ------------------------------------------------- 3. the event stream

def _labelled(row, net_amount):
    return {**row, **LABELS, "activity_event_id": f"event-{row['id']}", "net_amount": net_amount}


@pytest.mark.parametrize("commission", [None, "0.01"])
def test_a_failed_read_of_the_event_stream_changes_nothing(ledger, commission):  # noqa: F811
    db, broker = ledger
    initialize(db, broker)
    _own(db, broker, order("one", "2", "2", "100"))
    plain = [fill("one", 1, "2", "100"), {"id": "fee", "activity_type": "FEE", "date": "2026-12-30", "net_amount": "-0.02"}]
    if commission:
        plain = plain[:1]
    labelled = [_labelled(plain[0], "-200") | ({"commission": commission} if commission else {})]
    labelled += [_labelled(row, "-0.02") for row in plain[1:]]
    holding(broker, "2", "799.99" if commission else "799.98")
    for rows in (labelled, plain, labelled, plain):
        broker.rows = [cash_event(), *(dict(row) for row in rows)]
        assert reconcile_stock_paper_account(db, broker)["status"] == "reconciled"
        stored = {row.broker_activity_id: row.raw_payload for row in db.query(StockPaperBrokerActivity)}
        assert stored == {row["id"]: row for row in [cash_event(), *labelled]}


def test_a_fee_first_seen_while_the_stream_was_down_takes_its_labels_later(ledger):  # noqa: F811
    db, broker = ledger
    initialize(db, broker)
    fee = {"id": "fee", "activity_type": "FEE", "date": "2026-12-30", "net_amount": "-0.02"}
    broker.cash = "999.98"
    for row in (fee, _labelled(fee, "-0.020"), fee):
        broker.rows = [cash_event(), dict(row)]
        assert reconcile_stock_paper_account(db, broker)["status"] == "reconciled"


@pytest.mark.parametrize("change", [{"price": "101"}, {"qty": "3"}, {"side": "sell"}, {"order_id": "two"}])
def test_changed_evidence_still_halts_when_the_stream_is_down(ledger, change):  # noqa: F811
    db, broker = ledger
    initialize(db, broker)
    _own(db, broker, order("one", "2", "2", "100"))
    holding(broker, "2", "800")
    row = fill("one", 1, "2", "100")
    broker.rows = [cash_event(), _labelled(row, "-200")]
    assert reconcile_stock_paper_account(db, broker)["status"] == "reconciled"
    broker.rows = [cash_event(), row | change]
    assert reconcile_stock_paper_account(db, broker)["status"] == "halted"


def test_a_changed_fee_still_halts_with_or_without_the_stream(ledger):  # noqa: F811
    db, broker = ledger
    initialize(db, broker)
    fee = {"id": "fee", "activity_type": "FEE", "date": "2026-12-30", "net_amount": "-0.02"}
    broker.cash, broker.rows = "999.98", [cash_event(), _labelled(fee, "-0.02")]
    assert reconcile_stock_paper_account(db, broker)["status"] == "reconciled"
    broker.cash, broker.rows = "999.97", [cash_event(), fee | {"net_amount": "-0.03"}]
    assert reconcile_stock_paper_account(db, broker)["status"] == "halted"
    broker.rows = [cash_event(), _labelled(fee, "-0.03")]
    assert reconcile_stock_paper_account(db, broker)["status"] == "halted"
