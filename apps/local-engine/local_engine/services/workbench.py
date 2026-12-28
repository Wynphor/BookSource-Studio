"""Application service orchestrating P1 Novel MVP persistence, testing, AI/heuristics, and export."""

from __future__ import annotations

import base64
import hashlib
import inspect
import json
import secrets
import time
import uuid
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Iterator, Literal
from urllib.parse import urldefrag, urlparse

from sqlalchemy import delete, func, select, text, update
from sqlalchemy.orm import Session, sessionmaker

from adapters.base import AdapterCheckResult, AdapterExportError, AdapterRegistry
from adapters.code_novel_reader import CodeNovelReaderAdapter
from adapters.legado3 import Legado3Adapter
from core.css_subset import parse_http_url_origin
from core.heuristics import compute_spec_diff, suggest_full_spec
from core.inspector import build_dom_tree, preview_stage_with_hits
from core.legado_import import import_legado_book_source
from core.rule_engines import SampleFormat, looks_like_json_document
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
    scan_credential_form_fields,
    scan_forbidden_public_content,
    validate_community_import_bundle_bytes,
    validate_submission_pair,
)
from core.runner import (
    MAX_TOC_MAX_PAGES,
    ChainAssertions,
    ChainMode,
    ContentPageTrace,
    ContentPaginationReport,
    ContentVerificationScope,
    PageSample,
    SearchRequestRenderError,
    StageName,
    StageTestResult,
    StageVerificationStatus,
    TocPaginationReport,
    _normalize_url_for_compare,
    extract_toc_stop_urls,
    normalize_observed_redirects,
    render_search_request,
    test_book_chain_by_stage,
    test_chain_by_stage,
    test_explore_chain,
    test_explore_list,
    test_stage,
)
from core.source_spec import Diagnostic, canonical_spec_without_id, validate_source

from ..ai.contracts import (
    ConnectionValidationResult,
    CredentialStore,
    GenerateRequest,
    ProviderConfig,
    ProviderKind,
    ProviderKindInfo,
    RepairModelRequest,
    RepairModelResponse,
    ReviewModelRequest,
    ReviewModelResponse,
)
from ..ai.credentials import (
    CredentialStoreError,
    CredentialStoreMode,
    CredentialStoreStatus,
    ManagedCredentialStore,
)
from ..ai.router import describe_provider_kinds, provider_supports_list_models
from ..db.models import (
    AiProvider,
    ContentPageAlias,
    ExportRecord,
    ModelBinding,
    ModelCall,
    PageSnapshot,
    Project,
    ProjectCommunityOrigin,
    RepairRun,
    RuleCandidate,
    RuleSet,
    RuleSetContentPage,
    RuleSetProvenance,
    RuleSetSample,
    RuleSetTocPage,
    SnapshotRequestEvidence,
    SourceDraftContentPages,
    SourceDraftTocPages,
    SourceModel,
    TestCase,
    TestResult,
    TestRun,
    TestRunEntry,
    TestRunPagination,
    TestRunTocPagination,
    Website,
)
from ..db.session import (
    canonical_spec_sha256,
    compute_samples_fingerprint,
    read_snapshot_verified,
    write_export_atomic,
    write_snapshot_atomic,
)
from ..browser_profile import DedicatedProfileManager, InteractiveBrowserManager
from ..fetcher import DynamicBrowserFetcher, HttpFetcher
from ..schemas import (
    AdapterCheckRequest,
    AnalyzeWebsiteRequest,
    ApplyCandidateRequest,
    ApplyRepairRequest,
    ApplyRepairResponse,
    AutoCaptureContentPagesRequest,
    AutoCaptureContentPagesResponse,
    AutoCaptureTocPagesRequest,
    AutoCaptureTocPagesResponse,
    CandidateStagePreview,
    CaptureSearchRequest,
    CaptureSnapshotRequest,
    CaptureSnapshotResponse,
    ChainTestInputs,
    ClearWebsiteProfileRequest,
    ClearWebsiteProfileResponse,
    CloseWebsiteProfileResponse,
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
    ExploreBookChainSummary,
    ExportRecordResponse,
    GenerateCandidateRequest,
    GenerateCandidateResponse,
    GenerateSubmissionPackageRequest,
    LaunchWebsiteProfileRequest,
    LaunchWebsiteProfileResponse,
    LegadoImportCreateRequest,
    LegadoImportCreateResponse,
    LegadoImportPreviewRequest,
    LegadoImportPreviewResponse,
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
    RotateCredentialRequest,
    RuleCandidateResponse,
    RuleVersionSummary,
    RunChainTestRequest,
    RunTestCaseRequest,
    SampleDiffEntry,
    SaveTestCaseRequest,
    SetCredentialStoreModeRequest,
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
    TestCaseResponse,
    TestCaseRunSnapshot,
    TestExploreRequest,
    TestExploreResponse,
    TestRunResponse,
    UpdateProjectRequest,
    UpdateTestCaseRequest,
    UpsertBindingRequest,
    UpsertProviderRequest,
    VerificationStatus,
    VersionCompareResponse,
    WebsiteProfileStatusResponse,
)
from ..security import EngineAppError, sanitize_url_for_diagnostics, validate_ai_provider_endpoint

STAGES: tuple[StageName, ...] = ("search", "detail", "toc", "content")
BOOK_URL_STAGES: tuple[StageName, ...] = ("detail", "toc", "content")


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


def _parse_snapshot_evidence(
    evidence: SnapshotRequestEvidence | None,
) -> tuple[Literal["GET", "POST"] | None, str | None, list[dict[str, Any]] | None]:
    if evidence is None:
        return None, None, None
    req_method: Literal["GET", "POST"] | None = None
    if evidence.request_method in ("GET", "POST"):
        req_method = evidence.request_method  # type: ignore[assignment]
    body_sha = evidence.request_body_sha256.strip().lower() if evidence.request_body_sha256 else None
    obs_redirects: list[dict[str, Any]] | None = None
    if evidence.observed_redirects_json is not None:
        parsed_raw = json.loads(evidence.observed_redirects_json)
        obs_redirects = normalize_observed_redirects(parsed_raw)
    return req_method, body_sha, obs_redirects


def _infer_http_sample_format(
    explicit: SampleFormat | None,
    content_type: str | None,
    payload: str,
) -> SampleFormat | None:
    if explicit is not None:
        return explicit
    if content_type:
        ct = content_type.split(";", 1)[0].strip().lower()
        if ct == "application/json" or ct.endswith("+json"):
            return "json"
    if looks_like_json_document(payload):
        return "json"
    return None


def _snapshot_summary(
    snap: PageSnapshot,
    *,
    requested_url: str | None = None,
    evidence: SnapshotRequestEvidence | None = None,
) -> StageSnapshotSummary:
    req_method, body_sha, obs_redirects = _parse_snapshot_evidence(evidence)
    sample_fmt: SampleFormat | None = (
        snap.sample_format if snap.sample_format in ("html", "json") else None  # type: ignore[assignment]
    )
    return StageSnapshotSummary(
        snapshotId=snap.id,
        stage=snap.stage,  # type: ignore[arg-type]
        pageUrl=snap.page_url,
        requestedUrl=requested_url,
        inputKind=snap.input_kind,
        sha256=snap.sha256,
        byteSize=snap.byte_size,
        encoding=snap.encoding,
        sampleFormat=sample_fmt,
        requestMethod=req_method,
        requestBodySha256=body_sha,
        observedRedirects=obs_redirects,
        capturedAt=_iso(snap.captured_at),
    )


def _call_adapter_check(
    adapter: Any,
    spec: Any,
    target_version: str,
    *,
    content_samples: list[PageSample] | None = None,
    toc_sample: PageSample | None = None,
    toc_continuation_samples: list[PageSample] | None = None,
    search_sample: PageSample | None = None,
    search_observed_redirects: list[dict[str, Any]] | None = None,
) -> AdapterCheckResult:
    if isinstance(adapter, Legado3Adapter) and (
        spec.content.pagination is not None or spec.toc.nextPageUrl is not None
    ):
        return adapter.check(
            spec,
            target_version,
            content_samples=content_samples,
            toc_sample=toc_sample,
            toc_continuation_samples=toc_continuation_samples,
        )
    if isinstance(adapter, CodeNovelReaderAdapter):
        params = inspect.signature(adapter.check).parameters
        kwargs: dict[str, Any] = {}
        if "search_sample" in params and search_sample is not None:
            kwargs["search_sample"] = search_sample
        if "search_observed_redirects" in params and search_observed_redirects is not None:
            kwargs["search_observed_redirects"] = search_observed_redirects
        return adapter.check(spec, target_version, **kwargs)
    return adapter.check(spec, target_version)


def _spec_request_headers(draft_spec: dict[str, Any] | None) -> dict[str, str] | None:
    if not isinstance(draft_spec, dict):
        return None
    raw_headers = draft_spec.get("headers")
    if not isinstance(raw_headers, dict):
        return None
    out: dict[str, str] = {}
    mapping = (
        ("userAgent", "User-Agent"),
        ("referer", "Referer"),
        ("acceptLanguage", "Accept-Language"),
    )
    for key, http_name in mapping:
        val = raw_headers.get(key)
        if isinstance(val, str) and val.strip():
            out[http_name] = val.strip()
    return out or None


def _call_adapter_export(
    adapter: Any,
    spec: Any,
    target_version: str,
    *,
    content_samples: list[PageSample] | None = None,
    toc_sample: PageSample | None = None,
    toc_continuation_samples: list[PageSample] | None = None,
    search_sample: PageSample | None = None,
    search_observed_redirects: list[dict[str, Any]] | None = None,
    check_keyword: str | None = None,
) -> Any:
    if isinstance(adapter, Legado3Adapter):
        return adapter.export(
            spec,
            target_version,
            content_samples=content_samples,
            toc_sample=toc_sample,
            toc_continuation_samples=toc_continuation_samples,
            check_keyword=check_keyword,
        )
    if isinstance(adapter, CodeNovelReaderAdapter):
        params = inspect.signature(adapter.export).parameters
        kwargs: dict[str, Any] = {}
        if "search_sample" in params and search_sample is not None:
            kwargs["search_sample"] = search_sample
        if "search_observed_redirects" in params and search_observed_redirects is not None:
            kwargs["search_observed_redirects"] = search_observed_redirects
        return adapter.export(spec, target_version, **kwargs)
    return adapter.export(spec, target_version)


@dataclass(slots=True)
class _AcquiredCapture:
    page_url: str
    html_text: str
    input_kind: str
    requested_url: str | None = None
    decoded_charset: str = "utf-8"
    sample_format: SampleFormat | None = None
    request_method: Literal["GET", "POST"] | None = None
    request_body_sha256: str | None = None
    observed_redirects: list[dict[str, Any]] | None = None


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
        profile_manager: DedicatedProfileManager | None = None,
        interactive_browser: InteractiveBrowserManager | None = None,
    ) -> None:
        self._session_factory = session_factory
        self._snapshots_dir = snapshots_dir.resolve()
        self._exports_dir = exports_dir.resolve()
        self._http_fetcher = http_fetcher
        self._dynamic_fetcher = dynamic_fetcher
        self._profile_manager = profile_manager or dynamic_fetcher.profile_manager
        self._interactive_browser = interactive_browser or InteractiveBrowserManager(
            self._profile_manager,
            dynamic_fetcher.policy,
            controlled_test_only=dynamic_fetcher.controlled_test_only,
            timeout_seconds=dynamic_fetcher.timeout_seconds,
            ignore_https_errors=dynamic_fetcher.ignore_https_errors,
        )
        self._adapter_registry = adapter_registry
        self._credential_store = credential_store
        self._ai_provider: Any = ai_provider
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
            snap_ids = list(draft_sample_ids.values())
            snaps = session.execute(
                select(PageSnapshot).where(PageSnapshot.id.in_(snap_ids))
            ).scalars().all()
            snap_by_id = {s.id: s for s in snaps}
            aliases = self._load_alias_map(session, snap_ids)
            ev_map = self._load_request_evidence_map(session, snap_ids)
            for st, snap_id in draft_sample_ids.items():
                snap = snap_by_id.get(snap_id)
                if snap is not None:
                    stage_snapshots[st] = _snapshot_summary(
                        snap,
                        requested_url=aliases.get(snap.id),
                        evidence=ev_map.get(snap.id),
                    )
        return draft_spec, stage_snapshots

    @staticmethod
    def _get_draft_content_page_ids(session: Session, source_id: str) -> list[str]:
        row = session.get(SourceDraftContentPages, source_id)
        if row is None or not row.content_pages_json:
            return []
        return list(json.loads(row.content_pages_json))

    @staticmethod
    def _set_draft_content_page_ids(
        session: Session, source_id: str, page_ids: list[str], now: datetime
    ) -> None:
        encoded = json.dumps(page_ids, ensure_ascii=False)
        row = session.get(SourceDraftContentPages, source_id)
        if row is None:
            session.add(SourceDraftContentPages(source_id=source_id, content_pages_json=encoded, updated_at=now))
        else:
            row.content_pages_json = encoded
            row.updated_at = now

    @staticmethod
    def _load_alias_map(session: Session, snapshot_ids: list[str]) -> dict[str, str]:
        if not snapshot_ids:
            return {}
        rows = (
            session.execute(select(ContentPageAlias).where(ContentPageAlias.snapshot_id.in_(snapshot_ids)))
            .scalars()
            .all()
        )
        return {row.snapshot_id: row.requested_url for row in rows}

    @staticmethod
    def _load_request_evidence_map(
        session: Session, snapshot_ids: list[str]
    ) -> dict[str, SnapshotRequestEvidence]:
        if not snapshot_ids:
            return {}
        rows = (
            session.execute(
                select(SnapshotRequestEvidence).where(SnapshotRequestEvidence.snapshot_id.in_(snapshot_ids))
            )
            .scalars()
            .all()
        )
        return {row.snapshot_id: row for row in rows}

    def _load_draft_content_pages(self, session: Session, source: SourceModel) -> list[StageSnapshotSummary]:
        raw_ids = self._get_draft_content_page_ids(session, source.id)
        if not raw_ids:
            return []
        snaps = session.execute(select(PageSnapshot).where(PageSnapshot.id.in_(raw_ids))).scalars().all()
        snap_by_id = {s.id: s for s in snaps}
        aliases = self._load_alias_map(session, raw_ids)
        ev_map = self._load_request_evidence_map(session, raw_ids)
        return [
            _snapshot_summary(snap_by_id[sid], requested_url=aliases.get(sid), evidence=ev_map.get(sid))
            for sid in raw_ids
            if sid in snap_by_id
        ]

    @staticmethod
    def _get_draft_toc_page_ids(session: Session, source_id: str) -> list[str]:
        row = session.get(SourceDraftTocPages, source_id)
        if row is None or not row.toc_pages_json:
            return []
        return list(json.loads(row.toc_pages_json))

    @staticmethod
    def _set_draft_toc_page_ids(
        session: Session, source_id: str, page_ids: list[str], now: datetime
    ) -> None:
        encoded = json.dumps(page_ids, ensure_ascii=False)
        row = session.get(SourceDraftTocPages, source_id)
        if row is None:
            session.add(SourceDraftTocPages(source_id=source_id, toc_pages_json=encoded, updated_at=now))
        else:
            row.toc_pages_json = encoded
            row.updated_at = now

    def _load_draft_toc_pages(self, session: Session, source: SourceModel) -> list[StageSnapshotSummary]:
        raw_ids = self._get_draft_toc_page_ids(session, source.id)
        if not raw_ids:
            return []
        snaps = session.execute(select(PageSnapshot).where(PageSnapshot.id.in_(raw_ids))).scalars().all()
        snap_by_id = {s.id: s for s in snaps}
        aliases = self._load_alias_map(session, raw_ids)
        ev_map = self._load_request_evidence_map(session, raw_ids)
        return [
            _snapshot_summary(snap_by_id[sid], requested_url=aliases.get(sid), evidence=ev_map.get(sid))
            for sid in raw_ids
            if sid in snap_by_id
        ]

    @staticmethod
    def _samples_fingerprint_from_summaries(
        stage_snapshots: dict[str, StageSnapshotSummary],
        content_pages: list[StageSnapshotSummary] | None = None,
        toc_pages: list[StageSnapshotSummary] | None = None,
    ) -> str:
        payload: dict[str, Any] = {}
        for stage, summary in stage_snapshots.items():
            entry: dict[str, Any] = {
                "snapshotId": summary.snapshotId,
                "pageUrl": summary.pageUrl,
                "sha256": summary.sha256,
            }
            if summary.requestedUrl:
                entry["requestedUrl"] = summary.requestedUrl
            if summary.sampleFormat is not None:
                entry["sampleFormat"] = summary.sampleFormat
            if summary.requestMethod is not None:
                entry["requestMethod"] = summary.requestMethod
            if summary.requestBodySha256 is not None:
                entry["requestBodySha256"] = summary.requestBodySha256
            if summary.observedRedirects is not None:
                entry["observedRedirects"] = summary.observedRedirects
            payload[stage] = entry
        if content_pages:
            cp_list: list[dict[str, Any]] = []
            for summary in content_pages:
                item: dict[str, Any] = {
                    "snapshotId": summary.snapshotId,
                    "pageUrl": summary.pageUrl,
                    "sha256": summary.sha256,
                }
                if summary.requestedUrl:
                    item["requestedUrl"] = summary.requestedUrl
                cp_list.append(item)
            payload["contentPages"] = cp_list
        if toc_pages:
            tp_list: list[dict[str, Any]] = []
            for summary in toc_pages:
                item = {
                    "snapshotId": summary.snapshotId,
                    "pageUrl": summary.pageUrl,
                    "sha256": summary.sha256,
                }
                if summary.requestedUrl:
                    item["requestedUrl"] = summary.requestedUrl
                tp_list.append(item)
            payload["tocPages"] = tp_list
        return compute_samples_fingerprint(payload)

    @staticmethod
    def _attach_pagination_snapshot_ids(
        pagination: ContentPaginationReport | None,
        primary_summary: StageSnapshotSummary | None,
        content_pages: list[StageSnapshotSummary],
    ) -> None:
        if pagination is None:
            return
        by_sha_url = {(s.pageUrl, s.sha256): s.snapshotId for s in content_pages}
        by_url = {s.pageUrl: s.snapshotId for s in content_pages}
        by_req = {s.requestedUrl: s.snapshotId for s in content_pages if s.requestedUrl}
        for trace in pagination.pages:
            if trace.pageIndex == 1 and primary_summary is not None:
                trace.snapshotId = primary_summary.snapshotId
            elif trace.status in ("merged", "stopped"):
                trace.snapshotId = (
                    by_sha_url.get((trace.pageUrl, trace.sha256 or ""))
                    or by_url.get(trace.pageUrl)
                    or (by_req.get(trace.requestedUrl) if trace.requestedUrl else None)
                )

    @staticmethod
    def _attach_toc_pagination_snapshot_ids(
        pagination: TocPaginationReport | None,
        primary_summary: StageSnapshotSummary | None,
        toc_pages: list[StageSnapshotSummary],
    ) -> None:
        if pagination is None:
            return
        by_sha_url = {(s.pageUrl, s.sha256): s.snapshotId for s in toc_pages}
        by_url = {s.pageUrl: s.snapshotId for s in toc_pages}
        by_req = {s.requestedUrl: s.snapshotId for s in toc_pages if s.requestedUrl}
        for trace in pagination.pages:
            if trace.pageIndex == 1 and primary_summary is not None:
                trace.snapshotId = primary_summary.snapshotId
            elif trace.status in ("merged", "stopped"):
                trace.snapshotId = (
                    by_sha_url.get((trace.pageUrl, trace.sha256 or ""))
                    or by_url.get(trace.pageUrl)
                    or (by_req.get(trace.requestedUrl) if trace.requestedUrl else None)
                )

    @staticmethod
    def _validate_https_book_url(book_url: str, *, expected_base_url: str | None = None) -> tuple[str, str]:
        clean = book_url.strip()
        origin, err_code, err_msg = parse_http_url_origin(clean)
        if err_code is not None or origin is None:
            raise EngineAppError(422, err_code or "INVALID_BOOK_URL", err_msg or "Invalid bookUrl.", field_path="bookUrl")
        parsed = urlparse(clean)
        if parsed.scheme.lower() != "https" or not parsed.hostname:
            raise EngineAppError(422, "INVALID_BOOK_URL", "bookUrl must be an absolute https:// URL.", field_path="bookUrl")
        if expected_base_url is not None:
            expected_origin = parse_http_url_origin(expected_base_url)[0]
            if expected_origin != origin:
                raise EngineAppError(
                    422,
                    "CROSS_ORIGIN_BOOK_URL",
                    f"bookUrl origin '{origin}' does not match baseUrl origin '{expected_origin}'.",
                    field_path="bookUrl",
                )
        return clean, origin

    @staticmethod
    def _reconstruct_rendered_search_request(
        spec_raw: dict[str, Any] | None,
        keyword: str,
    ) -> dict[str, Any] | None:
        if not spec_raw or not keyword:
            return None
        val = validate_source(spec_raw)
        if not val.valid or val.spec is None:
            return None
        try:
            return render_search_request(val.spec, keyword).to_summary_dict()
        except SearchRequestRenderError:
            return None

    def _compute_verification_and_runs(
        self,
        session: Session,
        project: Project,
        source: SourceModel,
        draft_spec: dict[str, Any],
        stage_snapshots: dict[str, StageSnapshotSummary],
        content_pages: list[StageSnapshotSummary] | None = None,
        toc_pages: list[StageSnapshotSummary] | None = None,
    ) -> tuple[VerificationStatus, list[TestRunResponse]]:
        resolved_toc_pages = self._load_draft_toc_pages(session, source) if toc_pages is None else toc_pages
        current_spec_sha = canonical_spec_sha256(draft_spec)
        current_samples_fp = self._samples_fingerprint_from_summaries(
            stage_snapshots, content_pages, resolved_toc_pages
        )
        book_url_samples_fp = self._samples_fingerprint_from_summaries(
            {k: v for k, v in stage_snapshots.items() if k in BOOK_URL_STAGES},
            content_pages,
            resolved_toc_pages,
        )

        runs = session.execute(
            select(TestRun).where(TestRun.project_id == project.id).order_by(TestRun.created_at.desc())
        ).scalars().all()

        version_ids = {r.rule_set_id for r in runs if r.rule_set_id is not None}
        version_numbers: dict[str, int] = {}
        version_specs: dict[str, dict[str, Any]] = {}
        if version_ids:
            rs_rows = session.execute(select(RuleSet).where(RuleSet.id.in_(list(version_ids)))).scalars().all()
            version_numbers = {rs.id: rs.version for rs in rs_rows}
            version_specs = {rs.id: json.loads(rs.spec_json) for rs in rs_rows}

        run_pagination_by_id: dict[str, TestRunPagination] = {}
        run_toc_pagination_by_id: dict[str, TestRunTocPagination] = {}
        run_entries_by_id: dict[str, TestRunEntry] = {}
        if runs:
            run_ids = [r.id for r in runs]
            pg_rows = (
                session.execute(select(TestRunPagination).where(TestRunPagination.test_run_id.in_(run_ids)))
                .scalars()
                .all()
            )
            run_pagination_by_id = {row.test_run_id: row for row in pg_rows}
            toc_pg_rows = (
                session.execute(select(TestRunTocPagination).where(TestRunTocPagination.test_run_id.in_(run_ids)))
                .scalars()
                .all()
            )
            run_toc_pagination_by_id = {row.test_run_id: row for row in toc_pg_rows}
            entry_rows = (
                session.execute(select(TestRunEntry).where(TestRunEntry.test_run_id.in_(run_ids)))
                .scalars()
                .all()
            )
            run_entries_by_id = {row.test_run_id: row for row in entry_rows}

        run_dtos: list[TestRunResponse] = []
        for run in runs:
            is_version_run = run.rule_set_id is not None
            entry_row = run_entries_by_id.get(run.id)
            chain_mode: ChainMode = (
                entry_row.chain_mode  # type: ignore[assignment]
                if entry_row is not None and entry_row.chain_mode in ("full_chain", "book_url")
                else "full_chain"
            )
            entry_book_url = entry_row.entry_book_url if entry_row is not None else None
            expected_fp = book_url_samples_fp if chain_mode == "book_url" else current_samples_fp

            stale_reasons: list[str] = []
            if not is_version_run:
                if run.spec_sha256 != current_spec_sha:
                    stale_reasons.append("SPEC_CHANGED")
                if run.samples_fingerprint != expected_fp:
                    stale_reasons.append("SAMPLES_CHANGED")
            is_stale = len(stale_reasons) > 0

            sample_refs_raw = json.loads(run.sample_refs_json)
            sample_refs = {
                k: StageSnapshotSummary.model_validate(v)
                for k, v in sample_refs_raw.items()
            }
            stage_snapshot_ids = {k: v.snapshotId for k, v in sample_refs.items()}
            pg_row = run_pagination_by_id.get(run.id)
            run_content_pages = [
                StageSnapshotSummary.model_validate(v)
                for v in json.loads(pg_row.content_page_refs_json or "[]")
            ] if pg_row is not None else []
            run_content_pagination = (
                ContentPaginationReport.model_validate_json(pg_row.content_pagination_json)
                if pg_row is not None and pg_row.content_pagination_json
                else None
            )
            toc_pg_row = run_toc_pagination_by_id.get(run.id)
            run_toc_pages = [
                StageSnapshotSummary.model_validate(v)
                for v in json.loads(toc_pg_row.toc_page_refs_json or "[]")
            ] if toc_pg_row is not None else []
            run_toc_pagination = (
                TocPaginationReport.model_validate_json(toc_pg_row.toc_pagination_json)
                if toc_pg_row is not None and toc_pg_row.toc_pagination_json
                else None
            )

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
                    pagination=run_content_pagination if r.stage == "content" else None,
                    tocPagination=run_toc_pagination if r.stage == "toc" else None,
                    durationMs=r.duration_ms,
                )

            verified_stages: list[StageName] = []
            unverified_stages: list[StageName] = (
                json.loads(entry_row.unverified_stages_json)
                if entry_row is not None and entry_row.unverified_stages_json
                else (["search"] if chain_mode == "book_url" else [])
            )
            stage_statuses: dict[str, StageVerificationStatus] = {}
            for st in STAGES:
                if chain_mode == "book_url" and st == "search":
                    stage_statuses[st] = "UNVERIFIED"
                    continue
                st_res = stages_dto.get(st)
                if st_res is None:
                    stage_statuses[st] = "NOT_EXECUTED"
                elif st_res.ok:
                    stage_statuses[st] = "PASSED"
                    verified_stages.append(st)
                else:
                    stage_statuses[st] = "FAILED"

            assertions = ChainAssertions.model_validate_json(run.assertions_json) if run.assertions_json else None
            diags = [Diagnostic.model_validate(d) for d in json.loads(run.diagnostics_json)]
            rendered_search_req: dict[str, Any] | None = None
            if chain_mode == "full_chain" and run.keyword:
                if is_version_run and run.rule_set_id in version_specs:
                    rendered_search_req = self._reconstruct_rendered_search_request(
                        version_specs[run.rule_set_id], run.keyword
                    )
                elif not is_version_run and run.spec_sha256 == current_spec_sha:
                    rendered_search_req = self._reconstruct_rendered_search_request(draft_spec, run.keyword)
            run_dtos.append(
                TestRunResponse(
                    runId=run.id,
                    projectId=run.project_id,
                    sourceId=run.source_id,
                    testCase=TestCaseRunSnapshot.model_validate_json(entry_row.test_case_json)
                    if entry_row is not None and entry_row.test_case_json else None,
                    ruleSetId=run.rule_set_id,
                    targetKind="version" if is_version_run else "draft",
                    targetVersionNumber=version_numbers.get(run.rule_set_id) if run.rule_set_id else None,
                    chainMode=chain_mode,
                    entryBookUrl=entry_book_url,
                    verifiedStages=verified_stages,
                    unverifiedStages=unverified_stages,
                    stageStatuses=stage_statuses,
                    keyword=run.keyword,
                    renderedSearchUrl=run.rendered_search_url,
                    renderedSearchRequest=rendered_search_req,
                    ok=run.ok,
                    isStale=is_stale,
                    staleReasons=stale_reasons,
                    specSha256=run.spec_sha256,
                    samplesFingerprint=run.samples_fingerprint,
                    stageSnapshotIds=stage_snapshot_ids,
                    sampleRefs=sample_refs,
                    contentPageRefs=run_content_pages,
                    tocPageRefs=run_toc_pages,
                    contentVerificationScope=pg_row.content_verification_scope if pg_row is not None else None,  # type: ignore[arg-type]
                    tocVerificationScope=toc_pg_row.toc_verification_scope if toc_pg_row is not None else None,  # type: ignore[arg-type]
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
                status = "PARTIAL_PASSED" if latest_draft_run.chainMode == "book_url" else "PASSED"
            else:
                status = "FAILED"
        elif not run_dtos:
            status = "UNTESTED"
        else:
            latest_any = run_dtos[0]
            any_expected_fp = book_url_samples_fp if latest_any.chainMode == "book_url" else current_samples_fp
            if latest_any.specSha256 != current_spec_sha or latest_any.samplesFingerprint != any_expected_fp:
                status = "STALE"
            elif latest_any.ok:
                status = "PARTIAL_PASSED" if latest_any.chainMode == "book_url" else "PASSED"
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
            entryBookUrl=website.entry_book_url,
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
        clean_book_url: str | None = None
        if req.baseUrl and req.baseUrl.strip():
            clean_base = _validate_https_base_url(req.baseUrl)
            if req.bookUrl and req.bookUrl.strip():
                clean_book_url, _ = self._validate_https_book_url(req.bookUrl, expected_base_url=clean_base)
        else:
            assert req.bookUrl is not None
            clean_book_url, derived_origin = self._validate_https_book_url(req.bookUrl)
            clean_base = derived_origin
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
                entry_book_url=clean_book_url,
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
                draft_content_pages = self._load_draft_content_pages(session, source)
                status, _runs = self._compute_verification_and_runs(
                    session, project, source, draft_spec, stage_snapshots, draft_content_pages
                )
                summaries.append(self._build_project_summary(session, project, website, source, status))
            return summaries

    def get_project_detail(self, project_id: str) -> ProjectDetailResponse:
        with self._session_factory() as session:
            project, website, source = self._load_project_bundle(session, project_id)
            draft_spec, stage_snapshots = self._load_draft_spec_and_samples(session, project, website, source)
            draft_content_pages = self._load_draft_content_pages(session, source)
            draft_toc_pages = self._load_draft_toc_pages(session, source)
            draft_toc_pages = self._load_draft_toc_pages(session, source)
            validation = validate_source(draft_spec)
            status, run_dtos = self._compute_verification_and_runs(
                session, project, source, draft_spec, stage_snapshots, draft_content_pages, draft_toc_pages
            )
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
                stage_ids = [snap.id for _link, snap in links]
                stage_aliases = self._load_alias_map(session, stage_ids)
                stage_ev = self._load_request_evidence_map(session, stage_ids)
                sample_refs = {
                    link.stage: _snapshot_summary(
                        snap, requested_url=stage_aliases.get(snap.id), evidence=stage_ev.get(snap.id)
                    )
                    for link, snap in links
                }
                cp_links = session.execute(
                    select(RuleSetContentPage, PageSnapshot)
                    .join(PageSnapshot, RuleSetContentPage.snapshot_id == PageSnapshot.id)
                    .where(RuleSetContentPage.rule_set_id == rs.id)
                    .order_by(RuleSetContentPage.page_index.asc())
                ).all()
                cp_ids = [snap.id for _link, snap in cp_links]
                aliases = self._load_alias_map(session, cp_ids)
                cp_ev = self._load_request_evidence_map(session, cp_ids)
                content_page_refs = [
                    _snapshot_summary(snap, requested_url=aliases.get(snap.id), evidence=cp_ev.get(snap.id))
                    for _link, snap in cp_links
                ]
                toc_links = session.execute(
                    select(RuleSetTocPage, PageSnapshot)
                    .join(PageSnapshot, RuleSetTocPage.snapshot_id == PageSnapshot.id)
                    .where(RuleSetTocPage.rule_set_id == rs.id)
                    .order_by(RuleSetTocPage.page_index.asc())
                ).all()
                tp_ids = [snap.id for _link, snap in toc_links]
                tp_aliases = self._load_alias_map(session, tp_ids)
                tp_ev = self._load_request_evidence_map(session, tp_ids)
                toc_page_refs = [
                    _snapshot_summary(snap, requested_url=tp_aliases.get(snap.id), evidence=tp_ev.get(snap.id))
                    for _link, snap in toc_links
                ]
                prov, restored_ver_num = prov_map.get(rs.id, (None, None))
                versions.append(
                    self._build_version_summary(
                        rs,
                        sample_refs=sample_refs,
                        content_page_refs=content_page_refs,
                        toc_page_refs=toc_page_refs,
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
                contentContinuationSnapshots=draft_content_pages,
                tocContinuationSnapshots=draft_toc_pages,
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
                if website.entry_book_url:
                    entry_origin = parse_http_url_origin(website.entry_book_url)[0]
                    new_origin = parse_http_url_origin(clean_base)[0]
                    if entry_origin != new_origin:
                        website.entry_book_url = None
            if req.fetchStrategy is not None:
                website.fetch_strategy = req.fetchStrategy
            if req.draftSpec is not None:
                source.draft_spec_json = json.dumps(req.draftSpec, ensure_ascii=False)
                source.draft_updated_at = now

            session.commit()

        return self.get_project_detail(project_id)

    def _resolve_stage_capture_policy(
        self,
        website: Website,
        draft_spec: dict[str, Any],
        stage: StageName,
        *,
        target_url: str | None = None,
        enforce_strict_origins: bool = False,
    ) -> tuple[frozenset[str] | None, Literal["utf-8", "gbk"]]:
        """Compute stage-scoped allowed origins and default response decoding charset."""
        base_origin, _err, _msg = parse_http_url_origin(website.base_url)
        origins: set[str] = {base_origin} if base_origin else set()
        default_enc: Literal["utf-8", "gbk"] = "utf-8"

        val = validate_source(draft_spec)
        if val.valid and val.spec is not None:
            origins = set(val.spec.stage_allowed_origins(stage))
            if base_origin:
                origins.add(base_origin)
            default_enc = val.spec.effective_response_charset(stage)
        else:
            raw_site_enc = str(draft_spec.get("responseCharset") or "").strip().lower()
            if raw_site_enc == "gbk":
                default_enc = "gbk"
            if stage == "search" and isinstance(draft_spec.get("search"), dict):
                search_cfg = draft_spec["search"]
                raw_search_enc = str(search_cfg.get("responseCharset") or "").strip().lower()
                if raw_search_enc in ("utf-8", "gbk"):
                    default_enc = raw_search_enc  # type: ignore[assignment]
                raw_allowed = search_cfg.get("allowedOrigin")
                if isinstance(raw_allowed, str) and raw_allowed.strip():
                    decl_origin, d_err, _d_msg = parse_http_url_origin(raw_allowed.strip())
                    parsed_decl = urlparse(raw_allowed.strip())
                    if (
                        d_err is None
                        and decl_origin is not None
                        and parsed_decl.scheme.lower() == "https"
                        and not parsed_decl.query
                        and not parsed_decl.fragment
                        and (parsed_decl.path in ("", "/"))
                    ):
                        origins.add(decl_origin)

        # Preserve controlled_test fixture captures where baseUrl is a placeholder https://*.example.test
        # while the test server runs on an explicitly allowlisted local HTTP host:port.
        if (
            not enforce_strict_origins
            and target_url is not None
            and not self._http_fetcher.policy.strict_public_only
            and not any(self._http_fetcher.policy.is_explicitly_allowlisted(o) for o in origins)
            and self._http_fetcher.policy.is_explicitly_allowlisted(target_url)
        ):
            target_origin, t_err, _t_msg = parse_http_url_origin(target_url)
            if t_err is None and target_origin is not None:
                return frozenset({target_origin}), default_enc

        return (frozenset(origins) if origins else None), default_enc

    async def acquire_capture_html(
        self,
        website_id: str,
        req: CaptureSnapshotRequest,
    ) -> _AcquiredCapture:
        """Acquire raw HTML and verified page_url/input_kind according to capture mode."""
        if req.contentPageRole == "continuation" and req.stage != "content":
            raise EngineAppError(
                422,
                "INVALID_CONTENT_PAGE_ROLE",
                "contentPageRole='continuation' is only valid when stage='content'.",
                field_path="contentPageRole",
            )
        page_url = req.pageUrl.strip()
        requested_url = req.requestedUrl.strip() if req.requestedUrl and req.requestedUrl.strip() else None
        decoded_charset: str = req.responseEncoding or "utf-8"
        sample_format: SampleFormat | None = req.sampleFormat
        request_method: Literal["GET", "POST"] | None = None
        request_body_sha256: str | None = None
        observed_redirects: list[dict[str, Any]] | None = None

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
        else:
            with self._session_factory() as session:
                website = session.get(Website, website_id)
                if website is None:
                    raise EngineAppError(404, "WEBSITE_NOT_FOUND", f"Website '{website_id}' was not found.")
                project, _w, source = self._load_project_bundle(session, website.project_id)
                draft_spec, _ = self._load_draft_spec_and_samples(session, project, website, source)
                allowed_origins, default_resp_encoding = self._resolve_stage_capture_policy(
                    website, draft_spec, req.stage, target_url=page_url
                )
            if req.mode == "http":
                effective_enc: Literal["utf-8", "gbk"] = req.responseEncoding or default_resp_encoding
                fetched = await self._http_fetcher.fetch(
                    page_url,
                    headers=_spec_request_headers(draft_spec),
                    response_encoding=effective_enc,
                    allowed_origins=allowed_origins,
                )
                if _normalize_url_for_compare(fetched.final_url) != _normalize_url_for_compare(page_url):
                    requested_url = page_url
                page_url = fetched.final_url
                html_text = fetched.html
                input_kind = "http"
                decoded_charset = fetched.decoded_charset
                sample_format = _infer_http_sample_format(req.sampleFormat, fetched.response_content_type, html_text)
                request_method = "GET"
                request_body_sha256 = None
                observed_redirects = normalize_observed_redirects(fetched.observed_redirects)
            else:
                fetched = await self._dynamic_fetcher.fetch(
                    page_url,
                    profile_id=self._profile_manager.profile_id_for_website(website_id),
                    wait_selector=req.waitSelector,
                    allowed_origins=allowed_origins,
                )
                if _normalize_url_for_compare(fetched.final_url) != _normalize_url_for_compare(page_url):
                    requested_url = page_url
                page_url = fetched.final_url
                html_text = fetched.html
                input_kind = "playwright"
                decoded_charset = fetched.decoded_charset
                request_method = "GET"
                request_body_sha256 = None
                observed_redirects = normalize_observed_redirects(fetched.observed_redirects)

        if requested_url is not None and (
            _normalize_url_for_compare(requested_url) == _normalize_url_for_compare(page_url)
        ):
            requested_url = None

        # Verify PageSample invariants (size, digest) before touching disk/DB
        PageSample(
            pageUrl=page_url,
            requestedUrl=requested_url,
            stage=req.stage,
            inputKind="memory",
            sampleFormat=sample_format,
            html=html_text,
            requestMethod=request_method,
            requestBodySha256=request_body_sha256,
            observedRedirects=observed_redirects,
        )
        return _AcquiredCapture(
            page_url=page_url,
            html_text=html_text,
            input_kind=input_kind,
            requested_url=requested_url,
            decoded_charset=decoded_charset,
            sample_format=sample_format,
            request_method=request_method,
            request_body_sha256=request_body_sha256,
            observed_redirects=observed_redirects,
        )

    def commit_captured_snapshot(
        self,
        website_id: str,
        req: CaptureSnapshotRequest,
        *,
        page_url: str,
        html_text: str,
        input_kind: str,
        requested_url: str | None = None,
        decoded_charset: str | None = None,
        sample_format: SampleFormat | None = None,
        search_request: dict[str, Any] | None = None,
        request_method: Literal["GET", "POST"] | None = None,
        request_body_sha256: str | None = None,
        observed_redirects: list[dict[str, Any]] | None = None,
        pre_commit_hook: Callable[[Session], None] | None = None,
        on_before_commit: Callable[[Session, CaptureSnapshotResponse], None] | None = None,
    ) -> CaptureSnapshotResponse:
        """Atomically write snapshot to disk and bind it to project draft samples."""
        if req.contentPageRole == "continuation" and req.stage != "content":
            raise EngineAppError(
                422,
                "INVALID_CONTENT_PAGE_ROLE",
                "contentPageRole='continuation' is only valid when stage='content'.",
                field_path="contentPageRole",
            )
        if req.tocPageRole == "continuation" and req.stage != "toc":
            raise EngineAppError(
                422,
                "INVALID_TOC_PAGE_ROLE",
                "tocPageRole='continuation' is only valid when stage='toc'.",
                field_path="tocPageRole",
            )
        raw_bytes = html_text.encode("utf-8")
        snap_id = str(uuid.uuid4())
        rel_path = (
            f"{website_id}/content-page-{snap_id}.html"
            if req.contentPageRole == "continuation"
            else (
                f"{website_id}/toc-page-{snap_id}.html"
                if req.tocPageRole == "continuation"
                else f"{website_id}/{req.stage}-{snap_id}.html"
            )
        )
        written_path, digest, byte_size = write_snapshot_atomic(self._snapshots_dir, rel_path, raw_bytes)
        effective_requested_url = (
            requested_url.strip()
            if requested_url and requested_url.strip()
            else (
                req.requestedUrl.strip()
                if req.requestedUrl and req.requestedUrl.strip()
                else (
                    req.pageUrl.strip()
                    if req.mode != "manual"
                    and _normalize_url_for_compare(req.pageUrl.strip()) != _normalize_url_for_compare(page_url)
                    else None
                )
            )
        )
        if effective_requested_url is not None and (
            _normalize_url_for_compare(effective_requested_url) == _normalize_url_for_compare(page_url)
        ):
            effective_requested_url = None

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

                effective_sample_format: SampleFormat | None = sample_format if sample_format is not None else req.sampleFormat
                snap = PageSnapshot(
                    id=snap_id,
                    website_id=website_id,
                    stage=req.stage,
                    status="captured",
                    rel_path=rel_path,
                    sha256=digest,
                    byte_size=byte_size,
                    encoding="utf-8",
                    sample_format=effective_sample_format,
                    page_url=page_url,
                    input_kind=input_kind,
                    captured_at=now,
                )
                session.add(snap)
                session.flush()

                if effective_requested_url is not None:
                    session.add(ContentPageAlias(snapshot_id=snap_id, requested_url=effective_requested_url))

                evidence_row: SnapshotRequestEvidence | None = None
                if req.mode != "manual" and input_kind != "manual":
                    eff_method = request_method if request_method in ("GET", "POST") else None
                    eff_body_sha = (
                        request_body_sha256.strip().lower()
                        if request_body_sha256 and request_body_sha256.strip()
                        else None
                    )
                    eff_redirects = (
                        normalize_observed_redirects(observed_redirects)
                        if observed_redirects is not None
                        else None
                    )
                    if eff_method is not None or eff_body_sha is not None or eff_redirects is not None:
                        evidence_row = SnapshotRequestEvidence(
                            snapshot_id=snap_id,
                            request_method=eff_method,
                            request_body_sha256=eff_body_sha,
                            observed_redirects_json=(
                                json.dumps(eff_redirects, ensure_ascii=False) if eff_redirects is not None else None
                            ),
                        )
                        session.add(evidence_row)

                if req.contentPageRole == "continuation":
                    existing_ids = self._get_draft_content_page_ids(session, source.id)
                    existing_snaps = (
                        session.execute(select(PageSnapshot).where(PageSnapshot.id.in_(existing_ids))).scalars().all()
                        if existing_ids
                        else []
                    )
                    by_id = {s.id: s for s in existing_snaps}
                    norm_new = _normalize_url_for_compare(page_url)
                    replaced = False
                    updated_ids: list[str] = []
                    for old_id in existing_ids:
                        old_snap = by_id.get(old_id)
                        if old_snap is not None and _normalize_url_for_compare(old_snap.page_url) == norm_new:
                            if not replaced:
                                updated_ids.append(snap_id)
                                replaced = True
                        else:
                            updated_ids.append(old_id)
                    if not replaced:
                        updated_ids.append(snap_id)
                    self._set_draft_content_page_ids(session, source.id, updated_ids, now)
                elif req.tocPageRole == "continuation":
                    existing_ids = self._get_draft_toc_page_ids(session, source.id)
                    existing_snaps = (
                        session.execute(select(PageSnapshot).where(PageSnapshot.id.in_(existing_ids))).scalars().all()
                        if existing_ids
                        else []
                    )
                    by_id = {s.id: s for s in existing_snaps}
                    norm_new = _normalize_url_for_compare(page_url)
                    replaced = False
                    updated_ids = []
                    for old_id in existing_ids:
                        old_snap = by_id.get(old_id)
                        if old_snap is not None and _normalize_url_for_compare(old_snap.page_url) == norm_new:
                            if not replaced:
                                updated_ids.append(snap_id)
                                replaced = True
                        else:
                            updated_ids.append(old_id)
                    if not replaced:
                        updated_ids.append(snap_id)
                    self._set_draft_toc_page_ids(session, source.id, updated_ids, now)
                else:
                    draft_samples: dict[str, str] = (
                        json.loads(source.draft_samples_json) if source.draft_samples_json else {}
                    )
                    draft_samples[req.stage] = snap_id
                    source.draft_samples_json = json.dumps(draft_samples, ensure_ascii=False)
                source.draft_updated_at = now
                session.flush()

                new_revision = expected_rev + 1
                summary = _snapshot_summary(
                    snap,
                    requested_url=effective_requested_url,
                    evidence=evidence_row,
                )
                draft_spec, stage_snapshots = self._load_draft_spec_and_samples(session, project, website, source)
                draft_content_pages = self._load_draft_content_pages(session, source)
                draft_toc_pages = self._load_draft_toc_pages(session, source)
                verification, _ = self._compute_verification_and_runs(
                    session, project, source, draft_spec, stage_snapshots, draft_content_pages, draft_toc_pages
                )
                cap_resp = CaptureSnapshotResponse(
                    projectRevision=new_revision,
                    snapshot=summary,
                    verificationStatus=verification,
                    decodedCharset=decoded_charset,
                    searchRequest=search_request,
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
        acquired = await self.acquire_capture_html(website_id, req)
        return self.commit_captured_snapshot(
            website_id,
            req,
            page_url=acquired.page_url,
            html_text=acquired.html_text,
            input_kind=acquired.input_kind,
            requested_url=acquired.requested_url,
            decoded_charset=acquired.decoded_charset,
            sample_format=acquired.sample_format,
            request_method=acquired.request_method,
            request_body_sha256=acquired.request_body_sha256,
            observed_redirects=acquired.observed_redirects,
        )

    async def capture_search_snapshot(
        self,
        website_id: str,
        req: CaptureSearchRequest,
    ) -> CaptureSnapshotResponse:
        """Execute search request built from SourceSpec.search + keyword and atomically bind search snapshot."""
        keyword = req.keyword.strip()
        if not keyword:
            raise EngineAppError(
                422,
                "MISSING_SEARCH_KEYWORD",
                "Search capture requires a non-empty 'keyword'.",
                field_path="keyword",
                step="search_request_render",
                category="validation_error",
            )

        with self._session_factory() as session:
            website = session.get(Website, website_id)
            if website is None:
                raise EngineAppError(404, "WEBSITE_NOT_FOUND", f"Website '{website_id}' was not found.")
            project, _w, source = self._load_project_bundle(session, website.project_id)
            if req.expectedRevision is not None and project.revision != req.expectedRevision:
                raise EngineAppError(
                    409,
                    "REVISION_CONFLICT",
                    f"Project revision mismatch (expected {req.expectedRevision}, current {project.revision}).",
                    field_path="expectedRevision",
                )
            draft_spec, _ = self._load_draft_spec_and_samples(session, project, website, source)
            site_base_url = website.base_url

        target_spec_raw = req.spec if req.spec is not None else draft_spec
        validation = validate_source(target_spec_raw)
        if not validation.valid or validation.spec is None:
            search_diags = [
                d
                for d in validation.diagnostics
                if d.fieldPath == "search" or d.fieldPath.startswith("search.") or d.fieldPath == "responseCharset"
            ]
            first = search_diags[0] if search_diags else (validation.diagnostics[0] if validation.diagnostics else None)
            raise EngineAppError(
                422,
                "INVALID_SEARCH_SPEC",
                first.message if first else "Search configuration failed SourceSpec validation.",
                field_path=first.fieldPath if first else "search",
                step="search_spec_validation",
                category="validation_error",
                recovery_hint="请先在规则编辑器中修正搜索配置（URL 模板、跨域来源、POST 表单字段或编码设置）后再采集。",
                details={"diagnosticCode": first.code} if first else None,
            )

        spec = validation.spec
        expected_base_origin = parse_http_url_origin(site_base_url)[0]
        spec_base_origin = parse_http_url_origin(spec.baseUrl)[0]
        if expected_base_origin and spec_base_origin and expected_base_origin != spec_base_origin:
            raise EngineAppError(
                422,
                "INVALID_SEARCH_SPEC",
                f"Spec baseUrl origin '{spec_base_origin}' does not match project website baseUrl origin '{expected_base_origin}'.",
                field_path="baseUrl",
                step="search_spec_validation",
                category="validation_error",
            )

        try:
            rendered_req = render_search_request(spec, keyword)
        except SearchRequestRenderError as exc:
            raise EngineAppError(
                422,
                exc.code,
                exc.message,
                field_path=exc.field_path,
                step="search_request_render",
                category="validation_error",
                recovery_hint="搜索关键词包含当前编码无法表示的字符，请修改关键词或切换请求编码为 UTF-8。",
            ) from exc

        if req.mode == "playwright" and rendered_req.method == "POST":
            raise EngineAppError(
                422,
                "PLAYWRIGHT_POST_UNSUPPORTED",
                "Playwright dynamic fetch cannot submit POST form search requests; use HTTP mode.",
                field_path="mode",
                step="request_validation",
                category="validation_error",
                recovery_hint="POST 表单搜索仅支持 HTTP 采集模式，请切换为 HTTP 模式或人工粘贴 HTML。",
            )

        allowed_origins = set(rendered_req.allowed_origins)
        if req.mode == "http":
            fetched = await self._http_fetcher.fetch(
                rendered_req.url,
                method=rendered_req.method,
                body=rendered_req.body_bytes,
                headers=rendered_req.headers,
                response_encoding=rendered_req.response_charset,
                allowed_origins=allowed_origins,
            )
        else:
            fetched = await self._dynamic_fetcher.fetch(
                rendered_req.url,
                profile_id=self._profile_manager.profile_id_for_website(website_id),
                wait_selector=req.waitSelector,
                method="GET",
                allowed_origins=allowed_origins,
            )

        req_url_alias = (
            rendered_req.url
            if _normalize_url_for_compare(fetched.final_url) != _normalize_url_for_compare(rendered_req.url)
            else None
        )
        req_method: Literal["GET", "POST"] = rendered_req.method
        req_body_sha256 = (
            (fetched.request_body_sha256 or rendered_req.body_sha256)
            if req_method == "POST"
            else None
        )
        norm_observed_redirects = normalize_observed_redirects(fetched.observed_redirects)
        search_sample_format = _infer_http_sample_format(
            None, getattr(fetched, "response_content_type", None), fetched.html
        )
        # Validate PageSample invariants before writing anything to disk/DB
        PageSample(
            pageUrl=fetched.final_url,
            requestedUrl=req_url_alias,
            stage="search",
            inputKind="memory",
            sampleFormat=search_sample_format,
            html=fetched.html,
            requestMethod=req_method,
            requestBodySha256=req_body_sha256,
            observedRedirects=norm_observed_redirects,
        )

        search_request_summary: dict[str, Any] = {
            **rendered_req.to_summary_dict(),
            "finalUrl": fetched.final_url,
            "statusCode": fetched.status_code,
            "observedRedirects": fetched.observed_redirects,
            "replacementCount": fetched.replacement_count,
        }
        internal_req = CaptureSnapshotRequest(
            stage="search",
            mode=req.mode,
            pageUrl=rendered_req.url,
            requestedUrl=req_url_alias,
            waitSelector=req.waitSelector,
            expectedRevision=req.expectedRevision,
            responseEncoding=rendered_req.response_charset,
            sampleFormat=search_sample_format,
        )
        return self.commit_captured_snapshot(
            website_id,
            internal_req,
            page_url=fetched.final_url,
            html_text=fetched.html,
            input_kind=fetched.mode,
            requested_url=req_url_alias,
            decoded_charset=fetched.decoded_charset,
            sample_format=search_sample_format,
            search_request=search_request_summary,
            request_method=req_method,
            request_body_sha256=req_body_sha256,
            observed_redirects=norm_observed_redirects,
        )

    def remove_draft_content_page(
        self,
        project_id: str,
        snapshot_id: str | None,
        *,
        expected_revision: int,
    ) -> ProjectDetailResponse:
        now = _utc_now()
        with self._session_factory() as session:
            project, _website, source = self._load_project_bundle(session, project_id)
            res = session.execute(
                update(Project)
                .where(Project.id == project_id, Project.revision == expected_revision)
                .values(revision=expected_revision + 1, updated_at=now)
            )
            if res.rowcount != 1:
                session.rollback()
                raise EngineAppError(
                    409,
                    "REVISION_CONFLICT",
                    f"Project '{project_id}' revision mismatch (expected {expected_revision}).",
                    field_path="expectedRevision",
                )
            existing_ids = self._get_draft_content_page_ids(session, source.id)
            if snapshot_id is None:
                updated_ids: list[str] = []
            else:
                if snapshot_id not in existing_ids:
                    session.rollback()
                    raise EngineAppError(
                        404,
                        "CONTENT_PAGE_NOT_FOUND",
                        f"Continuation snapshot '{snapshot_id}' is not bound to this draft.",
                    )
                updated_ids = [sid for sid in existing_ids if sid != snapshot_id]
            self._set_draft_content_page_ids(session, source.id, updated_ids, now)
            source.draft_updated_at = now
            session.commit()
        return self.get_project_detail(project_id)

    async def auto_capture_content_pages(
        self,
        website_id: str,
        req: AutoCaptureContentPagesRequest,
    ) -> AutoCaptureContentPagesResponse:
        with self._session_factory() as session:
            website = session.get(Website, website_id)
            if website is None:
                raise EngineAppError(404, "WEBSITE_NOT_FOUND", f"Website '{website_id}' was not found.")
            project, _w, source = self._load_project_bundle(session, website.project_id)
            draft_spec, stage_snapshots = self._load_draft_spec_and_samples(session, project, website, source)
            draft_content_pages = self._load_draft_content_pages(session, source)
            draft_toc_pages = self._load_draft_toc_pages(session, source)
            current_status, _ = self._compute_verification_and_runs(
                session, project, source, draft_spec, stage_snapshots, draft_content_pages
            )
            current_rev = project.revision
            if req.expectedRevision is not None and current_rev != req.expectedRevision:
                raise EngineAppError(
                    409,
                    "REVISION_CONFLICT",
                    f"Project revision mismatch (expected {req.expectedRevision}, current {current_rev}).",
                    field_path="expectedRevision",
                )
            if "content" not in stage_snapshots:
                raise EngineAppError(
                    422,
                    "MISSING_STAGE_SAMPLE",
                    "Capture or import page 1 of 'content' before auto-capturing continuation pages.",
                    field_path="samples.content",
                )
            bound_samples = self._load_bound_page_samples(session, stage_snapshots, strict=True)
            primary_summary = stage_snapshots["content"]
            primary_sample = bound_samples["content"]
            toc_sample = bound_samples.get("toc")

        validation = validate_source(draft_spec)
        if not validation.valid or validation.spec is None:
            first = validation.diagnostics[0] if validation.diagnostics else None
            raise EngineAppError(
                422,
                first.code if first else "INVALID_SOURCE_SPEC",
                first.message if first else "SourceSpec failed validation.",
                field_path=first.fieldPath if first else "spec",
            )
        spec = validation.spec
        if spec.content.pagination is None:
            raise EngineAppError(
                422,
                "PAGINATION_RULE_REQUIRED",
                "Configure content.pagination.nextPageUrl before auto-capturing continuation pages.",
                field_path="content.pagination",
            )

        stop_urls = extract_toc_stop_urls(spec, toc_sample, current_content_url=primary_sample.pageUrl)

        fetched_items: list[tuple[str, str | None, str, str, PageSample]] = []
        attempted_urls: set[str] = {_normalize_url_for_compare(primary_sample.pageUrl)}
        max_attempts = spec.content.pagination.maxPages
        probe = test_stage(spec, "content", primary_sample, continuation_samples=[], stop_urls=stop_urls)

        while (
            probe.pagination is not None
            and probe.pagination.stopReason in ("FIRST_PAGE_ONLY", "MISSING_NEXT_PAGE")
            and probe.pagination.missingNextUrl
        ):
            target_url = probe.pagination.missingNextUrl
            norm_target = _normalize_url_for_compare(target_url)
            if norm_target in attempted_urls:
                pag = probe.pagination
                assert pag is not None
                pag.stopReason = "FETCH_FAILED"
                pag.fullChapterVerified = False
                pag.verificationScope = "FAILED"
                if pag.pages and pag.pages[-1].status == "missing":
                    pag.pages[-1].status = "failed"
                    pag.pages[-1].stopReason = "FETCH_FAILED"
                    pag.pages[-1].errorCode = "PAGINATION_STALLED_FETCH"
                    pag.pages[-1].errorMessage = (
                        f"Refusing to fetch '{sanitize_url_for_diagnostics(target_url)}' a second time in the same capture run."
                    )
                self._attach_pagination_snapshot_ids(pag, primary_summary, [])
                return AutoCaptureContentPagesResponse(
                    projectRevision=current_rev,
                    capturedSnapshots=[],
                    pagination=pag,
                    verificationStatus=current_status,
                )
            if len(attempted_urls) >= max_attempts:
                pag = probe.pagination
                assert pag is not None
                pag.stopReason = "MAX_PAGES_EXCEEDED"
                pag.fullChapterVerified = False
                pag.verificationScope = "FAILED"
                if pag.pages and pag.pages[-1].status == "missing":
                    pag.pages[-1].status = "failed"
                    pag.pages[-1].stopReason = "MAX_PAGES_EXCEEDED"
                    pag.pages[-1].errorCode = "PAGINATION_MAX_PAGES_EXCEEDED"
                    pag.pages[-1].errorMessage = (
                        f"Auto-capture exceeded maxPages limit ({max_attempts}) before fetching "
                        f"'{sanitize_url_for_diagnostics(target_url)}'."
                    )
                self._attach_pagination_snapshot_ids(pag, primary_summary, [])
                return AutoCaptureContentPagesResponse(
                    projectRevision=current_rev,
                    capturedSnapshots=[],
                    pagination=pag,
                    verificationStatus=current_status,
                )

            attempted_urls.add(norm_target)
            content_allowed_origins = set(spec.stage_allowed_origins("content"))
            content_resp_encoding = spec.effective_response_charset("content")
            try:
                if req.mode == "http":
                    fetched = await self._http_fetcher.fetch(
                        target_url,
                        headers=_spec_request_headers(spec.model_dump(mode="json", exclude_none=True)),
                        response_encoding=content_resp_encoding,
                        allowed_origins=content_allowed_origins,
                    )
                    f_mode = "http"
                else:
                    fetched = await self._dynamic_fetcher.fetch(
                        target_url,
                        profile_id=self._profile_manager.profile_id_for_website(website_id),
                        wait_selector=req.waitSelector,
                        allowed_origins=content_allowed_origins,
                    )
                    f_mode = "playwright"
                if fetched.status_code >= 400:
                    raise EngineAppError(
                        502,
                        "FETCH_HTTP_ERROR",
                        f"Upstream returned HTTP {fetched.status_code} for '{sanitize_url_for_diagnostics(target_url)}'.",
                        field_path="url",
                        step="http_response",
                        category="upstream_error",
                    )
            except EngineAppError as exc:
                pag = probe.pagination
                assert pag is not None
                pag.stopReason = "FETCH_FAILED"
                pag.fullChapterVerified = False
                pag.verificationScope = "FAILED"
                if pag.pages and pag.pages[-1].status == "missing":
                    pag.pages[-1].status = "failed"
                    pag.pages[-1].stopReason = "FETCH_FAILED"
                    pag.pages[-1].errorCode = exc.code
                    pag.pages[-1].errorMessage = exc.message
                self._attach_pagination_snapshot_ids(pag, primary_summary, [])
                return AutoCaptureContentPagesResponse(
                    projectRevision=current_rev,
                    capturedSnapshots=[],
                    pagination=pag,
                    verificationStatus=current_status,
                )

            norm_final = _normalize_url_for_compare(fetched.final_url)
            req_url_alias = target_url if norm_final != norm_target else None
            sample_obj = PageSample(
                pageUrl=fetched.final_url,
                requestedUrl=req_url_alias,
                stage="content",
                inputKind="memory",
                html=fetched.html,
            )
            fetched_items.append((fetched.final_url, req_url_alias, fetched.html, f_mode, sample_obj))
            probe = test_stage(
                spec,
                "content",
                primary_sample,
                continuation_samples=[item[4] for item in fetched_items],
                stop_urls=stop_urls,
            )

        pag = probe.pagination
        assert pag is not None
        if not pag.fullChapterVerified or not fetched_items:
            self._attach_pagination_snapshot_ids(pag, primary_summary, [])
            return AutoCaptureContentPagesResponse(
                projectRevision=current_rev,
                capturedSnapshots=[],
                pagination=pag,
                verificationStatus=current_status,
            )

        now = _utc_now()
        written_files: list[Path] = []
        created_summaries: list[StageSnapshotSummary] = []
        try:
            with self._session_factory() as session:
                website_row = session.get(Website, website_id)
                if website_row is None:
                    raise EngineAppError(404, "WEBSITE_NOT_FOUND", f"Website '{website_id}' was not found.")
                project, _w, source = self._load_project_bundle(session, website_row.project_id)
                expected_rev = req.expectedRevision if req.expectedRevision is not None else current_rev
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

                new_ids: list[str] = []
                for page_url, req_url_alias, html_text, f_mode, _sample_obj in fetched_items:
                    raw_bytes = html_text.encode("utf-8")
                    snap_id = str(uuid.uuid4())
                    rel_path = f"{website_id}/content-page-{snap_id}.html"
                    written_path, digest, byte_size = write_snapshot_atomic(self._snapshots_dir, rel_path, raw_bytes)
                    written_files.append(written_path)
                    snap = PageSnapshot(
                        id=snap_id,
                        website_id=website_id,
                        stage="content",
                        status="captured",
                        rel_path=rel_path,
                        sha256=digest,
                        byte_size=byte_size,
                        encoding="utf-8",
                        page_url=page_url,
                        input_kind=f_mode,
                        captured_at=now,
                    )
                    session.add(snap)
                    session.flush()
                    if req_url_alias is not None:
                        session.add(ContentPageAlias(snapshot_id=snap_id, requested_url=req_url_alias))
                    new_ids.append(snap_id)
                    created_summaries.append(_snapshot_summary(snap, requested_url=req_url_alias))

                session.flush()
                self._set_draft_content_page_ids(session, source.id, new_ids, now)
                source.draft_updated_at = now
                session.flush()

                draft_spec2, stage_snaps2 = self._load_draft_spec_and_samples(session, project, website_row, source)
                new_status, _ = self._compute_verification_and_runs(
                    session, project, source, draft_spec2, stage_snaps2, created_summaries
                )
                session.commit()
        except BaseException:
            for fp in written_files:
                fp.unlink(missing_ok=True)
            raise

        self._attach_pagination_snapshot_ids(pag, primary_summary, created_summaries)
        return AutoCaptureContentPagesResponse(
            projectRevision=expected_rev + 1,
            capturedSnapshots=created_summaries,
            pagination=pag,
            verificationStatus=new_status,
        )

    def remove_draft_toc_page(
        self,
        project_id: str,
        snapshot_id: str | None,
        *,
        expected_revision: int,
    ) -> ProjectDetailResponse:
        now = _utc_now()
        with self._session_factory() as session:
            project, _website, source = self._load_project_bundle(session, project_id)
            res = session.execute(
                update(Project)
                .where(Project.id == project_id, Project.revision == expected_revision)
                .values(revision=expected_revision + 1, updated_at=now)
            )
            if res.rowcount != 1:
                session.rollback()
                raise EngineAppError(
                    409,
                    "REVISION_CONFLICT",
                    f"Project '{project_id}' revision mismatch (expected {expected_revision}).",
                    field_path="expectedRevision",
                )
            existing_ids = self._get_draft_toc_page_ids(session, source.id)
            if snapshot_id is None:
                updated_ids: list[str] = []
            else:
                if snapshot_id not in existing_ids:
                    session.rollback()
                    raise EngineAppError(
                        404,
                        "TOC_PAGE_NOT_FOUND",
                        f"TOC continuation snapshot '{snapshot_id}' is not bound to this draft.",
                    )
                updated_ids = [sid for sid in existing_ids if sid != snapshot_id]
            self._set_draft_toc_page_ids(session, source.id, updated_ids, now)
            source.draft_updated_at = now
            session.commit()
        return self.get_project_detail(project_id)

    async def auto_capture_toc_pages(
        self,
        website_id: str,
        req: AutoCaptureTocPagesRequest,
    ) -> AutoCaptureTocPagesResponse:
        with self._session_factory() as session:
            website = session.get(Website, website_id)
            if website is None:
                raise EngineAppError(404, "WEBSITE_NOT_FOUND", f"Website '{website_id}' was not found.")
            project, _w, source = self._load_project_bundle(session, website.project_id)
            draft_spec, stage_snapshots = self._load_draft_spec_and_samples(session, project, website, source)
            draft_content_pages = self._load_draft_content_pages(session, source)
            draft_toc_pages = self._load_draft_toc_pages(session, source)
            draft_toc_pages = self._load_draft_toc_pages(session, source)
            current_status, _ = self._compute_verification_and_runs(
                session, project, source, draft_spec, stage_snapshots, draft_content_pages, draft_toc_pages
            )
            current_rev = project.revision
            if req.expectedRevision is not None and current_rev != req.expectedRevision:
                raise EngineAppError(
                    409,
                    "REVISION_CONFLICT",
                    f"Project revision mismatch (expected {req.expectedRevision}, current {current_rev}).",
                    field_path="expectedRevision",
                )
            if "toc" not in stage_snapshots:
                raise EngineAppError(
                    422,
                    "MISSING_STAGE_SAMPLE",
                    "Capture or import page 1 of 'toc' before auto-capturing TOC continuation pages.",
                    field_path="samples.toc",
                )
            bound_samples = self._load_bound_page_samples(session, stage_snapshots, strict=True)
            primary_summary = stage_snapshots["toc"]
            primary_sample = bound_samples["toc"]

        validation = validate_source(draft_spec)
        if not validation.valid or validation.spec is None:
            first = validation.diagnostics[0] if validation.diagnostics else None
            raise EngineAppError(
                422,
                first.code if first else "INVALID_SOURCE_SPEC",
                first.message if first else "SourceSpec failed validation.",
                field_path=first.fieldPath if first else "spec",
            )
        spec = validation.spec
        if spec.toc.nextPageUrl is None:
            raise EngineAppError(
                422,
                "TOC_PAGINATION_RULE_REQUIRED",
                "Configure toc.nextPageUrl before auto-capturing TOC continuation pages.",
                field_path="toc.nextPageUrl",
            )

        fetched_items: list[tuple[str, str | None, str, str, PageSample]] = []
        attempted_urls: set[str] = {_normalize_url_for_compare(primary_sample.pageUrl)}
        max_attempts = min(req.maxPages, MAX_TOC_MAX_PAGES)
        probe = test_stage(spec, "toc", primary_sample, continuation_samples=[])

        while (
            probe.tocPagination is not None
            and probe.tocPagination.stopReason in ("FIRST_PAGE_ONLY", "MISSING_NEXT_PAGE")
            and probe.tocPagination.missingNextUrl
        ):
            raw_target = probe.tocPagination.missingNextUrl
            norm_target = _normalize_url_for_compare(raw_target)
            fetch_target = urldefrag(raw_target.strip()).url
            if norm_target in attempted_urls:
                pag = probe.tocPagination
                assert pag is not None
                pag.stopReason = "FETCH_FAILED"
                pag.fullTocVerified = False
                pag.verificationScope = "FAILED"
                if pag.pages and pag.pages[-1].status == "missing":
                    pag.pages[-1].status = "failed"
                    pag.pages[-1].stopReason = "FETCH_FAILED"
                    pag.pages[-1].errorCode = "TOC_PAGINATION_STALLED_FETCH"
                    pag.pages[-1].errorMessage = (
                        f"Refusing to fetch '{sanitize_url_for_diagnostics(fetch_target)}' a second time in the same capture run."
                    )
                self._attach_toc_pagination_snapshot_ids(pag, primary_summary, [])
                return AutoCaptureTocPagesResponse(
                    projectRevision=current_rev,
                    capturedSnapshots=[],
                    tocPagination=pag,
                    verificationStatus=current_status,
                )
            if len(attempted_urls) >= max_attempts:
                pag = probe.tocPagination
                assert pag is not None
                pag.stopReason = "MAX_PAGES_EXCEEDED"
                pag.fullTocVerified = False
                pag.verificationScope = "FAILED"
                if pag.pages and pag.pages[-1].status == "missing":
                    pag.pages[-1].status = "failed"
                    pag.pages[-1].stopReason = "MAX_PAGES_EXCEEDED"
                    pag.pages[-1].errorCode = "TOC_PAGINATION_MAX_PAGES_EXCEEDED"
                    pag.pages[-1].errorMessage = (
                        f"Auto-capture exceeded maxPages limit ({max_attempts}) before fetching "
                        f"'{sanitize_url_for_diagnostics(fetch_target)}'."
                    )
                self._attach_toc_pagination_snapshot_ids(pag, primary_summary, [])
                return AutoCaptureTocPagesResponse(
                    projectRevision=current_rev,
                    capturedSnapshots=[],
                    tocPagination=pag,
                    verificationStatus=current_status,
                )

            attempted_urls.add(norm_target)
            toc_allowed_origins = set(spec.stage_allowed_origins("toc"))
            toc_resp_encoding = spec.effective_response_charset("toc")
            try:
                if req.mode == "http":
                    fetched = await self._http_fetcher.fetch(
                        fetch_target,
                        headers=_spec_request_headers(spec.model_dump(mode="json", exclude_none=True)),
                        response_encoding=toc_resp_encoding,
                        allowed_origins=toc_allowed_origins,
                    )
                    f_mode = "http"
                else:
                    fetched = await self._dynamic_fetcher.fetch(
                        fetch_target,
                        profile_id=self._profile_manager.profile_id_for_website(website_id),
                        wait_selector=req.waitSelector,
                        allowed_origins=toc_allowed_origins,
                    )
                    f_mode = "playwright"
                if fetched.status_code >= 400:
                    raise EngineAppError(
                        502,
                        "FETCH_HTTP_ERROR",
                        f"Upstream returned HTTP {fetched.status_code} for '{sanitize_url_for_diagnostics(fetch_target)}'.",
                        field_path="url",
                        step="http_response",
                        category="upstream_error",
                    )
            except EngineAppError as exc:
                pag = probe.tocPagination
                assert pag is not None
                pag.stopReason = "FETCH_FAILED"
                pag.fullTocVerified = False
                pag.verificationScope = "FAILED"
                if pag.pages and pag.pages[-1].status == "missing":
                    pag.pages[-1].status = "failed"
                    pag.pages[-1].stopReason = "FETCH_FAILED"
                    pag.pages[-1].errorCode = exc.code
                    pag.pages[-1].errorMessage = exc.message
                self._attach_toc_pagination_snapshot_ids(pag, primary_summary, [])
                return AutoCaptureTocPagesResponse(
                    projectRevision=current_rev,
                    capturedSnapshots=[],
                    tocPagination=pag,
                    verificationStatus=current_status,
                )

            norm_final = _normalize_url_for_compare(fetched.final_url)
            req_url_alias = fetch_target if norm_final != norm_target else None
            sample_obj = PageSample(
                pageUrl=fetched.final_url,
                requestedUrl=req_url_alias,
                stage="toc",
                inputKind="memory",
                html=fetched.html,
            )
            fetched_items.append((fetched.final_url, req_url_alias, fetched.html, f_mode, sample_obj))
            probe = test_stage(
                spec,
                "toc",
                primary_sample,
                continuation_samples=[item[4] for item in fetched_items],
            )

        pag = probe.tocPagination
        assert pag is not None
        if not pag.fullTocVerified or not fetched_items:
            self._attach_toc_pagination_snapshot_ids(pag, primary_summary, [])
            return AutoCaptureTocPagesResponse(
                projectRevision=current_rev,
                capturedSnapshots=[],
                tocPagination=pag,
                verificationStatus=current_status,
            )

        now = _utc_now()
        written_files: list[Path] = []
        created_summaries: list[StageSnapshotSummary] = []
        try:
            with self._session_factory() as session:
                website_row = session.get(Website, website_id)
                if website_row is None:
                    raise EngineAppError(404, "WEBSITE_NOT_FOUND", f"Website '{website_id}' was not found.")
                project, _w, source = self._load_project_bundle(session, website_row.project_id)
                expected_rev = req.expectedRevision if req.expectedRevision is not None else current_rev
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

                new_ids: list[str] = []
                for page_url, req_url_alias, html_text, f_mode, _sample_obj in fetched_items:
                    raw_bytes = html_text.encode("utf-8")
                    snap_id = str(uuid.uuid4())
                    rel_path = f"{website_id}/toc-page-{snap_id}.html"
                    written_path, digest, byte_size = write_snapshot_atomic(self._snapshots_dir, rel_path, raw_bytes)
                    written_files.append(written_path)
                    snap = PageSnapshot(
                        id=snap_id,
                        website_id=website_id,
                        stage="toc",
                        status="captured",
                        rel_path=rel_path,
                        sha256=digest,
                        byte_size=byte_size,
                        encoding="utf-8",
                        page_url=page_url,
                        input_kind=f_mode,
                        captured_at=now,
                    )
                    session.add(snap)
                    session.flush()
                    if req_url_alias is not None:
                        session.add(ContentPageAlias(snapshot_id=snap_id, requested_url=req_url_alias))
                    new_ids.append(snap_id)
                    created_summaries.append(_snapshot_summary(snap, requested_url=req_url_alias))

                session.flush()
                self._set_draft_toc_page_ids(session, source.id, new_ids, now)
                source.draft_updated_at = now
                session.flush()

                draft_spec2, stage_snaps2 = self._load_draft_spec_and_samples(session, project, website_row, source)
                draft_cp2 = self._load_draft_content_pages(session, source)
                new_status, _ = self._compute_verification_and_runs(
                    session, project, source, draft_spec2, stage_snaps2, draft_cp2, created_summaries
                )
                session.commit()
        except BaseException:
            for fp in written_files:
                fp.unlink(missing_ok=True)
            raise

        self._attach_toc_pagination_snapshot_ids(pag, primary_summary, created_summaries)
        return AutoCaptureTocPagesResponse(
            projectRevision=expected_rev + 1,
            capturedSnapshots=created_summaries,
            tocPagination=pag,
            verificationStatus=new_status,
        )

    def get_snapshot(self, snapshot_id: str) -> SnapshotContentResponse:
        with self._session_factory() as session:
            snap = session.get(PageSnapshot, snapshot_id)
            if snap is None:
                raise EngineAppError(404, "SNAPSHOT_NOT_FOUND", f"Snapshot '{snapshot_id}' was not found.")
            html = read_snapshot_verified(self._snapshots_dir, snap.rel_path, snap.sha256)
            aliases = self._load_alias_map(session, [snap.id])
            ev_map = self._load_request_evidence_map(session, [snap.id])
            return SnapshotContentResponse(
                snapshot=_snapshot_summary(snap, requested_url=aliases.get(snap.id), evidence=ev_map.get(snap.id)),
                html=html,
            )

    def get_snapshot_dom_tree(self, snapshot_id: str) -> SnapshotDomTreeResponse:
        with self._session_factory() as session:
            snap = session.get(PageSnapshot, snapshot_id)
            if snap is None:
                raise EngineAppError(404, "SNAPSHOT_NOT_FOUND", f"Snapshot '{snapshot_id}' was not found.")
            html = read_snapshot_verified(self._snapshots_dir, snap.rel_path, snap.sha256)
            aliases = self._load_alias_map(session, [snap.id])
            ev_map = self._load_request_evidence_map(session, [snap.id])
            summary = _snapshot_summary(snap, requested_url=aliases.get(snap.id), evidence=ev_map.get(snap.id))
        if summary.sampleFormat == "json" or (summary.sampleFormat is None and looks_like_json_document(html)):
            return SnapshotDomTreeResponse(
                snapshot=summary,
                totalElements=0,
                truncated=False,
                root=None,
            )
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

    def _inline_preview_sample(
        self,
        *,
        stage: StageName | Literal["explore"],
        page_url: str,
        html: str,
        sample_format: SampleFormat | None = None,
        sha256: str | None = None,
        byte_size: int | None = None,
        requested_url: str | None = None,
    ) -> PageSample:
        raw_bytes = html.encode("utf-8")
        try:
            return PageSample(
                pageUrl=page_url,
                requestedUrl=requested_url,
                stage=stage,
                inputKind="memory",
                sampleFormat=sample_format,
                html=html,
                sha256=sha256 or hashlib.sha256(raw_bytes).hexdigest(),
                byteSize=byte_size if byte_size is not None else len(raw_bytes),
                capturedAt=_iso(datetime.now(timezone.utc)),
            )
        except ValueError as exc:
            msg = str(exc)
            if "SAMPLE_DIGEST_MISMATCH" in msg:
                raise EngineAppError(422, "SAMPLE_DIGEST_MISMATCH", msg, field_path="sha256") from exc
            if "SAMPLE_SIZE_MISMATCH" in msg:
                raise EngineAppError(422, "SAMPLE_SIZE_MISMATCH", msg, field_path="byteSize") from exc
            raise EngineAppError(422, "INVALID_SAMPLE", msg, field_path="sample") from exc

    def preview_rule(
        self,
        *,
        spec_raw: dict[str, Any] | None = None,
        stage: StageName,
        page_url: str | None = None,
        html: str | None = None,
        sample_format: SampleFormat | None = None,
        sha256: str | None = None,
        byte_size: int | None = None,
        project_id: str | None = None,
        rule_set_id: str | None = None,
        toc_sample: dict[str, Any] | None = None,
        continuation_samples: list[dict[str, Any]] | None = None,
        toc_continuation_samples: list[dict[str, Any]] | None = None,
        stop_urls: list[str] | None = None,
    ) -> StageTestResult:
        if rule_set_id is not None:
            with self._session_factory() as session:
                rs = session.get(RuleSet, rule_set_id)
                if rs is None:
                    raise EngineAppError(
                        404,
                        "RULE_VERSION_NOT_FOUND",
                        f"Rule version '{rule_set_id}' not found.",
                        field_path="ruleSetId",
                    )
                if project_id is not None:
                    _project, _website, source = self._load_project_bundle(session, project_id)
                    if rs.source_id != source.id:
                        raise EngineAppError(
                            404,
                            "RULE_VERSION_NOT_FOUND",
                            f"Rule version '{rule_set_id}' not found.",
                            field_path="ruleSetId",
                        )
                bound_spec_raw = json.loads(rs.spec_json)
                validation = validate_source(bound_spec_raw)
                if not validation.valid or validation.spec is None:
                    first = validation.diagnostics[0] if validation.diagnostics else None
                    raise EngineAppError(
                        422,
                        first.code if first else "INVALID_SOURCE_SPEC",
                        first.message if first else "Bound formal SourceSpec failed validation.",
                        field_path=first.fieldPath if first else "spec",
                    )
                # Formal versions must stay pinned strictly to all of their own bound inputs
                # (spec, primary stage snapshot, bound TOC, ordered continuations, and TOC stop URLs).
                stage_snaps, bound_samples = self._load_version_stage_samples(
                    session, rs, required_stages=(stage,)
                )
                sample = bound_samples[stage]
                stage_snap_sum = stage_snaps[stage]
                resolved_toc = bound_samples.get("toc")
                cp_refs, resolved_continuations = self._load_version_content_pages(session, rs)
                tp_refs, resolved_toc_continuations = self._load_version_toc_pages(session, rs)

            resolved_stop_urls: set[str] | None = None
            if stage == "content" and resolved_toc is not None:
                toc_stops = extract_toc_stop_urls(
                    validation.spec,
                    resolved_toc,
                    current_content_url=sample.pageUrl,
                    toc_continuation_samples=resolved_toc_continuations,
                )
                if toc_stops:
                    resolved_stop_urls = toc_stops

            stage_conts = (
                resolved_continuations
                if stage == "content"
                else (resolved_toc_continuations if stage == "toc" else None)
            )
            res = preview_stage_with_hits(
                validation.spec,
                stage,
                sample,
                continuation_samples=stage_conts,
                stop_urls=resolved_stop_urls if stage == "content" else None,
            )
            if stage == "content" and res.pagination is not None:
                self._attach_pagination_snapshot_ids(res.pagination, stage_snap_sum, cp_refs)
            elif stage == "toc" and res.tocPagination is not None:
                self._attach_toc_pagination_snapshot_ids(res.tocPagination, stage_snap_sum, tp_refs)
            return res

        if spec_raw is None:
            raise EngineAppError(
                422,
                "MISSING_SPEC",
                "Provide 'spec' when 'ruleSetId' is omitted.",
                field_path="spec",
            )
        if page_url is None or not page_url.strip():
            raise EngineAppError(
                422,
                "MISSING_PAGE_URL",
                "Provide 'pageUrl' when 'ruleSetId' is omitted.",
                field_path="pageUrl",
            )
        if html is None or not html:
            raise EngineAppError(
                422,
                "MISSING_HTML",
                "Provide 'html' when 'ruleSetId' is omitted.",
                field_path="html",
            )

        validation = validate_source(spec_raw)
        if not validation.valid or validation.spec is None:
            first = validation.diagnostics[0] if validation.diagnostics else None
            raise EngineAppError(
                422,
                first.code if first else "INVALID_SOURCE_SPEC",
                first.message if first else "SourceSpec failed validation.",
                field_path=first.fieldPath if first else "spec",
            )

        sample = self._inline_preview_sample(
            stage=stage,
            page_url=page_url,
            html=html,
            sample_format=sample_format,
            sha256=sha256,
            byte_size=byte_size,
        )

        resolved_toc: PageSample | None = (
            self._inline_preview_sample(
                stage="toc",
                page_url=str(toc_sample.get("pageUrl") or ""),
                html=str(toc_sample.get("html") or ""),
                sample_format=toc_sample.get("sampleFormat"),
                sha256=toc_sample.get("sha256"),
                byte_size=toc_sample.get("byteSize"),
            )
            if toc_sample is not None
            else None
        )
        resolved_continuations: list[PageSample] | None = (
            [
                self._inline_preview_sample(
                    stage="content",
                    page_url=str(item.get("pageUrl") or ""),
                    html=str(item.get("html") or ""),
                    sample_format=item.get("sampleFormat"),
                    sha256=item.get("sha256"),
                    byte_size=item.get("byteSize"),
                    requested_url=item.get("requestedUrl"),
                )
                for item in continuation_samples
            ]
            if continuation_samples is not None
            else None
        )

        resolved_toc_continuations: list[PageSample] | None = (
            [
                self._inline_preview_sample(
                    stage="toc",
                    page_url=str(item.get("pageUrl") or ""),
                    html=str(item.get("html") or ""),
                    sample_format=item.get("sampleFormat"),
                    sha256=item.get("sha256"),
                    byte_size=item.get("byteSize"),
                    requested_url=item.get("requestedUrl"),
                )
                for item in toc_continuation_samples
            ]
            if toc_continuation_samples is not None
            else None
        )

        if stage in ("content", "toc") and project_id is not None:
            with self._session_factory() as session:
                project, website, source = self._load_project_bundle(session, project_id)
                _, stage_snapshots = self._load_draft_spec_and_samples(session, project, website, source)
                if stage == "content" and resolved_toc is None and "toc" in stage_snapshots:
                    toc_bound = self._load_bound_page_samples(session, {"toc": stage_snapshots["toc"]}, strict=False)
                    resolved_toc = toc_bound.get("toc")
                if stage == "content" and resolved_continuations is None:
                    cp_refs = self._load_draft_content_pages(session, source)
                    resolved_continuations = self._load_content_page_samples(session, cp_refs, strict=False)
                if resolved_toc_continuations is None:
                    tp_refs = self._load_draft_toc_pages(session, source)
                    resolved_toc_continuations = self._load_toc_page_samples(session, tp_refs, strict=False)

        resolved_stop_urls = set(stop_urls) if stop_urls else None
        if stage == "content" and resolved_stop_urls is None and resolved_toc is not None:
            toc_stops = extract_toc_stop_urls(
                validation.spec,
                resolved_toc,
                current_content_url=sample.pageUrl,
                toc_continuation_samples=resolved_toc_continuations,
            )
            if toc_stops:
                resolved_stop_urls = toc_stops

        stage_conts = (
            resolved_continuations
            if stage == "content"
            else (resolved_toc_continuations if stage == "toc" else None)
        )
        return preview_stage_with_hits(
            validation.spec,
            stage,
            sample,
            continuation_samples=stage_conts,
            stop_urls=resolved_stop_urls if stage == "content" else None,
        )

    def debug_stage(self, project_id: str, req: StageDebugRequest) -> StageDebugResponse:
        content_page_refs: list[StageSnapshotSummary] = []
        content_page_samples: list[PageSample] = []
        toc_page_refs: list[StageSnapshotSummary] = []
        toc_page_samples: list[PageSample] = []
        toc_sample: PageSample | None = None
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
                stage_snapshots, bound_samples = self._load_version_stage_samples(
                    session, rs, required_stages=(req.stage,)
                )
                snap_summary = stage_snapshots[req.stage]
                sample = bound_samples[req.stage]
                if req.stage in ("content", "toc"):
                    toc_page_refs, toc_page_samples = self._load_version_toc_pages(session, rs)
                if req.stage == "content":
                    toc_sample = bound_samples.get("toc")
                    content_page_refs, content_page_samples = self._load_version_content_pages(session, rs)
            else:
                draft_spec, stage_snapshots = self._load_draft_spec_and_samples(session, project, website, source)
                draft_content_pages = self._load_draft_content_pages(session, source)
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
                    snap_aliases = self._load_alias_map(session, [snap.id])
                    snap_ev = self._load_request_evidence_map(session, [snap.id]).get(snap.id)
                    req_url_alias = snap_aliases.get(snap.id)
                    req_method, req_body_sha, obs_redirects = _parse_snapshot_evidence(snap_ev)
                    snap_summary = _snapshot_summary(snap, requested_url=req_url_alias, evidence=snap_ev)
                    sample = PageSample(
                        pageUrl=snap.page_url,
                        requestedUrl=req_url_alias,
                        stage=req.stage,
                        inputKind="memory",
                        sampleFormat=snap.sample_format if snap.sample_format in ("html", "json") else None,  # type: ignore[arg-type]
                        html=html,
                        sha256=snap.sha256,
                        byteSize=snap.byte_size,
                        capturedAt=snap.captured_at,
                        requestMethod=req_method,
                        requestBodySha256=req_body_sha,
                        observedRedirects=obs_redirects,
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
                if req.stage in ("content", "toc"):
                    toc_page_refs = self._load_draft_toc_pages(session, source)
                    toc_page_samples = self._load_toc_page_samples(session, toc_page_refs, strict=True)
                if req.stage == "content":
                    if "toc" in stage_snapshots:
                        toc_bound = self._load_bound_page_samples(session, {"toc": stage_snapshots["toc"]}, strict=False)
                        toc_sample = toc_bound.get("toc")
                    content_page_refs = self._load_draft_content_pages(session, source)
                    content_page_samples = self._load_content_page_samples(session, content_page_refs, strict=True)

        validation = validate_source(target_spec_raw)
        if not validation.valid or validation.spec is None:
            first = validation.diagnostics[0] if validation.diagnostics else None
            raise EngineAppError(
                422,
                first.code if first else "INVALID_SOURCE_SPEC",
                first.message if first else "SourceSpec failed validation.",
                field_path=first.fieldPath if first else "spec",
            )

        stop_urls: set[str] = (
            extract_toc_stop_urls(
                validation.spec,
                toc_sample,
                current_content_url=sample.pageUrl,
                toc_continuation_samples=toc_page_samples,
            )
            if req.stage == "content" and toc_sample is not None
            else set()
        )

        debug_conts = (
            content_page_samples
            if req.stage == "content"
            else (toc_page_samples if req.stage == "toc" else None)
        )
        debug_res = preview_stage_with_hits(
            validation.spec,
            req.stage,
            sample,
            continuation_samples=debug_conts,
            stop_urls=stop_urls if req.stage == "content" else None,
        )
        if req.stage == "content":
            self._attach_pagination_snapshot_ids(debug_res.pagination, snap_summary, content_page_refs)
        elif req.stage == "toc":
            self._attach_toc_pagination_snapshot_ids(debug_res.tocPagination, snap_summary, toc_page_refs)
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
            pagination=debug_res.pagination,
            tocPagination=debug_res.tocPagination,
            contentPageRefs=content_page_refs if req.stage == "content" else [],
            tocPageRefs=toc_page_refs if req.stage == "toc" else [],
            durationMs=debug_res.durationMs,
        )

    def compare_versions(self, source_id: str, left: str, right: str) -> VersionCompareResponse:
        with self._session_factory() as session:
            source = session.get(SourceModel, source_id)
            if source is None:
                raise EngineAppError(404, "SOURCE_NOT_FOUND", f"Source '{source_id}' was not found.")
            project, website, _ = self._load_project_bundle(session, source.project_id)
            draft_spec, draft_samples = self._load_draft_spec_and_samples(session, project, website, source)
            draft_content_pages = self._load_draft_content_pages(session, source)
            _status, run_dtos = self._compute_verification_and_runs(
                session, project, source, draft_spec, draft_samples, draft_content_pages
            )

            def _resolve_target(
                target_ref: str,
            ) -> tuple[str, str | None, dict[str, Any], dict[str, StageSnapshotSummary], list[StageSnapshotSummary], TestRunResponse | None]:
                if target_ref == "draft":
                    latest = next((r for r in run_dtos if r.targetKind == "draft"), None)
                    return "当前草稿 (draft)", None, draft_spec, draft_samples, draft_content_pages, latest
                rs = session.get(RuleSet, target_ref)
                if rs is None or rs.source_id != source_id:
                    raise EngineAppError(404, "RULE_VERSION_NOT_FOUND", f"Rule version '{target_ref}' not found.")
                links = session.execute(
                    select(RuleSetSample, PageSnapshot)
                    .join(PageSnapshot, RuleSetSample.snapshot_id == PageSnapshot.id)
                    .where(RuleSetSample.rule_set_id == rs.id)
                ).all()
                stage_ids = [snap.id for _link, snap in links]
                stage_aliases = self._load_alias_map(session, stage_ids)
                stage_ev = self._load_request_evidence_map(session, stage_ids)
                sample_refs = {
                    link.stage: _snapshot_summary(
                        snap, requested_url=stage_aliases.get(snap.id), evidence=stage_ev.get(snap.id)
                    )
                    for link, snap in links
                }
                cp_links = session.execute(
                    select(RuleSetContentPage, PageSnapshot)
                    .join(PageSnapshot, RuleSetContentPage.snapshot_id == PageSnapshot.id)
                    .where(RuleSetContentPage.rule_set_id == rs.id)
                    .order_by(RuleSetContentPage.page_index.asc())
                ).all()
                cp_ids = [snap.id for _link, snap in cp_links]
                aliases = self._load_alias_map(session, cp_ids)
                cp_ev = self._load_request_evidence_map(session, cp_ids)
                content_refs = [
                    _snapshot_summary(snap, requested_url=aliases.get(snap.id), evidence=cp_ev.get(snap.id))
                    for _link, snap in cp_links
                ]
                latest = next((r for r in run_dtos if r.ruleSetId == rs.id), None)
                return f"正式版本 v{rs.version}", rs.id, json.loads(rs.spec_json), sample_refs, content_refs, latest

            left_label, left_vid, left_spec, left_samples, left_cp, left_run = _resolve_target(left)
            right_label, right_vid, right_spec, right_samples, right_cp, right_run = _resolve_target(right)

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
                leftContentPageRefs=left_cp,
                rightContentPageRefs=right_cp,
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

        bound_content_samples: list[PageSample] | None = None
        bound_toc_sample: PageSample | None = None
        bound_toc_continuations: list[PageSample] | None = None
        bound_search_redirects: list[dict[str, Any]] | None = None
        if req.spec is not None and req.sourceId is None:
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
                bound_rs: RuleSet | None = None
                if req.versionId is not None:
                    rs = session.get(RuleSet, req.versionId)
                    if rs is None or rs.source_id != req.sourceId:
                        raise EngineAppError(404, "RULE_VERSION_NOT_FOUND", f"Rule version '{req.versionId}' not found.")
                    bound_rs = rs
                    raw_spec = json.loads(rs.spec_json)
                elif req.spec is not None:
                    raw_spec = req.spec
                elif source.current_version_id is not None:
                    rs = session.get(RuleSet, source.current_version_id)
                    if rs is None:
                        raise EngineAppError(404, "RULE_VERSION_NOT_FOUND", "Current rule version missing.")
                    bound_rs = rs
                    raw_spec = json.loads(rs.spec_json)
                else:
                    raw_spec, _ = self._load_draft_spec_and_samples(session, project, website, source)

                pre_validation = validate_source(raw_spec)
                bound_content_samples, bound_toc_sample, bound_toc_continuations = self._load_legado_check_samples(
                    session,
                    pre_validation.spec if pre_validation.valid else None,
                    project,
                    website,
                    source,
                    bound_rs=bound_rs,
                )
                if isinstance(adapter, CodeNovelReaderAdapter):
                    bound_search_redirects = self._load_cnr_search_observed_redirects(
                        session,
                        source,
                        bound_rs=bound_rs,
                    )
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
        return _call_adapter_check(
            adapter,
            validation.spec,
            target_version,
            content_samples=bound_content_samples if validation.spec.content.pagination is not None else None,
            toc_sample=bound_toc_sample,
            toc_continuation_samples=bound_toc_continuations,
            search_observed_redirects=bound_search_redirects,
        )

    def _load_cnr_search_observed_redirects(
        self,
        session: Session,
        source: SourceModel,
        *,
        bound_rs: RuleSet | None = None,
    ) -> list[dict[str, Any]] | None:
        """Load persisted search redirect evidence directly from SQLite without reading HTML files from disk."""
        snap_id: str | None = None
        if bound_rs is not None:
            row = session.execute(
                select(RuleSetSample.snapshot_id).where(
                    RuleSetSample.rule_set_id == bound_rs.id,
                    RuleSetSample.stage == "search",
                )
            ).scalar_one_or_none()
            snap_id = str(row) if row is not None else None
        else:
            draft_sample_ids: dict[str, str] = json.loads(source.draft_samples_json) if source.draft_samples_json else {}
            raw_id = draft_sample_ids.get("search")
            snap_id = str(raw_id) if raw_id else None
        if not snap_id:
            return None
        ev_map = self._load_request_evidence_map(session, [snap_id])
        _method, _body_sha, obs_redirects = _parse_snapshot_evidence(ev_map.get(snap_id))
        return obs_redirects

    def _load_legado_check_samples(
        self,
        session: Session,
        spec: Any,
        project: Project,
        website: Website,
        source: SourceModel,
        *,
        bound_rs: RuleSet | None = None,
    ) -> tuple[list[PageSample] | None, PageSample | None, list[PageSample] | None]:
        if spec is None or (spec.content.pagination is None and spec.toc.nextPageUrl is None):
            return None, None, None
        c_list: list[PageSample] = []
        toc_sample: PageSample | None = None
        toc_conts: list[PageSample] = []
        if bound_rs is not None:
            _, v_samples = self._load_version_stage_samples(session, bound_rs, required_stages=())
            if spec.content.pagination is not None and "content" in v_samples:
                c_list.append(v_samples["content"])
            if "toc" in v_samples:
                toc_sample = v_samples["toc"]
            if spec.content.pagination is not None:
                _, v_cp_samples = self._load_version_content_pages(session, bound_rs)
                c_list.extend(v_cp_samples)
            if spec.toc.nextPageUrl is not None:
                _, v_tp_samples = self._load_version_toc_pages(session, bound_rs)
                toc_conts.extend(v_tp_samples)
        else:
            _, d_samples = self._load_draft_spec_and_samples(session, project, website, source)
            to_load = {k: d_samples[k] for k in ("content", "toc") if k in d_samples}
            if to_load:
                loaded = self._load_bound_page_samples(session, to_load, strict=False)
                if spec.content.pagination is not None and "content" in loaded:
                    c_list.append(loaded["content"])
                toc_sample = loaded.get("toc")
            if spec.content.pagination is not None:
                d_cp_refs = self._load_draft_content_pages(session, source)
                c_list.extend(self._load_content_page_samples(session, d_cp_refs, strict=False))
            if spec.toc.nextPageUrl is not None:
                d_tp_refs = self._load_draft_toc_pages(session, source)
                toc_conts.extend(self._load_toc_page_samples(session, d_tp_refs, strict=False))
        return (c_list or None), toc_sample, (toc_conts or None)

    def _load_bound_page_samples(
        self,
        session: Session,
        stage_snapshots: dict[str, StageSnapshotSummary],
        *,
        strict: bool = False,
    ) -> dict[StageName, PageSample]:
        snap_ids = [s.snapshotId for s in stage_snapshots.values()]
        aliases = self._load_alias_map(session, snap_ids)
        ev_map = self._load_request_evidence_map(session, snap_ids)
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
            req_method, req_body_sha, obs_redirects = _parse_snapshot_evidence(ev_map.get(snap.id))
            samples[stage] = PageSample(
                pageUrl=snap.page_url,
                requestedUrl=summary.requestedUrl if summary.requestedUrl is not None else aliases.get(snap.id),
                stage=stage,
                inputKind="playwright" if snap.input_kind == "playwright" else "memory",
                sampleFormat=snap.sample_format if snap.sample_format in ("html", "json") else summary.sampleFormat,  # type: ignore[arg-type]
                html=html,
                sha256=snap.sha256,
                byteSize=snap.byte_size,
                capturedAt=snap.captured_at,
                requestMethod=summary.requestMethod if summary.requestMethod is not None else req_method,
                requestBodySha256=summary.requestBodySha256 if summary.requestBodySha256 is not None else req_body_sha,
                observedRedirects=summary.observedRedirects if summary.observedRedirects is not None else obs_redirects,
            )
        return samples

    def _load_version_stage_samples(
        self,
        session: Session,
        rs: RuleSet,
        *,
        required_stages: tuple[StageName, ...] = STAGES,
    ) -> tuple[dict[str, StageSnapshotSummary], dict[StageName, PageSample]]:
        rows = session.execute(
            select(RuleSetSample).where(RuleSetSample.rule_set_id == rs.id)
        ).scalars().all()
        by_stage = {row.stage: row.snapshot_id for row in rows}
        missing = [s for s in required_stages if s not in by_stage]
        if missing:
            raise EngineAppError(
                422,
                "VERSION_MISSING_BOUND_SAMPLES",
                f"Rule version v{rs.version} is missing bound snapshot(s) for stage(s): {', '.join(missing)}.",
                field_path=f"ruleSet.samples.{missing[0]}",
            )

        snap_ids = list(by_stage.values())
        aliases = self._load_alias_map(session, snap_ids)
        ev_map = self._load_request_evidence_map(session, snap_ids)
        stage_snapshots: dict[str, StageSnapshotSummary] = {}
        bound_samples: dict[StageName, PageSample] = {}
        for stage in STAGES:
            if stage not in by_stage:
                continue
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

            req_url = aliases.get(snap.id)
            ev_row = ev_map.get(snap.id)
            req_method, req_body_sha, obs_redirects = _parse_snapshot_evidence(ev_row)
            stage_snapshots[stage] = _snapshot_summary(snap, requested_url=req_url, evidence=ev_row)
            bound_samples[stage] = PageSample(
                pageUrl=snap.page_url,
                requestedUrl=req_url,
                stage=stage,
                inputKind="playwright" if snap.input_kind == "playwright" else "memory",
                sampleFormat=snap.sample_format if snap.sample_format in ("html", "json") else None,  # type: ignore[arg-type]
                html=html,
                sha256=snap.sha256,
                byteSize=snap.byte_size,
                capturedAt=snap.captured_at,
                requestMethod=req_method,
                requestBodySha256=req_body_sha,
                observedRedirects=obs_redirects,
            )
        return stage_snapshots, bound_samples

    def _load_content_page_samples(
        self,
        session: Session,
        content_pages: list[StageSnapshotSummary],
        *,
        strict: bool = False,
    ) -> list[PageSample]:
        snap_ids = [s.snapshotId for s in content_pages]
        aliases = self._load_alias_map(session, snap_ids)
        ev_map = self._load_request_evidence_map(session, snap_ids)
        samples: list[PageSample] = []
        for idx, summary in enumerate(content_pages, start=2):
            snap = session.get(PageSnapshot, summary.snapshotId)
            if snap is None:
                if strict:
                    raise EngineAppError(
                        422,
                        "SNAPSHOT_UNAVAILABLE",
                        f"Bound continuation snapshot '{summary.snapshotId}' (page {idx}) was not found.",
                        field_path="samples.contentPages",
                    )
                continue
            try:
                html = read_snapshot_verified(self._snapshots_dir, snap.rel_path, snap.sha256)
            except (FileNotFoundError, ValueError) as exc:
                if strict:
                    raise EngineAppError(
                        422,
                        "SNAPSHOT_UNAVAILABLE",
                        f"Bound continuation snapshot '{summary.snapshotId}' (page {idx}) is unavailable: {exc}",
                        field_path="samples.contentPages",
                    ) from exc
                continue
            req_method, req_body_sha, obs_redirects = _parse_snapshot_evidence(ev_map.get(snap.id))
            samples.append(
                PageSample(
                    pageUrl=snap.page_url,
                    requestedUrl=summary.requestedUrl if summary.requestedUrl is not None else aliases.get(snap.id),
                    stage="content",
                    inputKind="memory",
                    sampleFormat=snap.sample_format if snap.sample_format in ("html", "json") else summary.sampleFormat,  # type: ignore[arg-type]
                    html=html,
                    sha256=snap.sha256,
                    byteSize=snap.byte_size,
                    capturedAt=snap.captured_at,
                    requestMethod=summary.requestMethod if summary.requestMethod is not None else req_method,
                    requestBodySha256=summary.requestBodySha256 if summary.requestBodySha256 is not None else req_body_sha,
                    observedRedirects=summary.observedRedirects if summary.observedRedirects is not None else obs_redirects,
                )
            )
        return samples

    def _load_version_content_pages(
        self,
        session: Session,
        rs: RuleSet,
    ) -> tuple[list[StageSnapshotSummary], list[PageSample]]:
        rows = session.execute(
            select(RuleSetContentPage)
            .where(RuleSetContentPage.rule_set_id == rs.id)
            .order_by(RuleSetContentPage.page_index.asc())
        ).scalars().all()
        snap_ids = [r.snapshot_id for r in rows]
        aliases = self._load_alias_map(session, snap_ids)
        ev_map = self._load_request_evidence_map(session, snap_ids)
        summaries: list[StageSnapshotSummary] = []
        samples: list[PageSample] = []
        for row in rows:
            snap = session.get(PageSnapshot, row.snapshot_id)
            if snap is None:
                raise EngineAppError(
                    422,
                    "VERSION_SNAPSHOT_UNAVAILABLE",
                    f"Bound continuation snapshot '{row.snapshot_id}' for version v{rs.version} page {row.page_index} was not found.",
                    field_path=f"ruleSet.contentPages.{row.page_index}",
                )
            try:
                html = read_snapshot_verified(self._snapshots_dir, snap.rel_path, snap.sha256)
            except (FileNotFoundError, ValueError) as exc:
                raise EngineAppError(
                    422,
                    "VERSION_SNAPSHOT_UNAVAILABLE",
                    f"Bound continuation snapshot '{row.snapshot_id}' for version v{rs.version} page {row.page_index} is unavailable: {exc}",
                    field_path=f"ruleSet.contentPages.{row.page_index}",
                ) from exc
            req_url = aliases.get(snap.id)
            ev_row = ev_map.get(snap.id)
            req_method, req_body_sha, obs_redirects = _parse_snapshot_evidence(ev_row)
            summaries.append(_snapshot_summary(snap, requested_url=req_url, evidence=ev_row))
            samples.append(
                PageSample(
                    pageUrl=snap.page_url,
                    requestedUrl=req_url,
                    stage="content",
                    inputKind="memory",
                    sampleFormat=snap.sample_format if snap.sample_format in ("html", "json") else None,  # type: ignore[arg-type]
                    html=html,
                    sha256=snap.sha256,
                    byteSize=snap.byte_size,
                    capturedAt=snap.captured_at,
                    requestMethod=req_method,
                    requestBodySha256=req_body_sha,
                    observedRedirects=obs_redirects,
                )
            )
        return summaries, samples

    def _load_toc_page_samples(
        self,
        session: Session,
        toc_pages: list[StageSnapshotSummary],
        *,
        strict: bool = False,
    ) -> list[PageSample]:
        snap_ids = [s.snapshotId for s in toc_pages]
        aliases = self._load_alias_map(session, snap_ids)
        ev_map = self._load_request_evidence_map(session, snap_ids)
        samples: list[PageSample] = []
        for idx, summary in enumerate(toc_pages, start=2):
            snap = session.get(PageSnapshot, summary.snapshotId)
            if snap is None:
                if strict:
                    raise EngineAppError(
                        422,
                        "SNAPSHOT_UNAVAILABLE",
                        f"Bound TOC continuation snapshot '{summary.snapshotId}' (page {idx}) was not found.",
                        field_path="samples.tocPages",
                    )
                continue
            try:
                html = read_snapshot_verified(self._snapshots_dir, snap.rel_path, snap.sha256)
            except (FileNotFoundError, ValueError) as exc:
                if strict:
                    raise EngineAppError(
                        422,
                        "SNAPSHOT_UNAVAILABLE",
                        f"Bound TOC continuation snapshot '{summary.snapshotId}' (page {idx}) is unavailable: {exc}",
                        field_path="samples.tocPages",
                    ) from exc
                continue
            req_method, req_body_sha, obs_redirects = _parse_snapshot_evidence(ev_map.get(snap.id))
            samples.append(
                PageSample(
                    pageUrl=snap.page_url,
                    requestedUrl=summary.requestedUrl if summary.requestedUrl is not None else aliases.get(snap.id),
                    stage="toc",
                    inputKind="memory",
                    sampleFormat=snap.sample_format if snap.sample_format in ("html", "json") else summary.sampleFormat,  # type: ignore[arg-type]
                    html=html,
                    sha256=snap.sha256,
                    byteSize=snap.byte_size,
                    capturedAt=snap.captured_at,
                    requestMethod=summary.requestMethod if summary.requestMethod is not None else req_method,
                    requestBodySha256=summary.requestBodySha256 if summary.requestBodySha256 is not None else req_body_sha,
                    observedRedirects=summary.observedRedirects if summary.observedRedirects is not None else obs_redirects,
                )
            )
        return samples

    def _load_version_toc_pages(
        self,
        session: Session,
        rs: RuleSet,
    ) -> tuple[list[StageSnapshotSummary], list[PageSample]]:
        rows = session.execute(
            select(RuleSetTocPage)
            .where(RuleSetTocPage.rule_set_id == rs.id)
            .order_by(RuleSetTocPage.page_index.asc())
        ).scalars().all()
        snap_ids = [r.snapshot_id for r in rows]
        aliases = self._load_alias_map(session, snap_ids)
        ev_map = self._load_request_evidence_map(session, snap_ids)
        summaries: list[StageSnapshotSummary] = []
        samples: list[PageSample] = []
        for row in rows:
            snap = session.get(PageSnapshot, row.snapshot_id)
            if snap is None:
                raise EngineAppError(
                    422,
                    "VERSION_SNAPSHOT_UNAVAILABLE",
                    f"Bound TOC continuation snapshot '{row.snapshot_id}' for version v{rs.version} page {row.page_index} was not found.",
                    field_path=f"ruleSet.tocPages.{row.page_index}",
                )
            try:
                html = read_snapshot_verified(self._snapshots_dir, snap.rel_path, snap.sha256)
            except (FileNotFoundError, ValueError) as exc:
                raise EngineAppError(
                    422,
                    "VERSION_SNAPSHOT_UNAVAILABLE",
                    f"Bound TOC continuation snapshot '{row.snapshot_id}' for version v{rs.version} page {row.page_index} is unavailable: {exc}",
                    field_path=f"ruleSet.tocPages.{row.page_index}",
                ) from exc
            req_url = aliases.get(snap.id)
            ev_row = ev_map.get(snap.id)
            req_method, req_body_sha, obs_redirects = _parse_snapshot_evidence(ev_row)
            summaries.append(_snapshot_summary(snap, requested_url=req_url, evidence=ev_row))
            samples.append(
                PageSample(
                    pageUrl=snap.page_url,
                    requestedUrl=req_url,
                    stage="toc",
                    inputKind="memory",
                    sampleFormat=snap.sample_format if snap.sample_format in ("html", "json") else None,  # type: ignore[arg-type]
                    html=html,
                    sha256=snap.sha256,
                    byteSize=snap.byte_size,
                    capturedAt=snap.captured_at,
                    requestMethod=req_method,
                    requestBodySha256=req_body_sha,
                    observedRedirects=obs_redirects,
                )
            )
        return summaries, samples

    @staticmethod
    def _chain_keyword(inputs: ChainTestInputs) -> str:
        keyword = (inputs.keyword or "").strip()
        if inputs.chainMode == "full_chain" and not keyword:
            raise EngineAppError(
                422,
                "MISSING_SEARCH_KEYWORD",
                "4-stage chain test requires a non-empty 'keyword'.",
                field_path="keyword",
            )
        return keyword

    @staticmethod
    def _test_case_response(case: TestCase) -> TestCaseResponse:
        inputs = ChainTestInputs.model_validate_json(case.inputs_json)
        return TestCaseResponse(
            **inputs.model_dump(), name=case.name, caseId=case.id, projectId=case.project_id,
            revision=case.revision, createdAt=_iso(case.created_at), updatedAt=_iso(case.updated_at),
        )

    @staticmethod
    def _load_test_case(session: Session, project_id: str, case_id: str) -> TestCase:
        case = session.scalar(select(TestCase).where(TestCase.id == case_id, TestCase.project_id == project_id))
        if case is None:
            raise EngineAppError(404, "TEST_CASE_NOT_FOUND", "当前项目中没有该联测用例。", field_path="caseId")
        return case

    def _normalize_test_case(self, req: SaveTestCaseRequest) -> tuple[str, ChainTestInputs]:
        name = req.name.strip()
        if not name:
            raise EngineAppError(422, "MISSING_TEST_CASE_NAME", "请输入用例名称。", field_path="name")
        inputs = ChainTestInputs(chainMode=req.chainMode, assertions=req.assertions)
        if req.chainMode == "full_chain":
            inputs.keyword = self._chain_keyword(req)
        else:
            inputs.bookUrl, _ = self._validate_https_book_url(req.bookUrl or "")
        return name, inputs

    @staticmethod
    def _test_case_conflict() -> EngineAppError:
        return EngineAppError(409, "TEST_CASE_REVISION_CONFLICT", "用例已更新，请重新加载。", field_path="expectedRevision")

    def list_test_cases(self, project_id: str) -> list[TestCaseResponse]:
        with self._session_factory() as session:
            self._load_project_bundle(session, project_id)
            cases = session.scalars(
                select(TestCase).where(TestCase.project_id == project_id).order_by(TestCase.updated_at.desc(), TestCase.id)
            )
            return [self._test_case_response(case) for case in cases]

    def create_test_case(self, project_id: str, req: SaveTestCaseRequest) -> TestCaseResponse:
        name, inputs = self._normalize_test_case(req)
        with self._session_factory() as session:
            self._load_project_bundle(session, project_id)
            case = TestCase(id=str(uuid.uuid4()), project_id=project_id, name=name, inputs_json=inputs.model_dump_json())
            session.add(case)
            session.commit()
            return self._test_case_response(case)

    def update_test_case(self, project_id: str, case_id: str, req: UpdateTestCaseRequest) -> TestCaseResponse:
        with self._session_factory() as session:
            case = self._load_test_case(session, project_id, case_id)
            name, inputs = self._normalize_test_case(req)
            result = session.execute(
                update(TestCase)
                .where(TestCase.id == case_id, TestCase.project_id == project_id, TestCase.revision == req.expectedRevision)
                .values(name=name, inputs_json=inputs.model_dump_json(), revision=req.expectedRevision + 1, updated_at=_utc_now())
            )
            if result.rowcount != 1:
                raise self._test_case_conflict()
            session.commit()
            return self._test_case_response(case)

    def delete_test_case(self, project_id: str, case_id: str) -> None:
        with self._session_factory() as session:
            result = session.execute(delete(TestCase).where(TestCase.id == case_id, TestCase.project_id == project_id))
            if result.rowcount != 1:
                raise EngineAppError(404, "TEST_CASE_NOT_FOUND", "当前项目中没有该联测用例。", field_path="caseId")
            session.commit()

    def run_test_case(self, project_id: str, case_id: str, req: RunTestCaseRequest) -> TestRunResponse:
        with self._session_factory() as session:
            case = self._load_test_case(session, project_id, case_id)
            if case.revision != req.expectedRevision:
                raise self._test_case_conflict()
            inputs = ChainTestInputs.model_validate_json(case.inputs_json)
            snapshot = TestCaseRunSnapshot(caseId=case.id, name=case.name)
        return self.run_chain_test(
            RunChainTestRequest(**inputs.model_dump(), projectId=project_id, ruleSetId=req.ruleSetId),
            test_case=snapshot,
        )

    def run_chain_test(
        self, req: RunChainTestRequest, *, test_case: TestCaseRunSnapshot | None = None,
    ) -> TestRunResponse:
        started = time.monotonic()
        chain_mode: ChainMode = req.chainMode
        required_stages: tuple[StageName, ...] = BOOK_URL_STAGES if chain_mode == "book_url" else STAGES
        clean_keyword = self._chain_keyword(req)

        with self._session_factory() as session:
            # Keep the selected inputs protected until their historical references are committed.
            session.execute(text("BEGIN IMMEDIATE"))
            project, website, source = self._load_project_bundle(session, req.projectId)

            if req.ruleSetId is not None:
                rs = session.get(RuleSet, req.ruleSetId)
                if rs is None or rs.source_id != source.id:
                    raise EngineAppError(404, "RULE_VERSION_NOT_FOUND", f"Rule version '{req.ruleSetId}' not found.")
                target_spec_raw = json.loads(rs.spec_json)
                target_kind = "version"
                target_version_number: int | None = rs.version
                stage_snapshots, bound_samples = self._load_version_stage_samples(
                    session, rs, required_stages=required_stages
                )
                content_page_refs, content_page_samples = self._load_version_content_pages(session, rs)
                toc_page_refs, toc_page_samples = self._load_version_toc_pages(session, rs)
            else:
                target_spec_raw, stage_snapshots = self._load_draft_spec_and_samples(session, project, website, source)
                target_kind = "draft"
                target_version_number = None
                missing_stages = [s for s in required_stages if s not in stage_snapshots]
                if missing_stages:
                    stage_desc = "3-stage book_url" if chain_mode == "book_url" else "4-stage"
                    raise EngineAppError(
                        422,
                        "MISSING_STAGE_SAMPLES",
                        f"Missing stage samples required for {stage_desc} chain test: {', '.join(missing_stages)}.",
                        field_path=f"samples.{missing_stages[0]}",
                    )
                selected_snapshots = {s: stage_snapshots[s] for s in required_stages}
                bound_samples = self._load_bound_page_samples(session, selected_snapshots, strict=True)
                content_page_refs = self._load_draft_content_pages(session, source)
                content_page_samples = self._load_content_page_samples(session, content_page_refs, strict=True)
                toc_page_refs = self._load_draft_toc_pages(session, source)
                toc_page_samples = self._load_toc_page_samples(session, toc_page_refs, strict=True)

            validation = validate_source(target_spec_raw)
            if not validation.valid or validation.spec is None:
                first = validation.diagnostics[0] if validation.diagnostics else None
                raise EngineAppError(
                    422,
                    first.code if first else "INVALID_SOURCE_SPEC",
                    first.message if first else "SourceSpec failed validation.",
                    field_path=first.fieldPath if first else "spec",
                )

            scoped_snapshots = {k: v for k, v in stage_snapshots.items() if k in required_stages}
            entry_book_url: str | None = None
            if chain_mode == "book_url":
                raw_book_url = req.bookUrl.strip() if req.bookUrl and req.bookUrl.strip() else scoped_snapshots["detail"].pageUrl
                entry_book_url, _ = self._validate_https_book_url(raw_book_url, expected_base_url=validation.spec.baseUrl)
                chain_res = test_book_chain_by_stage(
                    validation.spec,
                    bound_samples,
                    book_url=entry_book_url,
                    assertions=req.assertions,
                    content_continuation_samples=content_page_samples,
                    toc_continuation_samples=toc_page_samples,
                )
            else:
                chain_res = test_chain_by_stage(
                    validation.spec,
                    bound_samples,
                    keyword=clean_keyword,
                    assertions=req.assertions,
                    content_continuation_samples=content_page_samples,
                    toc_continuation_samples=toc_page_samples,
                )

            for stage_name, st_res in chain_res.stages.items():
                expected_snap = scoped_snapshots.get(stage_name)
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
                if stage_name == "content":
                    self._attach_pagination_snapshot_ids(st_res.pagination, expected_snap, content_page_refs)
                elif stage_name == "toc":
                    self._attach_toc_pagination_snapshot_ids(st_res.tocPagination, expected_snap, toc_page_refs)
            elapsed_ms = int((time.monotonic() - started) * 1000)

            run_id = str(uuid.uuid4())
            spec_sha = canonical_spec_sha256(target_spec_raw)
            samples_fp = self._samples_fingerprint_from_summaries(
                scoped_snapshots, content_page_refs, toc_page_refs
            )
            sample_refs_dict = {k: v.model_dump() for k, v in scoped_snapshots.items()}
            content_refs_list = [s.model_dump() for s in content_page_refs]
            toc_refs_list = [s.model_dump() for s in toc_page_refs]
            stage_snapshot_ids = {k: v.snapshotId for k, v in scoped_snapshots.items()}
            now = _utc_now()

            run_row = TestRun(
                id=run_id,
                project_id=project.id,
                source_id=source.id,
                rule_set_id=req.ruleSetId,
                keyword=clean_keyword if chain_mode == "full_chain" else "",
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
            session.add(
                TestRunEntry(
                    test_run_id=run_id,
                    chain_mode=chain_mode,
                    entry_book_url=entry_book_url,
                    unverified_stages_json=json.dumps(chain_res.unverifiedStages, ensure_ascii=False),
                    test_case_json=test_case.model_dump_json() if test_case else None,
                )
            )

            content_stage_res = chain_res.stages.get("content")
            content_pag_json = (
                content_stage_res.pagination.model_dump_json()
                if content_stage_res is not None and content_stage_res.pagination is not None
                else None
            )
            if (
                chain_res.contentVerificationScope is not None
                or content_refs_list
                or content_pag_json is not None
            ):
                session.add(
                    TestRunPagination(
                        test_run_id=run_id,
                        content_verification_scope=chain_res.contentVerificationScope,
                        content_page_refs_json=json.dumps(content_refs_list, ensure_ascii=False)
                        if content_refs_list
                        else None,
                        content_pagination_json=content_pag_json,
                    )
                )

            toc_stage_res = chain_res.stages.get("toc")
            toc_pag_json = (
                toc_stage_res.tocPagination.model_dump_json()
                if toc_stage_res is not None and toc_stage_res.tocPagination is not None
                else None
            )
            if (
                chain_res.tocVerificationScope is not None
                or toc_refs_list
                or toc_pag_json is not None
            ):
                session.add(
                    TestRunTocPagination(
                        test_run_id=run_id,
                        toc_verification_scope=chain_res.tocVerificationScope,
                        toc_page_refs_json=json.dumps(toc_refs_list, ensure_ascii=False)
                        if toc_refs_list
                        else None,
                        toc_pagination_json=toc_pag_json,
                    )
                )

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
                    pagination=st_res.pagination,
                    tocPagination=st_res.tocPagination,
                    durationMs=stage_dur,
                )

            session.commit()

            return TestRunResponse(
                runId=run_id,
                projectId=project.id,
                sourceId=source.id,
                testCase=test_case,
                ruleSetId=req.ruleSetId,
                targetKind=target_kind,  # type: ignore[arg-type]
                targetVersionNumber=target_version_number,
                chainMode=chain_mode,
                entryBookUrl=entry_book_url,
                verifiedStages=chain_res.verifiedStages,
                unverifiedStages=chain_res.unverifiedStages,
                stageStatuses=chain_res.stageStatuses,
                keyword=clean_keyword if chain_mode == "full_chain" else "",
                renderedSearchUrl=chain_res.renderedSearchUrl,
                renderedSearchRequest=chain_res.renderedSearchRequest,
                ok=chain_res.ok,
                isStale=False,
                staleReasons=[],
                specSha256=spec_sha,
                samplesFingerprint=samples_fp,
                stageSnapshotIds=stage_snapshot_ids,
                sampleRefs=scoped_snapshots,
                contentPageRefs=content_page_refs,
                tocPageRefs=toc_page_refs,
                contentVerificationScope=chain_res.contentVerificationScope,
                tocVerificationScope=chain_res.tocVerificationScope,
                assertions=req.assertions,
                diagnostics=chain_res.diagnostics,
                stages=stages_dto,
                durationMs=elapsed_ms,
                createdAt=_iso(now),
            )

    def test_explore(self, req: TestExploreRequest) -> TestExploreResponse:
        spec_raw: dict[str, Any] | None = req.spec
        bound_samples: dict[StageName, PageSample] = {}
        bound_continuations: list[PageSample] = []
        bound_toc_continuations: list[PageSample] = []
        bound_snaps: dict[str, StageSnapshotSummary] = {}
        bound_cp_refs: list[StageSnapshotSummary] = []
        bound_tp_refs: list[StageSnapshotSummary] = []

        if req.ruleSetId is not None:
            override_fields = (
                ("spec", req.spec),
                ("detailSample", req.detailSample),
                ("tocSample", req.tocSample),
                ("contentSample", req.contentSample),
                ("continuationSamples", req.continuationSamples),
            )
            for field_name, override_val in override_fields:
                if override_val is not None:
                    raise EngineAppError(
                        422,
                        "IMMUTABLE_VERSION_OVERRIDE",
                        f"Testing formal version '{req.ruleSetId}' locks rules, detail/toc/content snapshots, and continuations; inline '{field_name}' cannot override it (only 'exploreSample' may be provided).",
                        field_path=field_name,
                    )
            with self._session_factory() as session:
                rs = session.get(RuleSet, req.ruleSetId)
                if rs is None:
                    raise EngineAppError(
                        404,
                        "RULE_VERSION_NOT_FOUND",
                        f"Rule version '{req.ruleSetId}' not found.",
                        field_path="ruleSetId",
                    )
                if req.projectId is not None:
                    _project, _website, source = self._load_project_bundle(session, req.projectId)
                    if rs.source_id != source.id:
                        raise EngineAppError(
                            422,
                            "RULE_VERSION_PROJECT_MISMATCH",
                            f"Rule version '{req.ruleSetId}' does not belong to project '{req.projectId}'.",
                            field_path="projectId",
                        )
                spec_raw = json.loads(rs.spec_json)
                bound_snaps, bound_samples = self._load_version_stage_samples(session, rs, required_stages=())
                bound_cp_refs, bound_continuations = self._load_version_content_pages(session, rs)
                bound_tp_refs, bound_toc_continuations = self._load_version_toc_pages(session, rs)
        elif req.projectId is not None:
            with self._session_factory() as session:
                project, website, source = self._load_project_bundle(session, req.projectId)
                draft_spec, stage_snapshots = self._load_draft_spec_and_samples(session, project, website, source)
                if spec_raw is None:
                    spec_raw = draft_spec
                bound_snaps = stage_snapshots
                bound_samples = self._load_bound_page_samples(session, stage_snapshots, strict=False)
                bound_cp_refs = self._load_draft_content_pages(session, source)
                bound_continuations = self._load_content_page_samples(session, bound_cp_refs, strict=False)
                bound_tp_refs = self._load_draft_toc_pages(session, source)
                bound_toc_continuations = self._load_toc_page_samples(session, bound_tp_refs, strict=False)

        if spec_raw is None:
            raise EngineAppError(422, "MISSING_SPEC", "Provide 'spec', 'projectId', or 'ruleSetId'.", field_path="spec")

        validation = validate_source(spec_raw)
        if not validation.valid or validation.spec is None:
            first = validation.diagnostics[0] if validation.diagnostics else None
            raise EngineAppError(
                422,
                first.code if first else "INVALID_SOURCE_SPEC",
                first.message if first else "SourceSpec failed validation.",
                field_path=first.fieldPath if first else "spec",
            )

        explore_sample = self._inline_preview_sample(
            stage="explore",
            page_url=req.exploreSample.pageUrl,
            html=req.exploreSample.html,
            sample_format=req.exploreSample.sampleFormat,
            sha256=req.exploreSample.sha256,
            byte_size=req.exploreSample.byteSize,
            requested_url=req.exploreSample.requestedUrl,
        )

        inline_map: dict[StageName, PageSample] = dict(bound_samples)
        if req.ruleSetId is None:
            for st_name, inline_obj in (
                ("detail", req.detailSample),
                ("toc", req.tocSample),
                ("content", req.contentSample),
            ):
                if inline_obj is not None:
                    inline_map[st_name] = self._inline_preview_sample(  # type: ignore[index]
                        stage=st_name,  # type: ignore[arg-type]
                        page_url=inline_obj.pageUrl,
                        html=inline_obj.html,
                        sha256=inline_obj.sha256,
                        byte_size=inline_obj.byteSize,
                        requested_url=inline_obj.requestedUrl,
                    )

        cont_samples = (
            [
                self._inline_preview_sample(
                    stage="content",
                    page_url=item.pageUrl,
                    html=item.html,
                    sha256=item.sha256,
                    byte_size=item.byteSize,
                    requested_url=item.requestedUrl,
                )
                for item in req.continuationSamples
            ]
            if (req.ruleSetId is None and req.continuationSamples is not None)
            else bound_continuations
        )

        if all(st in inline_map for st in BOOK_URL_STAGES):
            chain_res = test_explore_chain(
                validation.spec,
                explore_sample,
                inline_map,
                book_index=req.bookIndex,
                assertions=req.assertions,
                content_continuation_samples=cont_samples,
                toc_continuation_samples=bound_toc_continuations if req.tocSample is None else None,
            )
            book_chain_dto: ExploreBookChainSummary | None = None
            if chain_res.bookChain is not None:
                bc = chain_res.bookChain
                stages_dto: dict[str, StageTestResultDto] = {}
                for st_name, st_res in bc.stages.items():
                    snap_sum = bound_snaps.get(st_name)
                    if st_name == "content" and (req.ruleSetId is not None or req.contentSample is None):
                        self._attach_pagination_snapshot_ids(st_res.pagination, snap_sum, bound_cp_refs)
                    stages_dto[st_name] = StageTestResultDto(
                        stage=st_res.stage,
                        ok=st_res.ok,
                        matchCount=st_res.matchCount,
                        missingFields=st_res.missingFields,
                        extracted=st_res.extracted,
                        diagnostics=st_res.diagnostics,
                        sampleSummary=st_res.sampleSummary,
                        snapshotId=snap_sum.snapshotId if snap_sum and st_res.sampleSummary.get("sha256") == snap_sum.sha256 else None,
                        pagination=st_res.pagination,
                        durationMs=st_res.durationMs,
                    )
                book_chain_dto = ExploreBookChainSummary(
                    ok=bc.ok,
                    chainMode=bc.chainMode,
                    entryBookUrl=bc.entryBookUrl,
                    verifiedStages=bc.verifiedStages,
                    unverifiedStages=bc.unverifiedStages,
                    stageStatuses=bc.stageStatuses,
                    contentVerificationScope=bc.contentVerificationScope,
                    stages=stages_dto,
                    diagnostics=bc.diagnostics,
                )
            return TestExploreResponse(
                ok=chain_res.ok,
                categoryTitle=chain_res.categoryTitle,
                categoryUrl=chain_res.categoryUrl,
                selectedBookIndex=chain_res.selectedBookIndex,
                selectedBookUrl=chain_res.selectedBookUrl,
                searchStatus="UNVERIFIED",
                unverifiedStages=["search"],
                explore=chain_res.explore,
                bookChain=book_chain_dto,
                diagnostics=chain_res.diagnostics,
            )

        explore_res = test_explore_list(validation.spec, explore_sample)
        selected_url = (
            str(explore_res.extracted[req.bookIndex].get("bookUrl"))
            if explore_res.ok and 0 <= req.bookIndex < len(explore_res.extracted) and explore_res.extracted[req.bookIndex].get("bookUrl")
            else None
        )
        return TestExploreResponse(
            ok=explore_res.ok,
            categoryTitle=explore_res.categoryTitle,
            categoryUrl=explore_res.categoryUrl,
            selectedBookIndex=req.bookIndex,
            selectedBookUrl=selected_url,
            searchStatus="UNVERIFIED",
            unverifiedStages=["search"],
            explore=explore_res,
            bookChain=None,
            diagnostics=explore_res.diagnostics,
        )

    def get_test_run(self, run_id: str) -> TestRunResponse:
        with self._session_factory() as session:
            run = session.get(TestRun, run_id)
            if run is None:
                raise EngineAppError(404, "TEST_RUN_NOT_FOUND", f"Test run '{run_id}' was not found.")
            project, website, source = self._load_project_bundle(session, run.project_id)
            draft_spec, stage_snapshots = self._load_draft_spec_and_samples(session, project, website, source)
            draft_content_pages = self._load_draft_content_pages(session, source)
            draft_toc_pages = self._load_draft_toc_pages(session, source)
            _status, run_dtos = self._compute_verification_and_runs(
                session, project, source, draft_spec, stage_snapshots, draft_content_pages
            )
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
                cp_links = session.execute(
                    select(RuleSetContentPage, PageSnapshot)
                    .join(PageSnapshot, RuleSetContentPage.snapshot_id == PageSnapshot.id)
                    .where(RuleSetContentPage.rule_set_id == rs.id)
                    .order_by(RuleSetContentPage.page_index.asc())
                ).all()
                cp_ids = [snap.id for _link, snap in cp_links]
                stage_ids = [snap.id for _link, snap in links]
                aliases = self._load_alias_map(session, cp_ids)
                cp_ev = self._load_request_evidence_map(session, cp_ids)
                stage_aliases = self._load_alias_map(session, stage_ids)
                stage_ev = self._load_request_evidence_map(session, stage_ids)
                content_page_refs = [
                    _snapshot_summary(snap, requested_url=aliases.get(snap.id), evidence=cp_ev.get(snap.id))
                    for _link, snap in cp_links
                ]
                toc_links = session.execute(
                    select(RuleSetTocPage, PageSnapshot)
                    .join(PageSnapshot, RuleSetTocPage.snapshot_id == PageSnapshot.id)
                    .where(RuleSetTocPage.rule_set_id == rs.id)
                    .order_by(RuleSetTocPage.page_index.asc())
                ).all()
                tp_ids = [snap.id for _link, snap in toc_links]
                tp_aliases = self._load_alias_map(session, tp_ids)
                tp_ev = self._load_request_evidence_map(session, tp_ids)
                prov, restored_ver_num = prov_map.get(rs.id, (None, None))
                out.append(
                    self._build_version_summary(
                        rs,
                        sample_refs={
                            link.stage: _snapshot_summary(
                                snap, requested_url=stage_aliases.get(snap.id), evidence=stage_ev.get(snap.id)
                            )
                            for link, snap in links
                        },
                        content_page_refs=[
                            _snapshot_summary(snap, requested_url=aliases.get(snap.id), evidence=cp_ev.get(snap.id))
                            for _link, snap in cp_links
                        ],
                        toc_page_refs=[
                            _snapshot_summary(snap, requested_url=tp_aliases.get(snap.id), evidence=tp_ev.get(snap.id))
                            for _link, snap in toc_links
                        ],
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
            draft_content_pages = self._load_draft_content_pages(session, source)
            draft_toc_pages = self._load_draft_toc_pages(session, source)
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
            for idx, cp_sum in enumerate(draft_content_pages, start=2):
                session.add(RuleSetContentPage(rule_set_id=rs_id, page_index=idx, snapshot_id=cp_sum.snapshotId))
            for idx, tp_sum in enumerate(draft_toc_pages, start=2):
                session.add(RuleSetTocPage(rule_set_id=rs_id, page_index=idx, snapshot_id=tp_sum.snapshotId))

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
                content_page_refs=draft_content_pages,
                toc_page_refs=draft_toc_pages,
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
            bound_rs: RuleSet | None = None
            if req.versionId is not None:
                rs = session.get(RuleSet, req.versionId)
                if rs is None or rs.source_id != source_id:
                    raise EngineAppError(404, "RULE_VERSION_NOT_FOUND", f"Rule version '{req.versionId}' not found.")
                bound_rs = rs
                raw_spec = json.loads(rs.spec_json)
            elif req.spec is not None:
                raw_spec = req.spec
            elif source.current_version_id is not None:
                rs = session.get(RuleSet, source.current_version_id)
                if rs is None:
                    raise EngineAppError(404, "RULE_VERSION_NOT_FOUND", "Current rule version missing.")
                rule_set_id = rs.id
                bound_rs = rs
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

            bound_content_samples, bound_toc_sample, bound_toc_continuations = self._load_legado_check_samples(
                session,
                validation.spec if isinstance(adapter, Legado3Adapter) else None,
                project,
                website,
                source,
                bound_rs=bound_rs,
            )
            bound_search_redirects = (
                self._load_cnr_search_observed_redirects(session, source, bound_rs=bound_rs)
                if isinstance(adapter, CodeNovelReaderAdapter)
                else None
            )
            fallback_check_keyword: str | None = None
            if isinstance(adapter, Legado3Adapter) and validation.spec.search.checkKeyword is None:
                latest_ok_run = session.execute(
                    select(TestRun)
                    .where(TestRun.source_id == source.id, TestRun.ok.is_(True))
                    .order_by(TestRun.created_at.desc())
                    .limit(1)
                ).scalar_one_or_none()
                if latest_ok_run is not None and latest_ok_run.keyword and latest_ok_run.keyword.strip():
                    fallback_check_keyword = latest_ok_run.keyword.strip()

            target_version = req.targetVersion or adapter.capabilities().targetVersions[0]
            try:
                artifact = _call_adapter_export(
                    adapter,
                    validation.spec,
                    target_version,
                    content_samples=bound_content_samples,
                    toc_sample=bound_toc_sample,
                    toc_continuation_samples=bound_toc_continuations,
                    search_observed_redirects=bound_search_redirects,
                    check_keyword=fallback_check_keyword,
                )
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
        raw_sent_preview = json.loads(row.sent_preview_json) if row.sent_preview_json else None
        stage_previews: dict[str, CandidateStagePreview] = {}
        if isinstance(raw_sent_preview, dict) and isinstance(raw_sent_preview.get("stagePreviews"), dict):
            for st_key, item in raw_sent_preview["stagePreviews"].items():
                if st_key not in ("search", "detail", "toc", "content") or not isinstance(item, dict):
                    continue
                if "firstHit" in item or "selectedSelector" in item:
                    stage_previews[st_key] = CandidateStagePreview.model_validate({"stage": st_key, **item})
                else:
                    ext = item.get("extracted")
                    first_hit = ext[0] if isinstance(ext, list) and ext else ext
                    stage_previews[st_key] = CandidateStagePreview(
                        stage=st_key,  # type: ignore[arg-type]
                        ok=bool(item.get("ok", False)),
                        matchCount=int(item.get("matchCount", 0)),
                        firstHit=first_hit,
                        missingFields=list(item.get("missingFields") or []),
                    )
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
            stagePreviews=stage_previews,
            sentPreview=raw_sent_preview,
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
            draft_content_pages = self._load_draft_content_pages(session, source)
            draft_toc_pages = self._load_draft_toc_pages(session, source)
            bound_samples = self._load_bound_page_samples(session, stage_snapshots)
            draft_content_samples = self._load_content_page_samples(session, draft_content_pages, strict=False)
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
                all_context_samples=bound_samples,
                content_continuation_samples=draft_content_samples,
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

    def get_credential_store_status(self) -> CredentialStoreStatus:
        if isinstance(self._credential_store, ManagedCredentialStore):
            return self._credential_store.status()
        return CredentialStoreStatus(
            mode="session_memory",
            osBackendName="none",
            osBackendAvailable=False,
            fallbackActive=True,
            warning=None,
            errorCode=None,
        )

    def set_credential_store_mode(self, req: SetCredentialStoreModeRequest) -> CredentialStoreStatus:
        if not isinstance(self._credential_store, ManagedCredentialStore):
            return self.get_credential_store_status()
        try:
            with self._credential_store.mutation_guard():
                st = self._credential_store.set_mode(req.mode)
        except CredentialStoreError as exc:
            raise EngineAppError(
                503,
                exc.code,
                self._ai_provider.redact(exc.message),
                field_path="mode",
                recovery_hint="Windows 系统凭据管理器不可用，可选择 session_memory 会话内存模式。",
            ) from exc
        self._ai_previews.clear()
        self._repair_previews.clear()
        return st

    def list_provider_kinds(self) -> list[ProviderKindInfo]:
        return describe_provider_kinds()

    def _register_secret_redaction(self, secret: str) -> None:
        if secret and hasattr(self._credential_store, "register_secret_for_redaction"):
            self._credential_store.register_secret_for_redaction(secret)  # type: ignore[attr-defined]

    def _provider_credential_status(
        self,
        cred_ref: str,
        *,
        expected_endpoint: str | None = None,
        expected_kind: str | None = None,
    ) -> tuple[bool, Literal["configured", "missing", "store_unavailable"], CredentialStoreMode, str | None]:
        st = self.get_credential_store_status()
        if st.errorCode == "CREDENTIAL_STATE_CORRUPTED" and st.mode in ("windows_credential_manager", "unavailable"):
            return False, "store_unavailable", st.mode, "CREDENTIAL_STATE_CORRUPTED"
        if st.mode == "unavailable":
            return False, "store_unavailable", st.mode, "CREDENTIAL_STORE_UNAVAILABLE"
        q_fn = getattr(self._credential_store, "get_quarantine_state", None)
        q_state = q_fn(cred_ref, mode=st.mode) if callable(q_fn) else None
        if q_state == "state_corrupted":
            return False, "store_unavailable", st.mode, "CREDENTIAL_STATE_CORRUPTED"
        if q_state == "pending_delete":
            return False, "missing", st.mode, "AI_CREDENTIAL_PENDING_CLEANUP"
        if q_state == "inconsistent":
            return False, "missing", st.mode, "AI_CREDENTIAL_INCONSISTENT"
        try:
            secret = self._credential_store.get_secret(cred_ref)
        except CredentialStoreError:
            return False, "store_unavailable", st.mode, "CREDENTIAL_STORE_UNAVAILABLE"
        if secret:
            b_fn = getattr(self._credential_store, "get_credential_binding", None)
            if callable(b_fn) and expected_endpoint is not None:
                binding = b_fn(cred_ref, mode=st.mode)
                if binding is not None:
                    b_ep = binding.get("endpoint") or ""
                    b_kind = binding.get("kind") or ""
                    if b_ep != expected_endpoint or (expected_kind is not None and b_kind != expected_kind):
                        return False, "missing", st.mode, "AI_CREDENTIAL_CONFIG_MISMATCH"
            return True, "configured", st.mode, None
        return False, "missing", st.mode, "AI_CREDENTIAL_MISSING"

    @staticmethod
    def _credential_issue_message(provider_id: str, cred_ref: str, issue_code: str | None) -> str:
        if issue_code == "CREDENTIAL_STATE_CORRUPTED":
            return "Credential store state file is corrupted or unreadable; system credentials are locked fail-closed."
        if issue_code == "CREDENTIAL_STORE_UNAVAILABLE":
            return "System credential store is unavailable; enable session_memory mode or restore OS credential store."
        if issue_code == "AI_CREDENTIAL_PENDING_CLEANUP":
            return (
                f"Credential '{cred_ref}' for provider '{provider_id}' is pending cleanup after an earlier delete failure "
                "and cannot be reused. Retry deletion or explicitly enter a new API key."
            )
        if issue_code == "AI_CREDENTIAL_INCONSISTENT":
            return (
                f"Credential '{cred_ref}' for provider '{provider_id}' is quarantined after an incomplete persistence/recovery "
                "failure and cannot be reused. Retry deletion or explicitly enter a new API key."
            )
        if issue_code == "AI_CREDENTIAL_CONFIG_MISMATCH":
            return (
                f"Credential '{cred_ref}' for provider '{provider_id}' does not match the current endpoint or protocol kind. "
                "Explicitly re-enter the API key for this endpoint."
            )
        return f"Credential for provider '{provider_id}' ({cred_ref}) is missing or deleted. Rotate/re-enter key before calling."

    @staticmethod
    def _normalize_provider_kind(raw_kind: str) -> ProviderKind:
        if raw_kind in ("openai_compatible", "anthropic", "gemini"):
            return raw_kind  # type: ignore[return-value]
        return "openai_compatible"

    def _provider_to_dto(self, row: AiProvider) -> ProviderSummaryResponse:
        kind = self._normalize_provider_kind(row.kind)
        has_cred, cred_status, cred_mode, _ = self._provider_credential_status(
            row.credential_ref,
            expected_endpoint=row.endpoint,
            expected_kind=kind,
        )
        if not row.enabled:
            has_cred = False
        return ProviderSummaryResponse(
            providerId=row.id,
            name=row.name,
            kind=kind,
            endpoint=row.endpoint,
            defaultModel=row.default_model,
            credentialRef=row.credential_ref,
            credentialMode=cred_mode,
            credentialStatus=cred_status,
            hasCredential=has_cred,
            supportsListModels=provider_supports_list_models(kind),
            timeoutSeconds=row.timeout_seconds,
            enabled=row.enabled,
            createdAt=_iso(row.created_at),
            updatedAt=_iso(row.updated_at),
        )

    def _provider_config(self, row: AiProvider) -> ProviderConfig:
        return ProviderConfig(
            providerId=row.id,
            kind=self._normalize_provider_kind(row.kind),
            endpoint=row.endpoint,
            defaultModel=row.default_model,
            credentialRef=row.credential_ref,
            timeoutSeconds=row.timeout_seconds,
        )

    def _put_credential_uncommitted(self, cred_ref: str, secret: str) -> None:
        put_fn = getattr(self._credential_store, "put_secret")
        try:
            put_fn(cred_ref, secret, clear_quarantine=False)
        except TypeError:
            put_fn(cred_ref, secret)

    @contextmanager
    def _credential_mutation(self) -> Iterator[None]:
        if not isinstance(self._credential_store, ManagedCredentialStore):
            yield
            return
        try:
            with self._credential_store.mutation_guard():
                yield
        except CredentialStoreError as exc:
            raise EngineAppError(
                503,
                exc.code,
                self._ai_provider.redact(exc.message),
                field_path="credentialRef",
            ) from exc

    def _mark_credential_quarantined(
        self,
        cred_ref: str,
        state: Literal["pending_delete", "inconsistent"],
        reason: str,
        *,
        backend: Literal["windows_credential_manager", "session_memory", "all"] | None = None,
    ) -> None:
        mark_fn = getattr(self._credential_store, "mark_quarantined", None)
        if callable(mark_fn):
            try:
                mark_fn(cred_ref, state, reason, backend=backend)
            except TypeError:
                mark_fn(cred_ref, state, reason)

    def _anchor_credential_binding(
        self,
        cred_ref: str,
        *,
        endpoint: str,
        kind: str,
        backend: Literal["windows_credential_manager", "session_memory", "all"] = "all",
        only_if_os_secret_exists: bool = False,
    ) -> None:
        anchor_fn = getattr(self._credential_store, "anchor_credential_binding", None)
        if callable(anchor_fn):
            anchor_fn(
                cred_ref,
                endpoint=endpoint,
                kind=kind,
                backend=backend,
                only_if_os_secret_exists=only_if_os_secret_exists,
            )

    def _delete_failure_recovery_hint(self, cred_ref: str, exc: CredentialStoreError) -> str:
        if exc.code == "CREDENTIAL_STATE_CORRUPTED":
            return "凭据状态文件已损坏或不可读，系统凭据已锁定 fail-closed；请先修复状态文件后重试。"
        q_fn = getattr(self._credential_store, "get_quarantine_state", None)
        q_state = q_fn(cred_ref, mode="windows_credential_manager") if callable(q_fn) else None
        if exc.code == "CREDENTIAL_STATE_PERSISTENCE_FAILED":
            if q_state == "pending_delete":
                return "状态文件持久化失败，但待清理隔离状态已记录至备份日志并跨重启阻断旧凭据；请恢复存储后重试删除或显式录入新密钥。"
            return "状态文件与备份日志持久化均失败，本次未修改系统凭据也未能保存隔离状态；请检查数据目录权限与磁盘空间后重试。"
        if "state file persistence also failed" in exc.message:
            return "系统凭据删除失败且状态文件写入也失败，但删除前已将待清理隔离状态持久化至备份日志并跨重启生效；请恢复凭据存储及状态目录后重试删除或显式录入新密钥。"
        return "系统凭据清理失败，已持久化待清理隔离状态至存储并保留可重试状态；请恢复凭据存储后重试删除或显式录入新密钥。"

    def _commit_credential_binding(
        self,
        cred_ref: str,
        *,
        endpoint: str,
        kind: str,
        clear_quarantine: bool,
        rotate_version: bool,
    ) -> None:
        bind_fn = getattr(self._credential_store, "commit_credential_binding", None)
        if callable(bind_fn):
            bind_fn(
                cred_ref,
                endpoint=endpoint,
                kind=kind,
                clear_quarantine=clear_quarantine,
                rotate_version=rotate_version,
            )
            return
        if clear_quarantine:
            clear_fn = getattr(self._credential_store, "clear_quarantine", None)
            if callable(clear_fn):
                clear_fn(cred_ref)

    def _current_credential_version(
        self, cred_ref: str, *, mode: CredentialStoreMode | None = None
    ) -> str:
        ver_fn = getattr(self._credential_store, "get_credential_version", None)
        if callable(ver_fn):
            return ver_fn(cred_ref, mode=mode) or ""
        try:
            sec = self._credential_store.get_secret(cred_ref)
        except CredentialStoreError:
            return ""
        return hashlib.sha256(sec.encode("utf-8")).hexdigest()[:16] if sec else ""

    def _rollback_credential_put(self, cred_ref: str, previous_secret: str | None) -> None:
        rollback_fn = getattr(self._credential_store, "rollback_put_secret", None)
        if callable(rollback_fn):
            rollback_fn(cred_ref, previous_secret)
            return
        if previous_secret is not None:
            self._credential_store.put_secret(cred_ref, previous_secret)
        else:
            self._credential_store.delete_secret(cred_ref)

    def _snapshot_all_credentials(self, cred_ref: str) -> Any:
        snap_fn = getattr(self._credential_store, "snapshot_all_secrets", None)
        if callable(snap_fn):
            return snap_fn(cred_ref)
        try:
            return self._credential_store.get_secret(cred_ref)
        except CredentialStoreError:
            return None

    def _restore_all_credentials(self, cred_ref: str, snapshot: Any) -> None:
        restore_fn = getattr(self._credential_store, "restore_all_secrets", None)
        if callable(restore_fn):
            restore_fn(cred_ref, snapshot)
            return
        if isinstance(snapshot, str):
            self._credential_store.put_secret(cred_ref, snapshot)

    def list_providers(self) -> list[ProviderSummaryResponse]:
        with self._session_factory() as session:
            rows = session.execute(select(AiProvider).order_by(AiProvider.created_at.asc())).scalars().all()
            return [self._provider_to_dto(r) for r in rows]

    def upsert_provider(self, req: UpsertProviderRequest) -> ProviderSummaryResponse:
        clean_endpoint = validate_ai_provider_endpoint(req.endpoint)
        kind_norm = self._normalize_provider_kind(req.kind)
        now = _utc_now()
        cred_ref = f"cred:{req.providerId}"
        secret_to_write = req.apiKey.strip() if (req.apiKey is not None and req.apiKey.strip() != "") else None
        if secret_to_write is not None:
            self._register_secret_redaction(secret_to_write)

        prev_secret: str | None = None
        prev_quarantine: dict[str, str] | None = None
        wrote_intent = False
        wrote_secret = False
        had_valid_binding_before = False
        is_existing = False
        old_endpoint: str | None = None
        old_kind: str | None = None
        target_changed = False
        begin_intent_fn = getattr(self._credential_store, "begin_os_write_intent", None)
        abort_intent_fn = getattr(self._credential_store, "abort_os_write_intent", None)

        with self._credential_mutation(), self._session_factory() as session:
            active_mode = self.get_credential_store_status().mode
            row = session.get(AiProvider, req.providerId)
            if row is not None:
                is_existing = True
                old_endpoint = row.endpoint
                old_kind = self._normalize_provider_kind(row.kind)
                target_changed = clean_endpoint != old_endpoint or kind_norm != old_kind
                had_valid_binding_before, _, _, _ = self._provider_credential_status(
                    cred_ref,
                    expected_endpoint=row.endpoint,
                    expected_kind=old_kind,
                )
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

            session.flush()

            try:
                if target_changed and (secret_to_write is None or active_mode != "windows_credential_manager"):
                    self._anchor_credential_binding(
                        cred_ref,
                        endpoint=old_endpoint or "",
                        kind=old_kind or "",
                        backend="all" if secret_to_write is None else "windows_credential_manager",
                        only_if_os_secret_exists=False,
                    )
                elif not is_existing and secret_to_write is None:
                    self._anchor_credential_binding(
                        cred_ref,
                        endpoint="__unmatched_preexisting__",
                        kind="__unmatched_preexisting__",
                        backend="windows_credential_manager",
                        only_if_os_secret_exists=True,
                    )
            except CredentialStoreError as exc:
                session.rollback()
                self._ai_previews.clear()
                self._repair_previews.clear()
                raise EngineAppError(
                    503,
                    exc.code,
                    self._ai_provider.redact(exc.message),
                    field_path="apiKey",
                    recovery_hint="凭据绑定状态写入失败或已损坏，本次配置未提交；请检查系统凭据状态目录后重试。",
                ) from exc

            if secret_to_write is not None:
                try:
                    prev_secret = self._credential_store.get_secret(cred_ref)
                except CredentialStoreError:
                    prev_secret = None
                if prev_secret:
                    self._register_secret_redaction(prev_secret)
                try:
                    if callable(begin_intent_fn):
                        prev_quarantine = begin_intent_fn(cred_ref, reason="PROVIDER_UPSERT_IN_PROGRESS")
                        wrote_intent = True
                    self._put_credential_uncommitted(cred_ref, secret_to_write)
                    wrote_secret = True
                except CredentialStoreError as exc:
                    session.rollback()
                    if wrote_intent and callable(abort_intent_fn):
                        try:
                            abort_intent_fn(cred_ref, prev_quarantine)
                        except CredentialStoreError:
                            pass
                    self._ai_previews.clear()
                    self._repair_previews.clear()
                    raise EngineAppError(
                        503,
                        exc.code,
                        self._ai_provider.redact(exc.message),
                        field_path="apiKey",
                        recovery_hint="请检查系统凭据管理器状态与状态文件，或先切换为会话内存模式后再保存密钥。",
                    ) from exc

            try:
                session.commit()
            except Exception as exc:
                session.rollback()
                self._ai_previews.clear()
                self._repair_previews.clear()
                if wrote_secret:
                    recovery_ok = True
                    try:
                        self._rollback_credential_put(cred_ref, prev_secret)
                        if wrote_intent and callable(abort_intent_fn):
                            abort_intent_fn(cred_ref, prev_quarantine)
                    except Exception:
                        recovery_ok = False
                    if not recovery_ok:
                        try:
                            self._mark_credential_quarantined(cred_ref, "inconsistent", "CREDENTIAL_ROLLBACK_FAILED")
                        except Exception:
                            pass
                        raise EngineAppError(
                            500,
                            "PROVIDER_CREDENTIAL_INCONSISTENT",
                            self._ai_provider.redact(
                                f"Failed to persist AI provider '{req.providerId}' ({type(exc).__name__}), "
                                "and credential cleanup/restoration also failed."
                            ),
                            field_path="providerId",
                            recovery_hint="数据库提交失败且凭据清理或恢复未成功，系统已隔离该凭据并阻止校验与调用；请检查凭据存储后重新录入新密钥或重试删除。",
                        ) from exc
                raise EngineAppError(
                    500,
                    "PROVIDER_PERSISTENCE_FAILED",
                    self._ai_provider.redact(f"Failed to persist AI provider '{req.providerId}': {type(exc).__name__}"),
                    field_path="providerId",
                    recovery_hint="数据库提交失败，已回滚本次配置与密钥变更，请重试。",
                ) from exc

            if wrote_secret or (not target_changed and had_valid_binding_before):
                try:
                    self._commit_credential_binding(
                        cred_ref,
                        endpoint=clean_endpoint,
                        kind=kind_norm,
                        clear_quarantine=wrote_secret,
                        rotate_version=wrote_secret,
                    )
                except CredentialStoreError as exc:
                    try:
                        self._mark_credential_quarantined(cred_ref, "inconsistent", exc.code)
                    except Exception:
                        pass
                    self._ai_previews.clear()
                    self._repair_previews.clear()
                    raise EngineAppError(
                        500,
                        "PROVIDER_CREDENTIAL_INCONSISTENT",
                        self._ai_provider.redact(f"Provider committed, but credential state update failed: {exc.code}"),
                        field_path="providerId",
                        recovery_hint="凭据状态持久化未完成，系统已隔离该凭据；请检查存储状态后重试或重新录入密钥。",
                    ) from exc
            self._ai_previews.clear()
            self._repair_previews.clear()
            return self._provider_to_dto(row)

    def delete_provider(self, provider_id: str) -> None:
        now = _utc_now()
        with self._credential_mutation(), self._session_factory() as session:
            row = session.get(AiProvider, provider_id)
            if row is None:
                raise EngineAppError(404, "PROVIDER_NOT_FOUND", f"AI provider '{provider_id}' not found.")
            cred_ref = row.credential_ref
            cred_snapshot = self._snapshot_all_credentials(cred_ref)
            try:
                self._credential_store.delete_secret(cred_ref)
            except CredentialStoreError as exc:
                q_fn = getattr(self._credential_store, "get_quarantine_state", None)
                q_state = q_fn(cred_ref, mode="windows_credential_manager") if callable(q_fn) else None
                if q_state == "pending_delete":
                    row.enabled = False
                    row.updated_at = now
                    try:
                        session.commit()
                    except Exception:
                        session.rollback()
                else:
                    session.rollback()
                self._ai_previews.clear()
                self._repair_previews.clear()
                raise EngineAppError(
                    503,
                    exc.code,
                    self._ai_provider.redact(exc.message),
                    field_path="credentialRef",
                    recovery_hint=self._delete_failure_recovery_hint(cred_ref, exc),
                ) from exc

            session.delete(row)
            try:
                session.commit()
            except Exception as exc:
                session.rollback()
                self._ai_previews.clear()
                self._repair_previews.clear()
                try:
                    self._restore_all_credentials(cred_ref, cred_snapshot)
                except Exception:
                    try:
                        self._mark_credential_quarantined(
                            cred_ref,
                            "inconsistent",
                            "CREDENTIAL_RESTORE_FAILED",
                            backend="all",
                        )
                    except Exception:
                        pass
                    raise EngineAppError(
                        500,
                        "PROVIDER_CREDENTIAL_INCONSISTENT",
                        self._ai_provider.redact(
                            f"Failed to delete AI provider '{provider_id}' ({type(exc).__name__}), "
                            "and credential restoration also failed."
                        ),
                        field_path="providerId",
                        recovery_hint="数据库删除提交失败且凭据恢复未成功，系统已隔离该凭据；请检查凭据存储后重新录入或重试删除。",
                    ) from exc
                raise EngineAppError(
                    500,
                    "PROVIDER_PERSISTENCE_FAILED",
                    self._ai_provider.redact(f"Failed to delete AI provider '{provider_id}': {type(exc).__name__}"),
                    field_path="providerId",
                    recovery_hint="数据库提交失败，已回滚本次删除操作，请重试。",
                ) from exc

        self._ai_previews.clear()
        self._repair_previews.clear()

    def rotate_provider_credential(self, provider_id: str, req: RotateCredentialRequest) -> ProviderSummaryResponse:
        secret_val = req.apiKey.strip()
        if not secret_val:
            raise EngineAppError(422, "EMPTY_API_KEY", "API key must not be empty.", field_path="apiKey")
        self._register_secret_redaction(secret_val)
        now = _utc_now()
        begin_intent_fn = getattr(self._credential_store, "begin_os_write_intent", None)
        abort_intent_fn = getattr(self._credential_store, "abort_os_write_intent", None)
        prev_quarantine: dict[str, str] | None = None
        wrote_intent = False
        with self._credential_mutation(), self._session_factory() as session:
            row = session.get(AiProvider, provider_id)
            if row is None:
                raise EngineAppError(404, "PROVIDER_NOT_FOUND", f"AI provider '{provider_id}' not found.")
            cred_ref = row.credential_ref
            row_endpoint = row.endpoint
            row_kind = self._normalize_provider_kind(row.kind)
            row.updated_at = now
            session.flush()

            try:
                prev_secret = self._credential_store.get_secret(cred_ref)
            except CredentialStoreError:
                prev_secret = None
            if prev_secret:
                self._register_secret_redaction(prev_secret)

            try:
                if callable(begin_intent_fn):
                    prev_quarantine = begin_intent_fn(cred_ref, reason="PROVIDER_ROTATE_IN_PROGRESS")
                    wrote_intent = True
                self._put_credential_uncommitted(cred_ref, secret_val)
            except CredentialStoreError as exc:
                session.rollback()
                if wrote_intent and callable(abort_intent_fn):
                    try:
                        abort_intent_fn(cred_ref, prev_quarantine)
                    except CredentialStoreError:
                        pass
                self._ai_previews.clear()
                self._repair_previews.clear()
                raise EngineAppError(
                    503,
                    exc.code,
                    self._ai_provider.redact(exc.message),
                    field_path="apiKey",
                    recovery_hint="系统凭据存储写入失败，请检查系统凭据管理器或切换至会话内存模式。",
                ) from exc

            try:
                session.commit()
            except Exception as exc:
                session.rollback()
                self._ai_previews.clear()
                self._repair_previews.clear()
                recovery_ok = True
                try:
                    self._rollback_credential_put(cred_ref, prev_secret)
                    if wrote_intent and callable(abort_intent_fn):
                        abort_intent_fn(cred_ref, prev_quarantine)
                except Exception:
                    recovery_ok = False
                if not recovery_ok:
                    try:
                        self._mark_credential_quarantined(cred_ref, "inconsistent", "CREDENTIAL_ROLLBACK_FAILED")
                    except Exception:
                        pass
                    raise EngineAppError(
                        500,
                        "PROVIDER_CREDENTIAL_INCONSISTENT",
                        self._ai_provider.redact(
                            f"Failed to rotate credential for '{provider_id}' ({type(exc).__name__}), "
                            "and credential restoration also failed."
                        ),
                        field_path="apiKey",
                        recovery_hint="数据库提交失败且原密钥恢复未成功，系统已隔离该凭据并阻止校验与调用；请检查凭据存储后重新录入新密钥或执行删除。",
                    ) from exc
                raise EngineAppError(
                    500,
                    "PROVIDER_PERSISTENCE_FAILED",
                    self._ai_provider.redact(f"Failed to rotate credential for '{provider_id}': {type(exc).__name__}"),
                    field_path="apiKey",
                    recovery_hint="数据库提交失败，已恢复原密钥，请重试。",
                ) from exc

            try:
                self._commit_credential_binding(
                    cred_ref,
                    endpoint=row_endpoint,
                    kind=row_kind,
                    clear_quarantine=True,
                    rotate_version=True,
                )
            except CredentialStoreError as exc:
                try:
                    self._mark_credential_quarantined(cred_ref, "inconsistent", exc.code)
                except Exception:
                    pass
                self._ai_previews.clear()
                self._repair_previews.clear()
                raise EngineAppError(
                    500,
                    "PROVIDER_CREDENTIAL_INCONSISTENT",
                    self._ai_provider.redact(f"Credential rotated in DB, but binding persistence failed: {exc.code}"),
                    field_path="apiKey",
                    recovery_hint="凭据状态持久化未完成，系统已隔离该凭据；请检查存储状态后重试。",
                ) from exc
            self._ai_previews.clear()
            self._repair_previews.clear()
            return self._provider_to_dto(row)

    def delete_provider_credential(self, provider_id: str) -> ProviderSummaryResponse:
        now = _utc_now()
        with self._credential_mutation(), self._session_factory() as session:
            row = session.get(AiProvider, provider_id)
            if row is None:
                raise EngineAppError(404, "PROVIDER_NOT_FOUND", f"AI provider '{provider_id}' not found.")
            cred_ref = row.credential_ref
            cred_snapshot = self._snapshot_all_credentials(cred_ref)
            try:
                self._credential_store.delete_secret(cred_ref)
            except CredentialStoreError as exc:
                self._ai_previews.clear()
                self._repair_previews.clear()
                raise EngineAppError(
                    503,
                    exc.code,
                    self._ai_provider.redact(exc.message),
                    field_path="credentialRef",
                    recovery_hint=self._delete_failure_recovery_hint(cred_ref, exc),
                ) from exc
            row.updated_at = now
            try:
                session.commit()
            except Exception as exc:
                session.rollback()
                self._ai_previews.clear()
                self._repair_previews.clear()
                try:
                    self._restore_all_credentials(cred_ref, cred_snapshot)
                except Exception:
                    try:
                        self._mark_credential_quarantined(
                            cred_ref,
                            "inconsistent",
                            "CREDENTIAL_RESTORE_FAILED",
                            backend="all",
                        )
                    except Exception:
                        pass
                    raise EngineAppError(
                        500,
                        "PROVIDER_CREDENTIAL_INCONSISTENT",
                        self._ai_provider.redact(
                            f"Failed to update provider '{provider_id}' after credential delete ({type(exc).__name__}), "
                            "and credential restoration also failed."
                        ),
                        field_path="credentialRef",
                        recovery_hint="数据库提交失败且凭据恢复未成功，系统已隔离该凭据；请检查凭据存储后重新录入或重试删除。",
                    ) from exc
                raise EngineAppError(
                    500,
                    "PROVIDER_PERSISTENCE_FAILED",
                    self._ai_provider.redact(f"Failed to update provider '{provider_id}' after credential delete: {type(exc).__name__}"),
                    field_path="credentialRef",
                    recovery_hint="数据库提交失败，已回滚本次删除操作，请重试。",
                ) from exc
            self._ai_previews.clear()
            self._repair_previews.clear()
            return self._provider_to_dto(row)

    async def validate_provider(self, provider_id: str):
        with self._session_factory() as session:
            row = session.get(AiProvider, provider_id)
            if row is None:
                raise EngineAppError(404, "PROVIDER_NOT_FOUND", f"AI provider '{provider_id}' not found.")
            cfg = self._provider_config(row)
            enabled = bool(row.enabled)
        has_cred, _cred_status, _cred_mode, issue_code = self._provider_credential_status(
            cfg.credentialRef,
            expected_endpoint=cfg.endpoint,
            expected_kind=cfg.kind,
        )
        if not has_cred:
            if issue_code in (
                "CREDENTIAL_STATE_CORRUPTED",
                "AI_CREDENTIAL_PENDING_CLEANUP",
                "AI_CREDENTIAL_INCONSISTENT",
                "AI_CREDENTIAL_CONFIG_MISMATCH",
                "CREDENTIAL_STORE_UNAVAILABLE",
            ):
                return ConnectionValidationResult(
                    ok=False,
                    providerId=cfg.providerId,
                    providerKind=cfg.kind,
                    listModelsSupported=provider_supports_list_models(cfg.kind),
                    errorCode=issue_code,
                    message=self._credential_issue_message(cfg.providerId, cfg.credentialRef, issue_code),
                )
            if not enabled:
                return ConnectionValidationResult(
                    ok=False,
                    providerId=cfg.providerId,
                    providerKind=cfg.kind,
                    listModelsSupported=provider_supports_list_models(cfg.kind),
                    errorCode="PROVIDER_DISABLED",
                    message=f"Provider '{cfg.providerId}' is disabled.",
                )
            return ConnectionValidationResult(
                ok=False,
                providerId=cfg.providerId,
                providerKind=cfg.kind,
                listModelsSupported=provider_supports_list_models(cfg.kind),
                errorCode=issue_code or "AI_CREDENTIAL_MISSING",
                message=self._credential_issue_message(cfg.providerId, cfg.credentialRef, issue_code),
            )
        if not enabled:
            return ConnectionValidationResult(
                ok=False,
                providerId=cfg.providerId,
                providerKind=cfg.kind,
                listModelsSupported=provider_supports_list_models(cfg.kind),
                errorCode="PROVIDER_DISABLED",
                message=f"Provider '{cfg.providerId}' is disabled.",
            )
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
        provider_kind: str | None,
        provider_endpoint: str | None,
        model_name: str | None,
        credential_mode: str | None = None,
        credential_version: str | None = None,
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
            "providerKind": provider_kind or "",
            "providerEndpoint": provider_endpoint or "",
            "model": model_name or "",
            "credentialMode": credential_mode or "",
            "credentialVersion": credential_version or "",
        }
        canonical = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
        return hashlib.sha256(canonical.encode("utf-8")).hexdigest()

    def _prune_expired_previews(self) -> None:
        now_mono = time.monotonic()
        expired = [tok for tok, (_fp, exp) in self._ai_previews.items() if exp <= now_mono]
        for tok in expired:
            self._ai_previews.pop(tok, None)

    def _prime_provider_secrets_for_redaction(self, session: Session) -> None:
        refs = list(session.execute(select(AiProvider.credential_ref)).scalars().all())
        prime_fn = getattr(self._credential_store, "prime_redaction_secrets", None)
        if callable(prime_fn):
            prime_fn(refs)
            return
        for ref in refs:
            try:
                secret = self._credential_store.get_secret(ref)
            except CredentialStoreError:
                secret = None
            if secret:
                self._register_secret_redaction(secret)

    def _contains_secret(self, value: Any) -> bool:
        if isinstance(value, str):
            return self._ai_provider.redact(value) != value
        if isinstance(value, list):
            return any(self._contains_secret(v) for v in value)
        if isinstance(value, dict):
            for k, v in value.items():
                if isinstance(k, str) and self._ai_provider.redact(k) != k:
                    return True
                if self._contains_secret(v):
                    return True
            return False
        try:
            serialized = json.dumps(value, ensure_ascii=False)
        except Exception:
            serialized = str(value)
        return self._ai_provider.redact(serialized) != serialized

    def _build_redacted_generate_payload(
        self,
        session: Session,
        *,
        page_url: str,
        snippet: str,
        draft_spec: dict[str, Any],
        failure_context: str | None,
    ) -> tuple[str, str, dict[str, Any], str | None]:
        self._prime_provider_secrets_for_redaction(session)
        safe_page_url = self._ai_provider.redact(page_url)
        safe_snippet = self._ai_provider.redact(snippet)
        safe_draft_spec = self._redact_payload_value(draft_spec)
        safe_failure_context = self._ai_provider.redact(failure_context) if failure_context is not None else None
        return safe_page_url, safe_snippet, safe_draft_spec, safe_failure_context

    async def preview_ai_payload(self, req: PreviewGeneratePayloadRequest) -> PreviewGeneratePayloadResponse:
        with self._session_factory() as session:
            project, _w, _s, draft_spec, snap, snippet, provider, model_name = self._resolve_provider_and_snippet(
                session,
                project_id=req.projectId,
                stage=req.stage,
                task=req.task,
                max_snippet_chars=req.maxSnippetChars,
            )
            snap_id = snap.id
            snap_sha = snap.sha256
            project_rev = project.revision
            provider_id = provider.id if provider else None
            provider_kind = self._normalize_provider_kind(provider.kind) if provider else None
            provider_endpoint = provider.endpoint if provider else None
            has_cred, _cred_status, cred_mode, cred_issue_code = (
                self._provider_credential_status(
                    provider.credential_ref,
                    expected_endpoint=provider.endpoint,
                    expected_kind=provider_kind,
                )
                if provider is not None
                else (False, "missing", "unavailable", None)
            )
            cred_version = (
                self._current_credential_version(provider.credential_ref, mode=cred_mode)
                if (provider is not None and has_cred)
                else ""
            )
            config_issue_code: str | None = None
            if provider is not None and not has_cred:
                config_issue_code = cred_issue_code or "AI_CREDENTIAL_MISSING"
            elif provider is None or not provider.enabled or not model_name:
                config_issue_code = "AI_PROVIDER_NOT_CONFIGURED"
            configured = bool(provider and provider.enabled and model_name and has_cred)
            raw_truncated = len(snippet) >= req.maxSnippetChars
            safe_page_url, safe_snippet, safe_draft_spec, safe_failure_context = self._build_redacted_generate_payload(
                session,
                page_url=snap.page_url,
                snippet=snippet,
                draft_spec=draft_spec,
                failure_context=req.failureContext,
            )

        preview_digest = self._compute_ai_preview_fingerprint(
            project_id=req.projectId,
            project_revision=project_rev,
            stage=req.stage,
            task=req.task,
            snapshot_id=snap_id,
            snapshot_sha256=snap_sha,
            page_url=safe_page_url,
            max_snippet_chars=req.maxSnippetChars,
            snippet=safe_snippet,
            draft_spec=safe_draft_spec,
            failure_context=safe_failure_context,
            provider_id=provider_id,
            provider_kind=provider_kind,
            provider_endpoint=provider_endpoint,
            model_name=model_name,
            credential_mode=cred_mode,
            credential_version=cred_version,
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
                pageUrl=safe_page_url,
                htmlSnippet=safe_snippet,
                currentSpec=safe_draft_spec,
                failureContext=safe_failure_context,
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
            providerKind=provider_kind,
            providerEndpoint=provider_endpoint,
            model=model_name,
            hasCredential=has_cred,
            configIssueCode=config_issue_code,
            stage=req.stage,
            snapshotId=snap_id,
            snapshotSha256=snap_sha,
            pageUrl=safe_page_url,
            htmlSnippet=safe_snippet,
            currentSpec=safe_draft_spec,
            failureContext=safe_failure_context,
            snippetChars=len(safe_snippet),
            snippetBytes=len(safe_snippet.encode("utf-8")),
            estimatedPromptTokens=est.promptTokens,
            truncated=raw_truncated,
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
        credential_mode: CredentialStoreMode = "windows_credential_manager"
        credential_version: str = ""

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
            if provider is None:
                raise EngineAppError(
                    422,
                    "AI_PROVIDER_NOT_CONFIGURED",
                    "No enabled AI provider or model binding is configured. You can continue editing manually.",
                    field_path="providerId",
                )
            provider_kind = self._normalize_provider_kind(provider.kind)
            has_cred, _cred_status, cred_mode, cred_issue_code = self._provider_credential_status(
                provider.credential_ref,
                expected_endpoint=provider.endpoint,
                expected_kind=provider_kind,
            )
            if not has_cred:
                if cred_issue_code in ("CREDENTIAL_STORE_UNAVAILABLE", "CREDENTIAL_STATE_CORRUPTED"):
                    raise EngineAppError(
                        503,
                        cred_issue_code,
                        self._credential_issue_message(provider.id, provider.credential_ref, cred_issue_code),
                        field_path="apiKey",
                    )
                err_code = cred_issue_code or "AI_CREDENTIAL_MISSING"
                raise EngineAppError(
                    422,
                    err_code,
                    self._credential_issue_message(provider.id, provider.credential_ref, err_code),
                    field_path="apiKey",
                )
            if not provider.enabled or not model_name:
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

            safe_page_url, safe_snippet, safe_draft_spec, safe_failure_context = self._build_redacted_generate_payload(
                session,
                page_url=snap.page_url,
                snippet=snippet,
                draft_spec=draft_spec,
                failure_context=req.failureContext,
            )
            cred_version = self._current_credential_version(provider.credential_ref, mode=cred_mode)

            current_digest = self._compute_ai_preview_fingerprint(
                project_id=req.projectId,
                project_revision=project.revision,
                stage=req.stage,
                task=req.task,
                snapshot_id=snap.id,
                snapshot_sha256=snap.sha256,
                page_url=safe_page_url,
                max_snippet_chars=req.maxSnippetChars,
                snippet=safe_snippet,
                draft_spec=safe_draft_spec,
                failure_context=safe_failure_context,
                provider_id=provider.id,
                provider_kind=provider_kind,
                provider_endpoint=provider.endpoint,
                model_name=model_name,
                credential_mode=cred_mode,
                credential_version=cred_version,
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
                pageUrl=safe_page_url,
                htmlSnippet=safe_snippet,
                currentSpec=safe_draft_spec,
                failureContext=safe_failure_context,
            )
            return WorkbenchService.PreparedAiGeneration(
                project_id=project.id,
                source_id=source.id,
                base_revision=project.revision,
                stage=req.stage,
                task=req.task,
                cfg=cfg,
                model_name=model_name,
                page_url=safe_page_url,
                snap_id=snap.id,
                snap_sha=snap.sha256,
                snippet=safe_snippet,
                draft_spec=safe_draft_spec,
                current_digest=current_digest,
                gen_req=gen_req,
                credential_mode=cred_mode,
                credential_version=cred_version,
            )

    def verify_prepared_ai_execution_binding(
        self, prepared: PreparedAiGeneration | PreparedRepairExecution
    ) -> None:
        """Re-verify provider endpoint, model, storage mode, and credential version before outbound dispatch."""
        with self._session_factory() as session:
            binding = session.get(ModelBinding, prepared.task)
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

            if provider is None or not provider.enabled or not model_name:
                raise EngineAppError(
                    409,
                    "AI_CONFIG_STALE",
                    "AI provider or model binding is no longer active; please re-preview and confirm before running.",
                    field_path="previewToken",
                    recovery_hint="Provider 或模型绑定已变更，请重新预览并确认后再发送。",
                )

            curr_kind = self._normalize_provider_kind(provider.kind)
            if (
                provider.id != prepared.cfg.providerId
                or curr_kind != prepared.cfg.kind
                or provider.endpoint != prepared.cfg.endpoint
                or model_name != prepared.model_name
            ):
                raise EngineAppError(
                    409,
                    "AI_CONFIG_STALE",
                    "AI provider endpoint, protocol, or model binding changed after confirmation; please re-preview and confirm.",
                    field_path="previewToken",
                    recovery_hint="Provider 端点、协议或绑定模型已更新，请重新预览并确认后再发送。",
                )

            has_cred, _, curr_mode, issue_code = self._provider_credential_status(
                provider.credential_ref,
                expected_endpoint=provider.endpoint,
                expected_kind=curr_kind,
            )
            if not has_cred or curr_mode != prepared.credential_mode:
                raise EngineAppError(
                    409,
                    "AI_CONFIG_STALE",
                    f"AI credential or storage mode changed ({issue_code or curr_mode}); please re-preview and confirm.",
                    field_path="previewToken",
                    recovery_hint="凭据状态或存储模式已切换，请重新预览并确认后再发送。",
                )
            curr_ver = self._current_credential_version(provider.credential_ref, mode=curr_mode)
            if not prepared.credential_version or curr_ver != prepared.credential_version:
                raise EngineAppError(
                    409,
                    "AI_CONFIG_STALE",
                    "AI provider credential version changed after confirmation; please re-preview and confirm.",
                    field_path="previewToken",
                    recovery_hint="Provider 密钥已轮换或重新录入，请重新预览并确认后再发送。",
                )

    def persist_ai_generation_result(
        self,
        prepared: PreparedAiGeneration,
        resp: Any,
        *,
        pre_commit_hook: Callable[[Session], None] | None = None,
        on_before_commit: Callable[[Session, GenerateCandidateResponse], None] | None = None,
    ) -> GenerateCandidateResponse:
        with self._session_factory() as session:
            self._prime_provider_secrets_for_redaction(session)
            effective_ok = bool(resp.ok)
            effective_err_code = resp.errorCode
            safe_err_msg = self._ai_provider.redact(resp.errorMessage) if resp.errorMessage else None
            safe_rationale = self._ai_provider.redact(resp.rationale) if getattr(resp, "rationale", None) else ""
            safe_uncertainties = [
                self._ai_provider.redact(u) for u in (getattr(resp, "uncertainties", None) or [])
            ]

            candidate_spec = getattr(resp, "candidateSpec", None)
            if effective_ok and candidate_spec is not None and self._contains_secret(candidate_spec):
                effective_ok = False
                effective_err_code = "AI_CANDIDATE_SECRET_REJECTED"
                safe_err_msg = (
                    "Model returned a structured candidate rule containing a registered secret or credential pattern; rejected."
                )
                candidate_spec = None

            now = _utc_now()
            call_row = ModelCall(
                id=str(uuid.uuid4()),
                project_id=prepared.project_id,
                provider_id=prepared.cfg.providerId,
                task=prepared.task,
                model=prepared.model_name,
                stage=prepared.stage,
                status="SUCCEEDED" if effective_ok else "FAILED",
                prompt_tokens=resp.usage.promptTokens,
                completion_tokens=resp.usage.completionTokens,
                total_tokens=resp.usage.totalTokens,
                latency_ms=resp.usage.latencyMs,
                error_code=effective_err_code,
                error_message=safe_err_msg,
                created_at=now,
            )
            session.add(call_row)

            candidate_dto: RuleCandidateResponse | None = None
            if effective_ok and candidate_spec is not None:
                validation = validate_source(candidate_spec)
                safe_diff = self._redact_payload_value(compute_spec_diff(prepared.draft_spec, candidate_spec))
                safe_diags = self._redact_payload_value([d.model_dump() for d in validation.diagnostics])
                stage_previews: dict[str, Any] = {}
                snap = session.get(PageSnapshot, prepared.snap_id)
                if validation.spec is not None and snap is not None and snap.sha256 == prepared.snap_sha:
                    stage = prepared.stage
                    sample = self._load_bound_page_samples(session, {stage: _snapshot_summary(snap)}).get(stage)
                    if sample is not None:
                        result = test_stage(validation.spec, stage, sample)
                        extracted = result.extracted
                        first_hit = (extracted[0] if extracted else None) if isinstance(extracted, list) else extracted
                        if stage == "content" and isinstance(first_hit, dict):
                            first_hit = {
                                "title": first_hit.get("title"),
                                "bodyCharacters": len(first_hit.get("body") or ""),
                            }
                        needs_review = not result.ok or any(d.severity == "warning" for d in result.diagnostics)
                        stage_previews[stage] = self._redact_payload_value(
                            CandidateStagePreview(
                                stage=stage,
                                ok=result.ok,
                                matchCount=result.matchCount,
                                firstHit=first_hit,
                                missingFields=result.missingFields,
                                diagnostics=result.diagnostics,
                                needsManualReview=needs_review,
                            ).model_dump()
                        )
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
                    candidate_spec_json=json.dumps(candidate_spec, ensure_ascii=False),
                    diff_json=json.dumps(safe_diff, ensure_ascii=False),
                    rationale=safe_rationale,
                    uncertainties_json=json.dumps(safe_uncertainties, ensure_ascii=False),
                    diagnostics_json=json.dumps(safe_diags, ensure_ascii=False),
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
                            "pageUrl": self._ai_provider.redact(prepared.page_url),
                            "snippetChars": len(prepared.snippet),
                            "stagePreviews": stage_previews,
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
                ok=effective_ok,
                providerId=prepared.cfg.providerId,
                model=prepared.model_name,
                errorCode=effective_err_code,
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
        self.verify_prepared_ai_execution_binding(prepared)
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
        content_page_refs: list[StageSnapshotSummary] | None = None,
        toc_page_refs: list[StageSnapshotSummary] | None = None,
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
            contentPageRefs=content_page_refs or [],
            tocPageRefs=toc_page_refs or [],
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
            return {
                (self._ai_provider.redact(k) if isinstance(k, str) else k): self._redact_payload_value(v)
                for k, v in value.items()
            }
        return value

    @staticmethod
    def _repair_chain_context(session: Session, row: RepairRun) -> tuple[ChainMode, str | None]:
        chain_mode: ChainMode = "full_chain"
        entry_book_url: str | None = None
        if row.source_test_run_id:
            entry_row = session.get(TestRunEntry, row.source_test_run_id)
            if entry_row is not None and entry_row.chain_mode in ("full_chain", "book_url"):
                chain_mode = entry_row.chain_mode  # type: ignore[assignment]
                entry_book_url = entry_row.entry_book_url
        if row.sent_preview_json:
            try:
                sp = json.loads(row.sent_preview_json)
            except Exception:
                sp = None
            if isinstance(sp, dict):
                raw_cm = sp.get("chainMode")
                if raw_cm in ("full_chain", "book_url") and not row.source_test_run_id:
                    chain_mode = raw_cm  # type: ignore[assignment]
                if entry_book_url is None and isinstance(sp.get("entryBookUrl"), str):
                    entry_book_url = sp["entryBookUrl"]
        return chain_mode, entry_book_url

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
        chain_mode: ChainMode = "full_chain",
    ) -> tuple[bool, str | None, str | None]:
        required_stages: tuple[StageName, ...] = BOOK_URL_STAGES if chain_mode == "book_url" else STAGES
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
            scoped_draft_samples = {k: v for k, v in draft_samples_now.items() if k in required_stages}
            draft_content_pages_now = self._load_draft_content_pages(session, source)
            if (
                canonical_spec_sha256(draft_spec_now) != base_spec_sha256
                or self._samples_fingerprint_from_summaries(scoped_draft_samples, draft_content_pages_now) != bound_samples_fingerprint
            ):
                return (
                    False,
                    "REPAIR_DRAFT_DIVERGED_FROM_VERSION",
                    f"当前草稿规则或绑定快照已偏离正式版本 {ver_label}（存在未保存的草稿修改），应用基于 {ver_label} 的修复会覆盖当前草稿，因此不可直接应用；请先将当前草稿保存为新版本或回滚后再操作。",
                )
            return True, None, None

        draft_spec_now, draft_samples_now = self._load_draft_spec_and_samples(session, project, website, source)
        scoped_draft_samples = {k: v for k, v in draft_samples_now.items() if k in required_stages}
        draft_content_pages_now = self._load_draft_content_pages(session, source)
        if canonical_spec_sha256(draft_spec_now) != base_spec_sha256:
            return (
                False,
                "REPAIR_STALE_BASE_REVISION",
                "当前草稿规则已变更，请重新预览并生成修复候选。",
            )
        if self._samples_fingerprint_from_summaries(scoped_draft_samples, draft_content_pages_now) != bound_samples_fingerprint:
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
        chain_mode, entry_book_url = self._repair_chain_context(session, row)
        if retest_report and retest_report.chainRegression:
            chain_mode = retest_report.chainRegression.chainMode
            if entry_book_url is None:
                entry_book_url = retest_report.chainRegression.entryBookUrl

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
                    chain_mode=chain_mode,
                )

        return RepairRunResponse(
            repairId=row.id,
            projectId=row.project_id,
            sourceId=row.source_id,
            task=row.task,  # type: ignore[arg-type]
            triggerKind=row.trigger_kind,  # type: ignore[arg-type]
            chainMode=chain_mode,
            entryBookUrl=entry_book_url,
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
        chain_mode: ChainMode
        entry_book_url: str | None
        source_test_run_id: str | None
        source_review_id: str | None
        review_summary: str
        review_findings: list[ReviewFinding]
        affected_stages: list[StageName]
        failure_diagnostics: list[Diagnostic]
        bound_sample_refs: dict[str, StageSnapshotSummary]
        bound_content_page_refs: list[StageSnapshotSummary]
        bound_samples_fingerprint: str
        bound_page_samples: dict[StageName, PageSample]
        bound_content_page_samples: list[PageSample]
        rule_fields: dict[str, Any]
        sample_snippets: list[RepairSampleSnippetPreview]
        target_adapters: list[TargetAdapterRef]
        allowed_patch_paths: list[str]
        keyword: str
        assertions: ChainAssertions | None
        safe_user_note: str | None
        provider: AiProvider | None
        provider_kind: ProviderKind | None
        model_name: str | None
        has_credential: bool
        credential_mode: CredentialStoreMode
        credential_version: str
        config_issue_code: str | None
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
        chain_mode: ChainMode,
        entry_book_url: str | None,
        source_test_run_id: str | None,
        source_review_id: str | None,
        base_version_id: str | None,
        base_spec_sha256: str,
        bound_samples_fingerprint: str,
        keyword: str,
        assertions: ChainAssertions | None,
        max_snippet_chars: int,
        provider_id: str | None,
        provider_kind: str | None,
        provider_endpoint: str | None,
        model_name: str | None,
        request_payload: dict[str, Any],
        credential_mode: str | None = None,
        credential_version: str | None = None,
    ) -> str:
        payload = {
            "projectId": project_id,
            "projectRevision": project_revision,
            "task": task,
            "triggerKind": trigger_kind,
            "chainMode": chain_mode,
            "entryBookUrl": entry_book_url or "",
            "sourceTestRunId": source_test_run_id or "",
            "sourceReviewId": source_review_id or "",
            "baseVersionId": base_version_id or "",
            "baseSpecSha256": base_spec_sha256,
            "boundSamplesFingerprint": bound_samples_fingerprint,
            "keyword": keyword,
            "assertions": assertions.model_dump(mode="json") if assertions else None,
            "maxSnippetChars": max_snippet_chars,
            "providerId": provider_id or "",
            "providerKind": provider_kind or "",
            "providerEndpoint": provider_endpoint or "",
            "model": model_name or "",
            "requestPayload": request_payload,
            "credentialMode": credential_mode or "",
            "credentialVersion": credential_version or "",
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
        chain_mode: ChainMode = "full_chain"
        entry_book_url: str | None = None
        affected_stages: list[StageName] = []
        failure_diagnostics: list[Diagnostic] = []
        keyword: str
        effective_assertions: ChainAssertions | None
        bound_content_page_refs: list[StageSnapshotSummary] = []
        bound_content_page_samples: list[PageSample] = []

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
                        "Run a chain test before initiating review or repair.",
                        field_path="testRunId",
                    )

            if run.ok:
                raise EngineAppError(
                    422,
                    "SOURCE_TEST_NOT_FAILED",
                    "Review or repair can only be initiated from a failed test run.",
                    field_path="testRunId",
                )

            entry_row = session.get(TestRunEntry, run.id)
            chain_mode = (
                entry_row.chain_mode  # type: ignore[assignment]
                if entry_row is not None and entry_row.chain_mode in ("full_chain", "book_url")
                else "full_chain"
            )
            entry_book_url = entry_row.entry_book_url if entry_row is not None else None
            required_stages: tuple[StageName, ...] = BOOK_URL_STAGES if chain_mode == "book_url" else STAGES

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
                {
                    k: StageSnapshotSummary.model_validate(v)
                    for k, v in json.loads(run.sample_refs_json).items()
                    if k in required_stages
                }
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
                all_ver_refs, all_ver_samples = self._load_version_stage_samples(
                    session, rs, required_stages=required_stages
                )
                bound_sample_refs = {k: v for k, v in all_ver_refs.items() if k in required_stages}
                bound_page_samples = {k: v for k, v in all_ver_samples.items() if k in required_stages}
                bound_content_page_refs, bound_content_page_samples = self._load_version_content_pages(session, rs)
                bound_toc_page_refs, _ = self._load_version_toc_pages(session, rs)
                if canonical_spec_sha256(base_spec) != run.spec_sha256 or (
                    self._samples_fingerprint_from_summaries(
                        bound_sample_refs, bound_content_page_refs, bound_toc_page_refs
                    )
                    != run.samples_fingerprint
                ) or (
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
                scoped_draft_samples = {k: v for k, v in draft_samples.items() if k in required_stages}
                bound_content_page_refs = self._load_draft_content_pages(session, source)
                bound_toc_page_refs = self._load_draft_toc_pages(session, source)
                current_samples_fp = self._samples_fingerprint_from_summaries(
                    scoped_draft_samples, bound_content_page_refs, bound_toc_page_refs
                )
                if run.spec_sha256 != current_spec_sha or run.samples_fingerprint != current_samples_fp:
                    raise EngineAppError(
                        409,
                        "TEST_RUN_STALE",
                        "Draft rules or bound samples changed after this test run. Re-run tests before repair.",
                        field_path="testRunId",
                    )
                if run_sample_refs and {
                    k: (v.snapshotId, v.sha256) for k, v in scoped_draft_samples.items()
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
                bound_sample_refs = scoped_draft_samples
                bound_page_samples = self._load_bound_page_samples(session, bound_sample_refs, strict=True)
                bound_content_page_samples = self._load_content_page_samples(
                    session, bound_content_page_refs, strict=True
                )

            if chain_mode == "book_url" and not entry_book_url:
                if "detail" in bound_sample_refs:
                    entry_book_url = bound_sample_refs["detail"].pageUrl
                elif website.entry_book_url:
                    entry_book_url = website.entry_book_url

            top_diags = [Diagnostic.model_validate(d) for d in json.loads(run.diagnostics_json or "[]")]
            res_rows = session.execute(select(TestResult).where(TestResult.test_run_id == run.id)).scalars().all()
            res_by_stage = {r.stage: r for r in res_rows}
            seen_diags: set[tuple[str, str, str]] = set()
            for st in required_stages:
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
                for st in required_stages:
                    if (d.fieldPath == st or d.fieldPath.startswith(f"{st}.")) and st not in affected_stages:
                        affected_stages.append(st)
            if not affected_stages:
                affected_stages = ["detail"] if chain_mode == "book_url" else ["search"]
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
                bound_sample_refs, bound_page_samples = self._load_version_stage_samples(
                    session, rs, required_stages=(req.stage,)
                )
                bound_content_page_refs, bound_content_page_samples = self._load_version_content_pages(session, rs)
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
                    snap_aliases = self._load_alias_map(session, [snap.id])
                    snap_ev = self._load_request_evidence_map(session, [snap.id])
                    bound_sample_refs[req.stage] = _snapshot_summary(
                        snap, requested_url=snap_aliases.get(snap.id), evidence=snap_ev.get(snap.id)
                    )
                if req.stage not in bound_sample_refs:
                    raise EngineAppError(
                        422,
                        "MISSING_STAGE_SAMPLE",
                        f"Stage '{req.stage}' has no bound HTML snapshot.",
                        field_path=f"samples.{req.stage}",
                    )
                bound_page_samples = self._load_bound_page_samples(session, bound_sample_refs, strict=True)
                bound_content_page_refs = self._load_draft_content_pages(session, source)
                bound_content_page_samples = self._load_content_page_samples(
                    session, bound_content_page_refs, strict=True
                )

            if "search" not in bound_sample_refs and all(st in bound_sample_refs for st in BOOK_URL_STAGES):
                chain_mode = "book_url"
                entry_book_url = website.entry_book_url or bound_sample_refs["detail"].pageUrl
                bound_sample_refs = {k: v for k, v in bound_sample_refs.items() if k in BOOK_URL_STAGES}
                bound_page_samples = {k: v for k, v in bound_page_samples.items() if k in BOOK_URL_STAGES}
                keyword = ""

            val = validate_source(base_spec)
            if not val.valid or val.spec is None:
                first = val.diagnostics[0] if val.diagnostics else None
                raise EngineAppError(
                    422,
                    first.code if first else "INVALID_SOURCE_SPEC",
                    first.message if first else "Base SourceSpec failed validation.",
                    field_path=first.fieldPath if first else "spec",
                )
            toc_sample = bound_page_samples.get("toc")
            stop_urls = (
                extract_toc_stop_urls(val.spec, toc_sample, current_content_url=bound_page_samples["content"].pageUrl)
                if req.stage == "content" and toc_sample is not None and "content" in bound_page_samples
                else set()
            )
            debug_res = preview_stage_with_hits(
                val.spec,
                req.stage,
                bound_page_samples[req.stage],
                continuation_samples=bound_content_page_samples if req.stage == "content" else None,
                stop_urls=stop_urls if req.stage == "content" else None,
            )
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

        self._prime_provider_secrets_for_redaction(session)
        binding = session.get(ModelBinding, req.task)
        provider: AiProvider | None = session.get(AiProvider, binding.provider_id) if binding is not None else None
        model_name: str | None = binding.model if binding is not None else None
        provider_kind = self._normalize_provider_kind(provider.kind) if provider is not None else None
        has_cred, _cred_status, cred_mode, cred_issue_code = (
            self._provider_credential_status(
                provider.credential_ref,
                expected_endpoint=provider.endpoint,
                expected_kind=provider_kind,
            )
            if provider is not None
            else (False, "missing", "unavailable", None)
        )
        cred_version = (
            self._current_credential_version(provider.credential_ref, mode=cred_mode)
            if (provider is not None and has_cred)
            else ""
        )
        config_issue_code: str | None = None
        if provider is not None and not has_cred:
            config_issue_code = cred_issue_code or "AI_CREDENTIAL_MISSING"
        elif provider is None or not provider.enabled or not model_name:
            config_issue_code = "AI_PROVIDER_NOT_CONFIGURED"
        configured = bool(provider and provider.enabled and model_name and has_cred)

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
        bound_fp = self._samples_fingerprint_from_summaries(bound_sample_refs, bound_content_page_refs)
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
            chain_mode=chain_mode,
            entry_book_url=entry_book_url,
            source_test_run_id=source_test_run_id,
            source_review_id=source_review_id,
            base_version_id=base_version_id,
            base_spec_sha256=base_spec_sha,
            bound_samples_fingerprint=bound_fp,
            keyword=keyword,
            assertions=effective_assertions,
            max_snippet_chars=req.maxSnippetChars,
            provider_id=provider.id if provider else None,
            provider_kind=provider_kind,
            provider_endpoint=provider.endpoint if provider else None,
            model_name=model_name,
            request_payload=request_payload,
            credential_mode=cred_mode,
            credential_version=cred_version,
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
                chain_mode=chain_mode,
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
            chain_mode=chain_mode,
            entry_book_url=entry_book_url,
            source_test_run_id=source_test_run_id,
            source_review_id=source_review_id,
            review_summary=review_summary,
            review_findings=review_findings_models,
            affected_stages=affected_stages,
            failure_diagnostics=redacted_diagnostics,
            bound_sample_refs=bound_sample_refs,
            bound_content_page_refs=bound_content_page_refs,
            bound_samples_fingerprint=bound_fp,
            bound_page_samples=bound_page_samples,
            bound_content_page_samples=bound_content_page_samples,
            rule_fields=rule_fields,
            sample_snippets=sample_snippets,
            target_adapters=target_adapters,
            allowed_patch_paths=allowed_patch_paths,
            keyword=keyword,
            assertions=effective_assertions,
            safe_user_note=safe_user_note,
            provider=provider,
            provider_kind=provider_kind,
            model_name=model_name,
            has_credential=has_cred,
            credential_mode=cred_mode,
            credential_version=cred_version,
            config_issue_code=config_issue_code,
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
            provider_kind = ctx.provider_kind
            provider_endpoint = ctx.provider.endpoint if ctx.provider else None
            model_name = ctx.model_name
            has_credential = ctx.has_credential
            config_issue_code = ctx.config_issue_code
            preview_digest = ctx.preview_digest
            chain_mode = ctx.chain_mode
            entry_book_url = ctx.entry_book_url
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
            chainMode=chain_mode,
            entryBookUrl=entry_book_url,
            sourceTestRunId=source_test_run_id,
            sourceReviewId=source_review_id,
            baseVersionId=base_version_id,
            baseVersionNumber=base_version_number,
            baseSpecSha256=base_spec_sha256,
            providerId=provider_id,
            providerKind=provider_kind,
            providerEndpoint=provider_endpoint,
            model=model_name,
            hasCredential=has_credential,
            configIssueCode=config_issue_code,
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
        chain_mode: ChainMode
        entry_book_url: str | None
        source_test_run_id: str | None
        source_review_id: str | None
        affected_stages: list[StageName]
        base_revision: int
        base_version_id: str | None
        base_spec: dict[str, Any]
        base_spec_sha256: str
        bound_samples_fingerprint: str
        bound_sample_refs: dict[str, StageSnapshotSummary]
        bound_content_page_refs: list[StageSnapshotSummary]
        bound_page_samples: dict[StageName, PageSample]
        bound_content_page_samples: list[PageSample]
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
        credential_mode: CredentialStoreMode = "windows_credential_manager"
        credential_version: str = ""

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
            if ctx.provider is not None and ctx.model_name and not ctx.has_credential:
                if ctx.config_issue_code in ("CREDENTIAL_STORE_UNAVAILABLE", "CREDENTIAL_STATE_CORRUPTED"):
                    raise EngineAppError(
                        503,
                        ctx.config_issue_code,
                        self._credential_issue_message(ctx.provider.id, ctx.provider.credential_ref, ctx.config_issue_code),
                        field_path="apiKey",
                    )
                err_code = ctx.config_issue_code or "AI_CREDENTIAL_MISSING"
                if ctx.provider.enabled or err_code in (
                    "AI_CREDENTIAL_PENDING_CLEANUP",
                    "AI_CREDENTIAL_INCONSISTENT",
                    "AI_CREDENTIAL_CONFIG_MISMATCH",
                ):
                    raise EngineAppError(
                        422,
                        err_code,
                        self._credential_issue_message(ctx.provider.id, ctx.provider.credential_ref, err_code),
                        field_path="apiKey",
                    )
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
                "chainMode": ctx.chain_mode,
                "entryBookUrl": ctx.entry_book_url,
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
                "contentPageRefs": [{"snapshotId": s.snapshotId} for s in ctx.bound_content_page_refs],
                "failureDiagnosticsCount": len(ctx.failure_diagnostics),
                "targetAdapters": [a.model_dump(mode="json") for a in ctx.target_adapters],
                "requestPayload": ctx.request_payload,
            }

            return WorkbenchService.PreparedRepairExecution(
                project_id=ctx.project.id,
                source_id=ctx.source.id,
                task=req.task,
                trigger_kind=req.triggerKind,
                chain_mode=ctx.chain_mode,
                entry_book_url=ctx.entry_book_url,
                source_test_run_id=ctx.source_test_run_id,
                source_review_id=ctx.source_review_id,
                affected_stages=ctx.affected_stages,
                base_revision=ctx.project.revision,
                base_version_id=ctx.base_version_id,
                base_spec=ctx.base_spec,
                base_spec_sha256=ctx.base_spec_sha256,
                bound_samples_fingerprint=ctx.bound_samples_fingerprint,
                bound_sample_refs=ctx.bound_sample_refs,
                bound_content_page_refs=ctx.bound_content_page_refs,
                bound_page_samples=ctx.bound_page_samples,
                bound_content_page_samples=ctx.bound_content_page_samples,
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
                credential_mode=ctx.credential_mode,
                credential_version=ctx.credential_version,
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
            toc_sample = prepared.bound_page_samples.get("toc")
            stop_urls = (
                extract_toc_stop_urls(spec, toc_sample, current_content_url=sample_obj.pageUrl)
                if st == "content" and toc_sample is not None
                else set()
            )
            debug_res = preview_stage_with_hits(
                spec,
                st,
                sample_obj,
                continuation_samples=prepared.bound_content_page_samples if st == "content" else None,
                stop_urls=stop_urls if st == "content" else None,
            )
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
        if prepared.chain_mode == "book_url" and all(st in prepared.bound_page_samples for st in BOOK_URL_STAGES):
            started = time.monotonic()
            resolved_book_url = prepared.entry_book_url or prepared.bound_sample_refs["detail"].pageUrl
            chain_res = test_book_chain_by_stage(
                spec,
                prepared.bound_page_samples,
                book_url=resolved_book_url,
                assertions=prepared.assertions,
                content_continuation_samples=prepared.bound_content_page_samples,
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
                if st_name == "content":
                    self._attach_pagination_snapshot_ids(
                        st_res.pagination, expected_snap, prepared.bound_content_page_refs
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
                    pagination=st_res.pagination,
                    durationMs=st_res.durationMs,
                )
            chain_dto = RepairChainRetestDto(
                ok=chain_res.ok,
                chainMode="book_url",
                entryBookUrl=chain_res.entryBookUrl,
                verifiedStages=chain_res.verifiedStages,
                unverifiedStages=chain_res.unverifiedStages,
                stageStatuses=chain_res.stageStatuses,
                keyword="",
                assertions=prepared.assertions,
                renderedSearchUrl=chain_res.renderedSearchUrl,
                stageSnapshotIds={k: v.snapshotId for k, v in prepared.bound_sample_refs.items()},
                sampleRefs=prepared.bound_sample_refs,
                contentPageRefs=prepared.bound_content_page_refs,
                contentVerificationScope=chain_res.contentVerificationScope,
                diagnostics=chain_res.diagnostics,
                stages=stages_dto,
                durationMs=elapsed_ms,
            )
            chain_ok = chain_res.ok
        elif all(st in prepared.bound_page_samples for st in STAGES):
            started = time.monotonic()
            chain_res = test_chain_by_stage(
                spec,
                prepared.bound_page_samples,
                keyword=prepared.keyword,
                assertions=prepared.assertions,
                content_continuation_samples=prepared.bound_content_page_samples,
            )
            elapsed_ms = int((time.monotonic() - started) * 1000)
            stages_dto = {}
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
                if st_name == "content":
                    self._attach_pagination_snapshot_ids(
                        st_res.pagination, expected_snap, prepared.bound_content_page_refs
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
                    pagination=st_res.pagination,
                    durationMs=st_res.durationMs,
                )
            chain_dto = RepairChainRetestDto(
                ok=chain_res.ok,
                chainMode="full_chain",
                entryBookUrl=None,
                verifiedStages=chain_res.verifiedStages,
                unverifiedStages=chain_res.unverifiedStages,
                stageStatuses=chain_res.stageStatuses,
                keyword=prepared.keyword,
                assertions=prepared.assertions,
                renderedSearchUrl=chain_res.renderedSearchUrl,
                renderedSearchRequest=chain_res.renderedSearchRequest,
                stageSnapshotIds={k: v.snapshotId for k, v in prepared.bound_sample_refs.items()},
                sampleRefs=prepared.bound_sample_refs,
                contentPageRefs=prepared.bound_content_page_refs,
                contentVerificationScope=chain_res.contentVerificationScope,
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
                                c_samples: list[PageSample] = []
                                if "content" in prepared.bound_page_samples:
                                    c_samples.append(prepared.bound_page_samples["content"])
                                c_samples.extend(prepared.bound_content_page_samples)
                                adapter_checks.append(
                                    _call_adapter_check(
                                        adapter,
                                        val.spec,
                                        tv,
                                        content_samples=c_samples or None,
                                        toc_sample=prepared.bound_page_samples.get("toc"),
                                        search_sample=prepared.bound_page_samples.get("search"),
                                    )
                                )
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
        self.verify_prepared_ai_execution_binding(prepared)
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
            chain_mode, _ = self._repair_chain_context(session, repair)
            required_stages: tuple[StageName, ...] = BOOK_URL_STAGES if chain_mode == "book_url" else STAGES
            effective_bound_refs = dict(bound_refs)

            if repair.base_version_id is None:
                draft_spec_now, draft_samples_now = self._load_draft_spec_and_samples(session, project, website, source)
                scoped_draft_now = {k: v for k, v in draft_samples_now.items() if k in required_stages}
                draft_cp_now = self._load_draft_content_pages(session, source)
                draft_tp_now = self._load_draft_toc_pages(session, source)
                if canonical_spec_sha256(draft_spec_now) != repair.base_spec_sha256:
                    session.rollback()
                    raise EngineAppError(
                        409,
                        "REPAIR_STALE_BASE_REVISION",
                        "Draft rules changed after repair candidate was generated.",
                        field_path="baseSpecSha256",
                    )
                if (
                    self._samples_fingerprint_from_summaries(scoped_draft_now, draft_cp_now, draft_tp_now)
                    != repair.bound_samples_fingerprint
                ):
                    session.rollback()
                    raise EngineAppError(
                        409,
                        "REPAIR_SAMPLES_STALE",
                        "Bound draft stage samples changed after repair candidate was generated.",
                        field_path="samples",
                    )
                if chain_mode == "book_url":
                    if "search" in draft_samples_now:
                        effective_bound_refs["search"] = draft_samples_now["search"]
                    else:
                        effective_bound_refs.pop("search", None)
                bound_cp_refs = draft_cp_now
                bound_tp_refs = draft_tp_now
            else:
                ver_links = session.execute(
                    select(RuleSetSample).where(RuleSetSample.rule_set_id == repair.base_version_id)
                ).scalars().all()
                ver_map_all = {row.stage: row.snapshot_id for row in ver_links}
                ver_map = {k: v for k, v in ver_map_all.items() if k in required_stages}
                if {k: v.snapshotId for k, v in bound_refs.items() if k in required_stages} != ver_map:
                    session.rollback()
                    raise EngineAppError(
                        409,
                        "REPAIR_SAMPLES_STALE",
                        "Base version sample bindings do not match repair candidate.",
                        field_path="samples",
                    )
                draft_spec_now, draft_samples_now = self._load_draft_spec_and_samples(session, project, website, source)
                scoped_draft_now = {k: v for k, v in draft_samples_now.items() if k in required_stages}
                draft_cp_now = self._load_draft_content_pages(session, source)
                draft_tp_now = self._load_draft_toc_pages(session, source)
                if (
                    canonical_spec_sha256(draft_spec_now) != repair.base_spec_sha256
                    or self._samples_fingerprint_from_summaries(scoped_draft_now, draft_cp_now, draft_tp_now)
                    != repair.bound_samples_fingerprint
                ):
                    session.rollback()
                    raise EngineAppError(
                        409,
                        "REPAIR_DRAFT_DIVERGED_FROM_VERSION",
                        "Current draft rules or samples have diverged from the base rule version; applying would overwrite uncommitted draft edits.",
                        field_path="baseVersionId",
                    )
                if chain_mode == "book_url":
                    if "search" in draft_samples_now:
                        effective_bound_refs["search"] = draft_samples_now["search"]
                    else:
                        effective_bound_refs.pop("search", None)
                cp_rows = session.execute(
                    select(RuleSetContentPage, PageSnapshot)
                    .join(PageSnapshot, RuleSetContentPage.snapshot_id == PageSnapshot.id)
                    .where(RuleSetContentPage.rule_set_id == repair.base_version_id)
                    .order_by(RuleSetContentPage.page_index.asc())
                ).all()
                cp_ids = [snap.id for _row, snap in cp_rows]
                cp_aliases = self._load_alias_map(session, cp_ids)
                cp_ev = self._load_request_evidence_map(session, cp_ids)
                bound_cp_refs = [
                    _snapshot_summary(snap, requested_url=cp_aliases.get(snap.id), evidence=cp_ev.get(snap.id))
                    for _row, snap in cp_rows
                ]
                tp_rows = session.execute(
                    select(RuleSetTocPage, PageSnapshot)
                    .join(PageSnapshot, RuleSetTocPage.snapshot_id == PageSnapshot.id)
                    .where(RuleSetTocPage.rule_set_id == repair.base_version_id)
                    .order_by(RuleSetTocPage.page_index.asc())
                ).all()
                tp_ids = [snap.id for _row, snap in tp_rows]
                tp_aliases = self._load_alias_map(session, tp_ids)
                tp_ev = self._load_request_evidence_map(session, tp_ids)
                bound_tp_refs = [
                    _snapshot_summary(snap, requested_url=tp_aliases.get(snap.id), evidence=tp_ev.get(snap.id))
                    for _row, snap in tp_rows
                ]

            for st, snap_sum in effective_bound_refs.items():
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

            for st, snap_sum in effective_bound_refs.items():
                session.add(RuleSetSample(rule_set_id=rs_id, stage=st, snapshot_id=snap_sum.snapshotId))
            for idx, cp_sum in enumerate(bound_cp_refs, start=2):
                session.add(RuleSetContentPage(rule_set_id=rs_id, page_index=idx, snapshot_id=cp_sum.snapshotId))
            for idx, tp_sum in enumerate(bound_tp_refs, start=2):
                session.add(RuleSetTocPage(rule_set_id=rs_id, page_index=idx, snapshot_id=tp_sum.snapshotId))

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
                    draft_samples_json=json.dumps({st: s.snapshotId for st, s in effective_bound_refs.items()}, ensure_ascii=False),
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
            self._set_draft_content_page_ids(session, source.id, [s.snapshotId for s in bound_cp_refs], now)
            self._set_draft_toc_page_ids(session, source.id, [s.snapshotId for s in bound_tp_refs], now)

            session.commit()
            session.expire_all()
            applied_rs = session.get(RuleSet, rs_id)
            applied_repair = session.get(RepairRun, repair.id)
            applied_prov = session.get(RuleSetProvenance, rs_id)
            assert applied_rs is not None and applied_repair is not None
            applied_version_dto = self._build_version_summary(
                applied_rs,
                sample_refs=effective_bound_refs,
                content_page_refs=bound_cp_refs,
                toc_page_refs=bound_tp_refs,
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
            stage_ids = [snap.id for _link, snap in sample_links]
            stage_aliases = self._load_alias_map(session, stage_ids)
            stage_ev = self._load_request_evidence_map(session, stage_ids)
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
                restored_refs[link.stage] = _snapshot_summary(
                    snap, requested_url=stage_aliases.get(snap.id), evidence=stage_ev.get(snap.id)
                )

            cp_links = session.execute(
                select(RuleSetContentPage, PageSnapshot)
                .join(PageSnapshot, RuleSetContentPage.snapshot_id == PageSnapshot.id)
                .where(RuleSetContentPage.rule_set_id == target_rs.id)
                .order_by(RuleSetContentPage.page_index.asc())
            ).all()
            cp_ids = [snap.id for _cp_link, snap in cp_links]
            aliases = self._load_alias_map(session, cp_ids)
            cp_ev = self._load_request_evidence_map(session, cp_ids)
            restored_cp_refs: list[StageSnapshotSummary] = []
            for cp_link, snap in cp_links:
                try:
                    read_snapshot_verified(self._snapshots_dir, snap.rel_path, snap.sha256)
                except (FileNotFoundError, ValueError) as exc:
                    raise EngineAppError(
                        422,
                        "VERSION_SNAPSHOT_UNAVAILABLE",
                        f"Historical continuation snapshot '{snap.id}' for page {cp_link.page_index} is unavailable: {exc}",
                        field_path=f"ruleSet.contentPages.{cp_link.page_index}",
                    ) from exc
                restored_cp_refs.append(
                    _snapshot_summary(snap, requested_url=aliases.get(snap.id), evidence=cp_ev.get(snap.id))
                )

            tp_links = session.execute(
                select(RuleSetTocPage, PageSnapshot)
                .join(PageSnapshot, RuleSetTocPage.snapshot_id == PageSnapshot.id)
                .where(RuleSetTocPage.rule_set_id == target_rs.id)
                .order_by(RuleSetTocPage.page_index.asc())
            ).all()
            tp_ids = [snap.id for _tp_link, snap in tp_links]
            tp_aliases = self._load_alias_map(session, tp_ids)
            tp_ev = self._load_request_evidence_map(session, tp_ids)
            restored_tp_refs: list[StageSnapshotSummary] = []
            for tp_link, snap in tp_links:
                try:
                    read_snapshot_verified(self._snapshots_dir, snap.rel_path, snap.sha256)
                except (FileNotFoundError, ValueError) as exc:
                    raise EngineAppError(
                        422,
                        "VERSION_SNAPSHOT_UNAVAILABLE",
                        f"Historical TOC continuation snapshot '{snap.id}' for page {tp_link.page_index} is unavailable: {exc}",
                        field_path=f"ruleSet.tocPages.{tp_link.page_index}",
                    ) from exc
                restored_tp_refs.append(
                    _snapshot_summary(snap, requested_url=tp_aliases.get(snap.id), evidence=tp_ev.get(snap.id))
                )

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
            for idx, cp_sum in enumerate(restored_cp_refs, start=2):
                session.add(RuleSetContentPage(rule_set_id=new_rs_id, page_index=idx, snapshot_id=cp_sum.snapshotId))
            for idx, tp_sum in enumerate(restored_tp_refs, start=2):
                session.add(RuleSetTocPage(rule_set_id=new_rs_id, page_index=idx, snapshot_id=tp_sum.snapshotId))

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
            self._set_draft_content_page_ids(session, source_id, [s.snapshotId for s in restored_cp_refs], now)
            self._set_draft_toc_page_ids(session, source_id, [s.snapshotId for s in restored_tp_refs], now)

            session.commit()
            session.expire_all()
            created_rs = session.get(RuleSet, new_rs_id)
            created_prov = session.get(RuleSetProvenance, new_rs_id)
            assert created_rs is not None
            created_version_dto = self._build_version_summary(
                created_rs,
                sample_refs=restored_refs,
                content_page_refs=restored_cp_refs,
                toc_page_refs=restored_tp_refs,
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
        search_obj = source_obj.get("search", {}) if isinstance(source_obj.get("search"), dict) else {}
        items = [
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
                valueSummary=str(search_obj.get("urlTemplate", "")),
            ),
            PublicFieldItem(
                fieldPath="source.search.method",
                label="检索请求方法",
                valueSummary=str(search_obj.get("method", "GET")),
            ),
            PublicFieldItem(
                fieldPath="source.search.charset",
                label="检索请求编码",
                valueSummary=str(search_obj.get("charset", "utf-8")),
            ),
        ]
        if search_obj.get("allowedOrigin"):
            items.append(
                PublicFieldItem(
                    fieldPath="source.search.allowedOrigin",
                    label="显式跨域搜索来源",
                    valueSummary=str(search_obj["allowedOrigin"]),
                )
            )
        raw_form_fields = search_obj.get("formFields")
        if isinstance(raw_form_fields, list) and raw_form_fields:
            # Never echo form field values in public preview summaries (names & count only).
            field_names = [
                str(item.get("name", "")).strip()
                for item in raw_form_fields
                if isinstance(item, dict) and str(item.get("name", "")).strip()
            ]
            items.append(
                PublicFieldItem(
                    fieldPath="source.search.formFields",
                    label="POST 搜索表单字段（仅字段名）",
                    valueSummary=f"{len(raw_form_fields)} 个字段: [{', '.join(field_names)}]",
                )
            )
        if search_obj.get("responseCharset"):
            items.append(
                PublicFieldItem(
                    fieldPath="source.search.responseCharset",
                    label="搜索响应解码",
                    valueSummary=str(search_obj["responseCharset"]),
                )
            )
        if source_obj.get("responseCharset"):
            items.append(
                PublicFieldItem(
                    fieldPath="source.responseCharset",
                    label="站点默认响应解码",
                    valueSummary=str(source_obj["responseCharset"]),
                )
            )
        return items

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

            # 0. Always block credential form fields before adapter/test checks (zero value echo).
            diagnostics.extend(scan_credential_form_fields(canonical_spec))

            # 1. Verify all 4 bound snapshots on RuleSetSample and disk integrity
            sample_rows = session.execute(
                select(RuleSetSample).where(RuleSetSample.rule_set_id == rs.id)
            ).scalars().all()
            by_stage = {row.stage: row.snapshot_id for row in sample_rows}
            stage_ids = list(by_stage.values())
            stage_aliases = self._load_alias_map(session, stage_ids)
            stage_ev = self._load_request_evidence_map(session, stage_ids)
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
                bound_summaries[stage] = _snapshot_summary(
                    snap, requested_url=stage_aliases.get(snap.id), evidence=stage_ev.get(snap.id)
                )

            cp_rows = session.execute(
                select(RuleSetContentPage, PageSnapshot)
                .join(PageSnapshot, RuleSetContentPage.snapshot_id == PageSnapshot.id)
                .where(RuleSetContentPage.rule_set_id == rs.id)
                .order_by(RuleSetContentPage.page_index.asc())
            ).all()
            cp_ids = [snap.id for _row, snap in cp_rows]
            cp_aliases = self._load_alias_map(session, cp_ids)
            cp_ev = self._load_request_evidence_map(session, cp_ids)
            bound_content_pages: list[StageSnapshotSummary] = []
            for cp_row, snap in cp_rows:
                try:
                    read_snapshot_verified(self._snapshots_dir, snap.rel_path, snap.sha256)
                except (FileNotFoundError, ValueError) as exc:
                    diagnostics.append(
                        Diagnostic(
                            severity="error",
                            category="runtime",
                            code="SUBMISSION_SNAPSHOT_DIGEST_MISMATCH",
                            message=f"Bound continuation snapshot for page {cp_row.page_index} failed integrity check: {exc}",
                            fieldPath=f"version.contentPages.{cp_row.page_index}",
                        )
                    )
                    continue
                bound_content_pages.append(
                    _snapshot_summary(snap, requested_url=cp_aliases.get(snap.id), evidence=cp_ev.get(snap.id))
                )

            # 2. Verify a 4-stage full_chain TestRun bound specifically to rs.id
            all_runs = session.execute(
                select(TestRun).where(TestRun.source_id == source_id).order_by(TestRun.created_at.desc())
            ).scalars().all()
            entry_modes: dict[str, str] = {}
            if all_runs:
                entry_rows = session.execute(
                    select(TestRunEntry).where(TestRunEntry.test_run_id.in_([r.id for r in all_runs]))
                ).scalars().all()
                entry_modes = {er.test_run_id: er.chain_mode for er in entry_rows}
            full_chain_all_runs = [r for r in all_runs if entry_modes.get(r.id, "full_chain") == "full_chain"]
            version_runs = [r for r in full_chain_all_runs if r.rule_set_id == rs.id]
            matched_run: TestRun | None = None
            matched_results: dict[str, TestResult] = {}

            if not version_runs:
                if full_chain_all_runs:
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
                            message=f"Formal version v{rs.version} has no 4-stage chain test run (book-URL 3-stage tests do not satisfy community submission).",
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
                    bound_fp = self._samples_fingerprint_from_summaries(bound_summaries, bound_content_pages)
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
                if spec_validation.spec.content.pagination is not None:
                    pg_row = session.get(TestRunPagination, candidate_run.id)
                    if pg_row is None or pg_row.content_verification_scope != "FULL_CHAPTER_VERIFIED":
                        actual_scope = pg_row.content_verification_scope if pg_row else "FIRST_PAGE_SAMPLE"
                        diagnostics.append(
                            Diagnostic(
                                severity="error",
                                category="semantic",
                                code="SUBMISSION_PAGINATION_UNVERIFIED",
                                message=(
                                    f"Content pagination rule requires FULL_CHAPTER_VERIFIED chain test evidence "
                                    f"(got '{actual_scope}')."
                                ),
                                fieldPath="content.pagination",
                            )
                        )

            if spec_validation.spec.search.method == "POST" and "search" in bound_summaries:
                search_sum_check = bound_summaries["search"]
                if search_sum_check.requestMethod != "POST" or not search_sum_check.requestBodySha256:
                    diagnostics.append(
                        Diagnostic(
                            severity="error",
                            category="semantic",
                            code="COMMUNITY_POST_REQUEST_EVIDENCE_REQUIRED",
                            message=(
                                "POST search community submissions require a search snapshot captured via live POST "
                                "request with bound requestMethod='POST' and requestBodySha256 evidence."
                            ),
                            fieldPath="search.formFields",
                        )
                    )

            sub_content_samples: list[PageSample] | None = None
            sub_toc_sample: PageSample | None = None
            sub_search_sample: PageSample | None = None
            if "search" in bound_summaries:
                loaded_search_sub = self._load_bound_page_samples(
                    session, {"search": bound_summaries["search"]}, strict=False
                )
                sub_search_sample = loaded_search_sub.get("search")
            if spec_validation.spec.content.pagination is not None and "content" in bound_summaries:
                to_load_sub = {k: bound_summaries[k] for k in ("toc", "content") if k in bound_summaries}
                loaded_sub = self._load_bound_page_samples(session, to_load_sub, strict=False)
                sub_toc_sample = loaded_sub.get("toc")
                c_list: list[PageSample] = []
                if "content" in loaded_sub:
                    c_list.append(loaded_sub["content"])
                c_list.extend(self._load_content_page_samples(session, bound_content_pages, strict=False))
                if c_list:
                    sub_content_samples = c_list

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

                check_res = _call_adapter_check(
                    adapter,
                    spec_validation.spec,
                    target.targetVersion,
                    content_samples=sub_content_samples,
                    toc_sample=sub_toc_sample,
                    search_sample=sub_search_sample,
                )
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

            test_evidence_obj: dict[str, Any] = {
                "evidenceType": "controlled-fixture" if req.originType == "controlled-fixture" else "local-verified",
                "verifiedAt": _iso(matched_run.created_at),
                "sourceVersionNumber": rs.version,
                "allStagesPassed": True,
                "stages": stages_evidence,
                "assertionTypes": assertion_types,
                "samplesFingerprint": matched_run.samples_fingerprint,
                "specSha256": spec_sha,
            }
            if spec_validation.spec.search.method == "POST":
                search_ev_sum = bound_summaries["search"]
                if search_ev_sum.requestMethod is not None:
                    test_evidence_obj["searchRequestMethod"] = search_ev_sum.requestMethod
                if search_ev_sum.requestBodySha256 is not None:
                    test_evidence_obj["searchRequestBodySha256"] = search_ev_sum.requestBodySha256
                if search_ev_sum.observedRedirects is not None:
                    test_evidence_obj["searchObservedRedirects"] = normalize_observed_redirects(
                        search_ev_sum.observedRedirects
                    )
            if spec_validation.spec.content.pagination is not None and sub_content_samples:
                pg_stops = (
                    extract_toc_stop_urls(
                        spec_validation.spec,
                        sub_toc_sample,
                        current_content_url=sub_content_samples[0].pageUrl,
                    )
                    if sub_toc_sample is not None
                    else set()
                )
                sub_pg_stage = test_stage(
                    spec_validation.spec,
                    "content",
                    sub_content_samples[0],
                    continuation_samples=sub_content_samples[1:],
                    stop_urls=pg_stops,
                )
                if sub_pg_stage.pagination is not None:
                    pages_ev: list[dict[str, Any]] = []
                    cont_refs_ev: list[dict[str, Any]] = []
                    for tr_pg in sub_pg_stage.pagination.pages:
                        item_ev: dict[str, Any] = {
                            "pageIndex": tr_pg.pageIndex,
                            "status": tr_pg.status,
                            "redirected": bool(
                                tr_pg.requestedUrl
                                and _normalize_url_for_compare(tr_pg.requestedUrl)
                                != _normalize_url_for_compare(tr_pg.pageUrl)
                            ),
                        }
                        sha_val = tr_pg.sha256 or (bound_summaries["content"].sha256 if tr_pg.pageIndex == 1 else None)
                        size_val = tr_pg.byteSize or (
                            bound_summaries["content"].byteSize if tr_pg.pageIndex == 1 else None
                        )
                        if sha_val is not None:
                            item_ev["sha256"] = sha_val
                        if size_val is not None:
                            item_ev["byteSize"] = int(size_val)
                        if tr_pg.stopReason is not None:
                            item_ev["stopReason"] = tr_pg.stopReason
                        pages_ev.append(item_ev)
                        if tr_pg.pageIndex >= 2 and tr_pg.status == "merged":
                            cont_refs_ev.append(item_ev)
                    test_evidence_obj["paginationEvidence"] = {
                        "verificationScope": sub_pg_stage.pagination.verificationScope,
                        "stopReason": sub_pg_stage.pagination.stopReason,
                        "pageCount": sub_pg_stage.pagination.pagesMerged,
                        "contentSampleSha256": bound_summaries["content"].sha256,
                        "continuationPageRefs": cont_refs_ev,
                        "pages": pages_ev,
                    }

            display_name = (req.displayName or spec_validation.spec.name).strip()
            has_pagination = spec_validation.spec.content.pagination is not None
            online_publish_support = "LOCAL_VERIFICATION_ONLY" if has_pagination else "SUPPORTED"
            online_publish_note = (
                "可本地验证，暂不支持线上发布：当前默认 GitHub PR / Pages 门禁不携带外部 HTML 复核样本，"
                "分页投稿包仅支持本机配合 --verification-samples 离线校验；单页投稿可正常提交线上审核与构建。"
                if has_pagination
                else None
            )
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
                "testEvidence": test_evidence_obj,
            }

            validated_manifest, validated_spec, pair_diags = validate_submission_pair(
                manifest_obj,
                canonical_spec,
                manifest_path=f"{target_dir}/manifest.json",
                source_path=f"{target_dir}/source.json",
                adapter_registry=self._adapter_registry,
                content_samples=sub_content_samples if spec_validation.spec.content.pagination is not None else None,
                toc_sample=sub_toc_sample if spec_validation.spec.content.pagination is not None else None,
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
                        onlinePublishSupport=online_publish_support,  # type: ignore[arg-type]
                        onlinePublishNote=online_publish_note,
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
                    onlinePublishSupport=online_publish_support,  # type: ignore[arg-type]
                    onlinePublishNote=online_publish_note,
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
            onlinePublishSupport=preview.onlinePublishSupport,
            onlinePublishNote=preview.onlinePublishNote,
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

    def preview_community_import(
        self,
        req: CommunityImportPreviewRequest,
        *,
        search_observed_redirects: list[dict[str, Any]] | None = None,
    ) -> CommunityImportPreviewResponse:
        canonical_spec = self._validate_community_import_payload(req)
        validated_spec = validate_source(canonical_spec).spec
        assert validated_spec is not None
        adapter_checks = [
            _call_adapter_check(
                adapter,
                validated_spec,
                adapter.capabilities().targetVersions[0],
                search_observed_redirects=search_observed_redirects,
            )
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
    ) -> tuple[CommunityImportPreviewRequest, list[dict[str, Any]] | None]:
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
        return (
            CommunityImportPreviewRequest(
                entryId=bundle.entryId,
                revision=bundle.revision,
                name=bundle.manifest.name,
                contributor=bundle.manifest.contributor,
                license=bundle.manifest.license,
                specSha256=bundle.integrity.specSha256,
                spec=bundle.source.model_dump(mode="json", exclude_none=True),
                changeSummary=bundle.manifest.changeSummary,
            ),
            bundle.manifest.testEvidence.searchObservedRedirects,
        )

    def preview_community_import_file(
        self,
        req: CommunityImportFilePreviewRequest,
    ) -> CommunityImportPreviewResponse:
        preview_req, search_redirects = self._parse_community_import_file_to_preview_req(req.bundleContent)
        return self.preview_community_import(preview_req, search_observed_redirects=search_redirects)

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
        preview_req, _search_redirects = self._parse_community_import_file_to_preview_req(req.bundleContent)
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

    # ---- Roadmap 3: Dedicated Website Browser Profile Lifecycle ----

    def _load_website_for_profile(self, website_id: str) -> tuple[str, str, str]:
        with self._session_factory() as session:
            website = session.get(Website, website_id)
            if website is None:
                raise EngineAppError(404, "WEBSITE_NOT_FOUND", f"Website '{website_id}' was not found.")
            return website.id, website.project_id, website.base_url

    async def get_website_profile_status(self, website_id: str) -> WebsiteProfileStatusResponse:
        wid, project_id, base_url = self._load_website_for_profile(website_id)
        profile_id = DedicatedProfileManager.profile_id_for_website(wid)
        raw = await self._interactive_browser.get_status_dict(wid, project_id, base_url, profile_id)
        return WebsiteProfileStatusResponse.model_validate(raw)

    async def launch_website_profile(
        self,
        website_id: str,
        req: LaunchWebsiteProfileRequest,
    ) -> LaunchWebsiteProfileResponse:
        wid, project_id, base_url = self._load_website_for_profile(website_id)
        profile_id = DedicatedProfileManager.profile_id_for_website(wid)
        target_url = req.url.strip() if req.url and req.url.strip() else base_url
        await self._interactive_browser.launch(profile_id, target_url, headless=req.headless)
        raw = await self._interactive_browser.get_status_dict(wid, project_id, base_url, profile_id)
        return LaunchWebsiteProfileResponse(
            launched=True,
            profile=WebsiteProfileStatusResponse.model_validate(raw),
        )

    async def close_website_profile(self, website_id: str) -> CloseWebsiteProfileResponse:
        wid, project_id, base_url = self._load_website_for_profile(website_id)
        profile_id = DedicatedProfileManager.profile_id_for_website(wid)
        closed, already_closed = await self._interactive_browser.close(profile_id, reason="api_closed")
        raw = await self._interactive_browser.get_status_dict(wid, project_id, base_url, profile_id)
        return CloseWebsiteProfileResponse(
            closed=closed,
            alreadyClosed=already_closed,
            profile=WebsiteProfileStatusResponse.model_validate(raw),
        )

    async def clear_website_profile(
        self,
        website_id: str,
        req: ClearWebsiteProfileRequest,
    ) -> ClearWebsiteProfileResponse:
        wid, project_id, base_url = self._load_website_for_profile(website_id)
        if not req.confirmClear:
            raise EngineAppError(
                422,
                "PROFILE_CLEAR_CONFIRMATION_REQUIRED",
                "Clearing a dedicated browser profile requires explicit user confirmation (confirmClear=true).",
                field_path="confirmClear",
                step="profile_clear_confirmation",
                category="profile_validation_error",
            )
        confirm_profile_id = DedicatedProfileManager.validate_profile_id(req.confirmProfileId.strip())
        expected_profile_id = DedicatedProfileManager.profile_id_for_website(wid)
        if req.confirmWebsiteId is not None and req.confirmWebsiteId.strip() != wid:
            raise EngineAppError(
                403,
                "PROFILE_SITE_MISMATCH",
                f"Confirmation websiteId '{req.confirmWebsiteId}' does not match target website '{wid}'.",
                field_path="confirmWebsiteId",
                step="profile_clear_site_check",
                category="profile_validation_error",
            )
        if confirm_profile_id != expected_profile_id:
            raise EngineAppError(
                403,
                "PROFILE_SITE_MISMATCH",
                f"Confirmation profileId '{confirm_profile_id}' does not belong to website '{wid}' (expected '{expected_profile_id}'). Cross-site profile clear is forbidden.",
                field_path="confirmProfileId",
                step="profile_clear_site_check",
                category="profile_validation_error",
            )
        existed = await self._interactive_browser.clear(expected_profile_id)
        raw = await self._interactive_browser.get_status_dict(wid, project_id, base_url, expected_profile_id)
        return ClearWebsiteProfileResponse(
            cleared=True,
            existed=existed,
            profile=WebsiteProfileStatusResponse.model_validate(raw),
        )

    def preview_legado_import(self, req: LegadoImportPreviewRequest) -> LegadoImportPreviewResponse:
        try:
            parsed = json.loads(req.rawJson)
        except json.JSONDecodeError as exc:
            raise EngineAppError(
                422,
                "INVALID_LEGADO_JSON",
                f"Failed to parse Legado JSON: {exc.msg}",
                field_path="rawJson",
            ) from exc

        try:
            result = import_legado_book_source(parsed, index=req.index)
        except Exception as exc:
            raise EngineAppError(
                422,
                "LEGADO_IMPORT_FAILED",
                f"Could not inspect Legado book source: {exc}",
                field_path="rawJson",
            ) from exc

        schema_valid = False
        val_diags: list[Diagnostic] = []
        if result.candidateSpec is not None:
            val = validate_source(result.candidateSpec)
            schema_valid = val.valid
            val_diags = list(val.diagnostics)

        return LegadoImportPreviewResponse(
            ok=result.ok,
            sourceName=result.sourceName,
            baseUrl=result.baseUrl,
            candidateSpec=result.candidateSpec,
            schemaValid=schema_valid,
            importedFields=result.importedFields,
            droppedFields=result.droppedFields,
            diagnostics=[d.model_dump(mode="json") for d in result.diagnostics],
            validationDiagnostics=val_diags,
        )

    def import_legado_source(self, req: LegadoImportCreateRequest) -> LegadoImportCreateResponse:
        preview = self.preview_legado_import(
            LegadoImportPreviewRequest(rawJson=req.rawJson, index=req.index)
        )
        if not preview.candidateSpec or not preview.baseUrl:
            err_msg = "Legado source cannot be converted into a declarative SourceSpec v1 draft."
            if preview.diagnostics:
                first = preview.diagnostics[0]
                err_msg = f"{first.get('code', 'LEGADO_IMPORT_UNUSABLE')}: {first.get('message', err_msg)}"
            raise EngineAppError(422, "LEGADO_IMPORT_UNUSABLE", err_msg, field_path="rawJson")

        project_name = (req.projectName or preview.sourceName or "Imported Legado Source").strip()[:120]
        created = self.create_project(CreateProjectRequest(name=project_name, baseUrl=preview.baseUrl))
        candidate = dict(preview.candidateSpec)
        if project_name:
            candidate["name"] = project_name
        updated = self.update_project(
            created.project.projectId,
            UpdateProjectRequest(
                expectedRevision=created.project.revision,
                name=project_name,
                baseUrl=preview.baseUrl,
                draftSpec=candidate,
            ),
        )
        return LegadoImportCreateResponse(
            project=updated,
            schemaValid=preview.schemaValid,
            importedFields=preview.importedFields,
            droppedFields=preview.droppedFields,
            diagnostics=preview.diagnostics,
            validationDiagnostics=preview.validationDiagnostics,
        )
