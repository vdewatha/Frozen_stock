from __future__ import annotations

import hashlib
import re
from datetime import datetime, timezone
from typing import Optional

from sqlalchemy import and_, or_
from sqlalchemy.orm import Session

from app.core.config import settings
from app.models import Notification

SEVERITY_ORDER = {"info": 0, "warning": 1, "critical": 2}
# entity_type of the warning that records a research job lost with its process.
LOST_RESEARCH_JOB_ENTITY = "lost_research_job"


# The scheduled jobs whose failure says something about the orders, the account
# or the prices orders are sent on. A failure of any other job (news, reports,
# research, a weekly review) stays a critical alert, but it no longer stops
# trading: one crashed job held every order back for most of 2026-12-07 to
# 12-18. Each job here runs every few minutes in a session, so its next
# healthy run closes the alert. The slow book and the cost probes are left out:
# an order whose outcome they cannot confirm halts the account itself.
ORDER_SAFETY_JOB_SOURCES = (
    "paper_trading_signal_job",
    "stock_paper_broker_reconciliation_job",
    "stock_monitoring_job",
    "intraday_market_data_import",
)
# The alert that names an account halt. The halted account already refuses
# every order; the alert must not go on refusing them once the halt is gone.
ACCOUNT_HALT_CATEGORY = "stock_paper_account_halt"
# One holding that only a person can decide to sell. Stopping the other orders would not help it.
LEFT_UNSOLD_CATEGORY = "stock_exit_left_unsold"
# The short pilot trades its own account; its alert must not stop the main one.
SHORT_PILOT_CATEGORY = "short_pilot"
NON_BLOCKING_CATEGORIES = ("deployment_monitor", "scanner_refresh", ACCOUNT_HALT_CATEGORY, LEFT_UNSOLD_CATEGORY,
                           SHORT_PILOT_CATEGORY)


def trading_blocking_critical_filter():
    """SQL condition for open critical notifications that should block paper trading.

    Alerts outside ``scheduled_job`` (monitoring, recovery, risk, operational
    hardening) block as before; a job alert blocks only for an order-safety job.
    """
    return and_(
        Notification.status != "resolved",
        Notification.severity == "critical",
        Notification.category.notin_(NON_BLOCKING_CATEGORIES),
        # NULL-safe: a job alert without a source still blocks.
        or_(Notification.category != "scheduled_job", Notification.source.is_(None),
            Notification.source.in_(ORDER_SAFETY_JOB_SOURCES)),
    )


def create_notification(
    db: Session,
    *,
    category: str,
    severity: str,
    source: str,
    title: str,
    message: str,
    entity_type: Optional[str] = None,
    entity_id: Optional[int] = None,
    payload: Optional[dict] = None,
    commit: bool = False,
) -> Notification:
    notification = Notification(
        category=category,
        severity=severity,
        status="open",
        source=source,
        title=title,
        message=message,
        entity_type=entity_type,
        entity_id=entity_id,
        payload=payload or {},
    )
    db.add(notification)
    if SEVERITY_ORDER.get(str(severity).lower(), 0) >= SEVERITY_ORDER.get(str(settings.alert_min_severity).lower(), 1):
        # Warning/critical alerts also go to the external delivery outbox.
        from app.services.alert_delivery import queue_notification

        queue_notification(db, notification)
    if commit:
        db.commit()
        db.refresh(notification)
    return notification


def rewrite_alert(db: Session, row: Notification, *, message: str, title: Optional[str] = None) -> None:
    """Make an open alert say what is true now, also on the phone: that still shows what was sent first.

    Sent again only when the words changed, and the same words at most once in
    the window for repeats. Another number in them is no news. The caller commits.
    """
    changed = (title or row.title, message) != (row.title, row.message)
    row.title, row.message = title or row.title, message
    if changed:
        from app.services.alert_delivery import notification_dedupe_key, queue_external_alert

        words = re.sub(r"[0-9]+(?:[.,][0-9]+)*", "#", f"{row.title} {message}")
        digest = hashlib.sha256(words.encode()).hexdigest()[:16]
        queue_external_alert(db, severity=row.severity, title=row.title, message=message, notification_id=row.id,
                             dedupe_key=f"{notification_dedupe_key(row)[:230]}:{digest}")


def list_notifications(
    db: Session,
    *,
    status: Optional[str] = None,
    category: Optional[str] = None,
    severity: Optional[str] = None,
    limit: int = 50,
) -> list[Notification]:
    query = db.query(Notification)
    if status:
        query = query.filter(Notification.status == status)
    if category:
        query = query.filter(Notification.category == category)
    if severity:
        query = query.filter(Notification.severity == severity)
    return query.order_by(Notification.created_at.desc()).limit(min(limit, 200)).all()


def acknowledge_notification(db: Session, notification_id: int) -> Notification:
    notification = db.query(Notification).filter(Notification.id == notification_id).one_or_none()
    if not notification:
        raise ValueError(f"Unknown notification: {notification_id}")
    if notification.status == "open":
        notification.status = "acknowledged"
        notification.acknowledged_at = datetime.utcnow()
        notification.updated_at = datetime.utcnow()
    db.commit()
    db.refresh(notification)
    return notification


def resolve_notification(db: Session, notification_id: int) -> Notification:
    notification = db.query(Notification).filter(Notification.id == notification_id).one_or_none()
    if not notification:
        raise ValueError(f"Unknown notification: {notification_id}")
    notification.status = "resolved"
    if not notification.acknowledged_at:
        notification.acknowledged_at = datetime.utcnow()
    notification.resolved_at = datetime.utcnow()
    notification.updated_at = datetime.utcnow()
    db.commit()
    db.refresh(notification)
    return notification


def resolve_successful_job_notifications(db: Session, source: str) -> int:
    """Close prior critical incidents only after the same job succeeds again.

    The same success closes the job's "lost with its process" records
    (app/tasks/research_worker.py): the run that covers the loss has happened.
    """
    notifications = (
        db.query(Notification)
        .filter(
            Notification.category == "scheduled_job",
            or_(Notification.severity == "critical", Notification.entity_type == LOST_RESEARCH_JOB_ENTITY),
            Notification.status.in_(("open", "acknowledged")),
            Notification.source == source,
        )
        .all()
    )
    if not notifications:
        return 0
    now = datetime.utcnow()
    for notification in notifications:
        notification.status = "resolved"
        notification.acknowledged_at = notification.acknowledged_at or now
        notification.resolved_at = now
        notification.updated_at = now
    return len(notifications)


def close_earlier_notices(db: Session, source: str) -> None:
    """A new info notice of this source takes the place of the open ones before it. The caller commits."""
    now = datetime.utcnow()
    for row in db.query(Notification).filter(
        Notification.source == source, Notification.severity == "info", Notification.status != "resolved",
    ).all():
        row.status, row.resolved_at, row.updated_at = "resolved", now, now


def keep_one_warning(db: Session, source: str, title: str, message: Optional[str]) -> None:
    """One open warning while ``message`` says what is missing; ``None`` closes it. Commits. Never stops trading."""
    row = db.query(Notification).filter(
        Notification.source == source, Notification.status != "resolved").first()
    now = datetime.utcnow()
    if message is None:
        if row is None:
            return
        row.status, row.resolved_at, row.updated_at = "resolved", now, now
    elif row is None:
        create_notification(db, category="market_data", severity="warning", source=source, title=title, message=message)
    else:
        row.message, row.updated_at = message, now
    db.commit()


def tell_about_missing_prices(db: Session, symbols: list[str], *, now: Optional[datetime] = None) -> None:
    """A warning while most stocks lack the previous session's daily price.

    The daily strategies skip it (strategy_execution_policy.stale_signal_bar) and
    nothing else said so: the import ends without an error, and readiness calls
    daily prices stale only after a week.
    """
    from app.models import MarketPrice
    from app.services.strategy_execution_policy import ET, previous_session
    from app.services.trusted_data import TRUSTED_SOURCES

    needed = previous_session((now or datetime.now(timezone.utc)).astimezone(ET).date())
    there = db.query(MarketPrice.symbol).filter(
        MarketPrice.symbol.in_(symbols), MarketPrice.price_date >= needed, MarketPrice.source.in_(TRUSTED_SOURCES),
    ).distinct().count()
    keep_one_warning(db, "daily_prices_missing", "Daily prices are missing", None if 2 * there >= len(symbols) else (
        f"Only {there} of {len(symbols)} stocks have a daily price for {needed.isoformat()}. The daily strategies do "
        "not buy a stock without it; stops, sales and the fund book go on. The app tries again at 8:15 and 17:15 New York time, and this warning closes "
        "once the prices are there. If it is still open tomorrow, check the price providers."))


LEARNING_SCOPE_SOURCE_PREFIX = "strategy_learning_scope_job:"


def resolve_obsolete_learning_scope_alerts(db: Session) -> dict:
    """Close scope-job alerts that can never clear by a successful rerun.

    A scope alert closes when the same scope succeeds again. Two kinds never
    will: target-weight rows with no indicator class (``passive_arm``,
    ``defensive_tsmom_iv``; about 216 alerts on 2026-11-09 before PR #54 skipped
    them) and symbols deactivated after the scope was planned (ALGN, ABNB, BDX).
    Their scopes are now skipped without a rerun, so the old alerts stayed open
    and held the readiness "Scheduler health" check blocked for a day. The
    caller commits.
    """
    from app.models import Asset
    from app.services.strategies.registry import is_known_strategy

    rows = (
        db.query(Notification)
        .filter(
            Notification.category == "scheduled_job",
            Notification.status != "resolved",
            Notification.source.like(f"{LEARNING_SCOPE_SOURCE_PREFIX}%"),
        )
        .all()
    )
    if not rows:
        return {"resolved": 0, "unknown_strategy": 0, "inactive_symbol": 0}
    active = {symbol for (symbol,) in db.query(Asset.symbol).filter(Asset.is_active.is_(True)).all()}
    now = datetime.utcnow()
    counts = {"unknown_strategy": 0, "inactive_symbol": 0}
    for row in rows:
        parts = str(row.source)[len(LEARNING_SCOPE_SOURCE_PREFIX):].split(":", 1)
        if len(parts) != 2 or not parts[0] or not parts[1]:
            continue
        symbol, slug = parts[0].strip().upper(), parts[1].strip()
        if not is_known_strategy(slug):
            counts["unknown_strategy"] += 1
        elif symbol not in active:
            counts["inactive_symbol"] += 1
        else:
            continue
        row.status = "resolved"
        row.acknowledged_at = row.acknowledged_at or now
        row.resolved_at = now
        row.updated_at = now
    return {"resolved": counts["unknown_strategy"] + counts["inactive_symbol"], **counts}
