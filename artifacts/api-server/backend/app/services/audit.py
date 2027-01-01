from __future__ import annotations

from hashlib import sha256
import json
from typing import Optional

from sqlalchemy import select, text
from sqlalchemy.orm import Session

from app.models import AuditLog


def lock_audit_chain(db: Session) -> None:
    """Take the audit writers' transaction lock (PostgreSQL; a no-op elsewhere).

    ``write_audit_log`` takes it for every row.  A writer that must look
    before it writes (a once-only record) takes it first, so a second writer
    waits and then sees the first one's row.
    """
    if db.get_bind().dialect.name == "postgresql":
        db.execute(text("SELECT pg_advisory_xact_lock(781928344203)"))


def write_audit_log(
    db: Session,
    *,
    event_type: str,
    action: str,
    status: str,
    message: str,
    entity_type: Optional[str] = None,
    entity_id: Optional[int] = None,
    payload: Optional[dict] = None,
) -> AuditLog:
    return write_audit_logs(db, [{
        "event_type": event_type, "action": action, "status": status, "message": message,
        "entity_type": entity_type, "entity_id": entity_id, "payload": payload,
    }])[0]


def write_audit_logs(db: Session, events: list[dict]) -> list[AuditLog]:
    """Append several events in order, each linked to the one before it.

    The rows equal those of one ``write_audit_log`` call per event, but the
    writers' lock and the previous digest are taken once, so the lock every
    other audit writer waits for is held for less time.
    """
    # Serialize audit writers so the previous digest is unambiguous under
    # PostgreSQL concurrency. SQLite remains deterministic for local tests.
    lock_audit_chain(db)
    # A transaction can write several audit events before it commits. Flush
    # earlier events in this session so the next event links to the actual
    # latest row rather than branching from the last committed row.
    db.flush()
    previous = db.scalar(
        select(AuditLog.event_sha256).order_by(AuditLog.id.desc()).limit(1)
    )
    rows = []
    for event in events:
        fields = {
            "event_type": event["event_type"],
            "entity_type": event.get("entity_type"),
            "entity_id": event.get("entity_id"),
            "action": event["action"],
            "status": event["status"],
            "message": event["message"],
            # As the database gives it back. A number used as a name comes back as text and sorts differently, and the
            # digest then failed: after Pause Strategies or Resume the launch check refused every automatic buy.
            "payload": json.loads(json.dumps(event.get("payload") or {}, default=str)),
            "previous_event_sha256": previous,
        }
        previous = sha256(
            json.dumps(fields, sort_keys=True, separators=(",", ":"), default=str).encode()
        ).hexdigest()
        rows.append(AuditLog(**fields, event_sha256=previous))
    db.add_all(rows)
    return rows
