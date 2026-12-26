"""The throwaway SQLite database one replay runs against.

Column defaults and ``func.now()`` compile to ``CURRENT_TIMESTAMP`` on SQLite,
which is the machine's clock. Order ages, retry keys and per-session caps read
those columns, so both the schema and every statement use ``sim_now()``, a
function backed by the simulated clock.
"""
from __future__ import annotations

import sqlite3
import tempfile
from pathlib import Path

from sqlalchemy import create_engine, create_mock_engine, event
from sqlalchemy.pool import NullPool

from app.db import schema  # noqa: F401  (registers every table)
from app.db.base import Base
from app.db.session import OneRowScalarSession
from sqlalchemy.orm import sessionmaker

from .clock import SimClock

_WALL_CLOCK, _SIM_CLOCK = "CURRENT_TIMESTAMP", "(sim_now())"


def _schema_statements() -> list[str]:
    statements: list[str] = []
    engine = create_mock_engine(
        "sqlite://", lambda ddl, *_a, **_k: statements.append(str(ddl.compile(dialect=engine.dialect))))
    type(Base.metadata).create_all(Base.metadata, engine)
    return [statement.replace(_WALL_CLOCK, _SIM_CLOCK) for statement in statements]


class SimDatabase:
    """A private SQLite file in its own temporary folder, deleted on ``close``."""

    def __init__(self, clock: SimClock, copy_from: "SimDatabase | None" = None):
        self.clock = clock
        self._folder = tempfile.TemporaryDirectory(prefix="market-simulator-")
        self.path = Path(self._folder.name) / "replay.sqlite"
        if copy_from is not None:
            source, target = sqlite3.connect(copy_from.path), sqlite3.connect(self.path)
            try:
                source.backup(target)
            finally:
                source.close()
                target.close()
        self.engine = create_engine(f"sqlite:///{self.path}", poolclass=NullPool,
                                    connect_args={"check_same_thread": False, "timeout": 5})
        event.listen(self.engine, "connect", self._prepare)
        event.listen(self.engine, "before_cursor_execute", self._simulated_now, retval=True)
        self.sessions = sessionmaker(autocommit=False, autoflush=False, bind=self.engine, class_=OneRowScalarSession)
        if copy_from is None:
            with self.engine.begin() as connection:
                for statement in _schema_statements():
                    connection.exec_driver_sql(statement)

    def _prepare(self, connection, _record) -> None:
        connection.create_function("sim_now", 0, lambda: self.clock.now.strftime("%Y-%m-%d %H:%M:%S"))
        # Durability is worthless here: the file is deleted when the run ends.
        connection.execute("PRAGMA synchronous=OFF")
        connection.execute("PRAGMA journal_mode=WAL")

    @staticmethod
    def _simulated_now(_conn, _cursor, statement, parameters, _context, _many):
        return statement.replace(_WALL_CLOCK, _SIM_CLOCK), parameters

    def close(self) -> None:
        self.engine.dispose()
        self._folder.cleanup()
