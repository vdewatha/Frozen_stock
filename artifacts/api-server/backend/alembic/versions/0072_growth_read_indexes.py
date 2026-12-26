"""Indexes for the reads that search the fastest growing tables.

Without them each of these reads goes through the whole table, which grows
every trading day.  Measured on a local copy with a year of audit rows and
experiments and a month of signals: audit lookups 0.8-1.2 s to under 5 ms, a
strategy's latest experiment 0.3-0.4 s to under 1 ms, the weekly signal review
1.2-1.4 s to 0.4 s.  Migrations run before the workers start, so the build
(seconds at that size) holds up no writer.
"""
from alembic import op
import sqlalchemy as sa

revision = "0072_growth_read_indexes"
down_revision = "0071_research_shadow_book"
branch_labels = None
depends_on = None

INDEXES = (
    ("ix_strategy_signals_strategy_time", "strategy_signals", ["strategy_id", "signal_time"]),
    ("ix_strategy_experiments_strategy_created", "strategy_experiments", ["strategy_id", "created_at", "id"]),
    ("ix_audit_logs_event_action", "audit_logs", ["event_type", "action", "id"]),
)


def upgrade():
    inspector = sa.inspect(op.get_bind())
    tables = set(inspector.get_table_names())
    for name, table, columns in INDEXES:
        # The repaired interim schema (test_stock_interim_migration.py) lacks some of these.
        if table not in tables or not set(columns) <= {column["name"] for column in inspector.get_columns(table)}:
            continue
        if name not in {index["name"] for index in inspector.get_indexes(table)}:
            op.create_index(name, table, columns)


def downgrade():
    for name, table, _ in reversed(INDEXES):
        op.drop_index(name, table_name=table)
