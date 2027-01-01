"""The audit writers' lock is taken last: after the recovery row and after the account.

Every ``write_audit_log`` takes one lock that all audit writers share and keeps
it until its transaction ends. The first watchdog and monitor checks after a
restart wrote their warm-up record and then, in the same transaction, waited
for the account row, which a reconciliation can hold for over a minute. For
that long no other process could write an audit row, and the kill switch is one.
The monitor also went on to the recovery row, the order opposite to every pause
and resume, so PostgreSQL could kill either one.
"""
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from threading import Event

import pytest
from app.core.config import settings
from app.models import (
    AuditLog,
    RiskRule,
    StockMonitoringBreach,
    StockMonitoringSnapshot,
    StockPaperRecoveryEvent,
)
from app.models.stock_paper import StockPaperAccount, StockPaperOrder
from app.services import stock_monitoring, stock_recovery
from app.services.audit import lock_audit_chain, write_audit_log
from app.services.stock_exit_rearm import rearm_broker_exits
from app.services.stock_paper_ledger import (
    initialize_stock_paper_account,
    reconcile_stock_paper_account,
)
from app.services.target_weight_book import REBALANCE_ACTION, run_rebalance
from sqlalchemy.orm import Session
from tests.postgres_support import (
    WAIT_SECONDS,
    backend_pid,
    outcomes_or_known_deadlock,
    result_or_fail,
    wait_until_blocked,
    wait_until_blocking,
)
from tests.test_postgres_account_locks import HeldSync, _pid, _reconcile, ledger  # noqa: F401  fixture
from tests.test_postgres_operator_stops import _press, _switch
from tests.test_stock_exit_rearm import RearmGateway, _account_row, _position
from tests.test_stock_paper_ledger import FakeAlpaca
from tests.test_target_weight_book import REBALANCE_NOW, Gateway, Recorder, _arm, _bar

pytestmark = pytest.mark.postgres

BREACH = "health.broker"


@pytest.fixture()
def restarted(ledger, monkeypatch):  # noqa: F811
    """An armed account just after a restart that followed an hour of silence, with one safety breach already seen once."""
    now = datetime.now(UTC)
    monkeypatch.setenv("PAPER_BOOT_ID", "boot-after-outage")
    monkeypatch.setenv("PAPER_WORKERS_STARTED_AT", (now - timedelta(seconds=90)).isoformat())
    with Session(ledger.engine) as db:
        initialize_stock_paper_account(db, FakeAlpaca(), activity_contract="alpaca-activities-v2")
        state = stock_recovery._state(db)
        state.status = "resumable"
        state.last_monitor_heartbeat_at = state.last_watchdog_heartbeat_at = now - timedelta(hours=1)
        seen = now - timedelta(seconds=60)
        db.add(StockMonitoringBreach(
            breach_key=BREACH, category="health", metric="broker_account_health", status="observed", severity="warning",
            consecutive_count=1, first_observed_at=seen, last_observed_at=seen, details={},
        ))
        db.commit()
    for name in ("_performance_drift", "_freshness_and_provenance", "_execution_divergence"):
        monkeypatch.setattr(stock_monitoring, name, lambda *args, _name=name: _check(_name, "clear"))
    for name in ("_distribution_drift", "_stock_risk_metrics", "_worker_scheduler_health"):
        monkeypatch.setattr(stock_monitoring, name, lambda *args: [])
    monkeypatch.setattr(stock_monitoring, "_market_closed_for_monitoring", lambda now: False)
    return ledger


def _check(key, status, scope="safety"):
    return stock_monitoring._check(key, "health", key, status, "test", action_scope=scope)


def _run(engine, pids, name, check):
    with Session(engine) as db:
        pids[name] = backend_pid(db)
        return check(db)["status"]


@pytest.mark.parametrize("name", ["watchdog", "monitor"])
def test_the_kill_switch_works_while_a_pause_after_a_restart_waits_for_the_account(restarted, monkeypatch, name):
    engine = restarted.engine
    monkeypatch.setattr(stock_monitoring, "_broker_reconciliation_health", lambda db, now: [_check(BREACH, "breach")])
    check = {"watchdog": stock_recovery.run_stock_watchdog, "monitor": stock_monitoring.run_stock_monitoring}[name]
    gateway, pids = HeldSync(), {}
    with ThreadPoolExecutor(max_workers=3) as pool:
        reconciliation = pool.submit(_reconcile, engine, gateway, pids)
        try:
            assert gateway.holding.wait(WAIT_SECONDS), "Reconciliation never reached the broker sync"
            pause = pool.submit(_run, engine, pids, name, check)
            wait_until_blocked(restarted.owner, _pid(pids, name), _pid(pids, "reconcile"))
            pressed = pool.submit(_press, engine)
            # The reconciliation is still running, so the press waited for nobody.
            assert result_or_fail(pressed, "The kill switch", timeout=5) == "enabled"
            assert _switch(engine) is True
            assert not reconciliation.done() and not pause.done()
        finally:
            gateway.release.set()
        outcomes_or_known_deadlock({"reconciliation": reconciliation, name: pause})
    with Session(engine) as db:
        paused = db.query(StockPaperRecoveryEvent).filter_by(action="pause").one()
        assert paused.actor == f"stock_{name}"
        # The warm-up decision is kept, once, and it says what the pause was based on.
        grace = db.query(StockPaperRecoveryEvent).filter_by(action="restart_grace").one()
        assert grace.status == "denied" and grace.id < paused.id
        # The switch the operator pressed meanwhile is recorded as theirs.
        assert paused.payload["switch_before_pause"]["enabled"] is True
        assert db.query(StockPaperAccount).one().status == "halted"
        assert db.query(RiskRule).one().value["kill_switch_enabled"] is True


@pytest.mark.parametrize("action", ["warm-up record", "model demotion"])
def test_the_monitor_takes_the_recovery_row_before_the_audit_lock(restarted, monkeypatch, action):
    """A pause or resume holds the recovery row and then writes its audit row; the monitor must not do the reverse."""
    engine = restarted.engine
    check = _check("model.test", "breach", "model") if action == "model demotion" else _check(BREACH, "clear")
    if action == "model demotion":
        monkeypatch.delenv("PAPER_BOOT_ID")
        with Session(engine) as db:
            db.query(StockMonitoringBreach).update({"breach_key": "model.test"})
            db.commit()

        def demote(db, reasons, now):
            write_audit_log(db, event_type="stock_monitoring_action", action="demote_model", status="complete", message="test")
            return {"action": "demote_model", "reasons": reasons}

        monkeypatch.setattr(stock_monitoring, "_demote_active_model", demote)
    monkeypatch.setattr(stock_monitoring, "_broker_reconciliation_health", lambda db, now: [check])
    pids, held, release = {}, Event(), Event()

    def pause_or_resume():
        with Session(engine) as db:
            stock_recovery._state(db)
            pids["button"] = backend_pid(db)
            held.set()
            assert release.wait(WAIT_SECONDS * 4)
            lock_audit_chain(db)
            db.commit()
            return "done"

    with ThreadPoolExecutor(max_workers=2) as pool:
        button = pool.submit(pause_or_resume)
        try:
            assert held.wait(WAIT_SECONDS)
            monitor = pool.submit(_run, engine, pids, "monitor", stock_monitoring.run_stock_monitoring)
            wait_until_blocked(restarted.owner, _pid(pids, "monitor"), pids["button"])
        finally:
            release.set()
        assert outcomes_or_known_deadlock({"button": button, "monitor": monitor})["button"] == "done"
    with Session(engine) as db:
        assert db.query(StockMonitoringSnapshot).count() == 1
        assert db.query(AuditLog).filter_by(event_type="stock_monitoring", action="evaluate").count() == 1
        assert stock_recovery._utc(stock_recovery._state(db).last_monitor_heartbeat_at) > datetime.now(UTC) - timedelta(minutes=5)


def test_the_kill_switch_works_while_a_rebalance_waits_to_send_its_first_order(ledger, monkeypatch):  # noqa: F811
    """The plan is an audit row, and the first order then waits for the account."""
    engine = ledger.engine
    for name, value in {"target_weight_book_enabled": True, "target_weight_cash_buffer": 0.0,
                        "target_weight_rebalance_weekday": 1, "passive_arm_equity_symbol": "VOO",
                        "passive_arm_tbill_symbol": "SGOV"}.items():
        monkeypatch.setattr(settings, name, value)
    recorder, pressed = Recorder(), []

    def send(**order):
        if not pressed:
            with ThreadPoolExecutor(max_workers=1) as pool:
                pressed.append(result_or_fail(pool.submit(_press, engine), "The kill switch", timeout=5))
            with Session(engine) as db:  # an order is only ever sent for a plan that is on record
                assert db.query(AuditLog).filter_by(action=REBALANCE_ACTION).count() == 1
        return recorder(**order)

    with Session(engine) as db:
        initialize_stock_paper_account(db, FakeAlpaca(account=_account_row()))
        _arm(db)
        _bar(db, "VOO", "500")
        _bar(db, "SGOV", "100")
        assert run_rebalance(db, now=REBALANCE_NOW, executor=send, gateway=Gateway())["planned"] is True
    assert pressed == ["enabled"] and {call["symbol"] for call in recorder.calls} == {"SGOV", "VOO"}
    assert _switch(engine) is True


# --- the account first, then what hangs under it ---


def test_a_cash_mismatch_never_costs_a_pause_that_waits_for_the_account(ledger):  # noqa: F811
    """Reconciliation holds the account and marks the recovery row; a pause holds that row and waits for the account."""
    engine = ledger.engine
    with Session(engine) as db:
        initialize_stock_paper_account(db, FakeAlpaca(), activity_contract="alpaca-activities-v2")
        stock_recovery._state(db).status = "resumable"
        db.commit()
    gateway, pids = HeldSync(account=FakeAlpaca().account() | {"cash": "990.00000000"}), {}

    def pause():
        with Session(engine) as db:
            pids["pause"] = backend_pid(db)
            stock_recovery.enter_stock_recovery(db, reason="Monitoring breach", actor="stock_monitor")
            db.commit()
            return "paused"

    with ThreadPoolExecutor(max_workers=2) as pool:
        reconciliation = pool.submit(_reconcile, engine, gateway, pids)
        try:
            assert gateway.holding.wait(WAIT_SECONDS), "Reconciliation never reached the broker sync"
            monitor = pool.submit(pause)
            wait_until_blocked(ledger.owner, _pid(pids, "pause"), _pid(pids, "reconcile"))
        finally:
            gateway.release.set()
        outcomes = outcomes_or_known_deadlock({"reconciliation": reconciliation, "pause": monitor})
    assert outcomes == {"reconciliation": "halted", "pause": "paused"}
    with Session(engine) as db:
        account, state = db.query(StockPaperAccount).one(), stock_recovery._state(db)
        assert account.unexplained_residual is True and state.status == "cooldown"
        assert state.accounting_review_required is False  # the row was busy
        db.commit()
        # The mismatch is still there, so the next reconciliation asks for the review.
        reconcile_stock_paper_account(db, FakeAlpaca(account=gateway.account_row))
        assert stock_recovery._state(db).accounting_review_required is True


def test_a_refused_stop_is_recorded_while_a_cancel_holds_the_account(ledger, monkeypatch):  # noqa: F811
    """The broker refuses a repaired stop just as Cancel orders locks the account and then the order rows."""
    engine = ledger.engine
    monkeypatch.setattr(settings, "paper_exit_rearm_enabled", True)
    with Session(engine) as db:
        initialize_stock_paper_account(db, FakeAlpaca(account=_account_row(), positions=[_position("10")]))
    held, pids = Event(), {}

    def cancel():
        with Session(engine) as db:
            db.query(StockPaperAccount).with_for_update().one()
            pids["cancel"] = backend_pid(db)
            held.set()
            wait_until_blocking(ledger.owner, pids["cancel"])
            db.query(StockPaperOrder).with_for_update().all()
            db.commit()
            return "cancelled"

    with ThreadPoolExecutor(max_workers=2) as pool:
        class Refusing(RearmGateway):
            def submit_order(self, payload):
                pids["future"] = pool.submit(cancel)
                assert held.wait(WAIT_SECONDS)
                return super().submit_order(payload)

        def repair():
            with Session(engine) as db:
                return rearm_broker_exits(db, Refusing(positions=[_position("10")], reject_status=422))

        repaired = pool.submit(repair)
        outcomes = outcomes_or_known_deadlock({"repair": repaired, "cancel": pids["future"] if held.wait(WAIT_SECONDS) else None})
    assert outcomes["cancel"] == "cancelled"
    with Session(engine) as db:
        assert db.query(StockPaperOrder).one().status == "rejected"
