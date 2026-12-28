"""Persist package sync baselines and confirmation receipts."""

from alembic import op
import sqlalchemy as sa

revision = "0007_project_package_sync"
down_revision = "0006_cloud_snap_sample_format"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("projects", sa.Column("package_sync_baseline_json", sa.Text(), nullable=True))
    op.create_table(
        "project_package_sync_receipts",
        sa.Column("project_id", sa.String(36), sa.ForeignKey("projects.id", ondelete="CASCADE"), primary_key=True),
        sa.Column("confirmation_sha256", sa.String(64), primary_key=True),
        sa.Column("revision", sa.Integer(), nullable=False),
        sa.Column("appended_version_count", sa.Integer(), nullable=False),
        sa.Column("added_snapshot_count", sa.Integer(), nullable=False),
    )


def downgrade() -> None:
    op.drop_table("project_package_sync_receipts")
    op.drop_column("projects", "package_sync_baseline_json")
