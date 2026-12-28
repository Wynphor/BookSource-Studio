"""Add multi-page TOC pagination persistence tables."""

from __future__ import annotations

from alembic import op
import sqlalchemy as sa

revision = "0015_toc_pagination"
down_revision = "0014_snapshot_retention"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "source_draft_toc_pages",
        sa.Column(
            "source_id",
            sa.String(length=36),
            sa.ForeignKey("source_models.id", ondelete="CASCADE"),
            primary_key=True,
        ),
        sa.Column("toc_pages_json", sa.Text(), nullable=False, server_default="[]"),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
    )

    op.create_table(
        "rule_set_toc_pages",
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
        "ix_rule_set_toc_pages_snapshot_id",
        "rule_set_toc_pages",
        ["snapshot_id"],
    )
    op.execute(
        """
        CREATE TRIGGER IF NOT EXISTS trg_rule_set_toc_pages_immutable
        BEFORE UPDATE ON rule_set_toc_pages
        BEGIN
            SELECT RAISE(ABORT, 'rule_set_toc_pages rows are immutable');
        END;
        """
    )

    op.create_table(
        "test_run_toc_pagination",
        sa.Column(
            "test_run_id",
            sa.String(length=36),
            sa.ForeignKey("test_runs.id", ondelete="CASCADE"),
            primary_key=True,
        ),
        sa.Column("toc_verification_scope", sa.String(length=32), nullable=True),
        sa.Column("toc_page_refs_json", sa.Text(), nullable=True),
        sa.Column("toc_pagination_json", sa.Text(), nullable=True),
    )


def downgrade() -> None:
    op.drop_table("test_run_toc_pagination")
    op.execute("DROP TRIGGER IF EXISTS trg_rule_set_toc_pages_immutable")
    op.drop_index("ix_rule_set_toc_pages_snapshot_id", table_name="rule_set_toc_pages")
    op.drop_table("rule_set_toc_pages")
    op.drop_table("source_draft_toc_pages")
