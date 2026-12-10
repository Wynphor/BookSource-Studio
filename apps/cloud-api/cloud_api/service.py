"""Owner-scoped Cloud domain service reusing SourceSpec, runner metadata, and reader adapters."""

from __future__ import annotations

import base64
import hashlib
import inspect
import json
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

from sqlalchemy import func, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session, sessionmaker

from adapters.base import AdapterCapabilities, AdapterCheckResult, AdapterExportError, AdapterRegistry, build_default_registry
from adapters.code_novel_reader import CodeNovelReaderAdapter
from adapters.legado3 import Legado3Adapter
from core.css_subset import parse_http_url_origin
from core.runner import (
    ChainAssertions,
    ContentPaginationReport,
    ContentVerificationScope,
    PageSample,
    StageName,
    normalize_observed_redirects,
)
from core.source_spec import Diagnostic, SourceSpec, canonical_spec_sha256, validate_source

from .auth import Principal
from .config import CloudAppError, CloudConfig
from .db.models import (
    CloudExportRecord,
    CloudJob,
    CloudJobEvent,
    CloudPageSnapshot,
    CloudProject,
    CloudProjectCommunityOrigin,
    CloudRuleSet,
    CloudRuleSetContentPage,
    CloudRuleSetProvenance,
    CloudRuleSetSample,
    CloudSourceModel,
    CloudTestResult,
    CloudTestRun,
    CloudTestRunPagination,
    CloudWebsite,
)
from .importer import CloudImporter
from .schemas import (
    CloudExportRequest,
    CloudExportResponse,
    CloudJobEventDto,
    CloudJobResponse,
    CloudProjectDetailResponse,
    CloudProjectSummary,
    CloudProvenanceDto,
    CloudRuleVersionSummary,
    CloudSnapshotContentResponse,
    CloudSnapshotSummary,
    CloudStageResultDto,
    CloudTestRunResponse,
    CreateCloudProjectRequest,
    CreateCloudSnapshotRequest,
    CreateCloudVersionRequest,
    ImportConfirmResponse,
    ImportPreviewResponse,
    ImportUploadResponse,
    PackageCommunityOrigin,
    PackageRuleVersionEntry,
    PackageSampleEntry,
    ProjectPackageExportRequest,
    ProjectPackageImportConfirmRequest,
    ProjectPackageImportPreviewRequest,
    ProjectPackageUploadRequest,
    ProjectPackageV1,
    StartChainTestJobRequest,
    UpdateCloudProjectRequest,
)
from .storage import ObjectStorageBackend, cleanup_uncommitted_keys, retry_pending_storage_cleanups
from .sync_package import (
    EXCLUDED_LOCAL_ONLY_CATEGORIES,
    build_page_sample_from_bytes,
    canonical_sha256,
    decode_snapshot_bytes,
    resolve_version_export_bindings,
)

REQUIRED_STAGES: tuple[StageName, ...] = ("search", "detail", "toc", "content")


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


def _iso(dt: datetime | None) -> str | None:
    if dt is None:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.isoformat()


def _validate_base_url(base_url: str) -> str:
    clean = base_url.strip().rstrip("/")
    origin, err_code, err_msg = parse_http_url_origin(clean)
    if err_code is not None or origin is None:
        raise CloudAppError(422, err_code or "INVALID_URL", err_msg or "Invalid baseUrl.", field_path="baseUrl")
    return origin


def _default_draft_spec(name: str, base_url: str) -> dict[str, Any]:
    return {
        "schemaVersion": 1,
        "id": str(uuid.uuid4()),
        "name": name.strip() or "未命名云端书源",
        "kind": "novel",
        "baseUrl": base_url,
        "charset": "utf-8",
        "search": {
            "urlTemplate": f"{base_url}/search?q={{keyword}}",
            "listSelector": ".book-item",
            "title": {"selector": ".title", "extract": "text"},
            "bookUrl": {"selector": "a.title", "extract": "attr:href"},
        },
        "detail": {
            "title": {"selector": "h1", "extract": "text"},
        },
        "toc": {
            "listSelector": ".chapters a",
            "chapterName": {"selector": "self", "extract": "text"},
            "chapterUrl": {"selector": "self", "extract": "attr:href"},
        },
        "content": {
            "body": {"selector": "#content", "extract": "text"},
        },
    }


def _parse_cloud_observed_redirects(raw_json: str | None) -> list[dict[str, Any]] | None:
    if raw_json is None:
        return None
    return normalize_observed_redirects(json.loads(raw_json))


def _compute_samples_fingerprint(stage_snapshots: dict[str, dict[str, Any]]) -> str:
    normalized: dict[str, Any] = {}
    for stage, info in sorted(stage_snapshots.items()):
        entry: dict[str, Any] = {
            "snapshotId": info.get("snapshotId", ""),
            "pageUrl": info.get("pageUrl", ""),
            "sha256": info.get("sha256", ""),
        }
        if info.get("requestedUrl"):
            entry["requestedUrl"] = info["requestedUrl"]
        if info.get("requestMethod") is not None:
            entry["requestMethod"] = info["requestMethod"]
        if info.get("requestBodySha256") is not None:
            entry["requestBodySha256"] = info["requestBodySha256"]
        if info.get("observedRedirects") is not None:
            entry["observedRedirects"] = info["observedRedirects"]
        if info.get("sampleFormat") in ("html", "json"):
            entry["sampleFormat"] = info["sampleFormat"]
        normalized[stage] = entry
    return canonical_sha256(normalized)


def _snapshot_to_dto(
    sn: CloudPageSnapshot,
    *,
    requested_url: str | None = None,
) -> CloudSnapshotSummary:
    effective_req_url = requested_url if requested_url is not None else sn.requested_url
    obs_redirects = _parse_cloud_observed_redirects(sn.observed_redirects_json)
    req_method = sn.request_method if sn.request_method in ("GET", "POST") else None
    sample_fmt = sn.sample_format if sn.sample_format in ("html", "json") else None
    return CloudSnapshotSummary(
        snapshotId=sn.id,
        ownerId=sn.owner_id,
        projectId=sn.project_id,
        websiteId=sn.website_id,
        stage=sn.stage,  # type: ignore[arg-type]
        status=sn.status,
        storageKey=sn.storage_key,
        sha256=sn.sha256,
        byteSize=sn.byte_size,
        encoding=sn.encoding,
        sampleFormat=sample_fmt,  # type: ignore[arg-type]
        pageUrl=sn.page_url,
        requestedUrl=effective_req_url,
        requestMethod=req_method,  # type: ignore[arg-type]
        requestBodySha256=sn.request_body_sha256,
        observedRedirects=obs_redirects,
        inputKind=sn.input_kind,
        capturedAt=_iso(sn.captured_at) or "",
    )


def _call_cloud_adapter_check(
    adapter: Any,
    spec: SourceSpec,
    target_version: str,
    *,
    content_samples: list[PageSample] | None = None,
    toc_sample: PageSample | None = None,
    search_sample: PageSample | None = None,
    search_observed_redirects: list[dict[str, Any]] | None = None,
) -> AdapterCheckResult:
    if isinstance(adapter, Legado3Adapter):
        return adapter.check(
            spec,
            target_version,
            content_samples=content_samples,
            toc_sample=toc_sample,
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


def _call_cloud_adapter_export(
    adapter: Any,
    spec: SourceSpec,
    target_version: str,
    *,
    content_samples: list[PageSample] | None = None,
    toc_sample: PageSample | None = None,
    search_sample: PageSample | None = None,
    search_observed_redirects: list[dict[str, Any]] | None = None,
) -> Any:
    if isinstance(adapter, Legado3Adapter):
        return adapter.export(
            spec,
            target_version,
            content_samples=content_samples,
            toc_sample=toc_sample,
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


class CloudService:
    """Multi-tenant Cloud domain service backed by PostgreSQL and private object storage."""

    def __init__(
        self,
        *,
        session_factory: sessionmaker[Session],
        storage: ObjectStorageBackend,
        config: CloudConfig,
        adapter_registry: AdapterRegistry | None = None,
    ) -> None:
        self._session_factory = session_factory
        self._storage = storage
        self._config = config
        self._adapters = adapter_registry or build_default_registry()
        self._fallback_cleanup_keys: set[str] = set()
        self._importer = CloudImporter(
            session_factory=session_factory,
            storage=storage,
            signing_secret=config.signing_secret,
            max_snapshot_bytes=config.max_snapshot_bytes,
            fallback_cleanup_keys=self._fallback_cleanup_keys,
        )

    @property
    def storage(self) -> ObjectStorageBackend:
        return self._storage

    @property
    def importer(self) -> CloudImporter:
        return self._importer

    def retry_pending_storage_cleanups(self, *, limit: int = 100) -> dict[str, int]:
        return retry_pending_storage_cleanups(
            self._storage,
            self._session_factory,
            fallback_queue=self._fallback_cleanup_keys,
            limit=limit,
        )

    def list_adapters(self) -> list[AdapterCapabilities]:
        return self._adapters.list_capabilities()

    def _load_version_legado_samples(
        self,
        session: Session,
        *,
        owner_id: str,
        project_id: str,
        rs: CloudRuleSet,
        spec: SourceSpec,
    ) -> tuple[list[PageSample] | None, PageSample | None]:
        if spec.content.pagination is None:
            return None, None
        c_list: list[PageSample] = []
        toc_sample: PageSample | None = None
        stage_links = session.execute(
            select(CloudRuleSetSample, CloudPageSnapshot)
            .join(CloudPageSnapshot, CloudRuleSetSample.snapshot_id == CloudPageSnapshot.id)
            .where(CloudRuleSetSample.rule_set_id == rs.id, CloudRuleSetSample.stage.in_(["content", "toc"]))
        ).all()
        for ln, sn in stage_links:
            raw_bytes = self._storage.get_bytes(
                sn.storage_key,
                expected_owner_id=owner_id,
                expected_project_id=project_id,
                expected_sha256=sn.sha256,
                expected_byte_size=sn.byte_size,
            )
            ps = build_page_sample_from_bytes(
                raw=raw_bytes,
                page_url=sn.page_url,
                requested_url=sn.requested_url,
                stage=ln.stage,  # type: ignore[arg-type]
                input_kind=sn.input_kind,
                encoding=sn.encoding,
                sample_format=sn.sample_format if sn.sample_format in ("html", "json") else None,  # type: ignore[arg-type]
                expected_sha256=sn.sha256,
                expected_byte_size=sn.byte_size,
                captured_at=sn.captured_at,
            )
            if ln.stage == "content":
                c_list.append(ps)
            elif ln.stage == "toc":
                toc_sample = ps
        cp_links = session.execute(
            select(CloudRuleSetContentPage, CloudPageSnapshot)
            .join(CloudPageSnapshot, CloudRuleSetContentPage.snapshot_id == CloudPageSnapshot.id)
            .where(CloudRuleSetContentPage.rule_set_id == rs.id)
            .order_by(CloudRuleSetContentPage.page_index.asc())
        ).all()
        for cp_row, cp_sn in cp_links:
            raw_cp = self._storage.get_bytes(
                cp_sn.storage_key,
                expected_owner_id=owner_id,
                expected_project_id=project_id,
                expected_sha256=cp_sn.sha256,
                expected_byte_size=cp_sn.byte_size,
            )
            c_list.append(
                build_page_sample_from_bytes(
                    raw=raw_cp,
                    page_url=cp_sn.page_url,
                    requested_url=cp_row.requested_url or cp_sn.requested_url,
                    stage="content",
                    input_kind=cp_sn.input_kind,
                    encoding=cp_sn.encoding,
                    sample_format=cp_sn.sample_format if cp_sn.sample_format in ("html", "json") else None,  # type: ignore[arg-type]
                    expected_sha256=cp_sn.sha256,
                    expected_byte_size=cp_sn.byte_size,
                    captured_at=cp_sn.captured_at,
                )
            )
        return (c_list or None), toc_sample

    def _load_version_cnr_search_observed_redirects(
        self,
        session: Session,
        *,
        rs: CloudRuleSet,
    ) -> list[dict[str, Any]] | None:
        """Load persisted search redirect evidence directly from PostgreSQL without reading object storage HTML."""
        row = session.execute(
            select(CloudPageSnapshot.observed_redirects_json)
            .join(CloudRuleSetSample, CloudRuleSetSample.snapshot_id == CloudPageSnapshot.id)
            .where(CloudRuleSetSample.rule_set_id == rs.id, CloudRuleSetSample.stage == "search")
        ).first()
        if row is None:
            return None
        return _parse_cloud_observed_redirects(row[0])

    def check_adapter(
        self,
        adapter_id: str,
        spec_dict: dict[str, Any] | None,
        target_version: str,
        *,
        owner_id: str | None = None,
        rule_set_id: str | None = None,
    ) -> AdapterCheckResult:
        adapter = self._adapters.get(adapter_id)
        if adapter is None:
            raise CloudAppError(404, "ADAPTER_NOT_FOUND", f"Unknown adapter '{adapter_id}'.", field_path="adapterId")

        bound_content_samples: list[PageSample] | None = None
        bound_toc_sample: PageSample | None = None
        bound_search_redirects: list[dict[str, Any]] | None = None
        effective_spec = spec_dict

        if rule_set_id is not None:
            if owner_id is None:
                raise CloudAppError(401, "UNAUTHORIZED", "Authentication is required to check a formal rule version.")
            with self._session_factory() as session:
                rs = session.get(CloudRuleSet, rule_set_id)
                if rs is None:
                    raise CloudAppError(404, "RULE_VERSION_NOT_FOUND", f"Rule version '{rule_set_id}' was not found.", field_path="ruleSetId")
                src = self._assert_owner(session.get(CloudSourceModel, rs.source_id), owner_id, "Source", rs.source_id)
                effective_spec = json.loads(rs.spec_json)
                val = validate_source(effective_spec)
                if not val.valid or val.spec is None:
                    return AdapterCheckResult(
                        ok=False,
                        adapterId=adapter_id,
                        targetVersion=target_version,
                        diagnostics=val.diagnostics,
                    )
                if isinstance(adapter, Legado3Adapter):
                    bound_content_samples, bound_toc_sample = self._load_version_legado_samples(
                        session,
                        owner_id=owner_id,
                        project_id=src.project_id,
                        rs=rs,
                        spec=val.spec,
                    )
                elif isinstance(adapter, CodeNovelReaderAdapter):
                    bound_search_redirects = self._load_version_cnr_search_observed_redirects(
                        session,
                        rs=rs,
                    )
                return _call_cloud_adapter_check(
                    adapter,
                    val.spec,
                    target_version,
                    content_samples=bound_content_samples,
                    toc_sample=bound_toc_sample,
                    search_observed_redirects=bound_search_redirects,
                )

        if effective_spec is None:
            raise CloudAppError(422, "MISSING_SPEC_OR_VERSION", "Provide 'spec' or 'ruleSetId'.", field_path="spec")

        val = validate_source(effective_spec)
        if not val.valid or val.spec is None:
            return AdapterCheckResult(
                ok=False,
                adapterId=adapter_id,
                targetVersion=target_version,
                diagnostics=val.diagnostics,
            )
        return adapter.check(val.spec, target_version)

    # ---- Unified Ownership Helpers ----

    @staticmethod
    def _assert_owner(row: Any, owner_id: str, resource_name: str, resource_id: str) -> Any:
        if row is None:
            raise CloudAppError(404, "NOT_FOUND", f"{resource_name} '{resource_id}' was not found.")
        if getattr(row, "owner_id", None) != owner_id:
            raise CloudAppError(
                403,
                "FORBIDDEN",
                f"Access denied to {resource_name} '{resource_id}'.",
            )
        return row

    def _get_owned_project_bundle(
        self, session: Session, owner_id: str, project_id: str, *, for_update: bool = False,
    ) -> tuple[CloudProject, CloudWebsite, CloudSourceModel]:
        proj = self._assert_owner(
            session.get(CloudProject, project_id, with_for_update=for_update), owner_id, "Project", project_id,
        )
        web = session.execute(select(CloudWebsite).where(CloudWebsite.project_id == proj.id)).scalar_one_or_none()
        src = session.execute(select(CloudSourceModel).where(CloudSourceModel.project_id == proj.id)).scalar_one_or_none()
        if web is None or src is None:
            raise CloudAppError(500, "CORRUPT_PROJECT_STATE", f"Project '{project_id}' is missing website or source.")
        return proj, web, src

    def _get_owned_source(self, session: Session, owner_id: str, source_id: str) -> CloudSourceModel:
        return self._assert_owner(session.get(CloudSourceModel, source_id), owner_id, "Source", source_id)

    def _get_owned_website(self, session: Session, owner_id: str, website_id: str) -> CloudWebsite:
        return self._assert_owner(session.get(CloudWebsite, website_id), owner_id, "Website", website_id)

    def _get_owned_snapshot(self, session: Session, owner_id: str, snapshot_id: str) -> CloudPageSnapshot:
        return self._assert_owner(session.get(CloudPageSnapshot, snapshot_id), owner_id, "Snapshot", snapshot_id)

    def _get_owned_rule_set(self, session: Session, owner_id: str, rule_set_id: str) -> CloudRuleSet:
        return self._assert_owner(session.get(CloudRuleSet, rule_set_id), owner_id, "RuleSet", rule_set_id)

    def _get_owned_job(self, session: Session, owner_id: str, job_id: str) -> CloudJob:
        return self._assert_owner(session.get(CloudJob, job_id), owner_id, "Job", job_id)

    def _get_owned_test_run(self, session: Session, owner_id: str, test_run_id: str) -> CloudTestRun:
        return self._assert_owner(session.get(CloudTestRun, test_run_id), owner_id, "TestRun", test_run_id)

    def _get_owned_export(self, session: Session, owner_id: str, export_id: str) -> CloudExportRecord:
        return self._assert_owner(session.get(CloudExportRecord, export_id), owner_id, "Export", export_id)

    # ---- Projects ----

    def create_project(self, owner_id: str, req: CreateCloudProjectRequest) -> CloudProjectDetailResponse:
        clean_base = _validate_base_url(req.baseUrl)
        now = _utc_now()
        pid = str(uuid.uuid4())
        wid = str(uuid.uuid4())
        sid = str(uuid.uuid4())
        draft_spec = req.initialSpec if req.initialSpec is not None else _default_draft_spec(req.name, clean_base)

        with self._session_factory() as session:
            proj = CloudProject(
                id=pid,
                owner_id=owner_id,
                name=req.name.strip(),
                kind="novel",
                revision=1,
                created_at=now,
                updated_at=now,
            )
            web = CloudWebsite(
                id=wid,
                owner_id=owner_id,
                project_id=pid,
                base_url=clean_base,
                fetch_strategy=req.fetchStrategy,
                created_at=now,
            )
            src = CloudSourceModel(
                id=sid,
                owner_id=owner_id,
                project_id=pid,
                website_id=wid,
                current_version_id=None,
                draft_spec_json=json.dumps(draft_spec, ensure_ascii=False),
                draft_samples_json="{}",
                draft_updated_at=now,
                created_at=now,
            )
            session.add_all([proj, web, src])
            session.commit()
        return self.get_project_detail(owner_id, pid)

    def list_projects(self, owner_id: str) -> list[CloudProjectSummary]:
        with self._session_factory() as session:
            projects = session.execute(
                select(CloudProject)
                .where(CloudProject.owner_id == owner_id)
                .order_by(CloudProject.updated_at.desc())
            ).scalars().all()
            out: list[CloudProjectSummary] = []
            for proj in projects:
                web = session.execute(select(CloudWebsite).where(CloudWebsite.project_id == proj.id)).scalar_one_or_none()
                src = session.execute(select(CloudSourceModel).where(CloudSourceModel.project_id == proj.id)).scalar_one_or_none()
                if web is None or src is None:
                    continue
                out.append(self._build_project_summary(session, proj, web, src))
            return out

    def get_project_detail(self, owner_id: str, project_id: str) -> CloudProjectDetailResponse:
        with self._session_factory() as session:
            proj, web, src = self._get_owned_project_bundle(session, owner_id, project_id)
            draft_spec = json.loads(src.draft_spec_json) if src.draft_spec_json else _default_draft_spec(proj.name, web.base_url)
            draft_val = validate_source(draft_spec).model_dump(mode="json")

            snaps = session.execute(
                select(CloudPageSnapshot)
                .where(CloudPageSnapshot.website_id == web.id)
                .order_by(CloudPageSnapshot.captured_at.desc())
            ).scalars().all()
            stage_snaps: dict[str, CloudSnapshotSummary] = {}
            for sn in snaps:
                if sn.stage not in stage_snaps:
                    stage_snaps[sn.stage] = _snapshot_to_dto(sn)

            versions = self._load_versions_in_session(session, src.id)
            runs = session.execute(
                select(CloudTestRun)
                .where(CloudTestRun.project_id == proj.id)
                .order_by(CloudTestRun.created_at.desc())
            ).scalars().all()
            run_dtos = [self._test_run_to_dto(session, r) for r in runs]

            export_rows = session.execute(
                select(CloudExportRecord)
                .where(CloudExportRecord.project_id == proj.id)
                .order_by(CloudExportRecord.created_at.desc())
            ).scalars().all()
            export_dtos = [self._export_to_dto(e, include_content=True) for e in export_rows]

            summary = self._build_project_summary(session, proj, web, src)
            return CloudProjectDetailResponse(
                project=summary,
                draftSpec=draft_spec,
                draftValidation=draft_val,
                stageSnapshots=stage_snaps,
                versions=versions,
                latestTestRun=run_dtos[0] if run_dtos else None,
                testRuns=run_dtos,
                exports=export_dtos,
            )

    def update_project(self, owner_id: str, project_id: str, req: UpdateCloudProjectRequest) -> CloudProjectDetailResponse:
        clean_base = _validate_base_url(req.baseUrl) if req.baseUrl is not None else None
        now = _utc_now()
        with self._session_factory() as session:
            proj, web, src = self._get_owned_project_bundle(session, owner_id, project_id, for_update=True)
            new_name = req.name.strip() if req.name is not None else proj.name
            res = session.execute(
                update(CloudProject)
                .where(
                    CloudProject.id == project_id,
                    CloudProject.owner_id == owner_id,
                    CloudProject.revision == req.expectedRevision,
                )
                .values(name=new_name, revision=req.expectedRevision + 1, updated_at=now)
            )
            if res.rowcount != 1:
                session.rollback()
                raise CloudAppError(
                    409,
                    "REVISION_CONFLICT",
                    f"Project '{project_id}' revision mismatch (expected {req.expectedRevision}).",
                    field_path="expectedRevision",
                )
            if clean_base is not None:
                web.base_url = clean_base
            if req.fetchStrategy is not None:
                web.fetch_strategy = req.fetchStrategy
            if req.draftSpec is not None:
                src.draft_spec_json = json.dumps(req.draftSpec, ensure_ascii=False)
                src.draft_updated_at = now
            session.commit()
        return self.get_project_detail(owner_id, project_id)

    # ---- Snapshots ----

    @staticmethod
    def _allowed_snapshot_origins(web: CloudWebsite, src: CloudSourceModel | None, stage: StageName) -> set[str]:
        origins: set[str] = {web.base_url}
        if stage == "search" and src is not None and src.draft_spec_json:
            try:
                draft = json.loads(src.draft_spec_json)
            except Exception:
                draft = None
            if isinstance(draft, dict):
                val = validate_source(draft)
                if val.valid and val.spec is not None:
                    origins.update(val.spec.search_allowed_origins())
                else:
                    search_cfg = draft.get("search")
                    if isinstance(search_cfg, dict) and isinstance(search_cfg.get("allowedOrigin"), str):
                        raw_allowed = search_cfg["allowedOrigin"].strip()
                        decl_origin, d_err, _d_msg = parse_http_url_origin(raw_allowed)
                        parsed_decl = urlparse(raw_allowed)
                        if (
                            d_err is None
                            and decl_origin is not None
                            and parsed_decl.scheme.lower() == "https"
                            and not parsed_decl.query
                            and not parsed_decl.fragment
                            and parsed_decl.path in ("", "/")
                        ):
                            origins.add(decl_origin)
        return origins

    def create_snapshot(self, owner_id: str, website_id: str, req: CreateCloudSnapshotRequest) -> CloudSnapshotSummary:
        clean_page_url = req.pageUrl.strip()
        origin, url_err, url_msg = parse_http_url_origin(clean_page_url)
        if url_err is not None or origin is None:
            raise CloudAppError(422, url_err or "INVALID_URL", url_msg or "Invalid pageUrl.", field_path="pageUrl")

        clean_req_url = req.requestedUrl.strip() if req.requestedUrl and req.requestedUrl.strip() else None
        if clean_req_url == clean_page_url:
            clean_req_url = None

        with self._session_factory() as session:
            web = self._get_owned_website(session, owner_id, website_id)
            src = session.execute(select(CloudSourceModel).where(CloudSourceModel.website_id == web.id)).scalar_one_or_none()
            allowed_origins = self._allowed_snapshot_origins(web, src, req.stage)
            if origin not in allowed_origins:
                raise CloudAppError(
                    422,
                    "CROSS_ORIGIN_SAMPLE",
                    f"Snapshot pageUrl origin '{origin}' is not allowed for stage '{req.stage}' (allowed: {', '.join(sorted(allowed_origins))}).",
                    field_path="pageUrl",
                )
            if clean_req_url is not None:
                req_origin, r_err, r_msg = parse_http_url_origin(clean_req_url)
                if r_err is not None or req_origin is None:
                    raise CloudAppError(
                        422, r_err or "INVALID_URL", r_msg or "Invalid requestedUrl.", field_path="requestedUrl"
                    )
                if req_origin not in allowed_origins:
                    raise CloudAppError(
                        422,
                        "CROSS_ORIGIN_SAMPLE",
                        f"Snapshot requestedUrl origin '{req_origin}' is not allowed for stage '{req.stage}'.",
                        field_path="requestedUrl",
                    )
            try:
                norm_redirects = (
                    normalize_observed_redirects(req.observedRedirects)
                    if req.observedRedirects is not None
                    else None
                )
            except ValueError as exc:
                raise CloudAppError(
                    422,
                    "INVALID_OBSERVED_REDIRECTS",
                    str(exc),
                    field_path="observedRedirects",
                ) from exc
            norm_body_sha = (
                req.requestBodySha256.strip().lower()
                if req.requestBodySha256 and req.requestBodySha256.strip()
                else None
            )
            observed_redirects_json = (
                json.dumps(norm_redirects, ensure_ascii=False)
                if norm_redirects is not None
                else None
            )
            snap_id = str(uuid.uuid4())
            # Always persist canonical UTF-8 bytes so object storage sha256/byteSize match PageSample invariants.
            raw_bytes = req.html.encode("utf-8")
            stored = self._storage.put_bytes(
                owner_id=owner_id,
                project_id=web.project_id,
                kind="snapshots",
                object_name=f"{snap_id}.html",
                data=raw_bytes,
                expected_sha256=req.sha256,
                expected_byte_size=req.byteSize,
                max_bytes=self._config.max_snapshot_bytes,
            )
            now = _utc_now()
            try:
                snap = CloudPageSnapshot(
                    id=snap_id,
                    owner_id=owner_id,
                    project_id=web.project_id,
                    website_id=web.id,
                    stage=req.stage,
                    status="captured",
                    storage_key=stored.storage_key,
                    sha256=stored.sha256,
                    byte_size=stored.byte_size,
                    encoding="utf-8",
                    sample_format=req.sampleFormat,
                    page_url=clean_page_url,
                    requested_url=clean_req_url,
                    request_method=req.requestMethod,
                    request_body_sha256=norm_body_sha,
                    observed_redirects_json=observed_redirects_json,
                    input_kind=req.inputKind,
                    captured_at=now,
                )
                session.add(snap)
                session.commit()
            except Exception:
                try:
                    session.rollback()
                finally:
                    cleanup_uncommitted_keys(
                        self._storage,
                        self._session_factory,
                        [stored.storage_key],
                        fallback_queue=self._fallback_cleanup_keys,
                    )
                raise
            return _snapshot_to_dto(snap)

    def get_snapshot_content(self, owner_id: str, snapshot_id: str) -> CloudSnapshotContentResponse:
        with self._session_factory() as session:
            snap = self._get_owned_snapshot(session, owner_id, snapshot_id)
            raw = self._storage.get_bytes(
                snap.storage_key,
                expected_owner_id=owner_id,
                expected_project_id=snap.project_id,
                expected_sha256=snap.sha256,
                expected_byte_size=snap.byte_size,
            )
            return CloudSnapshotContentResponse(
                snapshot=_snapshot_to_dto(snap),
                html=decode_snapshot_bytes(raw, snap.encoding),
            )

    # ---- Immutable Rule Versions ----

    def create_rule_version(
        self, owner_id: str, source_id: str, req: CreateCloudVersionRequest
    ) -> CloudRuleVersionSummary:
        val = validate_source(req.spec)
        if not val.valid or val.spec is None:
            raise CloudAppError(
                422,
                val.diagnostics[0].code if val.diagnostics else "INVALID_SOURCE_SPEC",
                val.diagnostics[0].message if val.diagnostics else "SourceSpec validation failed.",
                field_path="spec",
            )
        missing_stages = [st for st in REQUIRED_STAGES if st not in req.stageSnapshotIds]
        if missing_stages:
            raise CloudAppError(
                422,
                "MISSING_STAGE_SNAPSHOTS",
                f"Creating an immutable version requires 4 bound stage snapshots; missing: {', '.join(missing_stages)}.",
                field_path="stageSnapshotIds",
            )

        spec_sha = canonical_spec_sha256(val.spec.model_dump(mode="json"))
        now = _utc_now()
        with self._session_factory() as session:
            src = self._get_owned_source(session, owner_id, source_id)
            project = self._assert_owner(
                session.get(CloudProject, src.project_id, with_for_update=True), owner_id, "Project", src.project_id,
            )
            session.refresh(src)
            bound_snaps: dict[StageName, CloudPageSnapshot] = {}
            for st in REQUIRED_STAGES:
                snap_id = req.stageSnapshotIds[st]
                snap = self._get_owned_snapshot(session, owner_id, snap_id)
                if snap.project_id != src.project_id or snap.website_id != src.website_id:
                    raise CloudAppError(
                        422,
                        "SNAPSHOT_PROJECT_MISMATCH",
                        f"Snapshot '{snap_id}' does not belong to source '{source_id}'.",
                        field_path=f"stageSnapshotIds.{st}",
                    )
                if snap.stage != st:
                    raise CloudAppError(
                        422,
                        "SNAPSHOT_STAGE_MISMATCH",
                        f"Snapshot '{snap_id}' has stage '{snap.stage}', expected '{st}'.",
                        field_path=f"stageSnapshotIds.{st}",
                    )
                bound_snaps[st] = snap

            max_ver = session.execute(
                select(func.coalesce(func.max(CloudRuleSet.version), 0)).where(CloudRuleSet.source_id == src.id)
            ).scalar_one()
            next_ver = int(max_ver) + 1
            rs_id = str(uuid.uuid4())
            rs = CloudRuleSet(
                id=rs_id,
                owner_id=owner_id,
                source_id=src.id,
                version=next_ver,
                schema_version=val.spec.schemaVersion,
                spec_json=json.dumps(val.spec.model_dump(mode="json"), ensure_ascii=False),
                spec_sha256=spec_sha,
                parent_version_id=src.current_version_id,
                origin=req.origin,
                created_at=now,
            )
            session.add(rs)
            session.flush()

            for st, snap in bound_snaps.items():
                session.add(CloudRuleSetSample(rule_set_id=rs_id, stage=st, snapshot_id=snap.id))

            session.add(
                CloudRuleSetProvenance(
                    rule_set_id=rs_id,
                    owner_id=owner_id,
                    source_repair_id=None,
                    restored_from_version_id=None,
                    change_summary=req.changeSummary,
                    created_at=now,
                )
            )
            src.current_version_id = rs_id
            src.draft_spec_json = rs.spec_json
            src.draft_updated_at = now
            project.revision += 1
            project.updated_at = now
            session.commit()
            versions = self._load_versions_in_session(session, src.id, only_rule_set_id=rs_id)
            return versions[0]

    def list_versions(self, owner_id: str, source_id: str) -> list[CloudRuleVersionSummary]:
        with self._session_factory() as session:
            src = self._get_owned_source(session, owner_id, source_id)
            return self._load_versions_in_session(session, src.id)

    def get_version(self, owner_id: str, rule_set_id: str) -> CloudRuleVersionSummary:
        with self._session_factory() as session:
            rs = self._get_owned_rule_set(session, owner_id, rule_set_id)
            return self._load_versions_in_session(session, rs.source_id, only_rule_set_id=rs.id)[0]

    # ---- Persisted Worker Jobs & SSE ----

    def submit_chain_test_job(self, owner_id: str, req: StartChainTestJobRequest) -> CloudJobResponse:
        assertions_dict = req.assertions.model_dump(mode="json", exclude_none=True) if req.assertions else None
        payload_dict = {
            "sourceId": req.sourceId,
            "ruleSetId": req.ruleSetId,
            "keyword": req.keyword,
            "assertions": assertions_dict,
        }
        req_fp = canonical_sha256(payload_dict)

        with self._session_factory() as session:
            src = self._get_owned_source(session, owner_id, req.sourceId)
            rs = self._get_owned_rule_set(session, owner_id, req.ruleSetId)
            if rs.source_id != src.id:
                raise CloudAppError(
                    422,
                    "RULE_VERSION_SOURCE_MISMATCH",
                    f"RuleSet '{req.ruleSetId}' does not belong to source '{req.sourceId}'.",
                    field_path="ruleSetId",
                )
            links = session.execute(
                select(CloudRuleSetSample).where(CloudRuleSetSample.rule_set_id == rs.id)
            ).scalars().all()
            bound_stages = {ln.stage for ln in links}
            missing = [st for st in REQUIRED_STAGES if st not in bound_stages]
            if missing:
                raise CloudAppError(
                    422,
                    "INCOMPLETE_VERSION_SNAPSHOTS",
                    f"RuleSet '{rs.id}' is missing bound stage snapshots: {', '.join(missing)}.",
                    field_path="ruleSetId",
                )

            if req.idempotencyKey:
                existing = session.execute(
                    select(CloudJob).where(
                        CloudJob.project_id == src.project_id,
                        CloudJob.operation == "chain_test",
                        CloudJob.idempotency_key == req.idempotencyKey,
                    )
                ).scalar_one_or_none()
                if existing is not None:
                    if existing.request_fingerprint != req_fp:
                        raise CloudAppError(
                            409,
                            "IDEMPOTENCY_CONFLICT",
                            f"Idempotency key '{req.idempotencyKey}' is already bound to a different request payload.",
                            field_path="idempotencyKey",
                        )
                    if existing.status == "FAILED":
                        now = _utc_now()
                        existing.status = "QUEUED"
                        existing.cancel_requested = False
                        existing.worker_id = None
                        existing.lease_expires_at = None
                        existing.heartbeat_at = None
                        existing.error_code = None
                        existing.error_message = None
                        existing.progress = 0
                        existing.message = "已按相同幂等键重新入队重试。"
                        existing.finished_at = None
                        existing.updated_at = now
                        self._append_job_event_in_session(
                            session,
                            existing,
                            event_type="retried",
                            status="QUEUED",
                            progress=0,
                            message=existing.message,
                            data={"attemptCount": existing.attempt_count},
                            now=now,
                        )
                        session.commit()
                    return self._job_to_dto(session, existing, deduplicated=True)

            now = _utc_now()
            job = CloudJob(
                id=str(uuid.uuid4()),
                owner_id=owner_id,
                project_id=src.project_id,
                operation="chain_test",
                status="QUEUED",
                idempotency_key=req.idempotencyKey,
                request_fingerprint=req_fp,
                payload_json=json.dumps(payload_dict, ensure_ascii=False),
                stage="search",
                progress=0,
                message="已提交云端四段联测任务，等待独立 Worker 认领。",
                cancel_requested=False,
                attempt_count=0,
                max_attempts=3,
                created_at=now,
                updated_at=now,
            )
            session.add(job)
            session.flush()
            self._append_job_event_in_session(
                session,
                job,
                event_type="queued",
                status="QUEUED",
                progress=0,
                message=job.message,
                data={"ruleSetId": rs.id, "sourceId": src.id},
                now=now,
            )
            try:
                session.commit()
            except IntegrityError as exc:
                session.rollback()
                if not req.idempotencyKey:
                    raise
                winner = session.execute(
                    select(CloudJob).where(
                        CloudJob.project_id == src.project_id,
                        CloudJob.operation == "chain_test",
                        CloudJob.idempotency_key == req.idempotencyKey,
                    )
                ).scalar_one_or_none()
                if winner is None:
                    raise
                if winner.request_fingerprint != req_fp:
                    raise CloudAppError(
                        409,
                        "IDEMPOTENCY_CONFLICT",
                        f"Idempotency key '{req.idempotencyKey}' conflicted with another payload.",
                        field_path="idempotencyKey",
                    ) from exc
                return self._job_to_dto(session, winner, deduplicated=True)

            return self._job_to_dto(session, job, deduplicated=False)

    def list_jobs(self, owner_id: str, project_id: str | None = None) -> list[CloudJobResponse]:
        with self._session_factory() as session:
            stmt = select(CloudJob).where(CloudJob.owner_id == owner_id)
            if project_id:
                self._get_owned_project_bundle(session, owner_id, project_id)
                stmt = stmt.where(CloudJob.project_id == project_id)
            jobs = session.execute(stmt.order_by(CloudJob.created_at.desc())).scalars().all()
            return [self._job_to_dto(session, j) for j in jobs]

    def get_job(self, owner_id: str, job_id: str) -> CloudJobResponse:
        with self._session_factory() as session:
            job = self._get_owned_job(session, owner_id, job_id)
            return self._job_to_dto(session, job)

    def get_job_events_after(self, owner_id: str, job_id: str, *, after_seq: int) -> tuple[str, list[CloudJobEventDto]]:
        with self._session_factory() as session:
            job = self._get_owned_job(session, owner_id, job_id)
            rows = session.execute(
                select(CloudJobEvent)
                .where(CloudJobEvent.job_id == job.id, CloudJobEvent.seq > after_seq)
                .order_by(CloudJobEvent.seq.asc())
            ).scalars().all()
            return job.status, [self._job_event_to_dto(e) for e in rows]

    def cancel_job(self, owner_id: str, job_id: str) -> CloudJobResponse:
        now = _utc_now()
        with self._session_factory() as session:
            job = self._get_owned_job(session, owner_id, job_id)
            if job.status in ("SUCCEEDED", "FAILED", "CANCELLED"):
                raise CloudAppError(
                    409,
                    "JOB_ALREADY_TERMINAL",
                    f"Job '{job_id}' is already in terminal status '{job.status}'.",
                )
            if job.status == "QUEUED":
                res = session.execute(
                    update(CloudJob)
                    .where(CloudJob.id == job_id, CloudJob.owner_id == owner_id, CloudJob.status == "QUEUED")
                    .values(
                        status="CANCELLED",
                        cancel_requested=True,
                        finished_at=now,
                        updated_at=now,
                        message="任务在排队阶段已取消。",
                    )
                )
                if res.rowcount == 1:
                    session.expire(job)
                    job = session.get(CloudJob, job_id)
                    assert job is not None
                    self._append_job_event_in_session(
                        session,
                        job,
                        event_type="cancelled",
                        status="CANCELLED",
                        progress=job.progress,
                        message=job.message,
                        data={},
                        now=now,
                    )
                    session.commit()
                    return self._job_to_dto(session, job)
                session.refresh(job)

            res = session.execute(
                update(CloudJob)
                .where(CloudJob.id == job_id, CloudJob.owner_id == owner_id, CloudJob.status == "RUNNING")
                .values(cancel_requested=True, updated_at=now)
            )
            if res.rowcount == 1:
                session.expire(job)
                job = session.get(CloudJob, job_id)
                assert job is not None
                if not job.events or job.events[-1].event_type != "cancel_requested":
                    self._append_job_event_in_session(
                        session,
                        job,
                        event_type="cancel_requested",
                        status="RUNNING",
                        progress=job.progress,
                        message="已收到取消请求，Worker 将在提交前中止且不写入结果。",
                        data={},
                        now=now,
                    )
                session.commit()
            return self._job_to_dto(session, job)

    def get_test_run(self, owner_id: str, test_run_id: str) -> CloudTestRunResponse:
        with self._session_factory() as session:
            run = self._get_owned_test_run(session, owner_id, test_run_id)
            return self._test_run_to_dto(session, run)

    # ---- Versioned Adapter Export ----

    def export_rule_version(self, owner_id: str, source_id: str, req: CloudExportRequest) -> CloudExportResponse:
        adapter = self._adapters.get(req.adapterId)
        if adapter is None:
            raise CloudAppError(404, "ADAPTER_NOT_FOUND", f"Unknown adapter '{req.adapterId}'.", field_path="adapterId")

        with self._session_factory() as session:
            src = self._get_owned_source(session, owner_id, source_id)
            rs = self._get_owned_rule_set(session, owner_id, req.ruleSetId)
            if rs.source_id != src.id:
                raise CloudAppError(
                    422,
                    "RULE_VERSION_SOURCE_MISMATCH",
                    f"RuleSet '{req.ruleSetId}' does not belong to source '{source_id}'.",
                    field_path="ruleSetId",
                )
            spec = SourceSpec.model_validate(json.loads(rs.spec_json))
            bound_content_samples, bound_toc_sample = self._load_version_legado_samples(
                session,
                owner_id=owner_id,
                project_id=src.project_id,
                rs=rs,
                spec=spec,
            )
            bound_search_redirects = (
                self._load_version_cnr_search_observed_redirects(
                    session,
                    rs=rs,
                )
                if isinstance(adapter, CodeNovelReaderAdapter)
                else None
            )

            try:
                artifact = _call_cloud_adapter_export(
                    adapter,
                    spec,
                    req.targetVersion,
                    content_samples=bound_content_samples,
                    toc_sample=bound_toc_sample,
                    search_observed_redirects=bound_search_redirects,
                )
            except AdapterExportError as exc:
                errors = [d for d in exc.check_result.diagnostics if d.severity == "error"]
                first = errors[0] if errors else (exc.check_result.diagnostics[0] if exc.check_result.diagnostics else None)
                msg = first.message if first is not None else str(exc)
                code = first.code if first is not None else "ADAPTER_INCOMPATIBLE"
                field_path = first.fieldPath if first is not None else None
                raise CloudAppError(422, code, msg, field_path=field_path) from exc

            export_id = str(uuid.uuid4())
            content_bytes = artifact.content.encode("utf-8")
            stored = self._storage.put_bytes(
                owner_id=owner_id,
                project_id=src.project_id,
                kind="exports",
                object_name=f"{export_id}-{artifact.filename}",
                data=content_bytes,
                expected_sha256=artifact.sha256,
                expected_byte_size=len(content_bytes),
                max_bytes=self._config.max_export_bytes,
            )
            now = _utc_now()
            rec = CloudExportRecord(
                id=export_id,
                owner_id=owner_id,
                project_id=src.project_id,
                source_id=src.id,
                rule_set_id=rs.id,
                adapter_id=artifact.adapterId,
                adapter_version=artifact.adapterVersion,
                target_version=artifact.targetVersion,
                filename=artifact.filename,
                storage_key=stored.storage_key,
                sha256=stored.sha256,
                byte_size=stored.byte_size,
                warnings_json=json.dumps([w.model_dump(mode="json") for w in artifact.warnings], ensure_ascii=False),
                created_at=now,
            )
            session.add(rec)
            try:
                session.commit()
            except Exception:
                session.rollback()
                cleanup_uncommitted_keys(
                    self._storage,
                    self._session_factory,
                    [stored.storage_key],
                    fallback_queue=self._fallback_cleanup_keys,
                )
                raise
            return self._export_to_dto(rec, include_content=True, override_content=artifact.content)

    def get_export(self, owner_id: str, export_id: str) -> CloudExportResponse:
        with self._session_factory() as session:
            rec = self._get_owned_export(session, owner_id, export_id)
            return self._export_to_dto(rec, include_content=True)

    def download_export_bytes(self, owner_id: str, export_id: str) -> tuple[str, str, bytes]:
        with self._session_factory() as session:
            rec = self._get_owned_export(session, owner_id, export_id)
            raw = self._storage.get_bytes(
                rec.storage_key,
                expected_owner_id=owner_id,
                expected_project_id=rec.project_id,
                expected_sha256=rec.sha256,
                expected_byte_size=rec.byte_size,
            )
            return rec.filename, rec.sha256, raw

    # ---- Explicit Sync Packages & Read-Only SQLite Import ----

    def list_package_samples(self, owner_id: str, project_id: str) -> list[CloudSnapshotSummary]:
        with self._session_factory() as session:
            project, _, _ = self._get_owned_project_bundle(session, owner_id, project_id)
            snapshots = session.scalars(
                select(CloudPageSnapshot)
                .where(CloudPageSnapshot.project_id == project.id)
                .order_by(CloudPageSnapshot.captured_at.desc(), CloudPageSnapshot.id)
            )
            return [_snapshot_to_dto(snapshot) for snapshot in snapshots]

    def export_project_package(
        self, owner_id: str, project_id: str, req: ProjectPackageExportRequest
    ) -> ProjectPackageV1:
        with self._session_factory() as session:
            proj, web, src = self._get_owned_project_bundle(session, owner_id, project_id)
            rule_sets = session.execute(
                select(CloudRuleSet).where(CloudRuleSet.source_id == src.id).order_by(CloudRuleSet.version.asc())
            ).scalars().all()
            prov_map = {
                p.rule_set_id: p
                for p in session.execute(
                    select(CloudRuleSetProvenance).where(
                        CloudRuleSetProvenance.rule_set_id.in_([r.id for r in rule_sets] or ["__none__"])
                    )
                ).scalars().all()
            }
            co_row = session.execute(
                select(CloudProjectCommunityOrigin).where(CloudProjectCommunityOrigin.project_id == proj.id)
            ).scalar_one_or_none()

            if req.includeSamples and req.snapshotIds is not None and len(req.snapshotIds) == 0:
                raise CloudAppError(
                    422,
                    "EMPTY_SNAPSHOT_SELECTION",
                    "When includeSamples is true and snapshotIds is specified, select at least one snapshot or set includeSamples=false.",
                    field_path="snapshotIds",
                )

            current_ver_num: int | None = None
            selected_snap_ids: set[str] = set(req.snapshotIds or [])
            bound_snap_ids: set[str] = set()
            alias_by_snap_id: dict[str, str] = {}
            rs_meta: list[tuple[CloudRuleSet, dict[str, str], list[str]]] = []

            for rs in rule_sets:
                if rs.id == src.current_version_id:
                    current_ver_num = rs.version
                links = session.execute(
                    select(CloudRuleSetSample).where(CloudRuleSetSample.rule_set_id == rs.id)
                ).scalars().all()
                raw_stage_refs = {ln.stage: ln.snapshot_id for ln in links}
                bound_snap_ids.update(raw_stage_refs.values())
                cp_rows = session.execute(
                    select(CloudRuleSetContentPage)
                    .where(CloudRuleSetContentPage.rule_set_id == rs.id)
                    .order_by(CloudRuleSetContentPage.page_index.asc())
                ).scalars().all()
                raw_cp_refs = [cp.snapshot_id for cp in cp_rows]
                bound_snap_ids.update(raw_cp_refs)
                for cp in cp_rows:
                    if cp.requested_url:
                        alias_by_snap_id[cp.snapshot_id] = cp.requested_url
                rs_meta.append((rs, raw_stage_refs, raw_cp_refs))

            samples_out: list[PackageSampleEntry] = []
            included_sample_ids: set[str] = set()
            exported_samples_by_id: dict[str, PageSample] = {}
            if req.includeSamples:
                all_snaps = session.execute(
                    select(CloudPageSnapshot).where(CloudPageSnapshot.project_id == proj.id)
                ).scalars().all()
                target_ids = selected_snap_ids if req.snapshotIds is not None else bound_snap_ids or {s.id for s in all_snaps}
                snap_by_id = {s.id: s for s in all_snaps}
                for sid_wanted in sorted(target_ids):
                    sn = snap_by_id.get(sid_wanted)
                    if sn is None:
                        raise CloudAppError(
                            404,
                            "SNAPSHOT_NOT_FOUND",
                            f"Requested snapshot '{sid_wanted}' does not belong to project '{project_id}'.",
                        )
                    raw = self._storage.get_bytes(
                        sn.storage_key,
                        expected_owner_id=owner_id,
                        expected_project_id=proj.id,
                        expected_sha256=sn.sha256,
                        expected_byte_size=sn.byte_size,
                    )
                    req_alias = sn.requested_url or alias_by_snap_id.get(sn.id)
                    sn_req_method = sn.request_method if sn.request_method in ("GET", "POST") else None
                    sn_obs_redirects = _parse_cloud_observed_redirects(sn.observed_redirects_json)
                    sn_sample_fmt = sn.sample_format if sn.sample_format in ("html", "json") else None
                    samples_out.append(
                        PackageSampleEntry(
                            sourceSnapshotId=sn.id,
                            stage=sn.stage,  # type: ignore[arg-type]
                            pageUrl=sn.page_url,
                            requestedUrl=req_alias,
                            requestMethod=sn_req_method,  # type: ignore[arg-type]
                            requestBodySha256=sn.request_body_sha256,
                            observedRedirects=sn_obs_redirects,
                            inputKind=sn.input_kind,
                            encoding=sn.encoding,
                            sampleFormat=sn_sample_fmt,  # type: ignore[arg-type]
                            sha256=sn.sha256,
                            byteSize=sn.byte_size,
                            capturedAt=_iso(sn.captured_at) or "",
                            htmlBase64=base64.b64encode(raw).decode("ascii"),
                        )
                    )
                    included_sample_ids.add(sn.id)
                    exported_samples_by_id[sn.id] = build_page_sample_from_bytes(
                        raw=raw,
                        page_url=sn.page_url,
                        requested_url=req_alias,
                        stage=sn.stage,  # type: ignore[arg-type]
                        input_kind=sn.input_kind,
                        encoding=sn.encoding,
                        sample_format=sn_sample_fmt,  # type: ignore[arg-type]
                        expected_sha256=sn.sha256,
                        expected_byte_size=sn.byte_size,
                        captured_at=sn.captured_at,
                        request_method=sn_req_method,  # type: ignore[arg-type]
                        request_body_sha256=sn.request_body_sha256,
                        observed_redirects=sn_obs_redirects,
                    )

            versions_out: list[PackageRuleVersionEntry] = []
            export_diagnostics: list[str] = []
            for rs, raw_stage_refs, raw_cp_refs in rs_meta:
                spec_dict = json.loads(rs.spec_json)
                stage_refs, cp_snapshot_refs, omitted_stages, omitted_cp, replay_scope, ver_diags = (
                    resolve_version_export_bindings(
                        version=rs.version,
                        spec_dict=spec_dict,
                        raw_stage_refs=raw_stage_refs,
                        raw_cp_refs=raw_cp_refs,
                        include_samples=bool(req.includeSamples),
                        included_sample_ids=included_sample_ids,
                        exported_samples_by_id=exported_samples_by_id,
                    )
                )
                export_diagnostics.extend(ver_diags)
                prov = prov_map.get(rs.id)
                versions_out.append(
                    PackageRuleVersionEntry(
                        sourceRuleSetId=rs.id,
                        version=rs.version,
                        schemaVersion=rs.schema_version,
                        spec=spec_dict,
                        specSha256=rs.spec_sha256,
                        parentSourceRuleSetId=rs.parent_version_id,
                        origin=rs.origin,
                        stageSnapshotRefs=stage_refs,
                        contentPageSnapshotRefs=cp_snapshot_refs,
                        omittedStageBindings=omitted_stages,
                        omittedContentPageCount=omitted_cp,
                        replayScope=replay_scope,
                        restoredFromSourceRuleSetId=prov.restored_from_version_id if prov else None,
                        changeSummary=prov.change_summary if prov else None,
                        createdAt=_iso(rs.created_at) or "",
                    )
                )

            comm_dto = None
            if co_row is not None:
                comm_dto = PackageCommunityOrigin(
                    communityEntryId=co_row.community_entry_id,
                    communityRevision=co_row.community_revision,
                    communitySpecSha256=co_row.community_spec_sha256,
                    communityName=co_row.community_name,
                    communityContributor=co_row.community_contributor,
                    communityLicense=co_row.community_license,
                    importedSpec=json.loads(co_row.imported_spec_json),
                    importedAt=_iso(co_row.imported_at) or "",
                )

            return ProjectPackageV1(
                packageVersion=1,
                exportedAt=_iso(_utc_now()) or "",
                sourceProjectId=proj.id,
                projectName=proj.name,
                kind="novel",
                baseUrl=web.base_url,
                fetchStrategy=web.fetch_strategy,  # type: ignore[arg-type]
                currentVersionNumber=current_ver_num,
                draftSpec=json.loads(src.draft_spec_json) if src.draft_spec_json else None,
                versions=versions_out,
                communityOrigin=comm_dto,
                samplesIncluded=bool(req.includeSamples),
                samples=samples_out,
                excludedLocalOnlyCategories=list(EXCLUDED_LOCAL_ONLY_CATEGORIES),
                exportDiagnostics=export_diagnostics,
            )

    def stage_import_upload(self, owner_id: str, req: ProjectPackageUploadRequest) -> ImportUploadResponse:
        row = self._importer.stage_package_upload(owner_id=owner_id, raw_package=req.package)
        return ImportUploadResponse(
            uploadId=row.id,
            ownerId=row.owner_id,
            storageKey=row.storage_key,
            sha256=row.sha256,
            byteSize=row.byte_size,
            createdAt=_iso(row.created_at) or "",
        )

    def preview_package_import(self, owner_id: str, req: ProjectPackageImportPreviewRequest) -> ImportPreviewResponse:
        return self._importer.preview_package_import(
            owner_id=owner_id,
            raw_package=req.package,
            upload_id=req.uploadId,
            import_key=req.importKey,
        )

    def confirm_package_import(self, owner_id: str, req: ProjectPackageImportConfirmRequest) -> ImportConfirmResponse:
        pid, ver_count, snap_count, rewritten, fp = self._importer.confirm_package_import(
            owner_id=owner_id,
            preview_token=req.previewToken,
            raw_package=req.package,
            upload_id=req.uploadId,
            import_key=req.importKey,
        )
        return ImportConfirmResponse(
            project=self.get_project_detail(owner_id, pid),
            importedVersionCount=ver_count,
            importedSnapshotCount=snap_count,
            rewrittenIds=rewritten,
            importFingerprint=fp,
        )

    # ---- Internal DTO Builders ----

    def _build_project_summary(
        self, session: Session, proj: CloudProject, web: CloudWebsite, src: CloudSourceModel
    ) -> CloudProjectSummary:
        current_ver_num: int | None = None
        if src.current_version_id:
            cur_rs = session.get(CloudRuleSet, src.current_version_id)
            if cur_rs is not None:
                current_ver_num = cur_rs.version
        latest_run = session.execute(
            select(CloudTestRun)
            .where(CloudTestRun.project_id == proj.id)
            .order_by(CloudTestRun.created_at.desc())
            .limit(1)
        ).scalar_one_or_none()
        co = session.get(CloudProjectCommunityOrigin, proj.id)
        co_dict = None
        if co is not None:
            co_dict = {
                "communityEntryId": co.community_entry_id,
                "communityRevision": co.community_revision,
                "communitySpecSha256": co.community_spec_sha256,
                "communityName": co.community_name,
                "communityContributor": co.community_contributor,
                "communityLicense": co.community_license,
                "importedAt": _iso(co.imported_at),
            }
        return CloudProjectSummary(
            projectId=proj.id,
            ownerId=proj.owner_id,
            name=proj.name,
            kind=proj.kind,
            revision=proj.revision,
            websiteId=web.id,
            sourceId=src.id,
            baseUrl=web.base_url,
            fetchStrategy=web.fetch_strategy,
            currentVersionId=src.current_version_id,
            currentVersionNumber=current_ver_num,
            latestTestOk=latest_run.ok if latest_run is not None else None,
            communityOrigin=co_dict,
            createdAt=_iso(proj.created_at) or "",
            updatedAt=_iso(proj.updated_at) or "",
        )

    def _load_versions_in_session(
        self, session: Session, source_id: str, *, only_rule_set_id: str | None = None
    ) -> list[CloudRuleVersionSummary]:
        stmt = select(CloudRuleSet).where(CloudRuleSet.source_id == source_id)
        if only_rule_set_id is not None:
            stmt = stmt.where(CloudRuleSet.id == only_rule_set_id)
        rows = session.execute(stmt.order_by(CloudRuleSet.version.desc())).scalars().all()
        if not rows:
            return []
        all_for_source = session.execute(
            select(CloudRuleSet.id, CloudRuleSet.version).where(CloudRuleSet.source_id == source_id)
        ).all()
        ver_by_id = {rid: int(ver) for rid, ver in all_for_source}

        out: list[CloudRuleVersionSummary] = []
        for rs in rows:
            links = session.execute(
                select(CloudRuleSetSample, CloudPageSnapshot)
                .join(CloudPageSnapshot, CloudRuleSetSample.snapshot_id == CloudPageSnapshot.id)
                .where(CloudRuleSetSample.rule_set_id == rs.id)
            ).all()
            sample_refs = {ln.stage: _snapshot_to_dto(sn) for ln, sn in links}
            cp_links = session.execute(
                select(CloudRuleSetContentPage, CloudPageSnapshot)
                .join(CloudPageSnapshot, CloudRuleSetContentPage.snapshot_id == CloudPageSnapshot.id)
                .where(CloudRuleSetContentPage.rule_set_id == rs.id)
                .order_by(CloudRuleSetContentPage.page_index.asc())
            ).all()
            content_page_refs = [_snapshot_to_dto(sn, requested_url=cp.requested_url) for cp, sn in cp_links]
            prov = session.get(CloudRuleSetProvenance, rs.id)
            prov_dto = None
            if prov is not None:
                prov_dto = CloudProvenanceDto(
                    sourceRepairId=prov.source_repair_id,
                    restoredFromVersionId=prov.restored_from_version_id,
                    restoredFromVersion=(
                        ver_by_id.get(prov.restored_from_version_id) if prov.restored_from_version_id else None
                    ),
                    changeSummary=prov.change_summary,
                    createdAt=_iso(prov.created_at) or "",
                )
            out.append(
                CloudRuleVersionSummary(
                    ruleSetId=rs.id,
                    ownerId=rs.owner_id,
                    sourceId=rs.source_id,
                    version=rs.version,
                    schemaVersion=rs.schema_version,
                    specSha256=rs.spec_sha256,
                    parentVersionId=rs.parent_version_id,
                    origin=rs.origin,
                    spec=json.loads(rs.spec_json),
                    sampleRefs=sample_refs,
                    contentPageRefs=content_page_refs,
                    provenance=prov_dto,
                    createdAt=_iso(rs.created_at) or "",
                )
            )
        return out

    def _test_run_to_dto(self, session: Session, run: CloudTestRun) -> CloudTestRunResponse:
        res_rows = session.execute(
            select(CloudTestResult).where(CloudTestResult.test_run_id == run.id)
        ).scalars().all()
        stages: dict[StageName, CloudStageResultDto] = {}
        for res in res_rows:
            stages[res.stage] = CloudStageResultDto(  # type: ignore[index]
                stage=res.stage,  # type: ignore[arg-type]
                ok=res.ok,
                matchCount=res.match_count,
                missingFields=json.loads(res.missing_fields_json),
                extracted=json.loads(res.extracted_summary_json) if res.extracted_summary_json else None,
                diagnostics=[Diagnostic.model_validate(d) for d in json.loads(res.diagnostics_json)],
                sampleSummary=json.loads(res.sample_summary_json),
                durationMs=res.duration_ms,
            )
        pg_row = session.get(CloudTestRunPagination, run.id)
        content_verification_scope: ContentVerificationScope | None = None
        content_page_refs: list[CloudSnapshotSummary] = []
        if pg_row is not None:
            content_verification_scope = pg_row.content_verification_scope  # type: ignore[assignment]
            if pg_row.content_page_refs_json:
                content_page_refs = [
                    CloudSnapshotSummary.model_validate(item) for item in json.loads(pg_row.content_page_refs_json)
                ]
            if pg_row.content_pagination_json and "content" in stages:
                stages["content"].pagination = ContentPaginationReport.model_validate(
                    json.loads(pg_row.content_pagination_json)
                )
        return CloudTestRunResponse(
            testRunId=run.id,
            ownerId=run.owner_id,
            projectId=run.project_id,
            sourceId=run.source_id,
            ruleSetId=run.rule_set_id,
            jobId=run.job_id,
            keyword=run.keyword,
            renderedSearchUrl=run.rendered_search_url,
            specSha256=run.spec_sha256,
            samplesFingerprint=run.samples_fingerprint,
            assertions=json.loads(run.assertions_json) if run.assertions_json else None,
            ok=run.ok,
            diagnostics=[Diagnostic.model_validate(d) for d in json.loads(run.diagnostics_json)],
            stages=stages,
            contentPageRefs=content_page_refs,
            contentVerificationScope=content_verification_scope,
            durationMs=run.duration_ms,
            createdAt=_iso(run.created_at) or "",
        )

    def _export_to_dto(
        self,
        rec: CloudExportRecord,
        *,
        include_content: bool = True,
        override_content: str | None = None,
    ) -> CloudExportResponse:
        content = override_content or ""
        if include_content and override_content is None:
            raw = self._storage.get_bytes(
                rec.storage_key,
                expected_owner_id=rec.owner_id,
                expected_project_id=rec.project_id,
                expected_sha256=rec.sha256,
                expected_byte_size=rec.byte_size,
            )
            content = raw.decode("utf-8")
        return CloudExportResponse(
            exportId=rec.id,
            ownerId=rec.owner_id,
            projectId=rec.project_id,
            sourceId=rec.source_id,
            ruleSetId=rec.rule_set_id,
            adapterId=rec.adapter_id,
            adapterVersion=rec.adapter_version,
            targetVersion=rec.target_version,
            filename=rec.filename,
            storageKey=rec.storage_key,
            sha256=rec.sha256,
            byteSize=rec.byte_size,
            content=content,
            warnings=[Diagnostic.model_validate(w) for w in json.loads(rec.warnings_json)],
            createdAt=_iso(rec.created_at) or "",
        )

    @staticmethod
    def _job_event_to_dto(ev: CloudJobEvent) -> CloudJobEventDto:
        return CloudJobEventDto(
            jobId=ev.job_id,
            seq=ev.seq,
            eventType=ev.event_type,
            status=ev.status,  # type: ignore[arg-type]
            progress=ev.progress,
            message=ev.message,
            data=json.loads(ev.data_json) if ev.data_json else {},
            createdAt=_iso(ev.created_at) or "",
        )

    def _job_to_dto(self, session: Session, job: CloudJob, *, deduplicated: bool = False) -> CloudJobResponse:
        events = session.execute(
            select(CloudJobEvent).where(CloudJobEvent.job_id == job.id).order_by(CloudJobEvent.seq.asc())
        ).scalars().all()
        event_dtos = [self._job_event_to_dto(e) for e in events]
        last_seq = event_dtos[-1].seq if event_dtos else 0
        return CloudJobResponse(
            jobId=job.id,
            ownerId=job.owner_id,
            projectId=job.project_id,
            operation=job.operation,
            status=job.status,  # type: ignore[arg-type]
            idempotencyKey=job.idempotency_key,
            deduplicated=deduplicated,
            stage=job.stage,
            progress=job.progress,
            message=job.message,
            result=json.loads(job.result_json) if job.result_json else None,
            errorCode=job.error_code,
            errorMessage=job.error_message,
            cancelRequested=job.cancel_requested,
            workerId=job.worker_id,
            attemptCount=job.attempt_count,
            maxAttempts=job.max_attempts,
            leaseExpiresAt=_iso(job.lease_expires_at),
            lastSeq=last_seq,
            events=event_dtos,
            createdAt=_iso(job.created_at) or "",
            startedAt=_iso(job.started_at),
            finishedAt=_iso(job.finished_at),
            updatedAt=_iso(job.updated_at) or "",
        )

    @staticmethod
    def _append_job_event_in_session(
        session: Session,
        job: CloudJob,
        *,
        event_type: str,
        status: str,
        progress: int,
        message: str,
        data: dict[str, Any] | None = None,
        now: datetime | None = None,
    ) -> CloudJobEvent:
        ts = now or _utc_now()
        max_seq = session.execute(
            select(func.coalesce(func.max(CloudJobEvent.seq), 0)).where(CloudJobEvent.job_id == job.id)
        ).scalar_one()
        ev = CloudJobEvent(
            id=str(uuid.uuid4()),
            job_id=job.id,
            seq=int(max_seq) + 1,
            event_type=event_type,
            status=status,
            progress=progress,
            message=message,
            data_json=json.dumps(data or {}, ensure_ascii=False),
            created_at=ts,
        )
        session.add(ev)
        session.flush()
        return ev
