"""One row per overnight research cycle: the morning briefing and how the cycle went.

Written only by the overnight research cycle (research_lab.py).  Nothing that trades reads it.
"""
from alembic import op
import sqlalchemy as sa

revision = "0073_research_lab_reports"
down_revision = "0072_growth_read_indexes"
branch_labels = None
depends_on = None


def upgrade() -> None:
    if "research_lab_reports" in sa.inspect(op.get_bind()).get_table_names():
        return
    op.create_table(
        "research_lab_reports",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("session", sa.Date(), nullable=False),
        sa.Column("started_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("finished_at", sa.DateTime(timezone=True)),
        sa.Column("status", sa.String(16), nullable=False),
        sa.Column("stage", sa.String(32), nullable=False),
        sa.Column("briefing", sa.JSON()),
        sa.Column("detail", sa.JSON(), nullable=False),
        sa.UniqueConstraint("session", name="uq_research_lab_report_session"),
    )


def downgrade() -> None:
    op.drop_table("research_lab_reports")
