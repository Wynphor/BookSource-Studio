"""P3 Model review, rule repair runs, and immutable version provenance audit."""

from __future__ import annotations

from alembic import op
import sqlalchemy as sa

revision = "0005_p3_repairs_and_version_audit"
down_revision = "0004_p2_jobs_and_events"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "repair_runs",
        sa.Column("id", sa.String(length=36), primary_key=True),
        sa.Column("project_id", sa.String(length=36), sa.ForeignKey("projects.id", ondelete="CASCADE"), nullable=False),
        sa.Column("source_id", sa.String(length=36), sa.ForeignKey("source_models.id", ondelete="CASCADE"), nullable=False),
        sa.Column("task", sa.String(length=32), nullable=False),
        sa.Column("trigger_kind", sa.String(length=32), nullable=False),
        sa.Column("source_test_run_id", sa.String(length=36), sa.ForeignKey("test_runs.id", ondelete="SET NULL"), nullable=True),
        sa.Column("source_review_id", sa.String(length=36), nullable=True),
        sa.Column("affected_stages_json", sa.Text(), nullable=False, server_default="[]"),
        sa.Column("status", sa.String(length=32), nullable=False),
        sa.Column("provider_id", sa.String(length=64), nullable=True),
        sa.Column("model", sa.String(length=120), nullable=True),
        sa.Column("model_call_id", sa.String(length=36), sa.ForeignKey("model_calls.id", ondelete="SET NULL"), nullable=True),
        sa.Column("base_revision", sa.Integer(), nullable=False),
        sa.Column("base_version_id", sa.String(length=36), nullable=True),
        sa.Column("base_spec_sha256", sa.String(length=64), nullable=False),
        sa.Column("bound_samples_fingerprint", sa.String(length=64), nullable=False),
        sa.Column("bound_samples_json", sa.Text(), nullable=False, server_default="{}"),
        sa.Column("target_adapters_json", sa.Text(), nullable=False, server_default="[]"),
        sa.Column("sent_preview_json", sa.Text(), nullable=True),
        sa.Column("failure_diagnostics_json", sa.Text(), nullable=False, server_default="[]"),
        sa.Column("review_summary", sa.Text(), nullable=False, server_default=""),
        sa.Column("review_findings_json", sa.Text(), nullable=False, server_default="[]"),
        sa.Column("suspected_fields_json", sa.Text(), nullable=False, server_default="[]"),
        sa.Column("patches_json", sa.Text(), nullable=False, server_default="[]"),
        sa.Column("candidate_spec_json", sa.Text(), nullable=True),
        sa.Column("diff_json", sa.Text(), nullable=False, server_default="[]"),
        sa.Column("rationale", sa.Text(), nullable=False, server_default=""),
        sa.Column("uncertainties_json", sa.Text(), nullable=False, server_default="[]"),
        sa.Column("validation_diagnostics_json", sa.Text(), nullable=False, server_default="[]"),
        sa.Column("adapter_checks_json", sa.Text(), nullable=False, server_default="[]"),
        sa.Column("patch_valid", sa.Boolean(), nullable=False, server_default=sa.text("0")),
        sa.Column("schema_valid", sa.Boolean(), nullable=False, server_default=sa.text("0")),
        sa.Column("adapter_valid", sa.Boolean(), nullable=False, server_default=sa.text("0")),
        sa.Column("retest_ok", sa.Boolean(), nullable=False, server_default=sa.text("0")),
        sa.Column("retest_report_json", sa.Text(), nullable=True),
        sa.Column("error_code", sa.String(length=64), nullable=True),
        sa.Column("error_message", sa.Text(), nullable=True),
        sa.Column("applied_version_id", sa.String(length=36), sa.ForeignKey("rule_sets.id", ondelete="SET NULL"), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("applied_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("discarded_at", sa.DateTime(timezone=True), nullable=True),
    )
    op.create_index("ix_repair_runs_project_created", "repair_runs", ["project_id", "created_at"])
    op.create_index("ix_repair_runs_source_id", "repair_runs", ["source_id"])
    op.create_index("ix_repair_runs_status", "repair_runs", ["status"])

    op.create_table(
        "rule_set_provenance",
        sa.Column("rule_set_id", sa.String(length=36), sa.ForeignKey("rule_sets.id", ondelete="CASCADE"), primary_key=True),
        sa.Column("source_repair_id", sa.String(length=36), sa.ForeignKey("repair_runs.id", ondelete="SET NULL"), nullable=True),
        sa.Column("restored_from_version_id", sa.String(length=36), sa.ForeignKey("rule_sets.id", ondelete="SET NULL"), nullable=True),
        sa.Column("change_summary", sa.Text(), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
    )
    op.execute(
        "CREATE TRIGGER trg_rule_set_provenance_immutable "
        "BEFORE UPDATE ON rule_set_provenance "
        "BEGIN "
        "SELECT RAISE(ABORT, 'rule_set_provenance rows are immutable'); "
        "END;"
    )


def downgrade() -> None:
    op.execute("DROP TRIGGER IF EXISTS trg_rule_set_provenance_immutable")
    op.drop_table("rule_set_provenance")
    op.drop_index("ix_repair_runs_status", table_name="repair_runs")
    op.drop_index("ix_repair_runs_source_id", table_name="repair_runs")
    op.drop_index("ix_repair_runs_project_created", table_name="repair_runs")
    op.drop_table("repair_runs")
