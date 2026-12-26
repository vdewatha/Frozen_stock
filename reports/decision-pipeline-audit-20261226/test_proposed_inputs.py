"""Proposed regression tests: background jobs, calendars and other inputs (see test_proposed_core.py for how to run).

Each test states the recommended behaviour and FAILS on the audited code (f4a4848).  No network: every provider is
replaced.
"""
from __future__ import annotations

from datetime import date, datetime, timedelta, timezone
from unittest.mock import patch

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

import app.models  # noqa: F401
from app.db.base import Base
from app.services import earnings_calendar, market_events
from app.tasks import jobs

UTC = timezone.utc


@pytest.fixture
def sessions(monkeypatch):
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    Base.metadata.create_all(engine)
    factory = sessionmaker(bind=engine)
    monkeypatch.setattr(jobs, "SessionLocal", factory)
    monkeypatch.setattr(jobs, "REDIS_LOCKED_JOBS", frozenset())
    yield factory
    engine.dispose()


def test_a_failed_earnings_lookup_is_not_remembered_as_no_earnings():
    """yfinance hides an HTTP error and answers with an empty calendar."""
    now = datetime(2026, 12, 9, 15, 0, tzinfo=UTC)
    earnings_calendar.clear_cache()
    try:
        with patch("yfinance.Ticker") as ticker:
            ticker.return_value.calendar = {}  # what a 503 looks like to the caller
            earnings_calendar.upcoming_earnings("AAPL", now)
        block = earnings_calendar.earnings_blackout("AAPL", now + timedelta(hours=6), 10,
                                                    fetch=lambda _s: [date(2026, 12, 14)])
    finally:
        earnings_calendar.clear_cache()
    assert block is not None, "earnings in three sessions, provider healthy again, and the BUY still passes"


def test_a_failed_calendar_refresh_keeps_the_dates_already_known(sessions):
    fomc = lambda: [date(2026, 12, 9), date(2027, 1, 27)]  # noqa: E731
    good = lambda _path, params: {"release_dates": [  # noqa: E731
        {"date": "2026-12-10" if params["release_id"] == 10 else "2027-01-08"}]}

    def timeout(*_args):
        raise TimeoutError()

    afternoon = datetime(2026, 12, 9, 20, 0, tzinfo=UTC)  # the session before an inflation report
    with sessions() as db:
        market_events.refresh_market_events(db, afternoon - timedelta(days=1), fomc=fomc, fred=good)
        assert market_events.event_blackout(market_events.cached_events(db), afternoon, holds_overnight=True)
        market_events.refresh_market_events(db, afternoon - timedelta(hours=8), fomc=fomc, fred=timeout)
        block = market_events.event_blackout(market_events.cached_events(db), afternoon, holds_overnight=True)
    market_events.clear_cache()
    assert block is not None, "one failed refresh removed a date that was already known"
