"""Fail-closed rollback and recovery coordination for the stock paper path."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation
import hashlib
import json
import logging
import time
from typing import Any, Callable
from uuid import uuid4

from sqlalchemy import and_, or_, select
from sqlalchemy.exc import DBAPIError
from sqlalchemy.orm import Session

from app.db.session import is_deadlock
from app.models import (
    Asset,
    AuditLog,
    Notification,
    RiskRule,
    StockMonitoringSnapshot,
    StockPaperBindingState,
    StockPaperRecoveryEvent,
    StockPaperRecoveryState,
    StockPaperModelBinding,
)
from app.models.stock_paper import (
    StockPaperAccount,
    StockPaperBrokerActivity,
    StockPaperEquitySnapshot,
    StockPaperFill,
    StockPaperOrder,
    StockPaperPosition,
)
from app.services.audit import lock_audit_chain, write_audit_log
from app.services.intraday_data import feed_status
from app.services.notifications import close_earlier_notices, create_notification, rewrite_alert
from app.services.pause_words import explain_pause
from app.services.risk_settings import lock_active_risk_rule
from app.services.stock_paper_ledger import (
    NONTERMINAL_ORDER_STATUSES,
    UNCERTAIN_ORDER_HALT_REASONS,
    UNFILLED_ENTRY_STATUSES,
    UNSUBMITTED_ORDER_GRACE,
    AlpacaPaperGateway,
    StockPaperError,
    StockPaperUnavailable,
    active_paper_account,
    active_paper_gateway,
    _event as ledger_event,
    _halt,
    _utc,
    broker_limit_price,
    broker_stop_coverage,
    dispatch_reserved_order,
    exit_cancel_targets,
    reconcile_stock_paper_account,
    regular_session_open,
    time_to_the_close,
    release_unsubmitted_reservation,
)
from app.services.holding_settlements import settlement_review
from app.services.stock_splits import split_review
from app.services.stock_training_jobs import (
    StockTrainingError,
    transition_stock_model_lifecycle,
)

logger = logging.getLogger(__name__)

UTC = timezone.utc
RECOVERY_COOLDOWN = timedelta(minutes=15)
HEARTBEAT_TIMEOUT = timedelta(minutes=10)
AUTOMATIC_RECOVERY_ACTOR = "stock_recovery_automation"
# Anyone else who pauses is an operator, and only an operator lifts that pause.
SYSTEM_PAUSE_ACTORS = frozenset({"stock_watchdog", "stock_monitor", AUTOMATIC_RECOVERY_ACTOR})


def _now() -> datetime:
    return datetime.now(UTC)


# A heartbeat written between a reader's clock read and its row read is a few
# seconds "ahead" of that reader; the watchdog paused recovery on exactly that
# race three times on 2026-10-29. Larger skews remain rejected.
HEARTBEAT_FUTURE_TOLERANCE = timedelta(seconds=30)


def _heartbeat_issue(observed: datetime | None, now: datetime, label: str) -> str | None:
    """Reject both stale and future-dated evidence as a readiness signal."""
    if observed is None:
        return f"{label} is missing"
    age = now - _utc(observed)
    if age < -HEARTBEAT_FUTURE_TOLERANCE:
        return f"{label} is future-dated"
    if age > HEARTBEAT_TIMEOUT:
        return f"{label} is stale"
    return None


def _canonical(value: Any) -> bytes:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), default=str).encode()


def _accounting_review_digest(account: StockPaperAccount, db: Session | None = None) -> str:
    evidence: dict[str, Any] = {"account": account.raw_payload or {}}
    if db is not None:
        evidence["positions"] = [
            row.raw_payload or {}
            for row in db.query(StockPaperPosition).filter_by(account_id=account.id).order_by(StockPaperPosition.symbol).all()
        ]
        evidence["fills"] = [
            row.raw_payload or {}
            for row in db.query(StockPaperFill).filter_by(account_id=account.id).order_by(StockPaperFill.broker_activity_id).all()
        ]
        evidence["activities"] = [
            row.raw_payload or {}
            for row in db.query(StockPaperBrokerActivity).filter_by(account_id=account.id).order_by(StockPaperBrokerActivity.broker_activity_id).all()
        ]
        evidence["orders"] = [
            row.raw_payload or {}
            for row in db.query(StockPaperOrder).filter_by(account_id=account.id).order_by(StockPaperOrder.client_order_id).all()
        ]
    return hashlib.sha256(_canonical(evidence)).hexdigest()


def _paper_research_policy_ready(db: Session) -> bool:
    """Allow recovery under the explicit paper-only cost policy.

    This is intentionally separate from ``accounting_verified`` and
    ``costs_known``.  Missing per-fill costs remain unknown; the policy only
    permits paper research execution after the broker status has independently
    confirmed the qualified, reconciled Alpaca paper venue.
    """
    from app.services.broker import stock_paper_broker_status

    policy = stock_paper_broker_status(db).get("paper_execution") or {}
    account = active_paper_account(db)
    if policy.get("ready"):
        return True

    # Recovery is the transition that clears a broker account's halted state.
    # Requiring ``paper_execution.ready`` here would require the account to be
    # reconciled before recovery can make it reconciled.  The remaining fields
    # are the independent evidence needed to admit the explicit research-only
    # cost policy while the account is halted.
    return bool(
        policy.get("policy_active")
        and policy.get("reconciliation_matched")
        and policy.get("venue_activation_authorized")
        and account is not None
        and not account.unexplained_residual
    )


def _state(db: Session, *, for_update: bool = True) -> StockPaperRecoveryState:
    statement = select(StockPaperRecoveryState).where(StockPaperRecoveryState.id == 1)
    if for_update:
        statement = statement.with_for_update()
    row = db.scalar(statement)
    if row is None:
        row = StockPaperRecoveryState(id=1, status="armed", flatten_policy="none", updated_by="system")
        db.add(row)
        db.flush()
    return row


class RecoveryAccountBusy(StockPaperError):
    """The account row is locked (usually by a 40-85 s broker reconciliation)."""


ACCOUNT_BUSY_REASON = ("Broker reconciliation holds the account; the automatic resume check "
                       "will run again on its next tick")


ACCOUNT_BUSY_WAIT_SECONDS = 50
ACCOUNT_BUSY_RETRY_SECONDS = 2


def retry_while_account_busy(db: Session, attempt: Callable[[], dict], *, seconds: float = ACCOUNT_BUSY_WAIT_SECONDS) -> dict:
    """Run one automatic resume check again until the account is free, for at most ``seconds``.

    "The next tick decides" was not enough: the minutely reconciliation of
    in-flight orders (a resting stop-loss is one) starts on the same beat tick
    as every automatic resume check, so each check met the lock and the bot
    stayed paused for hours. Every attempt starts afresh and checks every
    gate; between attempts no lock and no transaction is held.
    """
    deadline = time.monotonic() + seconds
    while True:
        result = attempt()
        if result.get("status") != "busy" or time.monotonic() >= deadline:
            return result
        db.rollback()
        time.sleep(ACCOUNT_BUSY_RETRY_SECONDS)


def _account_after_state(db: Session, *, wait: bool = True) -> StockPaperAccount | None:
    """The account row lock, taken after the recovery row's (the order every recovery path uses).

    ``wait=False`` is for the scheduled automatic resume paths. Reconciliation
    holds the account for the whole broker sync and updates the recovery row
    at its end. A resume check that held the recovery row while queued behind
    it closed a deadlock cycle, and the watchdog, queued on the recovery row
    in between, was the victim twice on 2026-11-10 ("watchdog evaluation
    failed"). Without waiting, the check gives way and runs again next tick.
    """
    if wait:
        return active_paper_account(db, for_update=True)
    from app.services.stock_paper_ledger import active_paper_broker_name

    query = db.query(StockPaperAccount).filter_by(broker=active_paper_broker_name(), archived_at=None)
    try:
        return query.with_for_update(nowait=True).one_or_none()
    except DBAPIError as exc:
        orig = getattr(exc, "orig", None)
        if getattr(orig, "sqlstate", None) == "55P03" or type(orig).__name__ == "LockNotAvailable":
            db.rollback()
            raise RecoveryAccountBusy(ACCOUNT_BUSY_REASON) from exc
        raise


def _event(
    db: Session,
    *,
    action: str,
    status: str,
    actor: str,
    reason: str,
    payload: dict | None = None,
) -> StockPaperRecoveryEvent:
    payload = payload or {}
    identity = {
        "action": action,
        "status": status,
        "actor": actor,
        "reason": reason,
        "payload": payload,
        "nonce": f"{_now().isoformat()}:{action}:{actor}",
    }
    row = StockPaperRecoveryEvent(
        action=action,
        status=status,
        actor=actor,
        reason=reason,
        event_sha256=hashlib.sha256(_canonical(identity)).hexdigest(),
        payload=payload,
    )
    db.add(row)
    return row


def _set_kill_switch(db: Session, enabled: bool) -> None:
    rule = lock_active_risk_rule(db)
    if rule:
        rule.value = (rule.value or {}) | {"kill_switch_enabled": enabled, "paper_only": True}


def _latest_switch_change(db: Session) -> AuditLog | None:
    """The newest kill-switch change that was not a pause or a resume (those write no such row)."""
    return (
        db.query(AuditLog)
        .filter(AuditLog.event_type == "safety_control", AuditLog.action == "set_kill_switch")
        .order_by(AuditLog.id.desc())
        .first()
    )


def _pauses_in_force(db: Session) -> list[StockPaperRecoveryEvent]:
    """Every pause since recovery was last tradable, oldest first."""
    cleared = (
        db.query(StockPaperRecoveryEvent.id)
        .filter(or_(
            StockPaperRecoveryEvent.action.in_(("resume", "automatic_restore")),
            and_(StockPaperRecoveryEvent.action == "automatic_resume", StockPaperRecoveryEvent.status == "revalidated"),
        ))
        .order_by(StockPaperRecoveryEvent.id.desc())
        .limit(1).scalar()
    ) or 0
    pauses = (
        db.query(StockPaperRecoveryEvent)
        .filter(StockPaperRecoveryEvent.action == "pause", StockPaperRecoveryEvent.id > cleared)
        .order_by(StockPaperRecoveryEvent.id)
        .all()
    )
    if pauses:
        return pauses
    latest = _latest_pause_event(db)
    return [latest] if latest is not None else []


OPERATOR_KILL_SWITCH_WAIT = ("The kill switch was turned on from the control room during this pause; "
                             "automatic resume leaves it on until an operator resets it")
OPERATOR_KILL_SWITCH_BEFORE_PAUSE = ("The kill switch was already on when this pause began; "
                                     "automatic resume leaves it on until an operator resets it")


def operator_hold(db: Session) -> str | None:
    """Why only an operator may lift the current halt, or ``None`` when an automatic resume may.

    Pauses pile up: the watchdog or the monitor pauses again while an
    operator's stop is on, and a pause sets the same kill switch the control
    room does.  Looking only at the newest pause let a system pause hide the
    operator's, and the automatic resume then lifted both.  So every pause
    since recovery was last tradable counts, and the switch belongs to an
    operator (unless the automatic drawdown action made the last change) when:

    * it was changed after the first of those pauses and the last change is "on"; or
    * it was already on when the first of them began.

    "The last change is on" alone is not enough: an operator's Resume, before
    it wrote its own row, left such a row behind for good.
    """
    db.flush()
    pauses = _pauses_in_force(db)
    for pause in pauses:
        if pause.actor not in SYSTEM_PAUSE_ACTORS:
            return f"Recovery was paused by {pause.actor}; only an operator's Resume lifts that"
    if not pauses:
        return None
    first = pauses[0]
    payload = first.payload or {}
    recorded = payload.get("switch_before_pause")
    latest = _latest_switch_change(db)
    if latest is not None and latest.status == "enabled" and (latest.payload or {}).get("source") == "portfolio_risk_actions":
        return None  # the automatic action writes only when the switch was off, so no operator's press is under it
    if latest is not None:
        # Recorded under the lock both sides take, so ids order them exactly.
        # A pause written before that record existed only has the two clocks.
        changed_since = (
            latest.id > recorded["last_change_audit_id"] if recorded
            else latest.created_at is not None and first.created_at is not None
            and _utc(latest.created_at) > _utc(first.created_at)
        )
        if changed_since:
            return OPERATOR_KILL_SWITCH_WAIT if latest.status == "enabled" else None
    if not (recorded["enabled"] if recorded else payload.get("prior_kill_switch")):
        return None
    return OPERATOR_KILL_SWITCH_BEFORE_PAUSE


def paused_with_stops_kept(db: Session) -> bool:
    """Whether no pause in force cancels orders or sells: each only stops new exposure and leaves stop-losses working.

    That is an operator's Halt and every pause of the app's own. "Cancel orders"
    and "Cancel and flatten" are operator pauses too, and they want no resting order.
    """
    def keeps_stops(pause: StockPaperRecoveryEvent) -> bool:
        payload = pause.payload or {}
        return bool(payload.get("stops_kept")) or (
            pause.actor in SYSTEM_PAUSE_ACTORS and payload.get("flatten_policy", "none") == "none")

    pauses = _pauses_in_force(db)
    return bool(pauses) and all(keeps_stops(pause) for pause in pauses)


def _chain_pause_context(db: Session, state: StockPaperRecoveryState, context: dict | None) -> dict | None:
    """A detector pause that lands while recovery is already halted joins that halt.

    Its own ``prior_status`` / ``prior_kill_switch`` would describe the halt it
    landed in (not tradable), so explained-halt auto-resume could never act on
    it: on 2026-11-06 watchdog pauses during the 03:00 monitor pause left the
    bot waiting for an operator although both causes had cleared.  The new
    pause instead records the chain of earlier pauses and inherits the first
    one's pre-pause state; ``classify_recovery_halt`` must then explain every
    pause in the chain, so nothing is resumed on the newest cause alone.
    """
    if not context or "prior_status" not in context or state.status not in HALTED_RECOVERY_STATUSES:
        return context
    previous = _latest_pause_event(db)
    if previous is None:
        return context
    earlier = previous.payload or {}
    return context | {
        "chained_pause_event_ids": [*earlier.get("chained_pause_event_ids", []), previous.id],
        "prior_status": earlier.get("prior_status"),
        "prior_kill_switch": earlier.get("prior_kill_switch"),
        "observed_prior_status": context.get("prior_status"),
        "observed_prior_kill_switch": context.get("prior_kill_switch"),
    }


def enter_stock_recovery(
    db: Session,
    *,
    reason: str,
    actor: str = "system",
    flatten_policy: str = "none",
    cooldown: timedelta = RECOVERY_COOLDOWN,
    context: dict | None = None,
) -> StockPaperRecoveryState:
    if not reason.strip():
        raise StockPaperError("Recovery requires a non-empty reason")
    if flatten_policy not in {"none", "positions"}:
        raise StockPaperError("Recovery flatten policy must be none or positions")
    now = _now()
    state = _state(db)
    context = _chain_pause_context(db, state, context)
    state.status = "cooldown"
    state.flatten_policy = flatten_policy
    state.cooldown_until = now + cooldown
    state.pause_reason = reason.strip()
    state.updated_by = actor
    state.updated_at = now
    account = active_paper_account(db, for_update=True)
    told = explain_pause(reason, account.halt_reason if account else None)
    if account:
        _halt(account, reason)
        ledger_event(db, account, "recovery_pause", "halted", reason, {"flatten_policy": flatten_policy})
    # After the account, which a reconciliation can hold for over a minute: a
    # switch written before that wait carried the rule as it was at the start.
    rule = lock_active_risk_rule(db)
    latest_change = _latest_switch_change(db)
    switch_before_pause = {
        "enabled": bool((rule.value or {}).get("kill_switch_enabled")) if rule else False,
        "last_change_audit_id": latest_change.id if latest_change else 0,
    }
    _set_kill_switch(db, True)
    _event(db, action="pause", status="cooldown", actor=actor, reason=reason, payload={"flatten_policy": flatten_policy, "cooldown_until": state.cooldown_until.isoformat(), **(context or {}), "switch_before_pause": switch_before_pause})
    write_audit_log(db, event_type="stock_recovery", action="pause", status="complete", message=reason, entity_type="stock_paper", payload={"flatten_policy": flatten_policy, "cooldown_until": state.cooldown_until.isoformat()})
    _recovery_entry_alert(db, actor=actor, reason=told)
    return state


OPERATOR_PAUSE_ATTEMPTS = 3


def enter_operator_pause(db: Session, **pause) -> StockPaperRecoveryState:
    """:func:`enter_stock_recovery` for a button, tried again if PostgreSQL kills it to break a deadlock.

    A pause holds the recovery row while it waits for the account, and a
    reconciliation that holds the account asks for that row for up to half a
    second.  PostgreSQL may end either one, and an operator's stop must not be
    the one that is lost.  Call it as the first step of the transaction: the
    failed attempt is rolled back whole.
    """
    for attempt in range(1, OPERATOR_PAUSE_ATTEMPTS + 1):
        try:
            return enter_stock_recovery(db, **pause)
        except DBAPIError as exc:
            if not is_deadlock(exc) or attempt == OPERATOR_PAUSE_ATTEMPTS:
                raise
            db.rollback()
            logger.warning("operator pause was a deadlock victim; trying again (attempt %s)", attempt)
    raise AssertionError("unreachable")


def _recovery_entry_alert(db: Session, *, actor: str, reason: str) -> None:
    """Every recovery entry reaches the external alert channel (deduplicated)."""
    from app.services.alert_delivery import queue_external_alert

    dedupe_key = f"stock_recovery:pause:{actor}"
    if actor == "stock_monitor":
        # The monitor keeps its own in-app notification; only alert externally.
        queue_external_alert(db, severity="critical", title="Stock paper trading paused",
                             message=reason, dedupe_key=dedupe_key)
        return
    existing = db.query(Notification).filter(
        Notification.source == "stock_recovery_pause",
        Notification.status == "open",
        Notification.title == f"Paper recovery entered by {actor}",
    ).first()
    if existing is not None:
        existing.message = reason
        queue_external_alert(db, severity="critical", title=existing.title, message=reason,
                             dedupe_key=dedupe_key, notification_id=existing.id)
        return
    create_notification(
        db, category="stock_recovery", severity="critical", source="stock_recovery_pause",
        title=f"Paper recovery entered by {actor}", message=reason, entity_type="stock_paper",
        payload={"actor": actor, "dedupe_key": dedupe_key},
    )


TRANSIENT_HEARTBEAT_RESTORABLE_STATUSES = frozenset({"armed", "resumable"})


def restore_after_transient_heartbeat_pause(db: Session, account: StockPaperAccount) -> bool:
    """Undo a watchdog pause caused only by late heartbeats, once fresh.

    The watchdog pauses recovery (cooldown, kill switch, halted account) when
    the broker reconciliation or monitor heartbeat is over ten minutes old. On
    a flat account a late heartbeat is an operations delay, not exposure risk,
    and requiring operator revalidation every time kept the bot paused all
    session. Restore the prior tradable state only when every one holds:

    * the newest pause came from the watchdog, for stale heartbeats only;
    * recovery was armed/resumable and the kill switch off before it;
    * no position is open and no order is in flight; and
    * both heartbeats are fresh again (the caller just reconciled).

    Anything else keeps the operator revalidation path. The caller
    (reconciliation) holds the account row lock and has already locked the
    recovery row without waiting for it
    (``stock_paper_ledger._recovery_row_without_waiting``), so the state read
    here is current and nothing below can wait on a pause that is waiting for
    the account.
    """
    now = _now()
    state = _state(db, for_update=False)
    if state.status not in {"cooldown", "paused"}:
        return False
    pause = (
        db.query(StockPaperRecoveryEvent)
        .filter(StockPaperRecoveryEvent.action == "pause")
        .order_by(StockPaperRecoveryEvent.id.desc())
        .first()
    )
    payload = (pause.payload or {}) if pause is not None else {}
    reasons = payload.get("heartbeat_reasons") or []
    if (
        pause is None
        or pause.actor != "stock_watchdog"
        # A chained pause joins an earlier halt; the explained-halt path, with
        # its full preflight, decides whether every cause in the chain cleared.
        or payload.get("chained_pause_event_ids")
        or payload.get("prior_status") not in TRANSIENT_HEARTBEAT_RESTORABLE_STATUSES
        or payload.get("prior_kill_switch") is not False
        or not reasons
        or not all(str(reason).endswith(" is stale") for reason in reasons)
    ):
        return False
    if db.query(StockPaperPosition).filter(
        StockPaperPosition.account_id == account.id, StockPaperPosition.quantity != 0,
    ).count():
        return False
    if db.query(StockPaperOrder).filter(
        StockPaperOrder.account_id == account.id,
        StockPaperOrder.status.in_(NONTERMINAL_ORDER_STATUSES),
        # Resting broker exits (bracket/OCO legs, re-armed stops) protect open
        # positions by design; only entries and app-side sells are in flight.
        StockPaperOrder.leg_role.is_(None),
    ).count():
        return False
    if _heartbeat_issue(account.last_reconciled_at, now, "broker reconciliation heartbeat") or _heartbeat_issue(
        state.last_monitor_heartbeat_at, now, "continuous monitor heartbeat"
    ):
        return False
    lock_audit_chain(db)  # an operator's press now waits for this decision, or has been made and is seen
    if operator_hold(db) is not None:
        return False
    state.status = payload["prior_status"]
    state.cooldown_until = None
    state.pause_reason = None
    state.updated_by = "stock_reconciler"
    state.updated_at = now
    _set_kill_switch(db, False)
    reason = "Transient heartbeat pause cleared by fresh evidence on a flat account; prior state restored"
    _event(
        db,
        action="automatic_restore",
        status=state.status,
        actor="stock_reconciler",
        reason=reason,
        payload={"pause_event_id": pause.id, "heartbeat_reasons": reasons},
    )
    write_audit_log(
        db, event_type="stock_recovery", action="automatic_restore", status="complete",
        message=reason, entity_type="stock_paper", payload={"pause_event_id": pause.id, "restored_status": state.status},
    )
    return True


# --- Explained-halt auto-resume -------------------------------------------
#
# A halt whose cause is an explained technical condition resumes without an
# operator once the cooldown has elapsed and the same evidence a human resume
# needs is fresh and clean.  Every other halt keeps the operator path.

AUTO_RESUME_ACTOR = "stock_explained_halt_automation"
EXPLAINED_HALT_CLASSES = {
    "stale_heartbeat": "Worker, monitor, or reconciliation heartbeat went stale",
    "transient_broker": "Transient broker/transport error that later reconciled clean",
    "feed_gap_repaired": "Market-data freshness gap that has since been repaired",
    "risk_drawdown_reset": "Daily drawdown pause whose session window has reset",
}
# Persistent monitor breach keys that map to an explained class.  Model,
# execution-divergence, exposure, and concentration breaches are not here and
# therefore always require an operator.
MONITOR_KEY_CLASSES = {
    "health.worker_scheduler": "stale_heartbeat",
    "health.broker": "transient_broker",
    "health.reconciliation": "transient_broker",
    "data.freshness_provenance": "feed_gap_repaired",
    "risk.daily_loss": "risk_drawdown_reset",
}
TRANSIENT_PROVIDER_HALT_REASON = "Alpaca paper broker is unavailable or returned invalid data"
BAD_FILL_HINT = ("Orders of the last seven days were filled clearly worse than expected (System, Monitoring names the worst). "
                 "Look at them, then press Resume: that lifts the pause")
AUTOMATED_PAUSE_ACTORS = frozenset({"stock_monitor", "stock_watchdog"})
HALTED_RECOVERY_STATUSES = frozenset({"cooldown", "paused", "revalidation_required"})


def _cooldown_text(state: StockPaperRecoveryState) -> str:
    """For a person: the UTC timestamp shown here read as hours later than it was. Rounded up to the minute."""
    from app.services.intraday_data import NY

    until = (_utc(state.cooldown_until) + timedelta(seconds=59)).astimezone(NY)
    return f"Recovery cooldown remains active until {until:%H:%M} ET on {until:%-d %B}"


def _ny_date(value: datetime):
    from app.services.intraday_data import NY

    return _utc(value).astimezone(NY).date()


def _latest_pause_event(db: Session) -> StockPaperRecoveryEvent | None:
    return (
        db.query(StockPaperRecoveryEvent)
        .filter(StockPaperRecoveryEvent.action == "pause")
        .order_by(StockPaperRecoveryEvent.id.desc())
        .first()
    )


def _pause_classes(pause: StockPaperRecoveryEvent) -> tuple[set[str] | None, str]:
    """Explained classes of one automated pause, or ``(None, why)`` when it is not explained."""
    payload = pause.payload or {}
    if pause.actor == "stock_watchdog":
        reasons = payload.get("heartbeat_reasons") or []
        if not reasons or not all(str(reason).endswith(" is stale") for reason in reasons):
            return None, "Watchdog pause includes missing or future-dated evidence"
        return {"stale_heartbeat"}, ""
    if pause.actor == "stock_monitor":
        keys = [str(key) for key in payload.get("monitor_breach_keys") or []]
        unknown = sorted(key for key in keys if key not in MONITOR_KEY_CLASSES)
        if not keys or unknown:
            return None, "Monitoring breach is not an explained technical condition: " + (", ".join(unknown) or "unrecorded")
        return {MONITOR_KEY_CLASSES[key] for key in keys}, ""
    return None, f"Pause by {pause.actor} requires operator revalidation"


def classify_recovery_halt(
    db: Session,
    *,
    state: StockPaperRecoveryState | None = None,
    account: StockPaperAccount | None = None,
    now: datetime | None = None,
) -> dict:
    """Classify the current halt as explained-technical or operator-only.

    Pure read: never mutates.  ``explained`` is true only when the newest
    pause came from an automated detector for an explained class, recovery was
    tradable with the kill switch off beforehand, and the account carries no
    halt reason outside that class (residuals, ambiguous orders, incomplete
    pagination, drift, corporate actions and manual halts are never explained).
    """
    now = now or _now()
    state = state or _state(db, for_update=False)
    if account is None:
        account = active_paper_account(db)
    if state.status not in HALTED_RECOVERY_STATUSES:
        reason = "Recovery is not halted"
        if account is not None and account.status == "halted":
            # Two separate locks: this one is open, the account's own is not.
            reason = f"Recovery is not paused, but the account itself is halted: {account.halt_reason or 'no reason recorded'}"
        return {"halted": False, "explained": False, "class": None, "reason": reason}
    pause = _latest_pause_event(db)
    payload = (pause.payload or {}) if pause else {}
    base = {
        "halted": True,
        "explained": False,
        "class": None,
        "pause_event_id": pause.id if pause else None,
        "pause_actor": pause.actor if pause else None,
        "paused_at": _utc(pause.created_at).isoformat() if pause and pause.created_at else None,
    }

    def unexplained(reason: str) -> dict:
        return base | {"reason": reason}

    if pause is None:
        return unexplained("No recorded pause explains the halt")
    if state.accounting_review_required or (account is not None and account.unexplained_residual):
        return unexplained("An unexplained accounting residual requires operator review")
    if pause.actor not in AUTOMATED_PAUSE_ACTORS:
        # Said first: a pause by hand carries no prior state, and naming that instead reads like a fault.
        return unexplained(_pause_classes(pause)[1])
    if payload.get("prior_status") not in TRANSIENT_HEARTBEAT_RESTORABLE_STATUSES or payload.get("prior_kill_switch") is not False:
        return unexplained("Recovery was not tradable with the kill switch off before the pause")
    chained_ids = [int(value) for value in payload.get("chained_pause_event_ids") or []]
    chain = [pause]
    if chained_ids:
        earlier = {row.id: row for row in db.query(StockPaperRecoveryEvent).filter(
            StockPaperRecoveryEvent.id.in_(chained_ids), StockPaperRecoveryEvent.action == "pause").all()}
        if len(earlier) != len(set(chained_ids)):
            return unexplained("An earlier pause in this halt is missing")
        chain += [earlier[event_id] for event_id in chained_ids]
        base["chained_pause_event_ids"] = chained_ids
    classes: set[str] = set()
    waiting_drawdown = False
    for item in chain:
        item_classes, why = _pause_classes(item)
        if item_classes is None:
            return unexplained(why if item is pause else f"Earlier pause {item.id}: {why}")
        classes |= item_classes
        if "risk_drawdown_reset" in item_classes and item.created_at and _ny_date(now) <= _ny_date(item.created_at):
            waiting_drawdown = True
    if waiting_drawdown:
        return base | {
            "class": "+".join(sorted(classes)),
            "reason": "Daily drawdown window has not reset; waiting for the next New York session",
            "explained": True,
            "waiting": True,
        }
    if account is not None and account.status == "halted":
        halt_reason = account.halt_reason or ""
        allowed = {
            *(item.reason or "" for item in chain),
            state.pause_reason or "",
            TRANSIENT_PROVIDER_HALT_REASON,
        }
        if halt_reason not in allowed and not halt_reason.startswith("Independent watchdog:"):
            return unexplained(f"Account halt is not an explained technical condition: {halt_reason or 'unrecorded'}")
    return base | {
        "explained": True,
        "class": "+".join(sorted(classes)),
        "reason": "; ".join(EXPLAINED_HALT_CLASSES[name] for name in sorted(classes)),
    }


def _last_auto_resume_event(db: Session) -> StockPaperRecoveryEvent | None:
    return (
        db.query(StockPaperRecoveryEvent)
        .filter(StockPaperRecoveryEvent.action == "automatic_resume",
                StockPaperRecoveryEvent.actor == AUTO_RESUME_ACTOR)
        .order_by(StockPaperRecoveryEvent.id.desc())
        .first()
    )


def _record_auto_resume_outcome(
    db: Session, *, status: str, reason: str, classification: dict,
) -> None:
    """Record a non-resume outcome once per distinct pause/status/reason."""
    last = _last_auto_resume_event(db)
    pause_id = classification.get("pause_event_id")
    repeated = last is not None and last.status == status and last.reason == reason and (
        (last.payload or {}).get("pause_event_id") == pause_id
    )
    if repeated and status != "needs_operator":
        return
    if not repeated:
        _event(db, action="automatic_resume", status=status, actor=AUTO_RESUME_ACTOR, reason=reason,
               payload={"pause_event_id": pause_id, "halt_class": classification.get("class")})
    if status == "needs_operator":
        existing = db.query(Notification).filter(
            Notification.source == AUTO_RESUME_ACTOR,
            Notification.status == "open",
            Notification.entity_type == "stock_paper",
        ).first()
        from app.core.config import settings

        # Auto-revalidation lifts a pause the system made itself once its checks are clear.
        account = active_paper_account(db)
        ends_by_itself = (settings.paper_auto_revalidation_enabled and not settings.allow_live_trading
                          and pause_id is not None and operator_hold(db) is None
                          and not (account and account.unexplained_residual)
                          and (not _state(db).accounting_review_required or _paper_research_policy_ready(db)))
        title = "Paper trading paused until its checks are clear" if ends_by_itself else "Paper halt needs an operator"
        message = (f"{reason}. Trading resumes by itself once every check is clear. "
                   "To keep it stopped, press Kill Switch, also when it is already on."
                   if ends_by_itself else f"Automatic resume is not permitted: {reason}")
        if existing is not None:
            if not repeated or existing.title != title:
                # The open alert says what is true now: a cash difference can appear after it was written.
                rewrite_alert(db, existing, title=title, message=message)
        elif not repeated:
            create_notification(
                db, category="stock_recovery", severity="critical", source=AUTO_RESUME_ACTOR, title=title, message=message,
                entity_type="stock_paper",
                payload={"pause_event_id": pause_id, "dedupe_key": f"auto_resume:needs_operator:{pause_id}"},
            )


# A reservation is committed before its broker POST; if a dispatch gate then
# refuses (stale snapshot, pause, session end) it stays "reserved" with no
# broker order. Paused cycles never dispatch it, so it blocked every resume
# path indefinitely. Older than this it is released; it never reached Alpaca.
ORPHAN_RESERVATION_AGE = timedelta(minutes=5)


def in_flight_orders(db: Session, account: StockPaperAccount, now: datetime) -> list[StockPaperOrder]:
    """Entries and app-side sells still in flight, after releasing orphaned reservations.

    Resting broker exits (bracket/OCO legs, re-armed stops) protect open
    positions by design and are not in flight.
    """
    rows = db.query(StockPaperOrder).filter(
        StockPaperOrder.account_id == account.id,
        StockPaperOrder.status.in_(NONTERMINAL_ORDER_STATUSES),
        StockPaperOrder.leg_role.is_(None),
    ).order_by(StockPaperOrder.id).all()
    orphan_ids = [
        row.id for row in rows
        if row.status == "reserved" and row.submission_attempted_at is None and not row.broker_order_id
        and row.created_at is not None and now - _utc(row.created_at) >= ORPHAN_RESERVATION_AGE
    ]
    released: set[int] = set()
    if orphan_ids:
        # Lock them, skipping any a dispatch holds right now (it may be about
        # to POST); a released row makes a later dispatch return without one.
        for order in db.query(StockPaperOrder).filter(StockPaperOrder.id.in_(orphan_ids)).with_for_update(
            skip_locked=True
        ).all():
            if order.status != "reserved" or order.submission_attempted_at is not None or order.broker_order_id:
                continue
            order.status = "cancelled"
            order.reserved_cash = Decimal("0")
            released.add(order.id)
            ledger_event(db, account, "order_reservation", "released",
                         "Orphaned reservation never reached the broker; released before resume",
                         {"client_order_id": order.client_order_id, "order_id": order.id})
    return [row for row in rows if row.id not in released]


def describe_orders(rows: list[StockPaperOrder], limit: int = 5) -> str:
    """Stable summary (no ages) so repeated waits record one event, not one per run."""
    text = ", ".join(f"#{row.id} {row.side} {row.symbol} {row.status}" for row in rows[:limit])
    return text + (f" and {len(rows) - limit} more" if len(rows) > limit else "")


def attempt_explained_halt_auto_resume(db: Session, *, now: datetime | None = None) -> dict:
    """Resume an explained technical halt once every human-resume gate passes.

    Gates (identical evidence to ``resume_stock_paper_after_revalidation``):
    cooldown elapsed; a clean broker reconciliation after the pause with a
    fresh heartbeat; complete accounting (or the explicit paper research cost
    policy); no unexplained residual; no in-flight orders (open positions are
    allowed); and fresh, clear monitoring generated after the pause.
    """
    from app.core.config import settings

    now = now or _now()
    if not settings.paper_auto_resume_enabled:
        return {"status": "disabled"}
    if db.scalar(select(StockPaperRecoveryState.status).where(StockPaperRecoveryState.id == 1)) not in HALTED_RECOVERY_STATUSES:
        # Before any lock: on a normal day there is nothing to resume and nothing to wait for.
        return {"status": "not_halted"}
    state = _state(db)
    try:
        account = _account_after_state(db, wait=False)
    except RecoveryAccountBusy as exc:
        return {"status": "busy", "reason": str(exc)}
    classification = classify_recovery_halt(db, state=state, account=account, now=now)
    if not classification["halted"]:
        return {"status": "not_halted"}
    if not classification["explained"]:
        _record_auto_resume_outcome(db, status="needs_operator", reason=classification["reason"],
                                    classification=classification)
        db.commit()
        return {"status": "needs_operator", "reason": classification["reason"], "classification": classification}

    def wait(reason: str) -> dict:
        _record_auto_resume_outcome(db, status="waiting", reason=reason, classification=classification)
        db.commit()
        return {"status": "waiting", "reason": reason, "classification": classification}

    if classification.get("waiting"):
        return wait(classification["reason"])
    if state.cooldown_until and _utc(state.cooldown_until) > now:
        return wait(_cooldown_text(state))
    if account is None:
        return wait("Stock paper account is not initialized")
    pause_at = _utc(datetime.fromisoformat(classification["paused_at"])) if classification.get("paused_at") else None
    if account.reconciliation_required or _heartbeat_issue(account.last_reconciled_at, now, "broker reconciliation heartbeat"):
        return wait("A fresh, clean broker reconciliation is required")
    if pause_at and (account.last_reconciled_at is None or _utc(account.last_reconciled_at) <= pause_at):
        return wait("Broker reconciliation has not run cleanly since the pause")
    research_policy_ready = _paper_research_policy_ready(db)
    if account.activity_contract == "alpaca-activities-v2" and (
        (not account.accounting_verified or not account.costs_known) and not research_policy_ready
    ):
        return wait("Complete broker accounting, including known costs, is required")
    in_flight = in_flight_orders(db, account, now)
    if in_flight:
        return wait("In-flight orders must be terminal before automatic resume: " + describe_orders(in_flight))
    okay, monitoring_reason = _fresh_monitoring_is_clear(db, now)
    if not okay:
        if _fresh_monitoring_is_clear(db, now, by_person=True)[0]:
            # Everything else is well again and waiting would take up to a week.
            reason = f"{monitoring_reason}. {BAD_FILL_HINT}"
            _record_auto_resume_outcome(db, status="needs_operator", reason=reason, classification=classification)
            db.commit()
            return {"status": "needs_operator", "reason": reason, "classification": classification}
        return wait(monitoring_reason)
    lock_audit_chain(db)  # an operator's press now waits for this decision, or has been made and is seen
    hold = operator_hold(db)
    if hold is not None:
        return wait(hold)
    open_positions = db.query(StockPaperPosition).filter(
        StockPaperPosition.account_id == account.id, StockPaperPosition.quantity != 0,
    ).count()
    _record_monitoring_preflight_result(
        db, actor=AUTO_RESUME_ACTOR, status="clear", reason=monitoring_reason, now=now,
        payload={"halt_class": classification["class"]},
    )
    prior_halt_reason = account.halt_reason
    state.status = "resumable"
    state.last_revalidation_at = now
    state.updated_by = AUTO_RESUME_ACTOR
    state.pause_reason = None
    state.cooldown_until = None
    _set_kill_switch(db, False)
    account.status, account.halt_reason, account.reconciliation_required = "reconciled", None, False
    reason = (
        f"Explained technical halt ({classification['class']}) auto-resumed after cooldown with fresh "
        "clean monitoring, reconciliation, and accounting"
    )
    evidence = {
        "halt_class": classification["class"],
        "pause_event_id": classification["pause_event_id"],
        "pause_actor": classification["pause_actor"],
        "paused_at": classification["paused_at"],
        "monitoring_at": now.isoformat(),
        "reconciled_at": _utc(account.last_reconciled_at).isoformat() if account.last_reconciled_at else None,
        "cost_policy": "research_only" if research_policy_ready else "verified_all_in",
        "all_in_costs_verified": bool(account.accounting_verified and account.costs_known),
        "open_positions": open_positions,
        "flat": open_positions == 0,
        "prior_halt_reason": prior_halt_reason,
    }
    _event(db, action="automatic_resume", status="revalidated", actor=AUTO_RESUME_ACTOR, reason=reason, payload=evidence)
    ledger_event(db, account, "automatic_resume", "reconciled", reason, evidence)
    write_audit_log(db, event_type="stock_recovery", action="automatic_resume", status="revalidated",
                    message=reason, entity_type="stock_paper", payload={"actor": AUTO_RESUME_ACTOR, **evidence})
    for notification in db.query(Notification).filter(
        Notification.source.in_((AUTO_RESUME_ACTOR, "stock_recovery_pause")), Notification.status == "open",
    ).all():
        notification.status = "resolved"
        notification.resolved_at = now.replace(tzinfo=None)
        notification.updated_at = now.replace(tzinfo=None)
    close_earlier_notices(db, "stock_explained_halt_resume")
    create_notification(
        db, category="stock_recovery", severity="info", source="stock_explained_halt_resume",
        title="Paper trading auto-resumed", message=reason, entity_type="stock_paper", payload=evidence,
    )
    db.commit()
    return {"status": "resumed", "reason": reason, "classification": classification, "evidence": evidence}


def auto_resume_projection(db: Session, *, limit: int = 10) -> dict:
    """Read-only auto-resume policy, current classification, and history."""
    from app.core.config import settings

    history = (
        db.query(StockPaperRecoveryEvent)
        .filter(StockPaperRecoveryEvent.action.in_(("automatic_resume", "automatic_restore")))
        .order_by(StockPaperRecoveryEvent.id.desc())
        .limit(limit)
        .all()
    )
    current = classify_recovery_halt(db, state=_state(db, for_update=False))
    if current["explained"]:
        hold = operator_hold(db)
        if hold is not None:
            current |= {"explained": False, "reason": hold}
    return {
        "enabled": settings.paper_auto_resume_enabled,
        "classes": EXPLAINED_HALT_CLASSES,
        "operator_only": [
            "unexplained accounting residual",
            "ambiguous order outcome or unresolved broker order",
            "incomplete broker pagination or other reconciliation failure",
            "position drift, corporate action, or manual/operator halt",
            "model, execution, exposure, or concentration breach",
        ],
        "current": current,
        "history": [
            {
                "id": event.id, "action": event.action, "status": event.status, "actor": event.actor,
                "reason": event.reason, "payload": event.payload,
                "created_at": event.created_at.isoformat() if event.created_at else None,
            }
            for event in history
        ],
    }


def record_stock_monitor_heartbeat(db: Session, *, observed_at: datetime | None = None) -> None:
    state = _state(db)
    state.last_monitor_heartbeat_at = observed_at or _now()
    state.updated_by = "stock_monitor"


def record_stock_watchdog_heartbeat(db: Session, *, status: str, details: dict | None = None) -> None:
    state = _state(db)
    now = _now()
    state.last_watchdog_heartbeat_at = now
    state.updated_by = "stock_watchdog"
    _event(db, action="watchdog_heartbeat", status=status, actor="stock_watchdog", reason="Independent watchdog evaluation", payload=details or {})


FLATTEN_INCOMPLETE_REASON = "Recovery flattening did not complete for every position"
UNFINISHED_CANCEL_HINT = (
    "Press Cancel and flatten again to sell the rest, or Cancel orders to keep the positions; "
    "Resume is available once one of them finishes and the cooldown ends.")
FLATTEN_WORKING_REASON = "Recovery sells are at the broker and not filled yet; the positions are still held"


def _recovery_order(
    db: Session,
    account: StockPaperAccount,
    position: StockPaperPosition,
    quantity: Decimal,
) -> StockPaperOrder:
    """Reserve one new sell of ``quantity`` shares of the position. The caller holds the account row.

    Every attempt gets its own client order id. The id used to be the symbol
    and quantity only, so a second click found the first click's cancelled or
    rejected order, sent nothing and reported it as flattened. The id is random,
    not counted: a ledger that misses an earlier attempt would count to its id
    again, the broker would refuse it, and the lookup by id would report that
    earlier order's fill as this one's.
    """
    if not position.current_price or position.current_price <= 0:
        raise StockPaperError("no current broker price")
    order = StockPaperOrder(
        account_id=account.id,
        client_order_id=f"sp-{uuid4().hex}",
        symbol=position.symbol,
        side="sell",
        quantity=quantity,
        order_type="limit",
        time_in_force="day",
        # The row must equal the order the broker holds: dispatch rounds to a
        # valid tick, and reconciliation halts on a limit that differs.
        limit_price=broker_limit_price("sell", position.current_price),
        reserved_cash=Decimal("0"),
        status="reserved",
        source="recovery_flatten",
    )
    db.add(order)
    db.flush()
    ledger_event(db, account, "recovery_flatten_reservation", "reserved", "Recovery flatten reservation", {"order_id": order.id, "symbol": order.symbol, "quantity": str(order.quantity)})
    return order


def _flatten_needs(positions: int) -> timedelta:
    """How long a flatten may take. Measured: about 20 seconds for one holding and 80 for fourteen, at 0.1 s per query."""
    return timedelta(seconds=30 + 6 * positions)


def _flatten_account_blocker(account: StockPaperAccount) -> str | None:
    """Why nothing in this account can be sold right now, or None."""
    if account.unexplained_residual:
        return "the account has an unexplained cash or position difference"
    if account.reconciliation_required and account.halt_reason not in UNCERTAIN_ORDER_HALT_REASONS:
        return f"the broker account could not be reconciled: {account.halt_reason}"
    return None


def _flatten_blocker(db: Session, account: StockPaperAccount, symbol: str, now: datetime) -> str | None:
    """Why ``symbol`` must not be sold right now, or None."""
    blocked = _flatten_account_blocker(account)
    if blocked:
        return blocked
    if not regular_session_open(now):
        return "nothing can be sold outside the regular market session"
    rows = db.query(StockPaperOrder).filter_by(account_id=account.id, symbol=symbol).order_by(StockPaperOrder.id).all()
    live = [row for row in rows if row.status in NONTERMINAL_ORDER_STATUSES]
    if live:
        return f"an earlier order is not confirmed closed at the broker: {describe_orders(live)}"
    for row in rows:
        # A repeated click marks an order without a broker id cancelled here,
        # but its POST may have arrived and not be listed yet.
        if (
            row.side == "sell" and row.status == "cancelled" and not row.broker_order_id
            and row.submission_attempted_at is not None
            and now - _utc(row.submission_attempted_at) < UNSUBMITTED_ORDER_GRACE
        ):
            return (f"the outcome of sell order #{row.id} is still unknown, and selling again could sell the same "
                    f"shares twice; retry after {int(UNSUBMITTED_ORDER_GRACE.total_seconds() // 60)} minutes")
    return None


def _broker_holdings(gateway: AlpacaPaperGateway) -> dict[str, Decimal]:
    """Shares the broker reports right now, per symbol. A short is negative."""
    return _holdings_of(gateway.positions())


def _holding_left_out(gateway: AlpacaPaperGateway, symbol: str) -> Decimal:
    """Shares of a symbol that the broker's list of holdings does not name.

    A list that came back short looks exactly like a sale: the flatten then
    said "no longer held" about shares that were still there. Asked for one
    symbol, the broker answers that it holds none, or how many.
    """
    ask = getattr(gateway, "position", None)
    row = ask(symbol) if ask is not None else None
    return _holdings_of([row])[symbol] if row is not None else Decimal("0")


def _holdings_of(rows: list[dict]) -> dict[str, Decimal]:
    if not isinstance(rows, list):
        raise StockPaperError("the broker returned an invalid list of holdings")
    holdings: dict[str, Decimal] = {}
    for row in rows:
        symbol = str(row.get("symbol") or "").strip().upper()
        try:
            quantity = Decimal(str(row.get("qty")))
        except InvalidOperation as exc:
            raise StockPaperError(f"the broker returned no valid quantity for {symbol or 'a holding'}") from exc
        if not symbol or not quantity.is_finite():
            raise StockPaperError("the broker returned an invalid holding")
        holdings[symbol] = holdings.get(symbol, Decimal("0")) + quantity
    return holdings


def _flatten_position(db: Session, account_id: int, symbol: str, gateway: AlpacaPaperGateway) -> dict | None:
    """Reserve and send one sell. Never raises: a failure is this position's own result.

    The ledger's quantity can be older than its orders: a reconciliation reads
    the positions first and the orders after them, so a stop that fills in
    between leaves the shares in the ledger next to a closed order. Selling
    from the ledger then opened a short. The broker is asked again here, once
    every order in the symbol is confirmed closed and nothing can change it,
    and never more than it reports is sold.
    """
    order_id, quantity, reason, held, buys = None, None, None, None, []
    try:
        account = db.query(StockPaperAccount).filter_by(id=account_id).with_for_update().one()
        position = db.query(StockPaperPosition).filter_by(account_id=account_id, symbol=symbol).with_for_update().one_or_none()
        if position is None or position.quantity <= 0:
            db.commit()
            return None
        quantity = position.quantity
        # Not in the ledger's quantity yet, so this sell does not cover them.
        buys = [row.id for row in _unanswered_buys(db, account_id, _now()) if row.symbol == symbol]
        reason = _flatten_blocker(db, account, symbol, _now())
        if reason is None:
            holdings = _broker_holdings(gateway)
            held = holdings[symbol] if symbol in holdings else _holding_left_out(gateway, symbol)
            if held > 0:
                quantity = min(quantity, held)
                order_id = _recovery_order(db, account, position, quantity).id
            elif held < 0:
                reason = f"the broker reports {_number(-held)} shares sold short; this needs a manual check at the broker"
        db.commit()
        if order_id is not None:
            dispatch_reserved_order(db, order_id, gateway=gateway)
    except Exception as exc:  # the other positions must still be sold
        db.rollback()
        reason = str(exc) if isinstance(exc, StockPaperError) else f"unexpected error ({exc.__class__.__name__})"
        if not isinstance(exc, StockPaperError):
            logger.exception("recovery flatten of %s failed", symbol)
    order = None
    try:
        order = db.get(StockPaperOrder, order_id, populate_existing=True) if order_id is not None else None
        if order is not None and order.status == "reserved":
            # Refused before the broker saw it. Left reserved it would block
            # every resume, and could be dispatched later at an old price.
            order = release_unsubmitted_reservation(db, order_id, f"Recovery flatten was not sent: {reason}")
    except Exception:
        db.rollback()
        logger.exception("recovery flatten of %s could not read back its order", symbol)
        reason = reason or "the order could not be read back"
    return {
        "symbol": symbol,
        "quantity": quantity,
        "order_id": order.id if order is not None else None,
        "client_order_id": order.client_order_id if order is not None else None,
        "sent": bool(order is not None and order.submission_attempted_at is not None),
        "order_status": order.status if order is not None else None,
        "reason": reason,
        "broker_held": held,  # when it was sold; None when the broker was not asked
        "unanswered_buys": buys,
    }


def _vanished_holdings(db: Session, account_id: int, gateway: AlpacaPaperGateway, *, skip: set[str]) -> list[dict]:
    """Holdings the broker's list left out before the sells began, which the ledger now shows as zero.

    Nothing can be sold while the account has this difference, but the stops
    are cancelled by now, so a holding that is still there must be named. The
    fills say what should be held; the broker is asked about each one.
    """
    account = db.get(StockPaperAccount, account_id)
    if not account.unexplained_residual:
        db.commit()
        return []
    # What the app started with, and every fill since.
    from app.services.stock_splits import baseline_with_accepted

    baseline = baseline_with_accepted(db, account) if isinstance(account.activity_baseline, dict) else {}
    counted = {str(row.get("id")) for row in baseline.get("activities") or []}
    owned = {symbol: Decimal(str(quantity)) for symbol, quantity in (baseline.get("positions") or {}).items()}
    for fill in db.query(StockPaperFill).filter_by(account_id=account_id):
        if fill.broker_activity_id not in counted:
            owned[fill.symbol] = owned.get(fill.symbol, Decimal("0")) + (fill.quantity if fill.side == "buy" else -fill.quantity)
    listed = {row.symbol for row in db.query(StockPaperPosition).filter(
        StockPaperPosition.account_id == account_id, StockPaperPosition.quantity != 0)}
    db.commit()  # no transaction while the broker answers
    rows = []
    for symbol, quantity in sorted(owned.items()):
        if quantity <= 0 or symbol in listed or symbol in skip:
            continue
        try:
            held = _holding_left_out(gateway, symbol)
            if held == 0:
                continue  # the broker confirms it: gone, not forgotten
            quantity, reason = held, "the broker's list of holdings leaves it out, but asked about it the broker still holds it"
        except Exception as exc:
            reason = ("the broker's list of holdings leaves it out, and asking about it failed: "
                      + (str(exc) if isinstance(exc, StockPaperError) else exc.__class__.__name__))
        rows.append({"symbol": symbol, "quantity": quantity, "order_id": None, "client_order_id": None, "sent": False,
                     "order_status": None, "reason": reason, "broker_held": None, "unanswered_buys": []})
    return rows


def _flatten_outcome(row: dict, gateway: AlpacaPaperGateway) -> None:
    """Add what the broker now says about one position's sell. Read-only."""
    sold = Decimal("0")
    if row["broker_held"] == 0:
        row |= {"outcome": "already_closed", "quantity_sold": sold, "order_open": False,
                "reason": "an earlier order sold it before this one was sent"}
        return
    if row["sent"] and row["order_status"] != "rejected":
        try:
            raw = gateway.order_by_client_id(row["client_order_id"])
            if raw:
                row["order_status"] = str(raw.get("status") or row["order_status"])
                sold = Decimal(str(raw.get("filled_qty") or 0))
        except Exception as exc:  # reported as sent; the next reconciliation reads the fill
            logger.warning("recovery flatten status of %s unavailable: %s", row["symbol"], exc.__class__.__name__)
    quantity, status = row["quantity"], row["order_status"]
    working = status in NONTERMINAL_ORDER_STATUSES and status != "unknown"
    if quantity is not None and sold >= quantity:
        outcome = "sold"
    elif sold > 0:
        outcome = "partly_sold"
    elif status in {"unknown", "submitting"}:
        outcome = "unknown"
        row["reason"] = row["reason"] or "the broker did not confirm the order"
    elif row["sent"] and (working or status == "filled"):
        outcome = "submitted"
    else:
        outcome = "not_sold"
        row["reason"] = row["reason"] or f"the broker order ended as {status}"
    row["outcome"] = outcome
    row["quantity_sold"] = sold
    row["order_open"] = bool(row["sent"] and working)


FLATTEN_DONE = frozenset({"sold", "already_closed"})


def _number(value: Decimal | None) -> str:
    return "?" if value is None else format(value.normalize(), "f")


def _flatten_summary(rows: list[dict]) -> str:
    """One plain sentence per outcome: what was sold and what was not."""
    if not rows:
        return "No open positions to sell."
    parts = []

    def add(label: str, outcome: str, text) -> None:
        chosen = [text(row) for row in rows if row["outcome"] == outcome]
        if chosen:
            parts.append(f"{label}: {', '.join(chosen)}.")

    def held(row: dict) -> str:
        return f"{row['symbol']} {_number(row['quantity'])}"

    add("Sold", "sold", held)
    add("No longer held, an earlier stop or sell filled first", "already_closed", held)
    add("Partly sold", "partly_sold", lambda row: (
        f"{row['symbol']} {_number(row['quantity_sold'])} of {_number(row['quantity'])} "
        f"({'the rest is still for sale' if row['order_open'] else 'the rest is no longer for sale'})"))
    add("Sell order at the broker, not filled yet", "submitted", held)
    add("Outcome unknown", "unknown", lambda row: f"{held(row)} ({row['reason']})")
    add("NOT sold", "not_sold", lambda row: f"{held(row)} ({row['reason']})")
    unsold = [row for row in rows if row["outcome"] not in FLATTEN_DONE]
    bare = [row["symbol"] for row in unsold if not row["stop_active"]]
    if bare:
        parts.append(f"No stop at the broker protects: {', '.join(bare)}.")
    if unsold:
        parts.append("Cancel and flatten can be pressed again: it replaces open sells and retries the rest.")
    return " ".join(parts)


def _bought_meanwhile(rows: list[dict], holdings: dict[str, Decimal]) -> dict[str, Decimal]:
    """Shares no sell of this flatten covered, given each position's result and the holdings after the sells.

    A position is compared with what the broker held at its own sell, not with
    what should be left now: holdings that lag a fill must not look like a buy.
    """
    zero, bought = Decimal("0"), {}
    listed = {row["symbol"]: row for row in rows}
    for symbol in sorted(set(listed) | set(holdings)):
        row, now_held = listed.get(symbol), holdings.get(symbol, zero)
        if row is None:
            extra = now_held
        elif row["quantity"] is None:
            continue  # its own result already says it could not be read
        else:
            before = row["quantity"] if row["broker_held"] is None else max(row["broker_held"], zero)
            extra = max(before - row["quantity"], zero) + max(now_held - before, zero)
        if extra > 0:
            bought[symbol] = extra
    return bought


def _open_orders(db: Session, account_id: int) -> list[StockPaperOrder]:
    return db.query(StockPaperOrder).filter(
        StockPaperOrder.account_id == account_id,
        StockPaperOrder.status.in_(NONTERMINAL_ORDER_STATUSES),
    ).order_by(StockPaperOrder.id).all()


def _unanswered_buys(db: Session, account_id: int, now: datetime) -> list[StockPaperOrder]:
    """Buys marked cancelled here whose POST never got an answer and may still reach the broker."""
    return [
        row for row in db.query(StockPaperOrder).filter(
            StockPaperOrder.account_id == account_id, StockPaperOrder.side == "buy",
            StockPaperOrder.status == "cancelled", StockPaperOrder.broker_order_id.is_(None),
            StockPaperOrder.submission_attempted_at.isnot(None),
        ).order_by(StockPaperOrder.id).all()
        if now - _utc(row.submission_attempted_at) < UNSUBMITTED_ORDER_GRACE
    ]


def _reconcile_after_cancel(db: Session, account_id: int, gateway: AlpacaPaperGateway) -> None:
    """Read the broker before a flatten, again at once when a fill landed during the first read.

    Such a read leaves an unexplained difference that blocks every sell. The
    next one normally explains it, but a repeated click could not get there:
    each click pauses first, and the pause replaces the halt reason the
    reconciliation looks for. A difference that is still unexplained keeps
    blocking. The pause itself is put back if a reconciliation lifted it.
    """
    pause_reason = db.get(StockPaperAccount, account_id, populate_existing=True).halt_reason
    for _ in range(2):
        try:
            reconcile_stock_paper_account(db, gateway=gateway)
        except StockPaperError:
            db.rollback()  # the account still requires reconciliation, so every position reports that
        except Exception as exc:
            # The stops are cancelled by now: report it, do not lose the result.
            db.rollback()
            logger.exception("reconciliation during a recovery flatten failed")
            account = db.query(StockPaperAccount).filter_by(id=account_id).with_for_update().one()
            _halt(account, f"Broker reconciliation failed unexpectedly ({exc.__class__.__name__})")
            db.commit()
        db.expire_all()
        if not db.get(StockPaperAccount, account_id).unexplained_residual:
            break
    account = db.query(StockPaperAccount).filter_by(id=account_id).with_for_update().one()
    if account.status != "halted":
        _halt(account, pause_reason or "Recovery cancellation requested", reconciliation_required=False)
    db.commit()


def _flatten_positions(db: Session, account_id: int, gateway: AlpacaPaperGateway) -> list[dict]:
    """Sell every long position, each on its own, and report every one of them."""
    symbols = [row.symbol for row in db.query(StockPaperPosition.symbol).filter(
        StockPaperPosition.account_id == account_id, StockPaperPosition.quantity > 0,
    ).order_by(StockPaperPosition.symbol).all()]
    rows = [row for row in (_flatten_position(db, account_id, symbol, gateway) for symbol in symbols) if row]
    rows += _vanished_holdings(db, account_id, gateway, skip=set(symbols))
    for row in rows:
        _flatten_outcome(row, gateway)
        # A stop whose cancel was only requested is not protection to rely on.
        row["stop_active"] = db.query(StockPaperOrder).filter(
            StockPaperOrder.account_id == account_id, StockPaperOrder.symbol == row["symbol"],
            StockPaperOrder.leg_role == "stop_loss",
            StockPaperOrder.status.in_(NONTERMINAL_ORDER_STATUSES - {"pending_cancel"}),
        ).count() > 0
    return rows


OUTSIDE_ORDER_ADVICE = "Cancel it at Alpaca if you do not want it: this app does not touch an order it did not place."


def _outside_orders(rows: list[StockPaperOrder]) -> str:
    """Open orders placed at the broker by hand, which no button here cancels."""
    return ", ".join(f"{row.side} {_number(row.quantity)} {row.symbol}" for row in rows if row.source == "broker_import")


def _left_without_stop(db: Session, account_id: int) -> dict:
    """After "Cancel orders": the positions it left with no stop-loss, which nothing else says."""
    from app.services.target_weight_book import book_symbols

    held = db.query(StockPaperPosition).filter(
        StockPaperPosition.account_id == account_id, StockPaperPosition.quantity > 0,
    ).order_by(StockPaperPosition.symbol).all()
    slow_book = book_symbols(db)  # rebalanced to a weight; never carries a stop-loss, before or after
    bare = [row for row in held if row.symbol not in slow_book]
    # Every stop was asked to cancel, so one that still shows as open is not
    # protection to rely on, whatever status the broker gave it a moment ago.
    unconfirmed = {row.symbol for row in _open_orders(db, account_id)
                   if row.leg_role == "stop_loss" or row.order_type in {"stop", "stop_limit"}}

    def names(rows) -> str:
        return ", ".join(f"{row.symbol} {_number(row.quantity)}" for row in rows)

    gone = [row for row in bare if row.symbol not in unconfirmed]
    waiting = [row for row in bare if row.symbol in unconfirmed]
    parts = []
    if gone:
        parts.append(f"NO stop-loss now: {names(gone)}.")
    if waiting:
        parts.append(f"The broker has not confirmed cancelling the stop-loss, so do not rely on it: {names(waiting)}.")
    if bare:
        parts.append("Cancel orders cancels stop-losses too, and none is put back until paper trading resumes.")
    summary = " ".join(parts) or "No position that carries a stop-loss was left without one."
    return {"summary": summary, "positions_without_stop": [row.symbol for row in bare]}


def _stops_left(db: Session, account_id: int) -> str:
    """Which holdings still have a stop: an earlier "Cancel orders" may have taken every one of them."""
    from app.services.target_weight_book import book_symbols

    orders = _open_orders(db, account_id)
    ending = {row.parent_order_id or row.id for row in orders if row.status == "pending_cancel"}
    by_hand: dict[str, Decimal] = {}
    for row in orders:
        if (row.source == "broker_import" and row.side == "sell" and row.order_type in {"stop", "stop_limit"}
                and (row.parent_order_id or row.id) not in ending):
            by_hand[row.symbol] = by_hand.get(row.symbol, Decimal("0")) + row.quantity
    slow_book = book_symbols(db)  # never carries a stop-loss
    bare, only_by_hand, kept = [], [], False
    for row in db.query(StockPaperPosition).filter(
        StockPaperPosition.account_id == account_id, StockPaperPosition.quantity > 0,
    ).order_by(StockPaperPosition.symbol):
        if row.symbol in slow_book:
            continue
        covered = broker_stop_coverage(db, account_id, row.symbol, without_groups=ending)
        kept = kept or covered > 0
        hand = min(by_hand.get(row.symbol, Decimal("0")), row.quantity - covered)
        if hand > 0:
            only_by_hand.append(f"{row.symbol} {_number(hand)}")
        # Alpaca takes a stop for whole shares only; the app watches the fraction itself.
        missing = row.quantity - covered - hand
        if missing >= 1 or covered + hand <= 0:
            bare.append(f"{row.symbol} {_number(missing)}" + (f" of {_number(row.quantity)}" if covered + hand > 0 else ""))
    parts = []
    if bare:
        parts.append(f"NO stop-loss protects: {', '.join(bare)}.")
    if only_by_hand:
        parts.append(f"Only a stop placed by hand protects: {', '.join(only_by_hand)}.")
    if kept:
        parts.append("Stop-losses are left in place.")
    return " ".join(parts)


def _flatten_refused_for_outside_order(db: Session, account_id: int, outside: str, actor: str,
                                       gateway: AlpacaPaperGateway) -> dict:
    """The pause is in force and any stop stays at the broker. Only the app's own waiting buys are cancelled."""
    cancelled, failures = [], [{"order_id": None, "symbol": None, "error": f"an outside order is open: {outside}"}]
    for order in db.query(StockPaperOrder).filter(
        StockPaperOrder.account_id == account_id, StockPaperOrder.side == "buy",
        StockPaperOrder.status.in_(UNFILLED_ENTRY_STATUSES), StockPaperOrder.source != "broker_import",
        StockPaperOrder.leg_role.is_(None), StockPaperOrder.broker_order_id.isnot(None),
    ).order_by(StockPaperOrder.id).with_for_update().all():
        try:
            gateway.cancel_order(order.broker_order_id)
        except Exception as exc:  # one refused cancel must not keep the rest
            failures.append({"order_id": order.id, "symbol": order.symbol,
                             "error": str(exc) if isinstance(exc, StockPaperError) else exc.__class__.__name__})
            continue
        order.status = "pending_cancel"
        cancelled.append(order.id)
    summary = (f"Trading is paused, but NO position was sold: an order placed outside this app is open: {outside}. "
               f"{_stops_left(db, account_id)} Cancel that order at Alpaca, then press Cancel and flatten again.")
    if cancelled:
        summary += f" Waiting buys cancelled: {len(cancelled)}."
    if len(failures) > 1:
        refused = ", ".join(f"#{row['order_id']} {row['symbol']}" for row in failures[1:])
        summary += f" Waiting buys the broker did not cancel: {refused}."
    _event(db, action="flatten", status="blocked", actor=actor, reason=summary,
           payload={"outside_orders": outside, "cancelled_order_ids": cancelled, "failures": failures})
    db.commit()
    return {"status": "failed", "cancelled_order_ids": cancelled, "flattened_order_ids": [], "positions": [],
            "summary": summary, "failures": failures}


def cancel_open_stock_orders(
    db: Session,
    *,
    actor: str,
    flatten_policy: str = "none",
    gateway: AlpacaPaperGateway | None = None,
) -> dict:
    """Cancel every order (:func:`_cancel_open_stock_orders`) and say what that left without a stop."""
    result = _cancel_open_stock_orders(db, actor=actor, flatten_policy=flatten_policy, gateway=gateway)
    if flatten_policy != "none":
        return result  # its own summary names them, position by position
    try:
        db.expire_all()
        account_id = active_paper_account(db).id
        left = _left_without_stop(db, account_id)
        outside = _outside_orders(_open_orders(db, account_id))
        if outside:
            left["summary"] += f" Still open, because it was placed outside this app: {outside}. {OUTSIDE_ORDER_ADVICE}"
        return result | left
    except Exception as exc:  # the orders are cancelled; a failed read must not report otherwise
        db.rollback()
        logger.warning("positions without a stop could not be listed: %s", exc.__class__.__name__)
        return result | {"summary": "The positions left without a stop-loss could not be listed. "
                                    "Cancel orders cancels stop-losses too, so treat every position as unprotected."}


def _cancel_open_stock_orders(
    db: Session,
    *,
    actor: str,
    flatten_policy: str = "none",
    gateway: AlpacaPaperGateway | None = None,
) -> dict:
    """Pause first, durably request every cancellation, then optionally flatten.

    The database state is committed before broker calls. A cancellation batch is
    never reported complete until a later reconciliation confirms terminal order
    states. Any broker ambiguity keeps the account halted.

    With ``flatten_policy="positions"`` each position is sold on its own. One
    that cannot be (no price, a cancel the broker refused, a rejected or
    unconfirmed sell) is reported in ``positions`` and ``summary`` and never
    stops the others: by then the protective stops are already cancelled.

    An open order placed at the broker by hand is never cancelled here. With
    one open, "Cancel orders" cancels the app's own orders and names it; a
    flatten stops after the pause, before it cancels a stop, because nothing
    can be sold until the outside order ends. The same goes for an account that
    cannot be read or has an unexplained difference, and for a closed market or
    one that closes before the sells could be sent: nothing can be sold, so only
    the buys are cancelled and every stop and open sell stays.
    """
    flatten = flatten_policy == "positions"
    state = enter_operator_pause(
        db,
        reason=f"Recovery cancellation requested by {actor}",
        actor=actor,
        flatten_policy=flatten_policy,
        cooldown=RECOVERY_COOLDOWN,
    )
    account = active_paper_account(db, for_update=True)
    if not account:
        raise StockPaperError("Stock paper account is not initialized")
    if flatten:
        # The ledger can be a reconciliation behind the broker, either way: an
        # outside order placed a minute ago would only be found once every stop
        # was cancelled, and one cancelled a minute ago would still be refused.
        account_id, pause_reason = account.id, account.halt_reason
        db.commit()  # the pause stands whatever happens next
        gateway = gateway or active_paper_gateway()
        _reconcile_after_cancel(db, account_id, gateway)
        account = db.get(StockPaperAccount, account_id, populate_existing=True)
        if _flatten_account_blocker(account):  # one failed read must not stop a flatten
            account.halt_reason = pause_reason
            db.commit()
            _reconcile_after_cancel(db, account_id, gateway)
        outside = _outside_orders(_open_orders(db, account_id))
        if outside:
            return _flatten_refused_for_outside_order(db, account_id, outside, actor, gateway)
        account = db.query(StockPaperAccount).filter_by(id=account_id).with_for_update().one()
    orders = [order for order in db.query(StockPaperOrder).filter(
        StockPaperOrder.account_id == account.id,
        StockPaperOrder.status.in_(NONTERMINAL_ORDER_STATUSES),
    ).with_for_update().all() if order.source != "broker_import"]
    kept = []
    held = db.query(StockPaperPosition).filter(
        StockPaperPosition.account_id == account.id, StockPaperPosition.quantity > 0).count()
    too_late = flatten and time_to_the_close(_now()) < _flatten_needs(held)  # also when it is closed
    if flatten and (_flatten_account_blocker(account) or too_late):
        ending = {order.id for order in orders if order.side == "buy"} | {
            order.parent_order_id or order.id for order in orders if order.status == "pending_cancel"}
        kept = [order for order in orders if order.side == "sell" and order.broker_order_id
                and (order.parent_order_id or order.id) not in ending]
        orders = [order for order in orders if order not in kept]
    local_only = []
    broker_orders = []
    for order in orders:
        if order.broker_order_id:
            order.status = "pending_cancel"
            broker_orders.append(order)
        else:
            order.status = "cancelled"
            local_only.append(order)
    _event(db, action="cancel_batch_started", status="pending", actor=actor, reason="Durable cancellation batch created", payload={"order_ids": [order.id for order in orders]})
    db.commit()

    cancelled = []
    failures = []
    gateway = gateway or active_paper_gateway()
    # Bracket entries and their exit legs form one broker OCO group: one
    # DELETE cancels the group, and a second DELETE on an already-cancelled
    # sibling is rejected.  The siblings stay pending_cancel until the
    # reconciliation below confirms them terminal.
    for order in exit_cancel_targets(broker_orders):
        try:
            gateway.cancel_order(order.broker_order_id)
            cancelled.append(order.id)
        except (StockPaperError, StockPaperUnavailable) as exc:
            failures.append({"order_id": order.id, "error": str(exc)})
        except Exception as exc:  # the other stops may be cancelled already: carry on and report it
            logger.exception("recovery cancel of order %s failed", order.id)
            failures.append({"order_id": order.id, "error": f"unexpected error ({exc.__class__.__name__})"})
    account_id = account.id
    db.expire_all()
    state = _state(db)  # before the account: the lock order of every recovery path
    account = db.query(StockPaperAccount).filter_by(id=account_id).with_for_update().one()
    if failures:
        _halt(account, "Atomic recovery cancellation did not complete for every broker order")
        state.status = "paused"
        state.pause_reason = account.halt_reason
        _event(db, action="cancel_batch", status="failed", actor=actor, reason=account.halt_reason, payload={"cancelled_order_ids": cancelled, "failures": failures})
        db.commit()
        if not flatten:
            return {"status": "failed", "cancelled_order_ids": cancelled, "failures": failures, "flattened_order_ids": []}
        # The reconciliation below shows which of these orders are still open;
        # only their symbols stay blocked.
    else:
        _event(db, action="cancel_batch", status="requested", actor=actor, reason="All broker cancellation requests returned successfully", payload={"cancelled_order_ids": cancelled, "local_order_ids": [order.id for order in local_only]})
        db.commit()
    if flatten:
        _reconcile_after_cancel(db, account_id, gateway)
    else:
        try:
            reconcile_stock_paper_account(db, gateway=gateway)
        except StockPaperError as exc:
            return {"status": "reconciliation_required", "cancelled_order_ids": cancelled, "failures": [{"error": str(exc)}], "flattened_order_ids": []}

    db.expire_all()
    # Sell first: the halt below blocks every dispatch, and an order still open
    # in one symbol is no reason to keep the others.
    unread, positions = None, []
    open_before, unanswered_before = set(), []
    if flatten:
        unread = _flatten_account_blocker(db.get(StockPaperAccount, account_id))
        open_before = {row.id for row in _open_orders(db, account_id)}
        unanswered_before = [row.id for row in _unanswered_buys(db, account_id, _now())]
        db.commit()  # the first position must read its orders again under the lock
        positions = _flatten_positions(db, account_id, gateway)
        if too_late and regular_session_open(_now()):
            for row in positions:
                if not row["sent"] and row["symbol"] in {order.symbol for order in kept}:
                    row["reason"] = "the market closes too soon to replace its stop with a sale; press again after the next open"
        db.expire_all()
    # What is left is read after the sells, because a buy can be answered or
    # fill while they run. A buy goes from unanswered to open to held, so
    # reading in that order cannot miss one on its way.
    unanswered = _unanswered_buys(db, account_id, _now()) if flatten else []
    db.expire_all()
    own_sells = {row["order_id"] for row in positions}
    open_orders = [row for row in _open_orders(db, account_id) if row.id not in own_sells]
    outstanding = len(open_orders)
    bought, holdings_error = {}, None
    if flatten:
        open_ids = {row.id for row in open_orders}
        unanswered = [row for row in unanswered if row.id not in open_ids]
        # Holdings that lag, or a sell in the same symbol, can hide a late buy.
        # In a symbol with its own result only a buy that was still unanswered
        # at that sell counts: the sell covered any earlier one.
        listed = {row["symbol"] for row in positions}
        late = {order_id for row in positions for order_id in row["unanswered_buys"]}
        for row in db.query(StockPaperOrder).filter(
            StockPaperOrder.id.in_(late.union(unanswered_before)), StockPaperOrder.status == "filled",
        ).all():
            if row.id in late or row.symbol not in listed:
                bought[row.symbol] = bought.get(row.symbol, Decimal("0")) + row.quantity
        db.commit()  # no lock and no transaction while the broker answers
        if not unread or any(row["broker_held"] is not None for row in positions):
            try:
                for symbol, quantity in _bought_meanwhile(positions, _broker_holdings(gateway)).items():
                    bought[symbol] = max(quantity, bought.get(symbol, quantity))
            except Exception as exc:
                logger.warning("broker holdings unavailable after a recovery flatten: %s", exc.__class__.__name__)
                holdings_error = str(exc) if isinstance(exc, StockPaperError) else exc.__class__.__name__
                bought = _bought_meanwhile(positions, {}) | bought
    db.expire_all()
    state = _state(db)
    account = db.query(StockPaperAccount).filter_by(id=account_id).with_for_update().one()
    result: dict[str, Any] = {"cancelled_order_ids": cancelled, "failures": [], "flattened_order_ids": []}
    if flatten:
        result["failures"] = [
            {"order_id": row["order_id"], "symbol": row["symbol"], "error": row["reason"] or "only part of the position was sold"}
            for row in positions
            if row["outcome"] in {"not_sold", "unknown"} or (row["outcome"] == "partly_sold" and not row["order_open"])
        ]
        result["summary"] = _flatten_summary(positions)
        still_open = {row.id for row in open_orders if row.status != "pending_cancel"}
        kept_stops = {order.symbol for order in kept if order.id in still_open
                      and (order.leg_role == "stop_loss" or order.order_type in {"stop", "stop_limit"})}
        kept_sells = {order.symbol for order in kept if order.id in still_open} - kept_stops
        if kept_stops:
            ending = {row.parent_order_id or row.id for row in open_orders if row.status == "pending_cancel"}

            def how_much(symbol: str) -> str:
                """A stop over part of the shares must not read as if it covered all of them."""
                total = sum((row.quantity for row in db.query(StockPaperPosition).filter_by(
                    account_id=account_id, symbol=symbol)), Decimal("0"))
                covered = broker_stop_coverage(db, account_id, symbol, without_groups=ending)
                return symbol if total - covered < 1 else (
                    f"{symbol} (for {_number(covered)} of {_number(total)} shares; NO stop-loss protects the rest)")

            result["summary"] += f" Stop-losses left in place: {', '.join(how_much(symbol) for symbol in sorted(kept_stops))}."
        if kept_sells:
            result["summary"] += f" Open sells left in place: {', '.join(sorted(kept_sells))}."
        if (unread or holdings_error) and not positions:
            # An empty ledger proves nothing when the broker could not be read.
            result["summary"] = f"Nothing was sold, and the broker's positions could not be confirmed: {unread or holdings_error}."
            result["failures"] = [{"order_id": None, "symbol": None, "error": unread or holdings_error}]
        elif holdings_error:
            result["summary"] += (
                f" What the broker holds now could not be read ({holdings_error}), so shares bought while this ran "
                "may still be held. Press Cancel and flatten again to check.")
            result["failures"].append(
                {"order_id": None, "symbol": None, "error": f"holdings after the sells could not be read: {holdings_error}"})
        # A position's own result names the orders that kept it from being
        # sold. A buy in a symbol that is not held, or one the broker answered
        # after the sell, belongs to no result and is reported on its own.
        open_by_symbol: dict[str, list[StockPaperOrder]] = {}
        for order in open_orders:
            if order.symbol not in listed or (order.side == "buy" and order.id not in open_before):
                open_by_symbol.setdefault(order.symbol, []).append(order)
        unlisted = {symbol: describe_orders(rows) for symbol, rows in open_by_symbol.items()}
        if unlisted:
            result["summary"] += f" Not confirmed cancelled at the broker: {', '.join(unlisted.values())}."
            result["failures"] += [
                {"order_id": None, "symbol": symbol, "error": f"not confirmed cancelled at the broker: {text}"}
                for symbol, text in unlisted.items()
            ]
        if unanswered:
            result["summary"] += (
                f" A buy may still reach the broker: {', '.join(f'#{row.id} {row.symbol} {_number(row.quantity)}' for row in unanswered)}"
                " (no answer to the order; press Cancel and flatten again in "
                f"{int(UNSUBMITTED_ORDER_GRACE.total_seconds() // 60)} minutes to be sure).")
            result["failures"] += [
                {"order_id": row.id, "symbol": row.symbol, "error": "the broker never confirmed or refused this buy"}
                for row in unanswered
            ]
        if bought:
            shares = ", ".join(f"{symbol} {_number(quantity)}" for symbol, quantity in sorted(bought.items()))
            result["summary"] += (
                f" Bought while this ran and NOT sold: {shares}. Press Cancel and flatten again to sell it.")
            result["failures"] += [
                {"order_id": None, "symbol": symbol, "error": f"{_number(quantity)} bought while this ran and not sold"}
                for symbol, quantity in sorted(bought.items())
            ]
        result["flattened_order_ids"] = [
            row["order_id"] for row in positions if row["outcome"] in {"sold", "partly_sold", "submitted"}
        ]
        result["positions"] = [
            {key: str(value) if isinstance(value, Decimal) else value for key, value in row.items()
             if key not in {"sent", "broker_held", "unanswered_buys"}}
            for row in positions
        ]
        # A sell that rests at the broker has sold nothing yet.
        working = any(row["order_open"] for row in positions)
        _event(db, action="flatten",
               status="incomplete" if result["failures"] else "submitted" if working else "complete", actor=actor,
               reason=result["summary"], payload={"positions": result["positions"]})
    else:
        working = False
    failures = result["failures"]
    if outstanding:
        _halt(account, "Cancellation requests require reconciliation before recovery can continue")
        _event(db, action="cancel_batch", status="pending_reconciliation", actor=actor, reason=account.halt_reason, payload={"outstanding_orders": outstanding})
        if failures:
            state.status, state.pause_reason = "paused", FLATTEN_INCOMPLETE_REASON
        db.commit()
        return {"status": "failed" if failures else "reconciliation_required", **result}
    state.status = "revalidation_required" if not failures else "paused"
    if failures:
        state.pause_reason = FLATTEN_INCOMPLETE_REASON
    elif working:
        state.pause_reason = FLATTEN_WORKING_REASON
    else:
        state.pause_reason = "Recovery actions completed; fresh evidence and cooldown are required before resuming"
    db.commit()
    return {"status": "failed" if failures else "reconciliation_required" if working else "revalidation_required", **result}


RESTART_RECONCILE_REUSE = timedelta(seconds=120)


def reconcile_inflight_stock_orders_on_restart(db: Session) -> dict:
    """Reconcile every durable in-flight order before any resume decision."""
    account = active_paper_account(db)
    if not account:
        return {"status": "uninitialized", "in_flight_order_ids": []}
    in_flight = db.query(StockPaperOrder).filter(
        StockPaperOrder.account_id == account.id,
        StockPaperOrder.status.in_(NONTERMINAL_ORDER_STATUSES),
    ).all()
    # The broker reconciliation job already reconciles every five minutes.
    # A full reconciliation takes 40-85 s in production and holds the account
    # row lock throughout, so a 45 s reuse window (measured from the snapshot
    # time) never matched and this job reconciled back to back: every order
    # reservation queued behind it (~30 s per order on 2026-11-05). Reuse a
    # clean one for two minutes; with this job's one-minute tick the snapshot
    # stays well inside the five-minute reservation age limit.
    fresh = (
        account.status == "reconciled" and not account.reconciliation_required and account.last_reconciled_at
        and datetime.now(UTC) - _utc(account.last_reconciled_at) <= RESTART_RECONCILE_REUSE
    )
    result = {"status": "reconciled", "reused_recent_reconciliation": True} if fresh else reconcile_stock_paper_account(db)
    db.expire_all()
    state = _state(db)
    _event(
        db,
        action="restart_reconciliation",
        status="complete" if result.get("status") != "halted" else "halted",
        actor="restart_reconciler",
        reason="Restart reconciliation imported broker truth for durable in-flight orders",
        payload={"in_flight_order_ids": [order.id for order in in_flight], "result_status": result.get("status")},
    )
    if state.status == "paused" and result.get("status") == "reconciled":
        state.status = "revalidation_required"
        state.updated_by = "restart_reconciler"
    db.commit()
    return {"status": result.get("status"), "in_flight_order_ids": [order.id for order in in_flight]}


def _fresh_monitoring_is_clear(db: Session, now: datetime, *, by_person: bool = False) -> tuple[bool, str]:
    """Whether monitoring allows a resume, or why not.

    ``by_person``: an operator is pressing Resume.  The fill check looks back
    seven days at orders that are finished, so nothing anyone repairs clears
    it: two test shares bought 0.6% worse than expected refused every resume for
    a week.  A person's press is the review it asks for.  Automatic resumes wait.
    """
    snapshot = db.query(StockMonitoringSnapshot).filter_by(monitor_key="stock_continuous_monitor").order_by(StockMonitoringSnapshot.generated_at.desc()).first()
    if not snapshot:
        return False, "No monitoring evidence exists after the recovery pause"
    generated = _utc(snapshot.generated_at)
    account = active_paper_account(db)
    pause_event = db.query(StockPaperRecoveryEvent).filter(
        StockPaperRecoveryEvent.action == "pause",
    ).order_by(
        StockPaperRecoveryEvent.created_at.desc(),
        StockPaperRecoveryEvent.id.desc(),
    ).first()
    boundaries = [
        _utc(pause_event.created_at) if pause_event and pause_event.created_at else None,
        _utc(account.halted_at) if account and account.halted_at else None,
    ]
    boundaries = [boundary for boundary in boundaries if boundary is not None]
    if boundaries:
        boundary = max(boundaries)
        if generated <= boundary:
            return False, (
                "Monitoring evidence was generated before the current recovery pause "
                f"or accounting halt ({boundary.isoformat()})"
            )
    if now - generated > HEARTBEAT_TIMEOUT:
        return False, "Monitoring evidence is stale"

    reconciliation_issue = _heartbeat_issue(
        account.last_reconciled_at if account else None,
        now,
        "broker reconciliation heartbeat",
    )
    transitional_account_checks = bool(
        account
        and not account.reconciliation_required
        and not account.unexplained_residual
        and reconciliation_issue is None
    )

    def nonblocking(check: dict) -> bool:
        key = check.get("key")
        status = check.get("status")
        details = check.get("details") or {}
        if key == "resources.memory" and status == "warning" and check.get("action_scope") == "none":
            return True
        if transitional_account_checks and key in {"health.broker", "health.reconciliation"}:
            return True
        if check.get("action_scope") == "model" or str(key).startswith("model."):
            # Model drift, calibration and realized hit rate concern only the
            # probabilistic model and never pause the stock path.  A breach
            # demotes the active model and withholds entries for the strategies
            # that trade it (entry_protections.MODEL_DEPENDENT_STRATEGIES); it
            # must not hold every other strategy's resume.  On 2026-11-06 a
            # realized hit-rate breach (30% vs 52%) kept the whole bot paused
            # all session, operator resume included.
            return True
        if key == "data.freshness_provenance" and status == "warning":
            # A warning means a partial feed gap: each order re-checks its own
            # symbol's feed and stale symbols stay blocked, while a broad
            # outage escalates this check to breach. During the session sparse
            # IEX symbols (ABBV, COST, DIA) nearly always lag, so treating the
            # warning as blocking refused every in-session resume.
            return True
        if key == "execution.fill_divergence" and by_person and status in {"warning", "breach"}:
            return True
        if key == "execution.fill_divergence" and status == "unknown":
            return "no broker fills" in str(check.get("message", "")).lower()
        if key == "risk.concentration" and status == "unknown":
            return int(details.get("position_count", 0)) == 0
        return False

    non_clear = [check for check in snapshot.checks if check.get("status") in {"warning", "unknown", "breach"}]
    blocking = [check for check in non_clear if not nonblocking(check)]
    if blocking:
        # Name the checks: on 2026-11-06 an unnamed breach held a paused bot
        # all session while the operator could not see which check refused.
        named = ", ".join(sorted(f"{check.get('key')}={check.get('status')}" for check in blocking))
        return False, f"Monitoring status is {snapshot.status}, not clear: {named}"
    if snapshot.status not in {"clear", "warning", "breach"}:
        return False, f"Monitoring status is {snapshot.status}, not clear"
    return True, "Monitoring evidence is fresh and clear"


def _record_monitoring_preflight_result(
    db: Session,
    *,
    actor: str,
    status: str,
    reason: str,
    now: datetime,
    payload: dict | None = None,
) -> None:
    _event(
        db,
        action="monitoring_preflight",
        status=status,
        actor=actor,
        reason=reason,
        payload={"checked_at": now.isoformat(), **(payload or {})},
    )
    write_audit_log(
        db,
        event_type="stock_recovery",
        action="monitoring_preflight",
        status=status,
        message=reason,
        entity_type="stock_paper",
        payload={"actor": actor, "checked_at": now.isoformat(), **(payload or {})},
    )


def _record_monitoring_preflight_rejection(
    db: Session,
    *,
    actor: str,
    reason: str,
    now: datetime,
) -> None:
    _record_monitoring_preflight_result(
        db,
        actor=actor,
        status="blocked",
        reason=reason,
        now=now,
    )


def resume_stock_paper_after_revalidation(
    db: Session,
    *,
    actor: str,
    reason: str,
    wait_for_account: bool = True,
    automatic: bool = False,
) -> dict:
    """Resume after revalidation; ``wait_for_account=False`` raises ``RecoveryAccountBusy`` instead of queueing.

    An operator's call lifts every stop, the kill switch included, and records
    that.  ``automatic=True`` refuses while an operator's stop is in force.
    """
    now = _now()
    actor = actor.strip()
    reason = reason.strip()
    if not actor:
        raise StockPaperError("Recovery revalidation requires an explicit actor")
    if not reason:
        raise StockPaperError("Recovery revalidation requires a non-empty reason")
    state = _state(db)
    if actor == AUTOMATIC_RECOVERY_ACTOR:
        raise StockPaperError("Authorized operator revalidation is required before recovery can resume")
    if state.status not in {"cooldown", "revalidation_required", "resumable"}:
        raise StockPaperError(
            f"Recovery state {state.status} is not waiting for revalidation"
            + (f" ({state.pause_reason}). {UNFINISHED_CANCEL_HINT}" if state.status == "paused" else ""))
    if state.cooldown_until and _utc(state.cooldown_until) > now:
        raise StockPaperError(_cooldown_text(state))
    account = _account_after_state(db, wait=wait_for_account)
    reconciliation_issue = _heartbeat_issue(
        account.last_reconciled_at if account else None,
        now,
        "broker reconciliation heartbeat",
    )
    if not account or account.reconciliation_required or (
        account.status != "reconciled" and reconciliation_issue
    ):
        raise StockPaperError("A successful broker reconciliation after recovery is required")
    research_policy_ready = _paper_research_policy_ready(db)
    if account.activity_contract == "alpaca-activities-v2" and (
        (not account.accounting_verified or not account.costs_known)
        and not research_policy_ready
    ):
        raise StockPaperError(
            "Complete broker accounting, including known costs, is required before recovery can resume"
        )
    if state.accounting_review_required:
        if research_policy_ready and not account.unexplained_residual:
            # The separate admin resume is the required review action for the
            # explicit paper-only policy. It records the current digest but
            # deliberately leaves accounting_verified/costs_known unchanged.
            state.accounting_review_required = False
            state.accounting_reviewed_at = now
            state.accounting_reviewed_by = actor
            state.accounting_review_reason = (
                "Admin reviewed the explicit paper-only cost policy; all-in costs remain unverified."
            )
            state.accounting_review_digest = _accounting_review_digest(account, db)
        else:
            if not state.accounting_reviewed_at or not state.accounting_reviewed_by:
                raise StockPaperError("Explicit operator accounting review is required before recovery can resume")
            if state.accounting_review_digest != _accounting_review_digest(account, db):
                raise StockPaperError("Accounting review evidence is stale; review the latest broker reconciliation")
            if account.unexplained_residual:
                raise StockPaperError("The unexplained accounting residual remains unresolved")
    in_flight = in_flight_orders(db, account, now)
    if in_flight:
        raise StockPaperError("In-flight orders must be terminal before recovery can resume: " + describe_orders(in_flight))
    if automatic:
        lock_audit_chain(db)  # an operator's press now waits for this decision, or has been made and is seen
        hold = operator_hold(db)
        if hold is not None:
            raise StockPaperError(hold)
    okay, monitoring_reason = _fresh_monitoring_is_clear(db, now, by_person=not automatic)
    if not okay:
        _record_monitoring_preflight_rejection(db, actor=actor, reason=monitoring_reason, now=now)
        db.commit()
        raise StockPaperError(monitoring_reason)
    _record_monitoring_preflight_result(
        db,
        actor=actor,
        status="clear",
        reason=monitoring_reason,
        now=now,
    )
    state.status = "resumable"
    state.last_revalidation_at = now
    state.updated_by = actor
    state.pause_reason = None
    if not automatic:
        # Otherwise an operator's earlier press would still read as the last
        # word on the switch and hold every later automatic resume.
        write_audit_log(
            db, event_type="safety_control", action="set_kill_switch", status="disabled",
            message=f"Kill switch turned off by the operator's recovery resume: {reason}", entity_type="risk_rule",
            payload={"actor": actor, "source": "recovery_resume"},
        )
    _set_kill_switch(db, False)
    account.status, account.halt_reason, account.reconciliation_required = "reconciled", None, False
    _event(
        db,
        action="resume",
        status="revalidated",
        actor=actor,
        reason=reason,
        payload={
            "monitoring_at": now.isoformat(),
            "cost_policy": "research_only" if research_policy_ready else "verified_all_in",
            "all_in_costs_verified": bool(account.accounting_verified and account.costs_known),
        },
    )
    db.commit()
    return recovery_status(db)


def _automatic_recovery_notification(db: Session, *, reason: str, payload: dict | None = None) -> None:
    existing = db.query(Notification).filter(
        Notification.category == "stock_recovery",
        Notification.source == AUTOMATIC_RECOVERY_ACTOR,
        Notification.status != "resolved",
        Notification.entity_type == "stock_paper",
    ).first()
    if existing:
        return
    create_notification(
        db,
        category="stock_recovery",
        severity="critical",
        source=AUTOMATIC_RECOVERY_ACTOR,
        title="Automatic paper-account recovery is blocked",
        message=reason,
        entity_type="stock_paper",
        payload=payload or {},
    )


def attempt_automatic_stock_recovery(
    db: Session,
    *,
    candidate: bool,
    evidence: dict | None = None,
) -> dict:
    """Resolve only a broker-complete residual, then use normal recovery gates.

    The only automatic accounting proof accepted here is a later commission
    enrichment for an existing fill. The fill's immutable trade fields must
    already match, every persisted fill must have a reported fee, every broker
    activity must be a timestamped fill, and reconciliation must have found no
    other mismatch. A repeated snapshot is never treated as proof.

    The returned mapping is the public automatic-recovery response: ``status``
    is always present and ``reason`` is present whenever the status explains a
    blocked, waiting, or operator-action outcome. Reconciliation exposes this
    exact mapping under its ``automatic_recovery`` key.
    """
    evidence = evidence or {}
    state = _state(db)
    account = active_paper_account(db, for_update=True)
    if account is None:
        return {"status": "uninitialized"}

    if account.activity_contract == "alpaca-activities-v2":
        return {"status": "blocked", "reason": "Observed-baseline activity reconciliation is not an all-in cost qualification."}

    review_complete = (
        not state.accounting_review_required
        and not account.unexplained_residual
        and state.accounting_reviewed_by == AUTOMATIC_RECOVERY_ACTOR
        and account.accounting_verified
        and account.costs_known
    )
    if not state.accounting_review_required and not review_complete:
        if state.accounting_reviewed_by == AUTOMATIC_RECOVERY_ACTOR and (
            account.status == "halted" or account.reconciliation_required
        ):
            blocked_reason = (
                "Fresh reconciliation invalidated the prior automatic accounting proof; "
                "the account remains halted until the new broker evidence is reviewed."
            )
            _automatic_recovery_notification(db, reason=blocked_reason, payload={"evidence": evidence})
            _event(
                db,
                action="automatic_accounting_review",
                status="blocked",
                actor=AUTOMATIC_RECOVERY_ACTOR,
                reason=blocked_reason,
                payload={"evidence": evidence},
            )
            db.commit()
            return {"status": "blocked", "reason": blocked_reason}
        return {"status": "not_required"}
    if review_complete and state.status == "resumable":
        return {"status": "already_resumed"}

    if not review_complete:
        blocked_reason = None
        if not candidate:
            blocked_reason = (
                "Automatic review requires a later broker commission enrichment that exactly "
                "explains the residual; stable account values are insufficient."
            )
        elif not evidence.get("enriched_activity_ids"):
            blocked_reason = "No immutable fill was enriched with a broker-reported commission."
        else:
            activities = db.query(StockPaperBrokerActivity).filter_by(account_id=account.id).all()
            fills = db.query(StockPaperFill).filter_by(account_id=account.id).all()
            if any(fill.fee is None or not fill.cost_known for fill in fills):
                blocked_reason = "At least one persisted fill still has an unknown broker fee."
            elif any(
                str(activity.activity_type or "").upper() != "FILL"
                or not (activity.raw_payload or {}).get("transaction_time")
                and not (activity.raw_payload or {}).get("created_at")
                for activity in activities
            ):
                blocked_reason = "Broker activity history contains an unsupported flow or stale timestamp."
            elif not account.reconciliation_required or account.status != "halted":
                blocked_reason = "The latest residual state is not a clean halted reconciliation state."
            else:
                blocked_reason = None
        if blocked_reason:
            _automatic_recovery_notification(db, reason=blocked_reason, payload={"evidence": evidence})
            _event(
                db,
                action="automatic_accounting_review",
                status="blocked",
                actor=AUTOMATIC_RECOVERY_ACTOR,
                reason=blocked_reason,
                payload={"evidence": evidence},
            )
            db.commit()
            return {"status": "blocked", "reason": blocked_reason}

    # A qualifying residual starts the same cooldown as any other recovery.
    # This never jumps directly from a ledger halt to trading.
    if state.status == "armed":
        enter_stock_recovery(
            db,
            reason="Automatic recovery requires cooldown after broker-complete accounting review",
            actor=AUTOMATIC_RECOVERY_ACTOR,
        )
        state = _state(db)
        account = active_paper_account(db, for_update=True)
        if account is None:
            raise StockPaperError("Stock paper account is not initialized")

    now = _now()
    digest = _accounting_review_digest(account, db)
    if state.accounting_review_required:
        state.accounting_review_required = False
        state.accounting_reviewed_at = now
        state.accounting_reviewed_by = AUTOMATIC_RECOVERY_ACTOR
        state.accounting_review_reason = (
            "Broker commission enrichment exactly reconciled the prior residual; "
            "all persisted broker fills have known fees and timestamped fill evidence."
        )
        state.accounting_review_digest = digest
        account.unexplained_residual = False
        account.reconciliation_required = False
        account.accounting_verified = True
        account.costs_known = True
        account.status = "reconciled"
        account.halt_reason = None
        ledger_event(
            db,
            account,
            "accounting_review",
            "automated",
            "Automatic broker-complete accounting review resolved the residual",
            {"review_digest": digest, "enriched_activity_ids": evidence.get("enriched_activity_ids", [])},
        )
        _event(
            db,
            action="automatic_accounting_review",
            status="complete",
            actor=AUTOMATIC_RECOVERY_ACTOR,
            reason=state.accounting_review_reason,
            payload={"review_digest": digest, "evidence": evidence},
        )
        write_audit_log(
            db,
            event_type="stock_recovery",
            action="automatic_accounting_review",
            status="complete",
            message=state.accounting_review_reason,
            entity_type="stock_paper",
            payload={"review_digest": digest, "actor": AUTOMATIC_RECOVERY_ACTOR, "evidence": evidence},
        )
        db.commit()

    account = active_paper_account(db, for_update=True)
    if account is None:
        raise StockPaperError("Stock paper account is not initialized")
    if account.status == "halted":
        if account.reconciliation_required:
            reason = account.halt_reason or "A fresh broker reconciliation is required before automatic resume"
            _automatic_recovery_notification(db, reason=reason, payload={"evidence": evidence})
            db.commit()
            return {"status": "blocked", "reason": reason}
        account.status = "reconciled"
        account.halt_reason = None

    now = _now()
    if state.cooldown_until and _utc(state.cooldown_until) > now:
        return {"status": "waiting", "reason": _cooldown_text(state)}
    in_flight = in_flight_orders(db, account, now)
    if in_flight:
        reason = "In-flight orders must be terminal before recovery can resume: " + describe_orders(in_flight)
        _halt(account, reason, reconciliation_required=False)
        _automatic_recovery_notification(db, reason=reason, payload={"evidence": evidence})
        _event(db, action="automatic_resume", status="blocked", actor=AUTOMATIC_RECOVERY_ACTOR, reason=reason, payload={"evidence": evidence})
        db.commit()
        return {"status": "blocked", "reason": reason}
    okay, reason = _fresh_monitoring_is_clear(db, now)
    if not okay:
        _halt(account, reason, reconciliation_required=False)
        _record_monitoring_preflight_rejection(
            db,
            actor=AUTOMATIC_RECOVERY_ACTOR,
            reason=reason,
            now=now,
        )
        _automatic_recovery_notification(db, reason=reason, payload={"evidence": evidence})
        _event(db, action="automatic_resume", status="blocked", actor=AUTOMATIC_RECOVERY_ACTOR, reason=reason, payload={"evidence": evidence})
        db.commit()
        return {"status": "blocked", "reason": reason}
    _record_monitoring_preflight_result(
        db,
        actor=AUTOMATIC_RECOVERY_ACTOR,
        status="clear",
        reason=reason,
        now=now,
    )
    operator_reason = (
        "Accounting proof, cooldown, monitoring, reconciliation, and order preflight passed; "
        "an authorized operator must perform the final resume revalidation."
    )
    _event(
        db,
        action="automatic_resume",
        status="awaiting_operator",
        actor=AUTOMATIC_RECOVERY_ACTOR,
        reason=operator_reason,
        payload={"evidence": evidence, "preflight_at": now.isoformat()},
    )
    db.commit()
    return {"status": "awaiting_operator_revalidation", "reason": operator_reason}


def acknowledge_stock_paper_accounting_review(
    db: Session,
    *,
    actor: str,
    reason: str,
    confirm_residual_review: bool,
) -> dict:
    """Record an attempted manual review without approving the residual.

    An operator acknowledgement is not broker evidence. Keeping this endpoint
    as a durable blocked event preserves the API contract for existing clients
    without allowing a human confirmation to clear an unexplained residual.
    """
    reason = reason.strip()
    if not reason:
        raise StockPaperError("Accounting review requires a non-empty reason")
    if not confirm_residual_review:
        raise StockPaperError("Explicit confirmation is required to acknowledge the accounting residual")
    state = _state(db)
    account = active_paper_account(db, for_update=True)
    if account is None:
        raise StockPaperError("Stock paper account is not initialized")
    if not state.accounting_review_required or not account.unexplained_residual:
        raise StockPaperError("No unexplained accounting residual is awaiting operator review")
    blocked_reason = (
        "Manual accounting acknowledgement cannot resolve an unexplained residual; "
        "a later immutable broker fill commission enrichment is required."
    )
    now = _now()
    _automatic_recovery_notification(db, reason=blocked_reason, payload={"actor": actor})
    ledger_event(db, account, "accounting_review", "blocked", blocked_reason, {"actor": actor})
    _event(
        db,
        action="accounting_review",
        status="blocked",
        actor=actor,
        reason=blocked_reason,
        payload={"requested_reason": reason, "reviewed_at": now.isoformat()},
    )
    write_audit_log(
        db,
        event_type="stock_recovery",
        action="accounting_review",
        status="blocked",
        message=blocked_reason,
        entity_type="stock_paper",
        payload={"requested_reason": reason, "actor": actor},
    )
    db.commit()
    return recovery_status(db)


def rollback_to_last_known_good(db: Session, *, actor: str, reason: str) -> dict:
    """Restore the recorded last-known-good binding atomically with lifecycle evidence."""
    actor = actor.strip()
    reason = reason.strip()
    if not actor:
        raise StockPaperError("Rollback requires an explicit actor")
    if not reason:
        raise StockPaperError("Rollback requires a non-empty reason")
    state = _state(db)
    if not state.last_known_good_model_run_id or not state.last_known_good_binding_id:
        raise StockPaperError("No last-known-good model binding has been recorded")
    binding_state = db.get(StockPaperBindingState, 1)
    target = db.get(StockPaperModelBinding, state.last_known_good_binding_id)
    if not target or target.model_run_id != state.last_known_good_model_run_id:
        raise StockPaperError("Last-known-good binding evidence is incomplete")
    from app.models import StockModelLifecycleState, StockModelRegistry
    target_model = db.get(StockModelRegistry, target.model_run_id)
    if not target_model:
        raise StockPaperError("Last-known-good model no longer exists")
    if binding_state:
        binding_state.active_binding_id = target.id
        binding_state.changed_by = actor
        binding_state.reason = reason
        binding_state.changed_at = _now()
    else:
        binding_state = StockPaperBindingState(id=1, active_binding_id=target.id, changed_by=actor, reason=reason)
        db.add(binding_state)
    db.flush()  # the lifecycle check below reads the active binding back from the database
    champions = db.scalars(select(StockModelLifecycleState).where(StockModelLifecycleState.lifecycle_state == "champion").with_for_update()).all()
    for champion in champions:
        if champion.model_run_id != target.model_run_id:
            transition_stock_model_lifecycle(db, model_run_id=champion.model_run_id, action="demote", actor=actor, reason=f"Rollback: {reason}")
    target_state = db.get(StockModelLifecycleState, target.model_run_id)
    if target_state and target_state.lifecycle_state != "champion":
        transition_stock_model_lifecycle(db, model_run_id=target.model_run_id, action="rollback", actor=actor, reason=reason)
    _event(db, action="rollback", status="complete", actor=actor, reason=reason, payload={"model_run_id": target.model_run_id, "binding_id": target.id})
    write_audit_log(db, event_type="stock_recovery", action="rollback", status="complete", message=reason, entity_type="stock_model", payload={"model_run_id": target.model_run_id, "binding_id": target.id})
    db.commit()
    return recovery_status(db)


def recovery_status(db: Session) -> dict:
    state = _state(db, for_update=False)
    account = active_paper_account(db)
    events = db.query(StockPaperRecoveryEvent).order_by(StockPaperRecoveryEvent.created_at.desc()).limit(25).all()
    # The watchdog writes one every 30 seconds, so 25 reach back about twelve minutes. The result of the last
    # "Cancel and flatten" is looked up here when its answer was lost, maybe long after the press.
    flatten = (db.query(StockPaperRecoveryEvent).filter_by(action="flatten").order_by(StockPaperRecoveryEvent.id.desc()).first())
    if flatten is not None and all(event.id != flatten.id for event in events):
        events.append(flatten)
    monitoring_event = db.query(StockPaperRecoveryEvent).filter(
        StockPaperRecoveryEvent.action == "monitoring_preflight",
    ).order_by(
        StockPaperRecoveryEvent.created_at.desc(),
        StockPaperRecoveryEvent.id.desc(),
    ).first()
    monitoring_preflight = (
        {
            "status": monitoring_event.status,
            "actor": monitoring_event.actor,
            "reason": monitoring_event.reason,
            "created_at": monitoring_event.created_at.isoformat() if monitoring_event.created_at else None,
            "payload": monitoring_event.payload,
        }
        if monitoring_event
        else None
    )
    if monitoring_event and monitoring_event.status == "blocked":
        latest_snapshot = db.query(StockMonitoringSnapshot).filter_by(
            monitor_key="stock_continuous_monitor",
        ).order_by(
            StockMonitoringSnapshot.generated_at.desc(),
            StockMonitoringSnapshot.id.desc(),
        ).first()
        checked_at_value = (monitoring_event.payload or {}).get("checked_at")
        try:
            blocked_checked_at = (
                datetime.fromisoformat(str(checked_at_value).replace("Z", "+00:00"))
                if checked_at_value
                else monitoring_event.created_at
            )
            blocked_checked_at = _utc(blocked_checked_at) if blocked_checked_at else None
        except (TypeError, ValueError):
            blocked_checked_at = _utc(monitoring_event.created_at) if monitoring_event.created_at else None
        if latest_snapshot and blocked_checked_at and _utc(latest_snapshot.generated_at) > blocked_checked_at:
            monitoring_clear, monitoring_reason = _fresh_monitoring_is_clear(db, _now())
            if monitoring_clear:
                monitoring_preflight = {
                    "status": "clear",
                    "actor": latest_snapshot.source,
                    "reason": monitoring_reason,
                    "created_at": latest_snapshot.created_at.isoformat() if latest_snapshot.created_at else None,
                    "payload": {
                        "checked_at": _utc(latest_snapshot.generated_at).isoformat(),
                        "evidence_generated_at": _utc(latest_snapshot.generated_at).isoformat(),
                    },
                }
    from app.services.stock_restart_grace import restart_warmup_status

    restart_warmup = restart_warmup_status(db)
    reported_status = state.status
    if restart_warmup.get("active") and state.status in {"armed", "resumable"}:
        # Derived, never persisted: entry gates treat it as not ready.
        reported_status = "warming_up"
    automatic_review_status = (
        "blocked"
        if state.accounting_review_required
        else "complete"
        if state.accounting_reviewed_by == AUTOMATIC_RECOVERY_ACTOR
        else "not_required"
    )
    return {
        "status": reported_status,
        "persisted_status": state.status,
        "restart_warmup": restart_warmup,
        "flatten_policy": state.flatten_policy,
        "cooldown_until": state.cooldown_until.isoformat() if state.cooldown_until else None,
        "pause_reason": state.pause_reason,
        "last_known_good_model_run_id": state.last_known_good_model_run_id,
        "last_known_good_binding_id": state.last_known_good_binding_id,
        "last_monitor_heartbeat_at": state.last_monitor_heartbeat_at.isoformat() if state.last_monitor_heartbeat_at else None,
        "last_watchdog_heartbeat_at": state.last_watchdog_heartbeat_at.isoformat() if state.last_watchdog_heartbeat_at else None,
        "last_revalidation_at": state.last_revalidation_at.isoformat() if state.last_revalidation_at else None,
        "accounting_review_required": state.accounting_review_required,
        "accounting_reviewed_at": state.accounting_reviewed_at.isoformat() if state.accounting_reviewed_at else None,
        "accounting_reviewed_by": state.accounting_reviewed_by,
        "accounting_review_reason": state.accounting_review_reason,
        "automatic_review_enabled": True,
        "automatic_review_status": automatic_review_status,
        "last_monitoring_preflight": monitoring_preflight,
        "account_status": account.status if account else "uninitialized",
        "accounting_residual": bool(account.unexplained_residual) if account else False,
        "account_reconciliation_required": bool(account.reconciliation_required) if account else True,
        "account_halt_reason": account.halt_reason if account else "Stock paper account is not initialized",
        "accounting_verified": bool(account.accounting_verified) if account else False,
        "costs_known": bool(account.costs_known) if account else False,
        "auto_resume": auto_resume_projection(db),
        "split_review": split_review(db, account),
        "settlement_review": settlement_review(db, account),
        "events": [{"id": event.id, "action": event.action, "status": event.status, "actor": event.actor, "reason": event.reason, "created_at": event.created_at.isoformat() if event.created_at else None, "payload": event.payload} for event in events],
    }


def recovery_evidence(db: Session) -> dict:
    """Return the non-sensitive broker evidence behind the accounting proof.

    The accounting digest is intentionally calculated from immutable broker
    payloads, but reviewers should not need access to those payloads (which may
    contain broker-specific fields). This projection exposes only identifiers
    and timestamps, never credentials, prices, balances, fees, or P/L.
    """
    state = _state(db, for_update=False)
    account = active_paper_account(db)
    if account is None:
        return {
            "status": state.status,
            "accounting_review_digest": state.accounting_review_digest,
            "proof_digest": state.accounting_review_digest,
            "proof_digest_algorithm": "sha256",
            "proof_digest_status": "not_recorded" if not state.accounting_review_digest else "unverifiable",
            "broker_evidence": {
                "account": None,
                "positions": [],
                "fills": [],
                "activities": [],
                "orders": [],
            },
            "reconciliation": None,
            "evidence_identifiers": {
                "broker_account_id": None,
                "broker_activity_ids": [],
                "broker_order_ids": [],
                "client_order_ids": [],
            },
        }

    positions = db.query(StockPaperPosition).filter_by(account_id=account.id).order_by(
        StockPaperPosition.symbol
    ).all()
    fills = db.query(StockPaperFill).filter_by(account_id=account.id).order_by(
        StockPaperFill.broker_activity_id
    ).all()
    activities = db.query(StockPaperBrokerActivity).filter_by(account_id=account.id).order_by(
        StockPaperBrokerActivity.broker_activity_id
    ).all()
    orders = db.query(StockPaperOrder).filter_by(account_id=account.id).order_by(
        StockPaperOrder.client_order_id
    ).all()
    latest_snapshot = db.query(StockPaperEquitySnapshot).filter_by(
        account_id=account.id
    ).order_by(
        StockPaperEquitySnapshot.observed_at.desc(),
        StockPaperEquitySnapshot.id.desc(),
    ).first()

    proof_digest = state.accounting_review_digest
    current_digest = _accounting_review_digest(account, db)
    proof_digest_status = (
        "not_recorded"
        if not proof_digest
        else "current"
        if proof_digest == current_digest
        else "stale"
    )
    broker_order_ids = sorted({
        value for value in (
            [fill.broker_order_id for fill in fills]
            + [order.broker_order_id for order in orders]
        )
        if value
    })
    client_order_ids = sorted({
        order.client_order_id for order in orders if order.client_order_id
    })

    return {
        "status": state.status,
        "accounting_review_required": state.accounting_review_required,
        "accounting_reviewed_at": (
            state.accounting_reviewed_at.isoformat()
            if state.accounting_reviewed_at
            else None
        ),
        "accounting_reviewed_by": state.accounting_reviewed_by,
        "accounting_review_reason": state.accounting_review_reason,
        "accounting_review_digest": proof_digest,
        "proof_digest": proof_digest,
        "proof_digest_algorithm": "sha256",
        "proof_digest_status": proof_digest_status,
        "broker_evidence": {
            "account": {
                "database_id": account.id,
                "broker": account.broker,
                "broker_account_id": account.broker_account_id,
            },
            "positions": [
                {"database_id": row.id, "symbol": row.symbol}
                for row in positions
            ],
            "fills": [
                {
                    "database_id": row.id,
                    "broker_activity_id": row.broker_activity_id,
                    "broker_order_id": row.broker_order_id,
                    "order_database_id": row.order_id,
                    "filled_at": row.filled_at.isoformat() if row.filled_at else None,
                }
                for row in fills
            ],
            "activities": [
                {
                    "database_id": row.id,
                    "broker_activity_id": row.broker_activity_id,
                    "activity_type": row.activity_type,
                    "occurred_at": row.occurred_at.isoformat() if row.occurred_at else None,
                }
                for row in activities
            ],
            "orders": [
                {
                    "database_id": row.id,
                    "client_order_id": row.client_order_id,
                    "broker_order_id": row.broker_order_id,
                    "status": row.status,
                }
                for row in orders
            ],
        },
        "reconciliation": {
            "snapshot_database_id": latest_snapshot.id if latest_snapshot else None,
            "observed_at": latest_snapshot.observed_at.isoformat() if latest_snapshot else None,
            "source": latest_snapshot.source if latest_snapshot else None,
            "last_reconciled_at": (
                account.last_reconciled_at.isoformat()
                if account.last_reconciled_at
                else None
            ),
        },
        "evidence_identifiers": {
            "broker_account_id": account.broker_account_id,
            "broker_activity_ids": [row.broker_activity_id for row in activities],
            "broker_order_ids": broker_order_ids,
            "client_order_ids": client_order_ids,
        },
    }


def run_stock_watchdog(db: Session) -> dict:
    from app.services.stock_restart_grace import (
        heartbeat_explained_by_restart,
        open_restart_grace,
        record_restart_deferral,
    )

    state = _state(db)
    # Decide (once per supervised boot) before this run refreshes the watchdog
    # heartbeat, so the previous generation's heartbeat is the evidence used.
    grace = open_restart_grace(
        db,
        now=_now(),
        recovery_status=state.status,
        prior_watchdog_heartbeat_at=state.last_watchdog_heartbeat_at,
        source="stock_watchdog",
    )
    # Recording that decision takes the audit writers' lock, and a pause below
    # can wait over a minute for an account a reconciliation holds. Keeping the
    # lock through that wait stopped every other audit writer, the kill switch
    # included.
    db.commit()
    state = _state(db)
    account = active_paper_account(db)
    # Read the clock after the evidence. ``_state`` waits for the recovery
    # row lock; on a loaded VM that wait exceeded the future-date tolerance
    # while reconciliation wrote a newer heartbeat, and the watchdog paused on
    # a "future-dated" heartbeat after each boot (2026-11-02, 2026-11-04 twice).
    now = _now()
    observations = []
    if account:
        observations.append((account.last_reconciled_at, "broker reconciliation heartbeat"))
    observations.append((state.last_monitor_heartbeat_at, "continuous monitor heartbeat"))
    reasons = []
    deferred = []
    for observed, label in observations:
        issue = _heartbeat_issue(observed, now, label)
        if not issue:
            continue
        # Only a stale heartbeat last written before the restart is deferred;
        # missing or future-dated evidence is never restart-explained.
        if issue.endswith(" is stale") and heartbeat_explained_by_restart(observed, grace):
            deferred.append(issue)
        else:
            reasons.append(issue)
    if reasons and (account is None or account.status != "halted"):
        rule = db.query(RiskRule).filter(RiskRule.is_active.is_(True)).order_by(RiskRule.id).first()
        enter_stock_recovery(
            db,
            reason="Independent watchdog: " + "; ".join(reasons + deferred),
            actor="stock_watchdog",
            # What was tradable before this pause, so a transient heartbeat
            # gap can be undone once fresh evidence arrives (see
            # restore_after_transient_heartbeat_pause).
            context={
                "prior_status": state.status,
                "prior_kill_switch": bool((rule.value or {}).get("kill_switch_enabled")) if rule else None,
                "heartbeat_reasons": reasons + deferred,
            },
        )
        status = "paused"
    elif deferred and (account is None or account.status != "halted"):
        record_restart_deferral(db, grace, source="stock_watchdog", deferred=deferred, now=now)
        status = "warming_up"
    else:
        status = "clear"
    details = {"reasons": reasons}
    if deferred:
        details |= {
            "restart_deferred": deferred,
            "restart_grace_until": grace["grace_until"].isoformat() if grace.get("grace_until") else None,
            "boot_id": grace.get("boot_id"),
        }
    record_stock_watchdog_heartbeat(db, status=status, details=details)
    db.commit()
    result = {"status": status, "reasons": reasons, "generated_at": now}
    if deferred:
        result["deferred"] = deferred
        result["restart_grace"] = {
            "boot_id": grace.get("boot_id"),
            "grace_until": grace["grace_until"].isoformat() if grace.get("grace_until") else None,
        }
    return result
