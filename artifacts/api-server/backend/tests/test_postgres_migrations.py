"""The migrated PostgreSQL database must match the models.

The API refuses to start outside production when they differ, and SQLite, where
the other migration tests run, has no jsonb and so cannot show that.
"""
from uuid import uuid4

import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.engine import make_url
from sqlalchemy.orm import Session

from alembic import command
from app.core.config import settings
from app.db.schema import assert_schema_current, migration_config
from app.models import models, stock_paper  # noqa: F401  (register every table)
from app.services.operational_hardening import (
    IMMUTABLE_TABLES,
    _database_check,
    _database_structure_check,
)

pytestmark = pytest.mark.postgres


@pytest.fixture
def empty_database():
    """A database of its own: the migrations name the ``public`` schema."""
    url = make_url(settings.database_url)
    if url.get_backend_name() != "postgresql":
        pytest.skip("needs DATABASE_URL to be a PostgreSQL server")
    name = "pgtest_" + uuid4().hex
    owner = create_engine(url, isolation_level="AUTOCOMMIT")
    with owner.connect() as connection:
        connection.execute(text(f"""CREATE DATABASE "{name}" ENCODING 'UTF8' TEMPLATE template0"""))
    engine = create_engine(url.set(database=name))
    try:
        yield engine
    finally:
        engine.dispose()
        with owner.connect() as connection:
            connection.execute(text(f'DROP DATABASE "{name}" WITH (FORCE)'))
        owner.dispose()


def _migrate(engine):
    config = migration_config()
    config.set_main_option("sqlalchemy.url", engine.url.render_as_string(hide_password=False).replace("%", "%%"))
    command.upgrade(config, "head")


def test_a_migrated_database_passes_the_startup_check(empty_database):
    _migrate(empty_database)
    assert_schema_current(empty_database)


def test_the_operations_report_names_what_the_database_lost(empty_database):
    _migrate(empty_database)
    with Session(empty_database) as db:
        triggers = set(db.scalars(text("SELECT tgname FROM pg_trigger WHERE NOT tgisinternal")))
        assert triggers == {f"{table}_immutable" for table in IMMUTABLE_TABLES}  # keep the list in step
        assert _database_structure_check(db)["status"] == "clear"

        # What a publish has done: a table dropped, another dropped and made
        # again without its trigger, a column gone; the revision marker is untouched.
        db.execute(text("DROP TABLE research_shadow_picks"))
        db.execute(text("DROP TRIGGER audit_logs_immutable ON audit_logs"))
        db.execute(text("ALTER TABLE research_lab_reports DROP COLUMN stage"))
        found = _database_structure_check(db)
    assert found["status"] == "breach"
    assert found["details"] == {"missing_tables": ["research_shadow_picks"],
                                "missing_columns": ["research_lab_reports.stage"],
                                "missing_triggers": ["audit_logs_immutable"]}
    for name in ("research_shadow_picks", "research_lab_reports.stage", "audit_logs_immutable"):
        assert name in found["message"]


@pytest.mark.parametrize("zone, status", [("UTC", "clear"), ("Etc/UTC", "clear"), ("GMT", "clear"), ("America/New_York", "breach")])
def test_the_operations_report_flags_a_database_not_on_utc(empty_database, zone, status):
    with Session(empty_database) as db:
        db.execute(text(f"SET TIME ZONE '{zone}'"))
        found = _database_check(db)
    assert found["status"] == status and found["details"]["time_zone"] == zone
    assert ("must be UTC" in found["message"]) is (status == "breach")
