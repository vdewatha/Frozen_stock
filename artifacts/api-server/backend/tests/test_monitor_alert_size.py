"""The deployment monitor's alert names the reasons; the whole report stays in the audit trail."""
import json
from datetime import datetime
from unittest.mock import patch

from sqlalchemy import create_engine
from sqlalchemy.orm import Session

import app.models  # noqa: F401  register all tables
from app.db.base import Base
from app.models import AuditLog, Notification
from app.services import deployment_monitor


def test_the_alert_does_not_carry_the_whole_readiness_report():
    gaps = {f"S{i}": [f"2026-12-15T14:{m:02d}:00+00:00" for m in range(60)] for i in range(48)}
    snapshot = {
        "generated_at": datetime(2026, 12, 15, 15, 0), "deployable": False, "status": "blocked",
        "checks": [], "blockers": ["Readiness"], "readiness_status": "blocked", "readiness_blockers": ["Market data"],
        "readiness_warnings": ["Backups"], "readiness": {"checks": [{"name": "Market data", "details": gaps}]},
    }
    engine = create_engine("sqlite://")
    Base.metadata.create_all(engine)
    with Session(engine) as db, patch.object(deployment_monitor, "deployment_monitor_snapshot", return_value=snapshot):
        for action in ("created", "updated"):
            assert deployment_monitor.run_deployment_monitor(db, source="test")["notification_action"] == action
            alert = db.query(Notification).one()
            assert alert.payload["blockers"] == ["Readiness"]
            assert alert.payload["readiness_blockers"] == ["Market data"]
            assert alert.payload["readiness_warnings"] == ["Backups"]
            assert len(json.dumps(alert.payload)) < 2_000
        newest = db.query(AuditLog).order_by(AuditLog.id.desc()).first()
        assert newest.entity_id == alert.id
        assert newest.payload["snapshot"]["readiness"]["checks"][0]["details"] == gaps
    engine.dispose()
