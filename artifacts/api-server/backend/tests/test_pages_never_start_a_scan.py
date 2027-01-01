"""Opening a page reads the saved candidate scan; only a worker or the Rescan button runs one (about 2.6 hours)."""
from datetime import datetime, timedelta
from unittest.mock import patch

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import Session
from sqlalchemy.pool import StaticPool

import app.models  # noqa: F401
from app.api import routes
from app.db.base import Base
from app.db.session import get_db
from app.models import Asset, ScannerRefreshJob, Strategy, TradeCandidateSnapshot
from app.services import candidate_evidence, trade_candidates
from app.services.portfolio_allocation import allocation_plan
from app.services.scanner_refresh_jobs import expire_stale_scanner_refresh_jobs

ROW = {"symbol": "SPY", "strategy": "rsi", "candidate_status": "watch", "base_score": 0.4, "score": 0.4, "execution_eligible": True}
SAVED = {"generated_at": "2026-11-13T02:45:00", "trusted_data_version": 1, "candidate_count": 7, "blocked_assets": [], "candidates": []}


@pytest.fixture()
def db():
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    Base.metadata.create_all(engine)
    with Session(engine) as session:
        yield session
    engine.dispose()


@pytest.fixture(autouse=True)
def no_scan():
    with patch.object(trade_candidates, "scan_trade_candidates", side_effect=AssertionError("a page started a scan")) as scan:
        yield scan


@pytest.fixture()
def client(db):
    app = FastAPI()
    app.include_router(routes.router)
    app.dependency_overrides[get_db] = lambda: db
    return TestClient(app)


def save(db, age, **payload):
    db.add(TradeCandidateSnapshot(payload={**SAVED, **payload}, source="scanner", created_at=datetime.utcnow() - age))
    db.commit()


@pytest.mark.parametrize("age", [timedelta(minutes=5), timedelta(hours=9), timedelta(days=4)])
def test_the_scanner_page_shows_the_saved_scan_whatever_its_age(client, db, age):
    save(db, age)
    body = client.get("/trade-candidates?limit=12&refresh=true").json()
    assert (body["cache_status"], body["candidate_count"]) == ("cached", 7)
    assert datetime.fromisoformat(body["cached_at"]) < datetime.utcnow() - age + timedelta(minutes=1)


def test_the_pages_say_so_when_there_is_no_scan_yet(client, db):
    body = client.get("/trade-candidates").json()
    assert (body["cache_status"], body["cached_at"], body["candidates"]) == ("no_scan", None, [])
    assert client.get("/opportunity-radar").json()["scanner_cache_status"] == "no_scan"


def test_the_radar_page_uses_a_scan_older_than_a_day(client, db):
    save(db, timedelta(days=3))
    assert client.get("/opportunity-radar").json()["scanner_cache_status"] == "cached"


def test_evidence_and_allocation_do_not_scan_and_do_not_use_an_old_one(db):
    db.add_all([Asset(symbol="SPY", is_active=True), Strategy(name="RSI", strategy_type="rsi", parameters={})])
    save(db, timedelta(days=2), candidates=[ROW])
    with patch.object(candidate_evidence, "trusted_history", return_value=([], "database")), \
         pytest.raises(ValueError, match="Refresh the scanner first"):
        candidate_evidence.candidate_evidence_drilldown(db, "SPY", "rsi")
    assert allocation_plan(db)["recommendations"] == []


def test_a_second_rescan_joins_the_first(client, db):
    with patch.object(routes, "run_scanner_refresh_job") as run:
        first = client.post("/trade-candidates/refresh-jobs", json={"trigger": "manual", "limit": 12}).json()
        second = client.post("/trade-candidates/refresh-jobs", json={"trigger": "manual", "limit": 12}).json()
        assert first["id"] == second["id"] and run.call_count == 1
        db.query(ScannerRefreshJob).update({"status": "complete"})
        db.commit()
        third = client.post("/trade-candidates/refresh-jobs", json={"trigger": "manual", "limit": 12}).json()
        assert third["id"] != first["id"] and run.call_count == 2


def test_a_rescan_of_normal_length_is_not_called_dead(db):
    now = datetime(2026, 11, 13, 12, 0)
    started = now - timedelta(hours=2, minutes=40)
    db.add(ScannerRefreshJob(status="running", created_at=started, started_at=started))
    db.commit()
    assert expire_stale_scanner_refresh_jobs(db, now=now)["expired_job_ids"] == []
