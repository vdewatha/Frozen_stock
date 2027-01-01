"""The owner hears about a filling database while alerts can still be saved."""
from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.orm import Session

from app.db.base import Base
from app.db.session import SessionLocal
from app.models import Notification
from app.services import database_size
from app.services.notifications import trading_blocking_critical_filter

NOW = datetime(2027, 1, 4, 11, 35, tzinfo=timezone.utc)


def _reading(gib: float) -> dict:
    return {"bytes": int(gib * database_size.GIB), "largest": [{"table": "strategy_signals", "bytes": int(gib * 0.9 * database_size.GIB)}]}


@pytest.fixture
def db():
    engine = create_engine("sqlite://")
    Base.metadata.create_all(engine)
    with Session(engine) as session:
        yield session
    engine.dispose()


def test_one_warning_opens_at_the_level_and_is_kept_up_to_date(db):
    assert database_size.record_size_warning(db, _reading(79.9), NOW) is None
    database_size.record_size_warning(db, _reading(80.0), NOW)
    db.commit()
    alert = db.query(Notification).one()
    assert (alert.severity, alert.title) == ("warning", "The database has reached 80.0 GiB")
    assert "strategy_signals 72.0 GiB" in alert.message and "a week" not in alert.message
    database_size.record_size_warning(db, _reading(82.4), NOW + timedelta(days=14))
    db.commit()
    alert = db.query(Notification).one()
    assert "holds 82.4 GiB" in alert.message and "It grew 1.2 GiB a week" in alert.message
    # Trading goes on, and a resolved warning can be given again.
    assert db.query(Notification).filter(trading_blocking_critical_filter()).count() == 0
    alert.status = "resolved"
    db.commit()
    database_size.record_size_warning(db, _reading(82.5), NOW + timedelta(days=15))
    db.commit()
    assert db.query(Notification).count() == 2


def test_other_databases_are_not_checked(db):
    assert database_size.read_size(db) is None
    assert database_size.record_size_warning(db, None, NOW) is None


@pytest.mark.postgres
def test_postgres_reports_its_size_and_largest_tables():
    with SessionLocal() as session:  # rolled back at the end
        session.execute(text("CREATE TABLE size_check AS SELECT generate_series(1, 20000) AS n"))
        reading = database_size.read_size(session)
    sizes = [row["bytes"] for row in reading["largest"]]
    assert 1 <= len(sizes) <= 3 and min(sizes) > 0 and sizes == sorted(sizes, reverse=True)
    assert reading["bytes"] > max(sizes)
