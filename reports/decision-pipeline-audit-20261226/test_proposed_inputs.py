"""Proposed regression tests: background jobs, calendars and other inputs (see test_proposed_core.py for how to run).

Each test states the recommended behaviour and FAILS on the audited code (f4a4848).  No network: every provider is
replaced.
"""
from __future__ import annotations

from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from unittest.mock import patch

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

import app.models  # noqa: F401
from app.db.base import Base
from app.models import Asset, MarketPrice, Notification
from app.services import earnings_calendar, market_events, model_tracking
from app.services.exchange_sessions import is_nyse_session
from app.services.notifications import create_notification, trading_blocking_critical_filter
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


# The normal, healthy results of real scheduled jobs (drift retraining, event logs, revalidation, mandate check,
# alert digest, macro calendar without a FRED key, trade attribution).
@pytest.mark.parametrize("healthy", ["clear", "ran", "not_paused", "not_halted", "no_mandate", "queued", "partial", None])
def test_a_job_that_runs_normally_again_closes_its_own_alert(sessions, healthy):
    with sessions() as db:
        create_notification(db, category="scheduled_job", severity="critical", source="some_job", title="x",
                            message="earlier crash", commit=True)
    jobs._run_job("some_job", lambda _db: {"status": healthy} if healthy else {})
    with sessions() as db:
        left = db.query(Notification).filter(trading_blocking_critical_filter()).count()
    assert left == 0, f"a healthy run ({healthy}) leaves every order blocked"


def _history(db, symbol, bars):
    db.add(Asset(symbol=symbol, name=symbol, asset_type="stock", is_active=True))
    day, stored = date.today() - timedelta(days=1), 0
    while stored < bars:
        if is_nyse_session(day):
            price = Decimal(100 + stored % 7)
            db.add(MarketPrice(symbol=symbol, price_date=day, open=price, high=price + 1, low=price - 1, close=price,
                               adjusted_close=price, volume=1_000_000 + stored, source="yfinance"))
            stored += 1
        day -= timedelta(days=1)


def test_one_young_stock_does_not_stop_feature_generation_and_all_trading(sessions, monkeypatch):
    with sessions() as db:
        for symbol, bars in (("AAPL", 300), ("NEWIPO", 90), ("XOM", 300)):  # news admits a stock from 60 bars
            _history(db, symbol, bars)
        db.commit()
    trained = []
    monkeypatch.setattr(model_tracking, "predict_probabilities",
                        lambda symbol, _prices, _source: trained.append(symbol)
                        or {"symbol": symbol, "predictions": [], "latest_features": {}})
    monkeypatch.setattr(jobs, "get_trade_candidate_snapshot",
                        lambda *_a, **_k: {"candidate_count": 0, "positive_count": 0, "cache_status": "x"})
    try:
        jobs.daily_feature_generation()
    except Exception:
        pass  # the job raises today; what it leaves behind is the point
    with sessions() as db:
        blocking = db.query(Notification).filter(trading_blocking_critical_filter()).count()
    assert (trained, blocking) == (["AAPL", "XOM"], 0)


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
