"""PostgreSQL SQLAlchemy 2.0 ORM models for BookSource Studio P4 Cloud workflow."""

from __future__ import annotations

from datetime import datetime, timezone

from sqlalchemy import Boolean, DateTime, ForeignKey, Index, Integer, String, Text, UniqueConstraint
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column, relationship


def utc_now() -> datetime:
    return datetime.now(timezone.utc)


class CloudBase(DeclarativeBase):
    pass


class CloudUser(CloudBase):
    __tablename__ = "cloud_users"

    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    username: Mapped[str] = mapped_column(String(64), nullable=False, unique=True)
    display_name: Mapped[str] = mapped_column(String(120), nullable=False)
    password_hash: Mapped[str] = mapped_column(String(256), nullable=False)
    is_active: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=utc_now)


class CloudSession(CloudBase):
    __tablename__ = "cloud_sessions"
    __table_args__ = (
        Index("ix_cloud_sessions_user_id", "user_id"),
        Index("ix_cloud_sessions_token_hash", "token_hash"),
    )

    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    user_id: Mapped[str] = mapped_column(
        String(36), ForeignKey("cloud_users.id", ondelete="CASCADE"), nullable=False
    )
    token_hash: Mapped[str] = mapped_column(String(64), nullable=False, unique=True)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    revoked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=utc_now)


class CloudProject(CloudBase):
    __tablename__ = "projects"
    __table_args__ = (
        UniqueConstraint("owner_id", "import_fingerprint", name="uq_cloud_projects_owner_import_fp"),
        Index("ix_cloud_projects_owner_updated", "owner_id", "updated_at"),
    )

    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    owner_id: Mapped[str] = mapped_column(
        String(36), ForeignKey("cloud_users.id", ondelete="CASCADE"), nullable=False
    )
    name: Mapped[str] = mapped_column(String(120), nullable=False)
    kind: Mapped[str] = mapped_column(String(32), nullable=False, default="novel")
    revision: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    import_fingerprint: Mapped[str | None] = mapped_column(String(128), nullable=True)
    package_sync_baseline_json: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=utc_now)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=utc_now)

    websites: Mapped[list[CloudWebsite]] = relationship(back_populates="project", cascade="all, delete-orphan")
    sources: Mapped[list[CloudSourceModel]] = relationship(back_populates="project", cascade="all, delete-orphan")


class CloudPackageSyncReceipt(CloudBase):
    __tablename__ = "project_package_sync_receipts"

    project_id: Mapped[str] = mapped_column(String(36), ForeignKey("projects.id", ondelete="CASCADE"), primary_key=True)
    confirmation_sha256: Mapped[str] = mapped_column(String(64), primary_key=True)
    revision: Mapped[int] = mapped_column(Integer, nullable=False)
    appended_version_count: Mapped[int] = mapped_column(Integer, nullable=False)
    added_snapshot_count: Mapped[int] = mapped_column(Integer, nullable=False)


class CloudWebsite(CloudBase):
    __tablename__ = "websites"
    __table_args__ = (
        Index("ix_cloud_websites_owner_id", "owner_id"),
        Index("ix_cloud_websites_project_id", "project_id"),
    )

    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    owner_id: Mapped[str] = mapped_column(
        String(36), ForeignKey("cloud_users.id", ondelete="CASCADE"), nullable=False
    )
    project_id: Mapped[str] = mapped_column(
        String(36), ForeignKey("projects.id", ondelete="CASCADE"), nullable=False
    )
    base_url: Mapped[str] = mapped_column(String(512), nullable=False)
    fetch_strategy: Mapped[str] = mapped_column(String(32), nullable=False, default="http")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=utc_now)

    project: Mapped[CloudProject] = relationship(back_populates="websites")
    snapshots: Mapped[list[CloudPageSnapshot]] = relationship(back_populates="website", cascade="all, delete-orphan")
    sources: Mapped[list[CloudSourceModel]] = relationship(back_populates="website", cascade="all, delete-orphan")


class CloudSourceModel(CloudBase):
    __tablename__ = "source_models"
    __table_args__ = (
        Index("ix_cloud_source_models_owner_id", "owner_id"),
        Index("ix_cloud_source_models_project_id", "project_id"),
    )

    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    owner_id: Mapped[str] = mapped_column(
        String(36), ForeignKey("cloud_users.id", ondelete="CASCADE"), nullable=False
    )
    project_id: Mapped[str] = mapped_column(
        String(36), ForeignKey("projects.id", ondelete="CASCADE"), nullable=False
    )
    website_id: Mapped[str] = mapped_column(
        String(36), ForeignKey("websites.id", ondelete="CASCADE"), nullable=False
    )
    current_version_id: Mapped[str | None] = mapped_column(
        String(36),
        ForeignKey("rule_sets.id", ondelete="SET NULL", use_alter=True, name="fk_cloud_source_current_version"),
        nullable=True,
    )
    draft_spec_json: Mapped[str | None] = mapped_column(Text, nullable=True)
    draft_samples_json: Mapped[str | None] = mapped_column(Text, nullable=True)
    draft_updated_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=utc_now)

    project: Mapped[CloudProject] = relationship(back_populates="sources")
    website: Mapped[CloudWebsite] = relationship(back_populates="sources")
    rule_sets: Mapped[list[CloudRuleSet]] = relationship(
        back_populates="source",
        cascade="all, delete-orphan",
        foreign_keys="CloudRuleSet.source_id",
    )


class CloudRuleSet(CloudBase):
    __tablename__ = "rule_sets"
    __table_args__ = (
        UniqueConstraint("source_id", "version", name="uq_cloud_rule_sets_source_version"),
        Index("ix_cloud_rule_sets_owner_id", "owner_id"),
        Index("ix_cloud_rule_sets_source_id", "source_id"),
    )

    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    owner_id: Mapped[str] = mapped_column(
        String(36), ForeignKey("cloud_users.id", ondelete="CASCADE"), nullable=False
    )
    source_id: Mapped[str] = mapped_column(
        String(36), ForeignKey("source_models.id", ondelete="CASCADE"), nullable=False
    )
    version: Mapped[int] = mapped_column(Integer, nullable=False)
    schema_version: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    spec_json: Mapped[str] = mapped_column(Text, nullable=False)
    spec_sha256: Mapped[str] = mapped_column(String(64), nullable=False)
    parent_version_id: Mapped[str | None] = mapped_column(
        String(36), ForeignKey("rule_sets.id", ondelete="SET NULL"), nullable=True
    )
    origin: Mapped[str] = mapped_column(String(32), nullable=False, default="manual")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=utc_now)

    source: Mapped[CloudSourceModel] = relationship(back_populates="rule_sets", foreign_keys=[source_id])
    samples: Mapped[list[CloudRuleSetSample]] = relationship(back_populates="rule_set", cascade="all, delete-orphan")


class CloudRuleSetProvenance(CloudBase):
    __tablename__ = "rule_set_provenance"

    rule_set_id: Mapped[str] = mapped_column(
        String(36), ForeignKey("rule_sets.id", ondelete="CASCADE"), primary_key=True
    )
    owner_id: Mapped[str] = mapped_column(
        String(36), ForeignKey("cloud_users.id", ondelete="CASCADE"), nullable=False
    )
    source_repair_id: Mapped[str | None] = mapped_column(String(36), nullable=True)
    restored_from_version_id: Mapped[str | None] = mapped_column(
        String(36), ForeignKey("rule_sets.id", ondelete="SET NULL"), nullable=True
    )
    change_summary: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=utc_now)


class CloudProjectCommunityOrigin(CloudBase):
    __tablename__ = "project_community_origins"
    __table_args__ = (
        Index("ix_cloud_proj_comm_origins_entry", "community_entry_id", "community_revision"),
    )

    project_id: Mapped[str] = mapped_column(
        String(36), ForeignKey("projects.id", ondelete="CASCADE"), primary_key=True
    )
    owner_id: Mapped[str] = mapped_column(
        String(36), ForeignKey("cloud_users.id", ondelete="CASCADE"), nullable=False
    )
    community_entry_id: Mapped[str] = mapped_column(String(64), nullable=False)
    community_revision: Mapped[int] = mapped_column(Integer, nullable=False)
    community_spec_sha256: Mapped[str] = mapped_column(String(64), nullable=False)
    community_name: Mapped[str] = mapped_column(String(120), nullable=False)
    community_contributor: Mapped[str] = mapped_column(String(80), nullable=False)
    community_license: Mapped[str] = mapped_column(String(64), nullable=False)
    imported_spec_json: Mapped[str] = mapped_column(Text, nullable=False)
    imported_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=utc_now)


class CloudPageSnapshot(CloudBase):
    __tablename__ = "page_snapshots"
    __table_args__ = (
        Index("ix_cloud_page_snapshots_owner_proj", "owner_id", "project_id"),
        Index("ix_cloud_page_snapshots_website_id", "website_id"),
        Index("ix_cloud_page_snapshots_sha256", "sha256"),
    )

    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    owner_id: Mapped[str] = mapped_column(
        String(36), ForeignKey("cloud_users.id", ondelete="CASCADE"), nullable=False
    )
    project_id: Mapped[str] = mapped_column(
        String(36), ForeignKey("projects.id", ondelete="CASCADE"), nullable=False
    )
    website_id: Mapped[str] = mapped_column(
        String(36), ForeignKey("websites.id", ondelete="CASCADE"), nullable=False
    )
    stage: Mapped[str] = mapped_column(String(32), nullable=False)
    status: Mapped[str] = mapped_column(String(32), nullable=False, default="captured")
    storage_key: Mapped[str] = mapped_column(String(512), nullable=False, unique=True)
    sha256: Mapped[str] = mapped_column(String(64), nullable=False)
    byte_size: Mapped[int] = mapped_column(Integer, nullable=False)
    encoding: Mapped[str] = mapped_column(String(32), nullable=False, default="utf-8")
    sample_format: Mapped[str | None] = mapped_column(String(16), nullable=True)
    page_url: Mapped[str] = mapped_column(String(1024), nullable=False, default="")
    requested_url: Mapped[str | None] = mapped_column(String(1024), nullable=True)
    request_method: Mapped[str | None] = mapped_column(String(16), nullable=True)
    request_body_sha256: Mapped[str | None] = mapped_column(String(64), nullable=True)
    observed_redirects_json: Mapped[str | None] = mapped_column(Text, nullable=True)
    input_kind: Mapped[str] = mapped_column(String(32), nullable=False, default="fixture")
    captured_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=utc_now)

    website: Mapped[CloudWebsite] = relationship(back_populates="snapshots")
    rule_set_links: Mapped[list[CloudRuleSetSample]] = relationship(back_populates="snapshot")


class CloudRuleSetSample(CloudBase):
    __tablename__ = "rule_set_samples"

    rule_set_id: Mapped[str] = mapped_column(
        String(36), ForeignKey("rule_sets.id", ondelete="CASCADE"), primary_key=True
    )
    stage: Mapped[str] = mapped_column(String(32), primary_key=True)
    snapshot_id: Mapped[str] = mapped_column(
        String(36), ForeignKey("page_snapshots.id", ondelete="RESTRICT"), nullable=False
    )

    rule_set: Mapped[CloudRuleSet] = relationship(back_populates="samples")
    snapshot: Mapped[CloudPageSnapshot] = relationship(back_populates="rule_set_links")


class CloudRuleSetContentPage(CloudBase):
    __tablename__ = "rule_set_content_pages"
    __table_args__ = (Index("ix_cloud_rule_set_content_pages_snapshot_id", "snapshot_id"),)

    rule_set_id: Mapped[str] = mapped_column(
        String(36), ForeignKey("rule_sets.id", ondelete="CASCADE"), primary_key=True
    )
    page_index: Mapped[int] = mapped_column(Integer, primary_key=True)
    snapshot_id: Mapped[str] = mapped_column(
        String(36), ForeignKey("page_snapshots.id", ondelete="RESTRICT"), nullable=False
    )
    requested_url: Mapped[str | None] = mapped_column(String(1024), nullable=True)

    snapshot: Mapped[CloudPageSnapshot] = relationship()


class CloudTestRunPagination(CloudBase):
    __tablename__ = "test_run_pagination"

    test_run_id: Mapped[str] = mapped_column(
        String(36), ForeignKey("test_runs.id", ondelete="CASCADE"), primary_key=True
    )
    content_verification_scope: Mapped[str | None] = mapped_column(String(32), nullable=True)
    content_page_refs_json: Mapped[str | None] = mapped_column(Text, nullable=True)
    content_pagination_json: Mapped[str | None] = mapped_column(Text, nullable=True)


class CloudJob(CloudBase):
    __tablename__ = "jobs"
    __table_args__ = (
        UniqueConstraint("project_id", "operation", "idempotency_key", name="uq_cloud_jobs_project_op_idempotency"),
        Index("ix_cloud_jobs_owner_created", "owner_id", "created_at"),
        Index("ix_cloud_jobs_status_lease", "status", "lease_expires_at"),
    )

    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    owner_id: Mapped[str] = mapped_column(
        String(36), ForeignKey("cloud_users.id", ondelete="CASCADE"), nullable=False
    )
    project_id: Mapped[str] = mapped_column(
        String(36), ForeignKey("projects.id", ondelete="CASCADE"), nullable=False
    )
    operation: Mapped[str] = mapped_column(String(32), nullable=False)
    status: Mapped[str] = mapped_column(String(32), nullable=False, default="QUEUED")
    idempotency_key: Mapped[str | None] = mapped_column(String(128), nullable=True)
    request_fingerprint: Mapped[str] = mapped_column(String(64), nullable=False)
    payload_json: Mapped[str] = mapped_column(Text, nullable=False, default="{}")
    stage: Mapped[str | None] = mapped_column(String(32), nullable=True)
    progress: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    message: Mapped[str] = mapped_column(Text, nullable=False, default="")
    result_json: Mapped[str | None] = mapped_column(Text, nullable=True)
    error_code: Mapped[str | None] = mapped_column(String(64), nullable=True)
    error_message: Mapped[str | None] = mapped_column(Text, nullable=True)
    cancel_requested: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    worker_id: Mapped[str | None] = mapped_column(String(128), nullable=True)
    attempt_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    max_attempts: Mapped[int] = mapped_column(Integer, nullable=False, default=3)
    lease_expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    heartbeat_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=utc_now)
    started_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=utc_now)

    events: Mapped[list[CloudJobEvent]] = relationship(
        back_populates="job",
        cascade="all, delete-orphan",
        order_by="CloudJobEvent.seq",
    )


class CloudJobEvent(CloudBase):
    __tablename__ = "job_events"
    __table_args__ = (
        UniqueConstraint("job_id", "seq", name="uq_cloud_job_events_job_seq"),
        Index("ix_cloud_job_events_job_seq", "job_id", "seq"),
    )

    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    job_id: Mapped[str] = mapped_column(
        String(36), ForeignKey("jobs.id", ondelete="CASCADE"), nullable=False
    )
    seq: Mapped[int] = mapped_column(Integer, nullable=False)
    event_type: Mapped[str] = mapped_column(String(32), nullable=False)
    status: Mapped[str] = mapped_column(String(32), nullable=False)
    progress: Mapped[int] = mapped_column(Integer, nullable=False)
    message: Mapped[str] = mapped_column(Text, nullable=False, default="")
    data_json: Mapped[str] = mapped_column(Text, nullable=False, default="{}")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=utc_now)

    job: Mapped[CloudJob] = relationship(back_populates="events")


class CloudTestRun(CloudBase):
    __tablename__ = "test_runs"
    __table_args__ = (
        Index("ix_cloud_test_runs_owner_proj", "owner_id", "project_id"),
        Index("ix_cloud_test_runs_rule_set_id", "rule_set_id"),
    )

    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    owner_id: Mapped[str] = mapped_column(
        String(36), ForeignKey("cloud_users.id", ondelete="CASCADE"), nullable=False
    )
    project_id: Mapped[str] = mapped_column(
        String(36), ForeignKey("projects.id", ondelete="CASCADE"), nullable=False
    )
    source_id: Mapped[str] = mapped_column(
        String(36), ForeignKey("source_models.id", ondelete="CASCADE"), nullable=False
    )
    rule_set_id: Mapped[str | None] = mapped_column(
        String(36), ForeignKey("rule_sets.id", ondelete="SET NULL"), nullable=True
    )
    job_id: Mapped[str | None] = mapped_column(
        String(36), ForeignKey("jobs.id", ondelete="SET NULL"), nullable=True, unique=True
    )
    keyword: Mapped[str] = mapped_column(String(120), nullable=False)
    rendered_search_url: Mapped[str] = mapped_column(String(1024), nullable=False)
    spec_sha256: Mapped[str] = mapped_column(String(64), nullable=False)
    samples_fingerprint: Mapped[str] = mapped_column(String(64), nullable=False)
    sample_refs_json: Mapped[str] = mapped_column(Text, nullable=False)
    assertions_json: Mapped[str | None] = mapped_column(Text, nullable=True)
    ok: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    diagnostics_json: Mapped[str] = mapped_column(Text, nullable=False, default="[]")
    duration_ms: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=utc_now)

    results: Mapped[list[CloudTestResult]] = relationship(back_populates="test_run", cascade="all, delete-orphan")


class CloudTestResult(CloudBase):
    __tablename__ = "test_results"
    __table_args__ = (
        UniqueConstraint("test_run_id", "stage", name="uq_cloud_test_results_run_stage"),
        Index("ix_cloud_test_results_run_id", "test_run_id"),
    )

    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    test_run_id: Mapped[str] = mapped_column(
        String(36), ForeignKey("test_runs.id", ondelete="CASCADE"), nullable=False
    )
    stage: Mapped[str] = mapped_column(String(32), nullable=False)
    ok: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    match_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    missing_fields_json: Mapped[str] = mapped_column(Text, nullable=False, default="[]")
    extracted_summary_json: Mapped[str | None] = mapped_column(Text, nullable=True)
    diagnostics_json: Mapped[str] = mapped_column(Text, nullable=False, default="[]")
    sample_summary_json: Mapped[str] = mapped_column(Text, nullable=False, default="{}")
    duration_ms: Mapped[int] = mapped_column(Integer, nullable=False, default=0)

    test_run: Mapped[CloudTestRun] = relationship(back_populates="results")


class CloudExportRecord(CloudBase):
    __tablename__ = "exports"
    __table_args__ = (
        Index("ix_cloud_exports_owner_proj", "owner_id", "project_id"),
        Index("ix_cloud_exports_rule_set_id", "rule_set_id"),
    )

    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    owner_id: Mapped[str] = mapped_column(
        String(36), ForeignKey("cloud_users.id", ondelete="CASCADE"), nullable=False
    )
    project_id: Mapped[str] = mapped_column(
        String(36), ForeignKey("projects.id", ondelete="CASCADE"), nullable=False
    )
    source_id: Mapped[str] = mapped_column(
        String(36), ForeignKey("source_models.id", ondelete="CASCADE"), nullable=False
    )
    rule_set_id: Mapped[str | None] = mapped_column(
        String(36), ForeignKey("rule_sets.id", ondelete="SET NULL"), nullable=True
    )
    adapter_id: Mapped[str] = mapped_column(String(64), nullable=False)
    adapter_version: Mapped[str] = mapped_column(String(32), nullable=False)
    target_version: Mapped[str] = mapped_column(String(64), nullable=False)
    filename: Mapped[str] = mapped_column(String(256), nullable=False)
    storage_key: Mapped[str] = mapped_column(String(512), nullable=False, unique=True)
    sha256: Mapped[str] = mapped_column(String(64), nullable=False)
    byte_size: Mapped[int] = mapped_column(Integer, nullable=False)
    warnings_json: Mapped[str] = mapped_column(Text, nullable=False, default="[]")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=utc_now)


class CloudImportUpload(CloudBase):
    __tablename__ = "cloud_import_uploads"
    __table_args__ = (Index("ix_cloud_import_uploads_owner", "owner_id", "created_at"),)

    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    owner_id: Mapped[str] = mapped_column(
        String(36), ForeignKey("cloud_users.id", ondelete="CASCADE"), nullable=False
    )
    storage_key: Mapped[str] = mapped_column(String(512), nullable=False, unique=True)
    sha256: Mapped[str] = mapped_column(String(64), nullable=False)
    byte_size: Mapped[int] = mapped_column(Integer, nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=utc_now)


class CloudStorageCleanupTask(CloudBase):
    __tablename__ = "cloud_storage_cleanup_tasks"
    __table_args__ = (Index("ix_cloud_storage_cleanup_tasks_created", "created_at"),)

    storage_key: Mapped[str] = mapped_column(String(512), primary_key=True)
    attempts: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    last_error: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=utc_now)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=utc_now)
