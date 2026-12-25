"""Build the SQLite test schema once per process and copy it into each empty database.

Most database tests call ``Base.metadata.create_all(engine)`` on a new SQLite
database. Issuing ~100 CREATE TABLEs each time was about 30% of the suite's run
time. ``conftest.py`` installs this module, which replaces ``create_all`` on the
application's own metadata object, so the tests need no change.

Only a complete ``create_all(engine)`` on a brand-new SQLite database is served
by a copy. Every other call runs SQLAlchemy's own ``create_all`` unchanged; the
conditions are in ``_is_plain_sqlite_create`` and ``_copy_into``.
"""
import sqlite3
import threading
from contextlib import suppress

from sqlalchemy import create_engine, create_mock_engine, event
from sqlalchemy.engine import Engine
from sqlalchemy.pool import Pool, StaticPool


class _DatabaseBusy(Exception):
    pass


def _stop_when_busy(status, _remaining, _total):
    # sqlite3's backup() otherwise retries a locked target forever; create_all
    # gives up after the connection's own timeout.
    if status in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED):
        raise _DatabaseBusy


def _has_ddl_listeners(metadata) -> bool:
    items = [metadata]
    for table in metadata.tables.values():
        items += [table, *table.indexes, *table.constraints]
    return any(item.dispatch.before_create or item.dispatch.after_create for item in items)


def _ddl_statements(metadata) -> tuple[str, ...]:
    """The statements ``create_all`` would send to an empty SQLite database, in order."""
    statements = []
    engine = create_mock_engine(
        "sqlite://", lambda ddl, *_args, **_kwargs: statements.append(str(ddl.compile(dialect=engine.dialect)))
    )
    type(metadata).create_all(metadata, engine)
    return tuple(statements)


class SchemaTemplate:
    """Serves ``metadata.create_all`` from a prepared copy where that is equivalent."""

    def __init__(self, metadata):
        self.metadata = metadata
        self.copies = 0
        self._lock = threading.Lock()
        self._statements = None
        self._source = None

    def install(self) -> None:
        self.metadata.create_all = self.create_all

    def create_all(self, bind, tables=None, checkfirst=True) -> None:
        if tables is None and self._is_plain_sqlite_create(bind) and self._copy_into(bind):
            return
        type(self.metadata).create_all(self.metadata, bind, tables=tables, checkfirst=checkfirst)

    def _is_plain_sqlite_create(self, bind) -> bool:
        return (
            # Not a Connection, whose open transaction create_all would join, nor
            # an engine whose options can rename schemas or change transactions.
            type(bind) is Engine
            and bind.dialect.name == "sqlite"
            and not bind.get_execution_options()
            # A copy sends no statements, so nothing may be listening for them.
            and not bind._has_events
            and not _has_ddl_listeners(self.metadata)
            and not any(table.schema for table in self.metadata.tables.values())
        )

    def _copy_into(self, engine) -> bool:
        """Copy the schema into the engine's database; False if it is not brand new or is locked."""
        pooled = engine.raw_connection()
        try:
            target = pooled.driver_connection
            if not isinstance(target, sqlite3.Connection) or target.in_transaction:
                return False
            # Zero pages means nothing was ever written: no tables, and no
            # journal mode or user_version that a copy would overwrite.
            if target.execute("PRAGMA page_count").fetchone()[0]:
                return False
            # Temporary tables also count as existing for create_all.
            if target.execute("SELECT count(*) FROM sqlite_temp_master").fetchone()[0]:
                return False
            with self._lock:
                self._refresh()
                self._source.backup(target, progress=_stop_when_busy)
                self.copies += 1
            return True
        except (_DatabaseBusy, sqlite3.Error):
            return False  # create_all reports the problem in its usual way.
        finally:
            pooled.close()

    def _refresh(self) -> None:
        """Rebuild the template if the metadata no longer produces the same statements.

        Comparing the statements costs about 15 ms a call, but unlike a table
        count it cannot miss a late model import or an altered column or index.
        """
        statements = _ddl_statements(self.metadata)
        if statements == self._statements:
            return
        source = sqlite3.connect(":memory:", check_same_thread=False)
        engine = create_engine("sqlite://", creator=lambda: source, poolclass=StaticPool)
        type(self.metadata).create_all(self.metadata, engine)
        self._source = source
        self._statements = statements


def _skip_disk_sync(dbapi_connection, _record) -> None:
    if isinstance(dbapi_connection, sqlite3.Connection):
        # Only a speed setting: a locked or damaged file must fail in the test's own query.
        with suppress(sqlite3.Error):
            dbapi_connection.execute("PRAGMA synchronous=OFF")


def skip_disk_sync_for_sqlite() -> None:
    """Stop SQLAlchemy's SQLite connections in this process from waiting for the disk.

    That wait protects a database only from an operating system crash or power
    loss, never from a killed process, and test databases are thrown away.
    Subprocesses and direct ``sqlite3.connect`` calls keep SQLite's default.
    """
    if not event.contains(Pool, "connect", _skip_disk_sync):
        event.listen(Pool, "connect", _skip_disk_sync)
