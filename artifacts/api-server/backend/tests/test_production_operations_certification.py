"""Isolated acceptance drills for production operations and recovery.

These tests use disposable SQLite state and mocked infrastructure probes.  They
prove the control-plane contracts without contacting a live broker or restoring
over an active database.
"""
from __future__ import annotations

from datetime import datetime, timezone
import importlib.util
from pathlib import Path
import sys
from unittest.mock import MagicMock, patch

from sqlalchemy import create_engine, select
from sqlalchemy.orm import Session
from sqlalchemy.pool import StaticPool

from app.db.base import Base
from app.models import AuditLog, Notification
from app.services.audit import write_audit_log
from app.services import deployment_monitor
from app.services.live_operations import live_operations_evidence, live_operations_snapshot
from app.services.operational_hardening import _audit_chain_check, _canonical, run_operational_hardening


ROOT = Path(__file__).parents[1]


def _db() -> Session:
    engine = create_engine(
        "sqlite://",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    Base.metadata.create_all(engine)
    return Session(engine)


def _seed_historical_audit_fork(db: Session) -> tuple[AuditLog, AuditLog, AuditLog]:
    first = write_audit_log(
        db,
        event_type="operations_probe",
        action="first",
        status="complete",
        message="First retained event",
        payload={"sequence": 1},
    )
    db.commit()
    second = write_audit_log(
        db,
        event_type="operations_probe",
        action="second",
        status="complete",
        message="Second retained event",
        payload={"sequence": 2},
    )
    db.commit()
    fork_payload = {
        "event_type": "operations_probe",
        "entity_type": None,
        "entity_id": None,
        "action": "forked",
        "status": "complete",
        "message": "Forked retained event",
        "payload": {"sequence": 3},
        "previous_event_sha256": first.event_sha256,
    }
    fork = AuditLog(
        event_type="operations_probe",
        action="forked",
        status="complete",
        message="Forked retained event",
        payload={"sequence": 3},
        previous_event_sha256=first.event_sha256,
        event_sha256=__import__("hashlib").sha256(_canonical(fork_payload)).hexdigest(),
    )
    db.add(fork)
    db.commit()
    return first, second, fork


def test_live_operations_health_contract_distinguishes_unknown_and_blocked_trading():
    db = _db()
    try:
        result = live_operations_snapshot(db)
        assert result["health"]["liveness"]["status"] == "healthy"
        assert result["health"]["readiness"]["status"] == "blocked"
        assert result["health"]["operation"]["status"] == "blocked"
        assert result["health"]["trading"]["status"] == "blocked"
        assert result["health"]["evidence"]["status"] == "unknown"
        assert "broker" in result["health"]["evidence"]["unknown_components"]
        assert result["live_orders_allowed"] is False
    finally:
        db.close()


def test_bounded_redacted_evidence_keeps_traceability_without_payload_values():
    db = _db()
    try:
        for index in range(75):
            db.add(
                AuditLog(
                    event_type="operations_probe",
                    entity_type="deployment",
                    entity_id=index,
                    action="observe",
                    status="blocked",
                    message=f"Probe {index}",
                    payload={
                        "actor": "reviewer",
                        "request_id": f"request-{index}",
                        "api_secret": "must-not-export",
                    },
                    created_at=datetime.now(timezone.utc),
                    event_sha256=f"{index:064x}",
                )
            )
        db.commit()
        result = live_operations_evidence(db, limit=200)
        assert len(result["events"]) == 50
        assert result["events"][0]["proof_digest"]
        assert result["events"][0]["payload_keys"] == ["actor", "request_id"]
        assert "must-not-export" not in str(result)
        assert "api_secret" not in str(result)
        assert "bounded" in result["retention"]
    finally:
        db.close()


def test_blocked_monitor_is_traced_to_one_notification_and_audit_event():
    db = _db()
    snapshot = {
        "deployable": False,
        "blockers": ["Redis"],
        "readiness_status": "blocked",
        "readiness_blockers": ["Scheduler health"],
        "checks": [],
    }
    with patch.object(deployment_monitor, "deployment_monitor_snapshot", return_value=snapshot):
        result = deployment_monitor.run_deployment_monitor(db, source="acceptance_drill")
    try:
        assert result["status"] == "blocked"
        assert result["notification_action"] == "created"
        notification = db.scalar(select(Notification))
        audit = db.scalar(select(AuditLog))
        assert notification is not None
        assert notification.severity == "critical"
        assert audit is not None
        assert audit.event_type == "deployment_monitor"
        assert audit.status == "blocked"
        assert "acceptance_drill" in (notification.payload or {}).get("source", "")
        assert "secret" not in str(notification.payload)
    finally:
        db.close()


def test_paper_allowed_readiness_warning_does_not_create_deployment_incident():
    db = _db()
    snapshot = {
        "deployable": True,
        "blockers": [],
        "readiness_status": "warning",
        "readiness_blockers": [],
        "checks": [],
    }
    with patch.object(deployment_monitor, "deployment_monitor_snapshot", return_value=snapshot):
        result = deployment_monitor.run_deployment_monitor(db, source="paper_warning_check")
    try:
        assert result["status"] == "ready"
        assert result["notification_action"] == "none"
        assert db.scalar(select(Notification)) is None
        audit = db.scalar(select(AuditLog))
        assert audit is not None
        assert audit.status == "ready"
    finally:
        db.close()


def test_operational_hardening_is_unknown_on_disposable_sqlite_and_preserves_incident_procedure():
    db = _db()
    try:
        with patch(
            "redis.Redis.from_url",
            side_effect=ConnectionError("redis unavailable"),
        ), patch.object(
            __import__("app.services.operational_hardening", fromlist=["settings"]).settings,
            "database_url",
            "sqlite:///disposable.db",
        ):
            result = run_operational_hardening(db, source="acceptance_drill", notify=False)
        assert result["status"] == "unknown"
        statuses = {check["key"]: check["status"] for check in result["checks"]}
        assert statuses["postgresql"] == "unknown"
        assert statuses["scheduler_ownership"] == "unknown"
        assert statuses["backup_restore_tools"] == "unknown"
        assert "disposable target" in result["incident_procedure"]
        assert "redis unavailable" not in str(result)
    finally:
        db.close()


def test_audit_chain_check_diagnoses_historical_fork_without_mutating_rows():
    db = _db()
    try:
        first, second, fork = _seed_historical_audit_fork(db)
        before = {
            row.id: (row.previous_event_sha256, row.event_sha256)
            for row in db.scalars(select(AuditLog).order_by(AuditLog.id)).all()
        }

        result = _audit_chain_check(db)

        assert result["status"] == "breach"
        details = result["details"]
        assert details["classification"] == "historical_fork"
        assert details["first_broken_row_id"] == fork.id
        assert details["preceding_row_id"] == second.id
        assert details["expected_previous_event_sha256"] == second.event_sha256
        assert details["observed_previous_event_sha256"] == first.event_sha256
        assert details["original_rows_preserved"] is True
        after = {
            row.id: (row.previous_event_sha256, row.event_sha256)
            for row in db.scalars(select(AuditLog).order_by(AuditLog.id)).all()
        }
        assert after == before
    finally:
        db.close()


def test_recent_audit_verification_checks_only_the_newest_links():
    db = _db()
    try:
        for index in range(30):
            write_audit_log(db, event_type="operations_probe", action="recent_scan",
                            status="complete", message="Recent verification",
                            payload={"sequence": index})
            db.flush()
        db.commit()
        rows = db.scalars(select(AuditLog).order_by(AuditLog.id)).all()
        old_row, recent_row = rows[2], rows[25]
        old_row.payload = {"sequence": "tampered"}
        db.commit()

        result = _audit_chain_check(db, recent=10)
        assert result["status"] == "clear"
        assert result["details"]["event_count"] == 10
        assert result["details"]["scope"] == "recent"
        assert _audit_chain_check(db)["details"]["first_broken_row_id"] == old_row.id

        recent_row.payload = {"sequence": "tampered"}
        db.commit()
        result = _audit_chain_check(db, recent=10)
        assert result["status"] == "breach"
        assert result["details"]["first_broken_row_id"] == recent_row.id
    finally:
        db.close()


def test_full_audit_verification_bounds_loaded_rows_and_detects_late_tampering():
    db = _db()
    try:
        for index in range(250):
            write_audit_log(db, event_type="operations_probe", action="bounded_scan",
                            status="complete", message="Streaming verification",
                            payload={"sequence": index})
            db.flush()
        db.commit()
        db.expunge_all()
        loaded = []

        def canonical(value):
            loaded.append(sum(isinstance(row, AuditLog) for row in db.identity_map.values()))
            return _canonical(value)

        with patch("app.services.operational_hardening._canonical", side_effect=canonical):
            result = _audit_chain_check(db)
        assert result["status"] == "clear"
        assert result["details"]["event_count"] == 250
        assert len(loaded) == 250
        assert max(loaded) <= 101
        row = db.scalars(select(AuditLog).order_by(AuditLog.id).offset(200).limit(1)).one()
        changed_id = row.id
        row.payload = {"sequence": "tampered"}
        db.commit()
        db.expunge_all()
        result = _audit_chain_check(db)
        assert result["status"] == "breach"
        assert result["details"]["first_broken_row_id"] == changed_id
        assert result["details"]["classification"] == "event_digest_mismatch"
    finally:
        db.close()


def test_historical_audit_fork_is_quarantined_once_and_separated_from_runtime_health():
    db = _db()
    try:
        _, _, fork = _seed_historical_audit_fork(db)

        first_result = run_operational_hardening(db, source="acceptance_drill", notify=True)
        second_result = run_operational_hardening(db, source="acceptance_drill", notify=True)

        decisions = db.scalars(
            select(AuditLog).where(
                AuditLog.event_type == "operational_hardening",
                AuditLog.action == "quarantine_audit_chain",
            )
        ).all()
        notifications = db.scalars(
            select(Notification).where(Notification.category == "operational_hardening")
        ).all()
        assert first_result["status"] == "breach"
        assert first_result["audit_chain_incident"]["decision"] == "quarantined"
        assert second_result["audit_chain_incident"]["decision"] == "already_quarantined"
        assert second_result["runtime_health"]["status"] == "unknown"
        assert len(decisions) == 1
        assert decisions[0].entity_id == fork.id
        assert decisions[0].payload["original_rows_preserved"] is True
        assert len(notifications) == 1
        assert notifications[0].title == "Historical audit-chain integrity incident quarantined"
        assert notifications[0].payload["incident_scope"] == "historical_audit_integrity"
        assert notifications[0].payload["runtime_health_scope"] == "reported by separate operational checks"
        assert all(check["key"] != "audit_chain" for check in second_result["runtime_health"]["checks"])
    finally:
        db.close()


def test_watchdog_exception_returns_fail_closed_unknown_result():
    spec = importlib.util.spec_from_file_location(
        "stock_watchdog",
        ROOT / "scripts" / "run_stock_watchdog.py",
    )
    module = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(module)
    db = MagicMock()
    with patch.object(module, "SessionLocal", return_value=db), patch.object(
        module, "run_stock_watchdog", side_effect=RuntimeError("probe failed")
    ):
        result = module.run_once()
    assert result == {
        "status": "unknown",
        "reasons": ["watchdog_evaluation_failed"],
        "fail_closed": True,
    }
    db.rollback.assert_called_once_with()
    db.close.assert_called_once_with()


def test_backup_restore_requires_explicit_disposable_target():
    spec = importlib.util.spec_from_file_location(
        "backup_restore",
        ROOT / "scripts" / "verify_postgres_backup_restore.py",
    )
    module = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(module)
    with patch.dict(
        "os.environ",
        {
            "DATABASE_URL": "postgresql://source.example/database",
            "RESTORE_DATABASE_URL": "postgresql://target.example/database",
        },
        clear=True,
    ), patch.object(sys, "argv", ["verify_postgres_backup_restore.py"]):
        try:
            module.main()
        except SystemExit as exc:
            assert exc.code == "RESTORE_TARGET_DISPOSABLE=true is required for a restore target"
        else:
            raise AssertionError("restore guard did not reject an unmarked target")


def _backup_script(env: dict, *arguments: str, tools=lambda command, **_: MagicMock(returncode=0, stdout="")):
    """Run the backup script with stand-in PostgreSQL tools; returns (commands, exit)."""
    spec = importlib.util.spec_from_file_location("backup_restore", ROOT / "scripts" / "verify_postgres_backup_restore.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    commands: list[list[str]] = []

    def run(command, **kwargs):
        commands.append(command)
        return tools(command, **kwargs)

    with patch.dict("os.environ", env, clear=True), patch.object(sys, "argv", ["backup", *arguments]), \
            patch.object(module.subprocess, "run", run):
        try:
            return commands, module.main()
        except (SystemExit, RuntimeError) as exc:
            return commands, str(exc)


SOURCE = "postgresql+psycopg://app:secret@db.example/stock"
OTHER = {"RESTORE_DATABASE_URL": "postgresql://app@spare.example/stock", "RESTORE_TARGET_DISPOSABLE": "true"}


def test_backup_script_never_replaces_the_source_or_an_older_backup(tmp_path):
    kept = tmp_path / "older.dump"
    kept.write_bytes(b"the only copy")
    same = {"DATABASE_URL": SOURCE, "RESTORE_DATABASE_URL": "postgresql://other@db.example:5432/stock", "RESTORE_TARGET_DISPOSABLE": "true"}
    commands, outcome = _backup_script(same)
    assert commands == [] and "is the source database" in outcome
    commands, outcome = _backup_script({"DATABASE_URL": SOURCE}, "--backup", str(kept))
    assert commands == [] and "already exists" in outcome


def test_backup_script_says_whether_it_restored_and_can_start_from_a_kept_file(tmp_path, capsys):
    kept = tmp_path / "older.dump"
    kept.write_bytes(b"backup")
    commands, outcome = _backup_script({"DATABASE_URL": SOURCE})
    assert outcome == 0 and commands[0][0] == "pg_dump" and commands[0][-1] == SOURCE.replace("+psycopg", "")
    assert "NOT restored" in capsys.readouterr().out
    commands, outcome = _backup_script(OTHER, "--from-backup", str(kept))
    assert outcome == 0 and [command[0] for command in commands] == ["pg_restore", "pg_restore", "psql"]
    assert commands[1][-1] == str(kept) and "restored into the disposable database" in capsys.readouterr().out


def test_backup_script_failure_hides_the_address():
    address = SOURCE.replace("+psycopg", "")
    _, outcome = _backup_script({"DATABASE_URL": SOURCE}, tools=lambda *_a, **_k: MagicMock(returncode=1, stdout=f"cannot reach {address}"))
    assert outcome == "pg_dump failed with exit code 1: cannot reach [database]"
