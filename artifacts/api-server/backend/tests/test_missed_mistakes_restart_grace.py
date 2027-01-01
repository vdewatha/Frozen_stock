"""What a restart excuses, to the second, and what it never does (1 January deliberate-mistake run)."""
from __future__ import annotations

from datetime import timedelta
from types import SimpleNamespace

import pytest

from app.core.config import settings
from app.models import StockPaperRecoveryEvent
from app.services import stock_restart_grace as grace_of
from app.services.stock_restart_grace import heartbeat_explained_by_restart, monitoring_check_explained_by_restart, open_restart_grace
from tests.test_stock_restart_grace import BOOT, BOOT_ENV, _check, _stale_feed, db  # noqa: F401  (fixture)

SECOND, SKEW = timedelta(seconds=1), grace_of.CLOCK_SKEW
GRACE = {"active": True, "anchor": BOOT}


def _open(db, now, *, env=BOOT_ENV, prior=BOOT - timedelta(minutes=4), status="armed"):  # noqa: F811
    return open_restart_grace(db, now=now, recovery_status=status, prior_watchdog_heartbeat_at=prior, source="test", environ=env)


# ------------------------------------------------------------------ may the excuse begin

@pytest.mark.parametrize("missing", ["PAPER_BOOT_ID", "PAPER_WORKERS_STARTED_AT"])
def test_half_a_boot_marker_is_none(db, missing):  # noqa: F811
    env = {key: value for key, value in BOOT_ENV.items() if key != missing}
    assert _open(db, BOOT + SECOND, env=env)["reason"] == "no supervised boot marker"


@pytest.mark.parametrize("setting,value", [("stock_restart_grace_enabled", False), ("stock_restart_grace_seconds", 0)])
def test_either_setting_switches_the_excuse_off(db, monkeypatch, setting, value):  # noqa: F811
    monkeypatch.setattr(settings, setting, value)
    assert _open(db, BOOT + SECOND)["reason"] == "restart grace is disabled"
    assert db.query(StockPaperRecoveryEvent).count() == 0


@pytest.mark.parametrize("prior,why", [
    (BOOT + SKEW, None), (BOOT + SKEW + SECOND, "postdates the worker start"),
    (BOOT - timedelta(seconds=settings.stock_restart_grace_max_downtime_seconds), None),
    (BOOT - timedelta(seconds=settings.stock_restart_grace_max_downtime_seconds + 1), "silent longer"), (None, "No watchdog heartbeat")])
def test_the_old_copy_must_have_been_alive_shortly_before(db, prior, why):  # noqa: F811
    window = _open(db, BOOT + SECOND, prior=prior)
    assert window["active"] is (why is None) and window["status"] == ("denied" if why else "opened")
    assert why is None or why in window["reason"]


@pytest.mark.parametrize("ahead,active", [(SKEW, True), (SKEW + SECOND, False)])
def test_a_start_time_in_the_future_is_allowed_one_minute(db, ahead, active):  # noqa: F811
    assert _open(db, BOOT - ahead)["active"] is active


# ------------------------------------------------------------------------ when it ends

def test_the_excuse_ends_on_the_second_and_says_so(db):  # noqa: F811
    end = BOOT + timedelta(seconds=settings.stock_restart_grace_seconds)
    assert _open(db, BOOT + SECOND)["active"] is True
    event = db.query(StockPaperRecoveryEvent).one()
    for now, active in ((BOOT - SKEW - SECOND, False), (BOOT - SKEW, True), (end - SECOND, True), (end, False)):
        window = grace_of._window_from_event(event, now)
        assert (window["active"], window["status"]) == (active, "opened" if active else "expired")
    assert _open(db, end)["reason"] == "restart grace window has elapsed"


# --------------------------------------------------------------------- what it excuses

@pytest.mark.parametrize("seen,excused", [
    (BOOT - timedelta(hours=1), True), (BOOT + SKEW, True), (BOOT + SKEW + SECOND, False), (None, False)])
def test_only_a_sign_of_life_from_before_the_start_is_excused(seen, excused):
    assert heartbeat_explained_by_restart(seen, GRACE) is excused
    assert heartbeat_explained_by_restart(seen, GRACE | {"active": False}) is False
    assert heartbeat_explained_by_restart(seen, {"active": True, "anchor": None}) is False


def _excused(check, account=None, **grace):
    return monitoring_check_explained_by_restart(check, GRACE | grace, account)


def test_a_late_price_is_excused_and_every_other_price_fault_is_not():
    assert _excused(_stale_feed()) is True
    assert _excused(_stale_feed(), active=False) is False
    assert _excused(_stale_feed() | {"status": "warning"}) is False
    assert _excused(_stale_feed("unavailable")) is False
    assert _excused(_check("data.freshness_provenance", "breach")) is False                                     # names no stock
    assert _excused(_check("data.freshness_provenance", "breach", details={"failures": {"SPY": "?"}})) is False  # says nothing about it
    two = _stale_feed()
    two["details"]["failures"]["QQQ"], two["details"]["symbols"]["QQQ"] = "x", {"failure_class": "configuration"}
    assert _excused(two) is False


@pytest.mark.parametrize("read_at,excused", [(BOOT, True), (BOOT + SKEW, True), (BOOT + SKEW + SECOND, False), (None, False)])
def test_proof_of_price_access_may_have_aged_during_the_restart_only(read_at, excused):
    assert _excused(_stale_feed("entitlement", read_at.isoformat() if read_at else None)) is excused


def _account(**more):
    return SimpleNamespace(**{"status": "reconciled", "reconciliation_required": False, "unexplained_residual": False,
                              "last_reconciled_at": BOOT + SKEW} | more)


@pytest.mark.parametrize("account,excused", [
    (_account(), True), (None, False), (_account(last_reconciled_at=BOOT + SKEW + SECOND), False), (_account(last_reconciled_at=None), False),
    (_account(status="halted"), False), (_account(reconciliation_required=True), False), (_account(unexplained_residual=True), False)])
def test_an_account_in_doubt_is_never_excused(account, excused):
    assert _excused(_check("health.reconciliation", "breach"), account) is excused


def test_a_failed_job_and_any_other_alarm_are_never_excused():
    assert _excused(_check("health.worker_scheduler", "breach")) is True
    assert _excused(_check("health.worker_scheduler", "breach", details={"recent_unresolved_failures": ["a job"]})) is False
    for key in ("risk.drawdown", "health.broker", "risk.concentration", "anything.new"):
        assert _excused(_check(key, "breach"), _account()) is False
