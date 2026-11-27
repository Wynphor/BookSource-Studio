"""Create or reconcile cloud_import_uploads table.

Revision ID: 0002_p4_cloud_import_uploads
Revises: 0001_p4_cloud_initial
Create Date: 2026-11-27
"""

from __future__ import annotations

from alembic import op
import sqlalchemy as sa

revision = "0002_p4_cloud_import_uploads"
down_revision = "0001_p4_cloud_initial"
branch_labels = None
depends_on = None

_TABLE_NAME = "cloud_import_uploads"
_OWNER_INDEX = "ix_cloud_import_uploads_owner"
_STORAGE_KEY_UNIQUE = "uq_cloud_import_uploads_storage_key"
_OWNER_FK = "fk_cloud_import_uploads_owner"
_REQUIRED_COLUMNS = {"id", "owner_id", "storage_key", "sha256", "byte_size", "created_at"}


def _reconcile_existing_table(bind: sa.Connection) -> None:
    """Verify existing cloud_import_uploads schema and ensure constraints/indexes non-destructively."""
    insp = sa.inspect(bind)
    columns = {col["name"] for col in insp.get_columns(_TABLE_NAME)}
    missing_cols = sorted(_REQUIRED_COLUMNS - columns)
    if missing_cols:
        raise RuntimeError(
            f"Existing '{_TABLE_NAME}' table has incompatible schema; missing columns: {missing_cols}"
        )

    pk = insp.get_pk_constraint(_TABLE_NAME) or {}
    if pk.get("constrained_columns") != ["id"]:
        raise RuntimeError(
            f"Existing '{_TABLE_NAME}' table has incompatible primary key: {pk.get('constrained_columns')}"
        )

    existing_indexes = insp.get_indexes(_TABLE_NAME)
    if not any(idx.get("name") == _OWNER_INDEX for idx in existing_indexes):
        op.create_index(_OWNER_INDEX, _TABLE_NAME, ["owner_id", "created_at"])

    unique_constraints = insp.get_unique_constraints(_TABLE_NAME)
    has_storage_unique = any(
        uq.get("column_names") == ["storage_key"] for uq in unique_constraints
    ) or any(
        idx.get("unique") and idx.get("column_names") == ["storage_key"] for idx in existing_indexes
    )
    if not has_storage_unique:
        op.create_unique_constraint(_STORAGE_KEY_UNIQUE, _TABLE_NAME, ["storage_key"])

    foreign_keys = insp.get_foreign_keys(_TABLE_NAME)
    has_owner_fk = any(
        fk.get("constrained_columns") == ["owner_id"]
        and fk.get("referred_table") == "cloud_users"
        and fk.get("referred_columns") == ["id"]
        for fk in foreign_keys
    )
    if not has_owner_fk:
        op.create_foreign_key(
            _OWNER_FK,
            _TABLE_NAME,
            "cloud_users",
            ["owner_id"],
            ["id"],
            ondelete="CASCADE",
        )


def upgrade() -> None:
    bind = op.get_bind()
    insp = sa.inspect(bind)
    if not insp.has_table(_TABLE_NAME):
        op.create_table(
            _TABLE_NAME,
            sa.Column("id", sa.String(length=36), primary_key=True),
            sa.Column(
                "owner_id",
                sa.String(length=36),
                sa.ForeignKey("cloud_users.id", ondelete="CASCADE", name=_OWNER_FK),
                nullable=False,
            ),
            sa.Column("storage_key", sa.String(length=512), nullable=False),
            sa.Column("sha256", sa.String(length=64), nullable=False),
            sa.Column("byte_size", sa.Integer(), nullable=False),
            sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
            sa.UniqueConstraint("storage_key", name=_STORAGE_KEY_UNIQUE),
        )
        op.create_index(_OWNER_INDEX, _TABLE_NAME, ["owner_id", "created_at"])
        return

    _reconcile_existing_table(bind)


def downgrade() -> None:
    bind = op.get_bind()
    insp = sa.inspect(bind)
    if not insp.has_table(_TABLE_NAME):
        return
    existing_indexes = insp.get_indexes(_TABLE_NAME)
    if any(idx.get("name") == _OWNER_INDEX for idx in existing_indexes):
        op.drop_index(_OWNER_INDEX, table_name=_TABLE_NAME)
    op.drop_table(_TABLE_NAME)
