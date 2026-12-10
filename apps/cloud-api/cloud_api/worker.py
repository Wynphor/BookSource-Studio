"""Independent PostgreSQL lease-based Worker executing 4-stage novel chain tests using private snapshots."""

from __future__ import annotations

import argparse
import hashlib
import json
import logging
import signal
import time
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable

from sqlalchemy import func, select, update
from sqlalchemy.orm import Session, sessionmaker

from core.runner import (
    ChainAssertions,
    PageSample,
    StageName,
    normalize_observed_redirects,
    test_chain_by_stage,
)
from core.source_spec import SourceSpec

from .config import CloudAppError, CloudConfig
from .db.models import (
    CloudJob,
    CloudJobEvent,
    CloudPageSnapshot,
    CloudRuleSet,
    CloudRuleSetContentPage,
    CloudRuleSetSample,
    CloudTestResult,
    CloudTestRun,
    CloudTestRunPagination,
)
from .db.safety import redact_database_url
from .db.session import create_cloud_session_factory, create_pg_engine, run_cloud_migrations
from .storage import ObjectStorageBackend, create_private_storage, retry_pending_storage_cleanups
from .sync_package import build_page_sample_from_bytes

STAGE_ORDER: tuple[StageName, ...] = ("search", "detail", "toc", "content")
logger = logging.getLogger(__name__)


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


def _ensure_utc(dt: datetime) -> datetime:
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt


def _compute_samples_fingerprint(
    stage_snapshots: dict[str, dict[str, Any]],
    content_pages: list[dict[str, Any]] | None = None,
) -> str:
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
    if content_pages:
        normalized["contentPages"] = [
            {
                "snapshotId": item.get("snapshotId", ""),
                "pageUrl": item.get("pageUrl", ""),
                "sha256": item.get("sha256", ""),
                **({"requestedUrl": item["requestedUrl"]} if item.get("requestedUrl") else {}),
            }
            for item in content_pages
        ]
    raw = json.dumps(normalized, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()


class WorkerUserCancelledError(Exception):
    """Raised ONLY when an authentic cancel_requested exists for the active attempt."""


class WorkerLeaseLostError(Exception):
    """Raised when this worker attempt no longer owns the active lease (timeout/reclaimed/completed)."""


class WorkerSimulatedCrashError(Exception):
    """Raised in tests to simulate an ungraceful worker crash leaving an expired lease."""


class CloudWorker:
    """Standalone background worker claiming jobs with PostgreSQL FOR UPDATE SKIP LOCKED."""

    def __init__(
        self,
        *,
        session_factory: sessionmaker[Session],
        storage: ObjectStorageBackend,
        worker_id: str | None = None,
        lease_seconds: int = 30,
        poll_interval: float = 0.25,
        stage_delay_seconds: float = 0.0,
        mid_execution_hook: Callable[[str, int], None] | None = None,
        fail_before_commit_hook: Callable[[str, int], None] | None = None,
        storage_cleanup_enabled: bool = True,
        storage_cleanup_interval_seconds: float = 60.0,
        storage_cleanup_batch_size: int = 50,
        clock: Callable[[], datetime] | None = None,
    ) -> None:
        self._session_factory = session_factory
        self._storage = storage
        self.worker_id = worker_id or f"cloud-worker-{uuid.uuid4().hex[:8]}"
        self._lease_seconds = max(1, int(lease_seconds))
        self._poll_interval = poll_interval
        self._stage_delay_seconds = stage_delay_seconds
        self._mid_execution_hook = mid_execution_hook
        self._fail_before_commit_hook = fail_before_commit_hook
        self._clock = clock or _utc_now
        self._storage_cleanup_enabled = bool(storage_cleanup_enabled)
        self._storage_cleanup_interval_seconds = max(0.01, float(storage_cleanup_interval_seconds))
        self._storage_cleanup_batch_size = max(1, int(storage_cleanup_batch_size))
        self._next_storage_cleanup_at: datetime | None = (
            _ensure_utc(self._clock()) + timedelta(seconds=self._storage_cleanup_interval_seconds)
            if self._storage_cleanup_enabled
            else None
        )
        self._last_storage_cleanup_at: datetime | None = None
        self._last_storage_cleanup_stats: dict[str, int] | None = None
        self._storage_cleanup_runs: int = 0
        self._storage_cleanup_errors: int = 0
        self._stop_requested = False

    def stop(self) -> None:
        self._stop_requested = True

    def _current_time(self, now: datetime | None = None) -> datetime:
        return _ensure_utc(now) if now is not None else _ensure_utc(self._clock())

    def run_storage_cleanup_once(
        self,
        *,
        now: datetime | None = None,
        ignore_disabled: bool = False,
    ) -> dict[str, int] | None:
        """Execute a single bounded cleanup batch for queued rollback objects."""
        if not self._storage_cleanup_enabled and not ignore_disabled:
            return None
        current = self._current_time(now)
        self._next_storage_cleanup_at = current + timedelta(seconds=self._storage_cleanup_interval_seconds)
        try:
            stats = retry_pending_storage_cleanups(
                self._storage,
                self._session_factory,
                limit=self._storage_cleanup_batch_size,
                now=current,
                worker_id=self.worker_id,
            )
            self._last_storage_cleanup_at = current
            self._last_storage_cleanup_stats = stats
            self._storage_cleanup_runs += 1
            if stats["processed"] > 0:
                logger.info(
                    "[cloud-worker:%s] Storage cleanup batch complete: %s",
                    self.worker_id,
                    json.dumps(stats, sort_keys=True),
                )
            return stats
        except Exception as exc:
            safe_msg = redact_database_url(self._storage.redact_text(str(exc)))
            self._storage_cleanup_errors += 1
            logger.warning(
                "[cloud-worker:%s] Storage cleanup round failed (%s): %s",
                self.worker_id,
                type(exc).__name__,
                safe_msg,
            )
            return None

    def run_storage_cleanup_if_due(self, *, now: datetime | None = None) -> dict[str, int] | None:
        if not self._storage_cleanup_enabled:
            return None
        current = self._current_time(now)
        if self._next_storage_cleanup_at is not None and current < self._next_storage_cleanup_at:
            return None
        return self.run_storage_cleanup_once(now=current)

    @staticmethod
    def _append_event(
        session: Session,
        job_id: str,
        *,
        event_type: str,
        status: str,
        progress: int,
        message: str,
        data: dict[str, Any] | None = None,
        now: datetime | None = None,
    ) -> None:
        ts = now or _utc_now()
        max_seq = session.execute(
            select(func.coalesce(func.max(CloudJobEvent.seq), 0)).where(CloudJobEvent.job_id == job_id)
        ).scalar_one()
        session.add(
            CloudJobEvent(
                id=str(uuid.uuid4()),
                job_id=job_id,
                seq=int(max_seq) + 1,
                event_type=event_type,
                status=status,
                progress=progress,
                message=message,
                data_json=json.dumps(data or {}, ensure_ascii=False),
                created_at=ts,
            )
        )
        session.flush()

    def _classify_ownership_loss(self, session: Session, job_id: str, attempt: int) -> Exception:
        """Distinguish a genuine user cancellation on this active attempt from lease ownership loss."""
        job = session.get(CloudJob, job_id)
        if (
            job is not None
            and job.status == "RUNNING"
            and job.worker_id == self.worker_id
            and job.attempt_count == attempt
            and job.cancel_requested
        ):
            return WorkerUserCancelledError(f"Job '{job_id}' attempt {attempt} cancelled by user.")
        return WorkerLeaseLostError(
            f"Worker '{self.worker_id}' attempt {attempt} lost lease ownership on job '{job_id}'."
        )

    def reclaim_expired_leases(self) -> int:
        """Re-queue interrupted jobs whose lease expired, or cancel/fail them consistently."""
        now = _utc_now()
        reclaimed = 0
        with self._session_factory() as session:
            expired_jobs = session.execute(
                select(CloudJob)
                .where(
                    CloudJob.status == "RUNNING",
                    CloudJob.lease_expires_at.is_not(None),
                    CloudJob.lease_expires_at < now,
                )
                .with_for_update(skip_locked=True)
            ).scalars().all()
            for job in expired_jobs:
                reclaimed += 1
                if job.cancel_requested:
                    job.status = "CANCELLED"
                    job.finished_at = now
                    job.updated_at = now
                    job.lease_expires_at = None
                    job.message = "租约到期且存在取消标记，任务已标记为取消。"
                    self._append_event(
                        session,
                        job.id,
                        event_type="cancelled",
                        status="CANCELLED",
                        progress=job.progress,
                        message=job.message,
                        data={"workerId": self.worker_id},
                        now=now,
                    )
                elif job.attempt_count < job.max_attempts:
                    job.status = "QUEUED"
                    job.worker_id = None
                    job.lease_expires_at = None
                    job.heartbeat_at = None
                    job.updated_at = now
                    job.message = f"上一 Worker 租约超时（attempt {job.attempt_count}/{job.max_attempts}），已自动恢复排队。"
                    self._append_event(
                        session,
                        job.id,
                        event_type="lease_expired_requeued",
                        status="QUEUED",
                        progress=job.progress,
                        message=job.message,
                        data={"reclaimedBy": self.worker_id, "previousAttempt": job.attempt_count},
                        now=now,
                    )
                else:
                    job.status = "FAILED"
                    job.error_code = "WORKER_LEASE_EXPIRED"
                    job.error_message = f"Exceeded maximum worker attempts ({job.max_attempts})."
                    job.finished_at = now
                    job.updated_at = now
                    job.lease_expires_at = None
                    job.message = "Worker 租约多次超时，已达到最大重试次数。"
                    self._append_event(
                        session,
                        job.id,
                        event_type="failed",
                        status="FAILED",
                        progress=job.progress,
                        message=job.message,
                        data={"errorCode": "WORKER_LEASE_EXPIRED"},
                        now=now,
                    )
            if reclaimed:
                session.commit()
        return reclaimed

    def claim_next_job(self) -> tuple[str, int] | None:
        """Atomically claim one QUEUED job using PostgreSQL FOR UPDATE SKIP LOCKED."""
        now = _utc_now()
        lease_until = now + timedelta(seconds=self._lease_seconds)
        with self._session_factory() as session:
            job = session.execute(
                select(CloudJob)
                .where(CloudJob.status == "QUEUED", CloudJob.cancel_requested.is_(False))
                .order_by(CloudJob.created_at.asc())
                .limit(1)
                .with_for_update(skip_locked=True)
            ).scalar_one_or_none()
            if job is None:
                session.rollback()
                return None

            new_attempt = job.attempt_count + 1
            job.status = "RUNNING"
            job.worker_id = self.worker_id
            job.attempt_count = new_attempt
            if job.started_at is None:
                job.started_at = now
            job.heartbeat_at = now
            job.lease_expires_at = lease_until
            job.updated_at = now
            job.progress = max(job.progress, 5)
            job.message = f"Worker '{self.worker_id}' 已认领任务（第 {new_attempt} 次执行）。"
            self._append_event(
                session,
                job.id,
                event_type="running",
                status="RUNNING",
                progress=job.progress,
                message=job.message,
                data={"workerId": self.worker_id, "attemptCount": new_attempt},
                now=now,
            )
            session.commit()
            return job.id, new_attempt

    def _heartbeat_and_check_active(self, job_id: str, attempt: int, *, stage: str, progress: int, message: str) -> None:
        now = _utc_now()
        lease_until = now + timedelta(seconds=self._lease_seconds)
        with self._session_factory() as session:
            res = session.execute(
                update(CloudJob)
                .where(
                    CloudJob.id == job_id,
                    CloudJob.status == "RUNNING",
                    CloudJob.worker_id == self.worker_id,
                    CloudJob.attempt_count == attempt,
                    CloudJob.cancel_requested.is_(False),
                    CloudJob.lease_expires_at.is_not(None),
                    CloudJob.lease_expires_at >= now,
                )
                .values(
                    stage=stage,
                    progress=progress,
                    message=message,
                    heartbeat_at=now,
                    lease_expires_at=lease_until,
                    updated_at=now,
                )
            )
            if res.rowcount != 1:
                exc = self._classify_ownership_loss(session, job_id, attempt)
                session.rollback()
                raise exc
            self._append_event(
                session,
                job_id,
                event_type="progress",
                status="RUNNING",
                progress=progress,
                message=message,
                data={"stage": stage, "workerId": self.worker_id, "attemptCount": attempt},
                now=now,
            )
            session.commit()

    def _finalize_cancelled(self, job_id: str, attempt: int) -> str:
        """Mark CANCELLED strictly if this active attempt still owns the job and cancel_requested is True."""
        now = _utc_now()
        with self._session_factory() as session:
            job = session.get(CloudJob, job_id)
            if job is None:
                return "LEASE_LOST"
            res = session.execute(
                update(CloudJob)
                .where(
                    CloudJob.id == job_id,
                    CloudJob.status == "RUNNING",
                    CloudJob.worker_id == self.worker_id,
                    CloudJob.attempt_count == attempt,
                    CloudJob.cancel_requested.is_(True),
                )
                .values(
                    status="CANCELLED",
                    finished_at=now,
                    updated_at=now,
                    lease_expires_at=None,
                    message="任务已取消，未写入任何测试结果。",
                )
            )
            if res.rowcount != 1:
                session.rollback()
                return "LEASE_LOST"
            self._append_event(
                session,
                job_id,
                event_type="cancelled",
                status="CANCELLED",
                progress=job.progress,
                message="任务已取消，未写入任何测试结果。",
                data={"workerId": self.worker_id, "attemptCount": attempt},
                now=now,
            )
            session.commit()
            return "CANCELLED"

    def _finalize_failed(self, job_id: str, attempt: int, error_code: str, error_message: str) -> str:
        now = _utc_now()
        with self._session_factory() as session:
            res = session.execute(
                update(CloudJob)
                .where(
                    CloudJob.id == job_id,
                    CloudJob.status == "RUNNING",
                    CloudJob.worker_id == self.worker_id,
                    CloudJob.attempt_count == attempt,
                    CloudJob.cancel_requested.is_(False),
                    CloudJob.lease_expires_at.is_not(None),
                    CloudJob.lease_expires_at >= now,
                )
                .values(
                    status="FAILED",
                    error_code=error_code,
                    error_message=error_message,
                    finished_at=now,
                    updated_at=now,
                    lease_expires_at=None,
                    message=f"Worker 执行失败：{error_code}",
                )
            )
            if res.rowcount != 1:
                session.rollback()
                return "LEASE_LOST"
            job = session.get(CloudJob, job_id)
            assert job is not None
            self._append_event(
                session,
                job_id,
                event_type="failed",
                status="FAILED",
                progress=job.progress,
                message=job.message,
                data={"errorCode": error_code, "workerId": self.worker_id, "attemptCount": attempt},
                now=now,
            )
            session.commit()
            return "FAILED"

    def execute_claimed_job(self, job_id: str, attempt: int) -> str:
        """Execute a claimed chain_test job using verified private snapshots and commit atomically."""
        try:
            now_check = _utc_now()
            with self._session_factory() as session:
                job = session.get(CloudJob, job_id)
                if job is None:
                    raise WorkerLeaseLostError("Job missing.")
                if job.status != "RUNNING" or job.worker_id != self.worker_id or job.attempt_count != attempt:
                    raise WorkerLeaseLostError("Job ownership changed before execution.")
                if job.cancel_requested:
                    raise WorkerUserCancelledError("Job cancelled by user before execution.")
                if job.lease_expires_at is None or _ensure_utc(job.lease_expires_at) < now_check:
                    raise WorkerLeaseLostError("Lease expired before execution started.")

                payload = json.loads(job.payload_json)
                source_id = str(payload["sourceId"])
                rule_set_id = str(payload["ruleSetId"])
                keyword = str(payload["keyword"])
                assertions_raw = payload.get("assertions")
                assertions = ChainAssertions.model_validate(assertions_raw) if assertions_raw else None

                rs = session.get(CloudRuleSet, rule_set_id)
                if rs is None or rs.owner_id != job.owner_id or rs.source_id != source_id:
                    raise ValueError(f"RuleSet '{rule_set_id}' not accessible for job '{job_id}'.")
                spec = SourceSpec.model_validate(json.loads(rs.spec_json))

                links = session.execute(
                    select(CloudRuleSetSample, CloudPageSnapshot)
                    .join(CloudPageSnapshot, CloudRuleSetSample.snapshot_id == CloudPageSnapshot.id)
                    .where(CloudRuleSetSample.rule_set_id == rs.id)
                ).all()
                snaps_by_stage: dict[StageName, CloudPageSnapshot] = {
                    ln.stage: sn for ln, sn in links  # type: ignore[misc]
                }
                cp_links = session.execute(
                    select(CloudRuleSetContentPage, CloudPageSnapshot)
                    .join(CloudPageSnapshot, CloudRuleSetContentPage.snapshot_id == CloudPageSnapshot.id)
                    .where(CloudRuleSetContentPage.rule_set_id == rs.id)
                    .order_by(CloudRuleSetContentPage.page_index.asc())
                ).all()
                cp_pairs: list[tuple[str | None, CloudPageSnapshot]] = [
                    (cp.requested_url, sn) for cp, sn in cp_links
                ]
                owner_id = job.owner_id
                project_id = job.project_id

            if any(st not in snaps_by_stage for st in STAGE_ORDER):
                raise ValueError(f"RuleSet '{rule_set_id}' missing required 4 stage snapshots.")

            samples_by_stage: dict[StageName, PageSample] = {}
            sample_refs: dict[str, dict[str, Any]] = {}
            for st in STAGE_ORDER:
                sn = snaps_by_stage[st]
                raw_bytes = self._storage.get_bytes(
                    sn.storage_key,
                    expected_owner_id=owner_id,
                    expected_project_id=project_id,
                    expected_sha256=sn.sha256,
                    expected_byte_size=sn.byte_size,
                )
                sn_req_method = sn.request_method if sn.request_method in ("GET", "POST") else None
                sn_sample_fmt = sn.sample_format if sn.sample_format in ("html", "json") else None
                sn_obs_redirects = (
                    normalize_observed_redirects(json.loads(sn.observed_redirects_json))
                    if sn.observed_redirects_json is not None
                    else None
                )
                samples_by_stage[st] = build_page_sample_from_bytes(
                    raw=raw_bytes,
                    page_url=sn.page_url,
                    requested_url=sn.requested_url,
                    stage=st,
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
                stage_ref: dict[str, Any] = {
                    "snapshotId": sn.id,
                    "pageUrl": sn.page_url,
                    "sha256": sn.sha256,
                    "byteSize": sn.byte_size,
                    "storageKey": sn.storage_key,
                }
                if sn.requested_url:
                    stage_ref["requestedUrl"] = sn.requested_url
                if sn_req_method is not None:
                    stage_ref["requestMethod"] = sn_req_method
                if sn.request_body_sha256 is not None:
                    stage_ref["requestBodySha256"] = sn.request_body_sha256
                if sn_obs_redirects is not None:
                    stage_ref["observedRedirects"] = sn_obs_redirects
                if sn_sample_fmt is not None:
                    stage_ref["sampleFormat"] = sn_sample_fmt
                sample_refs[st] = stage_ref

            cont_samples: list[PageSample] = []
            content_page_refs: list[dict[str, Any]] = []
            for req_url, cp_sn in cp_pairs:
                raw_cp = self._storage.get_bytes(
                    cp_sn.storage_key,
                    expected_owner_id=owner_id,
                    expected_project_id=project_id,
                    expected_sha256=cp_sn.sha256,
                    expected_byte_size=cp_sn.byte_size,
                )
                effective_cp_req_url = req_url or cp_sn.requested_url
                cp_sample_fmt = cp_sn.sample_format if cp_sn.sample_format in ("html", "json") else None
                cont_samples.append(
                    build_page_sample_from_bytes(
                        raw=raw_cp,
                        page_url=cp_sn.page_url,
                        requested_url=effective_cp_req_url,
                        stage="content",
                        input_kind=cp_sn.input_kind,
                        encoding=cp_sn.encoding,
                        sample_format=cp_sample_fmt,  # type: ignore[arg-type]
                        expected_sha256=cp_sn.sha256,
                        expected_byte_size=cp_sn.byte_size,
                        captured_at=cp_sn.captured_at,
                    )
                )
                cp_ref: dict[str, Any] = {
                    "snapshotId": cp_sn.id,
                    "ownerId": owner_id,
                    "projectId": project_id,
                    "websiteId": cp_sn.website_id,
                    "stage": cp_sn.stage,
                    "status": cp_sn.status,
                    "storageKey": cp_sn.storage_key,
                    "sha256": cp_sn.sha256,
                    "byteSize": cp_sn.byte_size,
                    "encoding": cp_sn.encoding,
                    "pageUrl": cp_sn.page_url,
                    "requestedUrl": effective_cp_req_url,
                    "inputKind": cp_sn.input_kind,
                    "capturedAt": _ensure_utc(cp_sn.captured_at).isoformat(),
                }
                if cp_sample_fmt is not None:
                    cp_ref["sampleFormat"] = cp_sample_fmt
                content_page_refs.append(cp_ref)

            self._heartbeat_and_check_active(
                job_id, attempt, stage="search", progress=30, message="正在使用私有快照执行四段联测..."
            )
            if self._mid_execution_hook is not None:
                self._mid_execution_hook(job_id, attempt)
            if self._stage_delay_seconds > 0:
                time.sleep(self._stage_delay_seconds)

            started_ms = time.monotonic()
            chain_res = test_chain_by_stage(
                spec,
                samples_by_stage,
                keyword=keyword,
                assertions=assertions,
                content_continuation_samples=cont_samples if cont_samples else None,
            )
            total_ms = int((time.monotonic() - started_ms) * 1000)

            content_pg = chain_res.stages["content"].pagination if "content" in chain_res.stages else None
            if content_pg is not None:
                ref_by_urls = {
                    (item["pageUrl"], item.get("requestedUrl")): item["snapshotId"]
                    for item in content_page_refs
                }
                for trace in content_pg.pages:
                    if trace.pageIndex == 1:
                        trace.snapshotId = sample_refs["content"]["snapshotId"]
                    else:
                        idx = trace.pageIndex - 2
                        if 0 <= idx < len(content_page_refs) and content_page_refs[idx]["pageUrl"] == trace.pageUrl:
                            trace.snapshotId = content_page_refs[idx]["snapshotId"]
                        elif (trace.pageUrl, trace.requestedUrl) in ref_by_urls:
                            trace.snapshotId = ref_by_urls[(trace.pageUrl, trace.requestedUrl)]

            self._heartbeat_and_check_active(
                job_id,
                attempt,
                stage="content",
                progress=85,
                message="四段规则执行完毕，准备原子写入结果...",
            )

            if self._fail_before_commit_hook is not None:
                self._fail_before_commit_hook(job_id, attempt)

            samples_fp = _compute_samples_fingerprint(sample_refs, content_page_refs)
            test_run_id = str(uuid.uuid4())
            now = _utc_now()
            result_summary: dict[str, Any] = {
                "testRunId": test_run_id,
                "ruleSetId": rs.id,
                "sourceId": source_id,
                "ok": chain_res.ok,
                "renderedSearchUrl": chain_res.renderedSearchUrl,
                "samplesFingerprint": samples_fp,
            }
            if chain_res.renderedSearchRequest is not None:
                result_summary["renderedSearchRequest"] = chain_res.renderedSearchRequest

            with self._session_factory() as session:
                res = session.execute(
                    update(CloudJob)
                    .where(
                        CloudJob.id == job_id,
                        CloudJob.status == "RUNNING",
                        CloudJob.worker_id == self.worker_id,
                        CloudJob.attempt_count == attempt,
                        CloudJob.cancel_requested.is_(False),
                        CloudJob.lease_expires_at.is_not(None),
                        CloudJob.lease_expires_at >= now,
                    )
                    .values(
                        status="SUCCEEDED",
                        stage="content",
                        progress=100,
                        message="四段小说联测完成并已持久化。" if chain_res.ok else "四段小说联测完成（含断言或规则错误）。",
                        result_json=json.dumps(result_summary, ensure_ascii=False),
                        finished_at=now,
                        updated_at=now,
                        lease_expires_at=None,
                    )
                )
                if res.rowcount != 1:
                    exc = self._classify_ownership_loss(session, job_id, attempt)
                    session.rollback()
                    raise exc

                run_row = CloudTestRun(
                    id=test_run_id,
                    owner_id=owner_id,
                    project_id=project_id,
                    source_id=source_id,
                    rule_set_id=rs.id,
                    job_id=job_id,
                    keyword=keyword,
                    rendered_search_url=chain_res.renderedSearchUrl,
                    spec_sha256=rs.spec_sha256,
                    samples_fingerprint=samples_fp,
                    sample_refs_json=json.dumps(sample_refs, ensure_ascii=False),
                    assertions_json=(
                        json.dumps(assertions.model_dump(mode="json", exclude_none=True), ensure_ascii=False)
                        if assertions
                        else None
                    ),
                    ok=chain_res.ok,
                    diagnostics_json=json.dumps(
                        [d.model_dump(mode="json") for d in chain_res.diagnostics], ensure_ascii=False
                    ),
                    duration_ms=total_ms,
                    created_at=now,
                )
                session.add(run_row)
                session.flush()

                for st_name, st_res in chain_res.stages.items():
                    session.add(
                        CloudTestResult(
                            id=str(uuid.uuid4()),
                            test_run_id=test_run_id,
                            stage=st_name,
                            ok=st_res.ok,
                            match_count=st_res.matchCount,
                            missing_fields_json=json.dumps(st_res.missingFields, ensure_ascii=False),
                            extracted_summary_json=(
                                json.dumps(st_res.extracted, ensure_ascii=False)
                                if st_res.extracted is not None
                                else None
                            ),
                            diagnostics_json=json.dumps(
                                [d.model_dump(mode="json") for d in st_res.diagnostics], ensure_ascii=False
                            ),
                            sample_summary_json=json.dumps(st_res.sampleSummary, ensure_ascii=False),
                            duration_ms=st_res.durationMs,
                        )
                    )

                if chain_res.contentVerificationScope is not None or content_page_refs or content_pg is not None:
                    session.add(
                        CloudTestRunPagination(
                            test_run_id=test_run_id,
                            content_verification_scope=chain_res.contentVerificationScope,
                            content_page_refs_json=(
                                json.dumps(content_page_refs, ensure_ascii=False) if content_page_refs else None
                            ),
                            content_pagination_json=(
                                json.dumps(content_pg.model_dump(mode="json"), ensure_ascii=False)
                                if content_pg is not None
                                else None
                            ),
                        )
                    )

                self._append_event(
                    session,
                    job_id,
                    event_type="succeeded",
                    status="SUCCEEDED",
                    progress=100,
                    message="四段小说联测完成并已持久化。" if chain_res.ok else "四段小说联测完成（含断言或规则错误）。",
                    data=result_summary,
                    now=now,
                )
                session.commit()
                return "SUCCEEDED"

        except WorkerLeaseLostError:
            return "LEASE_LOST"
        except WorkerUserCancelledError:
            return self._finalize_cancelled(job_id, attempt)
        except WorkerSimulatedCrashError:
            return "CRASH_SIMULATED"
        except CloudAppError as exc:
            return self._finalize_failed(job_id, attempt, exc.code, self._storage.redact_text(exc.message))
        except Exception as exc:
            return self._finalize_failed(job_id, attempt, "WORKER_EXECUTION_FAILED", self._storage.redact_text(str(exc)))

    def run_once(self) -> str | None:
        self.run_storage_cleanup_if_due()
        self.reclaim_expired_leases()
        claimed = self.claim_next_job()
        if claimed is None:
            return None
        job_id, attempt = claimed
        return self.execute_claimed_job(job_id, attempt)

    def run_until_empty(self, *, max_jobs: int = 100) -> int:
        processed = 0
        while processed < max_jobs and not self._stop_requested:
            if self.run_once() is None:
                break
            processed += 1
        return processed

    def run_forever(self) -> None:
        while not self._stop_requested:
            did_work = self.run_once()
            if did_work is None:
                time.sleep(self._poll_interval)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="BookSource Studio P4 Cloud Worker")
    parser.add_argument("--database-url", default=None)
    parser.add_argument("--storage-backend", choices=("local", "s3"), default=None)
    parser.add_argument("--storage-dir", type=Path, default=None)
    parser.add_argument("--worker-id", default=None)
    parser.add_argument("--lease-seconds", type=int, default=30)
    parser.add_argument("--poll-interval", type=float, default=0.25)
    parser.add_argument("--disable-storage-cleanup", action="store_true")
    parser.add_argument("--storage-cleanup-interval-seconds", type=float, default=None)
    parser.add_argument("--storage-cleanup-batch-size", type=int, default=None)
    parser.add_argument("--run-storage-cleanup", action="store_true", help="Run one cleanup retry batch in --once mode.")
    parser.add_argument("--once", action="store_true", help="Drain queued jobs and exit.")
    args = parser.parse_args(argv)

    cfg = CloudConfig(
        **(
            {"storage_backend": args.storage_backend}
            if args.storage_backend is not None
            else {}
        ),
        **(
            {"database_url": args.database_url}
            if args.database_url is not None
            else {}
        ),
        **(
            {"storage_dir": args.storage_dir}
            if args.storage_dir is not None
            else {}
        ),
        **(
            {"worker_lease_seconds": args.lease_seconds}
            if args.lease_seconds
            else {}
        ),
        **({"storage_cleanup_enabled": False} if args.disable_storage_cleanup else {}),
        **(
            {"storage_cleanup_interval_seconds": args.storage_cleanup_interval_seconds}
            if args.storage_cleanup_interval_seconds is not None
            else {}
        ),
        **(
            {"storage_cleanup_batch_size": args.storage_cleanup_batch_size}
            if args.storage_cleanup_batch_size is not None
            else {}
        ),
    )

    run_cloud_migrations(cfg.database_url)
    engine = create_pg_engine(cfg.database_url)
    session_factory = create_cloud_session_factory(engine)
    storage = create_private_storage(cfg)
    worker = CloudWorker(
        session_factory=session_factory,
        storage=storage,
        worker_id=args.worker_id,
        lease_seconds=cfg.worker_lease_seconds,
        poll_interval=args.poll_interval,
        storage_cleanup_enabled=cfg.storage_cleanup_enabled,
        storage_cleanup_interval_seconds=cfg.storage_cleanup_interval_seconds,
        storage_cleanup_batch_size=cfg.storage_cleanup_batch_size,
    )

    def _handle_sig(_signum, _frame) -> None:
        worker.stop()

    signal.signal(signal.SIGINT, _handle_sig)
    signal.signal(signal.SIGTERM, _handle_sig)

    try:
        if args.once:
            if args.run_storage_cleanup:
                cleanup_stats = worker.run_storage_cleanup_once()
                if cleanup_stats is not None:
                    print(
                        f"[cloud-worker:{worker.worker_id}] Cleanup batch: {json.dumps(cleanup_stats, sort_keys=True)}",
                        flush=True,
                    )
            count = worker.run_until_empty()
            print(f"[cloud-worker:{worker.worker_id}] Processed {count} queued job(s).", flush=True)
        else:
            print(f"[cloud-worker:{worker.worker_id}] Polling PostgreSQL queue...", flush=True)
            worker.run_forever()
    finally:
        storage.close()
        engine.dispose()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
