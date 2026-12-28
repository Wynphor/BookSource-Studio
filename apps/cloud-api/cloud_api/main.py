"""FastAPI Cloud API entrypoint for BookSource Studio P4 Cloud independent workflow."""

from __future__ import annotations

import asyncio
import json
import uuid
from contextlib import asynccontextmanager
from typing import Literal

from fastapi import Depends, FastAPI, Header, HTTPException, Query, Request, Response as FastApiResponse
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse, Response, StreamingResponse
from pydantic import BaseModel, ConfigDict

from adapters.base import AdapterCheckResult

from .auth import AuthService, Principal
from .config import ApiErrorDetail, ApiErrorEnvelope, CloudAppError, CloudConfig
from .db.session import create_cloud_session_factory, create_pg_engine, run_cloud_migrations
from .schemas import (
    AuthLoginRequest,
    AuthRegisterRequest,
    AuthSessionResponse,
    CloudCapabilitiesResponse,
    CloudExportRequest,
    CloudExportResponse,
    CloudJobResponse,
    CloudProjectDetailResponse,
    CloudProjectSummary,
    CloudRuleVersionSummary,
    CloudSnapshotContentResponse,
    CloudSnapshotSummary,
    CloudTestRunResponse,
    CreateCloudProjectRequest,
    CreateCloudSnapshotRequest,
    CreateCloudVersionRequest,
    ImportConfirmResponse,
    ImportPreviewResponse,
    ImportUploadResponse,
    PackageSyncConfirmRequest,
    PackageSyncConfirmResponse,
    PackageSyncPreviewRequest,
    PackageSyncPreviewResponse,
    ProjectPackageExportRequest,
    ProjectPackageImportConfirmRequest,
    ProjectPackageImportPreviewRequest,
    ProjectPackageUploadRequest,
    ProjectPackageV1,
    StartChainTestJobRequest,
    UpdateCloudProjectRequest,
    UserProfileResponse,
)
from .service import CloudService
from .storage import create_private_storage


class CloudHealthResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")

    status: Literal["ok"] = "ok"
    apiVersion: Literal["1"] = "1"
    mode: Literal["cloud"] = "cloud"


class CloudAdapterCheckRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    spec: dict | None = None
    targetVersion: str
    ruleSetId: str | None = None


def _error_response(
    *,
    status_code: int,
    code: str,
    message: str,
    request_id: str,
    field_path: str | None = None,
) -> JSONResponse:
    envelope = ApiErrorEnvelope(
        error=ApiErrorDetail(
            code=code,
            message=message,
            fieldPath=field_path,
            requestId=request_id,
        )
    )
    return JSONResponse(status_code=status_code, content=envelope.model_dump(exclude_none=True))


def create_cloud_app(config: CloudConfig | None = None) -> FastAPI:
    cfg = config or CloudConfig()
    run_cloud_migrations(cfg.database_url)
    engine = create_pg_engine(cfg.database_url)
    session_factory = create_cloud_session_factory(engine)
    storage = create_private_storage(cfg)
    auth_service = AuthService(
        session_factory,
        session_ttl_seconds=cfg.session_ttl_seconds,
        allow_registration=cfg.allow_registration,
    )
    cloud_service = CloudService(
        session_factory=session_factory,
        storage=storage,
        config=cfg,
    )

    @asynccontextmanager
    async def lifespan(app_instance: FastAPI):
        try:
            yield
        finally:
            storage.close()
            engine.dispose()

    app = FastAPI(
        title="BookSource Studio Cloud API",
        version="0.1.0",
        description="P4 Cloud independent multi-tenant API (PostgreSQL + Private Object Storage + Worker).",
        lifespan=lifespan,
    )
    app.state.config = cfg
    app.state.engine = engine
    app.state.session_factory = session_factory
    app.state.storage = storage
    app.state.auth_service = auth_service
    app.state.cloud_service = cloud_service

    @app.middleware("http")
    async def attach_request_id(request: Request, call_next):
        request_id = request.headers.get("X-Request-Id") or str(uuid.uuid4())
        request.state.request_id = request_id
        response = await call_next(request)
        response.headers["X-Request-Id"] = request_id
        response.headers["Cache-Control"] = "no-store"
        return response

    if cfg.allowed_origins:
        app.add_middleware(
            CORSMiddleware,
            allow_origins=cfg.allowed_origins,
            allow_methods=["GET", "POST", "PATCH"],
            allow_headers=["Authorization", "Content-Type"],
        )

    @app.exception_handler(CloudAppError)
    async def handle_cloud_error(request: Request, exc: CloudAppError) -> JSONResponse:
        rid = getattr(request.state, "request_id", str(uuid.uuid4()))
        return _error_response(
            status_code=exc.status_code,
            code=exc.code,
            message=exc.message,
            request_id=rid,
            field_path=exc.field_path,
        )

    @app.exception_handler(RequestValidationError)
    async def handle_validation_error(request: Request, exc: RequestValidationError) -> JSONResponse:
        rid = getattr(request.state, "request_id", str(uuid.uuid4()))
        first = exc.errors()[0] if exc.errors() else {}
        loc = ".".join(str(x) for x in first.get("loc", []) if x != "body") or None
        return _error_response(
            status_code=422,
            code="VALIDATION_ERROR",
            message=first.get("msg", "Request validation failed."),
            request_id=rid,
            field_path=loc,
        )

    @app.exception_handler(HTTPException)
    async def handle_http_exception(request: Request, exc: HTTPException) -> JSONResponse:
        rid = getattr(request.state, "request_id", str(uuid.uuid4()))
        return _error_response(
            status_code=exc.status_code,
            code=f"HTTP_{exc.status_code}",
            message=str(exc.detail),
            request_id=rid,
        )

    async def require_principal(authorization: str | None = Header(default=None)) -> Principal:
        return auth_service.authenticate(authorization)

    # ---- Health & Capabilities ----

    @app.get("/api/v1/system/health", response_model=CloudHealthResponse, tags=["system"])
    async def cloud_health() -> CloudHealthResponse:
        return CloudHealthResponse()

    @app.get("/api/v1/system/capabilities", response_model=CloudCapabilitiesResponse, tags=["system"])
    async def cloud_capabilities(_principal: Principal = Depends(require_principal)) -> CloudCapabilitiesResponse:
        return CloudCapabilitiesResponse(
            features=[
                "cloud-auth",
                "postgresql-persistence",
                "private-object-storage",
                "worker-chain-tests",
                "sqlite-readonly-import",
                "sync-packages-v1",
                "manual-package-sync",
                "legado-3-export",
                "code-novel-reader-export",
            ],
            adapters=cloud_service.list_adapters(),
        )

    # ---- Auth ----

    @app.post("/api/v1/auth/register", response_model=UserProfileResponse, status_code=201, tags=["auth"])
    async def register(body: AuthRegisterRequest) -> UserProfileResponse:
        user = auth_service.register_user(
            username=body.username,
            password=body.password,
            display_name=body.displayName,
        )
        return UserProfileResponse(userId=user.id, username=user.username, displayName=user.display_name)

    @app.post("/api/v1/auth/login", response_model=AuthSessionResponse, tags=["auth"])
    async def login(body: AuthLoginRequest) -> AuthSessionResponse:
        principal, token = auth_service.login(username=body.username, password=body.password)
        return AuthSessionResponse(
            token=token,
            user=UserProfileResponse(
                userId=principal.user_id,
                username=principal.username,
                displayName=principal.display_name,
            ),
            expiresAt=principal.expires_at.isoformat(),
        )

    @app.post("/api/v1/auth/logout", status_code=204, tags=["auth"])
    async def logout(principal: Principal = Depends(require_principal)) -> FastApiResponse:
        auth_service.logout(principal.session_id)
        return FastApiResponse(status_code=204)

    @app.get("/api/v1/auth/me", response_model=UserProfileResponse, tags=["auth"])
    async def me(principal: Principal = Depends(require_principal)) -> UserProfileResponse:
        return UserProfileResponse(
            userId=principal.user_id,
            username=principal.username,
            displayName=principal.display_name,
        )

    # ---- Projects ----

    @app.post("/api/v1/projects", response_model=CloudProjectDetailResponse, status_code=201, tags=["projects"])
    async def create_project(
        body: CreateCloudProjectRequest,
        principal: Principal = Depends(require_principal),
    ) -> CloudProjectDetailResponse:
        return cloud_service.create_project(principal.user_id, body)

    @app.get("/api/v1/projects", response_model=list[CloudProjectSummary], tags=["projects"])
    async def list_projects(principal: Principal = Depends(require_principal)) -> list[CloudProjectSummary]:
        return cloud_service.list_projects(principal.user_id)

    @app.get("/api/v1/projects/{project_id}", response_model=CloudProjectDetailResponse, tags=["projects"])
    async def get_project(
        project_id: str,
        principal: Principal = Depends(require_principal),
    ) -> CloudProjectDetailResponse:
        return cloud_service.get_project_detail(principal.user_id, project_id)

    @app.patch("/api/v1/projects/{project_id}", response_model=CloudProjectDetailResponse, tags=["projects"])
    async def patch_project(
        project_id: str,
        body: UpdateCloudProjectRequest,
        principal: Principal = Depends(require_principal),
    ) -> CloudProjectDetailResponse:
        return cloud_service.update_project(principal.user_id, project_id, body)

    # ---- Private Snapshots ----

    @app.post(
        "/api/v1/websites/{website_id}/snapshots",
        response_model=CloudSnapshotSummary,
        status_code=201,
        tags=["snapshots"],
    )
    async def create_snapshot(
        website_id: str,
        body: CreateCloudSnapshotRequest,
        principal: Principal = Depends(require_principal),
    ) -> CloudSnapshotSummary:
        return cloud_service.create_snapshot(principal.user_id, website_id, body)

    @app.get("/api/v1/snapshots/{snapshot_id}", response_model=CloudSnapshotContentResponse, tags=["snapshots"])
    async def get_snapshot(
        snapshot_id: str,
        principal: Principal = Depends(require_principal),
    ) -> CloudSnapshotContentResponse:
        return cloud_service.get_snapshot_content(principal.user_id, snapshot_id)

    # ---- Immutable Rule Versions ----

    @app.post(
        "/api/v1/sources/{source_id}/versions",
        response_model=CloudRuleVersionSummary,
        status_code=201,
        tags=["versions"],
    )
    async def create_rule_version(
        source_id: str,
        body: CreateCloudVersionRequest,
        principal: Principal = Depends(require_principal),
    ) -> CloudRuleVersionSummary:
        return cloud_service.create_rule_version(principal.user_id, source_id, body)

    @app.get("/api/v1/sources/{source_id}/versions", response_model=list[CloudRuleVersionSummary], tags=["versions"])
    async def list_rule_versions(
        source_id: str,
        principal: Principal = Depends(require_principal),
    ) -> list[CloudRuleVersionSummary]:
        return cloud_service.list_versions(principal.user_id, source_id)

    @app.get("/api/v1/versions/{rule_set_id}", response_model=CloudRuleVersionSummary, tags=["versions"])
    async def get_rule_version(
        rule_set_id: str,
        principal: Principal = Depends(require_principal),
    ) -> CloudRuleVersionSummary:
        return cloud_service.get_version(principal.user_id, rule_set_id)

    # ---- Worker Jobs, SSE Events & Test Runs ----

    @app.post("/api/v1/tests/jobs", response_model=CloudJobResponse, status_code=202, tags=["jobs"])
    async def start_chain_test_job(
        body: StartChainTestJobRequest,
        principal: Principal = Depends(require_principal),
    ) -> CloudJobResponse:
        return cloud_service.submit_chain_test_job(principal.user_id, body)

    @app.get("/api/v1/jobs", response_model=list[CloudJobResponse], tags=["jobs"])
    async def list_jobs(
        projectId: str | None = Query(default=None),
        principal: Principal = Depends(require_principal),
    ) -> list[CloudJobResponse]:
        return cloud_service.list_jobs(principal.user_id, project_id=projectId)

    @app.get("/api/v1/jobs/{job_id}", response_model=CloudJobResponse, tags=["jobs"])
    async def get_job(
        job_id: str,
        principal: Principal = Depends(require_principal),
    ) -> CloudJobResponse:
        return cloud_service.get_job(principal.user_id, job_id)

    @app.post("/api/v1/jobs/{job_id}/cancel", response_model=CloudJobResponse, tags=["jobs"])
    async def cancel_job(
        job_id: str,
        principal: Principal = Depends(require_principal),
    ) -> CloudJobResponse:
        return cloud_service.cancel_job(principal.user_id, job_id)

    @app.get("/api/v1/jobs/{job_id}/events", tags=["jobs"])
    async def stream_job_events(
        job_id: str,
        request: Request,
        afterSeq: int = Query(default=0, ge=0),
        last_event_id: str | None = Header(default=None, alias="Last-Event-ID"),
        principal: Principal = Depends(require_principal),
    ) -> StreamingResponse:
        effective_after = afterSeq
        if last_event_id and last_event_id.strip():
            try:
                effective_after = max(effective_after, max(0, int(last_event_id.strip())))
            except ValueError:
                pass
        # Validate ownership upfront so unauthorized access returns JSON 403/404 before opening stream
        cloud_service.get_job(principal.user_id, job_id)

        async def _sse_gen():
            cursor = effective_after
            for _ in range(40):
                if await request.is_disconnected():
                    break
                status, events = cloud_service.get_job_events_after(
                    principal.user_id, job_id, after_seq=cursor
                )
                for ev in events:
                    cursor = max(cursor, ev.seq)
                    payload = json.dumps(ev.model_dump(mode="json"), ensure_ascii=False)
                    yield f"id: {ev.seq}\nevent: {ev.eventType}\ndata: {payload}\n\n"
                if status in ("SUCCEEDED", "FAILED", "CANCELLED"):
                    break
                await asyncio.sleep(0.1)

        return StreamingResponse(
            _sse_gen(),
            media_type="text/event-stream",
            headers={
                "Cache-Control": "no-cache",
                "Connection": "keep-alive",
                "X-Accel-Buffering": "no",
            },
        )

    @app.get("/api/v1/tests/runs/{test_run_id}", response_model=CloudTestRunResponse, tags=["tests"])
    async def get_test_run(
        test_run_id: str,
        principal: Principal = Depends(require_principal),
    ) -> CloudTestRunResponse:
        return cloud_service.get_test_run(principal.user_id, test_run_id)

    # ---- Adapters & Versioned Exports ----

    @app.post("/api/v1/adapters/{adapter_id}/check", response_model=AdapterCheckResult, tags=["adapters"])
    async def check_adapter(
        adapter_id: str,
        body: CloudAdapterCheckRequest,
        principal: Principal = Depends(require_principal),
    ) -> AdapterCheckResult:
        return cloud_service.check_adapter(
            adapter_id,
            body.spec,
            body.targetVersion,
            owner_id=principal.user_id,
            rule_set_id=body.ruleSetId,
        )

    @app.post("/api/v1/sources/{source_id}/export", response_model=CloudExportResponse, tags=["exports"])
    async def export_rule_version(
        source_id: str,
        body: CloudExportRequest,
        principal: Principal = Depends(require_principal),
    ) -> CloudExportResponse:
        return cloud_service.export_rule_version(principal.user_id, source_id, body)

    @app.get("/api/v1/exports/{export_id}", response_model=CloudExportResponse, tags=["exports"])
    async def get_export(
        export_id: str,
        principal: Principal = Depends(require_principal),
    ) -> CloudExportResponse:
        return cloud_service.get_export(principal.user_id, export_id)

    @app.get("/api/v1/exports/{export_id}/download", tags=["exports"])
    async def download_export(
        export_id: str,
        principal: Principal = Depends(require_principal),
    ) -> Response:
        filename, digest, raw = cloud_service.download_export_bytes(principal.user_id, export_id)
        return Response(
            content=raw,
            media_type="application/json; charset=utf-8",
            headers={
                "Content-Disposition": f'attachment; filename="{filename}"',
                "X-Content-Sha256": digest,
            },
        )

    # ---- Sync Packages & Owner-Verified Import Uploads ----

    @app.get("/api/v1/projects/{project_id}/package/samples", response_model=list[CloudSnapshotSummary], tags=["sync"])
    async def list_package_samples(
        project_id: str,
        principal: Principal = Depends(require_principal),
    ) -> list[CloudSnapshotSummary]:
        return cloud_service.list_package_samples(principal.user_id, project_id)

    @app.post("/api/v1/projects/{project_id}/package/export", response_model=ProjectPackageV1, tags=["sync"])
    async def export_project_package(
        project_id: str,
        body: ProjectPackageExportRequest,
        principal: Principal = Depends(require_principal),
    ) -> ProjectPackageV1:
        return cloud_service.export_project_package(principal.user_id, project_id, body)

    @app.post("/api/v1/projects/{project_id}/package/sync/preview", response_model=PackageSyncPreviewResponse, tags=["sync"])
    async def preview_package_sync(
        project_id: str,
        body: PackageSyncPreviewRequest,
        principal: Principal = Depends(require_principal),
    ) -> PackageSyncPreviewResponse:
        return cloud_service.importer.preview_package_sync(principal.user_id, project_id, body.uploadId)

    @app.post("/api/v1/projects/{project_id}/package/sync/confirm", response_model=PackageSyncConfirmResponse, tags=["sync"])
    async def confirm_package_sync(
        project_id: str,
        body: PackageSyncConfirmRequest,
        principal: Principal = Depends(require_principal),
    ) -> PackageSyncConfirmResponse:
        return cloud_service.importer.confirm_package_sync(
            principal.user_id, project_id, upload_id=body.uploadId, preview_token=body.previewToken,
            target_state_sha256=body.targetStateSha256,
        )

    @app.post("/api/v1/import/uploads", response_model=ImportUploadResponse, status_code=201, tags=["sync"])
    async def upload_import_package(
        body: ProjectPackageUploadRequest,
        principal: Principal = Depends(require_principal),
    ) -> ImportUploadResponse:
        return cloud_service.stage_import_upload(principal.user_id, body)

    @app.post("/api/v1/import/package/preview", response_model=ImportPreviewResponse, tags=["sync"])
    async def preview_package_import(
        body: ProjectPackageImportPreviewRequest,
        principal: Principal = Depends(require_principal),
    ) -> ImportPreviewResponse:
        return cloud_service.preview_package_import(principal.user_id, body)

    @app.post(
        "/api/v1/import/package/confirm",
        response_model=ImportConfirmResponse,
        status_code=201,
        tags=["sync"],
    )
    async def confirm_package_import(
        body: ProjectPackageImportConfirmRequest,
        principal: Principal = Depends(require_principal),
    ) -> ImportConfirmResponse:
        return cloud_service.confirm_package_import(principal.user_id, body)

    return app
