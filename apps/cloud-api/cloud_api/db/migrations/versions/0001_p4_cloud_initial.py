"""Initial P4 Cloud PostgreSQL schema with tenant ownership, immutable rule triggers, and worker leases."""

from __future__ import annotations

from alembic import op
import sqlalchemy as sa

revision = "0001_p4_cloud_initial"
down_revision = None
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "cloud_users",
        sa.Column("id", sa.String(length=36), primary_key=True),
        sa.Column("username", sa.String(length=64), nullable=False, unique=True),
        sa.Column("display_name", sa.String(length=120), nullable=False),
        sa.Column("password_hash", sa.String(length=256), nullable=False),
        sa.Column("is_active", sa.Boolean(), nullable=False, server_default=sa.text("true")),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
    )

    op.create_table(
        "cloud_sessions",
        sa.Column("id", sa.String(length=36), primary_key=True),
        sa.Column("user_id", sa.String(length=36), sa.ForeignKey("cloud_users.id", ondelete="CASCADE"), nullable=False),
        sa.Column("token_hash", sa.String(length=64), nullable=False, unique=True),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("revoked_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
    )
    op.create_index("ix_cloud_sessions_user_id", "cloud_sessions", ["user_id"])
    op.create_index("ix_cloud_sessions_token_hash", "cloud_sessions", ["token_hash"])

    op.create_table(
        "projects",
        sa.Column("id", sa.String(length=36), primary_key=True),
        sa.Column("owner_id", sa.String(length=36), sa.ForeignKey("cloud_users.id", ondelete="CASCADE"), nullable=False),
        sa.Column("name", sa.String(length=120), nullable=False),
        sa.Column("kind", sa.String(length=32), nullable=False, server_default="novel"),
        sa.Column("revision", sa.Integer(), nullable=False, server_default="1"),
        sa.Column("import_fingerprint", sa.String(length=128), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.UniqueConstraint("owner_id", "import_fingerprint", name="uq_cloud_projects_owner_import_fp"),
    )
    op.create_index("ix_cloud_projects_owner_updated", "projects", ["owner_id", "updated_at"])

    op.create_table(
        "websites",
        sa.Column("id", sa.String(length=36), primary_key=True),
        sa.Column("owner_id", sa.String(length=36), sa.ForeignKey("cloud_users.id", ondelete="CASCADE"), nullable=False),
        sa.Column("project_id", sa.String(length=36), sa.ForeignKey("projects.id", ondelete="CASCADE"), nullable=False),
        sa.Column("base_url", sa.String(length=512), nullable=False),
        sa.Column("fetch_strategy", sa.String(length=32), nullable=False, server_default="http"),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
    )
    op.create_index("ix_cloud_websites_owner_id", "websites", ["owner_id"])
    op.create_index("ix_cloud_websites_project_id", "websites", ["project_id"])

    op.create_table(
        "source_models",
        sa.Column("id", sa.String(length=36), primary_key=True),
        sa.Column("owner_id", sa.String(length=36), sa.ForeignKey("cloud_users.id", ondelete="CASCADE"), nullable=False),
        sa.Column("project_id", sa.String(length=36), sa.ForeignKey("projects.id", ondelete="CASCADE"), nullable=False),
        sa.Column("website_id", sa.String(length=36), sa.ForeignKey("websites.id", ondelete="CASCADE"), nullable=False),
        sa.Column("current_version_id", sa.String(length=36), nullable=True),
        sa.Column("draft_spec_json", sa.Text(), nullable=True),
        sa.Column("draft_samples_json", sa.Text(), nullable=True),
        sa.Column("draft_updated_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
    )
    op.create_index("ix_cloud_source_models_owner_id", "source_models", ["owner_id"])
    op.create_index("ix_cloud_source_models_project_id", "source_models", ["project_id"])

    op.create_table(
        "rule_sets",
        sa.Column("id", sa.String(length=36), primary_key=True),
        sa.Column("owner_id", sa.String(length=36), sa.ForeignKey("cloud_users.id", ondelete="CASCADE"), nullable=False),
        sa.Column("source_id", sa.String(length=36), sa.ForeignKey("source_models.id", ondelete="CASCADE"), nullable=False),
        sa.Column("version", sa.Integer(), nullable=False),
        sa.Column("schema_version", sa.Integer(), nullable=False, server_default="1"),
        sa.Column("spec_json", sa.Text(), nullable=False),
        sa.Column("spec_sha256", sa.String(length=64), nullable=False),
        sa.Column("parent_version_id", sa.String(length=36), sa.ForeignKey("rule_sets.id", ondelete="SET NULL"), nullable=True),
        sa.Column("origin", sa.String(length=32), nullable=False, server_default="manual"),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.UniqueConstraint("source_id", "version", name="uq_cloud_rule_sets_source_version"),
    )
    op.create_index("ix_cloud_rule_sets_owner_id", "rule_sets", ["owner_id"])
    op.create_index("ix_cloud_rule_sets_source_id", "rule_sets", ["source_id"])

    op.create_foreign_key(
        "fk_cloud_source_current_version",
        "source_models",
        "rule_sets",
        ["current_version_id"],
        ["id"],
        ondelete="SET NULL",
    )

    op.create_table(
        "rule_set_provenance",
        sa.Column("rule_set_id", sa.String(length=36), sa.ForeignKey("rule_sets.id", ondelete="CASCADE"), primary_key=True),
        sa.Column("owner_id", sa.String(length=36), sa.ForeignKey("cloud_users.id", ondelete="CASCADE"), nullable=False),
        sa.Column("source_repair_id", sa.String(length=36), nullable=True),
        sa.Column("restored_from_version_id", sa.String(length=36), sa.ForeignKey("rule_sets.id", ondelete="SET NULL"), nullable=True),
        sa.Column("change_summary", sa.Text(), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
    )

    op.create_table(
        "project_community_origins",
        sa.Column("project_id", sa.String(length=36), sa.ForeignKey("projects.id", ondelete="CASCADE"), primary_key=True),
        sa.Column("owner_id", sa.String(length=36), sa.ForeignKey("cloud_users.id", ondelete="CASCADE"), nullable=False),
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
        "ix_cloud_proj_comm_origins_entry",
        "project_community_origins",
        ["community_entry_id", "community_revision"],
    )

    op.create_table(
        "page_snapshots",
        sa.Column("id", sa.String(length=36), primary_key=True),
        sa.Column("owner_id", sa.String(length=36), sa.ForeignKey("cloud_users.id", ondelete="CASCADE"), nullable=False),
        sa.Column("project_id", sa.String(length=36), sa.ForeignKey("projects.id", ondelete="CASCADE"), nullable=False),
        sa.Column("website_id", sa.String(length=36), sa.ForeignKey("websites.id", ondelete="CASCADE"), nullable=False),
        sa.Column("stage", sa.String(length=32), nullable=False),
        sa.Column("status", sa.String(length=32), nullable=False, server_default="captured"),
        sa.Column("storage_key", sa.String(length=512), nullable=False, unique=True),
        sa.Column("sha256", sa.String(length=64), nullable=False),
        sa.Column("byte_size", sa.Integer(), nullable=False),
        sa.Column("encoding", sa.String(length=32), nullable=False, server_default="utf-8"),
        sa.Column("page_url", sa.String(length=1024), nullable=False, server_default=""),
        sa.Column("input_kind", sa.String(length=32), nullable=False, server_default="fixture"),
        sa.Column("captured_at", sa.DateTime(timezone=True), nullable=False),
    )
    op.create_index("ix_cloud_page_snapshots_owner_proj", "page_snapshots", ["owner_id", "project_id"])
    op.create_index("ix_cloud_page_snapshots_website_id", "page_snapshots", ["website_id"])
    op.create_index("ix_cloud_page_snapshots_sha256", "page_snapshots", ["sha256"])

    op.create_table(
        "rule_set_samples",
        sa.Column("rule_set_id", sa.String(length=36), sa.ForeignKey("rule_sets.id", ondelete="CASCADE"), primary_key=True),
        sa.Column("stage", sa.String(length=32), primary_key=True),
        sa.Column("snapshot_id", sa.String(length=36), sa.ForeignKey("page_snapshots.id", ondelete="RESTRICT"), nullable=False),
    )

    op.create_table(
        "jobs",
        sa.Column("id", sa.String(length=36), primary_key=True),
        sa.Column("owner_id", sa.String(length=36), sa.ForeignKey("cloud_users.id", ondelete="CASCADE"), nullable=False),
        sa.Column("project_id", sa.String(length=36), sa.ForeignKey("projects.id", ondelete="CASCADE"), nullable=False),
        sa.Column("operation", sa.String(length=32), nullable=False),
        sa.Column("status", sa.String(length=32), nullable=False, server_default="QUEUED"),
        sa.Column("idempotency_key", sa.String(length=128), nullable=True),
        sa.Column("request_fingerprint", sa.String(length=64), nullable=False),
        sa.Column("payload_json", sa.Text(), nullable=False, server_default="{}"),
        sa.Column("stage", sa.String(length=32), nullable=True),
        sa.Column("progress", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("message", sa.Text(), nullable=False, server_default=""),
        sa.Column("result_json", sa.Text(), nullable=True),
        sa.Column("error_code", sa.String(length=64), nullable=True),
        sa.Column("error_message", sa.Text(), nullable=True),
        sa.Column("cancel_requested", sa.Boolean(), nullable=False, server_default=sa.text("false")),
        sa.Column("worker_id", sa.String(length=128), nullable=True),
        sa.Column("attempt_count", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("max_attempts", sa.Integer(), nullable=False, server_default="3"),
        sa.Column("lease_expires_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("heartbeat_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("started_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("finished_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.UniqueConstraint("project_id", "operation", "idempotency_key", name="uq_cloud_jobs_project_op_idempotency"),
    )
    op.create_index("ix_cloud_jobs_owner_created", "jobs", ["owner_id", "created_at"])
    op.create_index("ix_cloud_jobs_status_lease", "jobs", ["status", "lease_expires_at"])

    op.create_table(
        "job_events",
        sa.Column("id", sa.String(length=36), primary_key=True),
        sa.Column("job_id", sa.String(length=36), sa.ForeignKey("jobs.id", ondelete="CASCADE"), nullable=False),
        sa.Column("seq", sa.Integer(), nullable=False),
        sa.Column("event_type", sa.String(length=32), nullable=False),
        sa.Column("status", sa.String(length=32), nullable=False),
        sa.Column("progress", sa.Integer(), nullable=False),
        sa.Column("message", sa.Text(), nullable=False, server_default=""),
        sa.Column("data_json", sa.Text(), nullable=False, server_default="{}"),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.UniqueConstraint("job_id", "seq", name="uq_cloud_job_events_job_seq"),
    )
    op.create_index("ix_cloud_job_events_job_seq", "job_events", ["job_id", "seq"])

    op.create_table(
        "test_runs",
        sa.Column("id", sa.String(length=36), primary_key=True),
        sa.Column("owner_id", sa.String(length=36), sa.ForeignKey("cloud_users.id", ondelete="CASCADE"), nullable=False),
        sa.Column("project_id", sa.String(length=36), sa.ForeignKey("projects.id", ondelete="CASCADE"), nullable=False),
        sa.Column("source_id", sa.String(length=36), sa.ForeignKey("source_models.id", ondelete="CASCADE"), nullable=False),
        sa.Column("rule_set_id", sa.String(length=36), sa.ForeignKey("rule_sets.id", ondelete="SET NULL"), nullable=True),
        sa.Column("job_id", sa.String(length=36), sa.ForeignKey("jobs.id", ondelete="SET NULL"), nullable=True, unique=True),
        sa.Column("keyword", sa.String(length=120), nullable=False),
        sa.Column("rendered_search_url", sa.String(length=1024), nullable=False),
        sa.Column("spec_sha256", sa.String(length=64), nullable=False),
        sa.Column("samples_fingerprint", sa.String(length=64), nullable=False),
        sa.Column("sample_refs_json", sa.Text(), nullable=False),
        sa.Column("assertions_json", sa.Text(), nullable=True),
        sa.Column("ok", sa.Boolean(), nullable=False, server_default=sa.text("false")),
        sa.Column("diagnostics_json", sa.Text(), nullable=False, server_default="[]"),
        sa.Column("duration_ms", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
    )
    op.create_index("ix_cloud_test_runs_owner_proj", "test_runs", ["owner_id", "project_id"])
    op.create_index("ix_cloud_test_runs_rule_set_id", "test_runs", ["rule_set_id"])

    op.create_table(
        "test_results",
        sa.Column("id", sa.String(length=36), primary_key=True),
        sa.Column("test_run_id", sa.String(length=36), sa.ForeignKey("test_runs.id", ondelete="CASCADE"), nullable=False),
        sa.Column("stage", sa.String(length=32), nullable=False),
        sa.Column("ok", sa.Boolean(), nullable=False, server_default=sa.text("false")),
        sa.Column("match_count", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("missing_fields_json", sa.Text(), nullable=False, server_default="[]"),
        sa.Column("extracted_summary_json", sa.Text(), nullable=True),
        sa.Column("diagnostics_json", sa.Text(), nullable=False, server_default="[]"),
        sa.Column("sample_summary_json", sa.Text(), nullable=False, server_default="{}"),
        sa.Column("duration_ms", sa.Integer(), nullable=False, server_default="0"),
        sa.UniqueConstraint("test_run_id", "stage", name="uq_cloud_test_results_run_stage"),
    )
    op.create_index("ix_cloud_test_results_run_id", "test_results", ["test_run_id"])

    op.create_table(
        "exports",
        sa.Column("id", sa.String(length=36), primary_key=True),
        sa.Column("owner_id", sa.String(length=36), sa.ForeignKey("cloud_users.id", ondelete="CASCADE"), nullable=False),
        sa.Column("project_id", sa.String(length=36), sa.ForeignKey("projects.id", ondelete="CASCADE"), nullable=False),
        sa.Column("source_id", sa.String(length=36), sa.ForeignKey("source_models.id", ondelete="CASCADE"), nullable=False),
        sa.Column("rule_set_id", sa.String(length=36), sa.ForeignKey("rule_sets.id", ondelete="SET NULL"), nullable=True),
        sa.Column("adapter_id", sa.String(length=64), nullable=False),
        sa.Column("adapter_version", sa.String(length=32), nullable=False),
        sa.Column("target_version", sa.String(length=64), nullable=False),
        sa.Column("filename", sa.String(length=256), nullable=False),
        sa.Column("storage_key", sa.String(length=512), nullable=False, unique=True),
        sa.Column("sha256", sa.String(length=64), nullable=False),
        sa.Column("byte_size", sa.Integer(), nullable=False),
        sa.Column("warnings_json", sa.Text(), nullable=False, server_default="[]"),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
    )
    op.create_index("ix_cloud_exports_owner_proj", "exports", ["owner_id", "project_id"])
    op.create_index("ix_cloud_exports_rule_set_id", "exports", ["rule_set_id"])


    op.execute(
        """
        CREATE OR REPLACE FUNCTION fn_cloud_reject_immutable_update()
        RETURNS TRIGGER AS $$
        BEGIN
            RAISE EXCEPTION 'immutable % rows cannot be updated', TG_TABLE_NAME
                USING ERRCODE = 'check_violation';
            RETURN NULL;
        END;
        $$ LANGUAGE plpgsql;
        """
    )
    op.execute(
        """
        CREATE TRIGGER trg_cloud_rule_sets_immutable
        BEFORE UPDATE ON rule_sets
        FOR EACH ROW
        EXECUTE FUNCTION fn_cloud_reject_immutable_update();
        """
    )
    op.execute(
        """
        CREATE TRIGGER trg_cloud_rule_set_provenance_immutable
        BEFORE UPDATE ON rule_set_provenance
        FOR EACH ROW
        EXECUTE FUNCTION fn_cloud_reject_immutable_update();
        """
    )


def downgrade() -> None:
    op.execute("DROP TRIGGER IF EXISTS trg_cloud_rule_set_provenance_immutable ON rule_set_provenance")
    op.execute("DROP TRIGGER IF EXISTS trg_cloud_rule_sets_immutable ON rule_sets")
    op.execute("DROP FUNCTION IF EXISTS fn_cloud_reject_immutable_update()")

    op.drop_index("ix_cloud_exports_rule_set_id", table_name="exports")
    op.drop_index("ix_cloud_exports_owner_proj", table_name="exports")
    op.drop_table("exports")

    op.drop_index("ix_cloud_test_results_run_id", table_name="test_results")
    op.drop_table("test_results")

    op.drop_index("ix_cloud_test_runs_rule_set_id", table_name="test_runs")
    op.drop_index("ix_cloud_test_runs_owner_proj", table_name="test_runs")
    op.drop_table("test_runs")

    op.drop_index("ix_cloud_job_events_job_seq", table_name="job_events")
    op.drop_table("job_events")

    op.drop_index("ix_cloud_jobs_status_lease", table_name="jobs")
    op.drop_index("ix_cloud_jobs_owner_created", table_name="jobs")
    op.drop_table("jobs")

    op.drop_table("rule_set_samples")

    op.drop_index("ix_cloud_page_snapshots_sha256", table_name="page_snapshots")
    op.drop_index("ix_cloud_page_snapshots_website_id", table_name="page_snapshots")
    op.drop_index("ix_cloud_page_snapshots_owner_proj", table_name="page_snapshots")
    op.drop_table("page_snapshots")

    op.drop_index("ix_cloud_proj_comm_origins_entry", table_name="project_community_origins")
    op.drop_table("project_community_origins")

    op.drop_table("rule_set_provenance")

    op.drop_constraint("fk_cloud_source_current_version", "source_models", type_="foreignkey")
    op.drop_index("ix_cloud_rule_sets_source_id", table_name="rule_sets")
    op.drop_index("ix_cloud_rule_sets_owner_id", table_name="rule_sets")
    op.drop_table("rule_sets")

    op.drop_index("ix_cloud_source_models_project_id", table_name="source_models")
    op.drop_index("ix_cloud_source_models_owner_id", table_name="source_models")
    op.drop_table("source_models")

    op.drop_index("ix_cloud_websites_project_id", table_name="websites")
    op.drop_index("ix_cloud_websites_owner_id", table_name="websites")
    op.drop_table("websites")

    op.drop_index("ix_cloud_projects_owner_updated", table_name="projects")
    op.drop_table("projects")

    op.drop_index("ix_cloud_sessions_token_hash", table_name="cloud_sessions")
    op.drop_index("ix_cloud_sessions_user_id", table_name="cloud_sessions")
    op.drop_table("cloud_sessions")

    op.drop_table("cloud_users")
