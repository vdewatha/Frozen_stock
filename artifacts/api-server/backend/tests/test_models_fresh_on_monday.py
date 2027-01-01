"""The models run every day; the weekend runs must not make them look old on Monday."""
from __future__ import annotations

from datetime import datetime
from unittest.mock import patch

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from app.db.base import Base
from app.models import ModelPrediction
from app.services import model_tracking, readiness

FRIDAY_RUN = datetime(2026, 12, 11, 22, 45)  # 17:45 in New York


@pytest.fixture()
def db():
    engine = create_engine("sqlite://")
    Base.metadata.create_all(engine)
    session = sessionmaker(bind=engine)()
    yield session
    session.close()
    engine.dispose()


def _model_run(db):
    """The real storing of one run; only the fitting of the models is replaced."""
    answer = {"prediction_date": "2026-12-11", "latest_features": {}, "walk_forward": [], "predictions": [
        {"horizon_days": 5, "probability_up": 0.6, "probability_down": 0.4, "expected_return": 0.01,
         "probabilities_by_model": {}}]}
    with patch.object(model_tracking, "trusted_history", return_value=([], "yfinance")), \
         patch.object(model_tracking, "predict_probabilities", return_value=answer):
        model_tracking.run_and_persist_model_predictions(db, "SPY")


def _freshness(db, now):
    class Clock(datetime):
        @classmethod
        def utcnow(cls):
            return now

    with patch.object(readiness, "datetime", Clock):
        return next(check for check in readiness.readiness_snapshot(db)["checks"] if check["name"] == "Model freshness")


def test_models_that_ran_all_weekend_are_fresh_on_monday_morning(db):
    _model_run(db)
    row = db.query(ModelPrediction).one()
    row.created_at = FRIDAY_RUN
    db.commit()
    for _run in ("Saturday", "Sunday", "Monday 02:45"):
        _model_run(db)
    assert db.query(ModelPrediction).one().created_at == FRIDAY_RUN  # refreshed, not written anew
    check = _freshness(db, datetime(2026, 12, 14, 15, 0))  # Monday 10:00
    assert check["status"] == "ready"
    assert check["details"]["age_hours"] == 16.25  # 6.25 h of Friday and 10 h of Monday


@pytest.mark.parametrize("written,now,status", [
    ((2026, 12, 9, 22, 45), (2026, 12, 11, 22, 44), "ready"),     # two weekdays: the limit is still 48 hours
    ((2026, 12, 9, 22, 45), (2026, 12, 11, 22, 46), "warning"),
    ((2026, 12, 11, 22, 45), (2026, 12, 15, 22, 44), "ready"),    # a weekend between
    ((2026, 12, 11, 22, 45), (2026, 12, 15, 22, 46), "warning"),  # no run on Monday or Tuesday
    ((2026, 12, 23, 22, 45), (2026, 12, 28, 15, 0), "ready"),     # Christmas Day and a weekend between
    ((2026, 10, 30, 21, 45), (2026, 11, 2, 15, 0), "ready"),      # the night the clocks go back
    ((2026, 9, 11, 22, 45), (2026, 12, 14, 15, 0), "warning"),    # months old
])
def test_the_limit_is_forty_eight_hours_of_open_days(db, written, now, status):
    _model_run(db)
    db.query(ModelPrediction).one().created_at = datetime(*written)
    db.commit()
    assert _freshness(db, datetime(*now))["status"] == status
