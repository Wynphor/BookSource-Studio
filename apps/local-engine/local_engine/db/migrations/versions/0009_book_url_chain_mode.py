"""Add test_run_entries table for 3-stage book URL chain verification mode."""

from __future__ import annotations

from alembic import op
import sqlalchemy as sa

revision = "0009_book_url_chain_mode"
down_revision = "0008_content_page_aliases"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "test_run_entries",
        sa.Column(
            "test_run_id",
            sa.String(length=36),
            sa.ForeignKey("test_runs.id", ondelete="CASCADE"),
            primary_key=True,
        ),
        sa.Column("chain_mode", sa.String(length=32), nullable=False, server_default="full_chain"),
        sa.Column("entry_book_url", sa.String(length=1024), nullable=True),
        sa.Column("unverified_stages_json", sa.Text(), nullable=False, server_default="[]"),
    )


def downgrade() -> None:
    op.drop_table("test_run_entries")
