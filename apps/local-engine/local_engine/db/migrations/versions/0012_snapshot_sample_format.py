"""Add sample_format column to page_snapshots for explicit HTML/JSON sample typing."""

from __future__ import annotations

from alembic import op
import sqlalchemy as sa

revision = "0012_snapshot_sample_format"
down_revision = "0011_snapshot_request_evidence"
branch_labels = None
depends_on = None


def upgrade() -> None:
    with op.batch_alter_table("page_snapshots") as batch_op:
        batch_op.add_column(sa.Column("sample_format", sa.String(length=16), nullable=True))


def downgrade() -> None:
    with op.batch_alter_table("page_snapshots") as batch_op:
        batch_op.drop_column("sample_format")
