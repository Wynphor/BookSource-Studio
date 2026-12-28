"""Add entry_book_url column to websites table for persisting book-URL entry across reloads."""

from __future__ import annotations

from alembic import op
import sqlalchemy as sa

revision = "0010_website_entry_book_url"
down_revision = "0009_book_url_chain_mode"
branch_labels = None
depends_on = None


def upgrade() -> None:
    with op.batch_alter_table("websites") as batch_op:
        batch_op.add_column(sa.Column("entry_book_url", sa.String(length=1024), nullable=True))


def downgrade() -> None:
    with op.batch_alter_table("websites") as batch_op:
        batch_op.drop_column("entry_book_url")
