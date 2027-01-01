"""Two moments production has not reached: a worker that dies with a finished model, and a mandate running out."""
from __future__ import annotations

from datetime import date, datetime, timedelta, timezone
from unittest.mock import patch

import pandas as pd
import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import Session

from app.core.config import settings
from app.db.base import Base
from app.models import Asset, MarketPrice, Notification, StockHoldoutConsumption, StockModelRegistry, StockTrainingJob
from app.services import paper_mandate, stock_training_jobs
from tests.test_unattended_paper import _db, _mandate

UTC = timezone.utc


class WorkerKilled(BaseException):
    """What a kill looks like from inside: nothing in the job can catch it."""


def test_a_model_finished_by_a_worker_that_died_is_kept_without_a_second_look_at_the_test_period(tmp_path):
    engine = create_engine("sqlite:///" + str(tmp_path / "training.sqlite"))
    Base.metadata.create_all(engine)
    with Session(engine) as db:
        db.add(Asset(symbol="SPY", name="S&P 500", asset_type="stock", is_active=True))
        for index, stamp in enumerate(pd.bdate_range(end=date.today(), periods=680)):
            close = 100 + index * .03 + (index % 11 - 5) * .4
            db.add(MarketPrice(symbol="SPY", price_date=stamp.date(), open=close * .998, high=close * 1.01, low=close * .99,
                               close=close, adjusted_close=close, volume=1_000_000 + index, source="yfinance",
                               imported_at=datetime.now(UTC)))
        db.commit()
    with patch.object(settings, "stock_training_artifact_root", str(tmp_path)):
        with Session(engine) as db:
            job, _ = stock_training_jobs.create_stock_training_job(
                db, symbols=["SPY"], cutoff_at=datetime.now(UTC).date(), horizon_bars=5, provider="yfinance", actor="researcher")
            job_id = job.id
            db.commit()
            # The model files are written; the worker dies before the database knows.
            with patch.object(stock_training_jobs, "_register_stock_model", side_effect=WorkerKilled), pytest.raises(WorkerKilled):
                stock_training_jobs.run_stock_training_job(db, job_id)
        (written,) = (path.name for path in (tmp_path / "models").iterdir())
        with Session(engine) as db:
            job = db.get(StockTrainingJob, job_id)
            assert job.status == "running" and db.query(StockModelRegistry).count() == 0
            job.status, job.lease_expires_at = "queued", None  # as recover_stock_training_jobs leaves it
            db.commit()
        with Session(engine) as db:
            outcome = stock_training_jobs.run_stock_training_job(db, job_id)
            assert outcome["status"] == "succeeded" and outcome["run_id"] == written
            assert db.query(StockHoldoutConsumption).count() == 1
            assert db.query(StockModelRegistry).one().run_id == written
    engine.dispose()


def test_a_mandate_warns_once_before_it_ends_and_once_when_it_has():
    db = _db()
    start = datetime.now(UTC)
    assert paper_mandate.warn_expiring_mandate(db, now=start) == {"status": "no_mandate"}
    mandate = _mandate(db, expires_at=start + timedelta(days=30), now=start)
    lead = timedelta(hours=settings.paper_mandate_expiry_warning_hours)

    def told(after):
        outcome = paper_mandate.warn_expiring_mandate(db, now=start + after)
        return outcome.get("warning"), [(n.title, n.severity) for n in db.query(Notification).order_by(Notification.id)]

    soon, over = ("Paper mandate expiring", "warning"), ("Paper mandate expired", "critical")
    assert told(timedelta(days=30) - lead - timedelta(minutes=1)) == (None, [])
    assert told(timedelta(days=30) - lead + timedelta(minutes=1)) == ("expiring", [soon])
    assert told(timedelta(days=29, hours=23)) == (None, [soon])
    assert told(timedelta(days=30, minutes=1)) == ("expired", [soon, over])
    assert told(timedelta(days=60)) == (None, [soon, over])
    with patch.object(paper_mandate, "sessions_used", return_value=mandate.max_sessions - mandate.max_sessions_per_cycle + 1):
        assert told(timedelta(days=1))[0] == "low_sessions"
