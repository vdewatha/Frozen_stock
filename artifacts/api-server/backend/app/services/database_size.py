"""Early warning before the database is full.

The app stores a signal for every stock and strategy each minute and keeps all
of it, about 240 MB on a trading day. A full database fails safely: stop orders
stay at the broker and trading halts until there is room. But the alert about
it cannot be saved either, so the bot could stand still without saying why.
This check warns while there is still time to act.

It never pauses trading: the alert is a warning, which the order admission gate
ignores. One alert stays open and is updated; resolving it re-arms the warning.
"""
from __future__ import annotations

from datetime import datetime, timedelta

from sqlalchemy import text
from sqlalchemy.orm import Session

from app.core.config import settings
from app.models import Notification
from app.services.notifications import create_notification

CATEGORY = "resources"
SOURCE = "database_size"
GIB = 1024 ** 3
LARGEST = text("SELECT c.relname, pg_total_relation_size(c.oid) AS bytes FROM pg_class c "
               "JOIN pg_namespace n ON n.oid = c.relnamespace "
               "WHERE c.relkind = 'r' AND n.nspname = current_schema() ORDER BY bytes DESC LIMIT 3")


def read_size(db: Session) -> dict | None:
    """None on a database that is not PostgreSQL (tests, the simulator): no check then."""
    if db.get_bind().dialect.name != "postgresql":
        return None
    total = db.execute(text("SELECT pg_database_size(current_database())")).scalar_one()
    return {"bytes": int(total), "largest": [{"table": name, "bytes": int(size)} for name, size in db.execute(LARGEST)]}


def _gib(value: float) -> str:
    return f"{value / GIB:.1f} GiB"


def _growth(first: dict, latest: dict) -> str:
    """Growth since the alert opened, once it covers a full week (weekends store little)."""
    span = datetime.fromisoformat(latest["at"]) - datetime.fromisoformat(first["at"])
    if span < timedelta(days=7):
        return ""
    return f" It grew {_gib((latest['bytes'] - first['bytes']) / (span / timedelta(days=7)))} a week since this alert opened."


def record_size_warning(db: Session, reading: dict | None, now: datetime) -> Notification | None:
    """Open, or update, the single size warning. The caller commits."""
    if reading is None or reading["bytes"] < settings.database_size_warn_gib * GIB:
        return None
    seen = {"at": now.isoformat(), **reading}
    alert = (db.query(Notification)
             .filter(Notification.category == CATEGORY, Notification.source == SOURCE, Notification.status != "resolved")
             .order_by(Notification.id.desc()).first())
    first = ((alert.payload or {}).get("first") or seen) if alert is not None else seen
    largest = ", ".join(f"{row['table']} {_gib(row['bytes'])}" for row in reading["largest"])
    message = (f"The database holds {_gib(reading['bytes'])}; the warning level is {settings.database_size_warn_gib:g} GiB."
               f"{_growth(first, seen)} Largest tables: {largest}. Trading is not paused, but it stops when the database "
               "is full. Compare this with the storage limit on Replit's database page.")
    payload = {"first": first, "latest": seen, "warn_gib": settings.database_size_warn_gib}
    if alert is not None:
        alert.message, alert.payload = message, payload
        return alert
    return create_notification(db, category=CATEGORY, severity="warning", source=SOURCE,
                               title=f"The database has reached {_gib(reading['bytes'])}", message=message, payload=payload)
