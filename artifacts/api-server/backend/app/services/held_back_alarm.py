"""Alarm on a session in which the bot wanted to trade, was held back, and sent nothing.

On 2026-11-09 every autonomous order was refused all session (launch admission
failed on research-job alerts, the slow book had no fresh VOO/SGOV price) and
nothing said so: 279 signal cycles logged ``submitted=0``, the slow book's
tranche and every cost-probe tick were refused, and it was found the next
evening by reading the logs. A day with no orders is often fine (no signal, no
tranche due, the week's probes done); a day on which something *wanted* to
trade and a system gate stopped it is not.

The signal cycle, the slow book's rebalance and the cost probes record each
held-back attempt here (Redis, per ET day; advisory, never raises). During the
session ``check_held_back_session`` opens one warning per day while any source
was held back and none of *its own* orders reached the broker, and resolves it
once each held-back source has sent one. (2026-11-10: the first cost probe
went out at 10:30 while the slow book stayed stuck on SGOV; judging all
sources together would have hidden that.) The slow book sends in two halves, a sale and
the buy it pays for, so only an order sent after its last refusal clears it: a sale at 10:30
does not hide a buy refused at 11:30. A later run that finds the book on target, or no tranche
due, clears it too: nothing is left to send, so no order would ever come. A warning, not critical: a critical alert would
itself fail the launch-admission notifications gate.
"""
from __future__ import annotations

import logging
from collections import Counter
from datetime import date, datetime, timedelta, timezone
from typing import Any, Mapping, Optional
from zoneinfo import ZoneInfo

from sqlalchemy.orm import Session

from app.core.config import settings

logger = logging.getLogger(__name__)

UTC = timezone.utc
ET = ZoneInfo("America/New_York")
KEY_PREFIX = "held-back:"
KEY_TTL_SECONDS = 3 * 24 * 60 * 60
NOTIFICATION_SOURCE = "held_back_session"
NOTIFICATION_CATEGORY = "paper_execution"
# Give the first rebalance (10:30 ET) and probe ticks a chance before judging.
FIRST_CHECK_AFTER_OPEN = timedelta(minutes=60)
SOURCE_LABELS = {
    "signals": "strategy signals",
    "target_weight": "slow book (VOO/SGOV)",
    "cost_probe": "cost probes",
}
# Order sources that show a held-back source did trade today.
SOURCE_ORDER_SOURCES = {
    "signals": ("scheduled_paper_signal", "paper_exploration"),
    "target_weight": ("target_weight_book",),
    "cost_probe": ("cost_probe",),
}
# Sources that clear only with an order sent after they were last held back.
CLEARED_BY_A_LATER_ORDER = frozenset({"target_weight"})
# Signal results refused by a system gate rather than by a strategy rule.
SIGNAL_GATE_PREFIXES = (
    "Scheduled paper execution blocked by launch admission",
    "Stock paper exposure is blocked until reconciled",
)
# entry_protections.py: the closing buffer, for entries of every strategy.
TOO_LATE_TODAY = "no new entries in the last"
# Slow-book skips that are calendar or configuration, not a held-back tranche.
TARGET_WEIGHT_HELD_PREFIXES = (
    "engine is paused",
    "stock paper account is not",
    # Stopped the book with no alert: only a manual engine resume restores a
    # paused arm.  (The kill switch has its own alerts and stays out of this.)
    "passive arm is not active",
)


def _utc(value: datetime) -> datetime:
    return value.replace(tzinfo=UTC) if value.tzinfo is None else value.astimezone(UTC)


def _day(now: datetime) -> date:
    return _utc(now).astimezone(ET).date()


def _redis():
    import redis

    return redis.Redis.from_url(settings.redis_url, socket_connect_timeout=0.5, socket_timeout=0.5)


def _text(value: Any) -> str:
    return value.decode() if isinstance(value, bytes) else str(value)


# ------------------------------------------------------------ classification

def signal_cycle_held_back(result: Mapping) -> tuple[int, Optional[str]]:
    """(count, commonest reason) of a signal cycle's gate refusals."""
    if result.get("status") == "skipped":
        reason = str(result.get("reason") or "")
        return (1, reason) if reason.startswith("stock paper account is not reconciled") else (0, None)
    reasons = Counter(
        str(item.get("reason") or "")
        for item in result.get("results") or []
        if isinstance(item, Mapping) and item.get("status") == "blocked"
        and str(item.get("reason") or "").startswith(SIGNAL_GATE_PREFIXES)
    )
    if not reasons:
        return 0, None
    reason, _ = reasons.most_common(1)[0]
    return sum(reasons.values()), reason


def signal_cycle_nothing_left(db: Session, result: Mapping) -> bool:
    """Whether this cycle shows that no BUY refused earlier today is still missing.

    Every strategy was asked and no gate refused. A BUY that can no longer be
    sent because its time of day is over does not count as settled: refused
    until 10:15, a daily-bar BUY (sent in the first 45 minutes only) was lost,
    and that is what the warning is for.
    """
    if result.get("status") != "complete" or signal_cycle_held_back(result)[0]:
        return False
    rows = [item for item in result.get("results") or [] if isinstance(item, Mapping)]
    if any(TOO_LATE_TODAY in str(item.get("reason") or "") for item in rows):
        return False
    missed = {item.get("symbol") for item in rows if item.get("entry_window_missed")}
    if not missed:
        return True
    from app.models.stock_paper import StockPaperPosition

    held = {symbol for symbol, in db.query(StockPaperPosition.symbol).filter(StockPaperPosition.quantity > 0)}
    return not missed - held      # a symbol that is held would not have been bought again


def target_weight_held_back(result: Mapping) -> Optional[str]:
    if result.get("nothing_to_send"):
        return None      # whether or not it could run, it had nothing left to send
    status = result.get("status")
    reason = str(result.get("reason") or "")
    if status == "blocked":
        return reason or "blocked"
    if status == "complete" and result.get("held_back"):
        return str(result["held_back"])      # some orders went out, others were refused
    if status == "skipped" and reason.startswith(TARGET_WEIGHT_HELD_PREFIXES):
        return reason
    return None


# ------------------------------------------------------------ recording

def record_settled(source: str, *, now: Optional[datetime] = None, client: Any = None) -> None:
    """Note that a source has nothing left to trade today; advisory, never raises."""
    now = _utc(now or datetime.now(UTC))
    key = f"{KEY_PREFIX}{_day(now).isoformat()}"
    owned = client is None
    try:
        client = client or _redis()
        pipe = client.pipeline()
        pipe.hset(key, f"{source}:settled_at", now.isoformat())
        pipe.expire(key, KEY_TTL_SECONDS)
        pipe.execute()
    except Exception as exc:  # pragma: no cover - visibility only
        logger.warning("settled source not recorded: source=%s error=%s", source, exc.__class__.__name__)
    finally:
        if owned and client is not None:
            try:
                client.close()
            except Exception:
                pass


def record_held_back(source: str, reason: Optional[str], *, count: int = 1,
                     now: Optional[datetime] = None, client: Any = None) -> None:
    """Count a held-back attempt for today's session; advisory, never raises."""
    if count <= 0:
        return
    now = _utc(now or datetime.now(UTC))
    key = f"{KEY_PREFIX}{_day(now).isoformat()}"
    owned = client is None
    try:
        client = client or _redis()
        pipe = client.pipeline()
        pipe.hincrby(key, f"{source}:count", int(count))
        pipe.hsetnx(key, f"{source}:first_at", now.isoformat())
        pipe.hset(key, f"{source}:last_at", now.isoformat())
        pipe.hset(key, f"{source}:reason", str(reason or "")[:500])
        pipe.expire(key, KEY_TTL_SECONDS)
        pipe.execute()
    except Exception as exc:  # pragma: no cover - visibility only
        logger.warning("held-back attempt not recorded: source=%s error=%s", source, exc.__class__.__name__)
    finally:
        if owned and client is not None:
            try:
                client.close()
            except Exception:
                pass


def held_back_on(day: date, *, client: Any = None) -> dict[str, dict]:
    owned = client is None
    try:
        client = client or _redis()
        raw = client.hgetall(f"{KEY_PREFIX}{day.isoformat()}") or {}
    finally:
        if owned and client is not None:
            try:
                client.close()
            except Exception:
                pass
    out: dict[str, dict] = {}
    for field, value in raw.items():
        source, _, name = _text(field).rpartition(":")
        if not source:
            continue
        entry = out.setdefault(source, {})
        entry[name] = int(_text(value)) if name == "count" else _text(value)
    return {source: entry for source, entry in out.items() if int(entry.get("count", 0)) > 0}


# ------------------------------------------------------------ the alarm

def orders_sent_by_source(db: Session, since: datetime) -> dict[str, int]:
    """Autonomous and probe orders that reached the broker since ``since``, per order source."""
    from sqlalchemy import func

    from app.models.stock_paper import StockPaperOrder
    from app.services.stock_paper_ledger import AUTONOMOUS_ORDER_SOURCES, PROBE_SOURCE

    rows = (
        db.query(StockPaperOrder.source, func.count(StockPaperOrder.id))
        .filter(
            StockPaperOrder.source.in_(sorted(AUTONOMOUS_ORDER_SOURCES | {PROBE_SOURCE})),
            StockPaperOrder.submitted_at.isnot(None),
            StockPaperOrder.submitted_at >= since,
        )
        .group_by(StockPaperOrder.source)
        .all()
    )
    return {str(source): int(count) for source, count in rows}


def orders_sent_since(db: Session, since: datetime) -> int:
    return sum(orders_sent_by_source(db, since).values())


def _settled_since_held(entry: Mapping) -> bool:
    settled, last = entry.get("settled_at"), entry.get("last_at")
    return bool(settled and last) and _utc(datetime.fromisoformat(str(settled))) >= _utc(datetime.fromisoformat(str(last)))


def still_held_back(held: Mapping[str, Mapping], sent: Mapping[str, int]) -> dict[str, Mapping]:
    """Held-back sources that still have something to trade and sent no order of their own."""
    return {
        source: entry for source, entry in held.items()
        if not _settled_since_held(entry)
        and not any(sent.get(order_source) for order_source in SOURCE_ORDER_SOURCES.get(source, ()))
    }


def _sent_since_held(db: Session, held: Mapping[str, Mapping], sent: Mapping[str, int]) -> dict[str, int]:
    """``sent`` without the orders of a two-sided source that left before it was last held back."""
    out = dict(sent)
    for source in CLEARED_BY_A_LATER_ORDER & set(held):
        last = held[source].get("last_at")
        if last:
            later = orders_sent_by_source(db, _utc(datetime.fromisoformat(str(last))))
            for order_source in SOURCE_ORDER_SOURCES[source]:
                out[order_source] = later.get(order_source, 0)
    return out


def _open_alarm(db: Session, day: date):
    from app.models import Notification

    return (
        db.query(Notification)
        .filter(
            Notification.source == NOTIFICATION_SOURCE,
            Notification.status != "resolved",
            Notification.entity_type == "session",
            Notification.entity_id == int(day.strftime("%Y%m%d")),
        )
        .order_by(Notification.id.desc())
        .first()
    )


def _close_earlier_sessions(db: Session, today: date, now: datetime) -> None:
    """Yesterday's warning is over once today has been judged; if the cause is still there, today has its own."""
    from app.models import Notification

    for row in db.query(Notification).filter(
        Notification.source == NOTIFICATION_SOURCE, Notification.status != "resolved",
        Notification.entity_type == "session", Notification.entity_id < int(today.strftime("%Y%m%d")),
    ).all():
        row.status = "resolved"
        row.resolved_at = row.updated_at = now.replace(tzinfo=None)


def describe(held: Mapping[str, Mapping]) -> str:
    parts = []
    for source in sorted(held, key=lambda name: list(SOURCE_LABELS).index(name) if name in SOURCE_LABELS else 99):
        entry = held[source]
        label = SOURCE_LABELS.get(source, source)
        reason = entry.get("reason") or "no reason recorded"
        parts.append(f"{label}: {entry.get('count', 0)}x, last: {reason}")
    return "; ".join(parts)


def check_held_back_session(db: Session, *, now: Optional[datetime] = None, client: Any = None) -> dict:
    """Open (or resolve) today's held-back warning. The caller commits."""
    from app.services.exchange_sessions import session_bounds
    from app.services.notifications import create_notification

    now = _utc(now or datetime.now(UTC))
    today = _day(now)
    base = {"job": "held_back_session_alarm_job", "session": today.isoformat(), "paper_only": True}
    bounds = session_bounds(today)
    if bounds is None:
        return base | {"status": "skipped", "reason": "not a trading session"}
    opened = _utc(bounds[0])
    if now < opened + FIRST_CHECK_AFTER_OPEN:
        return base | {"status": "skipped", "reason": "too early in the session"}
    by_source = orders_sent_by_source(db, opened)
    sent = sum(by_source.values())
    existing = _open_alarm(db, today)
    attempts = held_back_on(today, client=client)
    held = still_held_back(attempts, _sent_since_held(db, attempts, by_source))
    _close_earlier_sessions(db, today, now)
    if not held:
        if existing is not None:
            existing.status = "resolved"
            existing.resolved_at = now.replace(tzinfo=None)
            existing.updated_at = now.replace(tzinfo=None)
        return base | {"status": "complete", "orders_sent": sent, "held_back": {},
                       "resolved_alarm": existing is not None}
    labels = ", ".join(SOURCE_LABELS.get(s, s) for s in held)
    message = (
        f"Trading was stopped this session and these have not traded since: {describe(held)}."
        + (f" ({sent} other autonomous or probe order(s) did reach the broker.)" if sent else "")
    )
    payload = {"session": today.isoformat(), "held_back": held, "orders_sent": by_source,
               "checked_at": now.isoformat()}
    title = f"Held back this session: {labels}"
    if existing is not None:
        existing.title = title
        existing.message = message
        existing.payload = payload
        existing.updated_at = now.replace(tzinfo=None)
        return base | {"status": "complete", "orders_sent": sent, "held_back": held, "alarm": "updated"}
    create_notification(
        db,
        category=NOTIFICATION_CATEGORY,
        severity="warning",
        source=NOTIFICATION_SOURCE,
        title=title,
        message=message,
        entity_type="session",
        entity_id=int(today.strftime("%Y%m%d")),
        payload=payload,
    )
    logger.warning("held-back session: no orders sent by %s; %s", labels, describe(held))
    return base | {"status": "complete", "orders_sent": sent, "held_back": held, "alarm": "opened"}
