"""Application service orchestrating P1 Novel MVP persistence, testing, AI/heuristics, and export."""

from __future__ import annotations

import base64
import hashlib
import json
import secrets
import time
import uuid
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Literal
from urllib.parse import urlparse

from sqlalchemy import func, select, update
from sqlalchemy.orm import Session, sessionmaker

from adapters.base import AdapterCheckResult, AdapterExportError, AdapterRegistry
from core.css_subset import parse_http_url_origin
from core.heuristics import compute_spec_diff, suggest_full_spec
from core.inspector import build_dom_tree, preview_stage_with_hits
from core.repair import (
    ALLOWED_REPAIR_FIELD_PATHS,
    RepairPatchOp,
    ReviewFinding,
    extract_rule_fields_for_stages,
    validate_and_apply_patches,
)
from core.community import (
    ALLOWED_COMMUNITY_LICENSES,
    ENTRY_ID_RE,
    EXCLUDED_PRIVATE_CATEGORIES,
    MAX_COMMUNITY_IMPORT_BUNDLE_BYTES,
    build_deterministic_submission_zip,
    scan_forbidden_public_content,
    validate_community_import_bundle_bytes,
    validate_submission_pair,
)
from core.runner import ChainAssertions, PageSample, StageName, test_chain_by_stage
from core.source_spec import Diagnostic, canonical_spec_without_id, validate_source

from ..ai.contracts import (
    CredentialStore,
    GenerateRequest,
    ProviderConfig,
    RepairModelRequest,
    RepairModelResponse,
    ReviewModelRequest,
    ReviewModelResponse,
)
from ..ai.openai_provider import OpenAICompatibleProvider
from ..db.models import (
    AiProvider,
    ExportRecord,
    ModelBinding,
    ModelCall,
    PageSnapshot,
    Project,
    ProjectCommunityOrigin,
    RepairRun,
    RuleCandidate,
    RuleSet,
    RuleSetProvenance,
    RuleSetSample,
    SourceModel,
    TestResult,
    TestRun,
    Website,
)
from ..db.session import (
    canonical_spec_sha256,
    compute_samples_fingerprint,
    read_snapshot_verified,
    write_export_atomic,
    write_snapshot_atomic,
)
from ..fetcher import DynamicBrowserFetcher, HttpFetcher
from ..schemas import (
    AdapterCheckRequest,
    AnalyzeWebsiteRequest,
    ApplyCandidateRequest,
    ApplyRepairRequest,
    ApplyRepairResponse,
    CaptureSnapshotRequest,
    CaptureSnapshotResponse,
    CommunityImportConfirmRequest,
    CommunityImportFileConfirmRequest,
    CommunityImportFilePreviewRequest,
    CommunityImportPreviewRequest,
    CommunityImportPreviewResponse,
    CommunityOriginSummary,
    CommunityUpdateCompareRequest,
    CommunityUpdateCompareResponse,
    CreateProjectRequest,
    CreateRuleVersionRequest,
    ExistingImportedProjectRef,
    ExportRecordResponse,
    GenerateCandidateRequest,
    GenerateCandidateResponse,
    GenerateSubmissionPackageRequest,
    ModelCallDto,
    ModelCallHistoryResponse,
    ModelUsageSummaryDto,
    PreviewGeneratePayloadRequest,
    PreviewGeneratePayloadResponse,
    PreviewRepairPayloadRequest,
    PreviewRepairPayloadResponse,
    PreviewSubmissionPackageRequest,
    PreviewSubmissionPackageResponse,
    ProjectDetailResponse,
    ProjectSummary,
    ProviderSummaryResponse,
    PublicFieldItem,
    RepairChainRetestDto,
    RepairRetestReportDto,
    RepairRunResponse,
    RepairSampleSnippetPreview,
    RepairStageRetestDto,
    RollbackRuleVersionRequest,
    RollbackVersionResponse,
    RuleCandidateResponse,
    RuleVersionSummary,
    RunChainTestRequest,
    SampleDiffEntry,
    SnapshotContentResponse,
    SnapshotDomTreeResponse,
    SourceExportRequest,
    SpecDiffEntry,
    StageDebugRequest,
    StageDebugResponse,
    StageSnapshotSummary,
    StageTestResultDto,
    StartRepairRequest,
    SubmissionPackageResponse,
    TargetAdapterRef,
    TaskBindingResponse,
    TestRunResponse,
    UpdateProjectRequest,
    UpsertBindingRequest,
    UpsertProviderRequest,
    VerificationStatus,
    VersionCompareResponse,
)
from ..security import EngineAppError, validate_ai_provider_endpoint

STAGES: tuple[StageName, ...] = ("search", "detail", "toc", "content")


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


def _iso(dt: datetime) -> str:
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.isoformat()


def _validate_https_base_url(base_url: str) -> str:
    clean = base_url.strip().rstrip("/")
    origin, err_code, err_msg = parse_http_url_origin(clean)
    if err_code is not None or origin is None:
        raise EngineAppError(422, err_code or "INVALID_BASE_URL", err_msg or "Invalid baseUrl.", field_path="baseUrl")
    parsed = urlparse(clean)
    if parsed.scheme.lower() != "https" or not parsed.hostname:
        raise EngineAppError(422, "INVALID_BASE_URL", "baseUrl must be an absolute https:// URL.", field_path="baseUrl")
    if parsed.query or parsed.fragment:
        raise EngineAppError(
            422,
            "BASE_URL_HAS_QUERY_OR_FRAGMENT",
            "baseUrl must not contain query parameters or fragments.",
            field_path="baseUrl",
        )
    return clean


def _default_draft_spec(source_id: str, name: str, base_url: str) -> dict[str, Any]:
    clean = base_url.rstrip("/")
    return {
        "schemaVersion": 1,
        "id": source_id,
        "kind": "novel",
        "name": name,
        "baseUrl": clean,
        "search": {
            "method": "GET",
            "charset": "utf-8",
            "urlTemplate": f"{clean}/search?q={{keyword}}",
            "listSelector": ".book-card",
            "title": {"selector": ".book-title", "extract": "text", "scope": "item"},
            "bookUrl": {"selector": "a.book-link", "extract": "attr", "attr": "href", "scope": "item"},
        },
        "detail": {
            "title": {"selector": "h1", "extract": "text", "scope": "document"},
        },
        "toc": {
            "listSelector": "#chapter-list > li > a",
            "title": {"extract": "text", "scope": "self"},
            "chapterUrl": {"extract": "attr", "attr": "href", "scope": "self"},
        },
        "content": {
            "body": {"selector": "#chapter-content", "extract": "text", "scope": "document"},
        },
    }


def _snapshot_summary(snap: PageSnapshot) -> StageSnapshotSummary:
    return StageSnapshotSummary(
        snapshotId=snap.id,
        stage=snap.stage,  # type: ignore[arg-type]
        pageUrl=snap.page_url,
        inputKind=snap.input_kind,
        sha256=snap.sha256,
        byteSize=snap.byte_size,
        encoding=snap.encoding,
        capturedAt=_iso(snap.captured_at),
    )


class WorkbenchService:
    """Orchestrates persistence, capture, rule evaluation, versioning, export, and AI/heuristics."""

    def __init__(
        self,
        *,
        session_factory: sessionmaker[Session],
        snapshots_dir: Path,
        exports_dir: Path,
        http_fetcher: HttpFetcher,
        dynamic_fetcher: DynamicBrowserFetcher,
        adapter_registry: AdapterRegistry,
        credential_store: CredentialStore,
        ai_provider: OpenAICompatibleProvider,
        max_upload_bytes: int = 512 * 1024,
    ) -> None:
        self._session_factory = session_factory
        self._snapshots_dir = snapshots_dir.resolve()
        self._exports_dir = exports_dir.resolve()
        self._http_fetcher = http_fetcher
        self._dynamic_fetcher = dynamic_fetcher
        self._adapter_registry = adapter_registry
        self._credential_store = credential_store
        self._ai_provider = ai_provider
        self._max_upload_bytes = max_upload_bytes
        self._ai_previews: dict[str, tuple[str, float]] = {}
        self._repair_previews: dict[str, tuple[str, float]] = {}
        self._ai_preview_ttl_seconds = 600.0
        self._submission_previews: dict[str, dict[str, Any]] = {}
        self._submission_preview_ttl_seconds = 600.0

    def _load_project_bundle(self, session: Session, project_id: str) -> tuple[Project, Website, SourceModel]:
        project = session.get(Project, project_id)
        if project is None:
            raise EngineAppError(404, "PROJECT_NOT_FOUND", f"Project '{project_id}' was not found.")
        website = session.execute(select(Website).where(Website.project_id == project_id)).scalar_one_or_none()
        source = session.execute(select(SourceModel).where(SourceModel.project_id == project_id)).scalar_one_or_none()
        if website is None or source is None:
            raise EngineAppError(500, "PROJECT_CORRUPTED", f"Project '{project_id}' is missing website or source.")
        return project, website, source

    def _load_draft_spec_and_samples(
        self,
        session: Session,
        project: Project,
        website: Website,
        source: SourceModel,
    ) -> tuple[dict[str, Any], dict[str, StageSnapshotSummary]]:
        if source.draft_spec_json:
            draft_spec = json.loads(source.draft_spec_json)
        elif source.current_version_id:
            rs = session.get(RuleSet, source.current_version_id)
            draft_spec = json.loads(rs.spec_json) if rs else _default_draft_spec(source.id, project.name, website.base_url)
        else:
            draft_spec = _default_draft_spec(source.id, project.name, website.base_url)

        draft_sample_ids: dict[str, str] = json.loads(source.draft_samples_json) if source.draft_samples_json else {}
        stage_snapshots: dict[str, StageSnapshotSummary] = {}
        if draft_sample_ids:
            snaps = session.execute(
                select(PageSnapshot).where(PageSnapshot.id.in_(list(draft_sample_ids.values())))
            ).scalars().all()
            snap_by_id = {s.id: s for s in snaps}
            for st, snap_id in draft_sample_ids.items():
                snap = snap_by_id.get(snap_id)
                if snap is not None:
                    stage_snapshots[st] = _snapshot_summary(snap)
        return draft_spec, stage_snapshots

    @staticmethod
    def _samples_fingerprint_from_summaries(stage_snapshots: dict[str, StageSnapshotSummary]) -> str:
        payload = {
            stage: {
                "snapshotId": summary.snapshotId,
                "pageUrl": summary.pageUrl,
                "sha256": summary.sha256,
            }
            for stage, summary in stage_snapshots.items()
        }
        return compute_samples_fingerprint(payload)

    def _compute_verification_and_runs(
        self,
        session: Session,
        project: Project,
        source: SourceModel,
        draft_spec: dict[str, Any],
        stage_snapshots: dict[str, StageSnapshotSummary],
    ) -> tuple[VerificationStatus, list[TestRunResponse]]:
        current_spec_sha = canonical_spec_sha256(draft_spec)
        current_samples_fp = self._samples_fingerprint_from_summaries(stage_snapshots)

        runs = session.execute(
            select(TestRun).where(TestRun.project_id == project.id).order_by(TestRun.created_at.desc())
        ).scalars().all()

        version_ids = {r.rule_set_id for r in runs if r.rule_set_id is not None}
        version_numbers: dict[str, int] = {}
        if version_ids:
            rs_rows = session.execute(select(RuleSet).where(RuleSet.id.in_(list(version_ids)))).scalars().all()
            version_numbers = {rs.id: rs.version for rs in rs_rows}

        run_dtos: list[TestRunResponse] = []
        for run in runs:
            is_version_run = run.rule_set_id is not None
            stale_reasons: list[str] = []
            if not is_version_run:
                if run.spec_sha256 != current_spec_sha:
                    stale_reasons.append("SPEC_CHANGED")
                if run.samples_fingerprint != current_samples_fp:
                    stale_reasons.append("SAMPLES_CHANGED")
            is_stale = len(stale_reasons) > 0

            sample_refs_raw = json.loads(run.sample_refs_json)
            sample_refs = {
                k: StageSnapshotSummary.model_validate(v)
                for k, v in sample_refs_raw.items()
            }
            stage_snapshot_ids = {k: v.snapshotId for k, v in sample_refs.items()}

            results = session.execute(
                select(TestResult).where(TestResult.test_run_id == run.id)
            ).scalars().all()
            stages_dto: dict[str, StageTestResultDto] = {}
            for r in results:
                sample_summary = json.loads(r.sample_summary_json)
                snap_id = stage_snapshot_ids.get(r.stage) or sample_summary.get("snapshotId")
                stages_dto[r.stage] = StageTestResultDto(
                    stage=r.stage,  # type: ignore[arg-type]
                    ok=r.ok,
                    matchCount=r.match_count,
                    missingFields=json.loads(r.missing_fields_json),
                    extracted=json.loads(r.extracted_summary_json) if r.extracted_summary_json else None,
                    diagnostics=[Diagnostic.model_validate(d) for d in json.loads(r.diagnostics_json)],
                    sampleSummary=sample_summary,
                    snapshotId=snap_id,
                    durationMs=r.duration_ms,
                )

            assertions = ChainAssertions.model_validate_json(run.assertions_json) if run.assertions_json else None
            diags = [Diagnostic.model_validate(d) for d in json.loads(run.diagnostics_json)]
            run_dtos.append(
                TestRunResponse(
                    runId=run.id,
                    projectId=run.project_id,
                    sourceId=run.source_id,
                    ruleSetId=run.rule_set_id,
                    targetKind="version" if is_version_run else "draft",
                    targetVersionNumber=version_numbers.get(run.rule_set_id) if run.rule_set_id else None,
                    keyword=run.keyword,
                    renderedSearchUrl=run.rendered_search_url,
                    ok=run.ok,
                    isStale=is_stale,
                    staleReasons=stale_reasons,
                    specSha256=run.spec_sha256,
                    samplesFingerprint=run.samples_fingerprint,
                    stageSnapshotIds=stage_snapshot_ids,
                    sampleRefs=sample_refs,
                    assertions=assertions,
                    diagnostics=diags,
                    stages=stages_dto,
                    durationMs=run.duration_ms,
                    createdAt=_iso(run.created_at),
                )
            )

        latest_draft_run = next((r for r in run_dtos if r.targetKind == "draft"), None)
        if latest_draft_run is not None:
            if latest_draft_run.isStale:
                status: VerificationStatus = "STALE"
            elif latest_draft_run.ok:
                status = "PASSED"
            else:
                status = "FAILED"
        elif not run_dtos:
            status = "UNTESTED"
        else:
            latest_any = run_dtos[0]
            if latest_any.specSha256 != current_spec_sha or latest_any.samplesFingerprint != current_samples_fp:
                status = "STALE"
            elif latest_any.ok:
                status = "PASSED"
            else:
                status = "FAILED"

        return status, run_dtos

    def _build_project_summary(
        self,
        session: Session,
        project: Project,
        website: Website,
        source: SourceModel,
        verification_status: VerificationStatus,
    ) -> ProjectSummary:
        current_ver_num: int | None = None
        if source.current_version_id:
            rs = session.get(RuleSet, source.current_version_id)
            if rs is not None:
                current_ver_num = rs.version
        origin_row = session.get(ProjectCommunityOrigin, project.id)
        origin_dto = (
            CommunityOriginSummary(
                entryId=origin_row.community_entry_id,
                revision=origin_row.community_revision,
                specSha256=origin_row.community_spec_sha256,
                name=origin_row.community_name,
                contributor=origin_row.community_contributor,
                license=origin_row.community_license,
                importedAt=_iso(origin_row.imported_at),
            )
            if origin_row is not None
            else None
        )
        return ProjectSummary(
            projectId=project.id,
            websiteId=website.id,
            sourceId=source.id,
            name=project.name,
            kind="novel",
            baseUrl=website.base_url,
            fetchStrategy=website.fetch_strategy,
            revision=project.revision,
            currentVersionId=source.current_version_id,
            currentVersionNumber=current_ver_num,
            verificationStatus=verification_status,
            communityOrigin=origin_dto,
            createdAt=_iso(project.created_at),
            updatedAt=_iso(project.updated_at),
        )

    def create_project(self, req: CreateProjectRequest) -> ProjectDetailResponse:
        clean_base = _validate_https_base_url(req.baseUrl)
        now = _utc_now()
        project_id = str(uuid.uuid4())
        website_id = str(uuid.uuid4())
        source_id = str(uuid.uuid4())

        if req.initialSpec is not None:
            draft_spec = dict(req.initialSpec)
            draft_spec.setdefault("schemaVersion", 1)
            draft_spec["id"] = source_id
            draft_spec.setdefault("kind", "novel")
            draft_spec.setdefault("name", req.name)
            draft_spec.setdefault("baseUrl", clean_base)
        else:
            draft_spec = _default_draft_spec(source_id, req.name, clean_base)

        with self._session_factory() as session:
            project = Project(
                id=project_id,
                name=req.name.strip(),
                kind="novel",
                revision=1,
                created_at=now,
                updated_at=now,
            )
            website = Website(
                id=website_id,
                project_id=project_id,
                base_url=clean_base,
                fetch_strategy=req.fetchStrategy,
                created_at=now,
            )
            source = SourceModel(
                id=source_id,
                project_id=project_id,
                website_id=website_id,
                current_version_id=None,
                draft_spec_json=json.dumps(draft_spec, ensure_ascii=False),
                draft_samples_json="{}",
                draft_updated_at=now,
                created_at=now,
            )
            session.add_all([project, website, source])
            session.commit()

        return self.get_project_detail(project_id)

    def list_projects(self) -> list[ProjectSummary]:
        with self._session_factory() as session:
            projects = session.execute(select(Project).order_by(Project.updated_at.desc())).scalars().all()
            summaries: list[ProjectSummary] = []
            for project in projects:
                website = session.execute(select(Website).where(Website.project_id == project.id)).scalar_one_or_none()
                source = session.execute(select(SourceModel).where(SourceModel.project_id == project.id)).scalar_one_or_none()
                if website is None or source is None:
                    continue
                draft_spec, stage_snapshots = self._load_draft_spec_and_samples(session, project, website, source)
                status, _runs = self._compute_verification_and_runs(session, project, source, draft_spec, stage_snapshots)
                summaries.append(self._build_project_summary(session, project, website, source, status))
            return summaries

    def get_project_detail(self, project_id: str) -> ProjectDetailResponse:
        with self._session_factory() as session:
            project, website, source = self._load_project_bundle(session, project_id)
            draft_spec, stage_snapshots = self._load_draft_spec_and_samples(session, project, website, source)
            validation = validate_source(draft_spec)
            status, run_dtos = self._compute_verification_and_runs(session, project, source, draft_spec, stage_snapshots)
            summary = self._build_project_summary(session, project, website, source, status)

            rule_sets = session.execute(
                select(RuleSet).where(RuleSet.source_id == source.id).order_by(RuleSet.version.desc())
            ).scalars().all()
            prov_map = self._load_provenance_map(session, [rs.id for rs in rule_sets])
            versions: list[RuleVersionSummary] = []
            for rs in rule_sets:
                links = session.execute(
                    select(RuleSetSample, PageSnapshot)
                    .join(PageSnapshot, RuleSetSample.snapshot_id == PageSnapshot.id)
                    .where(RuleSetSample.rule_set_id == rs.id)
                ).all()
                sample_refs = {link.stage: _snapshot_summary(snap) for link, snap in links}
                prov, restored_ver_num = prov_map.get(rs.id, (None, None))
                versions.append(
                    self._build_version_summary(
                        rs,
                        sample_refs=sample_refs,
                        provenance=prov,
                        restored_from_version=restored_ver_num,
                    )
                )

            candidates = session.execute(
                select(RuleCandidate)
                .where(RuleCandidate.project_id == project.id)
                .order_by(RuleCandidate.created_at.desc())
            ).scalars().all()
            candidate_dtos = [self._candidate_to_dto(c) for c in candidates]

            exports = session.execute(
                select(ExportRecord)
                .where(ExportRecord.project_id == project.id)
                .order_by(ExportRecord.created_at.desc())
            ).scalars().all()
            export_dtos: list[ExportRecordResponse] = []
            for exp in exports:
                exp_file = (self._exports_dir / exp.rel_path).resolve()
                content = exp_file.read_text(encoding="utf-8") if exp_file.is_file() else ""
                export_dtos.append(
                    ExportRecordResponse(
                        exportId=exp.id,
                        projectId=exp.project_id,
                        sourceId=exp.source_id,
                        ruleSetId=exp.rule_set_id,
                        adapterId=exp.adapter_id,
                        adapterVersion=exp.adapter_version,
                        targetVersion=exp.target_version,
                        filename=exp.filename,
                        sha256=exp.sha256,
                        content=content,
                        warnings=[Diagnostic.model_validate(w) for w in json.loads(exp.warnings_json)],
                        createdAt=_iso(exp.created_at),
                    )
                )

            repair_rows = session.execute(
                select(RepairRun)
                .where(RepairRun.project_id == project.id)
                .order_by(RepairRun.created_at.desc())
            ).scalars().all()
            repair_dtos = [self._repair_to_dto(session, r) for r in repair_rows]
            usage_summary, _ = self._load_model_calls_in_session(session, project.id)

            return ProjectDetailResponse(
                project=summary,
                draftSpec=draft_spec,
                draftValidation=validation.model_dump(mode="json"),
                stageSnapshots=stage_snapshots,
                versions=versions,
                latestTestRun=run_dtos[0] if run_dtos else None,
                testRuns=run_dtos,
                candidates=candidate_dtos,
                exports=export_dtos,
                repairs=repair_dtos,
                modelUsage=usage_summary,
            )

    def update_project(self, project_id: str, req: UpdateProjectRequest) -> ProjectDetailResponse:
        now = _utc_now()
        clean_base = _validate_https_base_url(req.baseUrl) if req.baseUrl is not None else None

        with self._session_factory() as session:
            project, website, source = self._load_project_bundle(session, project_id)
            new_name = req.name.strip() if req.name is not None else project.name

            stmt = (
                update(Project)
                .where(Project.id == project_id, Project.revision == req.expectedRevision)
                .values(name=new_name, revision=req.expectedRevision + 1, updated_at=now)
            )
            res = session.execute(stmt)
            if res.rowcount != 1:
                session.rollback()
                raise EngineAppError(
                    409,
                    "REVISION_CONFLICT",
                    f"Project '{project_id}' revision mismatch (expected {req.expectedRevision}). Reload and retry.",
                    field_path="expectedRevision",
                )

            if clean_base is not None:
                website.base_url = clean_base
            if req.fetchStrategy is not None:
                website.fetch_strategy = req.fetchStrategy
            if req.draftSpec is not None:
                source.draft_spec_json = json.dumps(req.draftSpec, ensure_ascii=False)
                source.draft_updated_at = now

            session.commit()

        return self.get_project_detail(project_id)

    async def acquire_capture_html(
        self,
        website_id: str,
        req: CaptureSnapshotRequest,
    ) -> tuple[str, str, str]:
        """Acquire raw HTML and verified page_url/input_kind according to capture mode."""
        page_url = req.pageUrl.strip()
        if req.mode == "manual":
            if req.html is None or not req.html.strip():
                raise EngineAppError(
                    422,
                    "EMPTY_HTML_SAMPLE",
                    "Manual snapshot capture requires non-empty HTML content.",
                    field_path="html",
                )
            origin, url_err, url_msg = parse_http_url_origin(page_url)
            if url_err is not None or origin is None:
                raise EngineAppError(422, url_err or "INVALID_URL", url_msg or "Invalid pageUrl.", field_path="pageUrl")
            html_text = req.html
            raw_bytes = html_text.encode("utf-8")
            if len(raw_bytes) > self._max_upload_bytes:
                raise EngineAppError(413, "PAYLOAD_TOO_LARGE", "Snapshot HTML exceeds max_upload_bytes.", field_path="html")
            computed_sha = hashlib.sha256(raw_bytes).hexdigest()
            if req.sha256 is not None and req.sha256.strip().lower() != computed_sha:
                raise EngineAppError(
                    422,
                    "SAMPLE_DIGEST_MISMATCH",
                    "Provided sha256 does not match HTML content.",
                    field_path="sha256",
                )
            if req.byteSize is not None and req.byteSize != len(raw_bytes):
                raise EngineAppError(
                    422,
                    "SAMPLE_SIZE_MISMATCH",
                    "Provided byteSize does not match HTML content.",
                    field_path="byteSize",
                )
            input_kind = "manual"
        elif req.mode == "http":
            fetched = await self._http_fetcher.fetch(page_url)
            page_url = fetched.final_url
            html_text = fetched.html
            input_kind = "http"
        else:
            fetched = await self._dynamic_fetcher.fetch(
                page_url,
                profile_id=f"site-{website_id[:16]}",
                wait_selector=req.waitSelector,
            )
            page_url = fetched.final_url
            html_text = fetched.html
            input_kind = "playwright"

        # Verify PageSample invariants (size, digest) before touching disk/DB
        PageSample(pageUrl=page_url, stage=req.stage, inputKind="memory", html=html_text)
        return page_url, html_text, input_kind

    def commit_captured_snapshot(
        self,
        website_id: str,
        req: CaptureSnapshotRequest,
        *,
        page_url: str,
        html_text: str,
        input_kind: str,
        pre_commit_hook: Callable[[Session], None] | None = None,
        on_before_commit: Callable[[Session, CaptureSnapshotResponse], None] | None = None,
    ) -> CaptureSnapshotResponse:
        """Atomically write snapshot to disk and bind it to project draft samples."""
        raw_bytes = html_text.encode("utf-8")
        snap_id = str(uuid.uuid4())
        rel_path = f"{website_id}/{req.stage}-{snap_id}.html"
        written_path, digest, byte_size = write_snapshot_atomic(self._snapshots_dir, rel_path, raw_bytes)

        now = _utc_now()
        try:
            with self._session_factory() as session:
                website = session.get(Website, website_id)
                if website is None:
                    raise EngineAppError(404, "WEBSITE_NOT_FOUND", f"Website '{website_id}' was not found.")
                project = session.get(Project, website.project_id)
                source = session.execute(select(SourceModel).where(SourceModel.website_id == website_id)).scalar_one_or_none()
                if project is None or source is None:
                    raise EngineAppError(404, "PROJECT_NOT_FOUND", "Associated project or source not found.")

                expected_rev = req.expectedRevision if req.expectedRevision is not None else project.revision
                res = session.execute(
                    update(Project)
                    .where(Project.id == project.id, Project.revision == expected_rev)
                    .values(revision=expected_rev + 1, updated_at=now)
                )
                if res.rowcount != 1:
                    raise EngineAppError(
                        409,
                        "REVISION_CONFLICT",
                        f"Project revision mismatch (expected {expected_rev}).",
                        field_path="expectedRevision",
                    )

                snap = PageSnapshot(
                    id=snap_id,
                    website_id=website_id,
                    stage=req.stage,
                    status="captured",
                    rel_path=rel_path,
                    sha256=digest,
                    byte_size=byte_size,
                    encoding="utf-8",
                    page_url=page_url,
                    input_kind=input_kind,
                    captured_at=now,
                )
                session.add(snap)
                session.flush()

                draft_samples: dict[str, str] = (
                    json.loads(source.draft_samples_json) if source.draft_samples_json else {}
                )
                draft_samples[req.stage] = snap_id
                source.draft_samples_json = json.dumps(draft_samples, ensure_ascii=False)
                source.draft_updated_at = now
                session.flush()

                new_revision = expected_rev + 1
                summary = _snapshot_summary(snap)
                draft_spec, stage_snapshots = self._load_draft_spec_and_samples(session, project, website, source)
                verification, _ = self._compute_verification_and_runs(
                    session, project, source, draft_spec, stage_snapshots
                )
                cap_resp = CaptureSnapshotResponse(
                    projectRevision=new_revision,
                    snapshot=summary,
                    verificationStatus=verification,
                )

                if pre_commit_hook is not None:
                    pre_commit_hook(session)
                if on_before_commit is not None:
                    on_before_commit(session, cap_resp)

                session.commit()
                return cap_resp
        except BaseException:
            written_path.unlink(missing_ok=True)
            raise

    async def capture_snapshot(self, website_id: str, req: CaptureSnapshotRequest) -> CaptureSnapshotResponse:
        page_url, html_text, input_kind = await self.acquire_capture_html(website_id, req)
        return self.commit_captured_snapshot(
            website_id,
            req,
            page_url=page_url,
            html_text=html_text,
            input_kind=input_kind,
        )

    def get_snapshot(self, snapshot_id: str) -> SnapshotContentResponse:
        with self._session_factory() as session:
            snap = session.get(PageSnapshot, snapshot_id)
            if snap is None:
                raise EngineAppError(404, "SNAPSHOT_NOT_FOUND", f"Snapshot '{snapshot_id}' was not found.")
            html = read_snapshot_verified(self._snapshots_dir, snap.rel_path, snap.sha256)
            return SnapshotContentResponse(snapshot=_snapshot_summary(snap), html=html)

    def get_snapshot_dom_tree(self, snapshot_id: str) -> SnapshotDomTreeResponse:
        with self._session_factory() as session:
            snap = session.get(PageSnapshot, snapshot_id)
            if snap is None:
                raise EngineAppError(404, "SNAPSHOT_NOT_FOUND", f"Snapshot '{snapshot_id}' was not found.")
            html = read_snapshot_verified(self._snapshots_dir, snap.rel_path, snap.sha256)
            summary = _snapshot_summary(snap)
        try:
            tree = build_dom_tree(html)
        except ValueError as exc:
            raise EngineAppError(422, "DOM_BUDGET_EXCEEDED", str(exc), field_path="snapshot") from exc
        return SnapshotDomTreeResponse(
            snapshot=summary,
            totalElements=tree.totalElements,
            truncated=tree.truncated,
            root=tree.root,
        )

    def debug_stage(self, project_id: str, req: StageDebugRequest) -> StageDebugResponse:
        with self._session_factory() as session:
            project, website, source = self._load_project_bundle(session, project_id)
            if req.ruleSetId is not None:
                if req.snapshotId is not None or req.spec is not None:
                    raise EngineAppError(
                        422,
                        "IMMUTABLE_VERSION_BINDING",
                        "Historical rule versions always debug against their immutable spec and bound snapshot.",
                        field_path="ruleSetId",
                    )
                rs = session.get(RuleSet, req.ruleSetId)
                if rs is None or rs.source_id != source.id:
                    raise EngineAppError(404, "RULE_VERSION_NOT_FOUND", f"Rule version '{req.ruleSetId}' not found.")
                target_spec_raw = json.loads(rs.spec_json)
                target_kind: Literal["draft", "version"] = "version"  # type: ignore[name-defined]
                target_version_number: int | None = rs.version
                stage_snapshots, bound_samples = self._load_version_stage_samples(session, rs)
                snap_summary = stage_snapshots[req.stage]
                sample = bound_samples[req.stage]
            else:
                draft_spec, stage_snapshots = self._load_draft_spec_and_samples(session, project, website, source)
                target_spec_raw = req.spec if req.spec is not None else draft_spec
                target_kind = "draft"
                target_version_number = None
                if req.snapshotId is not None:
                    snap = session.get(PageSnapshot, req.snapshotId)
                    if snap is None or snap.website_id != website.id:
                        raise EngineAppError(
                            404,
                            "SNAPSHOT_NOT_FOUND",
                            f"Snapshot '{req.snapshotId}' was not found for this project.",
                            field_path="snapshotId",
                        )
                    html = read_snapshot_verified(self._snapshots_dir, snap.rel_path, snap.sha256)
                    snap_summary = _snapshot_summary(snap)
                    sample = PageSample(
                        pageUrl=snap.page_url,
                        stage=req.stage,
                        inputKind="memory",
                        html=html,
                        sha256=snap.sha256,
                        byteSize=snap.byte_size,
                        capturedAt=snap.captured_at,
                    )
                else:
                    if req.stage not in stage_snapshots:
                        raise EngineAppError(
                            422,
                            "MISSING_STAGE_SAMPLE",
                            f"Stage '{req.stage}' has no bound HTML snapshot.",
                            field_path=f"samples.{req.stage}",
                        )
                    snap_summary = stage_snapshots[req.stage]
                    bound = self._load_bound_page_samples(session, {req.stage: snap_summary}, strict=True)
                    sample = bound[req.stage]

        validation = validate_source(target_spec_raw)
        if not validation.valid or validation.spec is None:
            first = validation.diagnostics[0] if validation.diagnostics else None
            raise EngineAppError(
                422,
                first.code if first else "INVALID_SOURCE_SPEC",
                first.message if first else "SourceSpec failed validation.",
                field_path=first.fieldPath if first else "spec",
            )

        debug_res = preview_stage_with_hits(validation.spec, req.stage, sample)
        return StageDebugResponse(
            targetKind=target_kind,
            ruleSetId=req.ruleSetId,
            targetVersionNumber=target_version_number,
            stage=req.stage,
            snapshot=snap_summary,
            ok=debug_res.ok,
            matchCount=debug_res.matchCount,
            missingFields=debug_res.missingFields,
            extracted=debug_res.extracted,
            fieldHits=debug_res.fieldHits,
            diagnostics=debug_res.diagnostics,
            failureSummary=debug_res.failureSummary,
            durationMs=debug_res.durationMs,
        )

    def compare_versions(self, source_id: str, left: str, right: str) -> VersionCompareResponse:
        with self._session_factory() as session:
            source = session.get(SourceModel, source_id)
            if source is None:
                raise EngineAppError(404, "SOURCE_NOT_FOUND", f"Source '{source_id}' was not found.")
            project, website, _ = self._load_project_bundle(session, source.project_id)
            draft_spec, draft_samples = self._load_draft_spec_and_samples(session, project, website, source)
            _status, run_dtos = self._compute_verification_and_runs(session, project, source, draft_spec, draft_samples)

            def _resolve_target(target_ref: str) -> tuple[str, str | None, dict[str, Any], dict[str, StageSnapshotSummary], TestRunResponse | None]:
                if target_ref == "draft":
                    latest = next((r for r in run_dtos if r.targetKind == "draft"), None)
                    return "当前草稿 (draft)", None, draft_spec, draft_samples, latest
                rs = session.get(RuleSet, target_ref)
                if rs is None or rs.source_id != source_id:
                    raise EngineAppError(404, "RULE_VERSION_NOT_FOUND", f"Rule version '{target_ref}' not found.")
                links = session.execute(
                    select(RuleSetSample, PageSnapshot)
                    .join(PageSnapshot, RuleSetSample.snapshot_id == PageSnapshot.id)
                    .where(RuleSetSample.rule_set_id == rs.id)
                ).all()
                sample_refs = {link.stage: _snapshot_summary(snap) for link, snap in links}
                latest = next((r for r in run_dtos if r.ruleSetId == rs.id), None)
                return f"正式版本 v{rs.version}", rs.id, json.loads(rs.spec_json), sample_refs, latest

            left_label, left_vid, left_spec, left_samples, left_run = _resolve_target(left)
            right_label, right_vid, right_spec, right_samples, right_run = _resolve_target(right)

            spec_diff = [SpecDiffEntry.model_validate(d) for d in compute_spec_diff(left_spec, right_spec)]
            sample_diff: list[SampleDiffEntry] = []
            for st in STAGES:
                l_snap = left_samples.get(st)
                r_snap = right_samples.get(st)
                if l_snap is None and r_snap is None:
                    continue
                if l_snap is None and r_snap is not None:
                    ctype = "added"
                elif l_snap is not None and r_snap is None:
                    ctype = "removed"
                elif l_snap is not None and r_snap is not None and l_snap.snapshotId == r_snap.snapshotId:
                    ctype = "unchanged"
                else:
                    ctype = "modified"
                sample_diff.append(SampleDiffEntry(stage=st, changeType=ctype, left=l_snap, right=r_snap))

            return VersionCompareResponse(
                sourceId=source_id,
                leftLabel=left_label,
                rightLabel=right_label,
                leftVersionId=left_vid,
                rightVersionId=right_vid,
                leftSpecSha256=canonical_spec_sha256(left_spec),
                rightSpecSha256=canonical_spec_sha256(right_spec),
                leftSampleRefs=left_samples,
                rightSampleRefs=right_samples,
                specDiff=spec_diff,
                sampleDiff=sample_diff,
                leftLatestRun=left_run,
                rightLatestRun=right_run,
            )

    def check_adapter_compatibility(self, adapter_id: str, req: AdapterCheckRequest) -> AdapterCheckResult:
        adapter = self._adapter_registry.get(adapter_id)
        if adapter is None:
            raise EngineAppError(404, "ADAPTER_NOT_FOUND", f"Adapter '{adapter_id}' is not registered.")
        target_version = req.targetVersion or adapter.capabilities().targetVersions[0]

        if req.spec is not None:
            raw_spec = req.spec
        elif req.sourceId is not None:
            with self._session_factory() as session:
                source = session.get(SourceModel, req.sourceId)
                if source is None:
                    raise EngineAppError(404, "SOURCE_NOT_FOUND", f"Source '{req.sourceId}' was not found.")
                project = session.get(Project, source.project_id)
                website = session.get(Website, source.website_id)
                if project is None or website is None:
                    raise EngineAppError(500, "PROJECT_CORRUPTED", "Source missing project or website.")
                if req.versionId is not None:
                    rs = session.get(RuleSet, req.versionId)
                    if rs is None or rs.source_id != req.sourceId:
                        raise EngineAppError(404, "RULE_VERSION_NOT_FOUND", f"Rule version '{req.versionId}' not found.")
                    raw_spec = json.loads(rs.spec_json)
                elif source.current_version_id is not None:
                    rs = session.get(RuleSet, source.current_version_id)
                    if rs is None:
                        raise EngineAppError(404, "RULE_VERSION_NOT_FOUND", "Current rule version missing.")
                    raw_spec = json.loads(rs.spec_json)
                else:
                    raw_spec, _ = self._load_draft_spec_and_samples(session, project, website, source)
        else:
            raise EngineAppError(422, "MISSING_SPEC_OR_SOURCE", "Provide either 'spec' or 'sourceId' to check compatibility.")

        validation = validate_source(raw_spec)
        if not validation.valid or validation.spec is None:
            return AdapterCheckResult(
                ok=False,
                adapterId=adapter_id,
                targetVersion=target_version,
                diagnostics=validation.diagnostics,
            )
        return adapter.check(validation.spec, target_version)

    def _load_bound_page_samples(
        self,
        session: Session,
        stage_snapshots: dict[str, StageSnapshotSummary],
        *,
        strict: bool = False,
    ) -> dict[StageName, PageSample]:
        samples: dict[StageName, PageSample] = {}
        for stage in STAGES:
            summary = stage_snapshots.get(stage)
            if summary is None:
                continue
            snap = session.get(PageSnapshot, summary.snapshotId)
            if snap is None:
                if strict:
                    raise EngineAppError(
                        422,
                        "SNAPSHOT_UNAVAILABLE",
                        f"Bound snapshot '{summary.snapshotId}' for stage '{stage}' was not found.",
                        field_path=f"samples.{stage}",
                    )
                continue
            try:
                html = read_snapshot_verified(self._snapshots_dir, snap.rel_path, snap.sha256)
            except (FileNotFoundError, ValueError) as exc:
                if strict:
                    raise EngineAppError(
                        422,
                        "SNAPSHOT_UNAVAILABLE",
                        f"Bound snapshot '{summary.snapshotId}' for stage '{stage}' is unavailable: {exc}",
                        field_path=f"samples.{stage}",
                    ) from exc
                continue
            samples[stage] = PageSample(
                pageUrl=snap.page_url,
                stage=stage,
                inputKind="memory",
                html=html,
                sha256=snap.sha256,
                byteSize=snap.byte_size,
                capturedAt=snap.captured_at,
            )
        return samples

    def _load_version_stage_samples(
        self,
        session: Session,
        rs: RuleSet,
    ) -> tuple[dict[str, StageSnapshotSummary], dict[StageName, PageSample]]:
        rows = session.execute(
            select(RuleSetSample).where(RuleSetSample.rule_set_id == rs.id)
        ).scalars().all()
        by_stage = {row.stage: row.snapshot_id for row in rows}
        missing = [s for s in STAGES if s not in by_stage]
        if missing:
            raise EngineAppError(
                422,
                "VERSION_MISSING_BOUND_SAMPLES",
                f"Rule version v{rs.version} is missing bound snapshot(s) for stage(s): {', '.join(missing)}.",
                field_path=f"ruleSet.samples.{missing[0]}",
            )

        stage_snapshots: dict[str, StageSnapshotSummary] = {}
        bound_samples: dict[StageName, PageSample] = {}
        for stage in STAGES:
            snap_id = by_stage[stage]
            snap = session.get(PageSnapshot, snap_id)
            if snap is None:
                raise EngineAppError(
                    422,
                    "VERSION_SNAPSHOT_UNAVAILABLE",
                    f"Bound snapshot '{snap_id}' for version v{rs.version} stage '{stage}' was not found.",
                    field_path=f"ruleSet.samples.{stage}",
                )
            try:
                html = read_snapshot_verified(self._snapshots_dir, snap.rel_path, snap.sha256)
            except (FileNotFoundError, ValueError) as exc:
                raise EngineAppError(
                    422,
                    "VERSION_SNAPSHOT_UNAVAILABLE",
                    f"Bound snapshot '{snap_id}' for version v{rs.version} stage '{stage}' is unavailable: {exc}",
                    field_path=f"ruleSet.samples.{stage}",
                ) from exc

            stage_snapshots[stage] = _snapshot_summary(snap)
            bound_samples[stage] = PageSample(
                pageUrl=snap.page_url,
                stage=stage,
                inputKind="memory",
                html=html,
                sha256=snap.sha256,
                byteSize=snap.byte_size,
                capturedAt=snap.captured_at,
            )
        return stage_snapshots, bound_samples

    def run_chain_test(self, req: RunChainTestRequest) -> TestRunResponse:
        started = time.monotonic()
        with self._session_factory() as session:
            project, website, source = self._load_project_bundle(session, req.projectId)

            if req.ruleSetId is not None:
                rs = session.get(RuleSet, req.ruleSetId)
                if rs is None or rs.source_id != source.id:
                    raise EngineAppError(404, "RULE_VERSION_NOT_FOUND", f"Rule version '{req.ruleSetId}' not found.")
                target_spec_raw = json.loads(rs.spec_json)
                target_kind = "version"
                target_version_number: int | None = rs.version
                stage_snapshots, bound_samples = self._load_version_stage_samples(session, rs)
            else:
                target_spec_raw, stage_snapshots = self._load_draft_spec_and_samples(session, project, website, source)
                target_kind = "draft"
                target_version_number = None
                missing_stages = [s for s in STAGES if s not in stage_snapshots]
                if missing_stages:
                    raise EngineAppError(
                        422,
                        "MISSING_STAGE_SAMPLES",
                        f"Missing stage samples required for 4-stage chain test: {', '.join(missing_stages)}.",
                        field_path=f"samples.{missing_stages[0]}",
                    )
                bound_samples = self._load_bound_page_samples(session, stage_snapshots, strict=True)

            validation = validate_source(target_spec_raw)
            if not validation.valid or validation.spec is None:
                first = validation.diagnostics[0] if validation.diagnostics else None
                raise EngineAppError(
                    422,
                    first.code if first else "INVALID_SOURCE_SPEC",
                    first.message if first else "SourceSpec failed validation.",
                    field_path=first.fieldPath if first else "spec",
                )

            chain_res = test_chain_by_stage(
                validation.spec,
                bound_samples,
                keyword=req.keyword,
                assertions=req.assertions,
            )
            for stage_name, st_res in chain_res.stages.items():
                expected_snap = stage_snapshots.get(stage_name)
                if expected_snap is None:
                    raise EngineAppError(500, "SNAPSHOT_BINDING_MISMATCH", f"Missing snapshot summary for stage '{stage_name}'.")
                if (
                    st_res.sampleSummary.get("sha256") != expected_snap.sha256
                    or st_res.sampleSummary.get("pageUrl") != expected_snap.pageUrl
                ):
                    raise EngineAppError(
                        500,
                        "SNAPSHOT_BINDING_MISMATCH",
                        f"Executed stage '{stage_name}' snapshot digest/URL did not match bound snapshot '{expected_snap.snapshotId}'.",
                    )
            elapsed_ms = int((time.monotonic() - started) * 1000)

            run_id = str(uuid.uuid4())
            spec_sha = canonical_spec_sha256(target_spec_raw)
            samples_fp = self._samples_fingerprint_from_summaries(stage_snapshots)
            sample_refs_dict = {k: v.model_dump() for k, v in stage_snapshots.items()}
            stage_snapshot_ids = {k: v.snapshotId for k, v in stage_snapshots.items()}
            now = _utc_now()

            run_row = TestRun(
                id=run_id,
                project_id=project.id,
                source_id=source.id,
                rule_set_id=req.ruleSetId,
                keyword=req.keyword,
                rendered_search_url=chain_res.renderedSearchUrl,
                spec_sha256=spec_sha,
                samples_fingerprint=samples_fp,
                sample_refs_json=json.dumps(sample_refs_dict, ensure_ascii=False),
                assertions_json=req.assertions.model_dump_json() if req.assertions else None,
                ok=chain_res.ok,
                diagnostics_json=json.dumps([d.model_dump() for d in chain_res.diagnostics], ensure_ascii=False),
                duration_ms=elapsed_ms,
                created_at=now,
            )
            session.add(run_row)
            session.flush()

            stages_dto: dict[str, StageTestResultDto] = {}
            for stage_name, st_res in chain_res.stages.items():
                snap_id = stage_snapshot_ids.get(stage_name)
                sample_summary = dict(st_res.sampleSummary)
                if snap_id is not None:
                    sample_summary["snapshotId"] = snap_id
                stage_dur = st_res.durationMs
                res_row = TestResult(
                    id=str(uuid.uuid4()),
                    test_run_id=run_id,
                    stage=stage_name,
                    ok=st_res.ok,
                    match_count=st_res.matchCount,
                    missing_fields_json=json.dumps(st_res.missingFields, ensure_ascii=False),
                    extracted_summary_json=json.dumps(st_res.extracted, ensure_ascii=False),
                    diagnostics_json=json.dumps([d.model_dump() for d in st_res.diagnostics], ensure_ascii=False),
                    sample_summary_json=json.dumps(sample_summary, ensure_ascii=False),
                    duration_ms=stage_dur,
                )
                session.add(res_row)
                stages_dto[stage_name] = StageTestResultDto(
                    stage=stage_name,
                    ok=st_res.ok,
                    matchCount=st_res.matchCount,
                    missingFields=st_res.missingFields,
                    extracted=st_res.extracted,
                    diagnostics=st_res.diagnostics,
                    sampleSummary=sample_summary,
                    snapshotId=snap_id,
                    durationMs=stage_dur,
                )

            session.commit()

            return TestRunResponse(
                runId=run_id,
                projectId=project.id,
                sourceId=source.id,
                ruleSetId=req.ruleSetId,
                targetKind=target_kind,  # type: ignore[arg-type]
                targetVersionNumber=target_version_number,
                keyword=req.keyword,
                renderedSearchUrl=chain_res.renderedSearchUrl,
                ok=chain_res.ok,
                isStale=False,
                staleReasons=[],
                specSha256=spec_sha,
                samplesFingerprint=samples_fp,
                stageSnapshotIds=stage_snapshot_ids,
                sampleRefs=stage_snapshots,
                assertions=req.assertions,
                diagnostics=chain_res.diagnostics,
                stages=stages_dto,
                durationMs=elapsed_ms,
                createdAt=_iso(now),
            )

    def get_test_run(self, run_id: str) -> TestRunResponse:
        with self._session_factory() as session:
            run = session.get(TestRun, run_id)
            if run is None:
                raise EngineAppError(404, "TEST_RUN_NOT_FOUND", f"Test run '{run_id}' was not found.")
            project, website, source = self._load_project_bundle(session, run.project_id)
            draft_spec, stage_snapshots = self._load_draft_spec_and_samples(session, project, website, source)
            _status, run_dtos = self._compute_verification_and_runs(session, project, source, draft_spec, stage_snapshots)
            for item in run_dtos:
                if item.runId == run_id:
                    return item
            raise EngineAppError(404, "TEST_RUN_NOT_FOUND", f"Test run '{run_id}' was not found.")

    def list_versions(self, source_id: str) -> list[RuleVersionSummary]:
        with self._session_factory() as session:
            source = session.get(SourceModel, source_id)
            if source is None:
                raise EngineAppError(404, "SOURCE_NOT_FOUND", f"Source '{source_id}' was not found.")
            rule_sets = session.execute(
                select(RuleSet).where(RuleSet.source_id == source_id).order_by(RuleSet.version.desc())
            ).scalars().all()
            prov_map = self._load_provenance_map(session, [rs.id for rs in rule_sets])
            out: list[RuleVersionSummary] = []
            for rs in rule_sets:
                links = session.execute(
                    select(RuleSetSample, PageSnapshot)
                    .join(PageSnapshot, RuleSetSample.snapshot_id == PageSnapshot.id)
                    .where(RuleSetSample.rule_set_id == rs.id)
                ).all()
                prov, restored_ver_num = prov_map.get(rs.id, (None, None))
                out.append(
                    self._build_version_summary(
                        rs,
                        sample_refs={link.stage: _snapshot_summary(snap) for link, snap in links},
                        provenance=prov,
                        restored_from_version=restored_ver_num,
                    )
                )
            return out

    def create_rule_version(self, source_id: str, req: CreateRuleVersionRequest) -> RuleVersionSummary:
        now = _utc_now()
        with self._session_factory() as session:
            source = session.get(SourceModel, source_id)
            if source is None:
                raise EngineAppError(404, "SOURCE_NOT_FOUND", f"Source '{source_id}' was not found.")
            project = session.get(Project, source.project_id)
            website = session.get(Website, source.website_id)
            if project is None or website is None:
                raise EngineAppError(500, "PROJECT_CORRUPTED", "Source missing project or website.")

            draft_spec, stage_snapshots = self._load_draft_spec_and_samples(session, project, website, source)
            target_spec = req.spec if req.spec is not None else draft_spec
            validation = validate_source(target_spec)
            if not validation.valid or validation.spec is None:
                first = validation.diagnostics[0] if validation.diagnostics else None
                raise EngineAppError(
                    422,
                    first.code if first else "INVALID_SOURCE_SPEC",
                    first.message if first else "SourceSpec failed validation.",
                    field_path=first.fieldPath if first else "spec",
                )

            if req.expectedParentVersionId is not None and source.current_version_id != req.expectedParentVersionId:
                raise EngineAppError(
                    409,
                    "VERSION_CONFLICT",
                    "Source current version changed concurrently. Reload versions before saving.",
                    field_path="expectedParentVersionId",
                )

            if req.expectedRevision is not None:
                rev_res = session.execute(
                    update(Project)
                    .where(Project.id == project.id, Project.revision == req.expectedRevision)
                    .values(revision=req.expectedRevision + 1, updated_at=now)
                )
                if rev_res.rowcount != 1:
                    session.rollback()
                    raise EngineAppError(
                        409,
                        "REVISION_CONFLICT",
                        f"Project revision mismatch (expected {req.expectedRevision}).",
                        field_path="expectedRevision",
                    )
            else:
                project.revision += 1
                project.updated_at = now

            max_ver = session.execute(
                select(func.coalesce(func.max(RuleSet.version), 0)).where(RuleSet.source_id == source_id)
            ).scalar_one()
            next_ver = int(max_ver) + 1
            rs_id = str(uuid.uuid4())
            parent_id = source.current_version_id

            canonical_spec = validation.spec.model_dump(mode="json", exclude_none=True)
            rs = RuleSet(
                id=rs_id,
                source_id=source_id,
                version=next_ver,
                schema_version=validation.spec.schemaVersion,
                spec_json=json.dumps(canonical_spec, ensure_ascii=False),
                parent_version_id=parent_id,
                origin=req.origin,
                created_at=now,
            )
            session.add(rs)
            session.flush()

            for st, snap_sum in stage_snapshots.items():
                session.add(RuleSetSample(rule_set_id=rs_id, stage=st, snapshot_id=snap_sum.snapshotId))

            prov_row: RuleSetProvenance | None = None
            if req.changeSummary:
                prov_row = RuleSetProvenance(
                    rule_set_id=rs_id,
                    source_repair_id=None,
                    restored_from_version_id=None,
                    change_summary=req.changeSummary.strip(),
                    created_at=now,
                )
                session.add(prov_row)

            cas_stmt = (
                update(SourceModel)
                .where(
                    SourceModel.id == source_id,
                    SourceModel.current_version_id == parent_id,
                )
                .values(
                    current_version_id=rs_id,
                    draft_spec_json=json.dumps(canonical_spec, ensure_ascii=False),
                    draft_updated_at=now,
                )
            )
            cas_res = session.execute(cas_stmt)
            if cas_res.rowcount != 1:
                session.rollback()
                raise EngineAppError(
                    409,
                    "VERSION_CONFLICT",
                    "Concurrent rule version save detected.",
                    field_path="expectedParentVersionId",
                )

            session.commit()
            return self._build_version_summary(
                rs,
                sample_refs=stage_snapshots,
                provenance=prov_row,
                restored_from_version=None,
            )

    def export_source(self, source_id: str, req: SourceExportRequest) -> ExportRecordResponse:
        adapter = self._adapter_registry.get(req.adapterId)
        if adapter is None:
            raise EngineAppError(404, "ADAPTER_NOT_FOUND", f"Adapter '{req.adapterId}' is not registered.")

        with self._session_factory() as session:
            source = session.get(SourceModel, source_id)
            if source is None:
                raise EngineAppError(404, "SOURCE_NOT_FOUND", f"Source '{source_id}' was not found.")
            project = session.get(Project, source.project_id)
            website = session.get(Website, source.website_id)
            if project is None or website is None:
                raise EngineAppError(500, "PROJECT_CORRUPTED", "Source missing project or website.")

            rule_set_id = req.versionId
            if req.versionId is not None:
                rs = session.get(RuleSet, req.versionId)
                if rs is None or rs.source_id != source_id:
                    raise EngineAppError(404, "RULE_VERSION_NOT_FOUND", f"Rule version '{req.versionId}' not found.")
                raw_spec = json.loads(rs.spec_json)
            elif req.spec is not None:
                raw_spec = req.spec
            elif source.current_version_id is not None:
                rs = session.get(RuleSet, source.current_version_id)
                if rs is None:
                    raise EngineAppError(404, "RULE_VERSION_NOT_FOUND", "Current rule version missing.")
                rule_set_id = rs.id
                raw_spec = json.loads(rs.spec_json)
            else:
                raw_spec, _ = self._load_draft_spec_and_samples(session, project, website, source)

            validation = validate_source(raw_spec)
            if not validation.valid or validation.spec is None:
                first = validation.diagnostics[0] if validation.diagnostics else None
                raise EngineAppError(
                    422,
                    first.code if first else "INVALID_SOURCE_SPEC",
                    first.message if first else "SourceSpec failed validation.",
                    field_path=first.fieldPath if first else "spec",
                )

            target_version = req.targetVersion or adapter.capabilities().targetVersions[0]
            try:
                artifact = adapter.export(validation.spec, target_version)
            except AdapterExportError as exc:
                errors = [d for d in exc.check_result.diagnostics if d.severity == "error"]
                first = errors[0] if errors else None
                summary = "; ".join(f"{d.fieldPath} ({d.code}): {d.message}" for d in errors) if errors else str(exc)
                raise EngineAppError(
                    422,
                    first.code if first else "ADAPTER_INCOMPATIBLE",
                    summary,
                    field_path=first.fieldPath if first else None,
                ) from exc

            export_id = str(uuid.uuid4())
            rel_path = f"{project.id}/{export_id}-{artifact.filename}"
            written_path, digest, _sz = write_export_atomic(
                self._exports_dir,
                rel_path,
                artifact.content.encode("utf-8"),
            )
            now = _utc_now()
            try:
                exp_row = ExportRecord(
                    id=export_id,
                    project_id=project.id,
                    source_id=source.id,
                    rule_set_id=rule_set_id,
                    adapter_id=artifact.adapterId,
                    adapter_version=artifact.adapterVersion,
                    target_version=artifact.targetVersion,
                    filename=artifact.filename,
                    rel_path=rel_path,
                    sha256=digest,
                    warnings_json=json.dumps([w.model_dump() for w in artifact.warnings], ensure_ascii=False),
                    created_at=now,
                )
                session.add(exp_row)
                session.commit()
            except Exception:
                written_path.unlink(missing_ok=True)
                raise

            return ExportRecordResponse(
                exportId=export_id,
                projectId=project.id,
                sourceId=source.id,
                ruleSetId=rule_set_id,
                adapterId=artifact.adapterId,
                adapterVersion=artifact.adapterVersion,
                targetVersion=artifact.targetVersion,
                filename=artifact.filename,
                mimeType=artifact.mimeType,
                sha256=digest,
                content=artifact.content,
                warnings=artifact.warnings,
                createdAt=_iso(now),
            )

    def _candidate_to_dto(self, row: RuleCandidate) -> RuleCandidateResponse:
        return RuleCandidateResponse(
            candidateId=row.id,
            projectId=row.project_id,
            sourceId=row.source_id,
            origin=row.origin,  # type: ignore[arg-type]
            providerId=row.provider_id,
            model=row.model,
            stage=row.stage,
            status=row.status,  # type: ignore[arg-type]
            baseRevision=row.base_revision,
            candidateSpec=json.loads(row.candidate_spec_json),
            diff=[SpecDiffEntry.model_validate(d) for d in json.loads(row.diff_json)],
            rationale=row.rationale,
            uncertainties=json.loads(row.uncertainties_json),
            diagnostics=[Diagnostic.model_validate(d) for d in json.loads(row.diagnostics_json)],
            schemaValid=row.schema_valid,
            sentPreview=json.loads(row.sent_preview_json) if row.sent_preview_json else None,
            createdAt=_iso(row.created_at),
            appliedAt=_iso(row.applied_at) if row.applied_at else None,
        )

    def analyze_heuristic(self, website_id: str, req: AnalyzeWebsiteRequest) -> RuleCandidateResponse:
        with self._session_factory() as session:
            website = session.get(Website, website_id)
            if website is None:
                raise EngineAppError(404, "WEBSITE_NOT_FOUND", f"Website '{website_id}' was not found.")
            project = session.get(Project, website.project_id)
            source = session.execute(select(SourceModel).where(SourceModel.website_id == website_id)).scalar_one_or_none()
            if project is None or source is None:
                raise EngineAppError(404, "PROJECT_NOT_FOUND", "Project or source not found.")

            draft_spec, stage_snapshots = self._load_draft_spec_and_samples(session, project, website, source)
            bound_samples = self._load_bound_page_samples(session, stage_snapshots)
            if req.stage != "all":
                selected_samples = {k: v for k, v in bound_samples.items() if k == req.stage}
            else:
                selected_samples = bound_samples

            if not selected_samples:
                raise EngineAppError(
                    422,
                    "NO_SAMPLES_FOR_ANALYSIS",
                    "Capture or paste at least one stage HTML sample before running heuristic analysis.",
                    field_path="stage",
                )

            result = suggest_full_spec(
                selected_samples,
                base_url=website.base_url,
                name=project.name,
                spec_id=source.id,
                base_spec=draft_spec,
            )

            cand_id = str(uuid.uuid4())
            now = _utc_now()
            row = RuleCandidate(
                id=cand_id,
                project_id=project.id,
                source_id=source.id,
                origin="heuristic",
                provider_id=None,
                model=None,
                stage=req.stage,
                status="REVIEW_REQUIRED",
                base_revision=project.revision,
                candidate_spec_json=json.dumps(result["candidateSpec"], ensure_ascii=False),
                diff_json=json.dumps(result["diff"], ensure_ascii=False),
                rationale=result["rationale"],
                uncertainties_json=json.dumps(result["uncertainties"], ensure_ascii=False),
                diagnostics_json=json.dumps(result["diagnostics"], ensure_ascii=False),
                schema_valid=bool(result["schemaValid"]),
                sent_preview_json=json.dumps({"stagePreviews": result["stagePreviews"]}, ensure_ascii=False),
                created_at=now,
                applied_at=None,
            )
            session.add(row)
            session.commit()
            return self._candidate_to_dto(row)

    # ---- Manual AI Provider & Task Bindings ----

    def _provider_to_dto(self, row: AiProvider) -> ProviderSummaryResponse:
        return ProviderSummaryResponse(
            providerId=row.id,
            name=row.name,
            kind="openai_compatible",
            endpoint=row.endpoint,
            defaultModel=row.default_model,
            credentialRef=row.credential_ref,
            credentialMode="session_memory",
            hasCredential=self._credential_store.get_secret(row.credential_ref) is not None,
            timeoutSeconds=row.timeout_seconds,
            enabled=row.enabled,
            createdAt=_iso(row.created_at),
            updatedAt=_iso(row.updated_at),
        )

    def _provider_config(self, row: AiProvider) -> ProviderConfig:
        return ProviderConfig(
            providerId=row.id,
            kind="openai_compatible",
            endpoint=row.endpoint,
            defaultModel=row.default_model,
            credentialRef=row.credential_ref,
            timeoutSeconds=row.timeout_seconds,
        )

    def list_providers(self) -> list[ProviderSummaryResponse]:
        with self._session_factory() as session:
            rows = session.execute(select(AiProvider).order_by(AiProvider.created_at.asc())).scalars().all()
            return [self._provider_to_dto(r) for r in rows]

    def upsert_provider(self, req: UpsertProviderRequest) -> ProviderSummaryResponse:
        clean_endpoint = validate_ai_provider_endpoint(req.endpoint)
        now = _utc_now()
        cred_ref = f"cred:{req.providerId}"
        if req.apiKey is not None and req.apiKey.strip() != "":
            self._credential_store.put_secret(cred_ref, req.apiKey.strip())

        with self._session_factory() as session:
            row = session.get(AiProvider, req.providerId)
            if row is None:
                row = AiProvider(
                    id=req.providerId,
                    name=req.name.strip(),
                    kind=req.kind,
                    endpoint=clean_endpoint,
                    default_model=req.defaultModel.strip(),
                    credential_ref=cred_ref,
                    timeout_seconds=req.timeoutSeconds,
                    enabled=req.enabled,
                    created_at=now,
                    updated_at=now,
                )
                session.add(row)
            else:
                row.name = req.name.strip()
                row.kind = req.kind
                row.endpoint = clean_endpoint
                row.default_model = req.defaultModel.strip()
                row.credential_ref = cred_ref
                row.timeout_seconds = req.timeoutSeconds
                row.enabled = req.enabled
                row.updated_at = now
            session.commit()
            return self._provider_to_dto(row)

    def delete_provider(self, provider_id: str) -> None:
        with self._session_factory() as session:
            row = session.get(AiProvider, provider_id)
            if row is None:
                raise EngineAppError(404, "PROVIDER_NOT_FOUND", f"AI provider '{provider_id}' not found.")
            cred_ref = row.credential_ref
            session.delete(row)
            session.commit()
        self._credential_store.delete_secret(cred_ref)

    async def validate_provider(self, provider_id: str):
        with self._session_factory() as session:
            row = session.get(AiProvider, provider_id)
            if row is None:
                raise EngineAppError(404, "PROVIDER_NOT_FOUND", f"AI provider '{provider_id}' not found.")
            cfg = self._provider_config(row)
        return await self._ai_provider.validate_connection(cfg)

    def list_bindings(self) -> list[TaskBindingResponse]:
        with self._session_factory() as session:
            rows = session.execute(select(ModelBinding)).scalars().all()
            return [
                TaskBindingResponse(
                    task=r.task,  # type: ignore[arg-type]
                    providerId=r.provider_id,
                    model=r.model,
                    updatedAt=_iso(r.updated_at),
                )
                for r in rows
            ]

    def upsert_binding(self, task: str, req: UpsertBindingRequest) -> TaskBindingResponse:
        if task not in ("rule_candidate", "rule_review", "rule_repair"):
            raise EngineAppError(422, "INVALID_AI_TASK", f"Unsupported AI task '{task}'.", field_path="task")
        now = _utc_now()
        with self._session_factory() as session:
            provider = session.get(AiProvider, req.providerId)
            if provider is None:
                raise EngineAppError(404, "PROVIDER_NOT_FOUND", f"AI provider '{req.providerId}' not found.")
            binding = session.get(ModelBinding, task)
            if binding is None:
                binding = ModelBinding(
                    task=task,
                    provider_id=req.providerId,
                    model=req.model.strip(),
                    updated_at=now,
                )
                session.add(binding)
            else:
                binding.provider_id = req.providerId
                binding.model = req.model.strip()
                binding.updated_at = now
            session.commit()
            return TaskBindingResponse(
                task=task,  # type: ignore[arg-type]
                providerId=binding.provider_id,
                model=binding.model,
                updatedAt=_iso(now),
            )

    def _resolve_provider_and_snippet(
        self,
        session: Session,
        *,
        project_id: str,
        stage: StageName,
        task: str,
        max_snippet_chars: int,
    ) -> tuple[Project, Website, SourceModel, dict[str, Any], PageSnapshot, str, AiProvider | None, str | None]:
        project, website, source = self._load_project_bundle(session, project_id)
        draft_spec, stage_snapshots = self._load_draft_spec_and_samples(session, project, website, source)
        snap_sum = stage_snapshots.get(stage)
        if snap_sum is None:
            raise EngineAppError(
                422,
                "MISSING_STAGE_SAMPLE",
                f"Stage '{stage}' has no captured HTML sample.",
                field_path=f"samples.{stage}",
            )
        snap = session.get(PageSnapshot, snap_sum.snapshotId)
        if snap is None:
            raise EngineAppError(404, "SNAPSHOT_NOT_FOUND", f"Snapshot '{snap_sum.snapshotId}' not found.")
        full_html = read_snapshot_verified(self._snapshots_dir, snap.rel_path, snap.sha256)
        snippet = full_html[:max_snippet_chars]

        binding = session.get(ModelBinding, task)
        provider: AiProvider | None = None
        model_name: str | None = None
        if binding is not None:
            provider = session.get(AiProvider, binding.provider_id)
            model_name = binding.model
        if provider is None:
            provider = session.execute(
                select(AiProvider).where(AiProvider.enabled.is_(True)).order_by(AiProvider.created_at.asc())
            ).scalars().first()
            if provider is not None and model_name is None:
                model_name = provider.default_model

        return project, website, source, draft_spec, snap, snippet, provider, model_name

    @staticmethod
    def _compute_ai_preview_fingerprint(
        *,
        project_id: str,
        project_revision: int,
        stage: StageName,
        task: str,
        snapshot_id: str,
        snapshot_sha256: str,
        page_url: str,
        max_snippet_chars: int,
        snippet: str,
        draft_spec: dict[str, Any],
        failure_context: str | None,
        provider_id: str | None,
        provider_endpoint: str | None,
        model_name: str | None,
    ) -> str:
        payload = {
            "projectId": project_id,
            "projectRevision": project_revision,
            "stage": stage,
            "task": task,
            "snapshotId": snapshot_id,
            "snapshotSha256": snapshot_sha256,
            "pageUrl": page_url,
            "maxSnippetChars": max_snippet_chars,
            "htmlSnippetSha256": hashlib.sha256(snippet.encode("utf-8")).hexdigest(),
            "draftSpecSha256": canonical_spec_sha256(draft_spec),
            "failureContext": failure_context or "",
            "providerId": provider_id or "",
            "providerEndpoint": provider_endpoint or "",
            "model": model_name or "",
        }
        canonical = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
        return hashlib.sha256(canonical.encode("utf-8")).hexdigest()

    def _prune_expired_previews(self) -> None:
        now_mono = time.monotonic()
        expired = [tok for tok, (_fp, exp) in self._ai_previews.items() if exp <= now_mono]
        for tok in expired:
            self._ai_previews.pop(tok, None)

    async def preview_ai_payload(self, req: PreviewGeneratePayloadRequest) -> PreviewGeneratePayloadResponse:
        with self._session_factory() as session:
            project, _w, _s, draft_spec, snap, snippet, provider, model_name = self._resolve_provider_and_snippet(
                session,
                project_id=req.projectId,
                stage=req.stage,
                task=req.task,
                max_snippet_chars=req.maxSnippetChars,
            )
            page_url = snap.page_url
            snap_id = snap.id
            snap_sha = snap.sha256
            project_rev = project.revision
            configured = bool(provider and provider.enabled and model_name)
            provider_id = provider.id if provider else None
            provider_endpoint = provider.endpoint if provider else None
            full_len = len(snippet)

        preview_digest = self._compute_ai_preview_fingerprint(
            project_id=req.projectId,
            project_revision=project_rev,
            stage=req.stage,
            task=req.task,
            snapshot_id=snap_id,
            snapshot_sha256=snap_sha,
            page_url=page_url,
            max_snippet_chars=req.maxSnippetChars,
            snippet=snippet,
            draft_spec=draft_spec,
            failure_context=req.failureContext,
            provider_id=provider_id,
            provider_endpoint=provider_endpoint,
            model_name=model_name,
        )

        self._prune_expired_previews()
        preview_token: str | None = None
        if configured:
            preview_token = secrets.token_urlsafe(24)
            self._ai_previews[preview_token] = (
                preview_digest,
                time.monotonic() + self._ai_preview_ttl_seconds,
            )

        est = await self._ai_provider.estimate_usage(
            GenerateRequest(
                task=req.task,
                stage=req.stage,
                pageUrl=page_url,
                htmlSnippet=snippet,
                currentSpec=draft_spec,
                failureContext=req.failureContext,
            )
        )
        return PreviewGeneratePayloadResponse(
            configured=configured,
            previewToken=preview_token,
            previewDigest=preview_digest,
            projectId=req.projectId,
            projectRevision=project_rev,
            task=req.task,
            providerId=provider_id,
            providerEndpoint=provider_endpoint,
            model=model_name,
            stage=req.stage,
            snapshotId=snap_id,
            snapshotSha256=snap_sha,
            pageUrl=page_url,
            htmlSnippet=snippet,
            currentSpec=draft_spec,
            failureContext=req.failureContext,
            snippetChars=full_len,
            snippetBytes=len(snippet.encode("utf-8")),
            estimatedPromptTokens=est.promptTokens,
            truncated=len(snippet) >= req.maxSnippetChars,
        )

    @dataclass(slots=True)
    class PreparedAiGeneration:
        project_id: str
        source_id: str
        base_revision: int
        stage: StageName
        task: str
        cfg: ProviderConfig
        model_name: str
        page_url: str
        snap_id: str
        snap_sha: str
        snippet: str
        draft_spec: dict[str, Any]
        current_digest: str
        gen_req: GenerateRequest

    def prepare_ai_generation(
        self,
        req: GenerateCandidateRequest,
        *,
        consume_token: bool = False,
    ) -> PreparedAiGeneration:
        if not req.userConfirmedSend:
            raise EngineAppError(
                422,
                "AI_SEND_CONFIRMATION_REQUIRED",
                "Model invocation requires explicit user confirmation after previewing the HTML snippet.",
                field_path="userConfirmedSend",
            )

        self._prune_expired_previews()

        with self._session_factory() as session:
            project, _w, source, draft_spec, snap, snippet, provider, model_name = self._resolve_provider_and_snippet(
                session,
                project_id=req.projectId,
                stage=req.stage,
                task=req.task,
                max_snippet_chars=req.maxSnippetChars,
            )
            if provider is None or not provider.enabled or not model_name:
                raise EngineAppError(
                    422,
                    "AI_PROVIDER_NOT_CONFIGURED",
                    "No enabled AI provider or model binding is configured. You can continue editing manually.",
                    field_path="providerId",
                )

            if not req.previewToken:
                raise EngineAppError(
                    422,
                    "AI_PREVIEW_REQUIRED",
                    "Preview the payload before confirming AI generation.",
                    field_path="previewToken",
                )

            preview_entry = self._ai_previews.get(req.previewToken)
            if preview_entry is None:
                raise EngineAppError(
                    409,
                    "AI_PREVIEW_STALE",
                    "Preview token is missing or expired. Please preview the payload again.",
                    field_path="previewToken",
                )
            stored_digest, expires_at = preview_entry
            if expires_at <= time.monotonic():
                self._ai_previews.pop(req.previewToken, None)
                raise EngineAppError(
                    409,
                    "AI_PREVIEW_STALE",
                    "Preview token expired. Please preview the payload again.",
                    field_path="previewToken",
                )

            current_digest = self._compute_ai_preview_fingerprint(
                project_id=req.projectId,
                project_revision=project.revision,
                stage=req.stage,
                task=req.task,
                snapshot_id=snap.id,
                snapshot_sha256=snap.sha256,
                page_url=snap.page_url,
                max_snippet_chars=req.maxSnippetChars,
                snippet=snippet,
                draft_spec=draft_spec,
                failure_context=req.failureContext,
                provider_id=provider.id,
                provider_endpoint=provider.endpoint,
                model_name=model_name,
            )
            if current_digest != stored_digest:
                raise EngineAppError(
                    409,
                    "AI_PREVIEW_STALE",
                    "Preview no longer matches current project, stage, snapshot, draft rules, or provider target. Please preview again.",
                    field_path="previewToken",
                )

            if consume_token:
                self._ai_previews.pop(req.previewToken, None)

            cfg = self._provider_config(provider)
            gen_req = GenerateRequest(
                task=req.task,
                stage=req.stage,
                pageUrl=snap.page_url,
                htmlSnippet=snippet,
                currentSpec=draft_spec,
                failureContext=req.failureContext,
            )
            return WorkbenchService.PreparedAiGeneration(
                project_id=project.id,
                source_id=source.id,
                base_revision=project.revision,
                stage=req.stage,
                task=req.task,
                cfg=cfg,
                model_name=model_name,
                page_url=snap.page_url,
                snap_id=snap.id,
                snap_sha=snap.sha256,
                snippet=snippet,
                draft_spec=draft_spec,
                current_digest=current_digest,
                gen_req=gen_req,
            )

    def persist_ai_generation_result(
        self,
        prepared: PreparedAiGeneration,
        resp: Any,
        *,
        pre_commit_hook: Callable[[Session], None] | None = None,
        on_before_commit: Callable[[Session, GenerateCandidateResponse], None] | None = None,
    ) -> GenerateCandidateResponse:
        safe_err_msg = self._ai_provider.redact(resp.errorMessage) if resp.errorMessage else None
        now = _utc_now()
        with self._session_factory() as session:
            call_row = ModelCall(
                id=str(uuid.uuid4()),
                project_id=prepared.project_id,
                provider_id=prepared.cfg.providerId,
                task=prepared.task,
                model=prepared.model_name,
                stage=prepared.stage,
                status="SUCCEEDED" if resp.ok else "FAILED",
                prompt_tokens=resp.usage.promptTokens,
                completion_tokens=resp.usage.completionTokens,
                total_tokens=resp.usage.totalTokens,
                latency_ms=resp.usage.latencyMs,
                error_code=resp.errorCode,
                error_message=safe_err_msg,
                created_at=now,
            )
            session.add(call_row)

            candidate_dto: RuleCandidateResponse | None = None
            if resp.ok and resp.candidateSpec is not None:
                validation = validate_source(resp.candidateSpec)
                diff = compute_spec_diff(prepared.draft_spec, resp.candidateSpec)
                cand_row = RuleCandidate(
                    id=str(uuid.uuid4()),
                    project_id=prepared.project_id,
                    source_id=prepared.source_id,
                    origin="ai",
                    provider_id=prepared.cfg.providerId,
                    model=prepared.model_name,
                    stage=prepared.stage,
                    status="REVIEW_REQUIRED",
                    base_revision=prepared.base_revision,
                    candidate_spec_json=json.dumps(resp.candidateSpec, ensure_ascii=False),
                    diff_json=json.dumps(diff, ensure_ascii=False),
                    rationale=resp.rationale,
                    uncertainties_json=json.dumps(resp.uncertainties, ensure_ascii=False),
                    diagnostics_json=json.dumps([d.model_dump() for d in validation.diagnostics], ensure_ascii=False),
                    schema_valid=validation.valid,
                    sent_preview_json=json.dumps(
                        {
                            "previewDigest": prepared.current_digest,
                            "providerId": prepared.cfg.providerId,
                            "providerEndpoint": prepared.cfg.endpoint,
                            "model": prepared.model_name,
                            "stage": prepared.stage,
                            "snapshotId": prepared.snap_id,
                            "snapshotSha256": prepared.snap_sha,
                            "pageUrl": prepared.page_url,
                            "snippetChars": len(prepared.snippet),
                        },
                        ensure_ascii=False,
                    ),
                    created_at=now,
                    applied_at=None,
                )
                session.add(cand_row)
                session.flush()
                candidate_dto = self._candidate_to_dto(cand_row)

            gen_resp = GenerateCandidateResponse(
                ok=resp.ok,
                providerId=prepared.cfg.providerId,
                model=prepared.model_name,
                errorCode=resp.errorCode,
                errorMessage=safe_err_msg,
                usage=resp.usage.model_dump(),
                candidate=candidate_dto,
            )

            if pre_commit_hook is not None:
                pre_commit_hook(session)
            if on_before_commit is not None:
                on_before_commit(session, gen_resp)

            session.commit()
            return gen_resp

    async def generate_ai_candidate(self, req: GenerateCandidateRequest) -> GenerateCandidateResponse:
        prepared = self.prepare_ai_generation(req, consume_token=False)
        resp = await self._ai_provider.generate(prepared.cfg, prepared.model_name, prepared.gen_req)
        return self.persist_ai_generation_result(prepared, resp)

    def apply_candidate(self, candidate_id: str, req: ApplyCandidateRequest) -> ProjectDetailResponse:
        now = _utc_now()
        with self._session_factory() as session:
            cand = session.get(RuleCandidate, candidate_id)
            if cand is None:
                raise EngineAppError(404, "CANDIDATE_NOT_FOUND", f"Candidate '{candidate_id}' not found.")
            if cand.status != "REVIEW_REQUIRED":
                raise EngineAppError(
                    409,
                    "CANDIDATE_ALREADY_RESOLVED",
                    f"Candidate '{candidate_id}' already has status '{cand.status}'.",
                )
            if not cand.schema_valid:
                raise EngineAppError(
                    422,
                    "INVALID_CANDIDATE_SPEC",
                    "Candidate failed SourceSpec v1 schema validation and cannot be applied.",
                )

            candidate_spec = json.loads(cand.candidate_spec_json)
            validation = validate_source(candidate_spec)
            if not validation.valid or validation.spec is None:
                raise EngineAppError(422, "INVALID_CANDIDATE_SPEC", "Candidate failed SourceSpec v1 validation.")

            project = session.get(Project, cand.project_id)
            source = session.get(SourceModel, cand.source_id)
            if project is None or source is None:
                raise EngineAppError(404, "PROJECT_NOT_FOUND", "Associated project or source not found.")

            if project.revision != cand.base_revision:
                session.rollback()
                raise EngineAppError(
                    409,
                    "CANDIDATE_STALE_BASE_REVISION",
                    f"Candidate was generated at revision {cand.base_revision}, but project is now at revision {project.revision}. Please regenerate the candidate.",
                    field_path="baseRevision",
                )

            if req.expectedRevision != project.revision:
                session.rollback()
                raise EngineAppError(
                    409,
                    "REVISION_CONFLICT",
                    f"Project revision mismatch (expected {req.expectedRevision}, current {project.revision}).",
                    field_path="expectedRevision",
                )

            proj_res = session.execute(
                update(Project)
                .where(Project.id == cand.project_id, Project.revision == cand.base_revision)
                .values(revision=cand.base_revision + 1, updated_at=now)
            )
            if proj_res.rowcount != 1:
                session.rollback()
                raise EngineAppError(
                    409,
                    "CANDIDATE_STALE_BASE_REVISION",
                    "Project revision changed concurrently while applying candidate. Please regenerate.",
                    field_path="baseRevision",
                )

            cand_res = session.execute(
                update(RuleCandidate)
                .where(RuleCandidate.id == cand.id, RuleCandidate.status == "REVIEW_REQUIRED")
                .values(status="APPLIED", applied_at=now)
            )
            if cand_res.rowcount != 1:
                session.rollback()
                raise EngineAppError(
                    409,
                    "CANDIDATE_ALREADY_RESOLVED",
                    f"Candidate '{candidate_id}' was already resolved concurrently.",
                )

            source.draft_spec_json = json.dumps(
                validation.spec.model_dump(mode="json", exclude_none=True),
                ensure_ascii=False,
            )
            source.draft_updated_at = now
            session.commit()
            project_id = cand.project_id

        return self.get_project_detail(project_id)

    def discard_candidate(self, candidate_id: str) -> RuleCandidateResponse:
        with self._session_factory() as session:
            cand = session.get(RuleCandidate, candidate_id)
            if cand is None:
                raise EngineAppError(404, "CANDIDATE_NOT_FOUND", f"Candidate '{candidate_id}' not found.")
            if cand.status != "REVIEW_REQUIRED":
                raise EngineAppError(
                    409,
                    "CANDIDATE_ALREADY_RESOLVED",
                    f"Candidate '{candidate_id}' already has status '{cand.status}'.",
                )
            cand.status = "DISCARDED"
            session.commit()
            return self._candidate_to_dto(cand)

    # ---- P3 Version Provenance, Model Review & Rule Repair, Retest, Apply & Rollback ----

    def _load_provenance_map(
        self,
        session: Session,
        rule_set_ids: list[str],
    ) -> dict[str, tuple[RuleSetProvenance, int | None]]:
        if not rule_set_ids:
            return {}
        provs = session.execute(
            select(RuleSetProvenance).where(RuleSetProvenance.rule_set_id.in_(rule_set_ids))
        ).scalars().all()
        restored_ids = [p.restored_from_version_id for p in provs if p.restored_from_version_id]
        restored_versions: dict[str, int] = {}
        if restored_ids:
            rows = session.execute(select(RuleSet).where(RuleSet.id.in_(restored_ids))).scalars().all()
            restored_versions = {r.id: r.version for r in rows}
        return {
            p.rule_set_id: (
                p,
                restored_versions.get(p.restored_from_version_id) if p.restored_from_version_id else None,
            )
            for p in provs
        }

    @staticmethod
    def _build_version_summary(
        rs: RuleSet,
        *,
        sample_refs: dict[str, StageSnapshotSummary],
        provenance: RuleSetProvenance | None,
        restored_from_version: int | None,
    ) -> RuleVersionSummary:
        return RuleVersionSummary(
            versionId=rs.id,
            sourceId=rs.source_id,
            version=rs.version,
            schemaVersion=rs.schema_version,
            spec=json.loads(rs.spec_json),
            parentVersionId=rs.parent_version_id,
            origin=rs.origin,
            immutable=True,
            sampleRefs=sample_refs,
            changeSummary=provenance.change_summary if provenance else None,
            sourceRepairId=provenance.source_repair_id if provenance else None,
            restoredFromVersionId=provenance.restored_from_version_id if provenance else None,
            restoredFromVersion=restored_from_version,
            createdAt=_iso(rs.created_at),
        )

    def _load_model_calls_in_session(
        self,
        session: Session,
        project_id: str,
    ) -> tuple[ModelUsageSummaryDto, list[ModelCallDto]]:
        rows = session.execute(
            select(ModelCall)
            .where(ModelCall.project_id == project_id)
            .order_by(ModelCall.created_at.desc())
        ).scalars().all()
        calls: list[ModelCallDto] = []
        succeeded = 0
        failed = 0
        cancelled = 0
        prompt_total = 0
        comp_total = 0
        all_total = 0
        for row in rows:
            if row.status == "SUCCEEDED":
                succeeded += 1
            elif row.status == "CANCELLED":
                cancelled += 1
            else:
                failed += 1
            prompt_total += int(row.prompt_tokens or 0)
            comp_total += int(row.completion_tokens or 0)
            all_total += int(row.total_tokens or 0)
            calls.append(
                ModelCallDto(
                    callId=row.id,
                    projectId=row.project_id,
                    providerId=row.provider_id,
                    task=row.task,
                    model=row.model,
                    stage=row.stage,
                    status=row.status,
                    promptTokens=row.prompt_tokens,
                    completionTokens=row.completion_tokens,
                    totalTokens=row.total_tokens,
                    latencyMs=row.latency_ms,
                    errorCode=row.error_code,
                    errorMessage=self._ai_provider.redact(row.error_message) if row.error_message else None,
                    createdAt=_iso(row.created_at),
                )
            )
        summary = ModelUsageSummaryDto(
            totalCalls=len(calls),
            succeededCalls=succeeded,
            failedCalls=failed,
            cancelledCalls=cancelled,
            promptTokens=prompt_total,
            completionTokens=comp_total,
            totalTokens=all_total,
        )
        return summary, calls

    def list_model_calls(self, project_id: str) -> ModelCallHistoryResponse:
        with self._session_factory() as session:
            self._load_project_bundle(session, project_id)
            summary, calls = self._load_model_calls_in_session(session, project_id)
            return ModelCallHistoryResponse(summary=summary, calls=calls)

    def _redact_payload_value(self, value: Any) -> Any:
        if isinstance(value, str):
            return self._ai_provider.redact(value)
        if isinstance(value, list):
            return [self._redact_payload_value(v) for v in value]
        if isinstance(value, dict):
            return {k: self._redact_payload_value(v) for k, v in value.items()}
        return value

    def _evaluate_repair_apply_restriction(
        self,
        session: Session,
        project: Project,
        website: Website,
        source: SourceModel,
        *,
        base_revision: int,
        base_version_id: str | None,
        base_version_number: int | None,
        base_spec_sha256: str,
        bound_samples_fingerprint: str,
    ) -> tuple[bool, str | None, str | None]:
        if project.revision != base_revision:
            return (
                False,
                "REPAIR_STALE_BASE_REVISION",
                f"当前项目 revision 已变为 {project.revision}（候选基准为 {base_revision}），无法直接应用，请重新预览并生成修复。",
            )
        if base_version_id is not None:
            ver_label = f"v{base_version_number}" if base_version_number is not None else base_version_id[:8]
            if source.current_version_id != base_version_id:
                cur_rs = session.get(RuleSet, source.current_version_id) if source.current_version_id else None
                cur_label = f"v{cur_rs.version}" if cur_rs is not None else "无"
                return (
                    False,
                    "REPAIR_NON_CURRENT_BASE_VERSION",
                    f"目标正式版本 {ver_label} 不是当前活动版本（当前活动版本为 {cur_label}），仅支持预览、审查与复测，无法直接应用；请先回滚恢复至 {ver_label} 或基于当前版本/草稿发起修复。",
                )
            draft_spec_now, draft_samples_now = self._load_draft_spec_and_samples(session, project, website, source)
            if (
                canonical_spec_sha256(draft_spec_now) != base_spec_sha256
                or self._samples_fingerprint_from_summaries(draft_samples_now) != bound_samples_fingerprint
            ):
                return (
                    False,
                    "REPAIR_DRAFT_DIVERGED_FROM_VERSION",
                    f"当前草稿规则或绑定快照已偏离正式版本 {ver_label}（存在未保存的草稿修改），应用基于 {ver_label} 的修复会覆盖当前草稿，因此不可直接应用；请先将当前草稿保存为新版本或回滚后再操作。",
                )
            return True, None, None

        draft_spec_now, draft_samples_now = self._load_draft_spec_and_samples(session, project, website, source)
        if canonical_spec_sha256(draft_spec_now) != base_spec_sha256:
            return (
                False,
                "REPAIR_STALE_BASE_REVISION",
                "当前草稿规则已变更，请重新预览并生成修复候选。",
            )
        if self._samples_fingerprint_from_summaries(draft_samples_now) != bound_samples_fingerprint:
            return (
                False,
                "REPAIR_SAMPLES_STALE",
                "当前草稿绑定快照已变更，请重新预览并生成修复候选。",
            )
        return True, None, None

    def _repair_to_dto(self, session: Session, row: RepairRun) -> RepairRunResponse:
        usage_dict: dict[str, Any] = {}
        if row.model_call_id:
            mc = session.get(ModelCall, row.model_call_id)
            if mc is not None:
                usage_dict = {
                    "promptTokens": mc.prompt_tokens,
                    "completionTokens": mc.completion_tokens,
                    "totalTokens": mc.total_tokens,
                    "latencyMs": mc.latency_ms,
                    "status": mc.status,
                }
        bound_raw = json.loads(row.bound_samples_json) if row.bound_samples_json else {}
        bound_refs = {k: StageSnapshotSummary.model_validate(v) for k, v in bound_raw.items()}
        retest_report = (
            RepairRetestReportDto.model_validate_json(row.retest_report_json)
            if row.retest_report_json
            else None
        )
        sent_preview = json.loads(row.sent_preview_json) if row.sent_preview_json else None
        if sent_preview is not None:
            sent_preview = self._redact_payload_value(sent_preview)

        base_version_number: int | None = None
        if row.base_version_id:
            base_rs = session.get(RuleSet, row.base_version_id)
            if base_rs is not None:
                base_version_number = base_rs.version
        if base_version_number is None and isinstance(sent_preview, dict):
            raw_bvn = sent_preview.get("baseVersionNumber")
            if isinstance(raw_bvn, int):
                base_version_number = raw_bvn

        keyword_val: str | None = None
        assertions_val: ChainAssertions | None = None
        if retest_report and retest_report.chainRegression:
            keyword_val = retest_report.chainRegression.keyword
            assertions_val = retest_report.chainRegression.assertions
        if isinstance(sent_preview, dict):
            if keyword_val is None and isinstance(sent_preview.get("keyword"), str):
                keyword_val = sent_preview["keyword"]
            if assertions_val is None and isinstance(sent_preview.get("assertions"), dict):
                assertions_val = ChainAssertions.model_validate(sent_preview["assertions"])

        can_apply = False
        apply_code: str | None = None
        apply_reason: str | None = None
        if row.task != "rule_repair":
            can_apply = False
            apply_code = "REPAIR_NOT_APPLICABLE"
            apply_reason = "模型审查仅用于定位问题，需执行规则修复后才能应用。"
        elif row.status in ("APPLIED", "DISCARDED"):
            can_apply = False
            apply_code = "REPAIR_ALREADY_RESOLVED"
        elif (
            row.status != "REVIEW_REQUIRED"
            or not row.patch_valid
            or not row.schema_valid
            or not row.adapter_valid
            or not row.retest_ok
            or not row.candidate_spec_json
        ):
            can_apply = False
            apply_code = "REPAIR_RETEST_FAILED"
            apply_reason = "修复候选未通过补丁、SourceSpec、适配器或绑定快照复测，禁止应用。"
        else:
            project = session.get(Project, row.project_id)
            source = session.get(SourceModel, row.source_id)
            website = session.get(Website, source.website_id) if source is not None else None
            if project is not None and source is not None and website is not None:
                can_apply, apply_code, apply_reason = self._evaluate_repair_apply_restriction(
                    session,
                    project,
                    website,
                    source,
                    base_revision=row.base_revision,
                    base_version_id=row.base_version_id,
                    base_version_number=base_version_number,
                    base_spec_sha256=row.base_spec_sha256,
                    bound_samples_fingerprint=row.bound_samples_fingerprint,
                )

        return RepairRunResponse(
            repairId=row.id,
            projectId=row.project_id,
            sourceId=row.source_id,
            task=row.task,  # type: ignore[arg-type]
            triggerKind=row.trigger_kind,  # type: ignore[arg-type]
            sourceTestRunId=row.source_test_run_id,
            sourceReviewId=row.source_review_id,
            affectedStages=json.loads(row.affected_stages_json) if row.affected_stages_json else [],
            status=row.status,  # type: ignore[arg-type]
            providerId=row.provider_id,
            model=row.model,
            modelCallId=row.model_call_id,
            baseRevision=row.base_revision,
            baseVersionId=row.base_version_id,
            baseVersionNumber=base_version_number,
            baseSpecSha256=row.base_spec_sha256,
            boundSamplesFingerprint=row.bound_samples_fingerprint,
            boundSampleRefs=bound_refs,
            targetAdapters=[TargetAdapterRef.model_validate(a) for a in json.loads(row.target_adapters_json or "[]")],
            keyword=keyword_val,
            assertions=assertions_val,
            sentPreview=sent_preview,
            failureDiagnostics=[
                Diagnostic.model_validate(self._redact_payload_value(d))
                for d in json.loads(row.failure_diagnostics_json or "[]")
            ],
            reviewSummary=self._ai_provider.redact(row.review_summary) if row.review_summary else "",
            reviewFindings=[
                ReviewFinding.model_validate(self._redact_payload_value(f))
                for f in json.loads(row.review_findings_json or "[]")
            ],
            suspectedFields=json.loads(row.suspected_fields_json or "[]"),
            patches=[RepairPatchOp.model_validate(p) for p in json.loads(row.patches_json or "[]")],
            candidateSpec=json.loads(row.candidate_spec_json) if row.candidate_spec_json else None,
            diff=[SpecDiffEntry.model_validate(d) for d in json.loads(row.diff_json or "[]")],
            rationale=self._ai_provider.redact(row.rationale) if row.rationale else "",
            uncertainties=[self._ai_provider.redact(str(u)) for u in json.loads(row.uncertainties_json or "[]")],
            validationDiagnostics=[
                Diagnostic.model_validate(d) for d in json.loads(row.validation_diagnostics_json or "[]")
            ],
            adapterChecks=[AdapterCheckResult.model_validate(a) for a in json.loads(row.adapter_checks_json or "[]")],
            patchValid=row.patch_valid,
            schemaValid=row.schema_valid,
            adapterValid=row.adapter_valid,
            retestOk=row.retest_ok,
            retestReport=retest_report,
            canApply=can_apply,
            applyRestrictionCode=apply_code,
            applyRestrictionReason=apply_reason,
            usage=usage_dict,
            errorCode=row.error_code,
            errorMessage=self._ai_provider.redact(row.error_message) if row.error_message else None,
            appliedVersionId=row.applied_version_id,
            createdAt=_iso(row.created_at),
            appliedAt=_iso(row.applied_at) if row.applied_at else None,
            discardedAt=_iso(row.discarded_at) if row.discarded_at else None,
        )

    @dataclass(slots=True)
    class _RepairPreviewContext:
        project: Project
        website: Website
        source: SourceModel
        base_version_id: str | None
        base_version_number: int | None
        base_spec: dict[str, Any]
        base_spec_sha256: str
        source_test_run_id: str | None
        source_review_id: str | None
        review_summary: str
        review_findings: list[ReviewFinding]
        affected_stages: list[StageName]
        failure_diagnostics: list[Diagnostic]
        bound_sample_refs: dict[str, StageSnapshotSummary]
        bound_samples_fingerprint: str
        bound_page_samples: dict[StageName, PageSample]
        rule_fields: dict[str, Any]
        sample_snippets: list[RepairSampleSnippetPreview]
        target_adapters: list[TargetAdapterRef]
        allowed_patch_paths: list[str]
        keyword: str
        assertions: ChainAssertions | None
        safe_user_note: str | None
        provider: AiProvider | None
        model_name: str | None
        configured: bool
        review_req: ReviewModelRequest | None
        repair_req: RepairModelRequest | None
        request_payload: dict[str, Any]
        preview_digest: str
        can_apply: bool
        apply_restriction_code: str | None
        apply_restriction_reason: str | None

    def _resolve_target_adapters(self, requested: list[TargetAdapterRef]) -> list[TargetAdapterRef]:
        refs = requested or [TargetAdapterRef(adapterId="legado-3", targetVersion="3.26101819")]
        resolved: list[TargetAdapterRef] = []
        seen: set[str] = set()
        for item in refs:
            adapter = self._adapter_registry.get(item.adapterId)
            if adapter is None:
                raise EngineAppError(
                    404,
                    "ADAPTER_NOT_FOUND",
                    f"Adapter '{item.adapterId}' is not registered.",
                    field_path="targetAdapters",
                )
            ver = item.targetVersion or adapter.capabilities().targetVersions[0]
            key = f"{item.adapterId}::{ver}"
            if key not in seen:
                seen.add(key)
                resolved.append(TargetAdapterRef(adapterId=item.adapterId, targetVersion=ver))
        return resolved

    @staticmethod
    def _compute_repair_preview_fingerprint(
        *,
        project_id: str,
        project_revision: int,
        task: str,
        trigger_kind: str,
        source_test_run_id: str | None,
        source_review_id: str | None,
        base_version_id: str | None,
        base_spec_sha256: str,
        bound_samples_fingerprint: str,
        keyword: str,
        assertions: ChainAssertions | None,
        max_snippet_chars: int,
        provider_id: str | None,
        provider_endpoint: str | None,
        model_name: str | None,
        request_payload: dict[str, Any],
    ) -> str:
        payload = {
            "projectId": project_id,
            "projectRevision": project_revision,
            "task": task,
            "triggerKind": trigger_kind,
            "sourceTestRunId": source_test_run_id or "",
            "sourceReviewId": source_review_id or "",
            "baseVersionId": base_version_id or "",
            "baseSpecSha256": base_spec_sha256,
            "boundSamplesFingerprint": bound_samples_fingerprint,
            "keyword": keyword,
            "assertions": assertions.model_dump(mode="json") if assertions else None,
            "maxSnippetChars": max_snippet_chars,
            "providerId": provider_id or "",
            "providerEndpoint": provider_endpoint or "",
            "model": model_name or "",
            "requestPayload": request_payload,
        }
        canonical = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
        return hashlib.sha256(canonical.encode("utf-8")).hexdigest()

    def _build_repair_preview_context(
        self,
        session: Session,
        req: PreviewRepairPayloadRequest,
    ) -> _RepairPreviewContext:
        project, website, source = self._load_project_bundle(session, req.projectId)
        draft_spec, draft_samples = self._load_draft_spec_and_samples(session, project, website, source)
        target_adapters = self._resolve_target_adapters(req.targetAdapters)

        source_test_run_id: str | None = None
        base_version_id: str | None = None
        base_version_number: int | None = None
        affected_stages: list[StageName] = []
        failure_diagnostics: list[Diagnostic] = []
        keyword: str
        effective_assertions: ChainAssertions | None

        if req.triggerKind == "chain_test":
            if req.testRunId:
                run = session.get(TestRun, req.testRunId)
                if run is None or run.project_id != project.id:
                    raise EngineAppError(
                        404,
                        "TEST_RUN_NOT_FOUND",
                        f"Test run '{req.testRunId}' was not found for this project.",
                        field_path="testRunId",
                    )
            else:
                run = session.execute(
                    select(TestRun)
                    .where(TestRun.project_id == project.id)
                    .order_by(TestRun.created_at.desc())
                ).scalars().first()
                if run is None:
                    raise EngineAppError(
                        422,
                        "MISSING_FAILED_TEST_RUN",
                        "Run a 4-stage chain test before initiating review or repair.",
                        field_path="testRunId",
                    )

            if run.ok:
                raise EngineAppError(
                    422,
                    "SOURCE_TEST_NOT_FAILED",
                    "Review or repair can only be initiated from a failed test run.",
                    field_path="testRunId",
                )

            source_test_run_id = run.id
            run_assertions = (
                ChainAssertions.model_validate_json(run.assertions_json)
                if run.assertions_json
                else None
            )
            if req.keyword is not None and req.keyword != run.keyword:
                raise EngineAppError(
                    422,
                    "CHAIN_TEST_CONTEXT_IMMUTABLE",
                    f"Initiating review/repair from chain test '{run.id}' must reuse its original keyword '{run.keyword}'. Run a new chain test to change keyword or assertions.",
                    field_path="keyword",
                )
            if req.assertions is not None:
                req_a_norm = req.assertions.model_dump(mode="json")
                run_a_norm = run_assertions.model_dump(mode="json") if run_assertions is not None else None
                if req_a_norm != run_a_norm:
                    raise EngineAppError(
                        422,
                        "CHAIN_TEST_CONTEXT_IMMUTABLE",
                        f"Initiating review/repair from chain test '{run.id}' must reuse its original assertions. Run a new chain test to change assertions.",
                        field_path="assertions",
                    )

            keyword = run.keyword
            effective_assertions = run_assertions
            run_sample_refs = (
                {k: StageSnapshotSummary.model_validate(v) for k, v in json.loads(run.sample_refs_json).items()}
                if run.sample_refs_json
                else {}
            )

            if run.rule_set_id is not None:
                rs = session.get(RuleSet, run.rule_set_id)
                if rs is None or rs.source_id != source.id:
                    raise EngineAppError(404, "RULE_VERSION_NOT_FOUND", f"Rule version '{run.rule_set_id}' not found.")
                base_version_id = rs.id
                base_version_number = rs.version
                base_spec = json.loads(rs.spec_json)
                bound_sample_refs, bound_page_samples = self._load_version_stage_samples(session, rs)
                if canonical_spec_sha256(base_spec) != run.spec_sha256 or (
                    run_sample_refs
                    and {k: (v.snapshotId, v.sha256) for k, v in bound_sample_refs.items()}
                    != {k: (v.snapshotId, v.sha256) for k, v in run_sample_refs.items()}
                ):
                    raise EngineAppError(
                        409,
                        "TEST_RUN_STALE",
                        "Rule version or bound snapshots no longer match the selected test run.",
                        field_path="testRunId",
                    )
            else:
                current_spec_sha = canonical_spec_sha256(draft_spec)
                current_samples_fp = self._samples_fingerprint_from_summaries(draft_samples)
                if run.spec_sha256 != current_spec_sha or run.samples_fingerprint != current_samples_fp:
                    raise EngineAppError(
                        409,
                        "TEST_RUN_STALE",
                        "Draft rules or bound samples changed after this test run. Re-run tests before repair.",
                        field_path="testRunId",
                    )
                if run_sample_refs and {
                    k: (v.snapshotId, v.sha256) for k, v in draft_samples.items()
                } != {k: (v.snapshotId, v.sha256) for k, v in run_sample_refs.items()}:
                    raise EngineAppError(
                        409,
                        "TEST_RUN_STALE",
                        "Draft stage snapshot bindings changed after this test run. Re-run tests before repair.",
                        field_path="testRunId",
                    )
                base_version_id = None
                base_version_number = None
                base_spec = draft_spec
                bound_sample_refs = dict(draft_samples)
                bound_page_samples = self._load_bound_page_samples(session, bound_sample_refs, strict=True)

            top_diags = [Diagnostic.model_validate(d) for d in json.loads(run.diagnostics_json or "[]")]
            res_rows = session.execute(select(TestResult).where(TestResult.test_run_id == run.id)).scalars().all()
            res_by_stage = {r.stage: r for r in res_rows}
            seen_diags: set[tuple[str, str, str]] = set()
            for st in STAGES:
                r = res_by_stage.get(st)
                if r is not None:
                    stage_diags = [Diagnostic.model_validate(d) for d in json.loads(r.diagnostics_json or "[]")]
                    if not r.ok:
                        if st not in affected_stages:
                            affected_stages.append(st)
                        for d in stage_diags:
                            k = (d.code, d.fieldPath, d.message)
                            if k not in seen_diags:
                                seen_diags.add(k)
                                failure_diagnostics.append(d)
            for d in top_diags:
                k = (d.code, d.fieldPath, d.message)
                if k not in seen_diags:
                    seen_diags.add(k)
                    failure_diagnostics.append(d)
                for st in STAGES:
                    if (d.fieldPath == st or d.fieldPath.startswith(f"{st}.")) and st not in affected_stages:
                        affected_stages.append(st)
            if not affected_stages:
                affected_stages = ["search"]
        else:
            if req.stage is None:
                raise EngineAppError(
                    422,
                    "MISSING_STAGE",
                    "Stage debug review/repair requires 'stage'.",
                    field_path="stage",
                )
            keyword = req.keyword or "星海"
            effective_assertions = req.assertions
            if req.baseVersionId is not None:
                if req.snapshotId is not None:
                    raise EngineAppError(
                        422,
                        "IMMUTABLE_VERSION_BINDING",
                        "Historical rule versions always debug against their immutable spec and bound snapshot.",
                        field_path="baseVersionId",
                    )
                rs = session.get(RuleSet, req.baseVersionId)
                if rs is None or rs.source_id != source.id:
                    raise EngineAppError(404, "RULE_VERSION_NOT_FOUND", f"Rule version '{req.baseVersionId}' not found.")
                base_version_id = rs.id
                base_version_number = rs.version
                base_spec = json.loads(rs.spec_json)
                bound_sample_refs, bound_page_samples = self._load_version_stage_samples(session, rs)
            else:
                base_version_id = None
                base_version_number = None
                base_spec = draft_spec
                bound_sample_refs = dict(draft_samples)
                if req.snapshotId is not None:
                    snap = session.get(PageSnapshot, req.snapshotId)
                    if snap is None or snap.website_id != website.id:
                        raise EngineAppError(
                            404,
                            "SNAPSHOT_NOT_FOUND",
                            f"Snapshot '{req.snapshotId}' was not found for this project.",
                            field_path="snapshotId",
                        )
                    if snap.stage != req.stage:
                        raise EngineAppError(
                            422,
                            "SNAPSHOT_STAGE_MISMATCH",
                            f"Snapshot '{req.snapshotId}' belongs to stage '{snap.stage}', not '{req.stage}'.",
                            field_path="snapshotId",
                        )
                    bound_sample_refs[req.stage] = _snapshot_summary(snap)
                if req.stage not in bound_sample_refs:
                    raise EngineAppError(
                        422,
                        "MISSING_STAGE_SAMPLE",
                        f"Stage '{req.stage}' has no bound HTML snapshot.",
                        field_path=f"samples.{req.stage}",
                    )
                bound_page_samples = self._load_bound_page_samples(session, bound_sample_refs, strict=True)

            val = validate_source(base_spec)
            if not val.valid or val.spec is None:
                first = val.diagnostics[0] if val.diagnostics else None
                raise EngineAppError(
                    422,
                    first.code if first else "INVALID_SOURCE_SPEC",
                    first.message if first else "Base SourceSpec failed validation.",
                    field_path=first.fieldPath if first else "spec",
                )
            debug_res = preview_stage_with_hits(val.spec, req.stage, bound_page_samples[req.stage])
            if debug_res.ok:
                raise EngineAppError(
                    422,
                    "SOURCE_TEST_NOT_FAILED",
                    f"Stage '{req.stage}' passed on the bound snapshot; repair is only initiated for failed stages.",
                    field_path="stage",
                )
            affected_stages = [req.stage]
            failure_diagnostics = list(debug_res.diagnostics)
            if not failure_diagnostics and debug_res.failureSummary:
                failure_diagnostics = [
                    Diagnostic(
                        severity="error",
                        category="runtime",
                        code="STAGE_DEBUG_FAILED",
                        message="; ".join(debug_res.failureSummary),
                        fieldPath=req.stage,
                    )
                ]

        review_summary = ""
        review_findings_models: list[ReviewFinding] = []
        source_review_id: str | None = None
        if req.reviewRunId:
            rev_row = session.get(RepairRun, req.reviewRunId)
            if rev_row is None or rev_row.project_id != project.id or rev_row.task != "rule_review":
                raise EngineAppError(
                    404,
                    "REVIEW_RUN_NOT_FOUND",
                    f"Review run '{req.reviewRunId}' was not found for this project.",
                    field_path="reviewRunId",
                )
            source_review_id = rev_row.id
            review_summary = self._ai_provider.redact(rev_row.review_summary or "")
            raw_findings = json.loads(rev_row.review_findings_json or "[]")
            review_findings_models = [
                ReviewFinding.model_validate(self._redact_payload_value(item))
                for item in raw_findings
            ]

        binding = session.get(ModelBinding, req.task)
        provider: AiProvider | None = session.get(AiProvider, binding.provider_id) if binding is not None else None
        model_name: str | None = binding.model if binding is not None else None
        configured = bool(provider and provider.enabled and model_name)

        rule_fields = self._redact_payload_value(extract_rule_fields_for_stages(base_spec, affected_stages))
        redacted_diagnostics = [
            Diagnostic.model_validate(self._redact_payload_value(d.model_dump(mode="json")))
            for d in failure_diagnostics
        ]
        safe_user_note = self._ai_provider.redact(req.userNote) if req.userNote else None

        sample_snippets: list[RepairSampleSnippetPreview] = []
        for st in affected_stages:
            snap_sum = bound_sample_refs.get(st)
            sample_obj = bound_page_samples.get(st)
            if snap_sum is None or sample_obj is None:
                continue
            raw_snippet = sample_obj.html[: req.maxSnippetChars]
            safe_snippet = self._ai_provider.redact(raw_snippet)
            sample_snippets.append(
                RepairSampleSnippetPreview(
                    stage=st,
                    snapshotId=snap_sum.snapshotId,
                    snapshotSha256=snap_sum.sha256,
                    pageUrl=self._ai_provider.redact(snap_sum.pageUrl),
                    snippetChars=len(safe_snippet),
                    snippetBytes=len(safe_snippet.encode("utf-8")),
                    truncated=len(sample_obj.html) > len(raw_snippet),
                    htmlSnippet=safe_snippet,
                )
            )

        base_spec_sha = canonical_spec_sha256(base_spec)
        bound_fp = self._samples_fingerprint_from_summaries(bound_sample_refs)
        allowed_patch_paths = sorted(ALLOWED_REPAIR_FIELD_PATHS) if req.task == "rule_repair" else []

        diags_payload = [d.model_dump(mode="json") for d in redacted_diagnostics]
        snippets_payload = [
            {
                "stage": s.stage,
                "snapshotId": s.snapshotId,
                "snapshotSha256": s.snapshotSha256,
                "pageUrl": s.pageUrl,
                "htmlSnippet": s.htmlSnippet,
            }
            for s in sample_snippets
        ]
        adapters_payload: list[dict[str, Any]] = []
        for ta in target_adapters:
            ad = self._adapter_registry.get(ta.adapterId)
            caps = ad.capabilities() if ad is not None else None
            adapters_payload.append(
                {
                    "adapterId": ta.adapterId,
                    "targetVersion": ta.targetVersion,
                    "selectors": caps.selectors if caps else ["css_v1"],
                    "stages": caps.stages if caps else [],
                }
            )

        review_req: ReviewModelRequest | None = None
        repair_req: RepairModelRequest | None = None
        if req.task == "rule_review":
            review_req = ReviewModelRequest(
                affectedStages=affected_stages,
                ruleFields=rule_fields,
                failureDiagnostics=diags_payload,
                sampleSnippets=snippets_payload,
                userNote=safe_user_note,
            )
            request_payload = review_req.model_dump(mode="json")
        else:
            repair_req = RepairModelRequest(
                affectedStages=affected_stages,
                ruleFields=rule_fields,
                failureDiagnostics=diags_payload,
                sampleSnippets=snippets_payload,
                allowedPatchPaths=allowed_patch_paths,
                targetAdapters=adapters_payload,
                reviewSummary=review_summary,
                reviewFindings=[f.model_dump(mode="json") for f in review_findings_models],
                userNote=safe_user_note,
            )
            request_payload = repair_req.model_dump(mode="json")

        preview_digest = self._compute_repair_preview_fingerprint(
            project_id=project.id,
            project_revision=project.revision,
            task=req.task,
            trigger_kind=req.triggerKind,
            source_test_run_id=source_test_run_id,
            source_review_id=source_review_id,
            base_version_id=base_version_id,
            base_spec_sha256=base_spec_sha,
            bound_samples_fingerprint=bound_fp,
            keyword=keyword,
            assertions=effective_assertions,
            max_snippet_chars=req.maxSnippetChars,
            provider_id=provider.id if provider else None,
            provider_endpoint=provider.endpoint if provider else None,
            model_name=model_name,
            request_payload=request_payload,
        )

        if req.task == "rule_repair":
            can_apply, apply_code, apply_reason = self._evaluate_repair_apply_restriction(
                session,
                project,
                website,
                source,
                base_revision=project.revision,
                base_version_id=base_version_id,
                base_version_number=base_version_number,
                base_spec_sha256=base_spec_sha,
                bound_samples_fingerprint=bound_fp,
            )
        else:
            can_apply = False
            apply_code = "REPAIR_NOT_APPLICABLE"
            apply_reason = "模型审查仅用于定位问题，需执行规则修复后才能应用。"

        return WorkbenchService._RepairPreviewContext(
            project=project,
            website=website,
            source=source,
            base_version_id=base_version_id,
            base_version_number=base_version_number,
            base_spec=base_spec,
            base_spec_sha256=base_spec_sha,
            source_test_run_id=source_test_run_id,
            source_review_id=source_review_id,
            review_summary=review_summary,
            review_findings=review_findings_models,
            affected_stages=affected_stages,
            failure_diagnostics=redacted_diagnostics,
            bound_sample_refs=bound_sample_refs,
            bound_samples_fingerprint=bound_fp,
            bound_page_samples=bound_page_samples,
            rule_fields=rule_fields,
            sample_snippets=sample_snippets,
            target_adapters=target_adapters,
            allowed_patch_paths=allowed_patch_paths,
            keyword=keyword,
            assertions=effective_assertions,
            safe_user_note=safe_user_note,
            provider=provider,
            model_name=model_name,
            configured=configured,
            review_req=review_req,
            repair_req=repair_req,
            request_payload=request_payload,
            preview_digest=preview_digest,
            can_apply=can_apply,
            apply_restriction_code=apply_code,
            apply_restriction_reason=apply_reason,
        )

    def _prune_expired_repair_previews(self) -> None:
        now_mono = time.monotonic()
        expired = [tok for tok, (_fp, exp) in self._repair_previews.items() if exp <= now_mono]
        for tok in expired:
            self._repair_previews.pop(tok, None)

    async def preview_repair_payload(self, req: PreviewRepairPayloadRequest) -> PreviewRepairPayloadResponse:
        with self._session_factory() as session:
            ctx = self._build_repair_preview_context(session, req)
            project_id = ctx.project.id
            project_rev = ctx.project.revision
            configured = ctx.configured
            provider_id = ctx.provider.id if ctx.provider else None
            provider_endpoint = ctx.provider.endpoint if ctx.provider else None
            model_name = ctx.model_name
            preview_digest = ctx.preview_digest
            source_test_run_id = ctx.source_test_run_id
            source_review_id = ctx.source_review_id
            base_version_id = ctx.base_version_id
            base_version_number = ctx.base_version_number
            base_spec_sha256 = ctx.base_spec_sha256
            affected_stages = ctx.affected_stages
            failure_diagnostics = ctx.failure_diagnostics
            rule_fields = ctx.rule_fields
            sample_snippets = ctx.sample_snippets
            bound_sample_refs = ctx.bound_sample_refs
            allowed_patch_paths = ctx.allowed_patch_paths
            target_adapters = ctx.target_adapters
            keyword = ctx.keyword
            assertions = ctx.assertions
            review_summary = ctx.review_summary
            review_findings = ctx.review_findings
            safe_user_note = ctx.safe_user_note
            request_payload = ctx.request_payload
            can_apply = ctx.can_apply
            apply_restriction_code = ctx.apply_restriction_code
            apply_restriction_reason = ctx.apply_restriction_reason

        self._prune_expired_repair_previews()
        preview_token: str | None = None
        if configured:
            preview_token = secrets.token_urlsafe(24)
            self._repair_previews[preview_token] = (
                preview_digest,
                time.monotonic() + self._ai_preview_ttl_seconds,
            )

        payload_chars = len(json.dumps(request_payload, ensure_ascii=False))
        approx_prompt = max(1, (payload_chars + 320) // 4)
        return PreviewRepairPayloadResponse(
            configured=configured,
            previewToken=preview_token,
            previewDigest=preview_digest,
            projectId=project_id,
            projectRevision=project_rev,
            task=req.task,
            triggerKind=req.triggerKind,
            sourceTestRunId=source_test_run_id,
            sourceReviewId=source_review_id,
            baseVersionId=base_version_id,
            baseVersionNumber=base_version_number,
            baseSpecSha256=base_spec_sha256,
            providerId=provider_id,
            providerEndpoint=provider_endpoint,
            model=model_name,
            keyword=keyword,
            assertions=assertions,
            affectedStages=affected_stages,
            failureDiagnostics=failure_diagnostics,
            ruleFields=rule_fields,
            sampleSnippets=sample_snippets,
            boundSampleRefs=bound_sample_refs,
            allowedPatchPaths=allowed_patch_paths,
            targetAdapters=target_adapters,
            reviewSummary=review_summary,
            reviewFindings=review_findings,
            userNote=safe_user_note,
            requestPayload=request_payload,
            estimatedPromptTokens=approx_prompt,
            canApply=can_apply,
            applyRestrictionCode=apply_restriction_code,
            applyRestrictionReason=apply_restriction_reason,
        )

    @dataclass(slots=True)
    class PreparedRepairExecution:
        project_id: str
        source_id: str
        task: Literal["rule_review", "rule_repair"]
        trigger_kind: Literal["chain_test", "stage_debug"]
        source_test_run_id: str | None
        source_review_id: str | None
        affected_stages: list[StageName]
        base_revision: int
        base_version_id: str | None
        base_spec: dict[str, Any]
        base_spec_sha256: str
        bound_samples_fingerprint: str
        bound_sample_refs: dict[str, StageSnapshotSummary]
        bound_page_samples: dict[StageName, PageSample]
        target_adapters: list[TargetAdapterRef]
        failure_diagnostics: list[Diagnostic]
        keyword: str
        assertions: ChainAssertions | None
        cfg: ProviderConfig
        model_name: str
        current_digest: str
        sent_preview_summary: dict[str, Any]
        review_req: ReviewModelRequest | None = None
        repair_req: RepairModelRequest | None = None

    def prepare_repair_execution(
        self,
        req: StartRepairRequest,
        *,
        consume_token: bool = False,
    ) -> PreparedRepairExecution:
        if not req.userConfirmedSend:
            raise EngineAppError(
                422,
                "AI_SEND_CONFIRMATION_REQUIRED",
                "Model invocation requires explicit user confirmation after previewing the failure payload.",
                field_path="userConfirmedSend",
            )
        if not req.previewToken:
            raise EngineAppError(
                422,
                "AI_PREVIEW_REQUIRED",
                "Preview the repair payload before confirming model execution.",
                field_path="previewToken",
            )

        self._prune_expired_repair_previews()
        with self._session_factory() as session:
            ctx = self._build_repair_preview_context(session, req)
            if not ctx.configured or ctx.provider is None or not ctx.model_name:
                raise EngineAppError(
                    422,
                    "AI_PROVIDER_NOT_CONFIGURED",
                    f"Task '{req.task}' does not have an enabled provider and model binding configured.",
                    field_path="task",
                )

            preview_entry = self._repair_previews.get(req.previewToken)
            if preview_entry is None:
                raise EngineAppError(
                    409,
                    "AI_PREVIEW_STALE",
                    "Repair preview token is missing or expired. Please preview the payload again.",
                    field_path="previewToken",
                )
            stored_digest, expires_at = preview_entry
            if expires_at <= time.monotonic():
                self._repair_previews.pop(req.previewToken, None)
                raise EngineAppError(
                    409,
                    "AI_PREVIEW_STALE",
                    "Repair preview token expired. Please preview the payload again.",
                    field_path="previewToken",
                )
            if ctx.preview_digest != stored_digest:
                raise EngineAppError(
                    409,
                    "AI_PREVIEW_STALE",
                    "Repair preview no longer matches current rules, samples, diagnostics, or bound model. Please preview again.",
                    field_path="previewToken",
                )

            if consume_token:
                self._repair_previews.pop(req.previewToken, None)

            cfg = self._provider_config(ctx.provider)
            sent_preview_summary = {
                "previewDigest": ctx.preview_digest,
                "providerId": cfg.providerId,
                "providerEndpoint": cfg.endpoint,
                "model": ctx.model_name,
                "baseVersionId": ctx.base_version_id,
                "baseVersionNumber": ctx.base_version_number,
                "keyword": ctx.keyword,
                "assertions": ctx.assertions.model_dump(mode="json") if ctx.assertions else None,
                "sourceTestRunId": ctx.source_test_run_id,
                "sourceReviewId": ctx.source_review_id,
                "reviewSummary": ctx.review_summary,
                "reviewFindings": [f.model_dump(mode="json") for f in ctx.review_findings],
                "affectedStages": list(ctx.affected_stages),
                "ruleFields": ctx.rule_fields,
                "snapshotRefs": [
                    {
                        "stage": s.stage,
                        "snapshotId": s.snapshotId,
                        "snapshotSha256": s.snapshotSha256,
                        "pageUrl": s.pageUrl,
                        "snippetChars": s.snippetChars,
                    }
                    for s in ctx.sample_snippets
                ],
                "failureDiagnosticsCount": len(ctx.failure_diagnostics),
                "targetAdapters": [a.model_dump(mode="json") for a in ctx.target_adapters],
                "requestPayload": ctx.request_payload,
            }

            return WorkbenchService.PreparedRepairExecution(
                project_id=ctx.project.id,
                source_id=ctx.source.id,
                task=req.task,
                trigger_kind=req.triggerKind,
                source_test_run_id=ctx.source_test_run_id,
                source_review_id=ctx.source_review_id,
                affected_stages=ctx.affected_stages,
                base_revision=ctx.project.revision,
                base_version_id=ctx.base_version_id,
                base_spec=ctx.base_spec,
                base_spec_sha256=ctx.base_spec_sha256,
                bound_samples_fingerprint=ctx.bound_samples_fingerprint,
                bound_sample_refs=ctx.bound_sample_refs,
                bound_page_samples=ctx.bound_page_samples,
                target_adapters=ctx.target_adapters,
                failure_diagnostics=ctx.failure_diagnostics,
                keyword=ctx.keyword,
                assertions=ctx.assertions,
                cfg=cfg,
                model_name=ctx.model_name,
                current_digest=ctx.preview_digest,
                sent_preview_summary=sent_preview_summary,
                review_req=ctx.review_req,
                repair_req=ctx.repair_req,
            )

    def _retest_repair_candidate(
        self,
        prepared: PreparedRepairExecution,
        spec: Any,
    ) -> tuple[bool, RepairRetestReportDto]:
        stage_retests: list[RepairStageRetestDto] = []
        for st in prepared.affected_stages:
            snap_sum = prepared.bound_sample_refs.get(st)
            sample_obj = prepared.bound_page_samples.get(st)
            if snap_sum is None or sample_obj is None:
                continue
            debug_res = preview_stage_with_hits(spec, st, sample_obj)
            stage_retests.append(
                RepairStageRetestDto(
                    stage=st,
                    snapshotId=snap_sum.snapshotId,
                    pageUrl=snap_sum.pageUrl,
                    sha256=snap_sum.sha256,
                    ok=debug_res.ok,
                    matchCount=debug_res.matchCount,
                    missingFields=debug_res.missingFields,
                    extracted=debug_res.extracted,
                    fieldHits=debug_res.fieldHits,
                    diagnostics=debug_res.diagnostics,
                    failureSummary=debug_res.failureSummary,
                    durationMs=debug_res.durationMs,
                )
            )

        chain_dto: RepairChainRetestDto | None = None
        chain_ok = True
        if all(st in prepared.bound_page_samples for st in STAGES):
            started = time.monotonic()
            chain_res = test_chain_by_stage(
                spec,
                prepared.bound_page_samples,
                keyword=prepared.keyword,
                assertions=prepared.assertions,
            )
            elapsed_ms = int((time.monotonic() - started) * 1000)
            stages_dto: dict[str, StageTestResultDto] = {}
            for st_name, st_res in chain_res.stages.items():
                expected_snap = prepared.bound_sample_refs[st_name]
                if (
                    st_res.sampleSummary.get("sha256") != expected_snap.sha256
                    or st_res.sampleSummary.get("pageUrl") != expected_snap.pageUrl
                ):
                    raise EngineAppError(
                        500,
                        "SNAPSHOT_BINDING_MISMATCH",
                        f"Retest stage '{st_name}' snapshot did not match bound snapshot '{expected_snap.snapshotId}'.",
                    )
                sample_summary = dict(st_res.sampleSummary)
                sample_summary["snapshotId"] = expected_snap.snapshotId
                stages_dto[st_name] = StageTestResultDto(
                    stage=st_name,
                    ok=st_res.ok,
                    matchCount=st_res.matchCount,
                    missingFields=st_res.missingFields,
                    extracted=st_res.extracted,
                    diagnostics=st_res.diagnostics,
                    sampleSummary=sample_summary,
                    snapshotId=expected_snap.snapshotId,
                    durationMs=st_res.durationMs,
                )
            chain_dto = RepairChainRetestDto(
                ok=chain_res.ok,
                keyword=prepared.keyword,
                assertions=prepared.assertions,
                renderedSearchUrl=chain_res.renderedSearchUrl,
                stageSnapshotIds={k: v.snapshotId for k, v in prepared.bound_sample_refs.items()},
                sampleRefs=prepared.bound_sample_refs,
                diagnostics=chain_res.diagnostics,
                stages=stages_dto,
                durationMs=elapsed_ms,
            )
            chain_ok = chain_res.ok

        all_ok = all(s.ok for s in stage_retests) and chain_ok and (len(stage_retests) > 0 or chain_dto is not None)
        return all_ok, RepairRetestReportDto(affectedStages=stage_retests, chainRegression=chain_dto)

    def persist_repair_result(
        self,
        prepared: PreparedRepairExecution,
        model_resp: ReviewModelResponse | RepairModelResponse,
        *,
        pre_commit_hook: Callable[[Session], None] | None = None,
        on_before_commit: Callable[[Session, RepairRunResponse], None] | None = None,
    ) -> RepairRunResponse:
        safe_err_msg = self._ai_provider.redact(model_resp.errorMessage) if model_resp.errorMessage else None
        now = _utc_now()
        call_id = str(uuid.uuid4())
        repair_id = str(uuid.uuid4())
        stage_label = ",".join(prepared.affected_stages)

        with self._session_factory() as session:
            call_row = ModelCall(
                id=call_id,
                project_id=prepared.project_id,
                provider_id=prepared.cfg.providerId,
                task=prepared.task,
                model=prepared.model_name,
                stage=stage_label[:32],
                status="SUCCEEDED" if model_resp.ok else "FAILED",
                prompt_tokens=model_resp.usage.promptTokens,
                completion_tokens=model_resp.usage.completionTokens,
                total_tokens=model_resp.usage.totalTokens,
                latency_ms=model_resp.usage.latencyMs,
                error_code=model_resp.errorCode,
                error_message=safe_err_msg,
                created_at=now,
            )
            session.add(call_row)
            session.flush()

            bound_samples_dump = {k: v.model_dump(mode="json") for k, v in prepared.bound_sample_refs.items()}
            target_adapters_dump = [a.model_dump(mode="json") for a in prepared.target_adapters]
            failure_diags_dump = [d.model_dump(mode="json") for d in prepared.failure_diagnostics]

            if prepared.task == "rule_review":
                assert isinstance(model_resp, ReviewModelResponse)
                status = "REVIEW_REQUIRED" if model_resp.ok else "FAILED"
                row = RepairRun(
                    id=repair_id,
                    project_id=prepared.project_id,
                    source_id=prepared.source_id,
                    task="rule_review",
                    trigger_kind=prepared.trigger_kind,
                    source_test_run_id=prepared.source_test_run_id,
                    source_review_id=prepared.source_review_id,
                    affected_stages_json=json.dumps(prepared.affected_stages, ensure_ascii=False),
                    status=status,
                    provider_id=prepared.cfg.providerId,
                    model=prepared.model_name,
                    model_call_id=call_id,
                    base_revision=prepared.base_revision,
                    base_version_id=prepared.base_version_id,
                    base_spec_sha256=prepared.base_spec_sha256,
                    bound_samples_fingerprint=prepared.bound_samples_fingerprint,
                    bound_samples_json=json.dumps(bound_samples_dump, ensure_ascii=False),
                    target_adapters_json=json.dumps(target_adapters_dump, ensure_ascii=False),
                    sent_preview_json=json.dumps(prepared.sent_preview_summary, ensure_ascii=False),
                    failure_diagnostics_json=json.dumps(failure_diags_dump, ensure_ascii=False),
                    review_summary=self._ai_provider.redact(model_resp.summary) if model_resp.ok else "",
                    review_findings_json=json.dumps(
                        self._redact_payload_value([f.model_dump(mode="json") for f in model_resp.findings]),
                        ensure_ascii=False,
                    ),
                    suspected_fields_json=json.dumps(model_resp.suspectedFields, ensure_ascii=False),
                    rationale=self._ai_provider.redact(model_resp.rationale) if model_resp.ok else "",
                    uncertainties_json=json.dumps(
                        [self._ai_provider.redact(u) for u in model_resp.uncertainties], ensure_ascii=False
                    ),
                    error_code=model_resp.errorCode,
                    error_message=safe_err_msg,
                    created_at=now,
                )
            else:
                assert isinstance(model_resp, RepairModelResponse)
                patch_valid = False
                schema_valid = False
                adapter_valid = False
                retest_ok = False
                candidate_spec_dict: dict[str, Any] | None = None
                diff_entries: list[dict[str, Any]] = []
                validation_diags: list[Diagnostic] = []
                adapter_checks: list[AdapterCheckResult] = []
                retest_report: RepairRetestReportDto | None = None
                err_code = model_resp.errorCode
                err_msg = safe_err_msg

                if not model_resp.ok:
                    status = "FAILED"
                else:
                    patch_res = validate_and_apply_patches(prepared.base_spec, model_resp.patches)
                    patch_valid = patch_res.ok
                    validation_diags.extend(patch_res.diagnostics)

                    if patch_valid:
                        val = validate_source(patch_res.candidateSpec)
                        schema_valid = val.valid and val.spec is not None
                        validation_diags.extend(val.diagnostics)

                        if schema_valid and val.spec is not None:
                            candidate_spec_dict = val.spec.model_dump(mode="json", exclude_none=True)
                            diff_entries = compute_spec_diff(prepared.base_spec, candidate_spec_dict)
                            for ta in prepared.target_adapters:
                                adapter = self._adapter_registry.get(ta.adapterId)
                                if adapter is None:
                                    continue
                                tv = ta.targetVersion or adapter.capabilities().targetVersions[0]
                                adapter_checks.append(adapter.check(val.spec, tv))
                            adapter_valid = all(c.ok for c in adapter_checks)
                            retest_ok, retest_report = self._retest_repair_candidate(prepared, val.spec)
                        else:
                            candidate_spec_dict = patch_res.candidateSpec
                            diff_entries = compute_spec_diff(prepared.base_spec, candidate_spec_dict)

                    if patch_valid and schema_valid and adapter_valid and retest_ok:
                        status = "REVIEW_REQUIRED"
                    else:
                        status = "RETEST_FAILED"
                        if not patch_valid and validation_diags:
                            err_code = validation_diags[0].code
                            err_msg = validation_diags[0].message
                        elif not schema_valid and validation_diags:
                            err_code = validation_diags[0].code
                            err_msg = validation_diags[0].message
                        elif not adapter_valid:
                            for ac in adapter_checks:
                                bad = [d for d in ac.diagnostics if d.severity == "error"]
                                if bad:
                                    err_code = bad[0].code
                                    err_msg = f"[{ac.adapterId}] {bad[0].message}"
                                    break
                        elif not retest_ok:
                            err_code = "REPAIR_RETEST_FAILED"
                            err_msg = "Candidate patch failed stage/4-stage retest on the bound snapshots."

                row = RepairRun(
                    id=repair_id,
                    project_id=prepared.project_id,
                    source_id=prepared.source_id,
                    task="rule_repair",
                    trigger_kind=prepared.trigger_kind,
                    source_test_run_id=prepared.source_test_run_id,
                    source_review_id=prepared.source_review_id,
                    affected_stages_json=json.dumps(prepared.affected_stages, ensure_ascii=False),
                    status=status,
                    provider_id=prepared.cfg.providerId,
                    model=prepared.model_name,
                    model_call_id=call_id,
                    base_revision=prepared.base_revision,
                    base_version_id=prepared.base_version_id,
                    base_spec_sha256=prepared.base_spec_sha256,
                    bound_samples_fingerprint=prepared.bound_samples_fingerprint,
                    bound_samples_json=json.dumps(bound_samples_dump, ensure_ascii=False),
                    target_adapters_json=json.dumps(target_adapters_dump, ensure_ascii=False),
                    sent_preview_json=json.dumps(prepared.sent_preview_summary, ensure_ascii=False),
                    failure_diagnostics_json=json.dumps(failure_diags_dump, ensure_ascii=False),
                    patches_json=json.dumps(
                        [p.model_dump(mode="json") for p in model_resp.patches], ensure_ascii=False
                    ),
                    candidate_spec_json=json.dumps(candidate_spec_dict, ensure_ascii=False)
                    if candidate_spec_dict is not None
                    else None,
                    diff_json=json.dumps(diff_entries, ensure_ascii=False),
                    rationale=self._ai_provider.redact(model_resp.rationale) if model_resp.ok else "",
                    uncertainties_json=json.dumps(
                        [self._ai_provider.redact(u) for u in model_resp.uncertainties], ensure_ascii=False
                    ),
                    validation_diagnostics_json=json.dumps(
                        [d.model_dump(mode="json") for d in validation_diags], ensure_ascii=False
                    ),
                    adapter_checks_json=json.dumps(
                        [c.model_dump(mode="json") for c in adapter_checks], ensure_ascii=False
                    ),
                    patch_valid=patch_valid,
                    schema_valid=schema_valid,
                    adapter_valid=adapter_valid,
                    retest_ok=retest_ok,
                    retest_report_json=retest_report.model_dump_json() if retest_report is not None else None,
                    error_code=err_code,
                    error_message=self._ai_provider.redact(err_msg) if err_msg else None,
                    created_at=now,
                )

            session.add(row)
            session.flush()
            dto = self._repair_to_dto(session, row)

            if pre_commit_hook is not None:
                pre_commit_hook(session)
            if on_before_commit is not None:
                on_before_commit(session, dto)

            session.commit()
            return dto

    async def run_repair_sync(self, req: StartRepairRequest) -> RepairRunResponse:
        prepared = self.prepare_repair_execution(req, consume_token=True)
        if prepared.task == "rule_review":
            assert prepared.review_req is not None
            resp: ReviewModelResponse | RepairModelResponse = await self._ai_provider.review_rules(
                prepared.cfg, prepared.model_name, prepared.review_req
            )
        else:
            assert prepared.repair_req is not None
            resp = await self._ai_provider.repair_rules(
                prepared.cfg, prepared.model_name, prepared.repair_req
            )
        return self.persist_repair_result(prepared, resp)

    def list_repairs(self, project_id: str) -> list[RepairRunResponse]:
        with self._session_factory() as session:
            self._load_project_bundle(session, project_id)
            rows = session.execute(
                select(RepairRun)
                .where(RepairRun.project_id == project_id)
                .order_by(RepairRun.created_at.desc())
            ).scalars().all()
            return [self._repair_to_dto(session, r) for r in rows]

    def get_repair(self, repair_id: str) -> RepairRunResponse:
        with self._session_factory() as session:
            row = session.get(RepairRun, repair_id)
            if row is None:
                raise EngineAppError(404, "REPAIR_NOT_FOUND", f"Repair run '{repair_id}' was not found.")
            return self._repair_to_dto(session, row)

    def apply_repair(self, repair_id: str, req: ApplyRepairRequest) -> ApplyRepairResponse:
        now = _utc_now()
        with self._session_factory() as session:
            repair = session.get(RepairRun, repair_id)
            if repair is None:
                raise EngineAppError(404, "REPAIR_NOT_FOUND", f"Repair run '{repair_id}' was not found.")
            if repair.task != "rule_repair":
                raise EngineAppError(
                    422,
                    "REPAIR_NOT_APPLICABLE",
                    "Review-only runs cannot be directly applied as rule versions.",
                    field_path="task",
                )
            if repair.status in ("APPLIED", "DISCARDED"):
                raise EngineAppError(
                    409,
                    "REPAIR_ALREADY_RESOLVED",
                    f"Repair candidate '{repair_id}' already has status '{repair.status}'.",
                )
            if (
                repair.status != "REVIEW_REQUIRED"
                or not repair.patch_valid
                or not repair.schema_valid
                or not repair.adapter_valid
                or not repair.retest_ok
                or not repair.candidate_spec_json
            ):
                raise EngineAppError(
                    422,
                    "REPAIR_RETEST_FAILED",
                    "Repair candidate failed patch, schema, adapter, or retest verification and cannot be applied.",
                )

            candidate_spec_raw = json.loads(repair.candidate_spec_json)
            validation = validate_source(candidate_spec_raw)
            if not validation.valid or validation.spec is None:
                raise EngineAppError(
                    422,
                    "INVALID_CANDIDATE_SPEC",
                    "Repair candidate failed SourceSpec v1 validation.",
                )

            project = session.get(Project, repair.project_id)
            source = session.get(SourceModel, repair.source_id)
            website = session.get(Website, source.website_id) if source is not None else None
            if project is None or source is None or website is None:
                raise EngineAppError(404, "PROJECT_NOT_FOUND", "Associated project, website, or source not found.")

            if project.revision != repair.base_revision:
                session.rollback()
                raise EngineAppError(
                    409,
                    "REPAIR_STALE_BASE_REVISION",
                    f"Repair candidate was generated at revision {repair.base_revision}, but project is now at revision {project.revision}. Please regenerate.",
                    field_path="baseRevision",
                )

            if req.expectedRevision != project.revision:
                session.rollback()
                raise EngineAppError(
                    409,
                    "REVISION_CONFLICT",
                    f"Project revision mismatch (expected {req.expectedRevision}, current {project.revision}).",
                    field_path="expectedRevision",
                )

            if repair.base_version_id is not None and source.current_version_id != repair.base_version_id:
                session.rollback()
                raise EngineAppError(
                    409,
                    "REPAIR_STALE_BASE_VERSION",
                    "Active rule version changed after repair candidate was generated.",
                    field_path="baseVersionId",
                )

            if req.expectedBaseVersionId is not None:
                expected_base = repair.base_version_id if repair.base_version_id is not None else source.current_version_id
                if req.expectedBaseVersionId != expected_base:
                    session.rollback()
                    raise EngineAppError(
                        409,
                        "REPAIR_STALE_BASE_VERSION",
                        "Base rule version mismatch.",
                        field_path="expectedBaseVersionId",
                    )

            bound_raw = json.loads(repair.bound_samples_json or "{}")
            bound_refs = {k: StageSnapshotSummary.model_validate(v) for k, v in bound_raw.items()}

            if repair.base_version_id is None:
                draft_spec_now, draft_samples_now = self._load_draft_spec_and_samples(session, project, website, source)
                if canonical_spec_sha256(draft_spec_now) != repair.base_spec_sha256:
                    session.rollback()
                    raise EngineAppError(
                        409,
                        "REPAIR_STALE_BASE_REVISION",
                        "Draft rules changed after repair candidate was generated.",
                        field_path="baseSpecSha256",
                    )
                if self._samples_fingerprint_from_summaries(draft_samples_now) != repair.bound_samples_fingerprint:
                    session.rollback()
                    raise EngineAppError(
                        409,
                        "REPAIR_SAMPLES_STALE",
                        "Bound draft stage samples changed after repair candidate was generated.",
                        field_path="samples",
                    )
            else:
                ver_links = session.execute(
                    select(RuleSetSample).where(RuleSetSample.rule_set_id == repair.base_version_id)
                ).scalars().all()
                ver_map = {row.stage: row.snapshot_id for row in ver_links}
                if {k: v.snapshotId for k, v in bound_refs.items()} != ver_map:
                    session.rollback()
                    raise EngineAppError(
                        409,
                        "REPAIR_SAMPLES_STALE",
                        "Base version sample bindings do not match repair candidate.",
                        field_path="samples",
                    )
                draft_spec_now, draft_samples_now = self._load_draft_spec_and_samples(session, project, website, source)
                if (
                    canonical_spec_sha256(draft_spec_now) != repair.base_spec_sha256
                    or self._samples_fingerprint_from_summaries(draft_samples_now) != repair.bound_samples_fingerprint
                ):
                    session.rollback()
                    raise EngineAppError(
                        409,
                        "REPAIR_DRAFT_DIVERGED_FROM_VERSION",
                        "Current draft rules or samples have diverged from the base rule version; applying would overwrite uncommitted draft edits.",
                        field_path="baseVersionId",
                    )

            for st, snap_sum in bound_refs.items():
                snap = session.get(PageSnapshot, snap_sum.snapshotId)
                if snap is None or snap.website_id != website.id or snap.sha256 != snap_sum.sha256:
                    session.rollback()
                    raise EngineAppError(
                        422,
                        "SNAPSHOT_UNAVAILABLE",
                        f"Bound snapshot '{snap_sum.snapshotId}' for stage '{st}' is missing or mismatched.",
                        field_path=f"samples.{st}",
                    )
                try:
                    read_snapshot_verified(self._snapshots_dir, snap.rel_path, snap.sha256)
                except (FileNotFoundError, ValueError) as exc:
                    session.rollback()
                    raise EngineAppError(
                        422,
                        "SNAPSHOT_UNAVAILABLE",
                        f"Bound snapshot '{snap_sum.snapshotId}' for stage '{st}' failed integrity verification: {exc}",
                        field_path=f"samples.{st}",
                    ) from exc

            proj_res = session.execute(
                update(Project)
                .where(Project.id == project.id, Project.revision == repair.base_revision)
                .values(revision=repair.base_revision + 1, updated_at=now)
            )
            if proj_res.rowcount != 1:
                session.rollback()
                raise EngineAppError(
                    409,
                    "REPAIR_STALE_BASE_REVISION",
                    "Project revision changed concurrently while applying repair.",
                    field_path="baseRevision",
                )

            prev_current_version_id = source.current_version_id
            max_ver = session.execute(
                select(func.coalesce(func.max(RuleSet.version), 0)).where(RuleSet.source_id == source.id)
            ).scalar_one()
            next_ver = int(max_ver) + 1
            rs_id = str(uuid.uuid4())
            canonical_spec = validation.spec.model_dump(mode="json", exclude_none=True)
            canonical_spec_json = json.dumps(canonical_spec, ensure_ascii=False)

            rs = RuleSet(
                id=rs_id,
                source_id=source.id,
                version=next_ver,
                schema_version=validation.spec.schemaVersion,
                spec_json=canonical_spec_json,
                parent_version_id=prev_current_version_id,
                origin="ai_repair",
                created_at=now,
            )
            session.add(rs)
            session.flush()

            for st, snap_sum in bound_refs.items():
                session.add(RuleSetSample(rule_set_id=rs_id, stage=st, snapshot_id=snap_sum.snapshotId))

            summary_text = (req.changeSummary or repair.rationale or "AI 修复确认应用").strip()[:500]
            prov = RuleSetProvenance(
                rule_set_id=rs_id,
                source_repair_id=repair.id,
                restored_from_version_id=None,
                change_summary=summary_text,
                created_at=now,
            )
            session.add(prov)

            rep_res = session.execute(
                update(RepairRun)
                .where(RepairRun.id == repair.id, RepairRun.status == "REVIEW_REQUIRED")
                .values(status="APPLIED", applied_version_id=rs_id, applied_at=now)
            )
            if rep_res.rowcount != 1:
                session.rollback()
                raise EngineAppError(
                    409,
                    "REPAIR_ALREADY_RESOLVED",
                    f"Repair candidate '{repair_id}' was already resolved concurrently.",
                )

            src_res = session.execute(
                update(SourceModel)
                .where(
                    SourceModel.id == source.id,
                    SourceModel.current_version_id == prev_current_version_id,
                )
                .values(
                    current_version_id=rs_id,
                    draft_spec_json=canonical_spec_json,
                    draft_samples_json=json.dumps({st: s.snapshotId for st, s in bound_refs.items()}, ensure_ascii=False),
                    draft_updated_at=now,
                )
            )
            if src_res.rowcount != 1:
                session.rollback()
                raise EngineAppError(
                    409,
                    "REPAIR_STALE_BASE_VERSION",
                    "Concurrent rule version update detected while applying repair.",
                    field_path="baseVersionId",
                )

            session.commit()
            session.expire_all()
            applied_rs = session.get(RuleSet, rs_id)
            applied_repair = session.get(RepairRun, repair.id)
            applied_prov = session.get(RuleSetProvenance, rs_id)
            assert applied_rs is not None and applied_repair is not None
            applied_version_dto = self._build_version_summary(
                applied_rs,
                sample_refs=bound_refs,
                provenance=applied_prov,
                restored_from_version=None,
            )
            repair_dto = self._repair_to_dto(session, applied_repair)
            project_id = project.id

        return ApplyRepairResponse(
            project=self.get_project_detail(project_id),
            appliedVersion=applied_version_dto,
            repair=repair_dto,
        )

    def discard_repair(self, repair_id: str) -> RepairRunResponse:
        now = _utc_now()
        with self._session_factory() as session:
            repair = session.get(RepairRun, repair_id)
            if repair is None:
                raise EngineAppError(404, "REPAIR_NOT_FOUND", f"Repair run '{repair_id}' was not found.")
            if repair.status in ("APPLIED", "DISCARDED"):
                raise EngineAppError(
                    409,
                    "REPAIR_ALREADY_RESOLVED",
                    f"Repair run '{repair_id}' already has status '{repair.status}'.",
                )
            repair.status = "DISCARDED"
            repair.discarded_at = now
            session.commit()
            return self._repair_to_dto(session, repair)

    def rollback_rule_version(
        self,
        source_id: str,
        version_id: str,
        req: RollbackRuleVersionRequest,
    ) -> RollbackVersionResponse:
        now = _utc_now()
        with self._session_factory() as session:
            source = session.get(SourceModel, source_id)
            if source is None:
                raise EngineAppError(404, "SOURCE_NOT_FOUND", f"Source '{source_id}' was not found.")
            project = session.get(Project, source.project_id)
            website = session.get(Website, source.website_id)
            if project is None or website is None:
                raise EngineAppError(500, "PROJECT_CORRUPTED", "Source missing project or website.")

            target_rs = session.get(RuleSet, version_id)
            if target_rs is None or target_rs.source_id != source_id:
                raise EngineAppError(404, "RULE_VERSION_NOT_FOUND", f"Rule version '{version_id}' not found.")

            if req.expectedCurrentVersionId is not None and source.current_version_id != req.expectedCurrentVersionId:
                raise EngineAppError(
                    409,
                    "VERSION_CONFLICT",
                    "Source current version changed concurrently. Reload versions before rolling back.",
                    field_path="expectedCurrentVersionId",
                )

            target_spec_raw = json.loads(target_rs.spec_json)
            validation = validate_source(target_spec_raw)
            if not validation.valid or validation.spec is None:
                raise EngineAppError(422, "INVALID_SOURCE_SPEC", "Target historical version failed SourceSpec validation.")

            sample_links = session.execute(
                select(RuleSetSample, PageSnapshot)
                .join(PageSnapshot, RuleSetSample.snapshot_id == PageSnapshot.id)
                .where(RuleSetSample.rule_set_id == target_rs.id)
            ).all()
            restored_refs: dict[str, StageSnapshotSummary] = {}
            for link, snap in sample_links:
                try:
                    read_snapshot_verified(self._snapshots_dir, snap.rel_path, snap.sha256)
                except (FileNotFoundError, ValueError) as exc:
                    raise EngineAppError(
                        422,
                        "VERSION_SNAPSHOT_UNAVAILABLE",
                        f"Historical snapshot '{snap.id}' for stage '{link.stage}' is unavailable: {exc}",
                        field_path=f"ruleSet.samples.{link.stage}",
                    ) from exc
                restored_refs[link.stage] = _snapshot_summary(snap)

            rev_res = session.execute(
                update(Project)
                .where(Project.id == project.id, Project.revision == req.expectedRevision)
                .values(revision=req.expectedRevision + 1, updated_at=now)
            )
            if rev_res.rowcount != 1:
                session.rollback()
                raise EngineAppError(
                    409,
                    "REVISION_CONFLICT",
                    f"Project revision mismatch (expected {req.expectedRevision}).",
                    field_path="expectedRevision",
                )

            prev_current_id = source.current_version_id
            max_ver = session.execute(
                select(func.coalesce(func.max(RuleSet.version), 0)).where(RuleSet.source_id == source_id)
            ).scalar_one()
            next_ver = int(max_ver) + 1
            new_rs_id = str(uuid.uuid4())
            canonical_spec = validation.spec.model_dump(mode="json", exclude_none=True)
            canonical_spec_json = json.dumps(canonical_spec, ensure_ascii=False)

            new_rs = RuleSet(
                id=new_rs_id,
                source_id=source_id,
                version=next_ver,
                schema_version=validation.spec.schemaVersion,
                spec_json=canonical_spec_json,
                parent_version_id=prev_current_id,
                origin="rollback",
                created_at=now,
            )
            session.add(new_rs)
            session.flush()

            for st, snap_sum in restored_refs.items():
                session.add(RuleSetSample(rule_set_id=new_rs_id, stage=st, snapshot_id=snap_sum.snapshotId))

            reason_text = (req.reason or f"回滚恢复至正式版本 v{target_rs.version}").strip()[:500]
            prov = RuleSetProvenance(
                rule_set_id=new_rs_id,
                source_repair_id=None,
                restored_from_version_id=target_rs.id,
                change_summary=reason_text,
                created_at=now,
            )
            session.add(prov)

            cas_res = session.execute(
                update(SourceModel)
                .where(
                    SourceModel.id == source_id,
                    SourceModel.current_version_id == prev_current_id,
                )
                .values(
                    current_version_id=new_rs_id,
                    draft_spec_json=canonical_spec_json,
                    draft_samples_json=json.dumps({st: s.snapshotId for st, s in restored_refs.items()}, ensure_ascii=False),
                    draft_updated_at=now,
                )
            )
            if cas_res.rowcount != 1:
                session.rollback()
                raise EngineAppError(
                    409,
                    "VERSION_CONFLICT",
                    "Concurrent rule version save detected during rollback.",
                    field_path="expectedCurrentVersionId",
                )

            session.commit()
            session.expire_all()
            created_rs = session.get(RuleSet, new_rs_id)
            created_prov = session.get(RuleSetProvenance, new_rs_id)
            assert created_rs is not None
            created_version_dto = self._build_version_summary(
                created_rs,
                sample_refs=restored_refs,
                provenance=created_prov,
                restored_from_version=target_rs.version,
            )
            project_id = project.id
            restored_from_id = target_rs.id
            restored_from_ver = target_rs.version

        return RollbackVersionResponse(
            project=self.get_project_detail(project_id),
            createdVersion=created_version_dto,
            restoredFromVersionId=restored_from_id,
            restoredFromVersion=restored_from_ver,
        )

    # ---- P4 Community Submission Package, Local Import & Update Diff ----

    @staticmethod
    def _excluded_private_descriptions() -> list[str]:
        return [
            "htmlSnapshots (本机网页 HTML 快照原文)",
            "extractedChapterBody (提取出的章节正文与书名内容)",
            "cookiesAndProfiles (专用浏览器 Profile 与 Cookie 状态)",
            "apiKeysAndCredentials (AI Provider 密钥与凭据引用)",
            "localFilePaths (本机磁盘目录与快照路径)",
            "rawDiagnostics (未脱敏原始调试堆栈与请求日志)",
            "aiRequestHistory (模型调用历史与提示词记录)",
        ]

    @staticmethod
    def _build_public_fields_summary(
        manifest_obj: dict[str, Any],
        source_obj: dict[str, Any],
    ) -> list[PublicFieldItem]:
        targets_desc = ", ".join(
            f"{t['adapterId']}@{t['targetVersion']} ({t['compatibilityStatus']})"
            for t in manifest_obj.get("targets", [])
        )
        te = manifest_obj.get("testEvidence", {})
        stages_obj = te.get("stages", {})
        stages_desc = ", ".join(
            f"{st}: ok={stages_obj[st]['ok']}, hits={stages_obj[st]['matchCount']}"
            for st in STAGES
            if st in stages_obj
        )
        assertion_types = te.get("assertionTypes", [])
        assertions_desc = ", ".join(str(t) for t in assertion_types) if assertion_types else "无"
        return [
            PublicFieldItem(fieldPath="manifest.id", label="社区条目 ID", valueSummary=str(manifest_obj["id"])),
            PublicFieldItem(
                fieldPath="manifest.revision", label="社区版本号", valueSummary=f"r{manifest_obj['revision']}"
            ),
            PublicFieldItem(fieldPath="manifest.name", label="展示名称", valueSummary=str(manifest_obj["name"])),
            PublicFieldItem(
                fieldPath="manifest.contributor", label="贡献者", valueSummary=str(manifest_obj["contributor"])
            ),
            PublicFieldItem(fieldPath="manifest.license", label="开源许可", valueSummary=str(manifest_obj["license"])),
            PublicFieldItem(
                fieldPath="manifest.changeSummary", label="变更摘要", valueSummary=str(manifest_obj["changeSummary"])
            ),
            PublicFieldItem(
                fieldPath="manifest.source.baseUrl",
                label="来源站点",
                valueSummary=f"{manifest_obj['source']['baseUrl']} ({manifest_obj['source']['originType']})",
            ),
            PublicFieldItem(fieldPath="manifest.targets", label="目标适配器", valueSummary=targets_desc),
            PublicFieldItem(
                fieldPath="manifest.testEvidence",
                label="公开四段联测摘要",
                valueSummary=f"allStagesPassed={te.get('allStagesPassed', False)}; {stages_desc}; assertionTypes=[{assertions_desc}]",
            ),
            PublicFieldItem(
                fieldPath="source.spec",
                label="规范规则摘要 (SourceSpec v1)",
                valueSummary=f"sha256={manifest_obj['specSha256'][:16]}...",
            ),
            PublicFieldItem(
                fieldPath="source.search.urlTemplate",
                label="检索模板",
                valueSummary=str(source_obj.get("search", {}).get("urlTemplate", "")),
            ),
        ]

    def _evaluate_submission_package(
        self,
        source_id: str,
        req: PreviewSubmissionPackageRequest,
    ) -> tuple[PreviewSubmissionPackageResponse, str | None, str | None]:
        diagnostics: list[Diagnostic] = []
        clean_entry_id = req.entryId.strip()
        clean_license = req.license.strip()
        clean_contributor = req.contributor.strip()
        clean_change_summary = req.changeSummary.strip()
        target_dir = f"community/submissions/{clean_entry_id}/r{req.revision}"

        if not ENTRY_ID_RE.match(clean_entry_id):
            diagnostics.append(
                Diagnostic(
                    severity="error",
                    category="schema",
                    code="INVALID_ENTRY_ID",
                    message="entryId must match ^[a-z0-9][a-z0-9-]{2,63}$.",
                    fieldPath="entryId",
                )
            )
        if not clean_license:
            diagnostics.append(
                Diagnostic(
                    severity="error",
                    category="schema",
                    code="LICENSE_MISSING",
                    message="license is required for community submission.",
                    fieldPath="license",
                )
            )
        elif clean_license not in ALLOWED_COMMUNITY_LICENSES:
            diagnostics.append(
                Diagnostic(
                    severity="error",
                    category="schema",
                    code="UNSUPPORTED_LICENSE",
                    message=f"license '{clean_license}' must be one of: {', '.join(ALLOWED_COMMUNITY_LICENSES)}.",
                    fieldPath="license",
                )
            )

        with self._session_factory() as session:
            source = session.get(SourceModel, source_id)
            if source is None:
                raise EngineAppError(404, "SOURCE_NOT_FOUND", f"Source '{source_id}' was not found.")
            project = session.get(Project, source.project_id)
            website = session.get(Website, source.website_id)
            if project is None or website is None:
                raise EngineAppError(500, "PROJECT_CORRUPTED", "Source missing project or website.")

            rs = session.get(RuleSet, req.versionId)
            if rs is None or rs.source_id != source_id:
                raise EngineAppError(404, "RULE_VERSION_NOT_FOUND", f"Rule version '{req.versionId}' not found.")

            raw_spec = json.loads(rs.spec_json)
            spec_validation = validate_source(raw_spec)
            if not spec_validation.valid or spec_validation.spec is None:
                diagnostics.extend(spec_validation.diagnostics)
                return (
                    PreviewSubmissionPackageResponse(
                        eligible=False,
                        versionId=rs.id,
                        versionNumber=rs.version,
                        entryId=clean_entry_id,
                        revision=req.revision,
                        targetDirectory=target_dir,
                        diagnostics=diagnostics,
                        excludedPrivateData=self._excluded_private_descriptions(),
                    ),
                    None,
                    None,
                )

            canonical_spec = spec_validation.spec.model_dump(mode="json", exclude_none=True)
            spec_sha = canonical_spec_sha256(canonical_spec)

            # 1. Verify all 4 bound snapshots on RuleSetSample and disk integrity
            sample_rows = session.execute(
                select(RuleSetSample).where(RuleSetSample.rule_set_id == rs.id)
            ).scalars().all()
            by_stage = {row.stage: row.snapshot_id for row in sample_rows}
            bound_summaries: dict[str, StageSnapshotSummary] = {}
            for stage in STAGES:
                snap_id = by_stage.get(stage)
                if not snap_id:
                    diagnostics.append(
                        Diagnostic(
                            severity="error",
                            category="runtime",
                            code="SUBMISSION_MISSING_STAGE_SAMPLE",
                            message=f"Formal version v{rs.version} is missing bound snapshot for stage '{stage}'.",
                            fieldPath=f"version.samples.{stage}",
                        )
                    )
                    continue
                snap = session.get(PageSnapshot, snap_id)
                if snap is None:
                    diagnostics.append(
                        Diagnostic(
                            severity="error",
                            category="runtime",
                            code="SUBMISSION_SNAPSHOT_UNAVAILABLE",
                            message=f"Bound snapshot '{snap_id}' for stage '{stage}' was not found.",
                            fieldPath=f"version.samples.{stage}",
                        )
                    )
                    continue
                try:
                    read_snapshot_verified(self._snapshots_dir, snap.rel_path, snap.sha256)
                except (FileNotFoundError, ValueError) as exc:
                    diagnostics.append(
                        Diagnostic(
                            severity="error",
                            category="runtime",
                            code="SUBMISSION_SNAPSHOT_DIGEST_MISMATCH",
                            message=f"Bound snapshot for stage '{stage}' failed integrity check: {exc}",
                            fieldPath=f"version.samples.{stage}",
                        )
                    )
                    continue
                bound_summaries[stage] = _snapshot_summary(snap)

            # 2. Verify a 4-stage TestRun bound specifically to rs.id
            all_runs = session.execute(
                select(TestRun).where(TestRun.source_id == source_id).order_by(TestRun.created_at.desc())
            ).scalars().all()
            version_runs = [r for r in all_runs if r.rule_set_id == rs.id]
            matched_run: TestRun | None = None
            matched_results: dict[str, TestResult] = {}

            if not version_runs:
                if all_runs:
                    diagnostics.append(
                        Diagnostic(
                            severity="error",
                            category="runtime",
                            code="SUBMISSION_TEST_RUN_WRONG_VERSION",
                            message=(
                                f"Formal version v{rs.version} has no bound 4-stage chain test; "
                                "existing test runs belong to draft or another version."
                            ),
                            fieldPath="versionId",
                        )
                    )
                else:
                    diagnostics.append(
                        Diagnostic(
                            severity="error",
                            category="runtime",
                            code="SUBMISSION_MISSING_CHAIN_TEST",
                            message=f"Formal version v{rs.version} has no 4-stage chain test run.",
                            fieldPath="testEvidence",
                        )
                    )
            else:
                candidate_run = version_runs[0]
                matched_run = candidate_run
                if candidate_run.spec_sha256 != spec_sha:
                    diagnostics.append(
                        Diagnostic(
                            severity="error",
                            category="semantic",
                            code="SUBMISSION_SPEC_DIGEST_MISMATCH",
                            message=(
                                f"Test run '{candidate_run.id}' specSha256 does not match formal version v{rs.version}."
                            ),
                            fieldPath="testEvidence.specSha256",
                        )
                    )
                if len(bound_summaries) == len(STAGES):
                    bound_fp = self._samples_fingerprint_from_summaries(bound_summaries)
                    if candidate_run.samples_fingerprint != bound_fp:
                        diagnostics.append(
                            Diagnostic(
                                severity="error",
                                category="semantic",
                                code="SUBMISSION_SNAPSHOT_DIGEST_MISMATCH",
                                message=(
                                    f"Test run '{candidate_run.id}' bound snapshot fingerprint does not match "
                                    f"formal version v{rs.version}."
                                ),
                                fieldPath="testEvidence.samplesFingerprint",
                            )
                        )
                    else:
                        run_sample_refs = json.loads(candidate_run.sample_refs_json)
                        for st in STAGES:
                            ref_obj = run_sample_refs.get(st, {})
                            if ref_obj.get("sha256") != bound_summaries[st].sha256:
                                diagnostics.append(
                                    Diagnostic(
                                        severity="error",
                                        category="semantic",
                                        code="SUBMISSION_SNAPSHOT_DIGEST_MISMATCH",
                                        message=f"Test run snapshot SHA-256 mismatch on stage '{st}'.",
                                        fieldPath=f"testEvidence.stages.{st}.sampleSha256",
                                    )
                                )

                tr_rows = session.execute(
                    select(TestResult).where(TestResult.test_run_id == candidate_run.id)
                ).scalars().all()
                matched_results = {tr.stage: tr for tr in tr_rows}
                for st in STAGES:
                    tr = matched_results.get(st)
                    if tr is None:
                        diagnostics.append(
                            Diagnostic(
                                severity="error",
                                category="runtime",
                                code="SUBMISSION_MISSING_STAGE_RESULT",
                                message=f"Test run '{candidate_run.id}' is missing stage result '{st}'.",
                                fieldPath=f"testEvidence.stages.{st}",
                            )
                        )
                    elif not tr.ok or tr.match_count < 1:
                        diagnostics.append(
                            Diagnostic(
                                severity="error",
                                category="runtime",
                                code="SUBMISSION_CHAIN_TEST_FAILED",
                                message=f"Stage '{st}' failed or matched 0 items in test run '{candidate_run.id}'.",
                                fieldPath=f"testEvidence.stages.{st}",
                            )
                        )
                if not candidate_run.ok and not any(
                    d.code == "SUBMISSION_CHAIN_TEST_FAILED" for d in diagnostics
                ):
                    diagnostics.append(
                        Diagnostic(
                            severity="error",
                            category="runtime",
                            code="SUBMISSION_CHAIN_TEST_FAILED",
                            message=f"Chain test run '{candidate_run.id}' did not pass all 4 stages and assertions.",
                            fieldPath="testEvidence",
                        )
                    )

            # 3. Check all selected target adapters
            seen_target_keys: set[tuple[str, str]] = set()
            manifest_targets: list[dict[str, Any]] = []
            for idx, target in enumerate(req.targets):
                t_key = (target.adapterId, target.targetVersion)
                if t_key in seen_target_keys:
                    diagnostics.append(
                        Diagnostic(
                            severity="error",
                            category="adapter",
                            code="DUPLICATE_TARGET_DECLARATION",
                            message=f"Duplicate target '{target.adapterId}@{target.targetVersion}'.",
                            fieldPath=f"targets[{idx}]",
                        )
                    )
                    continue
                seen_target_keys.add(t_key)

                adapter = self._adapter_registry.get(target.adapterId)
                if adapter is None:
                    diagnostics.append(
                        Diagnostic(
                            severity="error",
                            category="adapter",
                            code="ADAPTER_NOT_FOUND",
                            message=f"Adapter '{target.adapterId}' is not registered.",
                            fieldPath=f"targets[{idx}].adapterId",
                        )
                    )
                    continue

                check_res = adapter.check(spec_validation.spec, target.targetVersion)
                if not check_res.ok:
                    for d in check_res.diagnostics:
                        if d.severity == "error":
                            diagnostics.append(d)
                    continue

                compat_status = (
                    "device-verified"
                    if target.evidenceType == "real-reader"
                    else ("fixture-verified" if target.evidenceType == "controlled-fixture" else "unverified-on-device")
                )
                target_entry: dict[str, Any] = {
                    "adapterId": target.adapterId,
                    "targetVersion": target.targetVersion,
                    "compatibilityStatus": compat_status,
                    "evidenceType": target.evidenceType,
                }
                if target.notes:
                    target_entry["notes"] = target.notes.strip()
                manifest_targets.append(target_entry)

            if diagnostics or matched_run is None or len(bound_summaries) != len(STAGES):
                return (
                    PreviewSubmissionPackageResponse(
                        eligible=False,
                        versionId=rs.id,
                        versionNumber=rs.version,
                        entryId=clean_entry_id,
                        revision=req.revision,
                        targetDirectory=target_dir,
                        specSha256=spec_sha,
                        matchedTestRunId=matched_run.id if matched_run else None,
                        diagnostics=diagnostics,
                        excludedPrivateData=self._excluded_private_descriptions(),
                    ),
                    None,
                    None,
                )

            # 4. Assemble strictly whitelisted & sanitized public manifest.json & source.json
            assertion_types: list[str] = []
            if matched_run.assertions_json:
                parsed_assertions = json.loads(matched_run.assertions_json)
                for k in sorted(parsed_assertions.keys()):
                    val = parsed_assertions[k]
                    if val is not None and str(val).strip():
                        assertion_types.append(str(k))

            stages_evidence: dict[str, Any] = {}
            for st in STAGES:
                snap_sum = bound_summaries[st]
                tr = matched_results[st]
                ev_input_kind = "controlled-fixture" if req.originType == "controlled-fixture" else snap_sum.inputKind
                stages_evidence[st] = {
                    "ok": True,
                    "matchCount": int(tr.match_count),
                    "sampleSha256": snap_sum.sha256,
                    "sampleByteSize": int(snap_sum.byteSize),
                    "inputKind": ev_input_kind,
                }

            display_name = (req.displayName or spec_validation.spec.name).strip()
            manifest_obj: dict[str, Any] = {
                "manifestVersion": 1,
                "id": clean_entry_id,
                "revision": req.revision,
                "kind": spec_validation.spec.kind,
                "name": display_name,
                "contributor": clean_contributor,
                "source": {
                    "siteName": project.name,
                    "baseUrl": spec_validation.spec.baseUrl,
                    "originType": req.originType,
                    "sourceSpecId": str(spec_validation.spec.id),
                },
                "license": clean_license,
                "changeSummary": clean_change_summary,
                "specSha256": spec_sha,
                "targets": manifest_targets,
                "testEvidence": {
                    "evidenceType": "controlled-fixture" if req.originType == "controlled-fixture" else "local-verified",
                    "verifiedAt": _iso(matched_run.created_at),
                    "sourceVersionNumber": rs.version,
                    "allStagesPassed": True,
                    "stages": stages_evidence,
                    "assertionTypes": assertion_types,
                    "samplesFingerprint": matched_run.samples_fingerprint,
                    "specSha256": spec_sha,
                },
            }

            validated_manifest, validated_spec, pair_diags = validate_submission_pair(
                manifest_obj,
                canonical_spec,
                manifest_path=f"{target_dir}/manifest.json",
                source_path=f"{target_dir}/source.json",
                adapter_registry=self._adapter_registry,
            )
            if validated_manifest is None or validated_spec is None or pair_diags:
                for pd in pair_diags:
                    diagnostics.append(
                        Diagnostic(
                            severity="error",
                            category="schema",
                            code=pd.code,
                            message=pd.message,
                            fieldPath=pd.fieldPath,
                        )
                    )
                return (
                    PreviewSubmissionPackageResponse(
                        eligible=False,
                        versionId=rs.id,
                        versionNumber=rs.version,
                        entryId=clean_entry_id,
                        revision=req.revision,
                        targetDirectory=target_dir,
                        specSha256=spec_sha,
                        matchedTestRunId=matched_run.id,
                        diagnostics=diagnostics,
                        excludedPrivateData=self._excluded_private_descriptions(),
                    ),
                    None,
                    None,
                )

            norm_manifest = validated_manifest.model_dump(mode="json", exclude_none=True)
            norm_source = validated_spec.model_dump(mode="json", exclude_none=True)
            manifest_json = json.dumps(norm_manifest, ensure_ascii=False, indent=2, sort_keys=True) + "\n"
            source_json = json.dumps(norm_source, ensure_ascii=False, indent=2, sort_keys=True) + "\n"
            preview_digest = hashlib.sha256(
                json.dumps(
                    {
                        "versionId": rs.id,
                        "entryId": clean_entry_id,
                        "revision": req.revision,
                        "manifest": norm_manifest,
                        "source": norm_source,
                    },
                    ensure_ascii=False,
                    sort_keys=True,
                    separators=(",", ":"),
                ).encode("utf-8")
            ).hexdigest()

            return (
                PreviewSubmissionPackageResponse(
                    eligible=True,
                    versionId=rs.id,
                    versionNumber=rs.version,
                    entryId=clean_entry_id,
                    revision=req.revision,
                    targetDirectory=target_dir,
                    previewDigest=preview_digest,
                    specSha256=spec_sha,
                    matchedTestRunId=matched_run.id,
                    diagnostics=[],
                    manifest=norm_manifest,
                    sourceSpec=norm_source,
                    publicFields=self._build_public_fields_summary(norm_manifest, norm_source),
                    excludedPrivateData=self._excluded_private_descriptions(),
                ),
                manifest_json,
                source_json,
            )

    def _purge_expired_submission_previews(self) -> None:
        now_mono = time.monotonic()
        expired = [k for k, v in self._submission_previews.items() if now_mono > float(v["expiresAt"])]
        for k in expired:
            self._submission_previews.pop(k, None)

    def preview_submission_package(
        self,
        source_id: str,
        req: PreviewSubmissionPackageRequest,
    ) -> PreviewSubmissionPackageResponse:
        self._purge_expired_submission_previews()
        preview, manifest_json, source_json = self._evaluate_submission_package(source_id, req)
        if preview.eligible and manifest_json is not None and source_json is not None and preview.previewDigest:
            token = f"subprev_{secrets.token_urlsafe(24)}"
            ttl = float(self._submission_preview_ttl_seconds)
            self._submission_previews[token] = {
                "sourceId": source_id,
                "versionId": preview.versionId,
                "previewDigest": preview.previewDigest,
                "manifestJson": manifest_json,
                "sourceJson": source_json,
                "expiresAt": time.monotonic() + ttl,
            }
            preview.previewToken = token
            preview.previewExpiresInSeconds = max(1, int(ttl))
            preview.manifestJson = manifest_json
            preview.sourceJson = source_json
        return preview

    def generate_submission_package(
        self,
        source_id: str,
        req: GenerateSubmissionPackageRequest,
    ) -> SubmissionPackageResponse:
        self._purge_expired_submission_previews()
        token = (req.previewToken or "").strip()
        if not token:
            raise EngineAppError(
                422,
                "SUBMISSION_PREVIEW_REQUIRED",
                "User must preview submission public fields and provide a server-issued previewToken before downloading.",
                field_path="previewToken",
            )
        stored = self._submission_previews.get(token)
        if stored is None:
            raise EngineAppError(
                409,
                "SUBMISSION_PREVIEW_INVALID_OR_EXPIRED",
                "Submission preview credential is missing, expired, or already used; re-preview before downloading.",
                field_path="previewToken",
            )
        if time.monotonic() > float(stored["expiresAt"]):
            self._submission_previews.pop(token, None)
            raise EngineAppError(
                409,
                "SUBMISSION_PREVIEW_EXPIRED",
                "Submission preview credential expired; re-preview before downloading.",
                field_path="previewToken",
            )
        if stored["sourceId"] != source_id or stored["versionId"] != req.versionId:
            raise EngineAppError(
                409,
                "SUBMISSION_PREVIEW_MISMATCH",
                "Submission preview credential is bound to a different source or formal version; re-preview first.",
                field_path="versionId",
            )
        if not req.userConfirmedPublicFields:
            raise EngineAppError(
                422,
                "SUBMISSION_CONFIRMATION_REQUIRED",
                "User must preview and explicitly confirm public fields before downloading submission package.",
                field_path="userConfirmedPublicFields",
            )

        preview, manifest_json, source_json = self._evaluate_submission_package(source_id, req)
        if not preview.eligible or manifest_json is None or source_json is None or preview.specSha256 is None:
            first = preview.diagnostics[0] if preview.diagnostics else None
            raise EngineAppError(
                422,
                first.code if first else "SUBMISSION_NOT_ELIGIBLE",
                first.message if first else "Formal version is not eligible for community submission.",
                field_path=first.fieldPath if first else "versionId",
            )
        if (
            stored["previewDigest"] != preview.previewDigest
            or stored["manifestJson"] != manifest_json
            or stored["sourceJson"] != source_json
            or (req.expectedPreviewDigest is not None and req.expectedPreviewDigest != preview.previewDigest)
        ):
            raise EngineAppError(
                409,
                "SUBMISSION_PREVIEW_STALE",
                "Submission public fields, bound formal version, or rules changed since preview; re-preview before downloading.",
                field_path="expectedPreviewDigest",
            )

        self._submission_previews.pop(token, None)

        manifest_sha = hashlib.sha256(manifest_json.encode("utf-8")).hexdigest()
        source_sha = hashlib.sha256(source_json.encode("utf-8")).hexdigest()
        zip_bytes = build_deterministic_submission_zip(
            preview.entryId,
            preview.revision,
            manifest_json,
            source_json,
        )
        archive_sha = hashlib.sha256(zip_bytes).hexdigest()
        return SubmissionPackageResponse(
            entryId=preview.entryId,
            revision=preview.revision,
            versionId=preview.versionId,
            versionNumber=preview.versionNumber,
            targetDirectory=preview.targetDirectory,
            manifestFilename="manifest.json",
            sourceFilename="source.json",
            archiveFilename=f"{preview.entryId}-r{preview.revision}-submission.zip",
            manifestJson=manifest_json,
            sourceJson=source_json,
            manifestSha256=manifest_sha,
            sourceSha256=source_sha,
            specSha256=preview.specSha256,
            archiveSha256=archive_sha,
            archiveBase64=base64.b64encode(zip_bytes).decode("ascii"),
            publicFields=preview.publicFields,
            excludedPrivateData=preview.excludedPrivateData,
        )

    def _validate_community_import_payload(
        self,
        req: CommunityImportPreviewRequest,
    ) -> dict[str, Any]:
        if not ENTRY_ID_RE.match(req.entryId.strip()):
            raise EngineAppError(
                422,
                "INVALID_ENTRY_ID",
                "entryId must match ^[a-z0-9][a-z0-9-]{2,63}$.",
                field_path="entryId",
            )
        validation = validate_source(req.spec)
        if not validation.valid or validation.spec is None:
            first = validation.diagnostics[0] if validation.diagnostics else None
            raise EngineAppError(
                422,
                first.code if first else "INVALID_SOURCE_SPEC",
                first.message if first else "Community source spec failed validation.",
                field_path=first.fieldPath if first else "spec",
            )
        canonical_spec = validation.spec.model_dump(mode="json", exclude_none=True)
        actual_sha = canonical_spec_sha256(canonical_spec)
        if actual_sha != req.specSha256.strip().lower():
            raise EngineAppError(
                422,
                "COMMUNITY_SPEC_DIGEST_MISMATCH",
                f"Expected specSha256 '{req.specSha256}' does not match validated SourceSpec '{actual_sha}'.",
                field_path="specSha256",
            )
        for label, obj in (
            ("spec", canonical_spec),
            (
                "metadata",
                {
                    "entryId": req.entryId,
                    "name": req.name,
                    "contributor": req.contributor,
                    "license": req.license,
                    "changeSummary": req.changeSummary or "",
                },
            ),
        ):
            unsafe = scan_forbidden_public_content(obj, file_path=label)
            if unsafe:
                raise EngineAppError(
                    422,
                    unsafe[0].code,
                    unsafe[0].message,
                    field_path=unsafe[0].fieldPath,
                )
        return canonical_spec

    def preview_community_import(self, req: CommunityImportPreviewRequest) -> CommunityImportPreviewResponse:
        canonical_spec = self._validate_community_import_payload(req)
        validated_spec = validate_source(canonical_spec).spec
        assert validated_spec is not None
        adapter_checks = [
            adapter.check(validated_spec, adapter.capabilities().targetVersions[0])
            for adapter in [
                self._adapter_registry.get(cap.id)
                for cap in self._adapter_registry.list_capabilities()
            ]
            if adapter is not None
        ]

        existing_refs: list[ExistingImportedProjectRef] = []
        with self._session_factory() as session:
            rows = session.execute(
                select(ProjectCommunityOrigin, Project)
                .join(Project, ProjectCommunityOrigin.project_id == Project.id)
                .where(ProjectCommunityOrigin.community_entry_id == req.entryId.strip())
                .order_by(Project.updated_at.desc())
            ).all()
            for origin_row, proj in rows:
                existing_refs.append(
                    ExistingImportedProjectRef(
                        projectId=proj.id,
                        projectName=proj.name,
                        importedRevision=origin_row.community_revision,
                        projectRevision=proj.revision,
                    )
                )

        return CommunityImportPreviewResponse(
            entryId=req.entryId.strip(),
            revision=req.revision,
            name=req.name.strip(),
            contributor=req.contributor.strip(),
            license=req.license.strip(),
            specSha256=req.specSha256.strip().lower(),
            spec=canonical_spec,
            adapterChecks=adapter_checks,
            existingProjects=existing_refs,
            localVerificationNote=(
                "导入后新项目在本机的测试状态默认为 UNTESTED；请在本机采集样本并运行四段联测以验证本地可用性。"
            ),
        )

    def import_community_source(
        self,
        req: CommunityImportConfirmRequest,
        *,
        pre_commit_hook: Callable[[Session], None] | None = None,
    ) -> ProjectDetailResponse:
        if not req.userConfirmedImport:
            raise EngineAppError(
                422,
                "IMPORT_CONFIRMATION_REQUIRED",
                "User must preview origin and rules and explicitly confirm import.",
                field_path="userConfirmedImport",
            )
        canonical_community_spec = self._validate_community_import_payload(req)
        now = _utc_now()
        project_id = str(uuid.uuid4())
        website_id = str(uuid.uuid4())
        source_id = str(uuid.uuid4())

        local_spec = json.loads(json.dumps(canonical_community_spec))
        local_spec["id"] = source_id
        project_name = (req.projectName or req.name).strip()[:120]

        with self._session_factory() as session:
            project = Project(
                id=project_id,
                name=project_name,
                kind="novel",
                revision=1,
                created_at=now,
                updated_at=now,
            )
            website = Website(
                id=website_id,
                project_id=project_id,
                base_url=str(canonical_community_spec["baseUrl"]).rstrip("/"),
                fetch_strategy="http",
                created_at=now,
            )
            source = SourceModel(
                id=source_id,
                project_id=project_id,
                website_id=website_id,
                current_version_id=None,
                draft_spec_json=json.dumps(local_spec, ensure_ascii=False),
                draft_samples_json="{}",
                draft_updated_at=now,
                created_at=now,
            )
            origin = ProjectCommunityOrigin(
                project_id=project_id,
                community_entry_id=req.entryId.strip(),
                community_revision=req.revision,
                community_spec_sha256=req.specSha256.strip().lower(),
                community_name=req.name.strip(),
                community_contributor=req.contributor.strip(),
                community_license=req.license.strip(),
                imported_spec_json=json.dumps(canonical_community_spec, ensure_ascii=False),
                imported_at=now,
            )
            session.add_all([project, website, source, origin])
            session.flush()
            if pre_commit_hook is not None:
                pre_commit_hook(session)
            session.commit()

        return self.get_project_detail(project_id)

    def _parse_community_import_file_to_preview_req(
        self,
        bundle_content: str,
    ) -> CommunityImportPreviewRequest:
        raw_bytes = bundle_content.encode("utf-8")
        bundle, err_code, err_msg = validate_community_import_bundle_bytes(
            raw_bytes,
            max_bytes=MAX_COMMUNITY_IMPORT_BUNDLE_BYTES,
            adapter_registry=self._adapter_registry,
        )
        if bundle is None:
            raise EngineAppError(
                422,
                err_code or "INVALID_IMPORT_BUNDLE",
                err_msg or "Community import file failed validation.",
                field_path="bundleContent",
            )
        return CommunityImportPreviewRequest(
            entryId=bundle.entryId,
            revision=bundle.revision,
            name=bundle.manifest.name,
            contributor=bundle.manifest.contributor,
            license=bundle.manifest.license,
            specSha256=bundle.integrity.specSha256,
            spec=bundle.source.model_dump(mode="json", exclude_none=True),
            changeSummary=bundle.manifest.changeSummary,
        )

    def preview_community_import_file(
        self,
        req: CommunityImportFilePreviewRequest,
    ) -> CommunityImportPreviewResponse:
        preview_req = self._parse_community_import_file_to_preview_req(req.bundleContent)
        return self.preview_community_import(preview_req)

    def import_community_file(
        self,
        req: CommunityImportFileConfirmRequest,
        *,
        pre_commit_hook: Callable[[Session], None] | None = None,
    ) -> ProjectDetailResponse:
        if not req.userConfirmedImport:
            raise EngineAppError(
                422,
                "IMPORT_CONFIRMATION_REQUIRED",
                "User must preview origin and rules and explicitly confirm import.",
                field_path="userConfirmedImport",
            )
        preview_req = self._parse_community_import_file_to_preview_req(req.bundleContent)
        confirm_req = CommunityImportConfirmRequest(
            **preview_req.model_dump(),
            projectName=req.projectName,
            userConfirmedImport=True,
        )
        return self.import_community_source(confirm_req, pre_commit_hook=pre_commit_hook)

    def compare_community_update(
        self,
        project_id: str,
        req: CommunityUpdateCompareRequest,
    ) -> CommunityUpdateCompareResponse:
        validation = validate_source(req.communitySpec)
        if not validation.valid or validation.spec is None:
            first = validation.diagnostics[0] if validation.diagnostics else None
            raise EngineAppError(
                422,
                first.code if first else "INVALID_SOURCE_SPEC",
                first.message if first else "Community spec failed validation.",
                field_path=first.fieldPath if first else "communitySpec",
            )
        canonical_comm_spec = validation.spec.model_dump(mode="json", exclude_none=True)
        actual_comm_sha = canonical_spec_sha256(canonical_comm_spec)
        if actual_comm_sha != req.communitySpecSha256.strip().lower():
            raise EngineAppError(
                422,
                "COMMUNITY_SPEC_DIGEST_MISMATCH",
                f"Community specSha256 '{req.communitySpecSha256}' does not match '{actual_comm_sha}'.",
                field_path="communitySpecSha256",
            )

        with self._session_factory() as session:
            project, website, source = self._load_project_bundle(session, project_id)
            origin = session.get(ProjectCommunityOrigin, project_id)
            if origin is None:
                raise EngineAppError(
                    422,
                    "NO_COMMUNITY_ORIGIN",
                    f"Project '{project_id}' was not imported from a community entry.",
                    field_path="projectId",
                )
            if origin.community_entry_id != req.entryId.strip():
                raise EngineAppError(
                    422,
                    "COMMUNITY_ENTRY_MISMATCH",
                    f"Project belongs to community entry '{origin.community_entry_id}', not '{req.entryId}'.",
                    field_path="entryId",
                )
            draft_spec, _ = self._load_draft_spec_and_samples(session, project, website, source)
            imported_spec = json.loads(origin.imported_spec_json)

        imported_norm = canonical_spec_without_id(imported_spec)
        draft_norm = canonical_spec_without_id(draft_spec)
        comm_norm = canonical_spec_without_id(canonical_comm_spec)

        imported_to_comm = [
            SpecDiffEntry.model_validate(d) for d in compute_spec_diff(imported_norm, comm_norm)
        ]
        draft_to_comm = [
            SpecDiffEntry.model_validate(d) for d in compute_spec_diff(draft_norm, comm_norm)
        ]
        has_local_edits = canonical_spec_sha256(draft_norm) != canonical_spec_sha256(imported_norm)
        has_update = (
            req.communityRevision > origin.community_revision
            or actual_comm_sha != origin.community_spec_sha256.lower()
        )

        return CommunityUpdateCompareResponse(
            projectId=project.id,
            projectName=project.name,
            entryId=origin.community_entry_id,
            importedRevision=origin.community_revision,
            importedSpecSha256=origin.community_spec_sha256,
            communityRevision=req.communityRevision,
            communitySpecSha256=actual_comm_sha,
            hasUpdate=has_update,
            hasLocalEdits=has_local_edits,
            importedToCommunityDiff=imported_to_comm,
            localDraftToCommunityDiff=draft_to_comm,
            recommendedAction="save_as_new_project" if has_update else "up_to_date",
        )
