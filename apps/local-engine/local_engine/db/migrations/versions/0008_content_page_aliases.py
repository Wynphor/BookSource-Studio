"""Add content_page_aliases table for redirected continuation URL replay."""

from __future__ import annotations

from alembic import op
import sqlalchemy as sa

revision = "0008_content_page_aliases"
down_revision = "0007_content_pagination"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "content_page_aliases",
        sa.Column(
            "snapshot_id",
            sa.String(length=36),
            sa.ForeignKey("page_snapshots.id", ondelete="CASCADE"),
            primary_key=True,
        ),
        sa.Column("requested_url", sa.String(length=1024), nullable=False),
    )


def downgrade() -> None:
    op.drop_table("content_page_aliases")
