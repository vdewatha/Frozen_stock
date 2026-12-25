"""Keep each trained model's scored predictions in the database.

The files next to a model live on the deployment's own disk, which a
publish replaces.  The comparison and attribution reports read these rows
so they still work after one.
"""
from alembic import op
import sqlalchemy as sa

revision = "0069_model_prediction_files"
down_revision = "0068_paper_short_automation"
branch_labels = None
depends_on = None


def upgrade():
    if "stock_model_prediction_files" in sa.inspect(op.get_bind()).get_table_names():
        return
    op.create_table(
        "stock_model_prediction_files",
        sa.Column("run_id", sa.String(64), sa.ForeignKey("stock_model_registry.run_id"), primary_key=True),
        sa.Column("name", sa.String(64), primary_key=True),
        sa.Column("sha256", sa.String(64), nullable=False),
        sa.Column("row_count", sa.Integer(), nullable=False),
        sa.Column("content_gzip", sa.LargeBinary(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
    )


def downgrade():
    op.drop_table("stock_model_prediction_files")
