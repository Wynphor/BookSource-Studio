"""Queryable background job orchestration with SQLite persistence, cooperative cancellation, and SSE resume."""

from __future__ import annotations

import asyncio
import hashlib
import json
import threading
import uuid
from collections.abc import AsyncIterator
from datetime import datetime, timezone
from typing import Any

from fastapi import Request
from sqlalchemy import func, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session, sessionmaker

from ..db.models import Job, JobEvent, ModelCall, Website
from ..schemas import (
    CaptureSnapshotResponse,
    GenerateCandidateResponse,
    JobEventDto,
    JobResponse,
    JobStatus,
    RepairRunResponse,
    StartAiGenerateJobRequest,
    StartCaptureJobRequest,
    StartRepairJobRequest,
)
from ..security import (
    EngineAppError,
    sanitize_diagnostic_value,
    sanitize_text_urls,
    sanitize_url_for_diagnostics,
)
from .workbench import WorkbenchService

TERMINAL_STATUSES: tuple[JobStatus, ...] = ("SUCCEEDED", "FAILED", "CANCELLED")


def _canonical_request_fingerprint(payload: dict[str, Any]) -> str:
    raw = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


def _iso(dt: datetime | None) -> str | None:
    if dt is None:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.isoformat()


class _JobCancelledDuringCommit(Exception):
    """Internal signal raised inside atomic commit hook when cancel won the race."""


class JobManager:
    """Manages long-running capture and confirmed AI jobs with idempotency, cancel, and SSE resume."""

    def __init__(
        self,
        *,
        session_factory: sessionmaker[Session],
        workbench_service: WorkbenchService,
    ) -> None:
        self._session_factory = session_factory
        self._workbench = workbench_service
        self._shutdown_event = asyncio.Event()
        self._tasks: dict[str, asyncio.Task[None]] = {}
        self._cancel_flags: dict[str, asyncio.Event] = {}
        self._subscribers: dict[str, set[asyncio.Queue[JobEventDto | None]]] = {}
        self._pre_dispatch_gate: threading.Event | None = None

    async def _verify_or_fail_stale_job(self, job_id: str, prepared: Any) -> bool:
        """Wait on optional pre-dispatch gate and re-verify active AI config/credential version."""
        gate = self._pre_dispatch_gate
        if gate is not None:
            await asyncio.to_thread(gate.wait, 10.0)
        try:
            self._workbench.verify_prepared_ai_execution_binding(prepared)
        except EngineAppError as exc:
            safe_msg = self._workbench._ai_provider.redact(exc.message)
            requires_reconf = exc.code == "AI_CONFIG_STALE"
            self._finalize_terminal(
                job_id,
                status="FAILED",
                event_type="failed",
                progress=100,
                message=safe_msg,
                result={
                    "ok": False,
                    "errorCode": exc.code,
                    "requiresReconfirmation": requires_reconf,
                },
                error_code=exc.code,
                error_message=safe_msg,
                data={
                    "errorCode": exc.code,
                    "requiresReconfirmation": requires_reconf,
                    "recoveryHint": exc.recovery_hint,
                },
            )
            return False
        return True

    def recover_interrupted_jobs(self) -> int:
        """Mark any leftover QUEUED/RUNNING jobs from a prior engine run as FAILED."""
        now = _utc_now()
        recovered = 0
        with self._session_factory() as session:
            stale_jobs = session.execute(
                select(Job).where(Job.status.in_(("QUEUED", "RUNNING")))
            ).scalars().all()
            for job in stale_jobs:
                job.status = "FAILED"
                job.error_code = "ENGINE_RESTARTED"
                job.error_message = "Local engine restarted before job completed."
                job.finished_at = now
                job.updated_at = now
                job.message = "引擎重启，任务已标记为失败。"
                self._append_event_in_session(
                    session,
                    job,
                    event_type="failed",
                    status="FAILED",
                    progress=job.progress,
                    message=job.message,
                    data={"errorCode": "ENGINE_RESTARTED"},
                    now=now,
                )
                recovered += 1
            if recovered:
                session.commit()


    async def shutdown(self) -> None:
        """Signal active SSE streams and cancel running background tasks cleanly."""
        self._shutdown_event.set()
        for flag in self._cancel_flags.values():
            flag.set()
        for queues in self._subscribers.values():
            for q in list(queues):
                q.put_nowait(None)
        pending = [t for t in self._tasks.values() if not t.done()]
        for task in pending:
            task.cancel()
        if pending:
            await asyncio.gather(*pending, return_exceptions=True)

    @staticmethod
    def _event_to_dto(ev: JobEvent) -> JobEventDto:
        return JobEventDto(
            jobId=ev.job_id,
            seq=ev.seq,
            eventType=ev.event_type,
            status=ev.status,  # type: ignore[arg-type]
            progress=ev.progress,
            message=ev.message,
            data=json.loads(ev.data_json) if ev.data_json else {},
            createdAt=_iso(ev.created_at) or "",
        )

    def _job_to_dto(self, session: Session, job: Job, *, deduplicated: bool = False) -> JobResponse:
        events = session.execute(
            select(JobEvent).where(JobEvent.job_id == job.id).order_by(JobEvent.seq.asc())
        ).scalars().all()
        event_dtos = [self._event_to_dto(e) for e in events]
        last_seq = event_dtos[-1].seq if event_dtos else 0
        return JobResponse(
            jobId=job.id,
            projectId=job.project_id,
            operation=job.operation,  # type: ignore[arg-type]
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
            lastSeq=last_seq,
            events=event_dtos,
            createdAt=_iso(job.created_at) or "",
            startedAt=_iso(job.started_at),
            finishedAt=_iso(job.finished_at),
            updatedAt=_iso(job.updated_at) or "",
        )

    def _broadcast_event(self, job_id: str, dto: JobEventDto) -> None:
        for q in list(self._subscribers.get(job_id, ())):
            q.put_nowait(dto)

    def _append_event_in_session(
        self,
        session: Session,
        job: Job,
        *,
        event_type: str,
        status: JobStatus,
        progress: int,
        message: str,
        data: dict[str, Any] | None = None,
        now: datetime | None = None,
    ) -> JobEventDto:
        ts = now or _utc_now()
        max_seq = session.execute(
            select(func.coalesce(func.max(JobEvent.seq), 0)).where(JobEvent.job_id == job.id)
        ).scalar_one()
        next_seq = int(max_seq) + 1
        ev = JobEvent(
            id=str(uuid.uuid4()),
            job_id=job.id,
            seq=next_seq,
            event_type=event_type,
            status=status,
            progress=progress,
            message=message,
            data_json=json.dumps(data or {}, ensure_ascii=False),
            created_at=ts,
        )
        session.add(ev)
        job.progress = progress
        job.message = message
        job.updated_at = ts
        session.flush()
        return self._event_to_dto(ev)

    def _record_progress(
        self,
        job_id: str,
        *,
        status: JobStatus,
        event_type: str,
        progress: int,
        message: str,
        data: dict[str, Any] | None = None,
        mark_started: bool = False,
    ) -> bool:
        """Append progress event if job is still active (not terminal/cancelled). Returns False if aborted."""
        now = _utc_now()
        dto: JobEventDto | None = None
        with self._session_factory() as session:
            job = session.get(Job, job_id)
            if job is None or job.status in TERMINAL_STATUSES or job.cancel_requested:
                return False
            job.status = status
            if mark_started and job.started_at is None:
                job.started_at = now
            dto = self._append_event_in_session(
                session,
                job,
                event_type=event_type,
                status=status,
                progress=progress,
                message=message,
                data=data,
                now=now,
            )
            session.commit()

            self._broadcast_event(job_id, dto)
        return True

    def _write_terminal_in_tx(
        self,
        session: Session,
        job_id: str,
        *,
        status: JobStatus,
        event_type: str,
        progress: int,
        message: str,
        result: dict[str, Any] | None = None,
        error_code: str | None = None,
        error_message: str | None = None,
        data: dict[str, Any] | None = None,
        cancel_flag: asyncio.Event | None = None,
    ) -> JobEventDto:
        """Write job terminal state and terminal event inside the caller's active SQLite transaction."""
        if cancel_flag is not None and cancel_flag.is_set():
            raise _JobCancelledDuringCommit()
        now = _utc_now()
        res = session.execute(
            update(Job)
            .where(
                Job.id == job_id,
                Job.status.in_(("QUEUED", "RUNNING")),
                Job.cancel_requested.is_(False),
            )
            .values(
                status=status,
                progress=progress,
                message=message,
                result_json=json.dumps(result, ensure_ascii=False) if result is not None else None,
                error_code=error_code,
                error_message=error_message,
                finished_at=now,
                updated_at=now,
            )
        )
        if res.rowcount != 1:
            raise _JobCancelledDuringCommit()
        session.expire_all()
        job = session.get(Job, job_id)
        if job is None:
            raise _JobCancelledDuringCommit()
        return self._append_event_in_session(
            session,
            job,
            event_type=event_type,
            status=status,
            progress=progress,
            message=message,
            data=data,
            now=now,
        )

    def _finalize_terminal(
        self,
        job_id: str,
        *,
        status: JobStatus,
        event_type: str,
        progress: int,
        message: str,
        result: dict[str, Any] | None = None,
        error_code: str | None = None,
        error_message: str | None = None,
        data: dict[str, Any] | None = None,
    ) -> None:
        now = _utc_now()
        dto: JobEventDto | None = None
        with self._session_factory() as session:
            res = session.execute(
                update(Job)
                .where(Job.id == job_id, Job.status.in_(("QUEUED", "RUNNING")))
                .values(
                    status=status,
                    progress=progress,
                    message=message,
                    result_json=json.dumps(result, ensure_ascii=False) if result is not None else None,
                    error_code=error_code,
                    error_message=error_message,
                    finished_at=now,
                    updated_at=now,
                )
            )
            if res.rowcount != 1:
                session.rollback()
                return
            job = session.get(Job, job_id)
            if job is not None:
                dto = self._append_event_in_session(
                    session,
                    job,
                    event_type=event_type,
                    status=status,
                    progress=progress,
                    message=message,
                    data=data,
                    now=now,
                )
            session.commit()

            self._broadcast_event(job_id, dto)

    def _check_idempotent_job(
        self,
        session: Session,
        existing: Job,
        expected_request_fp: str,
        *,
        field_path: str = "idempotencyKey",
    ) -> JobResponse:
        summary = json.loads(existing.payload_summary_json) if existing.payload_summary_json else {}
        stored_fp = summary.get("requestFingerprint")
        if stored_fp != expected_request_fp:
            raise EngineAppError(
                409,
                "IDEMPOTENCY_KEY_CONFLICT",
                "Idempotency key was already used with a different request payload.",
                field_path=field_path,
            )
        return self._job_to_dto(session, existing, deduplicated=True)

    def _is_cancelled(self, job_id: str) -> bool:
        flag = self._cancel_flags.get(job_id)
        if flag is not None and flag.is_set():
            return True
        with self._session_factory() as session:
            job = session.get(Job, job_id)
            return job is None or job.cancel_requested or job.status == "CANCELLED"

    async def submit_capture_job(self, website_id: str, req: StartCaptureJobRequest) -> JobResponse:
        fp_payload: dict[str, Any] = {
            "websiteId": website_id,
            "stage": req.stage,
            "mode": req.mode,
            "pageUrl": req.pageUrl,
            "htmlSha256": hashlib.sha256(req.html.encode("utf-8")).hexdigest() if req.html is not None else None,
            "sha256": req.sha256.strip().lower() if req.sha256 is not None else None,
            "byteSize": req.byteSize,
            "waitSelector": req.waitSelector,
            "expectedRevision": req.expectedRevision,
            "contentPageRole": req.contentPageRole,
        }
        if req.responseEncoding is not None:
            fp_payload["responseEncoding"] = req.responseEncoding
        if req.requestedUrl is not None:
            fp_payload["requestedUrl"] = req.requestedUrl
        request_fp = _canonical_request_fingerprint(fp_payload)
        with self._session_factory() as session:
            website = session.get(Website, website_id)
            if website is None:
                raise EngineAppError(404, "WEBSITE_NOT_FOUND", f"Website '{website_id}' was not found.")
            project_id = website.project_id

            if req.idempotencyKey is not None:
                existing = session.execute(
                    select(Job).where(
                        Job.project_id == project_id,
                        Job.operation == "capture_snapshot",
                        Job.idempotency_key == req.idempotencyKey,
                    )
                ).scalar_one_or_none()
                if existing is not None:
                    return self._check_idempotent_job(session, existing, request_fp)

            job_id = str(uuid.uuid4())
            now = _utc_now()
            job = Job(
                id=job_id,
                project_id=project_id,
                operation="capture_snapshot",
                status="QUEUED",
                idempotency_key=req.idempotencyKey,
                dedup_fingerprint=None,
                stage=req.stage,
                progress=0,
                message=f"已排队：{req.stage} ({req.mode}) 采集任务",
                payload_summary_json=json.dumps(
                    {
                        "websiteId": website_id,
                        "stage": req.stage,
                        "mode": req.mode,
                        "pageUrl": sanitize_url_for_diagnostics(req.pageUrl),
                        "requestFingerprint": request_fp,
                    },
                    ensure_ascii=False,
                ),
                cancel_requested=False,
                created_at=now,
                updated_at=now,
            )
            session.add(job)
            session.flush()
            self._append_event_in_session(
                session,
                job,
                event_type="status",
                status="QUEUED",
                progress=0,
                message=job.message,
                data={"stage": req.stage, "mode": req.mode},
                now=now,
            )
            try:
                session.commit()
            except IntegrityError:
                session.rollback()
                if req.idempotencyKey is not None:
                    existing = session.execute(
                        select(Job).where(
                            Job.project_id == project_id,
                            Job.operation == "capture_snapshot",
                            Job.idempotency_key == req.idempotencyKey,
                        )
                    ).scalar_one_or_none()
                    if existing is not None:
                        return self._check_idempotent_job(session, existing, request_fp)
                raise
            dto = self._job_to_dto(session, job, deduplicated=False)

        cancel_flag = asyncio.Event()
        self._cancel_flags[job_id] = cancel_flag
        task = asyncio.create_task(self._run_capture_job(job_id, website_id, req, cancel_flag))
        self._tasks[job_id] = task
        return dto

    async def _run_capture_job(
        self,
        job_id: str,
        website_id: str,
        req: StartCaptureJobRequest,
        cancel_flag: asyncio.Event,
    ) -> None:
        try:
            if cancel_flag.is_set() or self._is_cancelled(job_id):
                self._finalize_terminal(
                    job_id,
                    status="CANCELLED",
                    event_type="cancelled",
                    progress=0,
                    message="任务在开始前已取消。",
                )
                return

            if not self._record_progress(
                job_id,
                status="RUNNING",
                event_type="progress",
                progress=15,
                message=f"正在校验 {req.stage} 采集目标...",
                mark_started=True,
            ):
                return

            if cancel_flag.is_set():
                raise asyncio.CancelledError

            self._record_progress(
                job_id,
                status="RUNNING",
                event_type="progress",
                progress=45,
                message=f"正在以 {req.mode} 模式采集 {sanitize_url_for_diagnostics(req.pageUrl)}...",
            )

            acquired = await self._workbench.acquire_capture_html(website_id, req)

            if cancel_flag.is_set() or self._is_cancelled(job_id):
                self._finalize_terminal(
                    job_id,
                    status="CANCELLED",
                    event_type="cancelled",
                    progress=45,
                    message="采集已取消，未写入快照或修改项目版本。",
                )
                return

            if not self._record_progress(
                job_id,
                status="RUNNING",
                event_type="progress",
                progress=80,
                message="正在原子写入快照并更新项目绑定...",
            ):
                return

            terminal_event: JobEventDto | None = None

            def _commit_capture_terminal(session: Session, cap_res: CaptureSnapshotResponse) -> None:
                nonlocal terminal_event
                result_payload: dict[str, Any] = {
                    "snapshotId": cap_res.snapshot.snapshotId,
                    "stage": cap_res.snapshot.stage,
                    "pageUrl": sanitize_url_for_diagnostics(cap_res.snapshot.pageUrl),
                    "sha256": cap_res.snapshot.sha256,
                    "byteSize": cap_res.snapshot.byteSize,
                    "projectRevision": cap_res.projectRevision,
                    "verificationStatus": cap_res.verificationStatus.model_dump(mode="json")
                    if hasattr(cap_res.verificationStatus, "model_dump")
                    else cap_res.verificationStatus,
                }
                if cap_res.decodedCharset is not None:
                    result_payload["decodedCharset"] = cap_res.decodedCharset
                terminal_event = self._write_terminal_in_tx(
                    session,
                    job_id,
                    status="SUCCEEDED",
                    event_type="completed",
                    progress=100,
                    message=f"已完成 {req.stage} 快照采集 (rev {cap_res.projectRevision})。",
                    result=result_payload,
                    data=result_payload,
                    cancel_flag=cancel_flag,
                )

            self._workbench.commit_captured_snapshot(
                website_id,
                req,
                page_url=acquired.page_url,
                html_text=acquired.html_text,
                input_kind=acquired.input_kind,
                requested_url=acquired.requested_url,
                decoded_charset=acquired.decoded_charset,
                request_method=acquired.request_method,
                request_body_sha256=acquired.request_body_sha256,
                observed_redirects=acquired.observed_redirects,
                on_before_commit=_commit_capture_terminal,
            )
            if terminal_event is not None:
                self._broadcast_event(job_id, terminal_event)
        except (asyncio.CancelledError, _JobCancelledDuringCommit):
            self._finalize_terminal(
                job_id,
                status="CANCELLED",
                event_type="cancelled",
                progress=45,
                message="采集任务已取消，结果未落盘。",
            )
        except EngineAppError as exc:
            sanitized_msg = sanitize_text_urls(exc.message)
            sanitized_details = sanitize_diagnostic_value(exc.details) if exc.details is not None else None
            err_payload = {
                "errorCode": exc.code,
                "step": exc.step,
                "category": exc.category,
                "recoveryHint": sanitize_text_urls(exc.recovery_hint) if exc.recovery_hint else None,
                "details": sanitized_details,
            }
            err_payload = {k: v for k, v in err_payload.items() if v is not None}
            self._finalize_terminal(
                job_id,
                status="FAILED",
                event_type="failed",
                progress=100,
                message=sanitized_msg,
                result=err_payload,
                error_code=exc.code,
                error_message=sanitized_msg,
                data=err_payload,
            )
        except Exception as exc:
            err_msg = f"Capture job failed unexpectedly ({type(exc).__name__})."
            err_data = {
                "errorCode": "JOB_INTERNAL_ERROR",
                "step": "capture_job_execution",
                "exceptionType": type(exc).__name__,
            }
            self._finalize_terminal(
                job_id,
                status="FAILED",
                event_type="failed",
                progress=100,
                message=err_msg,
                result=err_data,
                error_code="JOB_INTERNAL_ERROR",
                error_message=err_msg,
                data=err_data,
            )
        finally:
            self._tasks.pop(job_id, None)
            self._cancel_flags.pop(job_id, None)

    async def submit_ai_generate_job(self, req: StartAiGenerateJobRequest) -> JobResponse:
        if not req.userConfirmedSend:
            raise EngineAppError(
                422,
                "AI_SEND_CONFIRMATION_REQUIRED",
                "Model invocation requires explicit user confirmation after previewing the HTML snippet.",
                field_path="userConfirmedSend",
            )
        if not req.previewToken:
            raise EngineAppError(
                422,
                "AI_PREVIEW_REQUIRED",
                "Preview the payload before confirming AI generation.",
                field_path="previewToken",
            )

        token_hash = hashlib.sha256(req.previewToken.encode("utf-8")).hexdigest()
        request_fp = _canonical_request_fingerprint(
            {
                "projectId": req.projectId,
                "stage": req.stage,
                "task": req.task,
                "maxSnippetChars": req.maxSnippetChars,
                "failureContext": req.failureContext,
                "previewTokenHash": token_hash,
            }
        )

        with self._session_factory() as session:
            if req.idempotencyKey is not None:
                existing_by_key = session.execute(
                    select(Job).where(
                        Job.project_id == req.projectId,
                        Job.operation == "ai_generate",
                        Job.idempotency_key == req.idempotencyKey,
                    )
                ).scalar_one_or_none()
                if existing_by_key is not None:
                    return self._check_idempotent_job(session, existing_by_key, request_fp)

            existing_by_token = session.execute(
                select(Job).where(
                    Job.project_id == req.projectId,
                    Job.operation == "ai_generate",
                    Job.dedup_fingerprint == token_hash,
                )
            ).scalar_one_or_none()
            if existing_by_token is not None:
                if req.idempotencyKey is None and existing_by_token.idempotency_key is None:
                    return self._check_idempotent_job(
                        session,
                        existing_by_token,
                        request_fp,
                        field_path="previewToken",
                    )
                raise EngineAppError(
                    409,
                    "AI_PREVIEW_ALREADY_CONSUMED",
                    "This confirmed AI preview was already submitted by an earlier job. Please preview and confirm again.",
                    field_path="previewToken",
                )

        # Validate previewToken + fingerprint strictly and consume token before queueing job
        prepared = self._workbench.prepare_ai_generation(req, consume_token=True)

        with self._session_factory() as session:
            job_id = str(uuid.uuid4())
            now = _utc_now()
            job = Job(
                id=job_id,
                project_id=prepared.project_id,
                operation="ai_generate",
                status="QUEUED",
                idempotency_key=req.idempotencyKey,
                dedup_fingerprint=token_hash,
                stage=req.stage,
                progress=0,
                message=f"已确认发送预览，排队调用模型 {prepared.model_name}...",
                payload_summary_json=json.dumps(
                    {
                        "stage": req.stage,
                        "task": req.task,
                        "providerId": prepared.cfg.providerId,
                        "model": prepared.model_name,
                        "previewDigest": prepared.current_digest,
                        "requestFingerprint": request_fp,
                    },
                    ensure_ascii=False,
                ),
                cancel_requested=False,
                created_at=now,
                updated_at=now,
            )
            session.add(job)
            session.flush()
            self._append_event_in_session(
                session,
                job,
                event_type="status",
                status="QUEUED",
                progress=0,
                message=job.message,
                data={"stage": req.stage, "model": prepared.model_name},
                now=now,
            )
            try:
                session.commit()
            except IntegrityError:
                session.rollback()
                if req.idempotencyKey is not None:
                    existing = session.execute(
                        select(Job).where(
                            Job.project_id == req.projectId,
                            Job.operation == "ai_generate",
                            Job.idempotency_key == req.idempotencyKey,
                        )
                    ).scalar_one_or_none()
                    if existing is not None:
                        return self._check_idempotent_job(session, existing, request_fp)
                raise
            dto = self._job_to_dto(session, job, deduplicated=False)

        cancel_flag = asyncio.Event()
        self._cancel_flags[job_id] = cancel_flag
        task = asyncio.create_task(self._run_ai_generate_job(job_id, prepared, cancel_flag))
        self._tasks[job_id] = task
        return dto

    async def _run_ai_generate_job(
        self,
        job_id: str,
        prepared: WorkbenchService.PreparedAiGeneration,
        cancel_flag: asyncio.Event,
    ) -> None:
        try:
            if cancel_flag.is_set() or self._is_cancelled(job_id):
                self._finalize_terminal(
                    job_id,
                    status="CANCELLED",
                    event_type="cancelled",
                    progress=0,
                    message="模型任务在发送前已取消。",
                )
                return

            if not self._record_progress(
                job_id,
                status="RUNNING",
                event_type="progress",
                progress=20,
                message="已核验确认预览摘要，准备调用模型...",
                mark_started=True,
            ):
                return

            if not self._record_progress(
                job_id,
                status="RUNNING",
                event_type="progress",
                progress=55,
                message=f"正在等待 {prepared.cfg.providerId} ({prepared.model_name}) 返回规则候选...",
            ):
                return

            if not await self._verify_or_fail_stale_job(job_id, prepared):
                return

            resp = await self._workbench._ai_provider.generate(prepared.cfg, prepared.model_name, prepared.gen_req)

            if cancel_flag.is_set() or self._is_cancelled(job_id):
                self._record_cancelled_model_call(prepared)
                self._finalize_terminal(
                    job_id,
                    status="CANCELLED",
                    event_type="cancelled",
                    progress=55,
                    message="模型任务已取消，未生成候选规则。",
                )
                return

            if not self._record_progress(
                job_id,
                status="RUNNING",
                event_type="progress",
                progress=90,
                message="正在校验候选规则并记录审计...",
            ):
                return

            terminal_event: JobEventDto | None = None

            def _commit_ai_terminal(session: Session, gen_dto: GenerateCandidateResponse) -> None:
                nonlocal terminal_event
                if not gen_dto.ok:
                    safe_msg = self._workbench._ai_provider.redact(
                        gen_dto.errorMessage or "模型未返回有效候选。"
                    )
                    safe_err = (
                        self._workbench._ai_provider.redact(gen_dto.errorMessage)
                        if gen_dto.errorMessage
                        else None
                    )
                    terminal_event = self._write_terminal_in_tx(
                        session,
                        job_id,
                        status="FAILED",
                        event_type="failed",
                        progress=100,
                        message=safe_msg,
                        result={"ok": False, "usage": gen_dto.usage},
                        error_code=gen_dto.errorCode or "AI_GENERATION_FAILED",
                        error_message=safe_err,
                        data={"errorCode": gen_dto.errorCode},
                        cancel_flag=cancel_flag,
                    )
                    return

                cand_id = gen_dto.candidate.candidateId if gen_dto.candidate else None
                result_payload = {
                    "ok": True,
                    "candidateId": cand_id,
                    "providerId": gen_dto.providerId,
                    "model": gen_dto.model,
                    "usage": gen_dto.usage,
                }
                terminal_event = self._write_terminal_in_tx(
                    session,
                    job_id,
                    status="SUCCEEDED",
                    event_type="completed",
                    progress=100,
                    message=f"模型 {gen_dto.model} 已生成候选规则，请审核差异后手动确认应用。",
                    result=result_payload,
                    data=result_payload,
                    cancel_flag=cancel_flag,
                )

            self._workbench.persist_ai_generation_result(
                prepared,
                resp,
                on_before_commit=_commit_ai_terminal,
            )
            if terminal_event is not None:
                self._broadcast_event(job_id, terminal_event)
        except (asyncio.CancelledError, _JobCancelledDuringCommit):
            self._record_cancelled_model_call(prepared)
            self._finalize_terminal(
                job_id,
                status="CANCELLED",
                event_type="cancelled",
                progress=55,
                message="模型任务已取消，未生成候选规则。",
            )
        except Exception as exc:
            self._finalize_terminal(
                job_id,
                status="FAILED",
                event_type="failed",
                progress=100,
                message=self._workbench._ai_provider.redact(f"模型任务异常: {type(exc).__name__}"),
                error_code="JOB_INTERNAL_ERROR",
                error_message=self._workbench._ai_provider.redact(str(exc)),
                data={"errorCode": "JOB_INTERNAL_ERROR"},
            )
        finally:
            self._tasks.pop(job_id, None)
            self._cancel_flags.pop(job_id, None)

    def _record_cancelled_model_call(self, prepared: WorkbenchService.PreparedAiGeneration) -> None:
        with self._session_factory() as session:
            session.add(
                ModelCall(
                    id=str(uuid.uuid4()),
                    project_id=prepared.project_id,
                    provider_id=prepared.cfg.providerId,
                    task=prepared.task,
                    model=prepared.model_name,
                    stage=prepared.stage,
                    status="CANCELLED",
                    prompt_tokens=0,
                    completion_tokens=0,
                    total_tokens=0,
                    latency_ms=0,
                    error_code="JOB_CANCELLED",
                    error_message="Cancelled by user before candidate persistence.",
                    created_at=_utc_now(),
                )
            )
            session.commit()

    async def submit_repair_job(self, req: StartRepairJobRequest) -> JobResponse:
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

        token_hash = hashlib.sha256(req.previewToken.encode("utf-8")).hexdigest()
        op = req.task
        request_fp = _canonical_request_fingerprint(
            {
                "projectId": req.projectId,
                "task": req.task,
                "triggerKind": req.triggerKind,
                "testRunId": req.testRunId,
                "stage": req.stage,
                "baseVersionId": req.baseVersionId,
                "snapshotId": req.snapshotId,
                "reviewRunId": req.reviewRunId,
                "targetAdapters": [a.model_dump(mode="json") for a in req.targetAdapters],
                "keyword": req.keyword,
                "assertions": req.assertions.model_dump(mode="json") if req.assertions else None,
                "maxSnippetChars": req.maxSnippetChars,
                "userNote": req.userNote,
                "previewTokenHash": token_hash,
            }
        )

        with self._session_factory() as session:
            if req.idempotencyKey is not None:
                existing_by_key = session.execute(
                    select(Job).where(
                        Job.project_id == req.projectId,
                        Job.operation == op,
                        Job.idempotency_key == req.idempotencyKey,
                    )
                ).scalar_one_or_none()
                if existing_by_key is not None:
                    return self._check_idempotent_job(session, existing_by_key, request_fp)

            existing_by_token = session.execute(
                select(Job).where(
                    Job.project_id == req.projectId,
                    Job.operation.in_(("rule_review", "rule_repair")),
                    Job.dedup_fingerprint == token_hash,
                )
            ).scalar_one_or_none()
            if existing_by_token is not None:
                if req.idempotencyKey is None and existing_by_token.idempotency_key is None:
                    return self._check_idempotent_job(
                        session,
                        existing_by_token,
                        request_fp,
                        field_path="previewToken",
                    )
                raise EngineAppError(
                    409,
                    "AI_PREVIEW_ALREADY_CONSUMED",
                    "This confirmed repair preview was already submitted by an earlier job. Please preview and confirm again.",
                    field_path="previewToken",
                )

        prepared = self._workbench.prepare_repair_execution(req, consume_token=True)
        stage_label = ",".join(prepared.affected_stages)

        with self._session_factory() as session:
            job_id = str(uuid.uuid4())
            now = _utc_now()
            op_label = "模型规则审查" if op == "rule_review" else "模型规则修复"
            job = Job(
                id=job_id,
                project_id=prepared.project_id,
                operation=op,
                status="QUEUED",
                idempotency_key=req.idempotencyKey,
                dedup_fingerprint=token_hash,
                stage=stage_label[:32],
                progress=0,
                message=f"已确认发送预览，排队执行{op_label} ({prepared.model_name})...",
                payload_summary_json=json.dumps(
                    {
                        "task": op,
                        "affectedStages": list(prepared.affected_stages),
                        "providerId": prepared.cfg.providerId,
                        "model": prepared.model_name,
                        "previewDigest": prepared.current_digest,
                        "requestFingerprint": request_fp,
                    },
                    ensure_ascii=False,
                ),
                cancel_requested=False,
                created_at=now,
                updated_at=now,
            )
            session.add(job)
            session.flush()
            self._append_event_in_session(
                session,
                job,
                event_type="status",
                status="QUEUED",
                progress=0,
                message=job.message,
                data={"task": op, "model": prepared.model_name},
                now=now,
            )
            try:
                session.commit()
            except IntegrityError:
                session.rollback()
                if req.idempotencyKey is not None:
                    existing = session.execute(
                        select(Job).where(
                            Job.project_id == req.projectId,
                            Job.operation == op,
                            Job.idempotency_key == req.idempotencyKey,
                        )
                    ).scalar_one_or_none()
                    if existing is not None:
                        return self._check_idempotent_job(session, existing, request_fp)
                raise
            dto = self._job_to_dto(session, job, deduplicated=False)

        cancel_flag = asyncio.Event()
        self._cancel_flags[job_id] = cancel_flag
        task = asyncio.create_task(self._run_repair_job(job_id, prepared, cancel_flag))
        self._tasks[job_id] = task
        return dto

    async def _run_repair_job(
        self,
        job_id: str,
        prepared: WorkbenchService.PreparedRepairExecution,
        cancel_flag: asyncio.Event,
    ) -> None:
        try:
            if cancel_flag.is_set() or self._is_cancelled(job_id):
                self._finalize_terminal(
                    job_id,
                    status="CANCELLED",
                    event_type="cancelled",
                    progress=0,
                    message="审查/修复任务在发送前已取消。",
                )
                return

            if not self._record_progress(
                job_id,
                status="RUNNING",
                event_type="progress",
                progress=20,
                message="已核验确认预览摘要，准备调用绑定模型...",
                mark_started=True,
            ):
                return

            if not self._record_progress(
                job_id,
                status="RUNNING",
                event_type="progress",
                progress=55,
                message=f"正在等待 {prepared.cfg.providerId} ({prepared.model_name}) 返回{ '审查报告' if prepared.task == 'rule_review' else '修复补丁' }...",
            ):
                return

            if not await self._verify_or_fail_stale_job(job_id, prepared):
                return

            if prepared.task == "rule_review":
                assert prepared.review_req is not None
                resp: Any = await self._workbench._ai_provider.review_rules(
                    prepared.cfg, prepared.model_name, prepared.review_req
                )
            else:
                assert prepared.repair_req is not None
                resp = await self._workbench._ai_provider.repair_rules(
                    prepared.cfg, prepared.model_name, prepared.repair_req
                )

            if cancel_flag.is_set() or self._is_cancelled(job_id):
                self._record_cancelled_repair_model_call(prepared)
                self._finalize_terminal(
                    job_id,
                    status="CANCELLED",
                    event_type="cancelled",
                    progress=55,
                    message="审查/修复任务已取消，未生成候选或修改版本。",
                )
                return

            if not self._record_progress(
                job_id,
                status="RUNNING",
                event_type="progress",
                progress=90,
                message="正在校验补丁、适配器能力并在绑定快照上执行复测...",
            ):
                return

            terminal_event: JobEventDto | None = None

            def _commit_repair_terminal(session: Session, repair_dto: RepairRunResponse) -> None:
                nonlocal terminal_event
                if repair_dto.status == "FAILED":
                    terminal_event = self._write_terminal_in_tx(
                        session,
                        job_id,
                        status="FAILED",
                        event_type="failed",
                        progress=100,
                        message=repair_dto.errorMessage or "模型审查/修复调用失败。",
                        result={
                            "ok": False,
                            "repairId": repair_dto.repairId,
                            "status": repair_dto.status,
                            "usage": repair_dto.usage,
                        },
                        error_code=repair_dto.errorCode or "AI_REPAIR_FAILED",
                        error_message=repair_dto.errorMessage,
                        data={"errorCode": repair_dto.errorCode, "repairId": repair_dto.repairId},
                        cancel_flag=cancel_flag,
                    )
                    return

                result_payload = {
                    "ok": repair_dto.status == "REVIEW_REQUIRED",
                    "repairId": repair_dto.repairId,
                    "task": repair_dto.task,
                    "status": repair_dto.status,
                    "retestOk": repair_dto.retestOk,
                    "providerId": repair_dto.providerId,
                    "model": repair_dto.model,
                    "usage": repair_dto.usage,
                }
                msg = (
                    f"模型 {repair_dto.model} 已完成规则审查。"
                    if repair_dto.task == "rule_review"
                    else (
                        f"修复候选已通过校验与四段复测，请审阅差异后确认应用。"
                        if repair_dto.status == "REVIEW_REQUIRED"
                        else f"修复候选未通过校验或复测 ({repair_dto.errorCode or 'RETEST_FAILED'})，原规则保持不变。"
                    )
                )
                terminal_event = self._write_terminal_in_tx(
                    session,
                    job_id,
                    status="SUCCEEDED",
                    event_type="completed",
                    progress=100,
                    message=msg,
                    result=result_payload,
                    data=result_payload,
                    cancel_flag=cancel_flag,
                )

            self._workbench.persist_repair_result(
                prepared,
                resp,
                on_before_commit=_commit_repair_terminal,
            )
            if terminal_event is not None:
                self._broadcast_event(job_id, terminal_event)
        except (asyncio.CancelledError, _JobCancelledDuringCommit):
            self._record_cancelled_repair_model_call(prepared)
            self._finalize_terminal(
                job_id,
                status="CANCELLED",
                event_type="cancelled",
                progress=55,
                message="审查/修复任务已取消，结果未落盘。",
            )
        except Exception as exc:
            self._finalize_terminal(
                job_id,
                status="FAILED",
                event_type="failed",
                progress=100,
                message=f"审查/修复任务异常: {type(exc).__name__}",
                error_code="JOB_INTERNAL_ERROR",
                error_message=str(exc),
                data={"errorCode": "JOB_INTERNAL_ERROR"},
            )
        finally:
            self._tasks.pop(job_id, None)
            self._cancel_flags.pop(job_id, None)

    def _record_cancelled_repair_model_call(self, prepared: WorkbenchService.PreparedRepairExecution) -> None:
        with self._session_factory() as session:
            session.add(
                ModelCall(
                    id=str(uuid.uuid4()),
                    project_id=prepared.project_id,
                    provider_id=prepared.cfg.providerId,
                    task=prepared.task,
                    model=prepared.model_name,
                    stage=",".join(prepared.affected_stages)[:32],
                    status="CANCELLED",
                    prompt_tokens=0,
                    completion_tokens=0,
                    total_tokens=0,
                    latency_ms=0,
                    error_code="JOB_CANCELLED",
                    error_message="Cancelled by user before repair candidate persistence.",
                    created_at=_utc_now(),
                )
            )
            session.commit()

    def list_jobs(self, *, project_id: str | None = None, limit: int = 30) -> list[JobResponse]:
        with self._session_factory() as session:
            stmt = select(Job).order_by(Job.created_at.desc()).limit(limit)
            if project_id is not None:
                stmt = select(Job).where(Job.project_id == project_id).order_by(Job.created_at.desc()).limit(limit)
            rows = session.execute(stmt).scalars().all()
            return [self._job_to_dto(session, row) for row in rows]

    def get_job(self, job_id: str) -> JobResponse:
        with self._session_factory() as session:
            row = session.get(Job, job_id)
            if row is None:
                raise EngineAppError(404, "JOB_NOT_FOUND", f"Job '{job_id}' was not found.")
            return self._job_to_dto(session, row)

    async def cancel_job(self, job_id: str) -> JobResponse:
        now = _utc_now()
        dto_event: JobEventDto | None = None
        with self._session_factory() as session:
            row = session.get(Job, job_id)
            if row is None:
                raise EngineAppError(404, "JOB_NOT_FOUND", f"Job '{job_id}' was not found.")
            if row.status == "CANCELLED":
                return self._job_to_dto(session, row)
            if row.status in ("SUCCEEDED", "FAILED"):
                raise EngineAppError(
                    409,
                    "JOB_ALREADY_TERMINAL",
                    f"Job '{job_id}' already finished with status '{row.status}'.",
                )

            res = session.execute(
                update(Job)
                .where(Job.id == job_id, Job.status.in_(("QUEUED", "RUNNING")))
                .values(
                    status="CANCELLED",
                    cancel_requested=True,
                    message="任务已取消。",
                    finished_at=now,
                    updated_at=now,
                )
            )
            if res.rowcount != 1:
                session.rollback()
                refreshed = session.get(Job, job_id)
                if refreshed and refreshed.status == "CANCELLED":
                    return self._job_to_dto(session, refreshed)
                raise EngineAppError(409, "JOB_ALREADY_TERMINAL", f"Job '{job_id}' already finished.")

            session.expire(row)
            row = session.get(Job, job_id)
            assert row is not None
            dto_event = self._append_event_in_session(
                session,
                row,
                event_type="cancelled",
                status="CANCELLED",
                progress=row.progress,
                message="任务已取消。",
                data={"cancelled": True},
                now=now,
            )
            session.commit()
            result_dto = self._job_to_dto(session, row)

        flag = self._cancel_flags.get(job_id)
        if flag is not None:
            flag.set()
        task = self._tasks.get(job_id)
        if task is not None and not task.done():
            task.cancel()
        if dto_event is not None:
            self._broadcast_event(job_id, dto_event)
        return result_dto

    @staticmethod
    def _format_sse(ev: JobEventDto) -> str:
        payload = json.dumps(ev.model_dump(mode="json"), ensure_ascii=False)
        return f"id: {ev.seq}\nevent: {ev.eventType}\ndata: {payload}\n\n"

    async def stream_job_events(
        self,
        job_id: str,
        *,
        after_seq: int,
        request: Request,
    ) -> AsyncIterator[str]:
        with self._session_factory() as session:
            job = session.get(Job, job_id)
            if job is None:
                raise EngineAppError(404, "JOB_NOT_FOUND", f"Job '{job_id}' was not found.")

        queue: asyncio.Queue[JobEventDto | None] = asyncio.Queue()
        subs = self._subscribers.setdefault(job_id, set())
        subs.add(queue)
        last_sent_seq = after_seq
        keepalive_ticks = 0

        try:
            # Replay missed persisted events strictly > after_seq
            with self._session_factory() as session:
                job = session.get(Job, job_id)
                events = session.execute(
                    select(JobEvent)
                    .where(JobEvent.job_id == job_id, JobEvent.seq > after_seq)
                    .order_by(JobEvent.seq.asc())
                ).scalars().all()
                replayed = [self._event_to_dto(e) for e in events]
                is_terminal = job is None or job.status in TERMINAL_STATUSES

            for ev in replayed:
                last_sent_seq = ev.seq
                yield self._format_sse(ev)
                if ev.status in TERMINAL_STATUSES:
                    return

            if is_terminal:
                return

            while not self._shutdown_event.is_set():
                if await request.is_disconnected():
                    return
                try:
                    item = await asyncio.wait_for(queue.get(), timeout=0.5)
                except asyncio.TimeoutError:
                    keepalive_ticks += 1
                    if keepalive_ticks >= 10:
                        keepalive_ticks = 0
                        yield ": keepalive\n\n"
                    # Re-check DB terminal status in case terminal state happened concurrently
                    with self._session_factory() as session:
                        job = session.get(Job, job_id)
                        if job is not None and job.status in TERMINAL_STATUSES:
                            tail_events = session.execute(
                                select(JobEvent)
                                .where(JobEvent.job_id == job_id, JobEvent.seq > last_sent_seq)
                                .order_by(JobEvent.seq.asc())
                            ).scalars().all()
                            for te in tail_events:
                                dto = self._event_to_dto(te)
                                last_sent_seq = dto.seq
                                yield self._format_sse(dto)
                            return
                    continue

                if item is None:
                    return
                if item.seq <= last_sent_seq:
                    continue
                last_sent_seq = item.seq
                yield self._format_sse(item)
                if item.status in TERMINAL_STATUSES:
                    return
        finally:
            subs.discard(queue)
            if not subs:
                self._subscribers.pop(job_id, None)
