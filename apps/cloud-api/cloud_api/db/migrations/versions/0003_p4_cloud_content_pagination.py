"""Add PostgreSQL tables for paginated chapter snapshots and test run pagination."""

from __future__ import annotations

from alembic import op
import sqlalchemy as sa

revision = "0003_p4_cloud_content_pagination"
down_revision = "0002_p4_cloud_import_uploads"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "rule_set_content_pages",
        sa.Column(
            "rule_set_id",
            sa.String(length=36),
            sa.ForeignKey("rule_sets.id", ondelete="CASCADE"),
            primary_key=True,
        ),
        sa.Column("page_index", sa.Integer(), primary_key=True),
        sa.Column(
            "snapshot_id",
            sa.String(length=36),
            sa.ForeignKey("page_snapshots.id", ondelete="RESTRICT"),
            nullable=False,
        ),
        sa.Column("requested_url", sa.String(length=1024), nullable=True),
    )
    op.create_index(
        "ix_cloud_rule_set_content_pages_snapshot_id",
        "rule_set_content_pages",
        ["snapshot_id"],
    )
    op.execute(
        """
        CREATE TRIGGER trg_cloud_rule_set_content_pages_immutable
        BEFORE UPDATE ON rule_set_content_pages
        FOR EACH ROW
        EXECUTE FUNCTION fn_cloud_reject_immutable_update();
        """
    )

    op.create_table(
        "test_run_pagination",
        sa.Column(
            "test_run_id",
            sa.String(length=36),
            sa.ForeignKey("test_runs.id", ondelete="CASCADE"),
            primary_key=True,
        ),
        sa.Column("content_verification_scope", sa.String(length=32), nullable=True),
        sa.Column("content_page_refs_json", sa.Text(), nullable=True),
        sa.Column("content_pagination_json", sa.Text(), nullable=True),
    )


def downgrade() -> None:
    op.drop_table("test_run_pagination")
    op.execute("DROP TRIGGER IF EXISTS trg_cloud_rule_set_content_pages_immutable ON rule_set_content_pages")
    op.drop_index("ix_cloud_rule_set_content_pages_snapshot_id", table_name="rule_set_content_pages")
    op.drop_table("rule_set_content_pages")
