"""Roadmap 5 Batch 9: Local scheduled snapshot cleanup acceptance tests."""

from __future__ import annotations

import json
import threading
import time
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path

from fastapi.testclient import TestClient
from sqlalchemy import select
from test_roadmap5_snapshot_retention import (
    ORIGIN,
    _auth,
    _capture,
    _chapter,
    _confirm,
    _create,
    _data,
    _paths,
    _preview,
    _settings,
    _snapshot_status,
    _stamp,
)

from local_engine.config import EngineConfig
from local_engine.db.models import Job, PageSnapshot, PendingSnapshotDeletion, RepairRun
from local_engine.main import create_app
from local_engine.services.snapshot_retention import SnapshotCleanupScheduler, SnapshotRetentionService


def test_local_scheduled_cleanup_default_disabled_due_trigger_and_restart_recovery(tmp_path):
    default_cfg = EngineConfig(data_dir=tmp_path, credential_backend="session_memory")
    assert default_cfg.snapshot_cleanup_enabled is False
    assert default_cfg.snapshot_cleanup_interval_seconds == 3600.0

    # 1. Default OFF: retention policy saves cleanly, scheduler stays stopped and never deletes automatically.
    app_off = create_app(default_cfg)
    with TestClient(app_off, base_url=ORIGIN) as client:
        _auth(client)
        sched_off = app_off.state.snapshot_cleanup_scheduler
        assert sched_off.enabled is False
        assert sched_off.is_running is False
        assert sched_off.next_run_at is None
        assert sched_off.run_if_due() is None
        assert sched_off.run_once() is None

        project = _create(client)
        historic = {role: _capture(client, project, role) for role in ("search", "detail", "toc", "content", "continuation")}
        _stamp(app_off.state.session_factory, historic.values())
        old_run = _chapter(client, project)

        formal_page = _capture(client, project, "continuation")
        formal_search = _capture(client, project, "search")
        v1 = _data(client.post(f"/api/v1/sources/{project['sourceId']}/versions", json={"origin": "manual"}), 201)
        expired = _capture(client, project, "search")
        recent = _capture(client, project, "search")
        draft = _capture(client, project, "search")
        repair_only = _capture(client, project, "continuation")
        _stamp(app_off.state.session_factory, (formal_page, formal_search, expired, draft, repair_only))

        with app_off.state.session_factory() as session:
            session.add(
                RepairRun(
                    id=str(uuid.uuid4()),
                    project_id=project["projectId"],
                    source_id=project["sourceId"],
                    task="rule_review",
                    trigger_kind="stage_debug",
                    status="REVIEW_REQUIRED",
                    base_revision=project["revision"],
                    base_spec_sha256="a" * 64,
                    bound_samples_fingerprint="b" * 64,
                    sent_preview_json=json.dumps({"contentPageRefs": [{"snapshotId": repair_only["snapshotId"]}]}),
                )
            )
            session.commit()

        _settings(client, project, 30)
        expired_file = _paths(app_off, tmp_path, (expired,))[expired["snapshotId"]]
        assert expired_file.is_file()
        assert sched_off.run_if_due(now=datetime.now(timezone.utc) + timedelta(days=2)) is None
        assert sched_off.run_once() is None
        assert _snapshot_status(client, expired) == 200
        assert expired_file.is_file()

    # 2. Restart with scheduled cleanup enabled -> respects due window, preserves protected snapshots, stops cleanly on exit.
    enabled_cfg = EngineConfig(
        data_dir=tmp_path,
        credential_backend="session_memory",
        snapshot_cleanup_enabled=True,
        snapshot_cleanup_interval_seconds=60.0,
    )
    app_on = create_app(enabled_cfg)
    with TestClient(app_on, base_url=ORIGIN) as client:
        _auth(client)
        sched_on = app_on.state.snapshot_cleanup_scheduler
        assert sched_on.enabled is True
        assert sched_on.is_running is True
        assert sched_on.next_run_at is not None

        # Existing per-project retentionDays persists across restart.
        assert _data(client.get(f"/api/v1/projects/{project['projectId']}/snapshot-retention"))["retentionDays"] == 30

        # Before scheduled due timestamp -> no cleanup executes.
        before_due = sched_on.next_run_at - timedelta(seconds=10)
        assert sched_on.run_if_due(now=before_due) is None
        assert _snapshot_status(client, expired) == 200
        assert expired_file.is_file()

        # At scheduled due timestamp -> expired unreferenced snapshot removed; protected & recent snapshots preserved.
        due_time = sched_on.next_run_at
        report = sched_on.run_if_due(now=due_time)
        assert report is not None
        assert report.projectsScanned == 1
        assert report.projectsSkippedBusy == 0
        assert report.projectsFailed == 0
        assert report.removedSnapshotCount == 1
        assert report.releasedBytes == expired["byteSize"]
        assert report.pendingFileCount == 0
        assert sched_on.next_run_at == due_time + timedelta(seconds=60)

        assert _snapshot_status(client, expired) == 404
        assert not expired_file.exists()
        for keep in (*historic.values(), formal_page, formal_search, recent, draft, repair_only):
            assert _snapshot_status(client, keep) == 200

        # Historical version replay & old test run stay valid.
        old_report = _data(client.get(f"/api/v1/tests/runs/{old_run['runId']}"))
        assert old_report["contentVerificationScope"] == "FULL_CHAPTER_VERIFIED"
        replay = _chapter(client, project, v1["versionId"])
        assert replay["stageSnapshotIds"]["search"] == formal_search["snapshotId"]

    assert app_on.state.snapshot_cleanup_scheduler.is_running is False

    # 3. Real short-interval background thread tick cleans expired snapshot automatically during runtime.
    timer_dir = tmp_path / "timer-live"
    timer_cfg = EngineConfig(
        data_dir=timer_dir,
        credential_backend="session_memory",
        snapshot_cleanup_enabled=True,
        snapshot_cleanup_interval_seconds=0.1,
    )
    app_timer = create_app(timer_cfg)
    with TestClient(app_timer, base_url=ORIGIN) as client:
        _auth(client)
        p2 = _create(client)
        s_old = _capture(client, p2, "search")
        _ = _capture(client, p2, "search")  # moves draft binding off s_old
        _stamp(app_timer.state.session_factory, (s_old,))
        _settings(client, p2, 7)

        deadline = time.monotonic() + 5.0
        while time.monotonic() < deadline:
            if _snapshot_status(client, s_old) == 404 and app_timer.state.snapshot_cleanup_scheduler.run_count >= 1:
                break
            time.sleep(0.05)
        assert _snapshot_status(client, s_old) == 404
        assert app_timer.state.snapshot_cleanup_scheduler.run_count >= 1
    assert app_timer.state.snapshot_cleanup_scheduler.is_running is False


def test_local_scheduled_cleanup_skips_busy_project_and_retries_file_failure_across_restart(tmp_path, monkeypatch):
    off_cfg = EngineConfig(data_dir=tmp_path, credential_backend="session_memory")
    app = create_app(off_cfg)
    with TestClient(app, base_url=ORIGIN) as client:
        _auth(client)
        proj_a, proj_b, proj_c = _create(client), _create(client), _create(client)

        locked_a = _capture(client, proj_a, "search")
        removable_a = _capture(client, proj_a, "search")
        keep_a = _capture(client, proj_a, "search")  # bound in draft

        expired_b = _capture(client, proj_b, "search")
        keep_b = _capture(client, proj_b, "search")

        expired_c = _capture(client, proj_c, "search")
        keep_c = _capture(client, proj_c, "search")

        _stamp(app.state.session_factory, (locked_a, removable_a, keep_a, expired_b, keep_b, expired_c, keep_c))
        for proj in (proj_a, proj_b, proj_c):
            _settings(client, proj, 7)

        paths = _paths(app, tmp_path, (locked_a, removable_a, keep_a, expired_b, expired_c))

        running_job_id = str(uuid.uuid4())
        with app.state.session_factory() as session:
            session.add(Job(id=running_job_id, project_id=proj_b["projectId"], operation="chain_test", status="RUNNING"))
            session.commit()

        orig_unlink = Path.unlink

        def _fail_locked_unlink(self: Path, *args, **kwargs):
            if self == paths[locked_a["snapshotId"]]:
                raise PermissionError("simulated lock on file")
            return orig_unlink(self, *args, **kwargs)

        with monkeypatch.context() as mp:
            mp.setattr(Path, "unlink", _fail_locked_unlink)
            with app.state.snapshot_retention.using_project(proj_c["projectId"]):
                rep = app.state.snapshot_cleanup_scheduler.run_once(ignore_disabled=True)

        assert rep is not None
        assert rep.projectsScanned == 3
        assert rep.projectsSkippedBusy == 2
        assert rep.projectsFailed == 0
        assert rep.removedSnapshotCount == 2
        assert rep.releasedBytes == removable_a["byteSize"]
        assert rep.pendingFileCount == 1

        # Busy projects skipped completely; idle project A staged both expired snapshots and persisted locked_a for retry.
        assert _snapshot_status(client, removable_a) == 404
        assert not paths[removable_a["snapshotId"]].exists()
        assert _snapshot_status(client, locked_a) == 404
        assert paths[locked_a["snapshotId"]].is_file()
        assert _snapshot_status(client, expired_b) == 200
        assert _snapshot_status(client, expired_c) == 200

        with app.state.session_factory() as session:
            assert session.scalars(select(PendingSnapshotDeletion.snapshot_id)).all() == [locked_a["snapshotId"]]
            session.get(Job, running_job_id).status = "SUCCEEDED"
            session.commit()

        # Clear retentionDays on proj_a (setting None) and add an expired live snapshot in proj_a:
        # Next scheduled cycle must still retry pending_snapshot_deletions for proj_a without deleting live snapshots!
        _settings(client, proj_a, None)
        retained_after_clear = _capture(client, proj_a, "search")
        _stamp(app.state.session_factory, (retained_after_clear,))

    # Restart with enabled scheduled cleanup -> retries locked_a file deletion and cleans now-idle proj_b/proj_c.
    on_cfg = EngineConfig(
        data_dir=tmp_path,
        credential_backend="session_memory",
        snapshot_cleanup_enabled=True,
        snapshot_cleanup_interval_seconds=3600.0,
    )
    app_restart = create_app(on_cfg)
    with TestClient(app_restart, base_url=ORIGIN) as client:
        _auth(client)
        sched = app_restart.state.snapshot_cleanup_scheduler
        rep2 = sched.run_if_due(now=sched.next_run_at)
        assert rep2 is not None
        assert rep2.projectsScanned == 3
        assert rep2.projectsSkippedBusy == 0
        assert rep2.projectsFailed == 0
        assert rep2.removedSnapshotCount == 2  # expired_b + expired_c
        assert rep2.pendingFileCount == 0
        assert rep2.releasedBytes == locked_a["byteSize"] + expired_b["byteSize"] + expired_c["byteSize"]

        assert not paths[locked_a["snapshotId"]].exists()
        assert _snapshot_status(client, expired_b) == 404
        assert _snapshot_status(client, expired_c) == 404
        assert _snapshot_status(client, retained_after_clear) == 200
        assert _snapshot_status(client, keep_a) == 200
        assert _snapshot_status(client, keep_b) == 200
        assert _snapshot_status(client, keep_c) == 200
        with app_restart.state.session_factory() as session:
            assert session.scalars(select(PendingSnapshotDeletion)).all() == []


def test_local_scheduled_and_manual_cleanup_concurrency(tmp_path):
    cfg = EngineConfig(data_dir=tmp_path, credential_backend="session_memory")
    app = create_app(cfg)
    with TestClient(app, base_url=ORIGIN) as client:
        _auth(client)
        token = client.headers["Authorization"].split(" ", 1)[1]
        project = _create(client)
        expired_list = [_capture(client, project, "search") for _ in range(4)]
        keep_draft = _capture(client, project, "search")
        _stamp(app.state.session_factory, (*expired_list, keep_draft))
        _settings(client, project, 10)
        plan = _preview(client, project)
        assert plan["eligibleCount"] == 4

        barrier = threading.Barrier(2)
        manual_out = {}
        scheduled_out = {}
        errors: list[BaseException] = []

        def _manual_worker() -> None:
            try:
                barrier.wait(timeout=5.0)
                res = app.state.snapshot_retention.confirm(project["projectId"], token, plan["previewId"])
                manual_out["removed"] = res.removedSnapshotCount
                manual_out["pending"] = res.pendingFileCount
            except BaseException as exc:  # pragma: no cover - captured for assertion
                errors.append(exc)

        def _scheduled_worker() -> None:
            try:
                barrier.wait(timeout=5.0)
                rep = app.state.snapshot_cleanup_scheduler.run_once(ignore_disabled=True)
                assert rep is not None
                scheduled_out["removed"] = rep.removedSnapshotCount
                scheduled_out["pending"] = rep.pendingFileCount
            except BaseException as exc:  # pragma: no cover - captured for assertion
                errors.append(exc)

        t1 = threading.Thread(target=_manual_worker)
        t2 = threading.Thread(target=_scheduled_worker)
        t1.start()
        t2.start()
        t1.join(timeout=10.0)
        t2.join(timeout=10.0)

        assert not errors
        assert manual_out["pending"] == 0
        assert scheduled_out["pending"] == 0
        assert manual_out["removed"] + scheduled_out["removed"] == 4
        for item in expired_list:
            assert _snapshot_status(client, item) == 404
        assert _snapshot_status(client, keep_draft) == 200
        with app.state.session_factory() as session:
            assert session.scalars(select(PendingSnapshotDeletion)).all() == []
