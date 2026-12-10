"""Add request_method, request_body_sha256, observed_redirects_json to PostgreSQL page_snapshots."""

from __future__ import annotations

from alembic import op
import sqlalchemy as sa

revision = "0005_cloud_snap_req_evidence"
down_revision = "0004_cloud_snap_requested_url"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "page_snapshots",
        sa.Column("request_method", sa.String(length=16), nullable=True),
    )
    op.add_column(
        "page_snapshots",
        sa.Column("request_body_sha256", sa.String(length=64), nullable=True),
    )
    op.add_column(
        "page_snapshots",
        sa.Column("observed_redirects_json", sa.Text(), nullable=True),
    )


def downgrade() -> None:
    op.drop_column("page_snapshots", "observed_redirects_json")
    op.drop_column("page_snapshots", "request_body_sha256")
    op.drop_column("page_snapshots", "request_method")
