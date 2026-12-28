"""Add project-scoped reusable chain tests and a historical case snapshot."""

from alembic import op
import sqlalchemy as sa

revision = "0013_test_cases"
down_revision = "0012_snapshot_sample_format"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "test_cases",
        sa.Column("id", sa.String(36), primary_key=True),
        sa.Column("project_id", sa.String(36), sa.ForeignKey("projects.id", ondelete="CASCADE"), nullable=False),
        sa.Column("name", sa.String(120), nullable=False),
        sa.Column("inputs_json", sa.Text(), nullable=False),
        sa.Column("revision", sa.Integer(), nullable=False, server_default="1"),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
    )
    op.create_index("ix_test_cases_project_updated", "test_cases", ["project_id", "updated_at"])
    op.add_column("test_run_entries", sa.Column("test_case_json", sa.Text(), nullable=True))


def downgrade() -> None:
    with op.batch_alter_table("test_run_entries") as batch_op:
        batch_op.drop_column("test_case_json")
    op.drop_table("test_cases")
