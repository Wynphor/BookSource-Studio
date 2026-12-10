"""Add snapshot_request_evidence table for bound HTTP request method, POST body digest, and sanitized redirect hops."""

from __future__ import annotations

from alembic import op
import sqlalchemy as sa

revision = "0011_snapshot_request_evidence"
down_revision = "0010_website_entry_book_url"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "snapshot_request_evidence",
        sa.Column(
            "snapshot_id",
            sa.String(length=36),
            sa.ForeignKey("page_snapshots.id", ondelete="CASCADE"),
            primary_key=True,
        ),
        sa.Column("request_method", sa.String(length=16), nullable=True),
        sa.Column("request_body_sha256", sa.String(length=64), nullable=True),
        sa.Column("observed_redirects_json", sa.Text(), nullable=True),
    )


def downgrade() -> None:
    op.drop_table("snapshot_request_evidence")
