"""Add sample_format to PostgreSQL page_snapshots for explicit HTML/JSON sample typing."""

from __future__ import annotations

from alembic import op
import sqlalchemy as sa

revision = "0006_cloud_snap_sample_format"
down_revision = "0005_cloud_snap_req_evidence"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "page_snapshots",
        sa.Column("sample_format", sa.String(length=16), nullable=True),
    )


def downgrade() -> None:
    op.drop_column("page_snapshots", "sample_format")
