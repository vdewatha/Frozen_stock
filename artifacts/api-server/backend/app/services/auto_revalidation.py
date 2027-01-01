"""Automatic paper re-arm after a system pause clears.

The watchdog, monitor and recovery automation pause paper trading on stale
heartbeats, monitoring breaches and uncertain broker evidence. Each pause used
to wait for an operator click on "Resume paper recovery" even after every gate
had cleared, which left the bot idle for whole sessions. The owner asked for a
self-sufficient bot, so this job runs the same operator revalidation
(``resume_stock_paper_after_revalidation``, with all of its gates) once:

* every pause since trading was last allowed came from a system actor: a
  system pause that lands on top of an operator's does not hide it;
* no operator's kill switch is on, whether pressed before or during the pause
  (``stock_recovery.operator_hold`` decides both);
* the cooldown has passed and monitoring evidence is fresh and clear; and
* fewer than ``paper_auto_revalidation_max_per_day`` automatic re-arms ran in
  the last 24 hours (a pause loop then waits for a human and raises a warning).

It is paper-only and never runs while live trading is allowed.

Once recovery is tradable again it also closes the alerts raised for pauses
that have since cleared. Only the explained-halt resume closed its own alerts;
after a re-arm or a heartbeat restore the critical pause alerts stayed open,
and the launch-admission gate refused every paper BUY while any was open.
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone

from sqlalchemy.orm import Session

from app.core.config import settings
from app.models import Notification, StockPaperRecoveryEvent
from app.services.audit import write_audit_log
from app.services.notifications import create_notification
from app.services.stock_paper_ledger import StockPaperError, active_paper_account
from app.services.stock_recovery import (
    AUTOMATIC_RECOVERY_ACTOR,
    _fresh_monitoring_is_clear,
    _state,
    _utc,
    operator_hold,
    resume_stock_paper_after_revalidation,
)

UTC = timezone.utc
AUTO_REVALIDATION_ACTOR = "stock_auto_revalidation"
WAITING_STATUSES = frozenset({"cooldown", "revalidation_required", "paused"})
BUDGET_CATEGORY = "paper_auto_revalidation"
TRADABLE_STATUSES = frozenset({"armed", "resumable"})
# Recovery events that return paper trading to a tradable state.
CLEARING_ACTIONS = ("resume", "automatic_resume", "automatic_restore")
# Alerts raised when a pause starts, or while a pause loop waits for a person;
# each describes that pause only. The loop warning stays silent while one is
# open, so one left open after the resume was the last ever raised.
PAUSE_NOTICES = {
    BUDGET_CATEGORY: frozenset({"auto_revalidation"}),
    "stock_recovery": frozenset({"stock_recovery_pause", "stock_explained_halt_automation"}),
    "stock_monitoring": frozenset({"stock_monitoring"}),
}


def close_cleared_pause_notices(db: Session, state, now: datetime) -> list[int]:
    """Resolve pause alerts older than the latest clearing event.

    Acts only while recovery is tradable and no pause happened after that
    event, so an alert for a pause still in force is never closed. Monitoring
    and recovery gates were re-checked by the clearing event itself.
    """
    if state.status not in TRADABLE_STATUSES:
        return []
    cleared = (
        db.query(StockPaperRecoveryEvent)
        .filter(StockPaperRecoveryEvent.action.in_(CLEARING_ACTIONS))
        .order_by(StockPaperRecoveryEvent.id.desc())
        .first()
    )
    if cleared is None or cleared.created_at is None:
        return []
    newer_pause = db.query(StockPaperRecoveryEvent.id).filter(
        StockPaperRecoveryEvent.action == "pause", StockPaperRecoveryEvent.id > cleared.id,
    ).first()
    if newer_pause is not None:
        return []
    cleared_at = _utc(cleared.created_at).replace(tzinfo=None)
    closed = []
    for category, sources in PAUSE_NOTICES.items():
        for notification in db.query(Notification).filter(
            Notification.category == category,
            Notification.source.in_(tuple(sources)),
            Notification.status != "resolved",
            Notification.created_at <= cleared_at,
        ).all():
            stamp = now.replace(tzinfo=None)
            notification.status = "resolved"
            notification.acknowledged_at = notification.acknowledged_at or stamp
            notification.resolved_at = stamp
            notification.updated_at = stamp
            closed.append(notification.id)
    if closed:
        write_audit_log(
            db, event_type="stock_recovery", action="close_cleared_pause_notices", status="complete",
            message=f"Closed {len(closed)} alerts for pauses cleared by recovery event {cleared.id}",
            entity_type="stock_paper",
            payload={"notification_ids": sorted(closed), "cleared_by_event_id": cleared.id,
                     "cleared_by_action": cleared.action, "actor": AUTO_REVALIDATION_ACTOR},
        )
        db.commit()
    return sorted(closed)


def close_answered_accounting_notices(db: Session, state, now: datetime) -> list[int]:
    """Resolve "Automatic paper-account recovery is blocked" once the account it speaks of is in order.

    It is raised for a cash difference nobody could explain, and nothing
    closed it: after the broker's cash matched again every paper BUY stayed
    refused until someone resolved the alert by hand. In order means recovery
    is tradable, no accounting review is asked for, and a reconciliation newer
    than the alert found the account reconciled with no unexplained residual.
    """
    account = active_paper_account(db)
    if (
        state.status not in TRADABLE_STATUSES
        or state.accounting_review_required
        or account is None
        or account.status != "reconciled"
        or account.reconciliation_required
        or account.unexplained_residual
        or account.last_reconciled_at is None
    ):
        return []
    reconciled_at = _utc(account.last_reconciled_at).replace(tzinfo=None)
    stamp = now.replace(tzinfo=None)
    closed = []
    for notification in db.query(Notification).filter(
        Notification.category == "stock_recovery",
        Notification.source == AUTOMATIC_RECOVERY_ACTOR,
        Notification.status != "resolved",
        Notification.created_at < reconciled_at,
    ).all():
        notification.status = "resolved"
        notification.acknowledged_at = notification.acknowledged_at or stamp
        notification.resolved_at = stamp
        notification.updated_at = stamp
        closed.append(notification.id)
    if closed:
        write_audit_log(
            db, event_type="stock_recovery", action="close_answered_accounting_notices", status="complete",
            message=f"Closed {len(closed)} accounting alerts: the account has reconciled with no unexplained residual",
            entity_type="stock_paper",
            payload={"notification_ids": sorted(closed), "reconciled_at": _utc(account.last_reconciled_at).isoformat(),
                     "actor": AUTO_REVALIDATION_ACTOR},
        )
        db.commit()
    return sorted(closed)


def _budget_notice(db: Session, count: int) -> None:
    open_notice = db.query(Notification).filter(
        Notification.category == BUDGET_CATEGORY, Notification.status != "resolved",
    ).first()
    if open_notice is None:
        create_notification(
            db,
            category=BUDGET_CATEGORY,
            severity="warning",
            source="auto_revalidation",
            title="Paper bot paused repeatedly; automatic re-arm is waiting for review",
            message=(
                f"{count} automatic re-arms ran in the last 24 hours. The bot stays paused "
                "until someone resumes it from Risk & Safety, Recovery."
            ),
            commit=False,
        )


def run_auto_revalidation(db: Session, *, now: datetime | None = None) -> dict:
    now = _utc(now or datetime.now(UTC))
    if not settings.paper_auto_revalidation_enabled or settings.allow_live_trading:
        return {"status": "disabled"}
    state = _state(db, for_update=False)
    if state.status not in WAITING_STATUSES:
        closed = close_cleared_pause_notices(db, state, now) + close_answered_accounting_notices(db, state, now)
        return {"status": "not_paused", "recovery_status": state.status,
                **({"closed_notification_ids": closed} if closed else {})}
    if state.cooldown_until and _utc(state.cooldown_until) > now:
        return {"status": "cooldown", "until": _utc(state.cooldown_until).isoformat()}
    pause = (
        db.query(StockPaperRecoveryEvent)
        .filter(StockPaperRecoveryEvent.action == "pause")
        .order_by(StockPaperRecoveryEvent.id.desc())
        .first()
    )
    hold = "No recorded pause explains the halt" if pause is None else operator_hold(db)
    if hold is not None:
        return {"status": "operator_hold", "reason": hold}
    since = now - timedelta(hours=24)
    recent = db.query(StockPaperRecoveryEvent).filter(
        StockPaperRecoveryEvent.action == "resume",
        StockPaperRecoveryEvent.actor == AUTO_REVALIDATION_ACTOR,
        StockPaperRecoveryEvent.created_at >= since,
    ).count()
    if recent >= settings.paper_auto_revalidation_max_per_day:
        _budget_notice(db, recent)
        db.commit()
        return {"status": "budget_exhausted", "recent_auto_resumes": recent}
    # Check monitoring first: a refused resume records a preflight event, and
    # this job runs every two minutes.
    clear, reason = _fresh_monitoring_is_clear(db, now)
    if not clear:
        return {"status": "waiting", "reason": reason}
    from app.services.stock_recovery import RecoveryAccountBusy

    try:
        status = resume_stock_paper_after_revalidation(
            db,
            actor=AUTO_REVALIDATION_ACTOR,
            reason=f"Automatic revalidation after system pause: {(pause.reason or '')[:200]}",
            wait_for_account=False,
            automatic=True,
        )
    except RecoveryAccountBusy as exc:
        return {"status": "busy", "reason": str(exc)}
    except StockPaperError as exc:
        db.rollback()
        return {"status": "blocked", "reason": str(exc)}
    return {"status": "resumed", "recovery_status": status.get("status")}
