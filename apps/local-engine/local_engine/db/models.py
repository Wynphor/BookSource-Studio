"""SQLAlchemy 2.0 ORM models for BookSource Studio P0 & P1."""

from __future__ import annotations

from datetime import datetime, timezone

from sqlalchemy import Boolean, DateTime, Float, ForeignKey, Index, Integer, String, Text, UniqueConstraint
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column, relationship


def utc_now() -> datetime:
    return datetime.now(timezone.utc)


class Base(DeclarativeBase):
    pass


class Project(Base):
    __tablename__ = "projects"

    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    name: Mapped[str] = mapped_column(String(120), nullable=False)
    kind: Mapped[str] = mapped_column(String(32), nullable=False, default="novel")
    revision: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=utc_now)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=utc_now)

    websites: Mapped[list[Website]] = relationship(back_populates="project", cascade="all, delete-orphan")
    sources: Mapped[list[SourceModel]] = relationship(back_populates="project", cascade="all, delete-orphan")


class Website(Base):
    __tablename__ = "websites"
    __table_args__ = (Index("ix_websites_project_id", "project_id"),)

    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    project_id: Mapped[str] = mapped_column(
        String(36), ForeignKey("projects.id", ondelete="CASCADE"), nullable=False
    )
    base_url: Mapped[str] = mapped_column(String(512), nullable=False)
    entry_book_url: Mapped[str | None] = mapped_column(String(1024), nullable=True)
    fetch_strategy: Mapped[str] = mapped_column(String(32), nullable=False, default="http")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=utc_now)

    project: Mapped[Project] = relationship(back_populates="websites")
    snapshots: Mapped[list[PageSnapshot]] = relationship(back_populates="website", cascade="all, delete-orphan")
    sources: Mapped[list[SourceModel]] = relationship(back_populates="website", cascade="all, delete-orphan")


class SourceModel(Base):
    __tablename__ = "source_models"
    __table_args__ = (Index("ix_source_models_project_id", "project_id"),)

    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    project_id: Mapped[str] = mapped_column(
        String(36), ForeignKey("projects.id", ondelete="CASCADE"), nullable=False
    )
    website_id: Mapped[str] = mapped_column(
        String(36), ForeignKey("websites.id", ondelete="CASCADE"), nullable=False
    )
    current_version_id: Mapped[str | None] = mapped_column(String(36), nullable=True)
    draft_spec_json: Mapped[str | None] = mapped_column(Text, nullable=True)
    draft_samples_json: Mapped[str | None] = mapped_column(Text, nullable=True)
    draft_updated_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=utc_now)

    project: Mapped[Project] = relationship(back_populates="sources")
    website: Mapped[Website] = relationship(back_populates="sources")
    rule_sets: Mapped[list[RuleSet]] = relationship(back_populates="source", cascade="all, delete-orphan")


class RuleSet(Base):
    __tablename__ = "rule_sets"
    __table_args__ = (
        UniqueConstraint("source_id", "version", name="uq_rule_sets_source_version"),
        Index("ix_rule_sets_source_id", "source_id"),
    )

    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    source_id: Mapped[str] = mapped_column(
        String(36), ForeignKey("source_models.id", ondelete="CASCADE"), nullable=False
    )
    version: Mapped[int] = mapped_column(Integer, nullable=False)
    schema_version: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    spec_json: Mapped[str] = mapped_column(Text, nullable=False)
    parent_version_id: Mapped[str | None] = mapped_column(String(36), nullable=True)
    origin: Mapped[str] = mapped_column(String(32), nullable=False, default="manual")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=utc_now)

    source: Mapped[SourceModel] = relationship(back_populates="rule_sets")
    samples: Mapped[list[RuleSetSample]] = relationship(back_populates="rule_set", cascade="all, delete-orphan")
    content_pages: Mapped[list[RuleSetContentPage]] = relationship(
        back_populates="rule_set",
        cascade="all, delete-orphan",
        order_by="RuleSetContentPage.page_index",
    )
    toc_pages: Mapped[list[RuleSetTocPage]] = relationship(
        back_populates="rule_set",
        cascade="all, delete-orphan",
        order_by="RuleSetTocPage.page_index",
    )


class PageSnapshot(Base):
    __tablename__ = "page_snapshots"
    __table_args__ = (
        Index("ix_page_snapshots_website_id", "website_id"),
        Index("ix_page_snapshots_sha256", "sha256"),
    )

    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    website_id: Mapped[str] = mapped_column(
        String(36), ForeignKey("websites.id", ondelete="CASCADE"), nullable=False
    )
    stage: Mapped[str] = mapped_column(String(32), nullable=False)
    status: Mapped[str] = mapped_column(String(32), nullable=False, default="captured")
    rel_path: Mapped[str] = mapped_column(String(256), nullable=False, unique=True)
    sha256: Mapped[str] = mapped_column(String(64), nullable=False)
    byte_size: Mapped[int] = mapped_column(Integer, nullable=False)
    encoding: Mapped[str] = mapped_column(String(32), nullable=False, default="utf-8")
    sample_format: Mapped[str | None] = mapped_column(String(16), nullable=True)
    page_url: Mapped[str] = mapped_column(String(1024), nullable=False, default="")
    input_kind: Mapped[str] = mapped_column(String(32), nullable=False, default="manual")
    captured_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=utc_now)

    website: Mapped[Website] = relationship(back_populates="snapshots")
    rule_set_links: Mapped[list[RuleSetSample]] = relationship(back_populates="snapshot")


class SnapshotRetentionPolicy(Base):
    __tablename__ = "snapshot_retention_policies"

    project_id: Mapped[str] = mapped_column(ForeignKey("projects.id", ondelete="CASCADE"), primary_key=True)
    retention_days: Mapped[int] = mapped_column(Integer, nullable=False)


class PendingSnapshotDeletion(Base):
    __tablename__ = "pending_snapshot_deletions"
    __table_args__ = (Index("ix_pending_snapshot_deletions_project", "project_id"),)

    snapshot_id: Mapped[str] = mapped_column(String(36), primary_key=True)
    project_id: Mapped[str] = mapped_column(ForeignKey("projects.id", ondelete="CASCADE"), nullable=False)
    rel_path: Mapped[str] = mapped_column(String(256), nullable=False, unique=True)
    sha256: Mapped[str] = mapped_column(String(64), nullable=False)
    byte_size: Mapped[int] = mapped_column(Integer, nullable=False)


class RuleSetSample(Base):
    __tablename__ = "rule_set_samples"

    rule_set_id: Mapped[str] = mapped_column(
        String(36), ForeignKey("rule_sets.id", ondelete="CASCADE"), primary_key=True
    )
    stage: Mapped[str] = mapped_column(String(32), primary_key=True)
    snapshot_id: Mapped[str] = mapped_column(
        String(36), ForeignKey("page_snapshots.id", ondelete="RESTRICT"), nullable=False
    )

    rule_set: Mapped[RuleSet] = relationship(back_populates="samples")
    snapshot: Mapped[PageSnapshot] = relationship(back_populates="rule_set_links")


class RuleSetContentPage(Base):
    __tablename__ = "rule_set_content_pages"
    __table_args__ = (Index("ix_rule_set_content_pages_snapshot_id", "snapshot_id"),)

    rule_set_id: Mapped[str] = mapped_column(
        String(36), ForeignKey("rule_sets.id", ondelete="CASCADE"), primary_key=True
    )
    page_index: Mapped[int] = mapped_column(Integer, primary_key=True)
    snapshot_id: Mapped[str] = mapped_column(
        String(36), ForeignKey("page_snapshots.id", ondelete="RESTRICT"), nullable=False
    )

    rule_set: Mapped[RuleSet] = relationship(back_populates="content_pages")
    snapshot: Mapped[PageSnapshot] = relationship()


class SourceDraftContentPages(Base):
    __tablename__ = "source_draft_content_pages"

    source_id: Mapped[str] = mapped_column(
        String(36), ForeignKey("source_models.id", ondelete="CASCADE"), primary_key=True
    )
    content_pages_json: Mapped[str] = mapped_column(Text, nullable=False, default="[]")
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=utc_now)


class RuleSetTocPage(Base):
    __tablename__ = "rule_set_toc_pages"
    __table_args__ = (Index("ix_rule_set_toc_pages_snapshot_id", "snapshot_id"),)

    rule_set_id: Mapped[str] = mapped_column(
        String(36), ForeignKey("rule_sets.id", ondelete="CASCADE"), primary_key=True
    )
    page_index: Mapped[int] = mapped_column(Integer, primary_key=True)
    snapshot_id: Mapped[str] = mapped_column(
        String(36), ForeignKey("page_snapshots.id", ondelete="RESTRICT"), nullable=False
    )

    rule_set: Mapped[RuleSet] = relationship(back_populates="toc_pages")
    snapshot: Mapped[PageSnapshot] = relationship()


class SourceDraftTocPages(Base):
    __tablename__ = "source_draft_toc_pages"

    source_id: Mapped[str] = mapped_column(
        String(36), ForeignKey("source_models.id", ondelete="CASCADE"), primary_key=True
    )
    toc_pages_json: Mapped[str] = mapped_column(Text, nullable=False, default="[]")
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=utc_now)


class ContentPageAlias(Base):
    __tablename__ = "content_page_aliases"

    snapshot_id: Mapped[str] = mapped_column(
        String(36), ForeignKey("page_snapshots.id", ondelete="CASCADE"), primary_key=True
    )
    requested_url: Mapped[str] = mapped_column(String(1024), nullable=False)


class SnapshotRequestEvidence(Base):
    __tablename__ = "snapshot_request_evidence"

    snapshot_id: Mapped[str] = mapped_column(
        String(36), ForeignKey("page_snapshots.id", ondelete="CASCADE"), primary_key=True
    )
    request_method: Mapped[str | None] = mapped_column(String(16), nullable=True)
    request_body_sha256: Mapped[str | None] = mapped_column(String(64), nullable=True)
    observed_redirects_json: Mapped[str | None] = mapped_column(Text, nullable=True)


class TestCase(Base):
    __tablename__ = "test_cases"
    __table_args__ = (Index("ix_test_cases_project_updated", "project_id", "updated_at"),)

    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    project_id: Mapped[str] = mapped_column(
        String(36), ForeignKey("projects.id", ondelete="CASCADE"), nullable=False
    )
    name: Mapped[str] = mapped_column(String(120), nullable=False)
    inputs_json: Mapped[str] = mapped_column(Text, nullable=False)
    revision: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=utc_now)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=utc_now)


class TestRun(Base):
    __tablename__ = "test_runs"
    __table_args__ = (
        Index("ix_test_runs_project_created", "project_id", "created_at"),
        Index("ix_test_runs_source_id", "source_id"),
        Index("ix_test_runs_rule_set_id", "rule_set_id"),
    )

    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    project_id: Mapped[str] = mapped_column(
        String(36), ForeignKey("projects.id", ondelete="CASCADE"), nullable=False
    )
    source_id: Mapped[str] = mapped_column(
        String(36), ForeignKey("source_models.id", ondelete="CASCADE"), nullable=False
    )
    rule_set_id: Mapped[str | None] = mapped_column(
        String(36), ForeignKey("rule_sets.id", ondelete="SET NULL"), nullable=True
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

    results: Mapped[list[TestResult]] = relationship(back_populates="test_run", cascade="all, delete-orphan")


class TestRunPagination(Base):
    __tablename__ = "test_run_pagination"

    test_run_id: Mapped[str] = mapped_column(
        String(36), ForeignKey("test_runs.id", ondelete="CASCADE"), primary_key=True
    )
    content_verification_scope: Mapped[str | None] = mapped_column(String(32), nullable=True)
    content_page_refs_json: Mapped[str | None] = mapped_column(Text, nullable=True)
    content_pagination_json: Mapped[str | None] = mapped_column(Text, nullable=True)


class TestRunTocPagination(Base):
    __tablename__ = "test_run_toc_pagination"

    test_run_id: Mapped[str] = mapped_column(
        String(36), ForeignKey("test_runs.id", ondelete="CASCADE"), primary_key=True
    )
    toc_verification_scope: Mapped[str | None] = mapped_column(String(32), nullable=True)
    toc_page_refs_json: Mapped[str | None] = mapped_column(Text, nullable=True)
    toc_pagination_json: Mapped[str | None] = mapped_column(Text, nullable=True)


class TestRunEntry(Base):
    __tablename__ = "test_run_entries"

    test_run_id: Mapped[str] = mapped_column(
        String(36), ForeignKey("test_runs.id", ondelete="CASCADE"), primary_key=True
    )
    chain_mode: Mapped[str] = mapped_column(String(32), nullable=False, default="full_chain")
    entry_book_url: Mapped[str | None] = mapped_column(String(1024), nullable=True)
    unverified_stages_json: Mapped[str] = mapped_column(Text, nullable=False, default="[]")
    test_case_json: Mapped[str | None] = mapped_column(Text, nullable=True)


class TestResult(Base):
    __tablename__ = "test_results"
    __table_args__ = (Index("ix_test_results_run_id", "test_run_id"),)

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

    test_run: Mapped[TestRun] = relationship(back_populates="results")


class ExportRecord(Base):
    __tablename__ = "exports"
    __table_args__ = (
        Index("ix_exports_project_created", "project_id", "created_at"),
        Index("ix_exports_rule_set_id", "rule_set_id"),
    )

    id: Mapped[str] = mapped_column(String(36), primary_key=True)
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
    rel_path: Mapped[str] = mapped_column(String(256), nullable=False)
    sha256: Mapped[str] = mapped_column(String(64), nullable=False)
    warnings_json: Mapped[str] = mapped_column(Text, nullable=False, default="[]")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=utc_now)


class AiProvider(Base):
    __tablename__ = "ai_providers"

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    name: Mapped[str] = mapped_column(String(120), nullable=False)
    kind: Mapped[str] = mapped_column(String(32), nullable=False, default="openai_compatible")
    endpoint: Mapped[str] = mapped_column(String(512), nullable=False)
    default_model: Mapped[str] = mapped_column(String(120), nullable=False)
    credential_ref: Mapped[str] = mapped_column(String(128), nullable=False)
    timeout_seconds: Mapped[float] = mapped_column(Float, nullable=False, default=15.0)
    enabled: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=utc_now)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=utc_now)


class ModelBinding(Base):
    __tablename__ = "model_bindings"

    task: Mapped[str] = mapped_column(String(64), primary_key=True)
    provider_id: Mapped[str] = mapped_column(
        String(64), ForeignKey("ai_providers.id", ondelete="CASCADE"), nullable=False
    )
    model: Mapped[str] = mapped_column(String(120), nullable=False)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=utc_now)


class ModelCall(Base):
    __tablename__ = "model_calls"
    __table_args__ = (Index("ix_model_calls_project_created", "project_id", "created_at"),)

    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    project_id: Mapped[str] = mapped_column(
        String(36), ForeignKey("projects.id", ondelete="CASCADE"), nullable=False
    )
    provider_id: Mapped[str] = mapped_column(String(64), nullable=False)
    task: Mapped[str] = mapped_column(String(64), nullable=False)
    model: Mapped[str] = mapped_column(String(120), nullable=False)
    stage: Mapped[str] = mapped_column(String(32), nullable=False)
    status: Mapped[str] = mapped_column(String(32), nullable=False)
    prompt_tokens: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    completion_tokens: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    total_tokens: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    latency_ms: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    error_code: Mapped[str | None] = mapped_column(String(64), nullable=True)
    error_message: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=utc_now)


class RuleCandidate(Base):
    __tablename__ = "rule_candidates"
    __table_args__ = (Index("ix_rule_candidates_project_created", "project_id", "created_at"),)

    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    project_id: Mapped[str] = mapped_column(
        String(36), ForeignKey("projects.id", ondelete="CASCADE"), nullable=False
    )
    source_id: Mapped[str] = mapped_column(
        String(36), ForeignKey("source_models.id", ondelete="CASCADE"), nullable=False
    )
    origin: Mapped[str] = mapped_column(String(32), nullable=False)  # "heuristic" | "ai"
    provider_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    model: Mapped[str | None] = mapped_column(String(120), nullable=True)
    stage: Mapped[str] = mapped_column(String(32), nullable=False, default="all")
    status: Mapped[str] = mapped_column(String(32), nullable=False, default="REVIEW_REQUIRED")
    base_revision: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    candidate_spec_json: Mapped[str] = mapped_column(Text, nullable=False)
    diff_json: Mapped[str] = mapped_column(Text, nullable=False, default="[]")
    rationale: Mapped[str] = mapped_column(Text, nullable=False, default="")
    uncertainties_json: Mapped[str] = mapped_column(Text, nullable=False, default="[]")
    diagnostics_json: Mapped[str] = mapped_column(Text, nullable=False, default="[]")
    schema_valid: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    sent_preview_json: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=utc_now)
    applied_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


class Job(Base):
    __tablename__ = "jobs"
    __table_args__ = (
        UniqueConstraint("project_id", "operation", "idempotency_key", name="uq_jobs_project_op_idempotency"),
        Index("ix_jobs_project_created", "project_id", "created_at"),
        Index("ix_jobs_status_updated", "status", "updated_at"),
        Index("ix_jobs_dedup_fingerprint", "dedup_fingerprint"),
    )

    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    project_id: Mapped[str] = mapped_column(
        String(36), ForeignKey("projects.id", ondelete="CASCADE"), nullable=False
    )
    operation: Mapped[str] = mapped_column(String(32), nullable=False)
    status: Mapped[str] = mapped_column(String(32), nullable=False, default="QUEUED")
    idempotency_key: Mapped[str | None] = mapped_column(String(128), nullable=True)
    dedup_fingerprint: Mapped[str | None] = mapped_column(String(128), nullable=True)
    stage: Mapped[str | None] = mapped_column(String(32), nullable=True)
    progress: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    message: Mapped[str] = mapped_column(Text, nullable=False, default="")
    payload_summary_json: Mapped[str] = mapped_column(Text, nullable=False, default="{}")
    result_json: Mapped[str | None] = mapped_column(Text, nullable=True)
    error_code: Mapped[str | None] = mapped_column(String(64), nullable=True)
    error_message: Mapped[str | None] = mapped_column(Text, nullable=True)
    cancel_requested: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=utc_now)
    started_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=utc_now)

    events: Mapped[list[JobEvent]] = relationship(
        back_populates="job",
        cascade="all, delete-orphan",
        order_by="JobEvent.seq",
    )


class JobEvent(Base):
    __tablename__ = "job_events"
    __table_args__ = (
        UniqueConstraint("job_id", "seq", name="uq_job_events_job_seq"),
        Index("ix_job_events_job_seq", "job_id", "seq"),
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

    job: Mapped[Job] = relationship(back_populates="events")


class RepairRun(Base):
    __tablename__ = "repair_runs"
    __table_args__ = (
        Index("ix_repair_runs_project_created", "project_id", "created_at"),
        Index("ix_repair_runs_source_id", "source_id"),
        Index("ix_repair_runs_status", "status"),
    )

    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    project_id: Mapped[str] = mapped_column(
        String(36), ForeignKey("projects.id", ondelete="CASCADE"), nullable=False
    )
    source_id: Mapped[str] = mapped_column(
        String(36), ForeignKey("source_models.id", ondelete="CASCADE"), nullable=False
    )
    task: Mapped[str] = mapped_column(String(32), nullable=False)
    trigger_kind: Mapped[str] = mapped_column(String(32), nullable=False)
    source_test_run_id: Mapped[str | None] = mapped_column(
        String(36), ForeignKey("test_runs.id", ondelete="SET NULL"), nullable=True
    )
    source_review_id: Mapped[str | None] = mapped_column(String(36), nullable=True)
    affected_stages_json: Mapped[str] = mapped_column(Text, nullable=False, default="[]")
    status: Mapped[str] = mapped_column(String(32), nullable=False)
    provider_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    model: Mapped[str | None] = mapped_column(String(120), nullable=True)
    model_call_id: Mapped[str | None] = mapped_column(
        String(36), ForeignKey("model_calls.id", ondelete="SET NULL"), nullable=True
    )
    base_revision: Mapped[int] = mapped_column(Integer, nullable=False)
    base_version_id: Mapped[str | None] = mapped_column(String(36), nullable=True)
    base_spec_sha256: Mapped[str] = mapped_column(String(64), nullable=False)
    bound_samples_fingerprint: Mapped[str] = mapped_column(String(64), nullable=False)
    bound_samples_json: Mapped[str] = mapped_column(Text, nullable=False, default="{}")
    target_adapters_json: Mapped[str] = mapped_column(Text, nullable=False, default="[]")
    sent_preview_json: Mapped[str | None] = mapped_column(Text, nullable=True)
    failure_diagnostics_json: Mapped[str] = mapped_column(Text, nullable=False, default="[]")
    review_summary: Mapped[str] = mapped_column(Text, nullable=False, default="")
    review_findings_json: Mapped[str] = mapped_column(Text, nullable=False, default="[]")
    suspected_fields_json: Mapped[str] = mapped_column(Text, nullable=False, default="[]")
    patches_json: Mapped[str] = mapped_column(Text, nullable=False, default="[]")
    candidate_spec_json: Mapped[str | None] = mapped_column(Text, nullable=True)
    diff_json: Mapped[str] = mapped_column(Text, nullable=False, default="[]")
    rationale: Mapped[str] = mapped_column(Text, nullable=False, default="")
    uncertainties_json: Mapped[str] = mapped_column(Text, nullable=False, default="[]")
    validation_diagnostics_json: Mapped[str] = mapped_column(Text, nullable=False, default="[]")
    adapter_checks_json: Mapped[str] = mapped_column(Text, nullable=False, default="[]")
    patch_valid: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    schema_valid: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    adapter_valid: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    retest_ok: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    retest_report_json: Mapped[str | None] = mapped_column(Text, nullable=True)
    error_code: Mapped[str | None] = mapped_column(String(64), nullable=True)
    error_message: Mapped[str | None] = mapped_column(Text, nullable=True)
    applied_version_id: Mapped[str | None] = mapped_column(
        String(36), ForeignKey("rule_sets.id", ondelete="SET NULL"), nullable=True
    )
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=utc_now)
    applied_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    discarded_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


class RuleSetProvenance(Base):
    __tablename__ = "rule_set_provenance"

    rule_set_id: Mapped[str] = mapped_column(
        String(36), ForeignKey("rule_sets.id", ondelete="CASCADE"), primary_key=True
    )
    source_repair_id: Mapped[str | None] = mapped_column(
        String(36), ForeignKey("repair_runs.id", ondelete="SET NULL"), nullable=True
    )
    restored_from_version_id: Mapped[str | None] = mapped_column(
        String(36), ForeignKey("rule_sets.id", ondelete="SET NULL"), nullable=True
    )
    change_summary: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=utc_now)


class ProjectCommunityOrigin(Base):
    __tablename__ = "project_community_origins"
    __table_args__ = (
        Index("ix_project_community_origins_entry_id", "community_entry_id", "community_revision"),
    )

    project_id: Mapped[str] = mapped_column(
        String(36), ForeignKey("projects.id", ondelete="CASCADE"), primary_key=True
    )
    community_entry_id: Mapped[str] = mapped_column(String(64), nullable=False)
    community_revision: Mapped[int] = mapped_column(Integer, nullable=False)
    community_spec_sha256: Mapped[str] = mapped_column(String(64), nullable=False)
    community_name: Mapped[str] = mapped_column(String(120), nullable=False)
    community_contributor: Mapped[str] = mapped_column(String(80), nullable=False)
    community_license: Mapped[str] = mapped_column(String(64), nullable=False)
    imported_spec_json: Mapped[str] = mapped_column(Text, nullable=False)
    imported_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=utc_now)
