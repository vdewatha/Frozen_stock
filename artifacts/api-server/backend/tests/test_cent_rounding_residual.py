"""A fractional-share fill's cent rounding reconciles instead of halting the account.

On 2026-11-10 the slow book's first tranche filled 6.1512 VOO and 167.957 SGOV.
Alpaca settled each order's cash to the cent while the ledger replayed the
fills at full precision, so the exact policy saw a $0.00084 residual and
halted the account as "unexplained", operator-only, for the rest of the session.
"""
from decimal import Decimal

import pytest

from app.core.config import settings
from app.models import StockPaperRecoveryEvent, StockPaperRecoveryState
from app.models.stock_paper import StockPaperAccount, StockPaperLedgerEvent
from app.services.paper_cash_policy import EXACT
from app.services.stock_paper_ledger import reconcile_stock_paper_account
from app.services.stock_recovery import classify_recovery_halt
from tests.test_alpaca_activity_ledger import fill_event, initialize, ledger, report, set_position  # noqa: F401

QTY, PRICE = Decimal("0.1512"), Decimal("686")   # the VOO remainder fill
GROSS = QTY * PRICE                              # 103.7232, settled as 103.72


def fractional_fill_posted(broker):
    """Alpaca view after the fill: cash to the cent, position at full precision."""
    broker.cash = str(Decimal("1000") - GROSS.quantize(Decimal("0.01")))  # 896.28
    set_position(broker, qty=str(QTY))
    broker.rows.append(fill_event(qty=str(QTY), price=str(PRICE)))
    broker.order_rows = [{"id": "order", "client_order_id": "tw-order", "symbol": "SPY", "side": "buy",
                          "qty": str(QTY), "filled_qty": str(QTY), "filled_avg_price": str(PRICE),
                          "status": "filled", "type": "limit", "time_in_force": "day"}]


def test_fractional_fill_reconciles_under_the_exact_policy(ledger):
    db, broker = ledger
    initialize(db, broker)
    fractional_fill_posted(broker)
    result = reconcile_stock_paper_account(db, broker)
    assert result["status"] == "reconciled"
    assert not result["account"]["unexplained_residual"]
    assert not result["account"]["accounting_verified"] and not result["costs_known"]
    paid = report(db)
    assert paid["status"] == "matched" and paid["cash_rounding_explained"] is True
    assert paid["cash_policy"] == EXACT
    assert Decimal(paid["unrounded_cash_residual"]) == Decimal("0.0032")
    assert Decimal(paid["cash_rounding_adjustment"]) == Decimal("0.0032")
    assert paid["launch_authorized"] is False and paid["all_in_costs"] == "unknown"
    assert db.query(StockPaperAccount).one().cash_policy == EXACT
    # Reconciling again is a plain matched replay, no new residual.
    assert reconcile_stock_paper_account(db, broker)["status"] == "reconciled"


def test_a_real_cent_still_halts(ledger):
    db, broker = ledger
    initialize(db, broker)
    fractional_fill_posted(broker)
    broker.cash = "896.27"  # one cent the rounding does not explain
    result = reconcile_stock_paper_account(db, broker)
    assert result["status"] == "halted" and result["account"]["unexplained_residual"]


def test_switch_off_restores_the_halt(ledger, monkeypatch):
    db, broker = ledger
    initialize(db, broker)
    fractional_fill_posted(broker)
    monkeypatch.setattr(settings, "alpaca_paper_cent_rounding_explained", False)
    result = reconcile_stock_paper_account(db, broker)
    assert result["status"] == "halted" and result["account"]["unexplained_residual"]


def test_explained_rounding_clears_an_existing_residual_halt(ledger):
    """The deployed account on 2026-11-10 13:02 ET: halted on the residual, paused by the monitor."""
    db, broker = ledger
    initialize(db, broker)
    broker.cash = "999"  # unexplained at first
    assert reconcile_stock_paper_account(db, broker)["status"] == "halted"
    state = db.get(StockPaperRecoveryState, 1)
    assert state.accounting_review_required
    state.status = "cooldown"
    db.add(StockPaperRecoveryEvent(
        action="pause", status="paused", actor="stock_monitor", reason="monitor breach", event_sha256="b" * 64,
        payload={"monitor_breach_keys": ["health.broker", "health.reconciliation"],
                 "prior_status": "armed", "prior_kill_switch": False},
    ))
    db.commit()
    assert not classify_recovery_halt(db)["explained"]
    fractional_fill_posted(broker)  # the only remaining gap is the cent rounding
    result = reconcile_stock_paper_account(db, broker)
    assert result["status"] == "reconciled"
    account = db.query(StockPaperAccount).one()
    assert not account.unexplained_residual and account.halt_reason is None
    db.refresh(state)
    assert not state.accounting_review_required
    assert "cent rounding" in state.accounting_review_reason
    payload = db.query(StockPaperLedgerEvent).filter_by(event_type="accounting_residual_reclassified").one().payload
    assert payload["accounting_review_cleared"] is True
    assert Decimal(payload["cash_rounding_adjustment"]) == Decimal("0.0032")
    classified = classify_recovery_halt(db)
    assert classified["explained"] and classified["class"] == "transient_broker"


# --- an order whose cents can be rounded two ways ---
def ordered(broker, identifier, fills, settled, symbol="SPY"):
    """A finished buy of ``fills`` [(qty, price)], for which the broker took ``settled`` out of cash."""
    quantity = sum(Decimal(qty) for qty, _ in fills)
    gross = sum(Decimal(qty) * Decimal(price) for qty, price in fills)
    broker.order_rows = [*getattr(broker, "order_rows", []), {
        "id": identifier, "client_order_id": f"tw-{identifier}", "symbol": symbol, "side": "buy", "qty": str(quantity),
        "filled_qty": str(quantity), "filled_avg_price": str(gross / quantity), "status": "filled", "type": "limit",
        "time_in_force": "day"}]
    broker.rows += [fill_event(id=f"{identifier}-{n}", order_id=identifier, symbol=symbol, qty=qty, price=price)
                    for n, (qty, price) in enumerate(fills)]
    broker.cash = str(Decimal(broker.cash) - Decimal(settled))
    set_position(broker, qty=str(sum(Decimal(row["qty"]) for row in broker.rows if row.get("symbol") == symbol)))


HALF_CENT = [("1", "656.335")]                          # settled as 656.33 or 656.34
TWO_PIECES = [("1.203", "101.37"), ("2.303", "101.37")]  # 355.41 fill by fill, 355.40 as one order
CASES = [(HALF_CENT, "656.33"), (HALF_CENT, "656.34"), (TWO_PIECES, "355.40"), (TWO_PIECES, "355.41")]


@pytest.mark.parametrize("fills, settled", CASES)
def test_an_order_that_can_be_rounded_two_ways_does_not_halt_the_account_for_good(ledger, fills, settled):
    db, broker = ledger
    initialize(db, broker)
    ordered(broker, "odd", fills, settled)
    for _ in range(3):
        assert reconcile_stock_paper_account(db, broker)["status"] == "reconciled"
    paid = report(db)
    gross = sum(Decimal(qty) * Decimal(price) for qty, price in fills)
    assert Decimal(paid["cash_precision_diagnostic"]["ambiguous_rounding"]["odd"]) == gross - Decimal(settled)
    ordered(broker, "later", [("0.1512", "686")], "103.72")  # an ordinary order afterwards is explained as before
    assert reconcile_stock_paper_account(db, broker)["status"] == "reconciled"


@pytest.mark.parametrize("fills, settled", [(HALF_CENT, "656.32"), (HALF_CENT, "656.35"), (HALF_CENT, "656.335"),
                                            (TWO_PIECES, "355.39"), (TWO_PIECES, "355.42"), (TWO_PIECES, "355.405")])
def test_cash_that_is_none_of_the_possible_roundings_still_halts(ledger, fills, settled):
    db, broker = ledger
    initialize(db, broker)
    if settled == "656.335":
        fills = [*fills, ("0.1", "100.01")]  # so that the exact amount is not a plain match
    ordered(broker, "odd", fills, settled)
    result = reconcile_stock_paper_account(db, broker)
    assert result["status"] == "halted" and result["account"]["unexplained_residual"]


def test_a_listed_fee_is_still_held_beside_such_an_order(ledger):
    from tests.test_fee_listed_before_debit import fee

    db, broker = ledger
    initialize(db, broker)
    ordered(broker, "odd", HALF_CENT, "656.34")
    assert reconcile_stock_paper_account(db, broker)["status"] == "reconciled"
    broker.rows.append(fee("fee-1", "-0.03"))
    for _ in range(2):
        assert reconcile_stock_paper_account(db, broker)["status"] == "reconciled"
    assert Decimal(report(db)["fees_awaiting_debit"]["total"]) == Decimal("0.03")
    broker.cash = str(Decimal(broker.cash) - Decimal("0.03"))
    assert reconcile_stock_paper_account(db, broker)["status"] == "reconciled"
    assert "fees_awaiting_debit" not in report(db)


@pytest.mark.parametrize("count, status", [(40, "reconciled"), (41, "halted")])
def test_forty_new_orders_of_this_kind_at_once_are_explained_and_no_more(ledger, monkeypatch, count, status):
    """With five as the limit, selling a dozen holdings at once could halt the account for good."""
    db, broker = ledger
    broker.cash = "50000"
    account = broker.account
    monkeypatch.setattr(broker, "account", lambda: {**account(), "equity": "50000"})
    initialize(db, broker)
    for number in range(count):
        ordered(broker, f"odd-{number}", HALF_CENT if number % 2 else TWO_PIECES, ("656.34" if number % 3 else "656.33")
                if number % 2 else "355.40")
    assert reconcile_stock_paper_account(db, broker)["status"] == status
    broker.cash = str(Decimal(broker.cash) - Decimal("1"))
    assert reconcile_stock_paper_account(db, broker)["status"] == "halted"


def test_a_rounding_worked_out_beside_an_uncharged_fee_is_not_recorded_yet(ledger):
    """656.34 plus a cent not yet charged looks like 656.33. Once recorded, the charge halted the account for good."""
    from datetime import timedelta
    from unittest.mock import patch

    from app.services import paper_fee_debit
    from tests.test_fee_listed_before_debit import fee

    db, broker = ledger
    initialize(db, broker)
    ordered(broker, "odd", HALF_CENT, "656.34")
    broker.rows.append(fee("fee-1", "-0.01"))
    for _ in range(2):
        assert reconcile_stock_paper_account(db, broker)["status"] == "reconciled"
        assert "settled_roundings" not in report(db)
    broker.cash = str(Decimal(broker.cash) - Decimal("0.01"))
    assert reconcile_stock_paper_account(db, broker)["status"] == "reconciled"
    # Three hours after the listing it counts as charged, and the rounding is recorded.
    with patch.object(paper_fee_debit, "USUALLY_CHARGED_WITHIN", timedelta(0)):
        assert reconcile_stock_paper_account(db, broker)["status"] == "reconciled"
    assert report(db)["settled_roundings"] == {"odd": "-0.005"} and "fees_listed_lately" not in report(db)


def test_no_rounding_is_recorded_while_a_fee_is_still_waited_for(ledger):
    """A fee held for longer than usual: the order's rounding was recorded a cent wrong, and the charge halted the account for good."""
    from datetime import timedelta
    from unittest.mock import patch

    from app.services import paper_fee_debit
    from tests.test_fee_listed_before_debit import fee

    db, broker = ledger
    initialize(db, broker)
    broker.rows.append(fee("fee-1", "-0.01"))
    assert reconcile_stock_paper_account(db, broker)["status"] == "reconciled"
    assert report(db)["fees_awaiting_debit"]["total"] == "0.01"
    with patch.object(paper_fee_debit, "USUALLY_CHARGED_WITHIN", timedelta(0)):  # as if more than three hours passed
        ordered(broker, "odd", HALF_CENT, "656.34")
        for _ in range(2):
            assert reconcile_stock_paper_account(db, broker)["status"] == "reconciled"
        broker.cash = str(Decimal(broker.cash) - Decimal("0.01"))  # the fee is charged
        for _ in range(3):
            assert reconcile_stock_paper_account(db, broker)["status"] == "reconciled"
        assert "settled_roundings" not in report(db)
        with patch.object(paper_fee_debit, "MAX_WAIT", timedelta(0)):  # a day after the listing it is settled
            assert reconcile_stock_paper_account(db, broker)["status"] == "reconciled"
    assert report(db)["settled_roundings"] == {"odd": "-0.005"}
    last = db.query(StockPaperLedgerEvent).filter_by(event_type="fee_debit").order_by(StockPaperLedgerEvent.id.desc()).first()
    assert last.status == "settled"


def test_any_number_of_them_is_explained_one_after_the_other(ledger):
    db, broker = ledger
    broker.cash = "10000"
    initialize(db, broker)
    for number in range(8):
        ordered(broker, f"odd-{number}", HALF_CENT, "656.34" if number % 3 else "656.33")
        assert reconcile_stock_paper_account(db, broker)["status"] == "reconciled"
    assert len(report(db)["settled_roundings"]) == 8


@pytest.mark.parametrize("settled, lost", [("656.33", "-0.01"), ("656.34", "0.01")])
def test_a_cent_that_goes_missing_later_is_not_put_down_to_a_settled_order(ledger, settled, lost):
    """The other rounding of the same order is exactly one cent away, so it used to explain the loss."""
    db, broker = ledger
    initialize(db, broker)
    ordered(broker, "odd", HALF_CENT, settled)
    assert reconcile_stock_paper_account(db, broker)["status"] == "reconciled"
    right = broker.cash
    broker.cash = str(Decimal(right) + Decimal(lost))
    for _ in range(2):  # the record outlives a check that did not match
        assert reconcile_stock_paper_account(db, broker)["status"] == "halted"
    broker.cash = right
    assert reconcile_stock_paper_account(db, broker)["status"] == "reconciled"


def test_a_rounding_guessed_beside_an_open_order_is_not_recorded_yet(ledger):
    db, broker = ledger
    broker.cash = "2000"
    initialize(db, broker)
    ordered(broker, "odd", HALF_CENT, "656.33")
    ordered(broker, "open", [("0.1512", "686")], "103.72")
    broker.order_rows[-1] |= {"qty": "5", "status": "partially_filled"}
    reconcile_stock_paper_account(db, broker)  # (an open order this app did not send halts the account by itself)
    assert report(db)["status"] == "matched" and "settled_roundings" not in report(db)
    broker.order_rows[-1] |= {"status": "canceled"}
    reconcile_stock_paper_account(db, broker)
    assert report(db)["status"] == "matched" and report(db)["settled_roundings"] == {"odd": "0.005"}


def test_a_recorded_rounding_also_holds_while_a_fill_is_still_to_be_posted(ledger):
    """That explanation works the rounding out again, and it had forgotten the record."""
    from datetime import datetime, timezone

    for lost, status in (("0", "reconciled"), ("-0.01", "halted")):
        db, broker = ledger
        if lost == "0":
            broker.cash = "5000"
            initialize(db, broker)
            ordered(broker, "odd", HALF_CENT, "656.33")
            assert reconcile_stock_paper_account(db, broker)["status"] == "reconciled"
            ordered(broker, "late", [("2", "100")], "200")
            broker.order_rows[-1]["filled_at"] = datetime.now(timezone.utc).isoformat()
            broker.rows.pop()  # the order is filled, its activity is not listed yet
        broker.cash = str(Decimal(broker.cash) + Decimal(lost))
        assert reconcile_stock_paper_account(db, broker)["status"] == status
        assert report(db)["settled_roundings"] == {"odd": "0.005"}


def test_an_order_changed_at_alpaca_after_a_part_had_filled_does_not_halt_the_account_for_good(ledger):
    """Changing an open order there ends it as "replaced"; the part that filled is final and settled to the cent."""
    db, broker = ledger
    initialize(db, broker)
    ordered(broker, "changed", [("0.1512", "686")], "103.72")
    broker.order_rows[0] |= {"qty": "1", "status": "replaced"}
    for _ in range(3):
        assert reconcile_stock_paper_account(db, broker)["status"] == "reconciled"
    broker.cash = str(Decimal(broker.cash) - Decimal("0.01"))  # a cent its rounding does not explain
    assert reconcile_stock_paper_account(db, broker)["status"] == "halted"


def test_a_changed_order_that_reports_more_than_its_fills_still_halts(ledger):
    db, broker = ledger
    initialize(db, broker)
    ordered(broker, "changed", [("0.1512", "686")], "103.72")
    broker.order_rows[0] |= {"qty": "1", "filled_qty": "0.2", "status": "replaced"}
    assert reconcile_stock_paper_account(db, broker)["status"] == "halted"
