"""Add content pagination persistence tables."""

from __future__ import annotations

from alembic import op
import sqlalchemy as sa

revision = "0007_content_pagination"
down_revision = "0006_p4_community_origins"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "source_draft_content_pages",
        sa.Column(
            "source_id",
            sa.String(length=36),
            sa.ForeignKey("source_models.id", ondelete="CASCADE"),
            primary_key=True,
        ),
        sa.Column("content_pages_json", sa.Text(), nullable=False, server_default="[]"),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
    )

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
    )
    op.create_index(
        "ix_rule_set_content_pages_snapshot_id",
        "rule_set_content_pages",
        ["snapshot_id"],
    )
    op.execute(
        """
        CREATE TRIGGER IF NOT EXISTS trg_rule_set_content_pages_immutable
        BEFORE UPDATE ON rule_set_content_pages
        BEGIN
            SELECT RAISE(ABORT, 'rule_set_content_pages rows are immutable');
        END;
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
    op.execute("DROP TRIGGER IF EXISTS trg_rule_set_content_pages_immutable")
    op.drop_index("ix_rule_set_content_pages_snapshot_id", table_name="rule_set_content_pages")
    op.drop_table("rule_set_content_pages")
    op.drop_table("source_draft_content_pages")
