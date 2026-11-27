"""Add snapshot encoding column and sha256 index via SQLite batch alter."""

from __future__ import annotations

from alembic import op
import sqlalchemy as sa

revision = "0002_add_snapshot_integrity"
down_revision = "0001_initial_p0"
branch_labels = None
depends_on = None


def upgrade() -> None:
    with op.batch_alter_table("page_snapshots") as batch_op:
        batch_op.add_column(
            sa.Column("encoding", sa.String(length=32), nullable=False, server_default="utf-8")
        )
        batch_op.create_index("ix_page_snapshots_sha256", ["sha256"])


def downgrade() -> None:
    with op.batch_alter_table("page_snapshots") as batch_op:
        batch_op.drop_index("ix_page_snapshots_sha256")
        batch_op.drop_column("encoding")
