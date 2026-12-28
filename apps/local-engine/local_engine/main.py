"""FastAPI Local Engine entrypoint with security boundaries, minimal P0 routes, and same-origin SPA."""

from __future__ import annotations

import hashlib
import json
import mimetypes
import ssl
import uuid
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any, Literal

from fastapi import Depends, FastAPI, Header, HTTPException, Query, Request, Response as FastApiResponse
from fastapi.exceptions import RequestValidationError
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, Response, StreamingResponse
from pydantic import BaseModel, ConfigDict, Field

from adapters.base import AdapterCapabilities, AdapterCheckResult, AdapterExportError, ExportArtifact, build_default_registry
from core.rule_engines import SampleFormat
from core.runner import ContentPaginationReport, PageSample, StageName, TocPaginationReport, test_stage
from core.source_spec import Diagnostic, SourceSpec, ValidationResult, validate_source

from .ai import (
    ConnectionValidationResult,
    CredentialStoreStatus,
    ManagedCredentialStore,
    ProviderKindInfo,
    ProviderRouter,
)
from .backup_schemas import (
    BackupSampleOption,
    ProjectBackupRequest,
    ProjectBackupResponse,
    ProjectRestoreConfirmRequest,
    ProjectRestorePreviewRequest,
    ProjectRestorePreviewResponse,
    ProjectRestoreResponse,
)
from .browser_profile import DedicatedProfileManager, InteractiveBrowserManager
from .config import EngineConfig, ensure_data_layout
from .db.session import create_session_factory, create_sqlite_engine, run_migrations
from .fetcher import DynamicBrowserFetcher, HttpFetcher
from .schemas import (
    AcquisitionPolicyCapabilities,
    AdapterCapabilitiesResponse,
    AdapterCheckRequest,
    AnalyzeWebsiteRequest,
    ApplyCandidateRequest,
    ApplyRepairRequest,
    ApplyRepairResponse,
    AutoCaptureContentPagesRequest,
    AutoCaptureContentPagesResponse,
    AutoCaptureTocPagesRequest,
    AutoCaptureTocPagesResponse,
    CaptureSearchRequest,
    CaptureSnapshotRequest,
    CaptureSnapshotResponse,
    ClearWebsiteProfileRequest,
    ClearWebsiteProfileResponse,
    CloseWebsiteProfileResponse,
    CommunityImportConfirmRequest,
    CommunityImportFileConfirmRequest,
    CommunityImportFilePreviewRequest,
    CommunityImportPreviewRequest,
    CommunityImportPreviewResponse,
    CommunityUpdateCompareRequest,
    CommunityUpdateCompareResponse,
    CreateProjectRequest,
    CreateRuleVersionRequest,
    DeleteContentPageRequest,
    DeleteTocPageRequest,
    ExportRecordResponse,
    GenerateCandidateRequest,
    GenerateCandidateResponse,
    GenerateSubmissionPackageRequest,
    JobResponse,
    LaunchWebsiteProfileRequest,
    LaunchWebsiteProfileResponse,
    LegadoImportCreateRequest,
    LegadoImportCreateResponse,
    LegadoImportPreviewRequest,
    LegadoImportPreviewResponse,
    ModelCallHistoryResponse,
    PreviewGeneratePayloadRequest,
    PreviewGeneratePayloadResponse,
    PreviewRepairPayloadRequest,
    PreviewRepairPayloadResponse,
    PreviewSubmissionPackageRequest,
    PreviewSubmissionPackageResponse,
    ProjectDetailResponse,
    ProjectSummary,
    ProviderSummaryResponse,
    RepairRunResponse,
    RollbackRuleVersionRequest,
    RollbackVersionResponse,
    RotateCredentialRequest,
    RuleCandidateResponse,
    RuleVersionSummary,
    RunChainTestRequest,
    RunTestCaseRequest,
    SaveTestCaseRequest,
    SetCredentialStoreModeRequest,
    SnapshotContentResponse,
    SnapshotDomTreeResponse,
    SourceExportRequest,
    StageDebugRequest,
    StageDebugResponse,
    StartAiGenerateJobRequest,
    StartCaptureJobRequest,
    StartRepairJobRequest,
    StartRepairRequest,
    SubmissionPackageResponse,
    TaskBindingResponse,
    TestCaseResponse,
    TestExploreRequest,
    TestExploreResponse,
    TestRunResponse,
    UpdateProjectRequest,
    UpdateTestCaseRequest,
    UpsertBindingRequest,
    UpsertProviderRequest,
    VersionCompareResponse,
    WebsiteProfileStatusResponse,
)
from .security import (
    ApiErrorDetail,
    ApiErrorEnvelope,
    EngineAppError,
    PairingManager,
    SessionManager,
    SessionRecord,
    TargetUrlPolicy,
    build_allowed_hosts,
    build_same_origins,
    sanitize_diagnostic_value,
    sanitize_text_urls,
)
from .services import JobManager, WorkbenchService
from .services.project_backup import (
    MAX_BACKUP_BYTES,
    RESTORE_CONFIRM_PATH,
    RESTORE_PREVIEW_PATH,
    ProjectBackupService,
)
from .services.snapshot_retention import SnapshotCleanupScheduler, SnapshotRetentionService
from .snapshot_retention_schemas import (
    SnapshotCleanupConfirmRequest,
    SnapshotCleanupPreview,
    SnapshotCleanupResult,
    SnapshotRetentionSettings,
)


class HealthResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")

    status: Literal["ok"] = "ok"
    apiVersion: Literal["1"] = "1"


class SessionTokenResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")

    token: str
    mode: Literal["same-origin", "paired-cross-origin"]
    origin: str
    expiresInSeconds: int | None = None


class PairRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    code: str = Field(min_length=1, max_length=128)


class CapabilitiesResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")

    apiVersion: Literal["1"] = "1"
    mode: str
    features: list[str]
    adapters: list[AdapterCapabilities]
    acquisitionPolicy: AcquisitionPolicyCapabilities


class ValidateRuleRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    spec: dict[str, Any]


class PreviewContinuationSample(BaseModel):
    model_config = ConfigDict(extra="forbid")

    pageUrl: str
    html: str
    sampleFormat: SampleFormat | None = None
    requestedUrl: str | None = None
    sha256: str | None = None
    byteSize: int | None = None


class PreviewRuleRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    spec: dict[str, Any] | None = None
    stage: StageName
    pageUrl: str | None = None
    html: str | None = None
    sampleFormat: SampleFormat | None = None
    sha256: str | None = None
    byteSize: int | None = None
    projectId: str | None = None
    ruleSetId: str | None = None
    tocSample: PreviewContinuationSample | None = None
    continuationSamples: list[PreviewContinuationSample] | None = None
    tocContinuationSamples: list[PreviewContinuationSample] | None = None
    stopUrls: list[str] | None = None


class PreviewRuleResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")

    ok: bool
    stage: StageName
    matchCount: int
    missingFields: list[str]
    extracted: dict[str, Any] | list[dict[str, Any]] | None = None
    diagnostics: list[Diagnostic]
    sampleSummary: dict[str, Any]
    pagination: ContentPaginationReport | None = None
    tocPagination: TocPaginationReport | None = None


class ExportRuleRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    spec: dict[str, Any]
    targetVersion: str = "3.26101819"


def _error_response(
    *,
    status_code: int,
    code: str,
    message: str,
    request_id: str,
    field_path: str | None = None,
    step: str | None = None,
    category: str | None = None,
    recovery_hint: str | None = None,
    details: dict[str, Any] | None = None,
    headers: dict[str, str] | None = None,
) -> JSONResponse:
    detail = ApiErrorDetail(
        code=code,
        message=message,
        fieldPath=field_path,
        requestId=request_id,
        step=step,
        category=category,
        recoveryHint=recovery_hint,
        details=details,
    )
    envelope = ApiErrorEnvelope(error=detail)
    return JSONResponse(
        status_code=status_code,
        content=envelope.model_dump(exclude_none=True),
        headers=headers,
    )


def create_app(config: EngineConfig | None = None) -> FastAPI:
    cfg = config or EngineConfig()
    layout = ensure_data_layout(cfg.data_dir)

    session_manager = SessionManager()
    pairing_manager = PairingManager(default_ttl_seconds=cfg.pairing_ttl_seconds)
    if cfg.runtime_mode == "production":
        target_policy = TargetUrlPolicy.for_production()
    else:
        target_policy = TargetUrlPolicy.for_controlled_test(cfg.allowed_fetch_hosts)

    adapter_registry = build_default_registry()
    profile_manager = DedicatedProfileManager(cfg.data_dir, browser_channel=cfg.browser_channel)

    tls_verify: bool | ssl.SSLContext = True
    ignore_https_errors = False
    if cfg.runtime_mode == "controlled_test" and cfg.controlled_test_ca_file is not None:
        tls_verify = ssl.create_default_context(cafile=str(cfg.controlled_test_ca_file))
        ignore_https_errors = True

    http_fetcher = HttpFetcher(
        target_policy,
        max_bytes=cfg.max_fetch_bytes,
        timeout_seconds=cfg.default_fetch_timeout_seconds,
        max_redirects=cfg.max_fetch_redirects,
        tls_verify=tls_verify,
    )
    dynamic_fetcher = DynamicBrowserFetcher(
        target_policy,
        profile_manager,
        max_bytes=cfg.max_fetch_bytes,
        timeout_seconds=cfg.default_fetch_timeout_seconds,
        controlled_test_only=True,
        ignore_https_errors=ignore_https_errors,
    )
    interactive_browser = InteractiveBrowserManager(
        profile_manager,
        target_policy,
        runtime_mode=cfg.runtime_mode,
        controlled_test_only=True,
        timeout_seconds=cfg.default_fetch_timeout_seconds,
        ignore_https_errors=ignore_https_errors,
    )

    db_path = layout["db"] / "studio.db"
    run_migrations(db_path)
    db_engine = create_sqlite_engine(db_path)
    session_factory = create_session_factory(db_engine)
    cred_namespace = (
        cfg.credential_namespace.strip()
        if cfg.credential_namespace and cfg.credential_namespace.strip()
        else f"BookSourceStudio:{hashlib.sha256(str(layout['root']).encode('utf-8')).hexdigest()[:12]}"
    )
    credential_store = ManagedCredentialStore(
        backend_preference=cfg.credential_backend,
        namespace=cred_namespace,
        state_path=layout["db"] / "credential_state.json",
    )
    ai_provider = ProviderRouter(credential_store)
    workbench_service = WorkbenchService(
        session_factory=session_factory,
        snapshots_dir=layout["snapshots"],
        exports_dir=layout["exports"],
        http_fetcher=http_fetcher,
        dynamic_fetcher=dynamic_fetcher,
        profile_manager=profile_manager,
        interactive_browser=interactive_browser,
        adapter_registry=adapter_registry,
        credential_store=credential_store,
        ai_provider=ai_provider,
        max_upload_bytes=cfg.max_upload_bytes,
    )
    project_backup = ProjectBackupService(db_path, layout["snapshots"], session_factory, credential_store, ai_provider)
    snapshot_retention = SnapshotRetentionService(session_factory, layout["snapshots"])
    snapshot_cleanup_scheduler = SnapshotCleanupScheduler(
        snapshot_retention,
        enabled=cfg.snapshot_cleanup_enabled,
        interval_seconds=cfg.snapshot_cleanup_interval_seconds,
    )
    job_manager = JobManager(
        session_factory=session_factory,
        workbench_service=workbench_service,
    )
    job_manager.recover_interrupted_jobs()

    allowed_hosts = build_allowed_hosts(cfg.host, cfg.port)
    same_origins = build_same_origins(cfg.host, cfg.port)
    allowed_cross_origins = set(cfg.allowed_cross_origins)

    @asynccontextmanager
    async def lifespan(_app: FastAPI):
        snapshot_cleanup_scheduler.start()
        try:
            yield
        finally:
            snapshot_cleanup_scheduler.stop()
            await job_manager.shutdown()
            await interactive_browser.shutdown()
            session_manager.revoke_all()
            db_engine.dispose()

    app = FastAPI(
        title="BookSource Studio Local Engine",
        version="0.1.0",
        lifespan=lifespan,
        responses={
            401: {"model": ApiErrorEnvelope},
            403: {"model": ApiErrorEnvelope},
            404: {"model": ApiErrorEnvelope},
            409: {"model": ApiErrorEnvelope},
            413: {"model": ApiErrorEnvelope},
            422: {"model": ApiErrorEnvelope},
            502: {"model": ApiErrorEnvelope},
            504: {"model": ApiErrorEnvelope},
        },
    )
    app.state.config = cfg
    app.state.session_manager = session_manager
    app.state.pairing_manager = pairing_manager
    app.state.target_policy = target_policy
    app.state.adapter_registry = adapter_registry
    app.state.profile_manager = profile_manager
    app.state.interactive_browser = interactive_browser
    app.state.same_origins = same_origins
    app.state.db_engine = db_engine
    app.state.session_factory = session_factory
    app.state.credential_store = credential_store
    app.state.ai_provider = ai_provider
    app.state.workbench_service = workbench_service
    app.state.snapshot_retention = snapshot_retention
    app.state.snapshot_cleanup_scheduler = snapshot_cleanup_scheduler
    app.state.job_manager = job_manager

    def _cors_headers_for(origin: str | None, request_pna: bool = False) -> dict[str, str]:
        if origin and origin in allowed_cross_origins:
            headers = {
                "Access-Control-Allow-Origin": origin,
                "Access-Control-Allow-Methods": "GET, POST, PUT, PATCH, DELETE, OPTIONS",
                "Access-Control-Allow-Headers": "Authorization, Content-Type, Last-Event-ID",
                "Vary": "Origin",
            }
            if request_pna:
                headers["Access-Control-Allow-Private-Network"] = "true"
            return headers
        return {"Vary": "Origin"}

    @app.middleware("http")
    async def security_boundary_middleware(request: Request, call_next):
        request_id = str(uuid.uuid4())
        request.state.request_id = request_id

        host_header = (request.headers.get("host") or "").strip().lower()
        if host_header not in allowed_hosts:
            return _error_response(
                status_code=403,
                code="INVALID_HOST",
                message=f"Host header '{host_header}' is not allowed for loopback engine.",
                request_id=request_id,
            )

        origin = request.headers.get("origin")
        if origin is not None:
            origin = origin.strip().rstrip("/")

        is_api = request.url.path.startswith("/api/")

        if request.method == "OPTIONS" and is_api:
            req_pna = request.headers.get("access-control-request-private-network", "").lower() == "true"
            if origin and (origin in allowed_cross_origins or origin in same_origins):
                return Response(
                    status_code=204,
                    headers=_cors_headers_for(origin, request_pna=req_pna),
                )
            return _error_response(
                status_code=403,
                code="ORIGIN_NOT_ALLOWED",
                message=f"Preflight Origin '{origin}' is not allowed.",
                request_id=request_id,
            )

        if is_api and request.method in ("POST", "PUT", "PATCH", "DELETE"):
            if not origin:
                return _error_response(
                    status_code=403,
                    code="ORIGIN_REQUIRED",
                    message="Write requests require an explicit Origin header.",
                    request_id=request_id,
                )
            if origin not in same_origins and origin not in allowed_cross_origins:
                return _error_response(
                    status_code=403,
                    code="ORIGIN_NOT_ALLOWED",
                    message=f"Origin '{origin}' is not allowed.",
                    request_id=request_id,
                )

        if is_api and origin is not None:
            if origin not in same_origins and origin not in allowed_cross_origins:
                return _error_response(
                    status_code=403,
                    code="ORIGIN_NOT_ALLOWED",
                    message=f"Origin '{origin}' is not allowed.",
                    request_id=request_id,
                )

        if is_api and request.method in ("POST", "PUT", "PATCH"):
            is_restore = request.url.path in (RESTORE_PREVIEW_PATH, RESTORE_CONFIRM_PATH)
            upload_limit = MAX_BACKUP_BYTES if is_restore else cfg.max_upload_bytes
            limit_name = "backup upload limit" if is_restore else "max_upload_bytes"
            content_length = request.headers.get("content-length")
            if content_length and int(content_length) > upload_limit:
                return _error_response(
                    status_code=413,
                    code="PAYLOAD_TOO_LARGE",
                    message=f"Request body exceeds {limit_name} ({upload_limit}).",
                    request_id=request_id,
                    headers=_cors_headers_for(origin),
                )
            raw_body = await request.body()
            if len(raw_body) > upload_limit:
                return _error_response(
                    status_code=413,
                    code="PAYLOAD_TOO_LARGE",
                    message=f"Request body ({len(raw_body)} bytes) exceeds {limit_name} ({upload_limit}).",
                    request_id=request_id,
                    headers=_cors_headers_for(origin),
                )

        response = await call_next(request)
        if origin and origin in allowed_cross_origins:
            for k, v in _cors_headers_for(origin).items():
                response.headers[k] = v
        response.headers["X-Request-Id"] = request_id
        response.headers["X-Content-Type-Options"] = "nosniff"
        return response

    @app.exception_handler(EngineAppError)
    async def handle_engine_error(request: Request, exc: EngineAppError):
        origin = (request.headers.get("origin") or "").strip().rstrip("/") or None
        is_acq_or_profile = exc.step is not None or exc.category is not None
        raw_msg = sanitize_text_urls(exc.message) if is_acq_or_profile else exc.message
        msg = ai_provider.redact(raw_msg)
        raw_hint = sanitize_text_urls(exc.recovery_hint) if (is_acq_or_profile and exc.recovery_hint) else exc.recovery_hint
        hint = ai_provider.redact(raw_hint) if raw_hint else raw_hint
        details = sanitize_diagnostic_value(exc.details) if (is_acq_or_profile and exc.details is not None) else exc.details
        return _error_response(
            status_code=exc.status_code,
            code=exc.code,
            message=msg,
            field_path=exc.field_path,
            step=exc.step,
            category=exc.category,
            recovery_hint=hint,
            details=details,
            request_id=getattr(request.state, "request_id", str(uuid.uuid4())),
            headers=_cors_headers_for(origin),
        )

    @app.exception_handler(RequestValidationError)
    async def handle_validation_error(request: Request, exc: RequestValidationError):
        origin = (request.headers.get("origin") or "").strip().rstrip("/") or None
        first_err = exc.errors()[0] if exc.errors() else {}
        field_path = ".".join(str(p) for p in first_err.get("loc", ())) or None
        return _error_response(
            status_code=422,
            code="REQUEST_VALIDATION_ERROR",
            message=sanitize_text_urls(str(first_err.get("msg", "Invalid request payload."))),
            field_path=field_path,
            request_id=getattr(request.state, "request_id", str(uuid.uuid4())),
            headers=_cors_headers_for(origin),
        )

    @app.exception_handler(HTTPException)
    async def handle_http_exception(request: Request, exc: HTTPException):
        origin = (request.headers.get("origin") or "").strip().rstrip("/") or None
        return _error_response(
            status_code=exc.status_code,
            code=f"HTTP_{exc.status_code}",
            message=str(exc.detail),
            request_id=getattr(request.state, "request_id", str(uuid.uuid4())),
            headers=_cors_headers_for(origin),
        )

    def require_session(
        request: Request,
        authorization: str | None = Header(default=None),
    ) -> SessionRecord:
        origin = request.headers.get("origin")
        if origin is not None:
            origin = origin.strip().rstrip("/")
        return session_manager.authenticate(authorization, origin)

    @app.get("/api/v1/system/health", response_model=HealthResponse, tags=["system"])
    async def system_health() -> HealthResponse:
        return HealthResponse()

    @app.post("/api/v1/system/local-session", response_model=SessionTokenResponse, tags=["system"])
    async def create_local_session(request: Request) -> SessionTokenResponse:
        origin = (request.headers.get("origin") or "").strip().rstrip("/")
        if origin not in same_origins:
            raise EngineAppError(
                403,
                "SAME_ORIGIN_REQUIRED",
                "Local session bootstrap is only permitted from the same-origin workbench.",
            )
        sec_fetch_site = request.headers.get("sec-fetch-site")
        if sec_fetch_site and sec_fetch_site not in ("same-origin", "none"):
            raise EngineAppError(
                403,
                "CROSS_SITE_BOOTSTRAP_FORBIDDEN",
                f"Rejected local-session request with Sec-Fetch-Site='{sec_fetch_site}'.",
            )
        record = session_manager.issue(origin=origin, mode="same-origin")
        return SessionTokenResponse(token=record.token, mode="same-origin", origin=record.origin)

    @app.post("/api/v1/system/pair", response_model=SessionTokenResponse, tags=["system"])
    async def pair_cross_origin(body: PairRequest, request: Request) -> SessionTokenResponse:
        origin = (request.headers.get("origin") or "").strip().rstrip("/")
        if origin not in allowed_cross_origins:
            raise EngineAppError(
                403,
                "ORIGIN_NOT_ALLOWED",
                f"Cross-origin pairing is not permitted for Origin '{origin}'.",
            )
        pairing_manager.redeem(body.code)
        ttl = cfg.pairing_ttl_seconds
        record = session_manager.issue(origin=origin, mode="paired-cross-origin", ttl_seconds=ttl)
        return SessionTokenResponse(
            token=record.token,
            mode="paired-cross-origin",
            origin=record.origin,
            expiresInSeconds=ttl,
        )

    @app.get("/api/v1/system/capabilities", response_model=CapabilitiesResponse, tags=["system"])
    async def system_capabilities(session: SessionRecord = Depends(require_session)) -> CapabilitiesResponse:
        allowed_hosts_list = sorted(target_policy.allowed_fetch_hosts)
        dynamic_enabled = cfg.runtime_mode == "controlled_test" and bool(allowed_hosts_list)
        return CapabilitiesResponse(
            mode=session.mode,
            features=[
                "same-origin-workbench",
                "dedicated-playwright-profile",
                "dynamic-fetch-controlled-test-only",
                "interactive-browser-controlled-test-only",
                "profile-lifecycle-management",
                "sourcespec-v1",
                "legado-3-export",
                "safe-rule-preview",
                "novel-mvp-persistence",
                "heuristic-candidates",
                "manual-openai-compatible-provider",
                "multi-protocol-ai-providers",
                "windows-credential-manager",
                "code-novel-reader-export",
                "debug-inspector",
                "version-compare",
                "queryable-jobs-sse",
                "model-review-and-repair",
                "version-rollback",
                "static-community-catalog",
                "community-submission-and-import",
                "local-project-backup-restore",
                "local-snapshot-retention",
                "local-test-cases",
                "content-pagination",
                "toc-pagination",
                "book-url-3stage-chain",
                "legado-explore-export",
                "cross-origin-search",
                "post-form-search",
                "gbk-encoding",
                "bound-post-request-evidence",
                "legado-get-only-declarative-search",
            ],
            adapters=adapter_registry.list_capabilities(),
            acquisitionPolicy=AcquisitionPolicyCapabilities(
                runtimeMode=cfg.runtime_mode,
                httpProductionEnforced=True,
                httpGuarantees=[
                    "默认强制公网 unicast IP 校验（拒绝回环、内网、链路本地与 198.18.0.0/15 等保留段）",
                    "PolicyEnforcingNetworkBackend 将实际 TCP 连接固定到已校验 IP，防止 DNS 重绑定",
                    "禁用跟随环境变量代理（trust_env=False），禁止自动跟随未校验跳转，重定向每跳复检",
                    "按阶段执行来源白名单（详情/目录/正文严格同源；搜索默认同源，仅显式声明 search.allowedOrigin 时放行该搜索源）并在发起连接前拦截未声明第三方来源",
                    "显式执行 POST 重定向语义：301/302/303 切换为 GET 并丢弃请求体与 Content-Type；307/308 保持 POST 与原始表单请求体",
                    "搜索快照持久化绑定请求方法、POST 表单请求体 SHA-256 摘要与仅含 origin 的脱敏重定向轨迹（manual 粘贴不伪造请求/跳转证据），供四段联测重放与 Code Novel Reader 兼容性校验使用",
                    "默认启用 TLS 证书校验（tls_verify=True）并执行统一超时与响应体积上限，支持显式 UTF-8 / GBK (gb18030) 解码；Legado 3.26101819 声明式搜索导出仅支持 GET（UTF-8/GBK），POST 表单搜索仅面向 Code Novel Reader 导出",
                ],
                dynamicFetchScope="controlled-test-only",
                interactiveBrowserScope="controlled-test-only",
                dynamicFetchEnabled=dynamic_enabled,
                interactiveBrowserEnabled=dynamic_enabled,
                allowedTestHosts=allowed_hosts_list,
                playwrightBoundaryNotes=[
                    "Playwright 动态采集与交互专用浏览器仅在 runtime_mode='controlled_test' 且显式配置 allowed_fetch_hosts 时放行白名单目标。",
                    "context.route('**/*', ...) 可拦截主文档初始请求与 HTTP(S) 子资源；在 route.continue_() 后无法可靠拦截服务端 3xx 跳转本身，因此导航完成及 frame 跳转后会复检最终 URL 并拒绝保存未放行跳转结果。",
                    "Playwright 浏览器进程内仍可能存在底层非 HTTP 或独立 DNS 通道，故生产模式下保持关闭，推荐通过 HTTP 采集或人工粘贴/上传 HTML。",
                ],
            ),
        )

    @app.post("/api/v1/rules/validate", response_model=ValidationResult, tags=["rules"])
    async def validate_rule_endpoint(
        body: ValidateRuleRequest,
        _session: SessionRecord = Depends(require_session),
    ) -> ValidationResult:
        return validate_source(body.spec)

    @app.post("/api/v1/rules/explore/test", response_model=TestExploreResponse, tags=["rules"])
    async def test_explore_endpoint(
        body: TestExploreRequest,
        _session: SessionRecord = Depends(require_session),
    ) -> TestExploreResponse:
        return workbench_service.test_explore(body)

    @app.post("/api/v1/rules/preview", response_model=PreviewRuleResponse, tags=["rules"])
    async def preview_rule_endpoint(
        body: PreviewRuleRequest,
        _session: SessionRecord = Depends(require_session),
    ) -> PreviewRuleResponse:
        result = workbench_service.preview_rule(
            spec_raw=body.spec,
            stage=body.stage,
            page_url=body.pageUrl,
            html=body.html,
            sample_format=body.sampleFormat,
            sha256=body.sha256,
            byte_size=body.byteSize,
            project_id=body.projectId,
            rule_set_id=body.ruleSetId,
            toc_sample=body.tocSample.model_dump() if body.tocSample else None,
            continuation_samples=[c.model_dump() for c in body.continuationSamples]
            if body.continuationSamples is not None
            else None,
            toc_continuation_samples=[c.model_dump() for c in body.tocContinuationSamples]
            if body.tocContinuationSamples is not None
            else None,
            stop_urls=body.stopUrls,
        )
        return PreviewRuleResponse(
            ok=result.ok,
            stage=result.stage,
            matchCount=result.matchCount,
            missingFields=result.missingFields,
            extracted=result.extracted,
            diagnostics=result.diagnostics,
            sampleSummary=result.sampleSummary,
            pagination=result.pagination,
            tocPagination=result.tocPagination,
        )

    @app.post("/api/v1/adapters/{adapter_id}/export", response_model=ExportArtifact, tags=["adapters"])
    async def export_source_endpoint(
        adapter_id: str,
        body: ExportRuleRequest,
        _session: SessionRecord = Depends(require_session),
    ) -> ExportArtifact:
        adapter = adapter_registry.get(adapter_id)
        if adapter is None:
            raise EngineAppError(404, "ADAPTER_NOT_FOUND", f"Adapter '{adapter_id}' is not registered.")

        validation = validate_source(body.spec)
        if not validation.valid or validation.spec is None:
            first = validation.diagnostics[0] if validation.diagnostics else None
            raise EngineAppError(
                422,
                first.code if first else "INVALID_SOURCE_SPEC",
                first.message if first else "SourceSpec failed validation.",
                field_path=first.fieldPath if first else "spec",
            )
        try:
            return adapter.export(validation.spec, body.targetVersion)
        except AdapterExportError as exc:
            first = exc.check_result.diagnostics[0] if exc.check_result.diagnostics else None
            raise EngineAppError(
                422,
                first.code if first else "ADAPTER_INCOMPATIBLE",
                first.message if first else str(exc),
                field_path=first.fieldPath if first else None,
            ) from exc

    # ---- P1 Projects, Snapshots, Tests, Versions, Exports, AI & Candidates ----

    @app.post("/api/v1/projects", response_model=ProjectDetailResponse, status_code=201, tags=["projects"])
    async def create_project_endpoint(
        body: CreateProjectRequest,
        _session: SessionRecord = Depends(require_session),
    ) -> ProjectDetailResponse:
        return workbench_service.create_project(body)

    @app.get("/api/v1/projects", response_model=list[ProjectSummary], tags=["projects"])
    async def list_projects_endpoint(
        _session: SessionRecord = Depends(require_session),
    ) -> list[ProjectSummary]:
        return workbench_service.list_projects()

    @app.get("/api/v1/projects/{project_id}", response_model=ProjectDetailResponse, tags=["projects"])
    async def get_project_endpoint(
        project_id: str,
        _session: SessionRecord = Depends(require_session),
    ) -> ProjectDetailResponse:
        return workbench_service.get_project_detail(project_id)

    @app.patch("/api/v1/projects/{project_id}", response_model=ProjectDetailResponse, tags=["projects"])
    async def update_project_endpoint(
        project_id: str,
        body: UpdateProjectRequest,
        _session: SessionRecord = Depends(require_session),
    ) -> ProjectDetailResponse:
        return workbench_service.update_project(project_id, body)

    @app.get("/api/v1/projects/{project_id}/backup/samples", response_model=list[BackupSampleOption], tags=["backup"])
    def list_backup_samples(project_id: str, _session: SessionRecord = Depends(require_session)) -> list[BackupSampleOption]:
        return project_backup.list_samples(project_id)

    @app.post("/api/v1/projects/{project_id}/backup", response_model=ProjectBackupResponse, tags=["backup"])
    def prepare_project_backup(
        project_id: str, body: ProjectBackupRequest, _session: SessionRecord = Depends(require_session),
    ) -> ProjectBackupResponse:
        with snapshot_retention.using_project(project_id):
            return project_backup.export(project_id, [str(snapshot_id) for snapshot_id in body.snapshotIds])

    @app.post(RESTORE_PREVIEW_PATH, response_model=ProjectRestorePreviewResponse, tags=["backup"])
    def preview_project_restore(
        body: ProjectRestorePreviewRequest, session: SessionRecord = Depends(require_session),
    ) -> ProjectRestorePreviewResponse:
        return project_backup.preview(body.package, session.token)

    @app.post(RESTORE_CONFIRM_PATH, response_model=ProjectRestoreResponse, tags=["backup"])
    def confirm_project_restore(
        body: ProjectRestoreConfirmRequest, session: SessionRecord = Depends(require_session),
    ) -> ProjectRestoreResponse:
        return project_backup.confirm(body.package, body.targetProjectId, body.previewToken, session.token)

    @app.get("/api/v1/projects/{project_id}/snapshot-retention", response_model=SnapshotRetentionSettings, tags=["snapshots"])
    def get_snapshot_retention(
        project_id: str, _session: SessionRecord = Depends(require_session),
    ) -> SnapshotRetentionSettings:
        return snapshot_retention.get_settings(project_id)

    @app.put("/api/v1/projects/{project_id}/snapshot-retention", response_model=SnapshotRetentionSettings, tags=["snapshots"])
    def save_snapshot_retention(
        project_id: str, body: SnapshotRetentionSettings, _session: SessionRecord = Depends(require_session),
    ) -> SnapshotRetentionSettings:
        return snapshot_retention.save_settings(project_id, body.retentionDays)

    @app.post("/api/v1/projects/{project_id}/snapshot-cleanup/preview", response_model=SnapshotCleanupPreview, tags=["snapshots"])
    def preview_snapshot_cleanup(
        project_id: str, session: SessionRecord = Depends(require_session),
    ) -> SnapshotCleanupPreview:
        return snapshot_retention.preview(project_id, session.token)

    @app.post("/api/v1/projects/{project_id}/snapshot-cleanup/confirm", response_model=SnapshotCleanupResult, tags=["snapshots"])
    def confirm_snapshot_cleanup(
        project_id: str, body: SnapshotCleanupConfirmRequest, session: SessionRecord = Depends(require_session),
    ) -> SnapshotCleanupResult:
        return snapshot_retention.confirm(project_id, session.token, body.previewId)

    @app.post("/api/v1/websites/{website_id}/capture", response_model=CaptureSnapshotResponse, tags=["snapshots"])
    async def capture_snapshot_endpoint(
        website_id: str,
        body: CaptureSnapshotRequest,
        _session: SessionRecord = Depends(require_session),
    ) -> CaptureSnapshotResponse:
        return await workbench_service.capture_snapshot(website_id, body)

    @app.post(
        "/api/v1/websites/{website_id}/capture/search",
        response_model=CaptureSnapshotResponse,
        tags=["snapshots"],
    )
    async def capture_search_snapshot_endpoint(
        website_id: str,
        body: CaptureSearchRequest,
        _session: SessionRecord = Depends(require_session),
    ) -> CaptureSnapshotResponse:
        return await workbench_service.capture_search_snapshot(website_id, body)

    @app.get("/api/v1/websites/{website_id}/profile", response_model=WebsiteProfileStatusResponse, tags=["profiles"])
    async def get_website_profile_endpoint(
        website_id: str,
        _session: SessionRecord = Depends(require_session),
    ) -> WebsiteProfileStatusResponse:
        return await workbench_service.get_website_profile_status(website_id)

    @app.post(
        "/api/v1/websites/{website_id}/profile/launch",
        response_model=LaunchWebsiteProfileResponse,
        tags=["profiles"],
    )
    async def launch_website_profile_endpoint(
        website_id: str,
        body: LaunchWebsiteProfileRequest,
        _session: SessionRecord = Depends(require_session),
    ) -> LaunchWebsiteProfileResponse:
        return await workbench_service.launch_website_profile(website_id, body)

    @app.post(
        "/api/v1/websites/{website_id}/profile/close",
        response_model=CloseWebsiteProfileResponse,
        tags=["profiles"],
    )
    async def close_website_profile_endpoint(
        website_id: str,
        _session: SessionRecord = Depends(require_session),
    ) -> CloseWebsiteProfileResponse:
        return await workbench_service.close_website_profile(website_id)

    @app.post(
        "/api/v1/websites/{website_id}/profile/clear",
        response_model=ClearWebsiteProfileResponse,
        tags=["profiles"],
    )
    async def clear_website_profile_endpoint(
        website_id: str,
        body: ClearWebsiteProfileRequest,
        _session: SessionRecord = Depends(require_session),
    ) -> ClearWebsiteProfileResponse:
        return await workbench_service.clear_website_profile(website_id, body)

    @app.post(
        "/api/v1/websites/{website_id}/capture/content-pages",
        response_model=AutoCaptureContentPagesResponse,
        tags=["snapshots"],
    )
    async def auto_capture_content_pages_endpoint(
        website_id: str,
        body: AutoCaptureContentPagesRequest,
        _session: SessionRecord = Depends(require_session),
    ) -> AutoCaptureContentPagesResponse:
        with snapshot_retention.using_website(website_id):
            return await workbench_service.auto_capture_content_pages(website_id, body)

    @app.delete("/api/v1/projects/{project_id}/content-pages", response_model=ProjectDetailResponse, tags=["snapshots"])
    async def clear_content_pages_endpoint(
        project_id: str,
        body: DeleteContentPageRequest,
        _session: SessionRecord = Depends(require_session),
    ) -> ProjectDetailResponse:
        return workbench_service.remove_draft_content_page(
            project_id, None, expected_revision=body.expectedRevision
        )

    @app.delete(
        "/api/v1/projects/{project_id}/content-pages/{snapshot_id}",
        response_model=ProjectDetailResponse,
        tags=["snapshots"],
    )
    async def remove_content_page_endpoint(
        project_id: str,
        snapshot_id: str,
        body: DeleteContentPageRequest,
        _session: SessionRecord = Depends(require_session),
    ) -> ProjectDetailResponse:
        return workbench_service.remove_draft_content_page(
            project_id, snapshot_id, expected_revision=body.expectedRevision
        )

    @app.post(
        "/api/v1/websites/{website_id}/capture/toc-pages",
        response_model=AutoCaptureTocPagesResponse,
        tags=["snapshots"],
    )
    async def auto_capture_toc_pages_endpoint(
        website_id: str,
        body: AutoCaptureTocPagesRequest,
        _session: SessionRecord = Depends(require_session),
    ) -> AutoCaptureTocPagesResponse:
        with snapshot_retention.using_website(website_id):
            return await workbench_service.auto_capture_toc_pages(website_id, body)

    @app.delete("/api/v1/projects/{project_id}/toc-pages", response_model=ProjectDetailResponse, tags=["snapshots"])
    async def clear_toc_pages_endpoint(
        project_id: str,
        body: DeleteTocPageRequest,
        _session: SessionRecord = Depends(require_session),
    ) -> ProjectDetailResponse:
        return workbench_service.remove_draft_toc_page(
            project_id, None, expected_revision=body.expectedRevision
        )

    @app.delete(
        "/api/v1/projects/{project_id}/toc-pages/{snapshot_id}",
        response_model=ProjectDetailResponse,
        tags=["snapshots"],
    )
    async def remove_toc_page_endpoint(
        project_id: str,
        snapshot_id: str,
        body: DeleteTocPageRequest,
        _session: SessionRecord = Depends(require_session),
    ) -> ProjectDetailResponse:
        return workbench_service.remove_draft_toc_page(
            project_id, snapshot_id, expected_revision=body.expectedRevision
        )

    @app.post("/api/v1/websites/{website_id}/analyze", response_model=RuleCandidateResponse, tags=["candidates"])
    async def analyze_website_endpoint(
        website_id: str,
        body: AnalyzeWebsiteRequest,
        _session: SessionRecord = Depends(require_session),
    ) -> RuleCandidateResponse:
        return workbench_service.analyze_heuristic(website_id, body)

    @app.get("/api/v1/snapshots/{snapshot_id}", response_model=SnapshotContentResponse, tags=["snapshots"])
    async def get_snapshot_endpoint(
        snapshot_id: str,
        _session: SessionRecord = Depends(require_session),
    ) -> SnapshotContentResponse:
        return workbench_service.get_snapshot(snapshot_id)

    @app.post("/api/v1/tests/runs", response_model=TestRunResponse, tags=["tests"])
    async def run_chain_test_endpoint(
        body: RunChainTestRequest,
        _session: SessionRecord = Depends(require_session),
    ) -> TestRunResponse:
        with snapshot_retention.using_project(body.projectId):
            return workbench_service.run_chain_test(body)

    @app.get("/api/v1/tests/runs/{run_id}", response_model=TestRunResponse, tags=["tests"])
    async def get_chain_test_endpoint(
        run_id: str,
        _session: SessionRecord = Depends(require_session),
    ) -> TestRunResponse:
        return workbench_service.get_test_run(run_id)

    @app.get("/api/v1/projects/{project_id}/test-cases", response_model=list[TestCaseResponse], tags=["tests"])
    def list_test_cases_endpoint(
        project_id: str, _session: SessionRecord = Depends(require_session),
    ) -> list[TestCaseResponse]:
        return workbench_service.list_test_cases(project_id)

    @app.post("/api/v1/projects/{project_id}/test-cases", response_model=TestCaseResponse, status_code=201, tags=["tests"])
    def create_test_case_endpoint(
        project_id: str, body: SaveTestCaseRequest, _session: SessionRecord = Depends(require_session),
    ) -> TestCaseResponse:
        return workbench_service.create_test_case(project_id, body)

    @app.put("/api/v1/projects/{project_id}/test-cases/{case_id}", response_model=TestCaseResponse, tags=["tests"])
    def update_test_case_endpoint(
        project_id: str, case_id: str, body: UpdateTestCaseRequest, _session: SessionRecord = Depends(require_session),
    ) -> TestCaseResponse:
        return workbench_service.update_test_case(project_id, case_id, body)

    @app.delete("/api/v1/projects/{project_id}/test-cases/{case_id}", status_code=204, tags=["tests"])
    def delete_test_case_endpoint(
        project_id: str, case_id: str, _session: SessionRecord = Depends(require_session),
    ) -> None:
        workbench_service.delete_test_case(project_id, case_id)

    @app.post("/api/v1/projects/{project_id}/test-cases/{case_id}/runs", response_model=TestRunResponse, tags=["tests"])
    def run_test_case_endpoint(
        project_id: str, case_id: str, body: RunTestCaseRequest, _session: SessionRecord = Depends(require_session),
    ) -> TestRunResponse:
        with snapshot_retention.using_project(project_id):
            return workbench_service.run_test_case(project_id, case_id, body)

    @app.get("/api/v1/sources/{source_id}/versions", response_model=list[RuleVersionSummary], tags=["versions"])
    async def list_versions_endpoint(
        source_id: str,
        _session: SessionRecord = Depends(require_session),
    ) -> list[RuleVersionSummary]:
        return workbench_service.list_versions(source_id)

    @app.post("/api/v1/sources/{source_id}/versions", response_model=RuleVersionSummary, status_code=201, tags=["versions"])
    async def create_version_endpoint(
        source_id: str,
        body: CreateRuleVersionRequest,
        _session: SessionRecord = Depends(require_session),
    ) -> RuleVersionSummary:
        return workbench_service.create_rule_version(source_id, body)

    @app.post("/api/v1/sources/{source_id}/export", response_model=ExportRecordResponse, tags=["adapters"])
    async def export_source_version_endpoint(
        source_id: str,
        body: SourceExportRequest,
        _session: SessionRecord = Depends(require_session),
    ) -> ExportRecordResponse:
        return workbench_service.export_source(source_id, body)

    @app.get("/api/v1/adapters/{adapter_id}/capabilities", response_model=AdapterCapabilitiesResponse, tags=["adapters"])
    async def adapter_capabilities_endpoint(
        adapter_id: str,
        _session: SessionRecord = Depends(require_session),
    ) -> AdapterCapabilitiesResponse:
        adapter = adapter_registry.get(adapter_id)
        if adapter is None:
            raise EngineAppError(404, "ADAPTER_NOT_FOUND", f"Adapter '{adapter_id}' is not registered.")
        return AdapterCapabilitiesResponse(adapter=adapter.capabilities())

    @app.get("/api/v1/ai/credential-store", response_model=CredentialStoreStatus, tags=["ai"])
    async def get_credential_store_status_endpoint(
        _session: SessionRecord = Depends(require_session),
    ) -> CredentialStoreStatus:
        return workbench_service.get_credential_store_status()

    @app.put("/api/v1/ai/credential-store/mode", response_model=CredentialStoreStatus, tags=["ai"])
    async def set_credential_store_mode_endpoint(
        body: SetCredentialStoreModeRequest,
        _session: SessionRecord = Depends(require_session),
    ) -> CredentialStoreStatus:
        return workbench_service.set_credential_store_mode(body)

    @app.get("/api/v1/ai/provider-kinds", response_model=list[ProviderKindInfo], tags=["ai"])
    async def list_ai_provider_kinds_endpoint(
        _session: SessionRecord = Depends(require_session),
    ) -> list[ProviderKindInfo]:
        return workbench_service.list_provider_kinds()

    @app.get("/api/v1/ai/providers", response_model=list[ProviderSummaryResponse], tags=["ai"])
    async def list_ai_providers_endpoint(
        _session: SessionRecord = Depends(require_session),
    ) -> list[ProviderSummaryResponse]:
        return workbench_service.list_providers()

    @app.post("/api/v1/ai/providers", response_model=ProviderSummaryResponse, tags=["ai"])
    async def upsert_ai_provider_endpoint(
        body: UpsertProviderRequest,
        _session: SessionRecord = Depends(require_session),
    ) -> ProviderSummaryResponse:
        return workbench_service.upsert_provider(body)

    @app.delete("/api/v1/ai/providers/{provider_id}", status_code=204, tags=["ai"])
    async def delete_ai_provider_endpoint(
        provider_id: str,
        _session: SessionRecord = Depends(require_session),
    ) -> FastApiResponse:
        workbench_service.delete_provider(provider_id)
        return FastApiResponse(status_code=204)

    @app.put("/api/v1/ai/providers/{provider_id}/credential", response_model=ProviderSummaryResponse, tags=["ai"])
    async def rotate_ai_provider_credential_endpoint(
        provider_id: str,
        body: RotateCredentialRequest,
        _session: SessionRecord = Depends(require_session),
    ) -> ProviderSummaryResponse:
        return workbench_service.rotate_provider_credential(provider_id, body)

    @app.delete("/api/v1/ai/providers/{provider_id}/credential", response_model=ProviderSummaryResponse, tags=["ai"])
    async def delete_ai_provider_credential_endpoint(
        provider_id: str,
        _session: SessionRecord = Depends(require_session),
    ) -> ProviderSummaryResponse:
        return workbench_service.delete_provider_credential(provider_id)

    @app.post("/api/v1/ai/providers/{provider_id}/validate", response_model=ConnectionValidationResult, tags=["ai"])
    async def validate_ai_provider_endpoint_route(
        provider_id: str,
        _session: SessionRecord = Depends(require_session),
    ) -> ConnectionValidationResult:
        return await workbench_service.validate_provider(provider_id)

    @app.get("/api/v1/ai/bindings", response_model=list[TaskBindingResponse], tags=["ai"])
    async def list_ai_bindings_endpoint(
        _session: SessionRecord = Depends(require_session),
    ) -> list[TaskBindingResponse]:
        return workbench_service.list_bindings()

    @app.put("/api/v1/ai/bindings/{task}", response_model=TaskBindingResponse, tags=["ai"])
    async def upsert_ai_binding_endpoint(
        task: str,
        body: UpsertBindingRequest,
        _session: SessionRecord = Depends(require_session),
    ) -> TaskBindingResponse:
        return workbench_service.upsert_binding(task, body)

    @app.post("/api/v1/rules/generate/preview-payload", response_model=PreviewGeneratePayloadResponse, tags=["ai"])
    async def preview_generate_payload_endpoint(
        body: PreviewGeneratePayloadRequest,
        _session: SessionRecord = Depends(require_session),
    ) -> PreviewGeneratePayloadResponse:
        return await workbench_service.preview_ai_payload(body)

    @app.post("/api/v1/rules/generate", response_model=GenerateCandidateResponse, tags=["ai"])
    async def generate_candidate_endpoint(
        body: GenerateCandidateRequest,
        _session: SessionRecord = Depends(require_session),
    ) -> GenerateCandidateResponse:
        with snapshot_retention.using_project(body.projectId):
            return await workbench_service.generate_ai_candidate(body)

    @app.post("/api/v1/rules/candidates/{candidate_id}/apply", response_model=ProjectDetailResponse, tags=["candidates"])
    async def apply_candidate_endpoint(
        candidate_id: str,
        body: ApplyCandidateRequest,
        _session: SessionRecord = Depends(require_session),
    ) -> ProjectDetailResponse:
        return workbench_service.apply_candidate(candidate_id, body)

    @app.post("/api/v1/rules/candidates/{candidate_id}/discard", response_model=RuleCandidateResponse, tags=["candidates"])
    async def discard_candidate_endpoint(
        candidate_id: str,
        _session: SessionRecord = Depends(require_session),
    ) -> RuleCandidateResponse:
        return workbench_service.discard_candidate(candidate_id)

    # ---- P2 Debug Inspector, Version Comparison, Adapter Check & Queryable Jobs/SSE ----

    @app.get("/api/v1/snapshots/{snapshot_id}/dom-tree", response_model=SnapshotDomTreeResponse, tags=["debug"])
    async def get_snapshot_dom_tree_endpoint(
        snapshot_id: str,
        _session: SessionRecord = Depends(require_session),
    ) -> SnapshotDomTreeResponse:
        return workbench_service.get_snapshot_dom_tree(snapshot_id)

    @app.post("/api/v1/projects/{project_id}/debug/stage", response_model=StageDebugResponse, tags=["debug"])
    async def debug_stage_endpoint(
        project_id: str,
        body: StageDebugRequest,
        _session: SessionRecord = Depends(require_session),
    ) -> StageDebugResponse:
        return workbench_service.debug_stage(project_id, body)

    @app.get("/api/v1/sources/{source_id}/versions/compare", response_model=VersionCompareResponse, tags=["versions"])
    async def compare_versions_endpoint(
        source_id: str,
        left: str = Query(..., min_length=1),
        right: str = Query(..., min_length=1),
        _session: SessionRecord = Depends(require_session),
    ) -> VersionCompareResponse:
        return workbench_service.compare_versions(source_id, left, right)

    @app.post("/api/v1/adapters/{adapter_id}/check", response_model=AdapterCheckResult, tags=["adapters"])
    async def check_adapter_endpoint(
        adapter_id: str,
        body: AdapterCheckRequest,
        _session: SessionRecord = Depends(require_session),
    ) -> AdapterCheckResult:
        return workbench_service.check_adapter_compatibility(adapter_id, body)

    @app.post("/api/v1/websites/{website_id}/capture/jobs", response_model=JobResponse, status_code=202, tags=["jobs"])
    async def start_capture_job_endpoint(
        website_id: str,
        body: StartCaptureJobRequest,
        _session: SessionRecord = Depends(require_session),
    ) -> JobResponse:
        return await job_manager.submit_capture_job(website_id, body)

    @app.post("/api/v1/rules/generate/jobs", response_model=JobResponse, status_code=202, tags=["jobs"])
    async def start_ai_generate_job_endpoint(
        body: StartAiGenerateJobRequest,
        _session: SessionRecord = Depends(require_session),
    ) -> JobResponse:
        with snapshot_retention.using_project(body.projectId):
            return await job_manager.submit_ai_generate_job(body)

    @app.get("/api/v1/jobs", response_model=list[JobResponse], tags=["jobs"])
    async def list_jobs_endpoint(
        projectId: str | None = Query(default=None),
        _session: SessionRecord = Depends(require_session),
    ) -> list[JobResponse]:
        return job_manager.list_jobs(project_id=projectId)

    @app.get("/api/v1/jobs/{job_id}", response_model=JobResponse, tags=["jobs"])
    async def get_job_endpoint(
        job_id: str,
        _session: SessionRecord = Depends(require_session),
    ) -> JobResponse:
        return job_manager.get_job(job_id)

    @app.post("/api/v1/jobs/{job_id}/cancel", response_model=JobResponse, tags=["jobs"])
    async def cancel_job_endpoint(
        job_id: str,
        _session: SessionRecord = Depends(require_session),
    ) -> JobResponse:
        return await job_manager.cancel_job(job_id)

    @app.get("/api/v1/jobs/{job_id}/events", tags=["jobs"])
    async def stream_job_events_endpoint(
        job_id: str,
        request: Request,
        afterSeq: int = Query(default=0, ge=0),
        last_event_id: str | None = Header(default=None, alias="Last-Event-ID"),
        _session: SessionRecord = Depends(require_session),
    ) -> StreamingResponse:
        effective_after_seq = afterSeq
        if last_event_id is not None and last_event_id.strip():
            try:
                effective_after_seq = max(effective_after_seq, max(0, int(last_event_id.strip())))
            except ValueError:
                pass
        # Validate job exists before starting stream so 404 returns structured JSON error
        job_manager.get_job(job_id)
        return StreamingResponse(
            job_manager.stream_job_events(job_id, after_seq=effective_after_seq, request=request),
            media_type="text/event-stream",
            headers={
                "Cache-Control": "no-cache",
                "Connection": "keep-alive",
                "X-Accel-Buffering": "no",
            },
        )

    # ---- P3 Model Review, Rule Repair, Retest, Confirmation & Rollback ----

    @app.post("/api/v1/repairs/preview-payload", response_model=PreviewRepairPayloadResponse, tags=["repairs"])
    async def preview_repair_payload_endpoint(
        body: PreviewRepairPayloadRequest,
        _session: SessionRecord = Depends(require_session),
    ) -> PreviewRepairPayloadResponse:
        return await workbench_service.preview_repair_payload(body)

    @app.post("/api/v1/repairs", response_model=RepairRunResponse, tags=["repairs"])
    async def create_repair_endpoint(
        body: StartRepairRequest,
        _session: SessionRecord = Depends(require_session),
    ) -> RepairRunResponse:
        with snapshot_retention.using_project(body.projectId):
            return await workbench_service.run_repair_sync(body)

    @app.post("/api/v1/repairs/jobs", response_model=JobResponse, status_code=202, tags=["repairs"])
    async def start_repair_job_endpoint(
        body: StartRepairJobRequest,
        _session: SessionRecord = Depends(require_session),
    ) -> JobResponse:
        with snapshot_retention.using_project(body.projectId):
            return await job_manager.submit_repair_job(body)

    @app.get("/api/v1/repairs", response_model=list[RepairRunResponse], tags=["repairs"])
    async def list_repairs_endpoint(
        projectId: str = Query(..., min_length=1),
        _session: SessionRecord = Depends(require_session),
    ) -> list[RepairRunResponse]:
        return workbench_service.list_repairs(projectId)

    @app.get("/api/v1/repairs/{repair_id}", response_model=RepairRunResponse, tags=["repairs"])
    async def get_repair_endpoint(
        repair_id: str,
        _session: SessionRecord = Depends(require_session),
    ) -> RepairRunResponse:
        return workbench_service.get_repair(repair_id)

    @app.post("/api/v1/repairs/{repair_id}/apply", response_model=ApplyRepairResponse, tags=["repairs"])
    async def apply_repair_endpoint(
        repair_id: str,
        body: ApplyRepairRequest,
        _session: SessionRecord = Depends(require_session),
    ) -> ApplyRepairResponse:
        return workbench_service.apply_repair(repair_id, body)

    @app.post("/api/v1/repairs/{repair_id}/discard", response_model=RepairRunResponse, tags=["repairs"])
    async def discard_repair_endpoint(
        repair_id: str,
        _session: SessionRecord = Depends(require_session),
    ) -> RepairRunResponse:
        return workbench_service.discard_repair(repair_id)

    @app.post(
        "/api/v1/sources/{source_id}/versions/{version_id}/rollback",
        response_model=RollbackVersionResponse,
        tags=["versions"],
    )
    async def rollback_rule_version_endpoint(
        source_id: str,
        version_id: str,
        body: RollbackRuleVersionRequest,
        _session: SessionRecord = Depends(require_session),
    ) -> RollbackVersionResponse:
        return workbench_service.rollback_rule_version(source_id, version_id, body)

    @app.get("/api/v1/projects/{project_id}/model-calls", response_model=ModelCallHistoryResponse, tags=["ai"])
    async def list_project_model_calls_endpoint(
        project_id: str,
        _session: SessionRecord = Depends(require_session),
    ) -> ModelCallHistoryResponse:
        return workbench_service.list_model_calls(project_id)

    # ---- P4 Static Community Submission Package, Local Import & Update Diff ----

    @app.post(
        "/api/v1/sources/{source_id}/submission-package/preview",
        response_model=PreviewSubmissionPackageResponse,
        tags=["community"],
    )
    async def preview_submission_package_endpoint(
        source_id: str,
        body: PreviewSubmissionPackageRequest,
        _session: SessionRecord = Depends(require_session),
    ) -> PreviewSubmissionPackageResponse:
        return workbench_service.preview_submission_package(source_id, body)

    @app.post(
        "/api/v1/sources/{source_id}/submission-package",
        response_model=SubmissionPackageResponse,
        tags=["community"],
    )
    async def generate_submission_package_endpoint(
        source_id: str,
        body: GenerateSubmissionPackageRequest,
        _session: SessionRecord = Depends(require_session),
    ) -> SubmissionPackageResponse:
        return workbench_service.generate_submission_package(source_id, body)

    @app.post(
        "/api/v1/community/import/preview",
        response_model=CommunityImportPreviewResponse,
        tags=["community"],
    )
    async def preview_community_import_endpoint(
        body: CommunityImportPreviewRequest,
        _session: SessionRecord = Depends(require_session),
    ) -> CommunityImportPreviewResponse:
        return workbench_service.preview_community_import(body)

    @app.post(
        "/api/v1/community/import",
        response_model=ProjectDetailResponse,
        status_code=201,
        tags=["community"],
    )
    async def confirm_community_import_endpoint(
        body: CommunityImportConfirmRequest,
        _session: SessionRecord = Depends(require_session),
    ) -> ProjectDetailResponse:
        return workbench_service.import_community_source(body)

    @app.post(
        "/api/v1/community/import-file/preview",
        response_model=CommunityImportPreviewResponse,
        tags=["community"],
    )
    async def preview_community_import_file_endpoint(
        body: CommunityImportFilePreviewRequest,
        _session: SessionRecord = Depends(require_session),
    ) -> CommunityImportPreviewResponse:
        return workbench_service.preview_community_import_file(body)

    @app.post(
        "/api/v1/community/import-file",
        response_model=ProjectDetailResponse,
        status_code=201,
        tags=["community"],
    )
    async def confirm_community_import_file_endpoint(
        body: CommunityImportFileConfirmRequest,
        _session: SessionRecord = Depends(require_session),
    ) -> ProjectDetailResponse:
        return workbench_service.import_community_file(body)

    @app.post(
        "/api/v1/projects/{project_id}/community-update/compare",
        response_model=CommunityUpdateCompareResponse,
        tags=["community"],
    )
    async def compare_community_update_endpoint(
        project_id: str,
        body: CommunityUpdateCompareRequest,
        _session: SessionRecord = Depends(require_session),
    ) -> CommunityUpdateCompareResponse:
        return workbench_service.compare_community_update(project_id, body)

    @app.post(
        "/api/v1/legado/import/preview",
        response_model=LegadoImportPreviewResponse,
        tags=["legado-import"],
    )
    async def preview_legado_import_endpoint(
        body: LegadoImportPreviewRequest,
        _session: SessionRecord = Depends(require_session),
    ) -> LegadoImportPreviewResponse:
        return workbench_service.preview_legado_import(body)

    @app.post(
        "/api/v1/legado/import",
        response_model=LegadoImportCreateResponse,
        status_code=201,
        tags=["legado-import"],
    )
    async def import_legado_source_endpoint(
        body: LegadoImportCreateRequest,
        _session: SessionRecord = Depends(require_session),
    ) -> LegadoImportCreateResponse:
        return workbench_service.import_legado_source(body)

    if cfg.web_dist_dir is not None:
        dist_root = cfg.web_dist_dir.resolve()
        if dist_root.is_dir():
            def _serve_same_origin_index() -> HTMLResponse:
                index_html = (dist_root / "index.html").read_text(encoding="utf-8")
                meta_tag = '<meta name="booksource-engine-mode" content="same-origin" />'
                if meta_tag not in index_html:
                    if "</head>" in index_html:
                        index_html = index_html.replace("</head>", f"  {meta_tag}\n  </head>", 1)
                    else:
                        index_html = f"{meta_tag}\n{index_html}"
                return HTMLResponse(content=index_html)

            @app.get("/{full_path:path}", include_in_schema=False)
            async def serve_spa(full_path: str):
                if full_path.startswith("api/"):
                    raise HTTPException(status_code=404, detail="API route not found.")
                rel = full_path.lstrip("/")
                if not rel:
                    return _serve_same_origin_index()
                candidate = (dist_root / rel).resolve()
                if dist_root in candidate.parents and candidate.is_file():
                    if candidate.name == "index.html" and candidate.parent == dist_root:
                        return _serve_same_origin_index()
                    media_type, _ = mimetypes.guess_type(str(candidate))
                    return FileResponse(candidate, media_type=media_type)
                return _serve_same_origin_index()

    return app
