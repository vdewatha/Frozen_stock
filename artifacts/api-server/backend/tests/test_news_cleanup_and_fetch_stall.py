"""Two defects read from the December 2026 deployment logs.

The daily news import held a read transaction open across ten minutes of
provider calls; the server ended it, and the job's alert cleanup then failed
on 14 of 16 days. And on 2026-12-12, with the data provider down, every
intraday import spent about 3 s of retries on each of 51 symbols (160 s a run,
twelve runs in a row), which ended in a data-freshness pause.
"""
from __future__ import annotations

from contextlib import ExitStack
from datetime import datetime, timezone
from unittest.mock import patch

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import Session, sessionmaker
from sqlalchemy.pool import StaticPool

from app.core.config import settings
from app.db.base import Base
from app.models import Asset, Notification
import app.models.stock_paper  # noqa: F401
from app.services import intraday_data
from app.services import news_sentiment
from app.services.notifications import create_notification
from app.tasks import jobs

UTC = timezone.utc
SATURDAY = datetime(2026, 9, 12, 19, 25, 30, tzinfo=UTC)
SYMBOLS = [f"S{i:02d}" for i in range(12)]


@pytest.fixture
def engine():
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    Base.metadata.create_all(engine)
    yield engine
    engine.dispose()


def _open_alert(engine, job):
    with Session(engine) as db:
        create_notification(
            db, category="scheduled_job", severity="critical", source=job,
            title=f"Scheduled job failed: {job}", message="boom",
            entity_type="job", payload={}, commit=True,
        )


def _open_alerts(engine) -> int:
    with Session(engine) as db:
        return db.query(Notification).filter(Notification.status == "open").count()


def test_alert_cleanup_is_tried_again_on_a_fresh_transaction(engine):
    _open_alert(engine, "daily_news_import")
    real = jobs.resolve_successful_job_notifications
    calls = []

    def first_call_fails(db, source):
        calls.append(source)
        if len(calls) == 1:
            raise RuntimeError("terminating connection due to idle-in-transaction timeout")
        return real(db, source)

    with patch.object(jobs, "SessionLocal", sessionmaker(bind=engine)), \
            patch.object(jobs, "resolve_successful_job_notifications", first_call_fails):
        result = jobs._run_job("daily_news_import", lambda db: {"status": "complete"})

    assert result == {"status": "complete"}
    assert len(calls) == 2
    assert _open_alerts(engine) == 0


def test_alert_cleanup_that_keeps_failing_does_not_fail_the_job(engine):
    _open_alert(engine, "daily_news_import")

    def always_fails(db, source):
        raise RuntimeError("notification store unavailable")

    with patch.object(jobs, "SessionLocal", sessionmaker(bind=engine)), \
            patch.object(jobs, "resolve_successful_job_notifications", always_fails):
        result = jobs._run_job("daily_news_import", lambda db: {"status": "complete"})

    assert result == {"status": "complete"}
    assert _open_alerts(engine) == 1


def test_news_import_holds_no_transaction_during_provider_calls(engine):
    with Session(engine) as db:
        db.add_all([Asset(symbol="AAA", name="A", is_active=True), Asset(symbol="BBB", name="B", is_active=True),
                    Asset(symbol="OFF", name="O", is_active=False)])
        db.commit()
    _open_alert(engine, "daily_news_import")
    seen = []

    def provider_call(db, symbol, provider, *, mock_fallback):
        seen.append((symbol, db.in_transaction()))
        return {"symbol": symbol, "status": "unavailable", "rows_imported": 0}

    with patch.object(jobs, "SessionLocal", sessionmaker(bind=engine)), \
            patch.object(news_sentiment, "import_company_news", provider_call):
        result = jobs.daily_news_import()

    assert seen == [("AAA", False), ("BBB", False)]
    assert result["status"] == "complete"
    assert result["unavailable"] == ["AAA", "BBB"]
    assert _open_alerts(engine) == 0


@pytest.fixture
def iex(engine):
    with ExitStack() as stack:
        for target, name, value in ((settings, "active_market_data_provider", "alpaca_iex"),
                                    (intraday_data, "MARKET_DATA_PROVIDER", "alpaca_iex"),
                                    (intraday_data, "MARKET_DATA_FEED_CLASS", "iex"),
                                    (settings, "paper_hedge_symbols", []),
                                    (settings, "paper_execution_symbols", SYMBOLS)):
            stack.enter_context(patch.object(target, name, value))
        yield engine


def _ingest(engine, multi, single):
    asked = []

    def fetch_one(symbol, start, end):
        asked.append(symbol)
        return single(symbol, start, end)

    with patch.object(intraday_data, "_fetch_bars_multi", side_effect=multi), \
            patch.object(intraday_data, "_fetch_bars", side_effect=fetch_one), \
            Session(engine) as db:
        result = intraday_data.ingest_intraday(db, SYMBOLS, now=SATURDAY)
    return asked, result


def _down(*_args):
    raise RuntimeError("503 Service Temporarily Unavailable")


def test_provider_down_stops_asking_after_three_symbols(iex):
    asked, result = _ingest(iex, _down, _down)

    assert len(asked) == intraday_data.PROVIDER_DOWN_AFTER_FAILURES
    rows = result["results"]
    assert [row["symbol"] for row in rows] == SYMBOLS
    assert {row["status"] for row in rows} == {"unavailable"}
    assert len({row["unavailable_reason"] for row in rows}) == 1


def test_failed_multi_request_still_falls_back_symbol_by_symbol(iex):
    """One bad symbol fails the multi-symbol request; the others must still be read."""
    def single(symbol, start, end):
        if symbol == "S03":
            raise RuntimeError("invalid symbol")
        return [], 0, False

    asked, result = _ingest(iex, _down, single)

    assert set(asked) >= set(SYMBOLS)
    unavailable = [row["symbol"] for row in result["results"] if row["status"] == "unavailable"]
    assert unavailable == ["S03"]


def test_bad_symbols_do_not_skip_the_rest_of_the_universe(iex):
    def single(symbol, start, end):
        if symbol in SYMBOLS[5:8]:
            raise ValueError("Invalid IEX bar list")
        return [], 0, False

    asked, result = _ingest(iex, _down, single)
    assert set(asked) == set(SYMBOLS)
    assert [r["symbol"] for r in result["results"] if r["status"] == "unavailable"] == SYMBOLS[5:8]


def test_scattered_failures_do_not_trip_the_breaker(iex):
    def single(symbol, start, end):
        if int(symbol[1:]) % 2 == 0:
            raise RuntimeError("timeout")
        return [], 0, False

    asked, _result = _ingest(iex, _down, single)

    assert set(asked) == set(SYMBOLS)
