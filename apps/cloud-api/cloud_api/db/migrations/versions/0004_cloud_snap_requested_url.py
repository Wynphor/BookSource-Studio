"""Add nullable requested_url column to PostgreSQL page_snapshots for redirected stage replay."""

from __future__ import annotations

from alembic import op
import sqlalchemy as sa

revision = "0004_cloud_snap_requested_url"
down_revision = "0003_p4_cloud_content_pagination"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "page_snapshots",
        sa.Column("requested_url", sa.String(length=1024), nullable=True),
    )


def downgrade() -> None:
    op.drop_column("page_snapshots", "requested_url")
