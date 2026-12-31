"""Deployment-time checks for concurrency, leases, audit integrity, and recovery."""
from __future__ import annotations

from datetime import datetime, timezone
from hashlib import sha256
import json
from pathlib import Path
import shutil
from typing import Any

from sqlalchemy import select, text
from sqlalchemy.orm import Session

from app.core.config import settings
from app.models import AuditLog, Notification, StockTrainingJob
from app.services.audit import write_audit_log
from app.services.notifications import create_notification

UTC = timezone.utc
BEAT_LEASE_KEY = "celery:beat:lease:primary"
INCIDENT_PROCEDURE = (
    "On breach: stop new paper entries with the kill switch, preserve the audit/event "
    "chain, reconcile broker state, verify the deployment/configuration digest, restore "
    "only into a disposable target, then resume only after operator review and fresh evidence."
)


def _now() -> datetime:
    return datetime.now(UTC)


def _canonical(value: Any) -> bytes:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), default=str).encode()


def configuration_digest() -> dict:
    backend = Path(__file__).resolve().parents[2]
    tracked = sorted(
        path for root in (backend / "app", backend / "alembic", backend / "scripts")
        if root.exists() for path in root.rglob("*.py")
    )
    file_hashes = {
        str(path.relative_to(backend)): sha256(path.read_bytes()).hexdigest()
        for path in tracked
    }
    public_config = {
        "allow_live_trading": settings.allow_live_trading,
        "redis_url": settings.redis_url.split("@")[-1],
        "alpaca_data_url": settings.alpaca_data_url,
        "alpaca_feed": settings.alpaca_feed,
        "environment": settings.environment,
        "file_hashes": file_hashes,
    }
    return {
        "sha256": sha256(_canonical(public_config)).hexdigest(),
        "inputs": {
            "allow_live_trading": settings.allow_live_trading,
            "redis_endpoint": settings.redis_url.split("@")[-1],
            "alpaca_data_url": settings.alpaca_data_url,
            "alpaca_feed": settings.alpaca_feed,
            "environment": settings.environment,
            "file_count": len(file_hashes),
        },
    }


def _check(key: str, status: str, message: str, **details: Any) -> dict:
    return {"key": key, "status": status, "message": message, "details": details}


def _database_check(db: Session) -> dict:
    dialect = db.get_bind().dialect.name
    if dialect != "postgresql":
        return _check("postgresql", "unknown", "The deployment database is not PostgreSQL.", dialect=dialect)
    isolation = db.scalar(text("SELECT current_setting('transaction_isolation')"))
    locked = db.scalar(text("SELECT pg_try_advisory_lock(781928344204)"))
    if locked:
        db.execute(text("SELECT pg_advisory_unlock(781928344204)"))
    # Columns without a time zone take the session's: anywhere but UTC their
    # times are read hours off, and every signal then counts as stale.
    zone = db.scalar(text("SELECT current_setting('TimeZone')"))
    in_utc = str(zone).upper().removeprefix("ETC/") in {"UTC", "GMT", "UCT", "ZULU", "UNIVERSAL"}
    return _check(
        "postgresql",
        "clear" if locked and in_utc and isolation in {"read committed", "repeatable read", "serializable"} else "breach",
        "PostgreSQL locking probe completed." if in_utc
        else f"The database runs on {zone} time; it must be UTC, or stored times are read hours off and no order is sent.",
        transaction_isolation=isolation,
        time_zone=zone,
        advisory_lock_probe=bool(locked),
    )


# Tables whose rows the database itself refuses to change or delete (trigger
# "<table>_immutable" on PostgreSQL). The migrations create the triggers.
IMMUTABLE_TABLES = (
    "agent_research_reports", "audit_logs", "live_mandate_events", "live_mandates", "live_safety_events",
    "stock_allocation_weights", "stock_dataset_snapshots", "stock_holdout_consumptions",
    "stock_holdout_reservations", "stock_learning_cycle_events", "stock_meta_label_mode_events",
    "stock_model_registry", "stock_paper_graduation_packages", "stock_paper_mandate_approvals",
    "stock_paper_mandate_revocations", "stock_paper_mandates", "stock_paper_model_bindings",
    "stock_paper_promotion_readiness_reports", "stock_paper_run_approvals", "stock_parameter_sets",
    "stock_trade_attributions",
)


def _database_structure_check(db: Session) -> dict:
    """Every table, column and write-protection trigger the app expects is in the database.

    Replit's publish step changes the production tables to match the
    development database, before the migrations run, and has dropped tables
    that way. The revision marker then still says "up to date", so no migration
    puts back what was lost, and a table made again comes back without its
    trigger. Two catalog queries: the hosted database is slow per query.
    """
    from app.db.base import Base

    if db.get_bind().dialect.name != "postgresql":
        return _check("database_structure", "unknown", "The deployment database is not PostgreSQL.")
    columns: dict[str, set[str]] = {}
    for table, column in db.execute(text(
        "SELECT table_name, column_name FROM information_schema.columns WHERE table_schema = current_schema()"
    )):
        columns.setdefault(table, set()).add(column)
    triggers = set(db.scalars(text(
        "SELECT t.tgname FROM pg_trigger t JOIN pg_class c ON c.oid = t.tgrelid "
        "JOIN pg_namespace n ON n.oid = c.relnamespace "
        "WHERE n.nspname = current_schema() AND NOT t.tgisinternal AND t.tgenabled <> 'D'"
    )))
    missing_tables = sorted(name for name in Base.metadata.tables if name not in columns)
    missing_columns = sorted(
        f"{name}.{column}" for name, table in Base.metadata.tables.items() if name in columns
        for column in set(table.columns.keys()) - columns[name]
    )
    missing_triggers = sorted(
        f"{name}_immutable" for name in IMMUTABLE_TABLES
        if name in columns and f"{name}_immutable" not in triggers
    )
    missing = missing_tables + missing_columns + missing_triggers
    return _check(
        "database_structure",
        "breach" if missing else "clear",
        ("The database is missing: " + ", ".join(missing[:10]) + (f" and {len(missing) - 10} more" if len(missing) > 10 else "") + ".")
        if missing else "Every expected table, column and write-protection trigger is present.",
        missing_tables=missing_tables, missing_columns=missing_columns, missing_triggers=missing_triggers,
    )


def _scheduler_check() -> dict:
    try:
        import redis

        client = redis.Redis.from_url(settings.redis_url, socket_connect_timeout=1, socket_timeout=1)
        ttl = client.ttl(BEAT_LEASE_KEY)
        owner_present = bool(client.exists(BEAT_LEASE_KEY))
        if not owner_present:
            return _check("scheduler_ownership", "unknown", "No scheduler lease is currently visible.", ttl=ttl)
        return _check(
            "scheduler_ownership",
            "clear" if ttl > 0 else "breach",
            "Redis scheduler lease is visible.",
            ttl=ttl,
        )
    except Exception as exc:
        return _check("scheduler_ownership", "unknown", "Scheduler lease probe failed.", error_type=type(exc).__name__)


def _worker_lease_check(db: Session) -> dict:
    now = _now().replace(tzinfo=None)
    active = db.scalars(
        select(StockTrainingJob).where(StockTrainingJob.status.in_(["running", "leased"]))
    ).all()
    expired = [
        job.id for job in active
        if job.lease_expires_at is not None and job.lease_expires_at < now
    ]
    return _check(
        "worker_leases",
        "breach" if expired else "clear",
        "Worker lease records are within their expiry window." if not expired else "Expired worker leases require recovery.",
        active_count=len(active),
        expired_job_ids=expired,
    )


# Routine reads (readiness, launch gates, live-operations snapshots) verify
# only the newest links. Re-hashing all ~43k rows took over 30 minutes on the
# 2 vCPU VM inside transactions that held paper account and recovery row
# locks, which froze the workers, monitor and watchdog. Operator and drill
# runs still verify the whole chain.
AUDIT_CHAIN_RECENT_WINDOW = 500


# The last fully verified audit link is kept in Redis (no new table: Replit
# publish syncs the schema from the dev DB and drops un-migrated tables), so a
# full-chain run only re-hashes rows appended since the previous clean run.
# The key is namespaced by a digest of the database URL so disposable or
# restored databases never share a checkpoint.
AUDIT_CHAIN_CHECKPOINT_KEY_PREFIX = "operational_hardening:audit_chain:checkpoint:"
AUDIT_CHAIN_CHECKPOINT_TTL_SECONDS = 30 * 24 * 60 * 60


def _audit_chain_checkpoint_key() -> str:
    namespace = sha256(settings.database_url.encode()).hexdigest()[:16]
    return AUDIT_CHAIN_CHECKPOINT_KEY_PREFIX + namespace


def _checkpoint_redis():
    import redis

    return redis.Redis.from_url(settings.redis_url, socket_connect_timeout=1, socket_timeout=1)


def load_audit_chain_checkpoint() -> dict | None:
    """Return ``{"row_id", "event_sha256"}`` or None when absent/unreadable."""
    try:
        client = _checkpoint_redis()
        try:
            raw = client.get(_audit_chain_checkpoint_key())
        finally:
            client.close()
        if not raw:
            return None
        value = json.loads(raw)
        row_id, digest = value.get("row_id"), value.get("event_sha256")
        if isinstance(row_id, int) and not isinstance(row_id, bool) and isinstance(digest, str) and digest:
            return {"row_id": row_id, "event_sha256": digest}
    except Exception:
        return None
    return None


def save_audit_chain_checkpoint(row_id: int, event_sha256: str) -> bool:
    try:
        client = _checkpoint_redis()
        try:
            client.set(
                _audit_chain_checkpoint_key(),
                json.dumps({
                    "row_id": row_id,
                    "event_sha256": event_sha256,
                    "verified_at": _now().isoformat(),
                }),
                ex=AUDIT_CHAIN_CHECKPOINT_TTL_SECONDS,
            )
        finally:
            client.close()
        return True
    except Exception:
        return False


def _expected_event_sha256(row: AuditLog, previous: str | None) -> str:
    return sha256(_canonical({
        "event_type": row.event_type,
        "entity_type": row.entity_type,
        "entity_id": row.entity_id,
        "action": row.action,
        "status": row.status,
        "message": row.message,
        "payload": row.payload or {},
        "previous_event_sha256": previous,
    })).hexdigest()


def _checkpoint_anchor(db: Session) -> tuple[AuditLog | None, str]:
    """Return the checkpoint row when it still matches, plus why it was (not) used."""
    checkpoint = load_audit_chain_checkpoint()
    if checkpoint is None:
        return None, "missing"
    row = db.get(AuditLog, checkpoint["row_id"])
    if row is None:
        return None, "row_missing"
    # The checkpoint row must still carry the verified digest and that digest
    # must still be what its own content hashes to.
    if (
        row.event_sha256 != checkpoint["event_sha256"]
        or _expected_event_sha256(row, row.previous_event_sha256) != row.event_sha256
    ):
        return None, "digest_mismatch"
    return row, "used"


def _audit_chain_check(db: Session, *, recent: int | None = None, checkpoint: bool = False) -> dict:
    """Verify the audit digest chain.

    ``recent`` verifies only the newest links. ``checkpoint`` (full scans only)
    resumes from the last fully verified link stored in Redis and falls back
    to a scan from row 1 when it is missing or no longer matches; a clean full
    or incremental scan advances the checkpoint.
    """
    previous = None
    previous_row_id = None
    event_count = 0
    checkpoint_status = "not_used"
    checkpoint_row_id = None
    query = select(AuditLog).order_by(AuditLog.id)
    if recent is not None:
        # Anchor on the row just before the window; its stored digest seeds
        # the link check for the first row inside the window.
        anchor = db.scalars(
            select(AuditLog).order_by(AuditLog.id.desc()).offset(recent).limit(1)
        ).first()
        if anchor is not None:
            previous = anchor.event_sha256
            previous_row_id = anchor.id
            query = query.where(AuditLog.id > anchor.id)
    elif checkpoint:
        anchor, checkpoint_status = _checkpoint_anchor(db)
        if anchor is not None:
            previous = anchor.event_sha256
            previous_row_id = anchor.id
            checkpoint_row_id = anchor.id
            query = query.where(AuditLog.id > anchor.id)
    # Verify the chain without retaining every payload in each API request.
    with db.scalars(query.execution_options(yield_per=100)) as rows:
        for row in rows:
            event_count += 1
            expected = _expected_event_sha256(row, previous)
            if row.previous_event_sha256 != previous or row.event_sha256 != expected:
                previous_mismatch = row.previous_event_sha256 != previous
                return _check(
                    "audit_chain",
                    "breach",
                    "Audit event digest chain does not verify.",
                    incident_scope="historical_audit_integrity",
                    classification="historical_fork" if previous_mismatch else "event_digest_mismatch",
                    first_broken_row_id=row.id,
                    preceding_row_id=previous_row_id,
                    expected_previous_event_sha256=previous,
                    observed_previous_event_sha256=row.previous_event_sha256,
                    expected_event_sha256=expected,
                    observed_event_sha256=row.event_sha256,
                    event_type=row.event_type,
                    action=row.action,
                    event_status=row.status,
                    created_at=row.created_at.isoformat() if row.created_at else None,
                    original_rows_preserved=True,
                    runtime_health_scope="current runtime probes remain separately evaluated",
                    checkpoint_status=checkpoint_status,
                    checkpoint_row_id=checkpoint_row_id,
                )
            previous = row.event_sha256
            previous_row_id = row.id
    checkpoint_saved = False
    if recent is None and checkpoint and previous_row_id is not None and previous is not None:
        checkpoint_saved = save_audit_chain_checkpoint(previous_row_id, previous)
    scope = "recent" if recent is not None else "incremental" if checkpoint_row_id is not None else "full"
    return _check(
        "audit_chain",
        "clear",
        "Audit event digest chain verifies.",
        event_count=event_count,
        scope=scope,
        checkpoint_status=checkpoint_status,
        checkpoint_row_id=checkpoint_row_id,
        checkpoint_saved=checkpoint_saved,
        verified_through_row_id=previous_row_id,
        incident_scope="historical_audit_integrity",
        original_rows_preserved=True,
    )


def _audit_chain_incident_fingerprint(check: dict) -> str:
    details = check.get("details") or {}
    return sha256(_canonical({
        "classification": details.get("classification"),
        "first_broken_row_id": details.get("first_broken_row_id"),
        "preceding_row_id": details.get("preceding_row_id"),
        "expected_previous_event_sha256": details.get("expected_previous_event_sha256"),
        "observed_previous_event_sha256": details.get("observed_previous_event_sha256"),
        "expected_event_sha256": details.get("expected_event_sha256"),
        "observed_event_sha256": details.get("observed_event_sha256"),
    })).hexdigest()


def _quarantine_audit_chain_incident(db: Session, check: dict, *, source: str) -> dict:
    """Record an immutable decision without rewriting the breached history."""
    details = dict(check.get("details") or {})
    fingerprint = _audit_chain_incident_fingerprint(check)
    details["incident_fingerprint"] = fingerprint
    existing = db.scalars(
        select(AuditLog)
        .where(
            AuditLog.event_type == "operational_hardening",
            AuditLog.action == "quarantine_audit_chain",
        )
        .order_by(AuditLog.id.desc())
    ).all()
    for row in existing:
        if (row.payload or {}).get("incident_fingerprint") == fingerprint:
            return details | {"decision": "already_quarantined", "decision_audit_id": row.id}
    row = write_audit_log(
        db,
        event_type="operational_hardening",
        action="quarantine_audit_chain",
        status="blocked",
        message="Historical audit-chain integrity incident quarantined; original audit rows are preserved.",
        entity_type="audit_chain",
        entity_id=details.get("first_broken_row_id"),
        payload={
            "incident_fingerprint": fingerprint,
            "classification": details.get("classification"),
            "first_broken_row_id": details.get("first_broken_row_id"),
            "preceding_row_id": details.get("preceding_row_id"),
            "expected_previous_event_sha256": details.get("expected_previous_event_sha256"),
            "observed_previous_event_sha256": details.get("observed_previous_event_sha256"),
            "expected_event_sha256": details.get("expected_event_sha256"),
            "observed_event_sha256": details.get("observed_event_sha256"),
            "source": source,
            "original_rows_preserved": True,
            "resume_gate": "blocked_until_operator_review_and_fresh_evidence",
        },
    )
    db.flush()
    return details | {"decision": "quarantined", "decision_audit_id": row.id}


def _upsert_audit_chain_notification(
    db: Session,
    *,
    check: dict,
    incident: dict,
    configuration_sha256: str,
) -> Notification:
    payload = {
        "incident_scope": "historical_audit_integrity",
        "classification": incident.get("classification"),
        "incident_fingerprint": incident.get("incident_fingerprint"),
        "first_broken_row_id": incident.get("first_broken_row_id"),
        "preceding_row_id": incident.get("preceding_row_id"),
        "original_rows_preserved": True,
        "runtime_health_scope": "reported by separate operational checks",
        "checks": [check],
        "configuration_sha256": configuration_sha256,
        "incident_procedure": INCIDENT_PROCEDURE,
    }
    candidates = db.scalars(
        select(Notification)
        .where(
            Notification.category == "operational_hardening",
            Notification.source == "operational_hardening",
            Notification.status.in_(["open", "acknowledged"]),
        )
        .order_by(Notification.id.desc())
    ).all()
    notification = next(
        (
            row for row in candidates
            if row.title == "Operational hardening breach"
            or (row.payload or {}).get("incident_scope") == "historical_audit_integrity"
        ),
        None,
    )
    message = (
        "Historical audit-chain integrity incident quarantined at retained row "
        f"{incident.get('first_broken_row_id')}; original audit rows are preserved. "
        "Current runtime health remains reported by separate checks."
    )
    if notification is None:
        notification = create_notification(
            db,
            category="operational_hardening",
            severity="critical",
            source="operational_hardening",
            title="Historical audit-chain integrity incident quarantined",
            message=message,
            entity_type="audit_chain",
            entity_id=incident.get("first_broken_row_id"),
            payload=payload,
        )
    else:
        notification.title = "Historical audit-chain integrity incident quarantined"
        notification.message = message
        notification.entity_type = "audit_chain"
        notification.entity_id = incident.get("first_broken_row_id")
        notification.payload = payload
        notification.updated_at = _now()
    return notification


def _backup_check() -> dict:
    if settings.database_url.startswith("sqlite"):
        return _check("backup_restore_tools", "unknown", "Backup/restore proof requires a PostgreSQL deployment target.")
    tools = {"pg_dump": shutil.which("pg_dump"), "pg_restore": shutil.which("pg_restore")}
    return _check(
        "backup_restore_tools",
        "clear" if all(tools.values()) else "breach",
        "PostgreSQL backup and restore tools are available." if all(tools.values()) else "pg_dump and pg_restore are required.",
        tools=tools,
    )


def run_operational_hardening(
    db: Session,
    *,
    source: str = "operator",
    notify: bool = True,
    full_rescan: bool = False,
) -> dict:
    # Reads verify the newest links; operator runs resume from the verified
    # checkpoint; drills (and explicit full_rescan) re-hash from row 1.
    if source == "read":
        audit_check = _audit_chain_check(db, recent=AUDIT_CHAIN_RECENT_WINDOW)
    else:
        audit_check = _audit_chain_check(
            db, checkpoint=not (full_rescan or "drill" in source)
        )
    checks = [
        _database_check(db),
        _database_structure_check(db),
        _scheduler_check(),
        _worker_lease_check(db),
        audit_check,
        _backup_check(),
        _check(
            "live_trading_guard",
            "clear" if settings.allow_live_trading is False else "breach",
            "Live trading is explicitly disabled." if settings.allow_live_trading is False else "Live trading must remain disabled.",
        ),
    ]
    digest = configuration_digest()
    statuses = [item["status"] for item in checks]
    overall = "breach" if "breach" in statuses else "unknown" if "unknown" in statuses else "clear"
    breaches = [item for item in checks if item["status"] == "breach"]
    audit_incident = None
    if audit_check["status"] == "breach" and notify:
        audit_incident = _quarantine_audit_chain_incident(db, audit_check, source=source)
    if breaches and notify:
        if audit_check["status"] == "breach":
            _upsert_audit_chain_notification(
                db,
                check=audit_check,
                incident=audit_incident or {},
                configuration_sha256=digest["sha256"],
            )
        else:
            create_notification(
                db,
                category="operational_hardening",
                severity="critical",
                source="operational_hardening",
                title="Operational hardening breach",
                message="; ".join(item["message"] for item in breaches),
                entity_type="deployment",
                payload={
                    "checks": breaches,
                    "configuration_sha256": digest["sha256"],
                    "incident_procedure": INCIDENT_PROCEDURE,
                    "incident_scope": "current_runtime_health",
                },
            )
    if notify:
        db.commit()
    runtime_checks = [item for item in checks if item["key"] != "audit_chain"]
    runtime_statuses = [item["status"] for item in runtime_checks]
    runtime_status = (
        "breach"
        if "breach" in runtime_statuses
        else "unknown"
        if "unknown" in runtime_statuses
        else "clear"
    )
    return {
        "status": overall,
        "generated_at": _now(),
        "source": source,
        "checks": checks,
        "configuration_digest": digest,
        "incident_procedure": INCIDENT_PROCEDURE,
        "audit_chain_incident": audit_incident,
        "runtime_health": {
            "status": runtime_status,
            "checks": runtime_checks,
        },
    }


def operational_hardening_snapshot(db: Session) -> dict:
    return run_operational_hardening(db, source="read", notify=False)
