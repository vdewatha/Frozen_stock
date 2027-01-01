"""Acknowledge and Resolve, and the jobs that close alerts: saved, on the right alert, and nothing else.

An open critical alert holds back every purchase, so closing the wrong one, or one that comes back after a reload,
keeps the bot stopped or hides a real problem.
"""
from datetime import UTC, date, datetime

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import Session

import app.models  # noqa: F401  register tables
from app.db.base import Base
from app.models import MarketPrice, Notification
from app.services.notifications import (
    acknowledge_notification,
    create_notification,
    keep_one_warning,
    resolve_notification,
    resolve_successful_job_notifications,
    tell_about_missing_prices,
    trading_blocking_critical_filter,
)


@pytest.fixture()
def engine(tmp_path):
    engine = create_engine(f"sqlite:///{tmp_path / 'alerts.sqlite'}")
    Base.metadata.create_all(engine)
    yield engine
    engine.dispose()


def _alert(db, title, *, severity="critical", category="risk_alert", source="stock_monitoring_job", commit=True):
    return create_notification(db, category=category, severity=severity, source=source, title=title, message=title,
                               commit=commit).id


def _statuses(engine):
    """Read with a new connection: what is only in the session of the button does not count."""
    with Session(engine) as fresh:
        return {row.title: row.status for row in fresh.query(Notification)}


def _blocking(engine):
    with Session(engine) as fresh:
        return {row.title for row in fresh.query(Notification).filter(trading_blocking_critical_filter())}


def test_an_alert_is_saved_only_by_whoever_asks_for_it(engine):
    with Session(engine) as db:
        _alert(db, "saved")
        _alert(db, "the caller saves", commit=False)
        db.rollback()
    assert _statuses(engine) == {"saved": "open"}


def test_the_two_buttons_change_one_alert_for_good(engine):
    with Session(engine) as db:
        first, second, third = (_alert(db, name) for name in ("first", "second", "third"))
        assert acknowledge_notification(db, second).status == "acknowledged"
        assert resolve_notification(db, third).status == "resolved"
    assert _statuses(engine) == {"first": "open", "second": "acknowledged", "third": "resolved"}
    assert _blocking(engine) == {"first", "second"}, "only Resolve lets the bot buy again"
    with Session(engine) as db:
        row = db.get(Notification, second)
        seen = row.acknowledged_at
        assert seen is not None and row.resolved_at is None
        assert acknowledge_notification(db, third).status == "resolved", "Acknowledge never opens a closed alert again"
        row = resolve_notification(db, second)
        assert row.acknowledged_at == seen and row.resolved_at is not None
        assert resolve_notification(db, first).acknowledged_at is not None
    assert _blocking(engine) == set()


@pytest.mark.parametrize("button", [acknowledge_notification, resolve_notification])
def test_an_unknown_alert_is_refused_and_nothing_changes(engine, button):
    with Session(engine) as db:
        known = _alert(db, "known")
        with pytest.raises(ValueError, match="Unknown notification"):
            button(db, known + 1)
    assert _statuses(engine) == {"known": "open"}


def test_a_good_run_closes_only_its_own_failures(engine):
    with Session(engine) as db:
        job = {"category": "scheduled_job", "source": "stock_monitoring_job"}
        _alert(db, "own failure", **job)
        _alert(db, "own warning", severity="warning", **job)
        _alert(db, "another job", category="scheduled_job", source="intraday_market_data_import")
        _alert(db, "not about a job")
        assert resolve_successful_job_notifications(db, "stock_monitoring_job") == 1
        assert resolve_successful_job_notifications(db, "stock_monitoring_job") == 0
        db.commit()
    assert _statuses(engine) == {"own failure": "resolved", "own warning": "open", "another job": "open",
                                 "not about a job": "open"}


def test_one_warning_stays_up_to_date_and_closes(engine):
    with Session(engine) as db:
        keep_one_warning(db, "prices", "Prices are missing", "3 of 45")
        keep_one_warning(db, "prices", "Prices are missing", "9 of 45")
        db.rollback()
        rows = db.query(Notification).all()
        assert [(row.message, row.severity, row.status) for row in rows] == [("9 of 45", "warning", "open")]
        keep_one_warning(db, "prices", "Prices are missing", None)
    assert _statuses(engine) == {"Prices are missing": "resolved"}


def test_only_the_last_session_counts_as_todays_prices(engine):
    """Tuesday morning: Friday's prices are old news. Half of the stocks with Monday's is enough to be quiet."""
    tuesday = datetime(2026, 12, 15, 13, 15, tzinfo=UTC)
    stocks = ["AAA", "BBB", "CCC", "DDD"]

    def arrives(symbol, day, source="yfinance"):
        with Session(engine) as db:
            db.add(MarketPrice(symbol=symbol, price_date=day, source=source))
            db.commit()
            tell_about_missing_prices(db, stocks, now=tuesday)
        return _statuses(engine).get("Daily prices are missing")

    for symbol in stocks:
        assert arrives(symbol, date(2026, 12, 11)) == "open"
    assert arrives("AAA", date(2026, 12, 14)) == "open"
    assert arrives("BBB", date(2026, 12, 14), source="sample") == "open", "made-up prices do not count"
    assert arrives("BBB", date(2026, 12, 14)) == "resolved"
