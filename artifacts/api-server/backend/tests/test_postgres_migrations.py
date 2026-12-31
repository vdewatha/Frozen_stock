"""The migrated PostgreSQL database must match the models.

The API refuses to start outside production when they differ, and SQLite, where
the other migration tests run, has no jsonb and so cannot show that.
"""
from uuid import uuid4

import pytest
from alembic import command
from sqlalchemy import create_engine, text
from sqlalchemy.engine import make_url

from app.core.config import settings
from app.db.schema import assert_schema_current, migration_config
from app.models import models, stock_paper  # noqa: F401  (register every table)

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


def test_a_migrated_database_passes_the_startup_check(empty_database):
    config = migration_config()
    config.set_main_option("sqlalchemy.url", empty_database.url.render_as_string(hide_password=False).replace("%", "%%"))
    command.upgrade(config, "head")
    assert_schema_current(empty_database)
