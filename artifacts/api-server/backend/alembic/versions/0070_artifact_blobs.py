"""Keep the files a paper trial needs in the database.

A trial reloads its model, calibrator and dataset from the deployment's own
disk, which a publish replaces.  These rows let the directory be rebuilt,
each file checked against the digest the registry already records.
"""
from alembic import op
import sqlalchemy as sa

revision = "0070_artifact_blobs"
down_revision = "0069_model_prediction_files"
branch_labels = None
depends_on = None


def upgrade():
    if "stock_artifact_blobs" in sa.inspect(op.get_bind()).get_table_names():
        return
    op.create_table(
        "stock_artifact_blobs",
        sa.Column("sha256", sa.String(64), primary_key=True),
        sa.Column("byte_count", sa.BigInteger(), nullable=False),
        sa.Column("content_gzip", sa.LargeBinary(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
    )


def downgrade():
    op.drop_table("stock_artifact_blobs")
