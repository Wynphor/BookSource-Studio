"""Preview-scoped cleanup of unreferenced local snapshots with durable file retries."""

from __future__ import annotations

import hashlib
import json
import logging
import os
import secrets
import stat
import time
from collections import Counter
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta, timezone
from pathlib import Path
from threading import Event, RLock, Thread

from sqlalchemy import bindparam, select, text
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session, sessionmaker

from ..db.models import (
    Job,
    PageSnapshot,
    PendingSnapshotDeletion,
    Project,
    RepairRun,
    RuleSetContentPage,
    RuleSetSample,
    RuleSetTocPage,
    SnapshotRetentionPolicy,
    SourceDraftContentPages,
    SourceDraftTocPages,
    SourceModel,
    TestResult,
    TestRun,
    TestRunPagination,
    TestRunTocPagination,
    Website,
)
from ..db.session import resolve_snapshot_path
from ..security import EngineAppError
from ..snapshot_retention_schemas import (
    ProtectedSnapshot,
    SnapshotCleanupPreview,
    SnapshotCleanupResult,
    SnapshotProtection,
    SnapshotRetentionSettings,
)

_PREVIEW_TTL = 1800
logger = logging.getLogger(__name__)


@dataclass(slots=True)
class ScheduledSnapshotCleanupReport:
    ranAt: str
    projectsScanned: int = 0
    projectsSkippedBusy: int = 0
    projectsFailed: int = 0
    removedSnapshotCount: int = 0
    releasedBytes: int = 0
    pendingFileCount: int = 0
    errors: list[dict[str, str]] = field(default_factory=list)


@dataclass(frozen=True)
class _CleanupPlan:
    id: str
    live_ids: frozenset[str]
    pending_ids: frozenset[str]
    expires_at: float


def _utc(value: datetime) -> datetime:
    return value.replace(tzinfo=timezone.utc) if value.tzinfo is None else value.astimezone(timezone.utc)


def _path_key(rel_path: str) -> str:
    return os.path.normcase(os.path.normpath(rel_path.replace("\\", "/")))


def _report_snapshot_ids(value: object) -> Iterator[str]:
    """Read snapshot IDs from the historical summaries and pagination traces."""
    if isinstance(value, dict):
        for key, child in value.items():
            if key == "snapshotId" and isinstance(child, str):
                yield child
            elif key == "stageSnapshotIds" and isinstance(child, dict):
                yield from (item for item in child.values() if isinstance(item, str))
            else:
                yield from _report_snapshot_ids(child)
    elif isinstance(value, list):
        for item in value:
            yield from _report_snapshot_ids(item)


class SnapshotRetentionService:
    def __init__(
        self,
        session_factory: sessionmaker[Session],
        snapshots_dir: Path,
        *,
        clock: Callable[[], datetime] | None = None,
    ) -> None:
        self._session_factory = session_factory
        self._snapshots_dir = snapshots_dir
        self._clock = clock or (lambda: datetime.now(timezone.utc))
        self._lock = RLock()
        self._active: Counter[str] = Counter()
        self._plans: dict[tuple[str, str], _CleanupPlan] = {}

    def _now(self, now: datetime | None = None) -> datetime:
        return _utc(now) if now is not None else _utc(self._clock())

    def _is_project_busy(self, session: Session, project_id: str) -> bool:
        if self._active[project_id] > 0:
            return True
        return bool(
            session.scalar(
                select(Job.id)
                .where(Job.project_id == project_id, Job.status.in_(("QUEUED", "RUNNING")))
                .limit(1)
            )
        )

    @contextmanager
    def using_project(self, project_id: str) -> Iterator[None]:
        """Protect samples while an inline operation can still use them."""
        with self._lock:
            self._active[project_id] += 1
        try:
            yield
        finally:
            with self._lock:
                self._active[project_id] -= 1
                if not self._active[project_id]:
                    del self._active[project_id]

    @contextmanager
    def using_website(self, website_id: str) -> Iterator[None]:
        with self._session_factory() as session:
            project_id = session.scalar(select(Website.project_id).where(Website.id == website_id))
        if project_id is None:
            raise EngineAppError(404, "WEBSITE_NOT_FOUND", f"Website '{website_id}' was not found.")
        with self.using_project(project_id):
            yield

    @staticmethod
    def _require_project(session: Session, project_id: str) -> None:
        if session.get(Project, project_id) is None:
            raise EngineAppError(404, "PROJECT_NOT_FOUND", "找不到本地项目。")

    @staticmethod
    def _retention_days(session: Session, project_id: str) -> int | None:
        policy = session.get(SnapshotRetentionPolicy, project_id)
        return policy.retention_days if policy is not None else None

    def get_settings(self, project_id: str) -> SnapshotRetentionSettings:
        with self._session_factory() as session:
            self._require_project(session, project_id)
            return SnapshotRetentionSettings(retentionDays=self._retention_days(session, project_id))

    def save_settings(self, project_id: str, days: int | None) -> SnapshotRetentionSettings:
        with self._session_factory() as session:
            session.execute(text("BEGIN IMMEDIATE"))
            self._require_project(session, project_id)
            policy = session.get(SnapshotRetentionPolicy, project_id)
            if days is None:
                if policy is not None:
                    session.delete(policy)
            elif policy is None:
                session.add(SnapshotRetentionPolicy(project_id=project_id, retention_days=days))
            else:
                policy.retention_days = days
            session.commit()
        return SnapshotRetentionSettings(retentionDays=days)

    @staticmethod
    def _snapshots(session: Session, project_id: str) -> list[PageSnapshot]:
        return list(session.scalars(
            select(PageSnapshot)
            .join(Website, Website.id == PageSnapshot.website_id)
            .where(Website.project_id == project_id)
            .order_by(PageSnapshot.captured_at, PageSnapshot.id)
        ))

    @staticmethod
    def _pending(session: Session, project_id: str) -> list[PendingSnapshotDeletion]:
        return list(session.scalars(
            select(PendingSnapshotDeletion)
            .where(PendingSnapshotDeletion.project_id == project_id)
            .order_by(PendingSnapshotDeletion.snapshot_id)
        ))

    def _references(
        self, session: Session, project_id: str, snapshots: list[PageSnapshot],
    ) -> dict[SnapshotProtection, set[str]]:
        try:
            draft: set[str] = set()
            for stages, pages, toc_pages in session.execute(
                select(
                    SourceModel.draft_samples_json,
                    SourceDraftContentPages.content_pages_json,
                    SourceDraftTocPages.toc_pages_json,
                )
                .outerjoin(SourceDraftContentPages, SourceDraftContentPages.source_id == SourceModel.id)
                .outerjoin(SourceDraftTocPages, SourceDraftTocPages.source_id == SourceModel.id)
                .where(SourceModel.project_id == project_id)
            ):
                draft.update(json.loads(stages or "{}").values())
                draft.update(json.loads(pages or "[]"))
                draft.update(json.loads(toc_pages or "[]"))

            versions: set[str] = set()
            for column in (RuleSetSample.snapshot_id, RuleSetContentPage.snapshot_id, RuleSetTocPage.snapshot_id):
                versions.update(session.scalars(
                    select(column)
                    .join(PageSnapshot, PageSnapshot.id == column)
                    .join(Website, Website.id == PageSnapshot.website_id)
                    .where(Website.project_id == project_id)
                ))

            test_runs: set[str] = set()
            for row in session.execute(
                select(
                    TestRun.sample_refs_json,
                    TestRunPagination.content_page_refs_json,
                    TestRunPagination.content_pagination_json,
                    TestRunTocPagination.toc_page_refs_json,
                    TestRunTocPagination.toc_pagination_json,
                )
                .outerjoin(TestRunPagination, TestRunPagination.test_run_id == TestRun.id)
                .outerjoin(TestRunTocPagination, TestRunTocPagination.test_run_id == TestRun.id)
                .where(TestRun.project_id == project_id)
            ):
                for payload in row:
                    if payload:
                        test_runs.update(_report_snapshot_ids(json.loads(payload)))
            for payload in session.scalars(
                select(TestResult.sample_summary_json).join(TestRun).where(TestRun.project_id == project_id)
            ):
                test_runs.update(_report_snapshot_ids(json.loads(payload)))

            repairs: set[str] = set()
            for row in session.execute(
                select(RepairRun.bound_samples_json, RepairRun.sent_preview_json, RepairRun.retest_report_json)
                .where(RepairRun.project_id == project_id)
            ):
                for payload in row:
                    if payload:
                        repairs.update(_report_snapshot_ids(json.loads(payload)))
        except (TypeError, ValueError, AttributeError, RecursionError) as exc:
            raise EngineAppError(422, "SNAPSHOT_REFERENCES_INVALID", "无法核对项目快照引用，清理已停止。") from exc

        # Existing queued jobs can carry prepared samples in memory rather than in the job summary.
        busy = self._active[project_id] or session.scalar(
            select(Job.id).where(Job.project_id == project_id, Job.status.in_(("QUEUED", "RUNNING"))).limit(1)
        )
        return {
            "draft": draft,
            "versions": versions,
            "testRuns": test_runs,
            "repairs": repairs,
            "activeTasks": {snapshot.id for snapshot in snapshots} if busy else set(),
        }

    def _eligible(
        self, session: Session, project_id: str, days: int | None, snapshots: list[PageSnapshot],
        only_ids: frozenset[str] | None = None,
        *,
        now: datetime | None = None,
    ) -> tuple[list[tuple[PageSnapshot, int]], list[ProtectedSnapshot], int, int]:
        cutoff = self._now(now) - timedelta(days=days) if days is not None else None
        refs = self._references(session, project_id, snapshots)
        candidates: list[tuple[PageSnapshot, int]] = []
        protected: list[ProtectedSnapshot] = []
        retained = unsafe = 0
        paths = Counter(_path_key(path) for path in session.scalars(select(PageSnapshot.rel_path)))
        for snapshot in snapshots:
            if only_ids is not None and snapshot.id not in only_ids:
                continue
            reasons = [reason for reason, ids in refs.items() if snapshot.id in ids]
            captured_at = _utc(snapshot.captured_at)
            if reasons:
                protected.append(ProtectedSnapshot(
                    snapshotId=snapshot.id, stage=snapshot.stage, capturedAt=captured_at.isoformat(), reasons=reasons,
                ))
            elif cutoff is None or captured_at >= cutoff:
                retained += 1
            else:
                try:
                    if paths[_path_key(snapshot.rel_path)] != 1:
                        raise ValueError("Aliased snapshot path.")
                    _, size = self._inspect(snapshot.rel_path)
                except (OSError, ValueError):
                    unsafe += 1
                else:
                    candidates.append((snapshot, size))
        return candidates, protected, retained, unsafe

    def _inspect(self, rel_path: str) -> tuple[Path, int]:
        path = resolve_snapshot_path(self._snapshots_dir, rel_path, for_deletion=True)
        try:
            info = path.lstat()
        except FileNotFoundError:
            return path, 0
        if not stat.S_ISREG(info.st_mode):
            raise ValueError("Snapshot path is not a regular file.")
        return path, info.st_size

    def preview(self, project_id: str, owner: str) -> SnapshotCleanupPreview:
        with self._lock, self._session_factory() as session:
            session.execute(text("BEGIN"))
            self._require_project(session, project_id)
            days = self._retention_days(session, project_id)
            candidates, protected, retained, unsafe = self._eligible(
                session, project_id, days, self._snapshots(session, project_id),
            )
            pending = self._pending(session, project_id)
            now = time.monotonic()
            self._plans = {key: plan for key, plan in self._plans.items() if plan.expires_at > now}
            plan = _CleanupPlan(
                id=secrets.token_urlsafe(24),
                live_ids=frozenset(snapshot.id for snapshot, _ in candidates),
                pending_ids=frozenset(item.snapshot_id for item in pending),
                expires_at=now + _PREVIEW_TTL,
            )
            self._plans[owner, project_id] = plan
            return SnapshotCleanupPreview(
                previewId=plan.id,
                retentionDays=days,
                eligibleCount=len(candidates),
                estimatedBytes=sum(size for _, size in candidates),
                retainedByAgeCount=retained,
                unsafePathCount=unsafe,
                pendingFileCount=len(pending),
                pendingBytes=sum(item.byte_size for item in pending),
                protectedSnapshots=protected,
            )

    def confirm(self, project_id: str, owner: str, preview_id: str) -> SnapshotCleanupResult:
        with self._lock:
            key = (owner, project_id)
            plan = self._plans.get(key)
            if plan is None or plan.id != preview_id or plan.expires_at <= time.monotonic():
                raise EngineAppError(409, "SNAPSHOT_CLEANUP_PREVIEW_REQUIRED", "请重新预览当前项目再确认清理。")
            try:
                removed, skipped, pending_ids, _ = self._stage_deletions(project_id, plan.live_ids)
                # A successful confirmation settles eligibility. Retries only finish the claimed files.
                plan = replace(plan, live_ids=frozenset(), pending_ids=plan.pending_ids | pending_ids)
                self._plans[key] = plan
                released, pending, _ = self._finish_deletions(project_id, plan.pending_ids)
            except SQLAlchemyError as exc:
                raise EngineAppError(500, "SNAPSHOT_CLEANUP_DB_FAILED", "快照清理的数据库操作失败，可以重试。") from exc
        return SnapshotCleanupResult(
            removedSnapshotCount=removed, releasedBytes=released, skippedCount=skipped, pendingFileCount=pending,
        )

    def cleanup_project_scheduled(
        self, project_id: str, *, now: datetime | None = None
    ) -> tuple[SnapshotCleanupResult, bool]:
        """Run one scheduled retention + pending-file retry pass for a single project."""
        current = self._now(now)
        with self._lock:
            removed, skipped, _, busy_stage = self._stage_deletions(
                project_id,
                None,
                skip_if_busy=True,
                now=current,
            )
            if busy_stage:
                return SnapshotCleanupResult(
                    removedSnapshotCount=0,
                    releasedBytes=0,
                    skippedCount=0,
                    pendingFileCount=0,
                ), True
            released, pending, busy_finish = self._finish_deletions(
                project_id,
                None,
                skip_if_busy=True,
            )
            if busy_finish:
                return SnapshotCleanupResult(
                    removedSnapshotCount=removed,
                    releasedBytes=0,
                    skippedCount=skipped,
                    pendingFileCount=0,
                ), True
        return SnapshotCleanupResult(
            removedSnapshotCount=removed,
            releasedBytes=released,
            skippedCount=skipped,
            pendingFileCount=pending,
        ), False

    def run_scheduled_cycle(self, *, now: datetime | None = None) -> ScheduledSnapshotCleanupReport:
        """Scan projects with retention policies or pending file deletions and execute one cycle."""
        current = self._now(now)
        with self._session_factory() as session:
            policy_ids = set(session.scalars(select(SnapshotRetentionPolicy.project_id)))
            pending_ids = set(session.scalars(select(PendingSnapshotDeletion.project_id)))
        target_projects = sorted(policy_ids | pending_ids)

        report = ScheduledSnapshotCleanupReport(ranAt=current.isoformat())
        for project_id in target_projects:
            report.projectsScanned += 1
            try:
                res, busy = self.cleanup_project_scheduled(project_id, now=current)
                if busy:
                    report.projectsSkippedBusy += 1
                    logger.info("Scheduled snapshot cleanup skipped busy project '%s'.", project_id)
                    continue
                report.removedSnapshotCount += res.removedSnapshotCount
                report.releasedBytes += res.releasedBytes
                report.pendingFileCount += res.pendingFileCount
            except Exception as exc:
                code = exc.code if isinstance(exc, EngineAppError) else type(exc).__name__
                msg = exc.message if isinstance(exc, EngineAppError) else str(exc)
                report.projectsFailed += 1
                report.errors.append({"projectId": project_id, "code": code, "message": msg[:300]})
                logger.warning(
                    "Scheduled snapshot cleanup failed for project '%s' (%s): %s",
                    project_id,
                    code,
                    msg[:300],
                )
        return report

    def _stage_deletions(
        self,
        project_id: str,
        live_ids: frozenset[str] | None,
        *,
        skip_if_busy: bool = False,
        now: datetime | None = None,
    ) -> tuple[int, int, frozenset[str], bool]:
        with self._session_factory() as session:
            session.execute(text("BEGIN IMMEDIATE"))
            if session.get(Project, project_id) is None:
                if live_ids is not None:
                    raise EngineAppError(404, "PROJECT_NOT_FOUND", "找不到本地项目。")
                return 0, 0, frozenset(), False
            if live_ids is not None and not live_ids:
                return 0, 0, frozenset(), False
            if skip_if_busy and self._is_project_busy(session, project_id):
                return 0, 0, frozenset(), True
            days = self._retention_days(session, project_id)
            snapshots = self._snapshots(session, project_id)
            candidates, _, _, _ = self._eligible(
                session, project_id, days, snapshots, only_ids=live_ids, now=now,
            )
            if live_ids is not None:
                skipped = sum(snapshot.id in live_ids for snapshot in snapshots) - len(candidates)
                pending_ids = {
                    item.snapshot_id for item in self._pending(session, project_id) if item.snapshot_id in live_ids
                }
            else:
                skipped = len(snapshots) - len(candidates)
                pending_ids = {item.snapshot_id for item in self._pending(session, project_id)}
            # A prior commit can have succeeded even if its response failed.
            if candidates:
                for snapshot, _ in candidates:
                    pending_ids.add(snapshot.id)
                    session.add(PendingSnapshotDeletion(
                        snapshot_id=snapshot.id, project_id=project_id, rel_path=snapshot.rel_path,
                        sha256=snapshot.sha256, byte_size=snapshot.byte_size,
                    ))
                session.execute(
                    PageSnapshot.__table__.delete().where(PageSnapshot.id == bindparam("target_id")),
                    [{"target_id": snapshot.id} for snapshot, _ in candidates],
                )
                session.commit()
            return len(candidates), skipped, frozenset(pending_ids), False

    def _finish_deletions(
        self,
        project_id: str,
        planned_ids: frozenset[str] | None,
        *,
        skip_if_busy: bool = False,
    ) -> tuple[int, int, bool]:
        with self._session_factory() as session:
            session.execute(text("BEGIN IMMEDIATE"))
            if skip_if_busy and self._is_project_busy(session, project_id):
                return 0, 0, True
            all_pending = self._pending(session, project_id)
            pending = (
                [item for item in all_pending if item.snapshot_id in planned_ids]
                if planned_ids is not None
                else all_pending
            )
            if not pending:
                return 0, 0, False
            live_paths = {_path_key(path) for path in session.scalars(select(PageSnapshot.rel_path))}
            released = failed = 0
            for item in pending:
                try:
                    if _path_key(item.rel_path) in live_paths:
                        raise ValueError("The snapshot path is still indexed.")
                    released += self._unlink(item)
                except (OSError, ValueError) as exc:
                    failed += 1
                    logger.warning(
                        "Failed to delete pending snapshot file '%s' for project '%s': %s",
                        item.snapshot_id,
                        project_id,
                        exc,
                    )
                else:
                    session.delete(item)
            session.commit()
            return released, failed, False

    def _unlink(self, item: PendingSnapshotDeletion) -> int:
        path, size = self._inspect(item.rel_path)
        try:
            with path.open("rb") as handle:
                digest = hashlib.file_digest(handle, "sha256").hexdigest()
        except FileNotFoundError:
            return 0
        if size != item.byte_size or digest != item.sha256.lower():
            raise ValueError("The contents of the pending snapshot changed.")
        path.unlink()
        return size


class SnapshotCleanupScheduler:
    """Optional background scheduler running SnapshotRetentionService cycles (disabled by default)."""

    def __init__(
        self,
        retention: SnapshotRetentionService,
        *,
        enabled: bool = False,
        interval_seconds: float = 3600.0,
        clock: Callable[[], datetime] | None = None,
    ) -> None:
        if float(interval_seconds) <= 0:
            raise ValueError("interval_seconds must be positive.")
        self._retention = retention
        self._enabled = bool(enabled)
        self._interval_seconds = float(interval_seconds)
        self._clock = clock or retention._now
        self._lock = RLock()
        self._stop_event = Event()
        self._thread: Thread | None = None
        current = self._now()
        self._next_run_at: datetime | None = (
            current + timedelta(seconds=self._interval_seconds) if self._enabled else None
        )
        self._last_run_at: datetime | None = None
        self._last_report: ScheduledSnapshotCleanupReport | None = None
        self._run_count: int = 0

    def _now(self, now: datetime | None = None) -> datetime:
        return _utc(now) if now is not None else _utc(self._clock())

    @property
    def enabled(self) -> bool:
        return self._enabled

    @property
    def interval_seconds(self) -> float:
        return self._interval_seconds

    @property
    def next_run_at(self) -> datetime | None:
        with self._lock:
            return self._next_run_at

    @property
    def last_run_at(self) -> datetime | None:
        with self._lock:
            return self._last_run_at

    @property
    def last_report(self) -> ScheduledSnapshotCleanupReport | None:
        with self._lock:
            return self._last_report

    @property
    def run_count(self) -> int:
        with self._lock:
            return self._run_count

    @property
    def is_running(self) -> bool:
        with self._lock:
            return self._thread is not None and self._thread.is_alive()

    def start(self) -> None:
        with self._lock:
            if not self._enabled:
                return
            if self._thread is not None and self._thread.is_alive():
                return
            self._stop_event.clear()
            if self._next_run_at is None:
                self._next_run_at = self._now() + timedelta(seconds=self._interval_seconds)
            self._thread = Thread(
                target=self._run_loop,
                name="bss-local-snapshot-cleanup",
                daemon=True,
            )
            self._thread.start()

    def stop(self, timeout: float = 5.0) -> None:
        with self._lock:
            thread = self._thread
            self._stop_event.set()
        if thread is not None and thread.is_alive():
            thread.join(timeout=timeout)
        with self._lock:
            if self._thread is thread and (thread is None or not thread.is_alive()):
                self._thread = None

    def _run_loop(self) -> None:
        while not self._stop_event.is_set():
            current = self._now()
            with self._lock:
                next_due = self._next_run_at
            if next_due is None:
                wait_seconds = min(self._interval_seconds, 0.25)
            else:
                remaining = (next_due - current).total_seconds()
                if remaining <= 0:
                    try:
                        self.run_if_due(now=current)
                    except Exception as exc:  # pragma: no cover - defensive loop isolation
                        logger.warning("Local snapshot cleanup scheduler tick failed: %s", exc)
                    continue
                wait_seconds = min(remaining, 0.25)
            if self._stop_event.wait(timeout=max(0.01, wait_seconds)):
                break

    def run_if_due(self, *, now: datetime | None = None) -> ScheduledSnapshotCleanupReport | None:
        current = self._now(now)
        with self._lock:
            if not self._enabled:
                return None
            if self._next_run_at is not None and current < self._next_run_at:
                return None
            self._next_run_at = current + timedelta(seconds=self._interval_seconds)
        return self._execute_cycle(current)

    def run_once(
        self,
        *,
        now: datetime | None = None,
        ignore_disabled: bool = False,
    ) -> ScheduledSnapshotCleanupReport | None:
        current = self._now(now)
        with self._lock:
            if not self._enabled and not ignore_disabled:
                return None
            self._next_run_at = current + timedelta(seconds=self._interval_seconds)
        return self._execute_cycle(current)

    def _execute_cycle(self, current: datetime) -> ScheduledSnapshotCleanupReport:
        report = self._retention.run_scheduled_cycle(now=current)
        with self._lock:
            self._last_run_at = current
            self._last_report = report
            self._run_count += 1
        return report
