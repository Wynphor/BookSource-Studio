"""Add cloud_storage_cleanup_tasks table for failed uncommitted object deletion retries."""

from alembic import op
import sqlalchemy as sa

revision = "0008_storage_cleanup_tasks"
down_revision = "0007_project_package_sync"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "cloud_storage_cleanup_tasks",
        sa.Column("storage_key", sa.String(length=512), primary_key=True),
        sa.Column("attempts", sa.Integer(), nullable=False, server_default=sa.text("1")),
        sa.Column("last_error", sa.Text(), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
    )
    op.create_index("ix_cloud_storage_cleanup_tasks_created", "cloud_storage_cleanup_tasks", ["created_at"])


def downgrade() -> None:
    op.drop_index("ix_cloud_storage_cleanup_tasks_created", table_name="cloud_storage_cleanup_tasks")
    op.drop_table("cloud_storage_cleanup_tasks")
