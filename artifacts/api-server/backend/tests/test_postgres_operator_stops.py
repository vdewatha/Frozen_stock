"""The operator's stop buttons against work already running, on a real PostgreSQL server.

Deep audit 2026-12-30, findings 5 and 6.  Order dispatch locked the order and
then the account, the emergency buttons the other way round, so PostgreSQL
could kill the button's transaction and the order went out.  And every writer
of the risk rule rewrote its whole value from a copy read earlier, so an
operator's kill switch could be written back to "off" a moment after the press.
"""
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
import time
from unittest.mock import patch

import pytest
from sqlalchemy import text
from sqlalchemy.orm import Session

from app.models import RiskRule, StockPaperRecoveryEvent, StockPaperRecoveryState
from app.models.stock_paper import StockPaperAccount, StockPaperOrder
from app.services import auto_revalidation, risk_actions, risk_settings, safety_controls, stock_recovery
from app.services.stock_paper_ledger import (
    StockPaperError,
    halt_stock_paper_account,
    initialize_stock_paper_account,
    reconcile_stock_paper_account,
    release_unsubmitted_reservation,
)
from tests.postgres_support import WAIT_SECONDS, backend_pid, result_or_fail, wait_until_blocked, wait_until_blocking
from tests.test_postgres_account_locks import (  # noqa: F401  fixtures
    POSITION,
    AcceptingBroker,
    HeldSync,
    _dispatch,
    _pid,
    _reconcile,
    ledger,
    reserved_sell,
)
from tests.test_stock_paper_ledger import FakeAlpaca

pytestmark = pytest.mark.postgres


def _switch(engine) -> bool:
    with Session(engine) as db:
        return db.query(RiskRule).one().value["kill_switch_enabled"]


def _press(engine):
    with Session(engine) as db:
        return safety_controls.enable_kill_switch(db, "Operator stop", actor="user_op")["status"]


# --- 5. the emergency buttons against an order being sent ---

@pytest.mark.parametrize("button", ["cancel", "halt"])
def test_a_button_beats_an_order_that_is_waiting_to_be_sent(reserved_sell, button):  # noqa: F811
    """The button holds the account; dispatch arrives; the button goes on to the order rows."""
    database, order_id, _ = reserved_sell
    engine = database.engine
    broker, pids, sent = AcceptingBroker(), {}, []
    paused = stock_recovery._recovery_entry_alert

    with ThreadPoolExecutor(max_workers=1) as pool:
        def dispatch_arrives(db, **kwargs):  # the last step of the pause: every lock of it is held
            sent.append(pool.submit(_dispatch, engine, order_id, broker, pids))
            wait_until_blocked(database.owner, _pid(pids, "dispatch"), backend_pid(db))
            return paused(db, **kwargs)

        with patch.object(stock_recovery, "_recovery_entry_alert", side_effect=dispatch_arrives), \
             Session(engine) as db:
            db.info["stock_paper_actor"] = "user_op"
            if button == "cancel":
                result = stock_recovery.cancel_open_stock_orders(
                    db, actor="user_op", gateway=FakeAlpaca(positions=[POSITION]))
                assert result["status"] == "revalidation_required"
            else:
                assert halt_stock_paper_account(db, "Operator stop")["status"] == "halted"
        if button == "cancel":
            assert result_or_fail(sent[0], "Order dispatch") == "cancelled"
        else:
            with pytest.raises(StockPaperError, match="cannot dispatch until stock paper account is reconciled"):
                result_or_fail(sent[0], "Order dispatch")
    assert broker.calls == 0, "The order was sent although the button came first"
    with Session(engine) as db:
        assert db.get(StockPaperOrder, order_id).status == ("cancelled" if button == "cancel" else "reserved")
        assert db.query(StockPaperRecoveryEvent).filter_by(action="pause", actor="user_op").count() == 1
    assert _switch(engine) is True


@pytest.mark.parametrize("call", ["dispatch", "release"])
def test_waiting_for_the_account_holds_no_order_row(reserved_sell, call):  # noqa: F811
    database, order_id, _ = reserved_sell
    engine = database.engine
    broker, pids = AcceptingBroker(), {}

    def release():
        with Session(engine) as db:
            pids["dispatch"] = backend_pid(db)
            return release_unsubmitted_reservation(db, order_id, "no longer wanted").status

    with ThreadPoolExecutor(max_workers=1) as pool:
        with Session(engine) as db:
            account = db.query(StockPaperAccount).with_for_update().one()
            waiting = pool.submit(release) if call == "release" else pool.submit(_dispatch, engine, order_id, broker, pids)
            wait_until_blocked(database.owner, _pid(pids, "dispatch"), backend_pid(db))
            # NOWAIT: raises at once if the waiting transaction holds the row.
            order = db.query(StockPaperOrder).filter_by(id=order_id).with_for_update(nowait=True).one()
            order.status = "cancelled"
            account.halt_reason = None
            db.commit()
        if call == "release":
            with pytest.raises(StockPaperError, match="Only an unsubmitted local reservation"):
                result_or_fail(waiting, "Reservation release")
        else:
            assert result_or_fail(waiting, "Order dispatch") == "cancelled"
    assert broker.calls == 0


@pytest.mark.parametrize("button", ["cancel", "halt"])
def test_a_button_that_postgres_kills_to_break_a_deadlock_is_tried_again(reserved_sell, button):  # noqa: F811
    """A reconciliation holds the account and asks for the recovery row, which the button holds."""
    database, _, _ = reserved_sell
    engine, pids = database.engine, {}

    def press():
        with Session(engine) as db:
            db.info["stock_paper_actor"] = "user_op"
            pids["button"] = backend_pid(db)
            if button == "halt":
                return halt_stock_paper_account(db, "Operator stop")["status"]
            return stock_recovery.cancel_open_stock_orders(
                db, actor="user_op", gateway=FakeAlpaca(positions=[POSITION]))["status"]

    with ThreadPoolExecutor(max_workers=1) as pool, Session(engine) as db:
        stock_recovery._state(db)
        db.commit()
        db.execute(text("SET LOCAL deadlock_timeout = '30s'"))  # so that the button is the one PostgreSQL ends
        db.query(StockPaperAccount).with_for_update().one()
        pressed = pool.submit(press)
        wait_until_blocked(database.owner, _pid(pids, "button"), backend_pid(db))
        stock_recovery._state(db)  # closes the cycle, and returns once the button's transaction is gone
        db.commit()
        assert result_or_fail(pressed, "The button") == ("halted" if button == "halt" else "revalidation_required")
    with Session(engine) as db:
        assert db.query(StockPaperRecoveryEvent).filter_by(action="pause", actor="user_op").count() == 1
    assert _switch(engine) is True


def test_the_drawdown_check_keeps_no_lock_that_a_pause_needs(ledger):  # noqa: F811
    """Its job then waits for the recovery row, which a pause holds while it waits for the audit lock."""
    engine = ledger.engine
    _paused_and_clear(engine)
    with Session(engine) as job, Session(engine) as button:
        assert risk_actions.reset_drawdown_kill_switch_after_window(job)["status"] == "needs_operator"
        assert button.scalar(text("SELECT pg_try_advisory_xact_lock(781928344203)")) is True


# --- 6. a press is never written back to "off" ---

def _press_meanwhile(database, pool, presses, db):
    """An operator presses now.  Goes on when the press is stored, or is waiting for this transaction."""
    press = pool.submit(_press, database.engine)
    presses.append(press)
    deadline = time.monotonic() + WAIT_SECONDS
    while not press.done():
        assert time.monotonic() < deadline, "The press neither finished nor waited"
        try:
            wait_until_blocking(database.owner, backend_pid(db), timeout=0.2)
            return
        except pytest.fail.Exception:
            continue


def _paused_and_clear(engine):
    """A system pause whose cooldown and evidence would let an automatic resume lift it."""
    with Session(engine) as db:
        initialize_stock_paper_account(db, FakeAlpaca(), activity_contract="alpaca-activities-v2")
        stock_recovery.enter_stock_recovery(db, reason="monitor breach", actor="stock_monitor", context={
            "prior_status": "armed", "prior_kill_switch": False, "monitor_breach_keys": ["health.broker"]})
        db.commit()
        pause = db.query(StockPaperRecoveryEvent).filter_by(action="pause").one()
        pause.created_at = datetime.now(timezone.utc) - timedelta(minutes=30)
        db.get(StockPaperRecoveryState, 1).cooldown_until = datetime.now(timezone.utc) - timedelta(minutes=1)
        db.commit()
        reconcile_stock_paper_account(db, FakeAlpaca())


@pytest.mark.parametrize("job", ["explained halt", "auto revalidation"])
def test_a_press_during_an_automatic_resume_ends_on(ledger, job):  # noqa: F811
    engine = ledger.engine
    _paused_and_clear(engine)
    presses = []
    record = stock_recovery._record_monitoring_preflight_result
    with ThreadPoolExecutor(max_workers=1) as pool, Session(engine) as db:
        def operator_presses(session, **kwargs):  # every check has passed; the switch is not written yet
            session.query(RiskRule).one()  # an earlier read, as the broker status makes one
            _press_meanwhile(ledger, pool, presses, session)
            return record(session, **kwargs)

        with patch.object(stock_recovery, "_record_monitoring_preflight_result", side_effect=operator_presses), \
             patch.object(stock_recovery, "_fresh_monitoring_is_clear", return_value=(True, "fresh")), \
             patch.object(auto_revalidation, "_fresh_monitoring_is_clear", return_value=(True, "fresh")), \
             patch.object(stock_recovery, "_paper_research_policy_ready", return_value=True):
            run = (stock_recovery.attempt_explained_halt_auto_resume if job == "explained halt"
                   else auto_revalidation.run_auto_revalidation)
            assert run(db)["status"] == "resumed"
        assert result_or_fail(presses[0], "The kill switch press") == "enabled"
    assert _switch(engine) is True


def test_a_press_during_a_settings_save_ends_on(ledger):  # noqa: F811
    engine = ledger.engine
    presses = []
    write = risk_settings.write_audit_log
    with ThreadPoolExecutor(max_workers=1) as pool, Session(engine) as db:
        def operator_presses(session, **kwargs):
            _press_meanwhile(ledger, pool, presses, session)
            return write(session, **kwargs)

        with patch.object(risk_settings, "write_audit_log", side_effect=operator_presses):
            risk_settings.update_risk_settings(db, {"max_open_positions": 7}, actor="user_admin")
        assert result_or_fail(presses[0], "The kill switch press") == "enabled"
    with Session(engine) as db:
        value = db.query(RiskRule).one().value
    # Both changes are kept: neither writer started from a copy older than the other's.
    assert value["kill_switch_enabled"] is True and value["max_open_positions"] == 7


def test_a_settings_save_with_an_old_copy_keeps_a_press(ledger):  # noqa: F811
    engine = ledger.engine
    with Session(engine) as db:
        copy = db.query(RiskRule).one()
        assert copy.value["kill_switch_enabled"] is False
        assert _press(engine) == "enabled"
        risk_settings.update_risk_settings(db, {"max_open_positions": 7}, actor="user_admin")
    assert _switch(engine) is True


def test_a_press_while_a_system_pause_waits_for_the_account_is_an_operators_stop(ledger):  # noqa: F811
    """The pause read "off" before it waited; what counts is the switch when it takes effect."""
    engine = ledger.engine
    with Session(engine) as db:
        initialize_stock_paper_account(db, FakeAlpaca(), activity_contract="alpaca-activities-v2")
    gateway, pids = HeldSync(), {}

    def pause():
        with Session(engine) as db:
            pids["pause"] = backend_pid(db)
            stock_recovery.enter_stock_recovery(db, reason="monitor breach", actor="stock_monitor", context={
                "prior_status": "armed", "prior_kill_switch": False, "monitor_breach_keys": ["health.broker"]})
            db.commit()
            return "paused"

    with ThreadPoolExecutor(max_workers=3) as pool:
        reconciliation = pool.submit(_reconcile, engine, gateway, pids)
        try:
            assert gateway.holding.wait(WAIT_SECONDS), "Reconciliation never reached the broker sync"
            monitor = pool.submit(pause)
            wait_until_blocked(ledger.owner, _pid(pids, "pause"), _pid(pids, "reconcile"))
            # The press does not wait for the broker sync the pause is queued behind.
            assert result_or_fail(pool.submit(_press, engine), "The kill switch press", timeout=5) == "enabled"
        finally:
            gateway.release.set()
        result_or_fail(reconciliation, "Broker reconciliation")
        assert result_or_fail(monitor, "The monitor's pause") == "paused"
    with Session(engine) as db:
        recorded = db.query(StockPaperRecoveryEvent).filter_by(action="pause").one().payload["switch_before_pause"]
        assert recorded["enabled"] is True and recorded["last_change_audit_id"] > 0
        assert stock_recovery.operator_hold(db) == stock_recovery.OPERATOR_KILL_SWITCH_BEFORE_PAUSE
