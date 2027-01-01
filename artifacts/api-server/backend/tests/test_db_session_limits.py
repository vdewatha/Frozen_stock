from unittest.mock import MagicMock, patch

import pytest
from sqlalchemy import text

from app.core.config import settings
from app.db import session


def test_connections_limit_idle_transactions():
    dbapi_connection = MagicMock()
    with patch.object(settings, "database_idle_in_transaction_timeout_seconds", 600):
        session._limit_idle_transactions(dbapi_connection)
    cursor = dbapi_connection.cursor.return_value
    cursor.execute.assert_called_once_with("SET idle_in_transaction_session_timeout = '600s'")
    cursor.close.assert_called_once()
    dbapi_connection.commit.assert_called_once()


def test_job_lock_connection_stays_outside_a_transaction():
    from pathlib import Path

    source = Path(__file__).resolve().parents[1].joinpath("app/tasks/jobs.py").read_text()
    assert 'connect().execution_options(isolation_level="AUTOCOMMIT")' in source


def test_a_silent_network_loss_ends_within_about_a_minute():
    # libpq gives up after idle + interval * count seconds without an answer.
    limits = session.NETWORK_LOSS_ARGS
    assert limits["keepalives"] == 1
    assert limits["keepalives_idle"] + limits["keepalives_interval"] * limits["keepalives_count"] <= 60
    assert limits["tcp_user_timeout"] <= 60_000
    # They end a dead connection, never a long query on a live one.
    assert not {"options", "statement_timeout"} & set(limits)


@pytest.mark.postgres
def test_times_written_by_the_database_are_utc_on_a_server_set_to_new_york(monkeypatch):
    from app.tasks.research_worker import _one_off_session

    monkeypatch.setenv("PGTZ", "America/New_York")  # the client's wish for the server's setting
    session.engine.dispose()
    try:
        with session.SessionLocal() as pooled, _one_off_session() as own:
            for db in (pooled, own):
                assert db.scalar(text("SELECT CAST(now() AS timestamp) = now() AT TIME ZONE 'UTC'"))
                db.rollback()
                assert db.scalar(text("SHOW timezone")) == "UTC"
    finally:
        session.engine.dispose()
