"""The shadow book's weekly learner: its fits and the picks it froze before each open.

Research only.  Nothing here is read by the paper trading cycle, the ledger
or model training.
"""
from alembic import op
import sqlalchemy as sa

revision = "0074_research_shadow_learner"
down_revision = "0073_research_lab_reports"
branch_labels = None
depends_on = None


def upgrade() -> None:
    existing = set(sa.inspect(op.get_bind()).get_table_names())
    if "research_shadow_fits" not in existing:
        op.create_table(
            "research_shadow_fits",
            sa.Column("id", sa.Integer(), primary_key=True),
            sa.Column("recipe_version", sa.String(32), nullable=False),
            sa.Column("recipe_sha256", sa.String(64), nullable=False),
            sa.Column("fitted_at", sa.DateTime(timezone=True), nullable=False),
            sa.Column("through_session", sa.Date(), nullable=False),
            sa.Column("first_session", sa.Date(), nullable=False),
            sa.Column("last_session", sa.Date(), nullable=False),
            sa.Column("sessions", sa.Integer(), nullable=False),
            sa.Column("stock_sessions", sa.Integer(), nullable=False),
            sa.Column("protected_left_out", sa.Integer(), nullable=False),
            sa.Column("weights", sa.JSON(), nullable=False),
            sa.Column("data_sha256", sa.String(64), nullable=False),
            sa.UniqueConstraint("recipe_sha256", "through_session", name="uq_research_shadow_fit"),
        )
    if "research_shadow_picks" not in existing:
        op.create_table(
            "research_shadow_picks",
            sa.Column("id", sa.Integer(), primary_key=True),
            sa.Column("recipe_sha256", sa.String(64), nullable=False),
            sa.Column("session", sa.Date(), nullable=False),
            sa.Column("fit_id", sa.Integer(), sa.ForeignKey("research_shadow_fits.id"), nullable=False),
            sa.Column("frozen_at", sa.DateTime(timezone=True), nullable=False),
            sa.Column("picks", sa.JSON(), nullable=False),
            sa.Column("prediction_sha256", sa.String(64), nullable=False),
            sa.Column("scored_at", sa.DateTime(timezone=True)),
            sa.Column("summary", sa.JSON(), nullable=False),
            sa.UniqueConstraint("recipe_sha256", "session", name="uq_research_shadow_pick"),
        )


def downgrade() -> None:
    op.drop_table("research_shadow_picks")
    op.drop_table("research_shadow_fits")
