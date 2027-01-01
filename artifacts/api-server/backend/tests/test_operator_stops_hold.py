"""An operator's stop stays on until an operator lifts it (deep audit 2026-12-30, findings 1-4).

Four buttons stop paper trading: Halt account, Kill Switch, Cancel orders and
Pause Strategies.  Each of the first three could be undone by the automatic
resumes that lift the watchdog's and the monitor's own pauses, and Resume after
Pause Strategies put shelved strategies into trading.
"""
from contextlib import ExitStack
from datetime import datetime, timedelta, timezone
from unittest.mock import patch

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import Session

import app.models  # noqa: F401  register tables
from app.core.config import settings
from app.db.base import Base
from app.models import AuditLog, RiskRule, StockPaperRecoveryEvent, StockPaperRecoveryState, Strategy
from app.models.stock_paper import StockPaperAccount, StockPaperLedgerEvent
from app.services import auto_revalidation, risk_actions, seed, stock_exit_rearm
from app.services import stock_recovery as recovery
from app.services.audit import write_audit_log
from app.services.safety_controls import (
    disable_kill_switch,
    enable_kill_switch,
    pause_all_strategies,
    resume_candidate_strategies,
)
from app.services.stock_paper_ledger import (
    AlpacaPaperClient,
    StockPaperError,
    StockPaperUnavailable,
    halt_stock_paper_account,
    initialize_stock_paper_account,
    reconcile_stock_paper_account,
    resume_stock_paper_account,
)
from tests.test_stock_paper_ledger import FakeAlpaca

STALE = {"heartbeat_reasons": ["continuous monitor heartbeat is stale"]}
BREACH = {"monitor_breach_keys": ["health.broker"]}


class Outage(FakeAlpaca):
    def account(self):
        raise StockPaperUnavailable("Alpaca paper broker is unavailable or returned invalid data")


@pytest.fixture()
def db(tmp_path):
    engine = create_engine(f"sqlite:///{tmp_path / 'stops.sqlite'}")
    Base.metadata.create_all(engine)
    with ExitStack() as stack:
        for name, value in (("active_paper_broker", "alpaca_paper"), ("paper_broker_account_id", ""),
                            ("allow_live_trading", False), ("paper_auto_resume_enabled", True),
                            ("paper_auto_revalidation_enabled", True)):
            stack.enter_context(patch.object(settings, name, value))
        for target in (recovery, auto_revalidation):
            stack.enter_context(patch.object(target, "_fresh_monitoring_is_clear", return_value=(True, "fresh")))
        stack.enter_context(patch.object(recovery, "_paper_research_policy_ready", return_value=True))
        session = stack.enter_context(Session(engine))
        session.add(RiskRule(name="stops", value={"kill_switch_enabled": False, "paper_only": True}))
        session.commit()
        initialize_stock_paper_account(session, FakeAlpaca(), activity_contract="alpaca-activities-v2")
        session.info["stock_paper_actor"] = "user_op"
        yield session
    engine.dispose()


def _switch(db) -> bool:
    db.expire_all()
    return db.query(RiskRule).one().value["kill_switch_enabled"]


def _recovery(db) -> str:
    db.expire_all()
    state = db.get(StockPaperRecoveryState, 1)
    return state.status if state else "armed"


def _system_pause(db, actor="stock_watchdog", evidence=STALE):
    """A pause as the watchdog and the monitor make it: the state before it goes into the event."""
    recovery.enter_stock_recovery(db, reason=f"Automatic pause by {actor}", actor=actor, context={
        "prior_status": _recovery(db), "prior_kill_switch": _switch(db), **evidence})
    db.commit()


def _age(db, minutes=30):
    """Let ``minutes`` pass: everything recorded so far moves into the past, in the same order."""
    back = timedelta(minutes=minutes)
    for row in [*db.query(StockPaperRecoveryEvent), *db.query(AuditLog)]:
        row.created_at = row.created_at - back
    state = db.get(StockPaperRecoveryState, 1)
    if state is not None and state.cooldown_until:
        state.cooldown_until = state.cooldown_until - back
    db.query(StockPaperAccount).one().halted_at = datetime.now(timezone.utc) - back
    db.commit()


def _automatic_resumes(db) -> bool:
    """A clean broker check and both automatic resume jobs, as production runs them.  Tradable afterwards?"""
    _age(db)
    reconcile_stock_paper_account(db, FakeAlpaca())
    recovery.attempt_explained_halt_auto_resume(db)
    db.expire_all()
    auto_revalidation.run_auto_revalidation(db)
    tradable = _recovery(db) in {"armed", "resumable"} and not _switch(db)
    assert tradable or _switch(db), "the switch went off although recovery did not resume"
    return tradable and db.query(StockPaperAccount).one().status == "reconciled"


def _operator_resume(db):
    reconcile_stock_paper_account(db, FakeAlpaca())
    resume_stock_paper_account(db, reason="Checked by hand")


# ---------------------------------------------------------------- ordinary system pauses still lift themselves

@pytest.mark.parametrize("pauses", [
    [("stock_watchdog", STALE)],
    [("stock_monitor", BREACH)],
    [("stock_monitor", BREACH), ("stock_watchdog", STALE)],
    [("stock_monitor", {"monitor_breach_keys": ["risk.concentration"]})],  # unexplained: the re-arm job's case
])
def test_system_pauses_still_resume_by_themselves(db, pauses):
    for actor, evidence in pauses:
        _system_pause(db, actor, evidence)
        _age(db, 1)
    assert _switch(db) is True
    assert _automatic_resumes(db)
    assert recovery.auto_resume_projection(db)["current"]["halted"] is False


# ---------------------------------------------------------------- 1. Halt account

def test_halt_account_pauses_trading_until_an_operator_resumes(db):
    halt_stock_paper_account(db, "Something looks wrong")
    assert _switch(db) is True and _recovery(db) == "cooldown"
    account = db.query(StockPaperAccount).one()
    assert (account.status, account.halt_reason) == ("halted", "Something looks wrong")
    pause = db.query(StockPaperRecoveryEvent).filter_by(action="pause").one()
    assert (pause.actor, pause.reason) == ("user_op", "Something looks wrong")
    # A broker fault replaces the account's reason with its own, and the next clean check clears that.
    reconcile_stock_paper_account(db, Outage())
    for _ in range(3):
        assert not _automatic_resumes(db)
    _operator_resume(db)
    assert _recovery(db) == "resumable" and _switch(db) is False


def test_halt_account_pressed_during_a_system_pause_outlives_it(db):
    _system_pause(db)
    halt_stock_paper_account(db, "Operator wants it stopped")
    assert not _automatic_resumes(db)


def test_halt_account_still_lets_missing_stop_losses_be_put_back(db):
    def refused():
        return "recovery is" in stock_exit_rearm.rearm_broker_exits(db, FakeAlpaca()).get("reason", "")

    halt_stock_paper_account(db, "Something looks wrong")
    assert not refused()
    recovery.cancel_open_stock_orders(db, actor="user_op", gateway=FakeAlpaca())
    assert refused()  # Cancel orders wants no resting order, a Halt before it or not


# ---------------------------------------------------------------- 2. Kill Switch

def test_a_kill_switch_pressed_before_a_system_pause_outlives_it(db):
    enable_kill_switch(db, actor="user_op")
    _age(db, 5)
    _system_pause(db)
    assert not _automatic_resumes(db)
    current = recovery.auto_resume_projection(db)["current"]
    assert current["explained"] is False


def test_a_kill_switch_pressed_between_two_system_pauses_outlives_both(db):
    _system_pause(db, "stock_monitor", BREACH)
    _age(db, 5)
    enable_kill_switch(db, actor="user_op")
    _age(db, 5)
    _system_pause(db)
    assert not _automatic_resumes(db)
    # The recovery screen says who it waits for instead of promising an automatic resume.
    current = recovery.auto_resume_projection(db)["current"]
    assert current["explained"] is False and current["reason"] == recovery.OPERATOR_KILL_SWITCH_WAIT


@pytest.mark.parametrize("pressed", ["before", "during"])
def test_resetting_the_kill_switch_lets_the_system_pause_lift_itself(db, pressed):
    if pressed == "before":
        enable_kill_switch(db, actor="user_op")
    _system_pause(db)
    if pressed == "during":
        enable_kill_switch(db, actor="user_op")
    assert not _automatic_resumes(db)
    disable_kill_switch(db, actor="user_admin")
    assert _automatic_resumes(db)


def test_the_heartbeat_restore_leaves_an_operators_switch_on(db):
    """The reconciliation shortcut for a stale heartbeat, which runs before either resume job."""
    enable_kill_switch(db, actor="user_op")
    # The watchdog read the rule before the press: its own evidence says "off".
    recovery.enter_stock_recovery(db, reason="Independent watchdog: heartbeat", actor="stock_watchdog",
                                  context={"prior_status": "armed", "prior_kill_switch": False, **STALE})
    db.get(StockPaperRecoveryState, 1).last_monitor_heartbeat_at = datetime.now(timezone.utc)
    db.commit()
    reconcile_stock_paper_account(db, FakeAlpaca())
    assert _switch(db) is True and _recovery(db) == "revalidation_required"


def test_after_an_operators_resume_system_pauses_lift_themselves_again(db):
    """The trap in "was the last press ON?": that row must not hold every later automatic resume."""
    enable_kill_switch(db, actor="user_op")
    _system_pause(db)
    assert not _automatic_resumes(db)
    _operator_resume(db)
    assert _recovery(db) == "resumable" and _switch(db) is False
    last = db.query(AuditLog).filter_by(action="set_kill_switch").order_by(AuditLog.id.desc()).first()
    assert (last.status, last.payload["actor"]) == ("disabled", "user_op")
    for _ in range(2):
        _age(db)
        _system_pause(db)
        assert _automatic_resumes(db)


def test_a_press_undone_by_a_resume_before_this_change_holds_nothing(db):
    """Such a resume wrote no "disabled" row, so an old "enabled" row is the last one in the audit trail."""
    enable_kill_switch(db, actor="user_op")
    db.query(RiskRule).one().value = {"kill_switch_enabled": False, "paper_only": True}
    db.commit()
    _age(db)
    _system_pause(db)
    assert _automatic_resumes(db)


@pytest.mark.parametrize("prior_kill_switch, held", [(False, False), (True, True)])
def test_a_pause_recorded_before_this_change_is_still_read(db, prior_kill_switch, held):
    _system_pause(db)
    pause = db.query(StockPaperRecoveryEvent).filter_by(action="pause").one()
    pause.payload = {k: v for k, v in pause.payload.items() if k != "switch_before_pause"} | {
        "prior_kill_switch": prior_kill_switch}
    db.commit()
    assert _automatic_resumes(db) is not held


def test_the_automatic_drawdown_switch_is_not_taken_for_an_operators(db):
    risk_actions._set_kill_switch_without_commit(db, True, "Automated kill switch", {
        "source": "portfolio_risk_actions", "persistent_labels": ["Drawdown"]})
    db.commit()
    _system_pause(db, "stock_monitor", {"monitor_breach_keys": ["risk.concentration"]})
    assert _automatic_resumes(db)  # as before this change


def test_the_automatic_drawdown_switch_turned_on_during_a_pause_is_not_either(db):
    """Its own reset waits for recovery, so if recovery waited for it too neither would ever move."""
    _system_pause(db)
    disable_kill_switch(db, actor="user_admin")
    risk_actions._set_kill_switch_without_commit(db, True, "Automated kill switch", {
        "source": "portfolio_risk_actions", "persistent_labels": ["Drawdown"]})
    db.commit()
    assert _automatic_resumes(db)


def test_the_drawdown_action_never_signs_an_operators_press(db):
    """Its reset clears the switch when the newest row is its own, so it writes none over a press."""
    enable_kill_switch(db, actor="user_op")
    risk_actions._set_kill_switch_without_commit(db, True, "Automated kill switch", {
        "source": "portfolio_risk_actions", "persistent_labels": ["Drawdown"]})
    db.commit()
    tomorrow = datetime.now(timezone.utc) + timedelta(days=2)
    assert risk_actions.reset_drawdown_kill_switch_after_window(db, now=tomorrow)["status"] == "needs_operator"
    assert _switch(db) is True


# ---------------------------------------------------------------- 3 and 4. Cancel orders
# What it reports with positions held is in test_stock_recovery_flatten.py, beside its stateful broker.

def test_cancel_orders_with_nothing_held_warns_of_nothing(db):
    result = recovery.cancel_open_stock_orders(db, actor="user_op", gateway=FakeAlpaca())
    assert result["positions_without_stop"] == [] and "No position that carries a stop-loss" in result["summary"]


@pytest.mark.parametrize("actor, evidence", [("stock_watchdog", STALE), ("stock_monitor", BREACH)])
def test_a_later_system_pause_does_not_lift_the_cancel_orders_hold(db, actor, evidence):
    recovery.cancel_open_stock_orders(db, actor="user_op", gateway=FakeAlpaca())
    assert not _automatic_resumes(db)
    _system_pause(db, actor, evidence)
    assert not _automatic_resumes(db)
    _operator_resume(db)
    _age(db)
    _system_pause(db, actor, evidence)
    assert _automatic_resumes(db)


# ---------------------------------------------------------------- Pause Strategies and Resume

def _statuses(db):
    db.expire_all()
    return {row.id: row.current_status for row in db.query(Strategy)}


@pytest.fixture()
def strategies(db):
    seed.seed_defaults(db)
    db.commit()
    rows = db.query(Strategy).order_by(Strategy.id).all()
    rows[0].current_status, rows[1].current_status = "retired", "shadow"
    rows[2].current_status, rows[3].current_status = "paper_trading_active", "paused"
    db.commit()
    before = _statuses(db)
    assert {"retired", "shadow", "paused", "paper_trading_active"} <= set(before.values())
    return before


@pytest.mark.parametrize("presses", [1, 2])
def test_resume_puts_every_strategy_back_where_it_was(db, strategies, presses):
    for _ in range(presses):  # the second press finds every row already paused
        pause_all_strategies(db, actor="user_op")
    assert set(_statuses(db).values()) == {"paused"}
    result = resume_candidate_strategies(db, "Reviewed.", actor="user_admin")
    assert _statuses(db) == strategies
    alone = [key for key, status in strategies.items() if status == "paused"]
    assert sorted(result["affected_strategy_ids"]) == sorted(set(strategies) - set(alone))
    assert f"{len(alone)} left paused" in result["message"]


def test_resume_alone_starts_nothing(db, strategies):
    assert resume_candidate_strategies(db, actor="user_admin")["affected_strategy_ids"] == []
    assert _statuses(db) == strategies


def test_a_resume_uses_only_the_pauses_since_the_last_one(db, strategies):
    pause_all_strategies(db, actor="user_op")
    resume_candidate_strategies(db, actor="user_admin")
    active = next(key for key, status in strategies.items() if status == "paper_trading_active")
    db.get(Strategy, active).current_status = "paused"  # paused on its own, for its own reason
    db.commit()
    resume_candidate_strategies(db, actor="user_admin")
    assert _statuses(db) == strategies | {active: "paused"}


def test_resume_undoes_the_automatic_strategy_pause_too(db, strategies):
    risk_actions._pause_strategies_without_commit(db, "Automated strategy pause", {"source": "portfolio_risk_actions"})
    db.commit()
    assert _statuses(db) != strategies
    resume_candidate_strategies(db, actor="user_admin")
    assert _statuses(db) == strategies


@pytest.mark.parametrize("event_type, action, kept_paused", [
    ("strategy_reactivation", "reject", True), ("strategy_governance", "pause", True),
    ("strategy_governance", "hold", False),  # a review that decided nothing
])
def test_a_decision_to_pause_one_strategy_during_the_pause_stands(db, strategies, event_type, action, kept_paused):
    pause_all_strategies(db, actor="user_op")
    active = next(key for key, status in strategies.items() if status == "paper_trading_active")
    write_audit_log(db, event_type=event_type, entity_type="strategy", entity_id=active, action=action,
                    status="complete", message="decided meanwhile", payload={"old_status": "paused", "new_status": "paused"})
    db.commit()
    resume_candidate_strategies(db, actor="user_admin")
    assert _statuses(db) == strategies | ({active: "paused"} if kept_paused else {})


def test_a_strategy_changed_during_the_pause_keeps_the_change(db, strategies):
    pause_all_strategies(db, actor="user_op")
    active = next(key for key, status in strategies.items() if status == "paper_trading_active")
    db.get(Strategy, active).current_status = "retired"
    write_audit_log(db, event_type="strategy_governance", action="retire", status="complete", message="retired meanwhile")
    db.commit()
    resume_candidate_strategies(db, actor="user_admin")
    assert _statuses(db) == strategies | {active: "retired"}


# --- a broker that is busy or down is the same halt as one that does not answer ---
class HttpError(FakeAlpaca):
    def __init__(self, status):
        super().__init__()
        self.status = status

    def account(self):
        raise StockPaperUnavailable(f"Alpaca paper request failed with HTTP {self.status}", status_code=self.status)


@pytest.mark.parametrize("status, clears", [(429, True), (500, True), (503, True), (401, False), (403, False), (404, False)])
def test_a_busy_broker_halt_ends_at_the_next_clean_check_and_a_refusal_does_not(db, status, clears):
    reconcile_stock_paper_account(db, HttpError(status))
    account = db.query(StockPaperAccount).one()
    assert account.status == "halted" and account.reconciliation_required
    failure = db.query(StockPaperLedgerEvent).filter_by(event_type="reconcile", status="unavailable").one()
    assert str(status) in str(failure.payload if clears else failure.reason)  # the real answer stays on record
    reconcile_stock_paper_account(db, FakeAlpaca())
    db.expire_all()
    assert (db.query(StockPaperAccount).one().status == "reconciled") is clears


ERROR_BODY = {"code": 50010000, "message": "internal error"}


class WrongReply(AlpacaPaperClient):
    """The real client, with an HTTP 200 whose body is not what was asked for at one address."""

    def __init__(self, path, body):
        self.path, self.body, self._kept_clients = path, body, None

    def _request_response(self, method, path, *, params=None, payload=None):
        if path == self.path:
            return self.body, {}
        return ({"id": "acct", "currency": "USD", "status": "ACTIVE", "cash": "100", "buying_power": "100",
                 "equity": "100", "last_equity": "100"} if path == "/v2/account" else []), {}

    def _activity_sse(self):
        return []


@pytest.mark.parametrize("body", [ERROR_BODY, None], ids=["error", "null"])
@pytest.mark.parametrize("path", ["/v2/account", "/v2/positions", "/v2/orders", "/v2/account/activities"])
def test_an_answer_that_is_not_what_was_asked_for_is_the_same_halt_as_no_answer(db, path, body):
    reconcile_stock_paper_account(db, WrongReply(path, body))
    assert db.query(StockPaperAccount).one().status == "halted"
    failure = db.query(StockPaperLedgerEvent).filter_by(event_type="reconcile", status="unavailable").one()
    assert "invalid" in failure.payload["error"]  # which reply it was stays on record
    reconcile_stock_paper_account(db, FakeAlpaca())
    db.expire_all()
    assert db.query(StockPaperAccount).one().status == "reconciled"


@pytest.mark.parametrize("error, clears", [
    (StockPaperUnavailable("Alpaca paper credentials are not configured", needs_a_person=True), False),
    (StockPaperError("Paper broker account is not ACTIVE"), False),
    (StockPaperUnavailable("Alpaca order changed during pagination; restart reconciliation"), True)])
def test_a_closed_account_and_missing_keys_still_wait_for_a_person(db, error, clears):
    class Broken(FakeAlpaca):
        def account(self):
            raise error

    reconcile_stock_paper_account(db, Broken())
    reconcile_stock_paper_account(db, FakeAlpaca())
    db.expire_all()
    assert (db.query(StockPaperAccount).one().status == "reconciled") is clears


def test_a_busy_broker_does_not_lift_an_operator_halt(db):
    halt_stock_paper_account(db, "I want it stopped")
    reconcile_stock_paper_account(db, HttpError(503))
    assert not _automatic_resumes(db)
    assert _switch(db)


def test_a_pause_by_hand_is_named_as_one(db):
    """It read "Recovery was not tradable with the kill switch off before the pause", which sounds like a fault."""
    assert _recovery(db) == "armed" and _switch(db) is False
    recovery.enter_operator_pause(db, reason="Recovery cancellation requested by admin", actor="admin")
    db.commit()
    current = recovery.auto_resume_projection(db)["current"]
    assert (current["halted"], current["explained"]) == (True, False)
    assert current["reason"] == "Pause by admin requires operator revalidation"
