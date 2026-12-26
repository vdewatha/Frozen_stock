"""After-close research shadow book: its own bars, candidates, sessions and runs.

Research only.  Nothing here is read by the paper trading cycle, the ledger
or model training.
"""
from alembic import op
import sqlalchemy as sa

revision = "0071_research_shadow_book"
down_revision = "0070_artifact_blobs"
branch_labels = None
depends_on = None

TABLES = ("research_shadow_bars", "research_shadow_candidates", "research_shadow_sessions", "research_shadow_runs")


def upgrade():
    existing = set(sa.inspect(op.get_bind()).get_table_names())
    if "research_shadow_bars" not in existing:
        op.create_table(
            "research_shadow_bars",
            sa.Column("symbol", sa.String(16), primary_key=True),
            sa.Column("session", sa.Date(), primary_key=True),
            sa.Column("open", sa.Float(), nullable=False),
            sa.Column("high", sa.Float(), nullable=False),
            sa.Column("low", sa.Float(), nullable=False),
            sa.Column("close", sa.Float(), nullable=False),
            sa.Column("volume", sa.Float(), nullable=False),
            sa.Column("imported_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        )
        op.create_index("ix_research_shadow_bars_session", "research_shadow_bars", ["session"])
    if "research_shadow_sessions" not in existing:
        op.create_table(
            "research_shadow_sessions",
            sa.Column("session", sa.Date(), primary_key=True),
            sa.Column("phase", sa.String(16), nullable=False),
            sa.Column("rank_version", sa.String(32), nullable=False),
            sa.Column("frozen_at", sa.DateTime(timezone=True), nullable=False),
            sa.Column("prediction_sha256", sa.String(64), nullable=False),
            sa.Column("candidates", sa.Integer(), nullable=False),
            sa.Column("eligible", sa.Integer(), nullable=False),
            sa.Column("conditions", sa.JSON(), nullable=False),
            sa.Column("summary", sa.JSON(), nullable=False),
        )
    if "research_shadow_candidates" not in existing:
        op.create_table(
            "research_shadow_candidates",
            sa.Column("id", sa.Integer(), primary_key=True),
            sa.Column("session", sa.Date(), nullable=False),
            sa.Column("symbol", sa.String(16), nullable=False),
            sa.Column("eligible", sa.Boolean(), nullable=False),
            sa.Column("reject_reason", sa.String(64)),
            sa.Column("close", sa.Float()),
            sa.Column("score", sa.Float()),
            sa.Column("rank", sa.Integer()),
            sa.Column("bucket", sa.String(8)),
            sa.Column("buy_signals", sa.Integer(), nullable=False, server_default="0"),
            sa.Column("features", sa.JSON(), nullable=False),
            sa.Column("signals", sa.JSON(), nullable=False),
            sa.Column("entry_session", sa.Date()),
            sa.Column("entry_price", sa.Float()),
            sa.Column("outcomes", sa.JSON(), nullable=False),
            sa.Column("pending", sa.Boolean(), nullable=False, server_default=sa.true()),
            sa.UniqueConstraint("session", "symbol", name="uq_research_shadow_candidate"),
        )
        op.create_index("ix_research_shadow_candidates_pending", "research_shadow_candidates", ["pending", "session"])
    if "research_shadow_runs" not in existing:
        op.create_table(
            "research_shadow_runs",
            sa.Column("id", sa.Integer(), primary_key=True),
            sa.Column("session", sa.Date(), nullable=False),
            sa.Column("started_at", sa.DateTime(timezone=True), nullable=False),
            sa.Column("finished_at", sa.DateTime(timezone=True)),
            sa.Column("status", sa.String(16), nullable=False),
            sa.Column("stage", sa.String(32), nullable=False),
            sa.Column("detail", sa.JSON(), nullable=False),
        )
        op.create_index("ix_research_shadow_runs_session", "research_shadow_runs", ["session"])


def downgrade():
    for table in reversed(TABLES):
        op.drop_table(table)
