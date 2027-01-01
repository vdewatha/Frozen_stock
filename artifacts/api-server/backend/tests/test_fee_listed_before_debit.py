"""A fee the broker has listed but not yet charged holds the account instead of halting it.

On 2026-12-30 at 02:55 ET Alpaca listed two cents of fees for the previous day's
sale while cash still read $3,428.76.  The replay said $3,428.74, and the
account halted, as it had on almost every night after a sale since 2026-11-14.
"""
from datetime import timedelta
from decimal import Decimal

import pytest

from app.core.config import settings
from app.models import StockPaperRecoveryState
from app.models.stock_paper import StockPaperAccount, StockPaperLedgerEvent
from app.services import paper_fee_debit
from app.services.accounting_reconstruction import reconciliation_check
from app.services.alpaca_paper_cost_contract import execution_policy_status
from app.services.stock_paper_ledger import reconcile_stock_paper_account, stock_paper_status
from app.services.stock_recovery import classify_recovery_halt
from tests.test_alpaca_activity_ledger import cash_event, initialize, ledger, report, set_position  # noqa: F401
from tests.test_cent_rounding_residual import fractional_fill_posted


def fee(identifier="fee-1", amount="-0.01", **changes):
    return cash_event(id=identifier, activity_type="FEE", date="2026-12-29", net_amount=amount,
                      description="TAF fee for proceed of 1 shares", **changes)


def fee_events(db):
    return [row.status for row in db.query(StockPaperLedgerEvent).filter_by(event_type=paper_fee_debit.EVENT)
            .order_by(StockPaperLedgerEvent.id)]


def test_two_cents_of_listed_fees_hold_until_they_are_charged(ledger):
    db, broker = ledger
    initialize(db, broker)
    broker.rows += [fee("fee-1"), fee("fee-2")]
    for _ in range(3):  # reconciled every minute, one event for the wait
        result = reconcile_stock_paper_account(db, broker)
        assert result["status"] == "reconciled" and not result["account"]["unexplained_residual"]
        assert result["account"]["halt_reason"] is None and not result["account"]["accounting_verified"]
    held = report(db)
    assert held["status"] == "matched" and Decimal(held["fees_awaiting_debit"]["total"]) == Decimal("0.02")
    assert Decimal(held["unrounded_cash_residual"]) == Decimal("0.02")
    assert held["all_in_costs"] == "unknown" and held["launch_authorized"] is False
    assert fee_events(db) == ["pending"]
    assert db.get(StockPaperRecoveryState, 1) is None  # created only when something asks for a review
    assert execution_policy_status(provider="alpaca_paper", activity_contract="alpaca-activities-v2", account_status="reconciled",
                                   reconciliation_required=False, unexplained_residual=False, reconciliation_payload=held,
                                   venue_activation_authorized=True)["reconciliation_matched"]
    check = reconciliation_check(db)
    assert check["difference"] == "0.02" and check["fees_awaiting_debit"] == "0.02" and check["unexplained"] == "0"
    assert [row["awaiting_debit"] for row in check["recent_fees"]] == [True, True]

    broker.cash = "999.98"
    assert reconcile_stock_paper_account(db, broker)["status"] == "reconciled"
    assert "fees_awaiting_debit" not in report(db) and report(db)["cash_residual"] == "0.00"
    assert fee_events(db) == ["pending", "settled"]


def test_the_observed_figure_accepts_what_reconciliation_explained(ledger):
    """It was withheld as "Cash or inventory does not match" from the first part-share buy on."""
    db, broker = ledger
    initialize(db, broker)
    observed = lambda: stock_paper_status(db)["observed_performance"]  # noqa: E731
    fractional_fill_posted(broker)
    reconcile_stock_paper_account(db, broker)
    assert observed()["status"] == "provisional" and Decimal(observed()["net_change"]) == 0
    broker.rows += [fee("fee-1")]                               # listed beside it, not charged yet
    reconcile_stock_paper_account(db, broker)
    assert observed()["status"] == "provisional" and observed()["reported_fee_expense"] == "0.01"
    # The explanation covers that difference only, and not a cent more.
    event = db.query(StockPaperLedgerEvent).filter_by(event_type="activity_reconciliation").order_by(
        StockPaperLedgerEvent.id.desc()).first()
    for changed in ({"unrounded_cash_residual": "0.0232"}, {"status": "mismatch"}):
        original, event.payload = event.payload, {**event.payload, **changed}
        db.flush()
        assert observed()["reason"] == "Cash or inventory does not match the observed baseline", changed
        event.payload = original
    db.flush()
    assert observed()["status"] == "provisional"


def test_the_fees_may_be_charged_one_at_a_time(ledger):
    db, broker = ledger
    initialize(db, broker)
    broker.rows += [fee("fee-1", "-0.01"), fee("fee-2", "-0.02")]
    reconcile_stock_paper_account(db, broker)
    broker.cash = "999.99"
    assert reconcile_stock_paper_account(db, broker)["status"] == "reconciled"
    assert [row["activity_id"] for row in report(db)["fees_awaiting_debit"]["fees"]] == ["fee-2"]


def test_the_wait_is_found_beside_cent_rounding(ledger):
    """The account of 2026-12-30: a raw gap of $0.0032 rounding plus a listed fee."""
    db, broker = ledger
    initialize(db, broker)
    fractional_fill_posted(broker)
    assert reconcile_stock_paper_account(db, broker)["status"] == "reconciled"
    broker.rows.append(fee("fee-1", "-0.02"))
    assert reconcile_stock_paper_account(db, broker)["status"] == "reconciled"
    held = report(db)
    assert Decimal(held["unrounded_cash_residual"]) == Decimal("0.0232")
    assert Decimal(held["cash_rounding_adjustment"]) == Decimal("0.0032")
    check = reconciliation_check(db)
    assert (check["rounding"], check["fees_awaiting_debit"], check["unexplained"]) == ("0.0032", "0.02", "0")


@pytest.mark.parametrize("cash,rows", [
    ("999.99", []),                                  # cash moved, nothing listed
    ("1000.01", [("fee-1", "-0.02")]),               # one cent more than the fee
    ("999.97", [("fee-1", "-0.02")]),                # one cent less
    ("1000", [("fee-1", "-1.01")]),                  # over the cap
    ("1000", [("fee-1", "0.02")]),                   # a credit is not a charge
])
def test_anything_else_still_halts(ledger, cash, rows):
    db, broker = ledger
    initialize(db, broker)
    broker.cash = cash
    broker.rows += [fee(*row) for row in rows]
    result = reconcile_stock_paper_account(db, broker)
    assert result["status"] == "halted" and result["account"]["unexplained_residual"]
    assert fee_events(db) == []


def test_shares_off_and_other_cash_records_still_halt(ledger):
    db, broker = ledger
    initialize(db, broker)
    broker.rows.append(fee())
    set_position(broker, "1")
    assert reconcile_stock_paper_account(db, broker)["status"] == "halted"


def test_only_fee_records_are_waited_for(ledger):
    db, broker = ledger
    initialize(db, broker)
    broker.rows.append(cash_event(id="withdrawal", activity_type="CSW", net_amount="-0.02"))
    assert reconcile_stock_paper_account(db, broker)["status"] == "halted"


def test_the_wait_ends_after_a_day(ledger, monkeypatch):
    db, broker = ledger
    initialize(db, broker)
    broker.rows.append(fee())
    assert reconcile_stock_paper_account(db, broker)["status"] == "reconciled"
    monkeypatch.setattr(paper_fee_debit, "MAX_WAIT", timedelta(seconds=-1))
    assert reconcile_stock_paper_account(db, broker)["status"] == "halted"
    broker.cash = "999.99"  # charged at last: an exact replay ends the halt, as before
    assert reconcile_stock_paper_account(db, broker)["status"] == "reconciled"
    assert fee_events(db) == ["pending", "settled"]


def test_a_listed_fee_never_clears_a_halt_that_is_already_there(ledger):
    db, broker = ledger
    initialize(db, broker)
    broker.cash = "1000.02"
    assert reconcile_stock_paper_account(db, broker)["status"] == "halted"
    broker.cash = "1000"
    broker.rows.append(fee())
    assert reconcile_stock_paper_account(db, broker)["status"] == "halted"
    assert db.query(StockPaperAccount).one().unexplained_residual
    # The recovery reading names that halt although recovery itself is not paused.
    current = classify_recovery_halt(db)
    assert current["halted"] is False and "the account itself is halted" in current["reason"]
    check = reconciliation_check(db)
    assert check["account_status"] == "halted" and check["unexplained"] == "0.01"


def test_the_briefing_says_what_is_true_now_not_only_when_it_was_written(ledger):
    from app.services.research_lab import briefing_view

    db, broker = ledger
    assert briefing_view(db)["readiness_now"]["value"] == "No account"
    initialize(db, broker)
    reconcile_stock_paper_account(db, broker)
    assert briefing_view(db)["readiness_now"]["tradable"] is True
    broker.cash = "999"
    reconcile_stock_paper_account(db, broker)
    now = briefing_view(db)["readiness_now"]
    assert now["value"] == "Halted" and now["tradable"] is False and "does not reconcile" in now["reason"]


def test_the_switch_restores_the_halt(ledger, monkeypatch):
    db, broker = ledger
    initialize(db, broker)
    monkeypatch.setattr(settings, "alpaca_paper_fee_debit_hold", False)
    broker.rows.append(fee())
    assert reconcile_stock_paper_account(db, broker)["status"] == "halted"
