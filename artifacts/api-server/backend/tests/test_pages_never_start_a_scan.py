"""Opening a page reads the saved candidate scan; only a worker runs one (about 2.6 hours)."""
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
from app.services import candidate_evidence, scanner_refresh_jobs, trade_candidates
from app.services.portfolio_allocation import allocation_plan
from app.services.scanner_refresh_jobs import expire_stale_scanner_refresh_jobs
from app.tasks.celery_app import celery_app
from app.tasks.jobs import scanner_refresh_job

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
    with patch.object(routes.scanner_refresh_job, "apply_async") as run:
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


def test_rescan_runs_in_the_research_worker_not_in_the_web_process(client, db):
    with patch.object(routes.scanner_refresh_job, "apply_async") as send, \
         patch.object(scanner_refresh_jobs, "get_trade_candidate_snapshot", side_effect=AssertionError("scanned")):
        job = client.post("/trade-candidates/refresh-jobs", json={"trigger": "manual", "limit": 12}).json()
    assert job["status"] == "queued" and send.call_args.kwargs["args"] == [job["id"]]
    assert celery_app.conf.task_routes["app.tasks.jobs.scanner_refresh_job"] == {"queue": "learning"}


def test_celery_itself_accepts_the_rescan(client, db):
    # Only the last step, writing to Redis, is replaced. With the whole call replaced nobody saw that Celery refused it.
    with patch.object(celery_app.amqp, "send_task_message") as send, patch.object(type(celery_app.backend), "on_task_call"):
        answer = client.post("/trade-candidates/refresh-jobs", json={"trigger": "manual", "limit": 12})
    assert (answer.status_code, answer.json()["status"]) == (200, "queued") and send.call_count == 1


def test_a_rescan_that_cannot_be_queued_says_so_and_can_be_pressed_again(client, db):
    with patch.object(routes.scanner_refresh_job, "apply_async", side_effect=ConnectionError):
        assert client.post("/trade-candidates/refresh-jobs", json={"trigger": "manual", "limit": 12}).status_code == 503
    assert [(row.status, row.message) for row in db.query(ScannerRefreshJob)] == [
        ("failed", "Scanner refresh could not be queued: ConnectionError")]


def test_the_worker_runs_a_waiting_rescan_once_and_never_one_given_up(db, monkeypatch):
    db.add_all([ScannerRefreshJob(id=1, status="queued"), ScannerRefreshJob(id=2, status="failed")])
    db.commit()
    monkeypatch.setattr(scanner_refresh_jobs, "SessionLocal", lambda: Session(db.get_bind()))
    saved = {**SAVED, "positive_count": 0, "cache_status": "fresh"}
    with patch.object(scanner_refresh_jobs, "get_trade_candidate_snapshot", return_value=saved) as scan:
        for job_id in (1, 1, 2):
            scanner_refresh_job(job_id)
    db.expire_all()
    assert scan.call_count == 1
    assert [row.status for row in db.query(ScannerRefreshJob).order_by(ScannerRefreshJob.id)] == ["complete", "failed"]
