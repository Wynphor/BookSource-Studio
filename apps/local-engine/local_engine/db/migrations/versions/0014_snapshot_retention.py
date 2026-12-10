"""Add per-project snapshot retention and retryable file deletions."""

from alembic import op
import sqlalchemy as sa

revision = "0014_snapshot_retention"
down_revision = "0013_test_cases"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "snapshot_retention_policies",
        sa.Column("project_id", sa.String(36), sa.ForeignKey("projects.id", ondelete="CASCADE"), primary_key=True),
        sa.Column("retention_days", sa.Integer(), nullable=False),
    )
    op.create_table(
        "pending_snapshot_deletions",
        sa.Column("snapshot_id", sa.String(36), primary_key=True),
        sa.Column("project_id", sa.String(36), sa.ForeignKey("projects.id", ondelete="CASCADE"), nullable=False),
        sa.Column("rel_path", sa.String(256), nullable=False, unique=True),
        sa.Column("sha256", sa.String(64), nullable=False),
        sa.Column("byte_size", sa.Integer(), nullable=False),
    )
    op.create_index("ix_pending_snapshot_deletions_project", "pending_snapshot_deletions", ["project_id"])


def downgrade() -> None:
    op.drop_table("pending_snapshot_deletions")
    op.drop_table("snapshot_retention_policies")
