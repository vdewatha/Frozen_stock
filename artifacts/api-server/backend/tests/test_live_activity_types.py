"""Interest is checked by its amount; a stock split is settled by two people.

Codes: https://docs.alpaca.markets/reference/getaccountactivitiesbyactivitytype-1
"""
from decimal import Decimal

import pytest

from app.models import AuditLog, LiveBrokerLedgerEvent
from app.services.live_broker import (
    LiveBrokerError, _accounting_digest, live_broker_status, review_live_accounting_residual,
)
from tests.test_live_cash_activities import _cash_activity, _documented_fill
from tests.test_live_reconcile_unflushed_reads import (  # noqa: F401 - fixture
    _account, _assert_clear, _assert_halted, _reconcile, _start, db,
)

CASH_ONLY = ["INT", "INTNRA", "INTTW", "CGD", "CIL", "CSR", "DIVCGL", "DIVCGS", "DIVFEE", "DIVFT", "DIVROC",
             "DIVTW", "DIVTXEX", "DIVWH", "PTR", "WH"]


def _submit(db, second="second-admin"):
    return review_live_accounting_residual(
        db, actor="risk-operator", secondary_actor=second, reason="Checked against the broker statement",
        evidence_digest=_accounting_digest(db, _account(db)))


def _split(gateway, kind="SPLIT", symbol="SPY", **fields) -> str:
    row = _cash_activity(gateway, kind, "0", symbol=symbol, activity_sub_type="FSPLIT", qty="2", **fields)
    return row["id"]


def _offered(db) -> list[str]:
    return [row["activity_id"] for row in live_broker_status(db)["account"]["accounting_review_activities"]]


@pytest.mark.parametrize("kind", CASH_ONLY)
def test_a_cash_only_activity_reconciles_when_its_amount_matches(db, kind):
    gateway = _start(db)
    _cash_activity(gateway, kind, "0.37")
    _assert_clear(_reconcile(db, gateway))
    _assert_clear(_reconcile(db, gateway))
    _cash_activity(gateway, kind, "0.37", cash="0.36")
    _assert_halted(_reconcile(db, gateway), "Live broker cash does not reconcile")


def test_margin_interest_is_a_negative_amount(db):
    gateway = _start(db)
    _cash_activity(gateway, "INT", "-1.25", activity_sub_type="MGN")
    _assert_clear(_reconcile(db, gateway))


def test_a_cash_only_activity_explains_no_shares(db):
    gateway = _start(db, SPY="2")
    _cash_activity(gateway, "INT", "1.00")
    gateway.holdings["SPY"] = Decimal("3")
    _assert_halted(_reconcile(db, gateway), "position quantity does not reconcile for SPY")


@pytest.mark.parametrize("kind", ["SPLIT", "SSP"])
def test_a_reviewed_split_makes_the_new_quantity_the_baseline(db, kind):
    gateway = _start(db, SPY="2")
    split = _split(gateway, kind)
    gateway.holdings["SPY"] = Decimal("4")
    account = _reconcile(db, gateway)
    _assert_halted(account, f"Stock splits require a review: {split}")
    assert "position quantity does not reconcile for SPY" in account.halt_reason
    _assert_halted(_reconcile(db, gateway), split)
    assert _offered(db) == [split]

    _submit(db)

    for _ in range(3):
        _assert_clear(_reconcile(db, gateway))
    _documented_fill(db, gateway, "sell", "4")
    _assert_clear(_reconcile(db, gateway))


@pytest.mark.parametrize("second", [None, "risk-operator"])
def test_one_person_cannot_accept_a_split(db, second):
    gateway = _start(db, SPY="2")
    _split(gateway)
    _reconcile(db, gateway)
    with pytest.raises(LiveBrokerError, match="second, distinct approver"):
        _submit(db, second)
    db.rollback()
    assert _account(db).status == "halted"


def test_the_review_records_the_split(db):
    gateway = _start(db, SPY="2")
    split = _split(gateway)
    _reconcile(db, gateway)
    _submit(db)
    event = db.query(LiveBrokerLedgerEvent).filter_by(
        event_type="accounting_review").order_by(LiveBrokerLedgerEvent.id.desc()).first()
    audit = db.query(AuditLog).filter_by(action="accounting_review").order_by(AuditLog.id.desc()).first()
    for payload in (event.payload, audit.payload):
        assert payload["secondary_actor"] == "second-admin"
        [accepted] = payload["accepted_activities"]
        assert (accepted["activity_id"], accepted["activity_type"], accepted["symbol"], accepted["quantity"]) == (
            split, "SPLIT", "SPY", "2")
    assert _offered(db) == []


def test_a_review_accepts_only_the_split_it_covers(db):
    gateway = _start(db, SPY="2")
    _split(gateway)
    _reconcile(db, gateway)
    # At the broker already, but not reported by any run yet.
    later = _split(gateway)
    _submit(db)
    _assert_halted(_reconcile(db, gateway), later)
    assert _offered(db) == [later]


def test_a_quantity_that_changes_after_the_reviewed_split_halts(db):
    gateway = _start(db, SPY="2")
    _split(gateway)
    _reconcile(db, gateway)
    _submit(db)
    gateway.holdings["SPY"] = Decimal("4")
    _assert_halted(_reconcile(db, gateway), "position quantity does not reconcile for SPY")


def test_a_late_commission_does_not_settle_a_split(db):
    gateway = _start(db)
    fill = _documented_fill(db, gateway)
    gateway.cash -= Decimal("0.50")
    _split(gateway)
    _reconcile(db, gateway)
    fill["commission"] = "0.50"
    _assert_halted(_reconcile(db, gateway), "Stock splits require a review")


@pytest.mark.parametrize("kind", ["CORR", "MEM", "OPASN", "VOF", "NEWTYPE"])
def test_a_type_whose_effect_cannot_be_checked_still_halts_for_good(db, kind):
    gateway = _start(db)
    _cash_activity(gateway, kind, "1.00")
    for _ in range(2):
        _assert_halted(_reconcile(db, gateway), f"Unsupported live broker activities require manual review: {kind}")
        with pytest.raises(LiveBrokerError, match="cannot settle this halt"):
            _submit(db)
        db.rollback()
    assert _offered(db) == []
