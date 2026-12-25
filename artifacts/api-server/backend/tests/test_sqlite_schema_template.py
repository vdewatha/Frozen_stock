"""The copied SQLite test schema must equal what SQLAlchemy's create_all builds."""
import sqlite3
import subprocess
import sys
import threading

import pytest
from sqlalchemy import (
    DDL, CheckConstraint, Column, ForeignKey, Index, Integer, MetaData, String, Table, create_engine, event, text,
)
from sqlalchemy.exc import OperationalError
from sqlalchemy.pool import StaticPool

from app.db.base import Base
from tests.sqlite_schema_template import SchemaTemplate

PRAGMAS = ("foreign_keys", "journal_mode", "page_size", "encoding", "user_version", "auto_vacuum")


def _metadata() -> MetaData:
    metadata = MetaData()
    Table("parent", metadata, Column("id", Integer, primary_key=True), Column("name", String(20), unique=True))
    Table(
        "child", metadata,
        Column("id", Integer, primary_key=True),
        Column("parent_id", ForeignKey("parent.id", ondelete="CASCADE"), index=True),
        Column("state", String, nullable=False, server_default="new"),
        CheckConstraint("state <> ''", name="ck_child_state"),
        Index("uq_child_new", "parent_id", unique=True, sqlite_where=text("state = 'new'")),
        sqlite_autoincrement=True,
    )
    return metadata


def _describe(engine):
    with engine.connect() as connection:
        schema = connection.execute(text(
            "SELECT type, name, tbl_name, rootpage, sql FROM sqlite_master ORDER BY rowid")).all()
        return schema, {name: connection.execute(text(f"PRAGMA {name}")).scalar() for name in PRAGMAS}


def _names(engine) -> set[str]:
    return {row.name for row in _describe(engine)[0]}


@pytest.fixture(params=["memory", "static_memory", "file"])
def new_engine(request, tmp_path):
    engines = []

    def make():
        if request.param == "memory":
            engine = create_engine("sqlite://")
        elif request.param == "static_memory":
            engine = create_engine("sqlite://", poolclass=StaticPool, connect_args={"check_same_thread": False})
        else:
            engine = create_engine(f"sqlite:///{tmp_path / f'{len(engines)}.db'}")
        engines.append(engine)
        return engine

    yield make
    for engine in engines:
        engine.dispose()


def _assert_same_as_sqlalchemy(template, new_engine, *, copied, **options):
    before = template.copies
    actual, expected = new_engine(), new_engine()
    template.create_all(actual, **options)
    assert template.copies - before == int(copied)
    MetaData.create_all(template.metadata, expected, **options)
    assert _describe(actual) == _describe(expected)
    return actual


@pytest.mark.parametrize("checkfirst", [True, False])
def test_application_schema_is_copied_and_identical(new_engine, checkfirst):
    template = Base.metadata.create_all.__self__
    assert isinstance(template, SchemaTemplate)  # conftest.py installed it
    engine = _assert_same_as_sqlalchemy(template, new_engine, copied=True, checkfirst=checkfirst)
    assert set(Base.metadata.tables) <= _names(engine)


def test_copy_keeps_indexes_constraints_and_foreign_key_setting(new_engine):
    engine = _assert_same_as_sqlalchemy(SchemaTemplate(_metadata()), new_engine, copied=True)
    assert {"ix_child_parent_id", "uq_child_new", "sqlite_sequence"} <= _names(engine)
    # Foreign keys stay off by default, so this orphan is accepted as before.
    with engine.begin() as connection:
        connection.execute(text("INSERT INTO child (parent_id) VALUES (99)"))


def test_foreign_key_enforcement_chosen_by_a_test_is_kept(new_engine):
    engine = new_engine()
    event.listen(engine, "connect", lambda connection, _: connection.execute("PRAGMA foreign_keys=ON"))
    template = SchemaTemplate(_metadata())
    template.create_all(engine)
    assert template.copies == 1
    assert _describe(engine)[1]["foreign_keys"] == 1


def _late_table(metadata):
    Table("late", metadata, Column("id", Integer, primary_key=True))


def _swap_table(metadata):
    metadata.remove(metadata.tables["child"])
    _late_table(metadata)


def _late_index(metadata):
    Index("ix_late", metadata.tables["child"].c.state)


def _late_column(metadata):
    metadata.tables["child"].append_column(Column("late", Integer))


def _altered_column(metadata):
    metadata.tables["parent"].c.name.nullable = False


def _altered_type(metadata):
    metadata.tables["parent"].c.name.type.length = 40


@pytest.mark.parametrize("change", [
    _late_table, _swap_table, _late_index, _late_column, _altered_column, _altered_type,
])
def test_changed_metadata_never_gets_the_old_schema(new_engine, change):
    template = SchemaTemplate(_metadata())
    before = _describe(_assert_same_as_sqlalchemy(template, new_engine, copied=True))
    change(template.metadata)
    after = _describe(_assert_same_as_sqlalchemy(template, new_engine, copied=True))
    assert after != before


@pytest.mark.parametrize("on_table", [True, False])
def test_ddl_listeners_run_for_every_database(new_engine, on_table):
    template = SchemaTemplate(_metadata())
    template.create_all(new_engine())  # A template exists before the listener does.
    target = template.metadata.tables["child"] if on_table else template.metadata
    event.listen(target, "after_create", DDL(
        "CREATE TRIGGER trg_child AFTER INSERT ON child BEGIN UPDATE child SET state = 'seen'; END"))
    for _ in range(2):
        assert "trg_child" in _names(_assert_same_as_sqlalchemy(template, new_engine, copied=False))


def test_table_subset_creates_only_those_tables(new_engine):
    template = SchemaTemplate(_metadata())
    for tables, expected in (([template.metadata.tables["parent"]], {"parent"}), ([], set())):
        engine = _assert_same_as_sqlalchemy(template, new_engine, copied=False, tables=tables)
        assert {name for name in _names(engine) if not name.startswith("sqlite_")} == expected


def test_connection_bind_stays_in_the_callers_transaction(new_engine):
    template = SchemaTemplate(_metadata())
    engine = new_engine()
    with engine.connect() as connection:
        template.create_all(connection)
        assert connection.in_transaction()
        connection.commit()
    assert template.copies == 0
    assert {"parent", "child"} <= _names(engine)


def test_existing_content_is_kept_and_checkfirst_still_applies(new_engine):
    template = SchemaTemplate(_metadata())
    engine = new_engine()
    with engine.begin() as connection:
        connection.execute(text("CREATE TABLE parent (id INTEGER PRIMARY KEY, legacy TEXT)"))
        connection.execute(text("INSERT INTO parent VALUES (1, 'kept')"))
    with pytest.raises(OperationalError, match="already exists"):
        template.create_all(engine, checkfirst=False)
    template.create_all(engine)
    template.create_all(engine)
    assert template.copies == 0
    with engine.connect() as connection:
        assert connection.execute(text("SELECT legacy FROM parent")).scalar_one() == "kept"
    assert "child" in _names(engine)


def test_empty_database_with_its_own_settings_is_not_overwritten(new_engine):
    template = SchemaTemplate(_metadata())
    engine = new_engine()
    with engine.begin() as connection:
        connection.execute(text("PRAGMA user_version=7"))
    template.create_all(engine)
    assert template.copies == 0
    assert _describe(engine)[1]["user_version"] == 7
    assert "child" in _names(engine)


def test_temporary_table_counts_as_existing():
    template = SchemaTemplate(_metadata())
    engine = create_engine("sqlite://")
    with engine.begin() as connection:
        connection.execute(text("CREATE TEMP TABLE parent (id INTEGER PRIMARY KEY)"))
    template.create_all(engine)
    assert template.copies == 0
    assert "parent" not in _names(engine)


def test_statement_listeners_and_engine_options_use_sqlalchemy(new_engine):
    template = SchemaTemplate(_metadata())
    engine, statements = new_engine(), []
    event.listen(engine, "before_cursor_execute", lambda *args: statements.append(args[2]))
    template.create_all(engine)
    assert any("CREATE TABLE child" in statement for statement in statements)
    renamed = new_engine().execution_options(schema_translate_map={None: "main"})
    template.create_all(renamed)
    assert template.copies == 0
    assert "child" in _names(renamed)


def test_other_metadata_is_untouched():
    assert "create_all" not in vars(MetaData())
    assert MetaData.create_all.__module__.startswith("sqlalchemy.")


def test_locked_database_fails_like_sqlalchemy_instead_of_waiting_forever(tmp_path):
    path = tmp_path / "locked.db"
    template = SchemaTemplate(_metadata())
    blocker = sqlite3.connect(path, isolation_level=None)
    blocker.execute("BEGIN IMMEDIATE")
    engine = create_engine(f"sqlite:///{path}", connect_args={"timeout": 0.05})
    try:
        with pytest.raises(OperationalError, match="locked"):
            template.create_all(engine)
        blocker.execute("ROLLBACK")
        template.create_all(engine)
        assert template.copies == 1
        assert "child" in _names(engine)
    finally:
        blocker.close()
        engine.dispose()


def test_threads_can_create_databases_at_the_same_time(tmp_path):
    template = SchemaTemplate(_metadata())
    engines = [create_engine(f"sqlite:///{tmp_path / f'{number}.db'}") for number in range(6)]
    threads = [threading.Thread(target=template.create_all, args=(engine,)) for engine in engines]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=30)
    assert template.copies == len(engines)
    assert len({tuple(_describe(engine)[0]) for engine in engines}) == 1
    for engine in engines:
        engine.dispose()


def test_disk_sync_is_skipped_only_for_sqlalchemy_connections_in_this_process(tmp_path):
    engine = create_engine(f"sqlite:///{tmp_path / 'sync.db'}")
    with engine.connect() as connection:
        assert connection.execute(text("PRAGMA synchronous")).scalar_one() == 0
    engine.dispose()
    direct = sqlite3.connect(tmp_path / "sync.db")
    assert direct.execute("PRAGMA synchronous").fetchone()[0] == 2
    direct.close()
    child = subprocess.run(
        [sys.executable, "-c",
         "from sqlalchemy import create_engine, text; "
         "print(create_engine('sqlite://').connect().execute(text('PRAGMA synchronous')).scalar_one())"],
        check=True, capture_output=True, text=True, timeout=30,
    )
    assert child.stdout.strip() == "2"
