"""Independent PostgreSQL lease-based Worker executing 4-stage novel chain tests using private snapshots."""

from __future__ import annotations

import argparse
import hashlib
import json
import signal
import time
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable

from sqlalchemy import func, select, update
from sqlalchemy.orm import Session, sessionmaker

from core.runner import ChainAssertions, PageSample, StageName, test_chain_by_stage
from core.source_spec import SourceSpec

from .config import CloudConfig
from .db.models import (
    CloudJob,
    CloudJobEvent,
    CloudPageSnapshot,
    CloudRuleSet,
    CloudRuleSetSample,
    CloudTestResult,
    CloudTestRun,
)
from .db.session import create_cloud_session_factory, create_pg_engine, run_cloud_migrations
from .storage import PrivateObjectStorage

STAGE_ORDER: tuple[StageName, ...] = ("search", "detail", "toc", "content")


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


def _ensure_utc(dt: datetime) -> datetime:
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt


def _compute_samples_fingerprint(stage_snapshots: dict[str, dict[str, Any]]) -> str:
    normalized = {
        stage: {
            "snapshotId": info.get("snapshotId", ""),
            "pageUrl": info.get("pageUrl", ""),
            "sha256": info.get("sha256", ""),
        }
        for stage, info in sorted(stage_snapshots.items())
    }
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
        storage: PrivateObjectStorage,
        worker_id: str | None = None,
        lease_seconds: int = 30,
        poll_interval: float = 0.25,
        stage_delay_seconds: float = 0.0,
        mid_execution_hook: Callable[[str, int], None] | None = None,
        fail_before_commit_hook: Callable[[str, int], None] | None = None,
    ) -> None:
        self._session_factory = session_factory
        self._storage = storage
        self.worker_id = worker_id or f"cloud-worker-{uuid.uuid4().hex[:8]}"
        self._lease_seconds = max(1, int(lease_seconds))
        self._poll_interval = poll_interval
        self._stage_delay_seconds = stage_delay_seconds
        self._mid_execution_hook = mid_execution_hook
        self._fail_before_commit_hook = fail_before_commit_hook
        self._stop_requested = False

    def stop(self) -> None:
        self._stop_requested = True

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
                html = raw_bytes.decode(sn.encoding or "utf-8")
                samples_by_stage[st] = PageSample(
                    pageUrl=sn.page_url,
                    stage=st,
                    inputKind=sn.input_kind,  # type: ignore[arg-type]
                    html=html,
                    sha256=sn.sha256,
                    byteSize=sn.byte_size,
                    capturedAt=sn.captured_at,
                )
                sample_refs[st] = {
                    "snapshotId": sn.id,
                    "pageUrl": sn.page_url,
                    "sha256": sn.sha256,
                    "byteSize": sn.byte_size,
                    "storageKey": sn.storage_key,
                }

            self._heartbeat_and_check_active(
                job_id, attempt, stage="search", progress=30, message="正在使用私有快照执行四段联测..."
            )
            if self._mid_execution_hook is not None:
                self._mid_execution_hook(job_id, attempt)
            if self._stage_delay_seconds > 0:
                time.sleep(self._stage_delay_seconds)

            started_ms = time.monotonic()
            chain_res = test_chain_by_stage(spec, samples_by_stage, keyword=keyword, assertions=assertions)
            total_ms = int((time.monotonic() - started_ms) * 1000)

            self._heartbeat_and_check_active(
                job_id,
                attempt,
                stage="content",
                progress=85,
                message="四段规则执行完毕，准备原子写入结果...",
            )

            if self._fail_before_commit_hook is not None:
                self._fail_before_commit_hook(job_id, attempt)

            samples_fp = _compute_samples_fingerprint(sample_refs)
            test_run_id = str(uuid.uuid4())
            now = _utc_now()
            result_summary = {
                "testRunId": test_run_id,
                "ruleSetId": rs.id,
                "sourceId": source_id,
                "ok": chain_res.ok,
                "renderedSearchUrl": chain_res.renderedSearchUrl,
                "samplesFingerprint": samples_fp,
            }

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
        except Exception as exc:
            return self._finalize_failed(job_id, attempt, "WORKER_EXECUTION_FAILED", str(exc))

    def run_once(self) -> str | None:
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
    parser.add_argument("--storage-dir", type=Path, default=None)
    parser.add_argument("--worker-id", default=None)
    parser.add_argument("--lease-seconds", type=int, default=30)
    parser.add_argument("--poll-interval", type=float, default=0.25)
    parser.add_argument("--once", action="store_true", help="Drain queued jobs and exit.")
    args = parser.parse_args(argv)

    cfg = CloudConfig()
    if args.database_url:
        cfg.database_url = args.database_url
    if args.storage_dir:
        cfg.storage_dir = args.storage_dir
    if args.lease_seconds:
        cfg.worker_lease_seconds = args.lease_seconds

    run_cloud_migrations(cfg.database_url)
    engine = create_pg_engine(cfg.database_url)
    session_factory = create_cloud_session_factory(engine)
    storage = PrivateObjectStorage(cfg.storage_dir, max_object_bytes=cfg.max_export_bytes)
    worker = CloudWorker(
        session_factory=session_factory,
        storage=storage,
        worker_id=args.worker_id,
        lease_seconds=cfg.worker_lease_seconds,
        poll_interval=args.poll_interval,
    )

    def _handle_sig(_signum, _frame) -> None:
        worker.stop()

    signal.signal(signal.SIGINT, _handle_sig)
    signal.signal(signal.SIGTERM, _handle_sig)

    try:
        if args.once:
            count = worker.run_until_empty()
            print(f"[cloud-worker:{worker.worker_id}] Processed {count} queued job(s).", flush=True)
        else:
            print(f"[cloud-worker:{worker.worker_id}] Polling PostgreSQL queue...", flush=True)
            worker.run_forever()
    finally:
        engine.dispose()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
