from __future__ import annotations

import logging
import os
from collections.abc import Generator, Mapping

from sqlalchemy import Select, create_engine, event, text
from sqlalchemy.engine import Engine
from sqlalchemy.exc import DBAPIError
from sqlalchemy.orm import Session, sessionmaker

from app.core.config import settings

logger = logging.getLogger(__name__)

# Every paper process tags its connections with the deploy's boot id so a new
# deploy can tell which sessions a replaced instance left behind.
APPLICATION_NAME_PREFIX = "frozen-paper:"


def application_name(environ: Mapping[str, str] | None = None) -> str:
    env = os.environ if environ is None else environ
    boot_id = (env.get("PAPER_BOOT_ID") or "").strip()
    return f"{APPLICATION_NAME_PREFIX}{boot_id}"[:63] if boot_id else "frozen-paper"


# A connection whose network path goes silent (a database moved or a route lost,
# without a close) kept its thread waiting for Linux's default of two hours;
# the thread workers have no task time limit that would end it. Ask the server's
# kernel after 30 idle seconds, then every 10: three missed answers are an error
# the job can retry. A long query on a live connection is not affected.
NETWORK_LOSS_ARGS = {
    "keepalives": 1, "keepalives_idle": 30, "keepalives_interval": 10, "keepalives_count": 3,
    "tcp_user_timeout": 60_000,
}

connect_args = (
    {"check_same_thread": False}
    if settings.database_url.startswith("sqlite")
    else {"connect_timeout": 10, "application_name": application_name(), **NETWORK_LOSS_ARGS}
)

engine = create_engine(
    settings.database_url,
    connect_args=connect_args,
    pool_pre_ping=True,
    pool_timeout=10,
)


def first_row_only(statement):
    """``statement`` limited to one row when it is a plain SELECT with no limit of its own.

    ``Session.scalar`` returns the first column of the first row, but the
    database still sends every matching row and the driver holds them all.
    "The latest row" written as ``db.scalar(select(X).order_by(...))`` therefore
    costs the whole table (2026-11-13: the monitoring snapshots, up to 1.8 GiB
    a call).  The result is the same with LIMIT 1.  Statements that already
    page, or that lock rows, are left alone.
    """
    if (isinstance(statement, Select) and statement._limit_clause is None and statement._offset_clause is None
            and statement._fetch_clause is None and statement._for_update_arg is None):
        return statement.limit(1)
    return statement


class OneRowScalarSession(Session):
    """A session whose ``scalar()`` asks the database for the one row it reads."""

    def scalar(self, statement, *args, **kwargs):
        return super().scalar(first_row_only(statement), *args, **kwargs)


SessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=engine, class_=OneRowScalarSession)


def _limit_idle_transactions(dbapi_connection, _record=None) -> None:
    # A worker killed mid-transaction (a replaced deployment VM) left its
    # session "idle in transaction" holding paper account and recovery row
    # locks for up to 50 minutes, freezing the new deployment. Let the server
    # end such sessions; live work never idles that long inside a transaction.
    seconds = int(settings.database_idle_in_transaction_timeout_seconds)
    cursor = dbapi_connection.cursor()
    try:
        cursor.execute(f"SET idle_in_transaction_session_timeout = '{seconds}s'")
    finally:
        cursor.close()
    dbapi_connection.commit()


if engine.dialect.name == "postgresql" and settings.database_idle_in_transaction_timeout_seconds > 0:
    event.listen(engine, "connect", _limit_idle_transactions)


def _use_utc(dbapi_connection, _record=None) -> None:
    # Columns filled in by the database (now() in a column without a time zone)
    # are written in the connection's time zone and read back here as UTC. On a
    # server set to New York they look five hours old: heartbeats and locks seem
    # stale and healthy jobs are reported as stopped.
    cursor = dbapi_connection.cursor()
    try:
        cursor.execute("SET TIME ZONE 'UTC'")
    finally:
        cursor.close()
    dbapi_connection.commit()


if engine.dialect.name == "postgresql":
    event.listen(engine, "connect", _use_utc)


# A replaced deploy's process can be stopped mid-transaction. Its session then
# sits "idle in transaction" holding the recovery-state row lock until the
# idle timeout above ends it; meanwhile the new deploy's watchdog and monitor
# wait on that lock and the watchdog re-pauses trading (2026-11-06: 10 and 30
# minutes after two publishes). Sessions of another boot idle this long have
# no live owner here.
PREVIOUS_BOOT_IDLE_SECONDS = 60
_PREVIOUS_BOOT_SESSIONS = text(
    "SELECT pid, application_name FROM pg_stat_activity "
    "WHERE datname = current_database() AND pid <> pg_backend_pid() "
    "AND application_name LIKE :prefix AND application_name <> :current "
    "AND state IN ('idle in transaction', 'idle in transaction (aborted)') "
    "AND state_change < now() - make_interval(secs => :idle_seconds)"
)

# A machine that disappears without closing its connections also leaves the
# scheduled jobs' advisory locks behind. They sit on plain "idle" sessions, so
# the rule above misses them, and the server only finds out after its own
# keepalive (two hours by default); until then the new deploy skips that job as
# "duplicate worker lease is active". A live deploy's watchdog and monitor talk
# to the database every 30-60 seconds under the same name, so a boot with no
# sign of life on any session for this long is gone.
PREVIOUS_BOOT_SILENT_SECONDS = 180
_SILENT_BOOT_SESSIONS = text(
    "SELECT old.pid, old.application_name FROM pg_stat_activity old "
    "WHERE old.datname = current_database() AND old.pid <> pg_backend_pid() "
    "AND old.application_name LIKE :prefix AND old.application_name <> :current "
    "AND NOT EXISTS (SELECT 1 FROM pg_stat_activity live "
    "WHERE live.datname = old.datname AND live.application_name = old.application_name "
    "AND (live.state = 'active' "
    "OR coalesce(live.state_change, live.backend_start) >= now() - make_interval(secs => :silent_seconds)))"
)


def release_previous_boot_transactions(bind: Engine | None = None, environ: Mapping[str, str] | None = None,
                                       idle_seconds: int = PREVIOUS_BOOT_IDLE_SECONDS,
                                       silent_seconds: int = PREVIOUS_BOOT_SILENT_SECONDS) -> list[int]:
    """End another boot's idle transactions, and every session of a boot that has gone silent.

    Returns the terminated backend pids.

    A no-op without ``PAPER_BOOT_ID`` or off PostgreSQL. Sessions of this boot
    and untagged clients are never touched.
    """
    bind = bind or engine
    env = os.environ if environ is None else environ
    if not (env.get("PAPER_BOOT_ID") or "").strip() or bind.dialect.name != "postgresql":
        return []
    released: list[int] = []
    with bind.connect() as connection:
        connection = connection.execution_options(isolation_level="AUTOCOMMIT")
        names = {"prefix": APPLICATION_NAME_PREFIX + "%", "current": application_name(env)}
        for what, statement, limit in (
            ("an idle transaction", _PREVIOUS_BOOT_SESSIONS, {"idle_seconds": idle_seconds}),
            ("a session with no live owner", _SILENT_BOOT_SESSIONS, {"silent_seconds": silent_seconds}),
        ):
            for pid, name in connection.execute(statement, names | limit).all():
                if connection.execute(text("SELECT pg_terminate_backend(:pid)"), {"pid": pid}).scalar():
                    released.append(int(pid))
                    logger.warning("Ended %s left by a previous deploy: pid=%s application=%s", what, pid, name)
    return released


def limit_lock_waits(seconds: int, bind: Engine | None = None) -> None:
    """Make this process's PostgreSQL sessions give up a lock wait after ``seconds``.

    For loops that retry on their next cycle (watchdog, monitor): a wait that
    never ends would otherwise hide them until the blocking session is gone.
    """
    bind = bind or engine
    if bind.dialect.name != "postgresql" or seconds <= 0:
        return

    def _set_lock_timeout(dbapi_connection, _record=None) -> None:
        cursor = dbapi_connection.cursor()
        try:
            cursor.execute(f"SET lock_timeout = '{int(seconds)}s'")
        finally:
            cursor.close()
        dbapi_connection.commit()

    event.listen(bind, "connect", _set_lock_timeout)


def get_db() -> Generator[Session, None, None]:
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()


def is_deadlock(exc: BaseException) -> bool:
    """PostgreSQL ended this transaction to break a deadlock.  All of it was rolled back, so it can run again."""
    orig = getattr(exc, "orig", None)
    return isinstance(exc, DBAPIError) and (
        getattr(orig, "sqlstate", None) == "40P01" or type(orig).__name__ == "DeadlockDetected"
    )
