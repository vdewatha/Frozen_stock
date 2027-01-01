"""Mistakes in the code behind the stop and resume buttons that no test noticed (1 January run).

Each test fails when one line of the recovery code is wrong in a way that
would resume when it should not, sell twice, or leave shares without a stop.
"""
from datetime import timedelta
from decimal import Decimal
from unittest.mock import patch

import pytest

from app.models import (
    AuditLog,
    Notification,
    RiskRule,
    StockMonitoringSnapshot,
    StockPaperRecoveryEvent,
    StockPaperRecoveryState,
)
from app.models.stock_paper import StockPaperAccount, StockPaperOrder
from app.services import stock_recovery as recovery
from app.services.safety_controls import disable_kill_switch, enable_kill_switch
from app.services.stock_paper_ledger import (
    StockPaperError,
    StockPaperUnavailable,
    reconcile_stock_paper_account,
)
from tests import test_unattended_paper as unattended
from tests.test_operator_stops_hold import (  # noqa: F401
    Outage,
    _age,
    _recovery,
    _switch,
    _system_pause,
    db,
)
from tests.test_stock_paper_ledger import FakeAlpaca

REAL_MONITORING_CHECK = recovery._fresh_monitoring_is_clear
REAL_POLICY_CHECK = recovery._paper_research_policy_ready


def _paused_and_checked(db):  # noqa: F811
    """A pause that is half an hour old and a clean broker check since: one press resumes."""
    _system_pause(db)
    _age(db)
    reconcile_stock_paper_account(db, FakeAlpaca())


def _resume(db, **press):  # noqa: F811
    return recovery.resume_stock_paper_after_revalidation(db, **{"actor": "operator", "reason": "checked", **press})


def _refused(db, match, **press):  # noqa: F811
    before = _recovery(db)
    with pytest.raises(StockPaperError, match=match):
        _resume(db, **press)
    db.rollback()
    assert _switch(db) is True, "a refused resume must leave the kill switch on"
    assert _recovery(db) == before != "resumable"
    assert db.query(StockPaperRecoveryEvent).filter_by(action="resume").count() == 0


def test_the_press_these_tests_start_from_does_resume(db):  # noqa: F811
    _paused_and_checked(db)
    _resume(db)
    account = db.query(StockPaperAccount).one()
    assert (_switch(db), _recovery(db), account.status, account.halt_reason, account.reconciliation_required) == (
        False, "resumable", "reconciled", None, False)
    switched = db.query(AuditLog).filter_by(action="set_kill_switch", status="disabled").one()
    assert switched.payload["source"] == "recovery_resume"  # so an earlier stop no longer counts as the last word


@pytest.mark.parametrize("press,match", [
    ({"actor": "  "}, "explicit actor"),
    ({"reason": " "}, "non-empty reason"),
    ({"actor": recovery.AUTOMATIC_RECOVERY_ACTOR}, "Authorized operator"),
])
def test_resume_needs_a_person_and_a_reason(db, press, match):  # noqa: F811
    _paused_and_checked(db)
    _refused(db, match, **press)


def test_resume_waits_for_an_unfinished_cancel(db):  # noqa: F811
    _paused_and_checked(db)
    db.get(StockPaperRecoveryState, 1).status = "paused"
    db.commit()
    _refused(db, "not waiting for revalidation")


def test_resume_waits_for_the_cooldown(db):  # noqa: F811
    _paused_and_checked(db)
    db.get(StockPaperRecoveryState, 1).cooldown_until = recovery._now() + timedelta(minutes=5)
    db.commit()
    with pytest.raises(StockPaperError):
        _resume(db)
    db.rollback()
    assert _switch(db) is True


@pytest.mark.parametrize("change", [
    {"reconciliation_required": True},
    {"status": "halted", "last_reconciled_at": None},
])
def test_resume_needs_a_broker_check_after_the_pause(db, change):  # noqa: F811
    _paused_and_checked(db)
    account = db.query(StockPaperAccount).one()
    for name, value in change.items():
        setattr(account, name, value)
    db.commit()
    _refused(db, "successful broker reconciliation")


def _snapshot(db, age=timedelta(0), **extra):  # noqa: F811
    db.add(StockMonitoringSnapshot(monitor_key="stock_continuous_monitor", generated_at=recovery._now() - age,
                                   actions=[], source="t", **{"status": "clear", "checks": [], **extra}))
    db.commit()


@pytest.mark.parametrize("snapshot,why", [
    (None, "No monitoring evidence"),
    ({"age": recovery.HEARTBEAT_TIMEOUT + timedelta(minutes=1)}, "stale"),
    ({"age": timedelta(hours=1)}, "before the current recovery pause"),
    ({"status": "unknown"}, "Monitoring status is unknown"),
    ({"status": "breach", "checks": [{"key": "resources.memory", "status": "breach", "action_scope": "none"}]}, "resources.memory=breach"),
    ({"status": "warning", "checks": [{"key": "resources.memory", "status": "warning", "action_scope": "stock"}]}, "resources.memory=warning"),
    ({"status": "warning", "checks": [{"key": "risk.drawdown", "status": "warning", "action_scope": "none"}]}, "risk.drawdown=warning"),
])
def test_resume_needs_a_fresh_look_by_the_monitor(db, snapshot, why):  # noqa: F811
    _paused_and_checked(db)
    if snapshot:
        _snapshot(db, **snapshot)
    # Not monkeypatch: it is undone after the fixture and would leave the fixture's stand-in behind.
    with patch.object(recovery, "_fresh_monitoring_is_clear", REAL_MONITORING_CHECK):
        _refused(db, why)


# ---------------------------------------------------------------- what a stop must not change

def test_stopping_and_resuming_keep_the_owners_limits_and_paper_only(db):  # noqa: F811
    rule = db.query(RiskRule).one()
    rule.value = {"kill_switch_enabled": False, "paper_only": False, "max_open_positions": 3}
    db.commit()

    def limits():
        db.expire_all()
        value = db.query(RiskRule).one().value
        return value["kill_switch_enabled"], value["paper_only"], value["max_open_positions"]

    enable_kill_switch(db, actor="user_op")
    assert limits() == (True, True, 3)
    disable_kill_switch(db, actor="user_op")
    assert limits() == (False, True, 3)
    rule = db.query(RiskRule).one()
    rule.value = rule.value | {"paper_only": False}
    db.commit()
    _paused_and_checked(db)
    assert limits() == (True, True, 3)
    _resume(db)
    assert limits() == (False, True, 3)


# ---------------------------------------------------------------- a stop that did not finish

class RefusesCancels(FakeAlpaca):
    def cancel_order(self, broker_order_id):
        raise StockPaperUnavailable("Alpaca paper request failed with HTTP 422", status_code=422)


def test_a_refused_cancel_keeps_trading_stopped_until_it_is_settled(db):  # noqa: F811
    account = db.query(StockPaperAccount).one()
    order = StockPaperOrder(account_id=account.id, client_order_id="stop-1", broker_order_id="broker-1", symbol="SPY",
                            side="sell", quantity=Decimal(1), order_type="stop", time_in_force="gtc", status="accepted",
                            stop_price=Decimal(90), source="scheduled_paper_signal", leg_role="stop_loss",
                            reserved_cash=Decimal(0), raw_payload={})
    db.add(order)
    db.commit()
    result = recovery.cancel_open_stock_orders(db, actor="user_op", gateway=RefusesCancels())
    assert (result["status"], result["cancelled_order_ids"]) == ("failed", [])
    assert [row["order_id"] for row in result["failures"]] == [order.id]
    assert _recovery(db) == "paused" and _switch(db) is True
    account = db.query(StockPaperAccount).one()
    assert (account.status, account.halt_reason) == (
        "halted", "Atomic recovery cancellation did not complete for every broker order")
    _refused(db, "not waiting for revalidation")


def _restart_check(db, gateway):  # noqa: F811
    db.query(StockPaperAccount).one().last_reconciled_at = recovery._now() - timedelta(minutes=5)
    db.commit()
    with patch.object(recovery, "reconcile_stock_paper_account", lambda session: reconcile_stock_paper_account(session, gateway)):
        return recovery.reconcile_inflight_stock_orders_on_restart(db)["status"]


def test_the_check_after_a_restart_releases_an_unfinished_stop_only_when_the_broker_agrees(db):  # noqa: F811
    _system_pause(db)
    db.get(StockPaperRecoveryState, 1).status = "paused"
    db.commit()
    assert _restart_check(db, Outage()) != "reconciled"
    assert _recovery(db) == "paused"
    assert _restart_check(db, FakeAlpaca()) == "reconciled"
    assert _recovery(db) == "revalidation_required" and _switch(db) is True


@pytest.mark.parametrize("status", ["armed", "resumable", "cooldown"])
def test_the_check_after_a_restart_leaves_every_other_state_alone(db, status):  # noqa: F811
    _system_pause(db)
    db.get(StockPaperRecoveryState, 1).status = status
    db.commit()
    with patch.object(recovery, "reconcile_stock_paper_account", return_value={"status": "reconciled"}):
        db.query(StockPaperAccount).one().last_reconciled_at = None
        recovery.reconcile_inflight_stock_orders_on_restart(db)
    assert _recovery(db) == status


# ---------------------------------------------------------------- the automatic resume

def test_an_automatic_resume_never_lifts_an_operators_stop(db):  # noqa: F811
    enable_kill_switch(db, actor="user_op")
    _paused_and_checked(db)
    _refused(db, "already on when this pause began", automatic=True)
    _resume(db)  # the operator's own press does
    assert _switch(db) is False


@pytest.mark.parametrize("books,reason", [
    ({"accounting_verified": False}, "Complete broker accounting"),
    ({"costs_known": False}, "Complete broker accounting"),
    ({"last_reconciled_at": timedelta(minutes=5)}, "not run cleanly since the pause"),
    ({}, None),
])
def test_an_explained_halt_lifts_itself_only_with_complete_books_checked_since(books, reason):
    session, now = unattended._db(), recovery._now()
    account = unattended._account(session, now, halt_reason="pause")
    account.activity_contract = "alpaca-activities-v2"
    unattended._paused(session, now, actor="stock_monitor", payload={"monitor_breach_keys": ["health.broker"]},
                       paused_minutes_ago=4)
    session.get(StockPaperRecoveryState, 1).cooldown_until = now - timedelta(seconds=1)
    for name, value in books.items():
        setattr(account, name, now - value if isinstance(value, timedelta) else value)
    session.commit()
    result = unattended._resume(session, now)
    assert result["status"] == ("waiting" if reason else "resumed"), result
    assert session.query(RiskRule).one().value["kill_switch_enabled"] is bool(reason)
    if reason:
        assert reason in result["reason"]
    else:
        assert (account.status, account.halt_reason, account.reconciliation_required) == ("reconciled", None, False)


def test_a_halt_nobody_explains_raises_one_alert_and_a_resume_closes_it():
    session, now = unattended._db(), recovery._now()
    unattended._account(session, now, halt_reason="pause")
    unattended._paused(session, now, actor="stock_monitor", payload={"monitor_breach_keys": ["unheard.of"]})
    session.commit()

    def alerts():
        rows = session.query(Notification).filter_by(title="Paper trading paused until its checks are clear").all()
        return [row.status for row in rows]

    assert unattended._resume(session, now)["status"] == "needs_operator"
    assert alerts() == ["open"]
    pause = session.query(StockPaperRecoveryEvent).filter_by(action="pause").one()
    pause.payload = pause.payload | {"monitor_breach_keys": ["unheard.of", "nor.this"]}  # a new reason, the same halt
    session.commit()
    assert unattended._resume(session, now)["status"] == "needs_operator"
    message = session.query(Notification).filter_by(status="open").one().message
    assert "nor.this" in message, message  # the open alert gives the reason of now
    assert alerts() == ["open"]
    pause.payload = pause.payload | {"monitor_breach_keys": ["health.broker"]}
    session.commit()
    assert unattended._resume(session, now)["status"] == "resumed"
    assert alerts() == ["resolved"]


def _order(db, **fields):  # noqa: F811
    db.add(StockPaperOrder(**{
        "account_id": db.query(StockPaperAccount).one().id, "client_order_id": "buy-1", "broker_order_id": "broker-1",
        "symbol": "SPY", "side": "buy", "quantity": Decimal(1), "order_type": "limit", "time_in_force": "day",
        "status": "accepted", "limit_price": Decimal(90), "source": "scheduled_paper_signal",
        "reserved_cash": Decimal(90), "raw_payload": {}, **fields}))


@pytest.mark.parametrize("hindrance", [None, "open buy", "old broker check", "old monitor", "operator"])
def test_a_late_heartbeat_pause_lifts_only_when_nothing_else_is_going_on(db, hindrance):  # noqa: F811
    if hindrance == "operator":
        enable_kill_switch(db, actor="user_op")
    recovery.enter_stock_recovery(db, reason="Independent watchdog: heartbeat", actor="stock_watchdog", context={
        "prior_status": "armed", "prior_kill_switch": False, "heartbeat_reasons": ["continuous monitor heartbeat is stale"]})
    now, old = recovery._now(), recovery._now() - timedelta(hours=1)
    account, state = db.query(StockPaperAccount).one(), db.get(StockPaperRecoveryState, 1)
    account.last_reconciled_at = old if hindrance == "old broker check" else now
    state.last_monitor_heartbeat_at = old if hindrance == "old monitor" else now
    if hindrance == "open buy":
        _order(db)
    db.commit()
    assert recovery.restore_after_transient_heartbeat_pause(db, account) is (hindrance is None)
    db.commit()
    assert (_recovery(db), _switch(db)) == (("armed", False) if hindrance is None else ("cooldown", True))


@pytest.mark.parametrize("change,ready", [
    ({}, True),
    ({"policy_active": False}, False),
    ({"reconciliation_matched": False}, False),
    ({"venue_activation_authorized": False}, False),
    ({"unexplained_residual": True}, False),
])
def test_unknown_costs_may_be_accepted_only_under_the_paper_policy(db, change, ready):  # noqa: F811
    change = dict(change)
    db.query(StockPaperAccount).one().unexplained_residual = change.pop("unexplained_residual", False)
    db.commit()
    policy = {"ready": False, "policy_active": True, "reconciliation_matched": True, "venue_activation_authorized": True}
    with patch("app.services.broker.stock_paper_broker_status", return_value={"paper_execution": policy | change}):
        assert REAL_POLICY_CHECK(db) is ready


def test_an_order_that_may_be_at_the_broker_is_never_released(db):  # noqa: F811
    """A reservation nobody sent is given up after five minutes; one that was tried, or is known there, is not."""
    now = recovery._now()
    for name, fields in {
        "never sent": {}, "just reserved": {"created_at": now}, "tried": {"submission_attempted_at": now - timedelta(hours=1)},
        "known": {"broker_order_id": "broker-9"},
    }.items():
        _order(db, **{"client_order_id": name, "broker_order_id": None, "status": "reserved",
                      "created_at": now - timedelta(hours=1), **fields})
    db.commit()
    account = db.query(StockPaperAccount).one()
    assert {row.client_order_id for row in recovery.in_flight_orders(db, account, now)} == {"just reserved", "tried", "known"}


def test_both_heartbeats_are_written_with_their_own_time(db):  # noqa: F811
    seen = recovery._now() - timedelta(minutes=2)
    recovery.record_stock_monitor_heartbeat(db, observed_at=seen)
    db.commit()
    db.expire_all()
    state = db.get(StockPaperRecoveryState, 1)
    assert recovery._utc(state.last_monitor_heartbeat_at) == seen
    recovery.run_stock_watchdog(db)
    db.expire_all()
    written = db.get(StockPaperRecoveryState, 1).last_watchdog_heartbeat_at
    assert written is not None and abs(recovery._utc(written) - recovery._now()) < timedelta(minutes=1)
