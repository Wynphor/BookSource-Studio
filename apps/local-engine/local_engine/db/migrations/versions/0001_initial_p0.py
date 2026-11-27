"""Initial P0 SQLite schema: projects, websites, source_models, rule_sets, page_snapshots, rule_set_samples."""

from __future__ import annotations

from alembic import op
import sqlalchemy as sa

revision = "0001_initial_p0"
down_revision = None
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "projects",
        sa.Column("id", sa.String(length=36), primary_key=True),
        sa.Column("name", sa.String(length=120), nullable=False),
        sa.Column("kind", sa.String(length=32), nullable=False),
        sa.Column("revision", sa.Integer(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
    )

    op.create_table(
        "websites",
        sa.Column("id", sa.String(length=36), primary_key=True),
        sa.Column("project_id", sa.String(length=36), sa.ForeignKey("projects.id", ondelete="CASCADE"), nullable=False),
        sa.Column("base_url", sa.String(length=512), nullable=False),
        sa.Column("fetch_strategy", sa.String(length=32), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
    )
    op.create_index("ix_websites_project_id", "websites", ["project_id"])

    op.create_table(
        "source_models",
        sa.Column("id", sa.String(length=36), primary_key=True),
        sa.Column("project_id", sa.String(length=36), sa.ForeignKey("projects.id", ondelete="CASCADE"), nullable=False),
        sa.Column("website_id", sa.String(length=36), sa.ForeignKey("websites.id", ondelete="CASCADE"), nullable=False),
        sa.Column("current_version_id", sa.String(length=36), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
    )
    op.create_index("ix_source_models_project_id", "source_models", ["project_id"])

    op.create_table(
        "rule_sets",
        sa.Column("id", sa.String(length=36), primary_key=True),
        sa.Column("source_id", sa.String(length=36), sa.ForeignKey("source_models.id", ondelete="CASCADE"), nullable=False),
        sa.Column("version", sa.Integer(), nullable=False),
        sa.Column("schema_version", sa.Integer(), nullable=False),
        sa.Column("spec_json", sa.Text(), nullable=False),
        sa.Column("parent_version_id", sa.String(length=36), nullable=True),
        sa.Column("origin", sa.String(length=32), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.UniqueConstraint("source_id", "version", name="uq_rule_sets_source_version"),
    )
    op.create_index("ix_rule_sets_source_id", "rule_sets", ["source_id"])

    op.create_table(
        "page_snapshots",
        sa.Column("id", sa.String(length=36), primary_key=True),
        sa.Column("website_id", sa.String(length=36), sa.ForeignKey("websites.id", ondelete="CASCADE"), nullable=False),
        sa.Column("stage", sa.String(length=32), nullable=False),
        sa.Column("status", sa.String(length=32), nullable=False),
        sa.Column("rel_path", sa.String(length=256), nullable=False, unique=True),
        sa.Column("sha256", sa.String(length=64), nullable=False),
        sa.Column("byte_size", sa.Integer(), nullable=False),
        sa.Column("captured_at", sa.DateTime(timezone=True), nullable=False),
    )
    op.create_index("ix_page_snapshots_website_id", "page_snapshots", ["website_id"])

    op.create_table(
        "rule_set_samples",
        sa.Column("rule_set_id", sa.String(length=36), sa.ForeignKey("rule_sets.id", ondelete="CASCADE"), primary_key=True),
        sa.Column("stage", sa.String(length=32), primary_key=True),
        sa.Column("snapshot_id", sa.String(length=36), sa.ForeignKey("page_snapshots.id", ondelete="RESTRICT"), nullable=False),
    )


def downgrade() -> None:
    op.drop_table("rule_set_samples")
    op.drop_index("ix_page_snapshots_website_id", table_name="page_snapshots")
    op.drop_table("page_snapshots")
    op.drop_index("ix_rule_sets_source_id", table_name="rule_sets")
    op.drop_table("rule_sets")
    op.drop_index("ix_source_models_project_id", table_name="source_models")
    op.drop_table("source_models")
    op.drop_index("ix_websites_project_id", table_name="websites")
    op.drop_table("websites")
    op.drop_table("projects")
