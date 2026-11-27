"""P4 Static community project origin provenance table."""

from __future__ import annotations

from alembic import op
import sqlalchemy as sa

revision = "0006_p4_community_origins"
down_revision = "0005_p3_repairs_and_version_audit"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "project_community_origins",
        sa.Column(
            "project_id",
            sa.String(length=36),
            sa.ForeignKey("projects.id", ondelete="CASCADE"),
            primary_key=True,
        ),
        sa.Column("community_entry_id", sa.String(length=64), nullable=False),
        sa.Column("community_revision", sa.Integer(), nullable=False),
        sa.Column("community_spec_sha256", sa.String(length=64), nullable=False),
        sa.Column("community_name", sa.String(length=120), nullable=False),
        sa.Column("community_contributor", sa.String(length=80), nullable=False),
        sa.Column("community_license", sa.String(length=64), nullable=False),
        sa.Column("imported_spec_json", sa.Text(), nullable=False),
        sa.Column("imported_at", sa.DateTime(timezone=True), nullable=False),
    )
    op.create_index(
        "ix_project_community_origins_entry_id",
        "project_community_origins",
        ["community_entry_id", "community_revision"],
    )


def downgrade() -> None:
    op.drop_index("ix_project_community_origins_entry_id", table_name="project_community_origins")
    op.drop_table("project_community_origins")
