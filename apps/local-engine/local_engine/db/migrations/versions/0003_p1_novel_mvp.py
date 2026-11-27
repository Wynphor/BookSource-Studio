"""P1 Novel MVP SQLite schema: snapshot metadata, drafts, test runs, exports, AI providers & candidates, immutable rule_sets trigger."""

from __future__ import annotations

from alembic import op
import sqlalchemy as sa

revision = "0003_p1_novel_mvp"
down_revision = "0002_add_snapshot_integrity"
branch_labels = None
depends_on = None


def upgrade() -> None:
    with op.batch_alter_table("page_snapshots") as batch_op:
        batch_op.add_column(
            sa.Column("page_url", sa.String(length=1024), nullable=False, server_default="")
        )
        batch_op.add_column(
            sa.Column("input_kind", sa.String(length=32), nullable=False, server_default="manual")
        )

    with op.batch_alter_table("source_models") as batch_op:
        batch_op.add_column(sa.Column("draft_spec_json", sa.Text(), nullable=True))
        batch_op.add_column(sa.Column("draft_samples_json", sa.Text(), nullable=True))
        batch_op.add_column(sa.Column("draft_updated_at", sa.DateTime(timezone=True), nullable=True))

    op.create_table(
        "test_runs",
        sa.Column("id", sa.String(length=36), primary_key=True),
        sa.Column("project_id", sa.String(length=36), sa.ForeignKey("projects.id", ondelete="CASCADE"), nullable=False),
        sa.Column("source_id", sa.String(length=36), sa.ForeignKey("source_models.id", ondelete="CASCADE"), nullable=False),
        sa.Column("rule_set_id", sa.String(length=36), sa.ForeignKey("rule_sets.id", ondelete="SET NULL"), nullable=True),
        sa.Column("keyword", sa.String(length=120), nullable=False),
        sa.Column("rendered_search_url", sa.String(length=1024), nullable=False),
        sa.Column("spec_sha256", sa.String(length=64), nullable=False),
        sa.Column("samples_fingerprint", sa.String(length=64), nullable=False),
        sa.Column("sample_refs_json", sa.Text(), nullable=False),
        sa.Column("assertions_json", sa.Text(), nullable=True),
        sa.Column("ok", sa.Boolean(), nullable=False),
        sa.Column("diagnostics_json", sa.Text(), nullable=False),
        sa.Column("duration_ms", sa.Integer(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
    )
    op.create_index("ix_test_runs_project_created", "test_runs", ["project_id", "created_at"])
    op.create_index("ix_test_runs_source_id", "test_runs", ["source_id"])
    op.create_index("ix_test_runs_rule_set_id", "test_runs", ["rule_set_id"])

    op.create_table(
        "test_results",
        sa.Column("id", sa.String(length=36), primary_key=True),
        sa.Column("test_run_id", sa.String(length=36), sa.ForeignKey("test_runs.id", ondelete="CASCADE"), nullable=False),
        sa.Column("stage", sa.String(length=32), nullable=False),
        sa.Column("ok", sa.Boolean(), nullable=False),
        sa.Column("match_count", sa.Integer(), nullable=False),
        sa.Column("missing_fields_json", sa.Text(), nullable=False),
        sa.Column("extracted_summary_json", sa.Text(), nullable=True),
        sa.Column("diagnostics_json", sa.Text(), nullable=False),
        sa.Column("sample_summary_json", sa.Text(), nullable=False),
        sa.Column("duration_ms", sa.Integer(), nullable=False),
    )
    op.create_index("ix_test_results_run_id", "test_results", ["test_run_id"])

    op.create_table(
        "exports",
        sa.Column("id", sa.String(length=36), primary_key=True),
        sa.Column("project_id", sa.String(length=36), sa.ForeignKey("projects.id", ondelete="CASCADE"), nullable=False),
        sa.Column("source_id", sa.String(length=36), sa.ForeignKey("source_models.id", ondelete="CASCADE"), nullable=False),
        sa.Column("rule_set_id", sa.String(length=36), sa.ForeignKey("rule_sets.id", ondelete="SET NULL"), nullable=True),
        sa.Column("adapter_id", sa.String(length=64), nullable=False),
        sa.Column("adapter_version", sa.String(length=32), nullable=False),
        sa.Column("target_version", sa.String(length=64), nullable=False),
        sa.Column("filename", sa.String(length=256), nullable=False),
        sa.Column("rel_path", sa.String(length=256), nullable=False),
        sa.Column("sha256", sa.String(length=64), nullable=False),
        sa.Column("warnings_json", sa.Text(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
    )
    op.create_index("ix_exports_project_created", "exports", ["project_id", "created_at"])
    op.create_index("ix_exports_rule_set_id", "exports", ["rule_set_id"])

    op.create_table(
        "ai_providers",
        sa.Column("id", sa.String(length=64), primary_key=True),
        sa.Column("name", sa.String(length=120), nullable=False),
        sa.Column("kind", sa.String(length=32), nullable=False),
        sa.Column("endpoint", sa.String(length=512), nullable=False),
        sa.Column("default_model", sa.String(length=120), nullable=False),
        sa.Column("credential_ref", sa.String(length=128), nullable=False),
        sa.Column("timeout_seconds", sa.Float(), nullable=False),
        sa.Column("enabled", sa.Boolean(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
    )

    op.create_table(
        "model_bindings",
        sa.Column("task", sa.String(length=64), primary_key=True),
        sa.Column("provider_id", sa.String(length=64), sa.ForeignKey("ai_providers.id", ondelete="CASCADE"), nullable=False),
        sa.Column("model", sa.String(length=120), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
    )

    op.create_table(
        "model_calls",
        sa.Column("id", sa.String(length=36), primary_key=True),
        sa.Column("project_id", sa.String(length=36), sa.ForeignKey("projects.id", ondelete="CASCADE"), nullable=False),
        sa.Column("provider_id", sa.String(length=64), nullable=False),
        sa.Column("task", sa.String(length=64), nullable=False),
        sa.Column("model", sa.String(length=120), nullable=False),
        sa.Column("stage", sa.String(length=32), nullable=False),
        sa.Column("status", sa.String(length=32), nullable=False),
        sa.Column("prompt_tokens", sa.Integer(), nullable=False),
        sa.Column("completion_tokens", sa.Integer(), nullable=False),
        sa.Column("total_tokens", sa.Integer(), nullable=False),
        sa.Column("latency_ms", sa.Integer(), nullable=False),
        sa.Column("error_code", sa.String(length=64), nullable=True),
        sa.Column("error_message", sa.Text(), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
    )
    op.create_index("ix_model_calls_project_created", "model_calls", ["project_id", "created_at"])

    op.create_table(
        "rule_candidates",
        sa.Column("id", sa.String(length=36), primary_key=True),
        sa.Column("project_id", sa.String(length=36), sa.ForeignKey("projects.id", ondelete="CASCADE"), nullable=False),
        sa.Column("source_id", sa.String(length=36), sa.ForeignKey("source_models.id", ondelete="CASCADE"), nullable=False),
        sa.Column("origin", sa.String(length=32), nullable=False),
        sa.Column("provider_id", sa.String(length=64), nullable=True),
        sa.Column("model", sa.String(length=120), nullable=True),
        sa.Column("stage", sa.String(length=32), nullable=False),
        sa.Column("status", sa.String(length=32), nullable=False),
        sa.Column("base_revision", sa.Integer(), nullable=False),
        sa.Column("candidate_spec_json", sa.Text(), nullable=False),
        sa.Column("diff_json", sa.Text(), nullable=False),
        sa.Column("rationale", sa.Text(), nullable=False),
        sa.Column("uncertainties_json", sa.Text(), nullable=False),
        sa.Column("diagnostics_json", sa.Text(), nullable=False),
        sa.Column("schema_valid", sa.Boolean(), nullable=False),
        sa.Column("sent_preview_json", sa.Text(), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("applied_at", sa.DateTime(timezone=True), nullable=True),
    )
    op.create_index("ix_rule_candidates_project_created", "rule_candidates", ["project_id", "created_at"])

    op.execute(
        "CREATE TRIGGER trg_rule_sets_immutable "
        "BEFORE UPDATE ON rule_sets "
        "BEGIN "
        "SELECT RAISE(ABORT, 'rule_sets rows are immutable'); "
        "END;"
    )


def downgrade() -> None:
    op.execute("DROP TRIGGER IF EXISTS trg_rule_sets_immutable")

    op.drop_index("ix_rule_candidates_project_created", table_name="rule_candidates")
    op.drop_table("rule_candidates")
    op.drop_index("ix_model_calls_project_created", table_name="model_calls")
    op.drop_table("model_calls")
    op.drop_table("model_bindings")
    op.drop_table("ai_providers")
    op.drop_index("ix_exports_rule_set_id", table_name="exports")
    op.drop_index("ix_exports_project_created", table_name="exports")
    op.drop_table("exports")
    op.drop_index("ix_test_results_run_id", table_name="test_results")
    op.drop_table("test_results")
    op.drop_index("ix_test_runs_rule_set_id", table_name="test_runs")
    op.drop_index("ix_test_runs_source_id", table_name="test_runs")
    op.drop_index("ix_test_runs_project_created", table_name="test_runs")
    op.drop_table("test_runs")

    with op.batch_alter_table("source_models") as batch_op:
        batch_op.drop_column("draft_updated_at")
        batch_op.drop_column("draft_samples_json")
        batch_op.drop_column("draft_spec_json")

    with op.batch_alter_table("page_snapshots") as batch_op:
        batch_op.drop_column("input_kind")
        batch_op.drop_column("page_url")
