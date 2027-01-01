"""The edges of the restart grace: each of these could defer a real stall, or pause after a plain publish."""
from datetime import timedelta
from unittest.mock import patch

import pytest

from app.core.config import settings
from app.services import stock_restart_grace as grace_service
from app.services.alpaca_paper_cost_contract import execution_policy_status
from app.services.stock_restart_grace import (
    heartbeat_explained_by_restart,
    monitoring_check_explained_by_restart,
    open_restart_grace,
)
from tests.test_stock_restart_grace import BOOT, BOOT_ENV, db  # noqa: F401  the same book after a publish

NOW = BOOT + timedelta(minutes=1)


def _open(db, *, now=NOW, prior=BOOT - timedelta(minutes=4), boot="boot-under-test", anchor=BOOT):  # noqa: F811
    env = {**BOOT_ENV, "PAPER_BOOT_ID": boot, "PAPER_WORKERS_STARTED_AT": anchor.isoformat()}
    return open_restart_grace(db, now=now, recovery_status="resumable", prior_watchdog_heartbeat_at=prior,
                              source="test", environ=env)


def test_switched_off_means_no_grace(db):  # noqa: F811
    with patch.object(settings, "stock_restart_grace_enabled", False):
        assert _open(db) == {"active": False, "status": "inactive", "reason": "restart grace is disabled"}
    with patch.object(settings, "stock_restart_grace_seconds", 0):
        assert _open(db)["active"] is False
    assert _open(db)["active"] is True


def test_a_small_clock_difference_is_no_reason_to_refuse(db):  # noqa: F811
    skew = grace_service.CLOCK_SKEW - timedelta(seconds=1)
    assert _open(db, now=BOOT - skew)["active"] is True
    assert _open(db, boot="second", prior=BOOT + skew)["active"] is True


@pytest.mark.parametrize("change, why", [
    ({"now": BOOT - timedelta(minutes=5)}, "future-dated"),
    ({"prior": BOOT + timedelta(minutes=2), "now": BOOT + timedelta(minutes=3)}, "already postdates"),
])
def test_a_marker_or_heartbeat_from_the_future_gets_no_grace(db, change, why):  # noqa: F811
    window = _open(db, **change)
    assert window["active"] is False and why in window["reason"]


def test_publishes_longer_than_an_hour_ago_do_not_count_as_a_storm(db):  # noqa: F811
    limit = settings.stock_restart_grace_max_boots_per_hour
    for number in range(limit):
        start = BOOT - timedelta(minutes=90 + number)
        assert _open(db, boot=f"old-{number}", anchor=start, now=start + timedelta(minutes=1),
                     prior=start - timedelta(minutes=2))["active"] is True
    assert _open(db)["active"] is True


def test_refused_starts_do_not_count_as_a_storm(db):  # noqa: F811
    for number in range(settings.stock_restart_grace_max_boots_per_hour):
        assert _open(db, boot=f"refused-{number}", prior=None)["status"] == "denied"
    assert _open(db)["active"] is True


def test_a_window_that_ended_says_so(db):  # noqa: F811
    window = _open(db)
    event = db.get(grace_service.StockPaperRecoveryEvent, window["event_id"])
    later = grace_service._window_from_event(event, window["grace_until"])
    assert (later["active"], later["status"]) == (False, "expired")
    assert grace_service._window_from_event(event, NOW)["status"] == "opened"


def test_only_what_was_written_before_the_restart_is_excused():
    window = {"active": True, "anchor": BOOT}
    after = BOOT + grace_service.CLOCK_SKEW + timedelta(seconds=1)
    assert heartbeat_explained_by_restart(BOOT - timedelta(minutes=9), window) is True
    assert heartbeat_explained_by_restart(after, window) is False
    assert heartbeat_explained_by_restart(None, window) is False
    assert heartbeat_explained_by_restart(BOOT - timedelta(minutes=9), window | {"active": False}) is False


@pytest.mark.parametrize("check, excused", [
    ({"key": "health.worker_scheduler", "status": "breach", "details": {}}, True),
    ({"key": "health.worker_scheduler", "status": "breach", "details": {"recent_unresolved_failures": ["scan"]}}, False),
    ({"key": "health.worker_scheduler", "status": "clear", "details": {}}, False),
    ({"key": "data.freshness_provenance", "status": "breach", "details": {"failures": {}}}, False),
    ({"key": "data.freshness_provenance", "status": "breach", "details": {"failures": {"SPY": "x"}, "symbols": {}}}, False),
    ({"key": "health.reconciliation", "status": "breach", "details": {}}, False),  # there is no account
    ({"key": "risk.daily_drawdown", "status": "breach", "details": {}}, False),
])
def test_which_findings_a_restart_excuses(check, excused):
    window = {"active": True, "anchor": BOOT}
    assert monitoring_check_explained_by_restart(check, window, None) is excused


HEALTHY = {
    "provider": "alpaca_paper", "activity_contract": "alpaca-activities-v2", "account_status": "reconciled",
    "reconciliation_required": False, "unexplained_residual": False, "venue_activation_authorized": True,
    "reconciliation_payload": {"status": "matched", "cash_equation_matches": True, "inventory_equation_matches": True,
                               "cash_residual": "0"},
}


@pytest.mark.parametrize("change, reason", [
    ({}, None),
    ({"provider": "tradier_sandbox"}, "explicit Alpaca paper commission policy is disabled"),
    ({"activity_contract": "alpaca-activities-v1"}, "explicit Alpaca paper commission policy is disabled"),
    ({"account_status": "halted"}, "paper account reconciliation is not current"),
    ({"reconciliation_required": True}, "paper account reconciliation is not current"),
    ({"unexplained_residual": True}, "unexplained broker residual remains"),
    ({"reconciliation_payload": None}, "latest broker activity reconciliation is not an exact match"),
    ({"venue_activation_authorized": False}, "separate paper venue activation is missing"),
])
def test_a_refused_order_policy_names_its_reason(change, reason):
    """These words are all the owner sees when no order may be sent."""
    with patch.object(settings, "alpaca_paper_zero_commission_contract", True):
        status = execution_policy_status(**(HEALTHY | change))
    assert status["ready"] is (reason is None)
    assert status["blockers"] == ([reason] if reason else [])
