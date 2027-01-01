"""A job that a database error stops still writes down that it failed."""
from datetime import datetime
from types import SimpleNamespace

import pytest
from sqlalchemy import create_engine
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import sessionmaker

from app.db.base import Base
from app.models import Asset, AuditLog, Notification, ScannerRefreshJob, StockLearningWorkerDispatch
from app.services import scanner_refresh_jobs
from app.tasks import jobs


@pytest.fixture
def sessions(monkeypatch, tmp_path):
    engine = create_engine(f"sqlite:///{tmp_path / 'jobs.db'}")
    Base.metadata.create_all(engine)
    factory = sessionmaker(bind=engine, autoflush=False)
    monkeypatch.setattr(jobs, "SessionLocal", factory)
    monkeypatch.setattr(scanner_refresh_jobs, "SessionLocal", factory)
    yield factory
    engine.dispose()


def _database_error(db, *_args, **_kwargs):
    """Half-done work, then a row the database refuses: the session is unusable until a rollback."""
    db.add(AuditLog(event_type="half_done", entity_type="x", action="x", status="x", message="x"))
    db.add_all([Asset(symbol="TWICE", name="a"), Asset(symbol="TWICE", name="b")])
    db.flush()


def _dispatch(symbol, **values):
    return StockLearningWorkerDispatch(batch_id="b", symbol=symbol, strategy_slug="rsi_mean_reversion", max_candidates=1, **values)


def test_a_scan_stopped_by_the_database_is_shown_as_failed(sessions, monkeypatch):
    with sessions() as db:
        job = ScannerRefreshJob(status="queued", payload={})
        db.add(job)
        db.commit()
        job_id = job.id
    monkeypatch.setattr(scanner_refresh_jobs, "get_trade_candidate_snapshot", _database_error)
    scanner_refresh_jobs.run_scanner_refresh_job(job_id)
    with sessions() as db:
        assert db.get(ScannerRefreshJob, job_id).status == "failed"
        assert db.query(Notification).one().title == "Scanner refresh failed"
        assert db.query(AuditLog).filter_by(event_type="half_done").count() == 0


def test_a_learning_job_stopped_by_the_database_keeps_the_real_reason(sessions, monkeypatch):
    with sessions() as db:
        db.add_all([Asset(symbol="SPY", name="SPY", is_active=True), _dispatch("SPY", status="published")])
        db.commit()
        row_id = db.query(StockLearningWorkerDispatch).one().id
    monkeypatch.setattr(jobs, "run_strategy_experiments", _database_error)
    with pytest.raises(IntegrityError):
        jobs.strategy_learning_scope_job.run("SPY", "rsi_mean_reversion", 1, row_id)
    with sessions() as db:
        row = db.get(StockLearningWorkerDispatch, row_id)
        assert (row.status, row.error_type) == ("failed", "IntegrityError")
        assert db.query(AuditLog).filter_by(event_type="half_done").count() == 0


def test_one_scope_the_database_refuses_does_not_stop_the_others(sessions, monkeypatch):
    with sessions() as db:
        db.add_all([_dispatch(symbol, status="planned", created_at=datetime(2027, 1, 1)) for symbol in ("AAA", "BBB")])
        db.commit()
    sent = []

    def send(*, args, **_kwargs):
        sent.append(args[0])
        return SimpleNamespace(id={} if args[0] == "AAA" else "task-2")  # {} cannot be stored

    monkeypatch.setattr(jobs.strategy_learning_scope_job, "apply_async", send)
    jobs.recover_unpublished_strategy_learning_scopes_job.run()
    with sessions() as db:
        assert sent == ["AAA", "BBB"]
        assert [row.status for row in db.query(StockLearningWorkerDispatch).order_by(StockLearningWorkerDispatch.id)] == ["failed", "published"]
