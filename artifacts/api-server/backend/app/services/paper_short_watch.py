"""Tells a person when an open short is not being watched.

The short pilot has no stop at the broker: its own worker checks every held
short once a minute and covers it. A worker that is refused, blocked or gone
therefore leaves a position whose loss has no limit, and it reported that only
on its own page. This check runs in another process, so it also sees a worker
that has died.
"""
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from zoneinfo import ZoneInfo

from sqlalchemy.orm import Session

from app.models import AuditLog, Notification
from app.models.paper_short_pilot import PaperShortOrder
from app.services.exchange_sessions import session_bounds
from app.services.notifications import SHORT_PILOT_CATEGORY, create_notification

UTC = timezone.utc
SOURCE = "paper_short_watch"
# Ten market minutes: a cover that does not fill is cancelled after two
# minutes and sent again after three, so a healthy worker answers well inside.
UNWATCHED_AFTER = timedelta(minutes=10)


def _utc(value: datetime) -> datetime:
    return value.replace(tzinfo=UTC) if value.tzinfo is None else value.astimezone(UTC)


def shorts_at_risk(db: Session, *, opened_before: datetime) -> dict[str, Decimal]:
    """Short shares per symbol; an entry still unresolved counts in full.

    Its fill may not have been read yet: a worker that dies just after sending
    leaves the row without one.
    """
    held: dict[str, Decimal] = {}
    last_entry: dict[str, datetime] = {}
    for row in db.query(PaperShortOrder).filter(PaperShortOrder.status != "blocked").all():
        filled = row.filled_quantity
        if row.intent == "open_short":
            if row.active_slot is not None:
                filled = row.quantity
            held[row.symbol] = held.get(row.symbol, Decimal("0")) + filled
            if filled:
                last_entry[row.symbol] = max(_utc(row.created_at), last_entry.get(row.symbol, _utc(row.created_at)))
        else:
            held[row.symbol] = held.get(row.symbol, Decimal("0")) - filled
    return {symbol: quantity for symbol, quantity in held.items()
            if quantity > 0 and last_entry[symbol] <= opened_before}


def _watched(cycle: dict) -> set[str]:
    """Symbols whose exit this cycle judged, or sent a cover for."""
    symbols = {row.get("symbol") for row in cycle.get("decisions") or [] if row.get("action") == "hold_short"}
    if cycle.get("action") == "cover_short":
        symbols.add((cycle.get("order") or {}).get("symbol"))
    return symbols


def check_short_watch(db: Session, *, now: datetime | None = None) -> dict:
    """Raise or close the alert. Sends no order. The caller commits."""
    now = now or datetime.now(UTC)
    bounds = session_bounds(now.astimezone(ZoneInfo("America/New_York")).date())
    at_risk = shorts_at_risk(db, opened_before=now - UNWATCHED_AFTER)
    alert = db.query(Notification).filter(
        Notification.category == SHORT_PILOT_CATEGORY, Notification.source == SOURCE,
        Notification.status != "resolved",
    ).order_by(Notification.id.desc()).first()
    if at_risk:
        # Outside the session no cover can be sent; after the open the worker gets its ten minutes.
        if bounds is None or not bounds[0] + UNWATCHED_AFTER <= now < bounds[1]:
            return {"status": "not_due", "short_symbols": sorted(at_risk)}
        cycles = [row.payload or {} for row in db.query(AuditLog).filter(
            AuditLog.event_type == "development_paper_short", AuditLog.action == "automation_cycle",
        ).order_by(AuditLog.id.desc()).limit(60).all()]
        recent = [cycle for cycle in cycles
                  if cycle.get("checked_at") and _utc(datetime.fromisoformat(cycle["checked_at"])) > now - UNWATCHED_AFTER]
        unwatched = sorted(set(at_risk) - set().union(*(_watched(cycle) for cycle in recent)))
    else:
        recent, unwatched = [], []
    if not unwatched:
        if alert is not None:
            stamp = now.astimezone(UTC).replace(tzinfo=None)
            alert.status, alert.resolved_at, alert.updated_at = "resolved", stamp, stamp
        return {"status": "clear", "short_symbols": sorted(at_risk)}
    reason = "The worker has not run."
    if recent:
        latest = recent[0]
        reason = str(latest.get("reason") or next(
            (row["reason"] for row in latest.get("decisions") or [] if row.get("reason")), latest.get("action")))
    told = set((alert.payload or {}).get("symbols") or []) if alert is not None else set()
    if not told.issuperset(unwatched):
        if alert is not None:  # another short has joined: say so with an alert that names them all
            stamp = now.astimezone(UTC).replace(tzinfo=None)
            alert.status, alert.resolved_at, alert.updated_at = "resolved", stamp, stamp
        shares = ", ".join(f"{symbol} ({at_risk[symbol].normalize():f} shares)" for symbol in unwatched)
        create_notification(
            db, category=SHORT_PILOT_CATEGORY, severity="critical", source=SOURCE,
            title="An open short has no working stop",
            message=(f"The short pilot could not check its exit for {shares} in the last ten minutes. It has no stop at "
                     f"the broker. Last reason: {reason} If this alert stays open, buy the shares back in Alpaca's "
                     "dashboard for the short paper account. Buy them once only: the pilot does not count a purchase "
                     "it did not make, so this alert then stays open."),
            entity_type="paper_short_pilot", payload={"symbols": unwatched, "reason": reason, "dedupe_key": f"{SOURCE}:{','.join(unwatched)}"},
        )
    return {"status": "unwatched", "short_symbols": unwatched, "reason": reason}
