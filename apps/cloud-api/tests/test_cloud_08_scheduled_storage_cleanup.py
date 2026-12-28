"""Cloud-08: Worker periodic cleanup of cloud_storage_cleanup_tasks with SKIP LOCKED coordination."""

from __future__ import annotations

import json
import logging
import subprocess
import sys
import threading
import uuid
from datetime import datetime, timedelta, timezone
from io import StringIO
from pathlib import Path

import httpx
import pytest
from sqlalchemy import select

from cloud_api.config import CloudConfig
from cloud_api.db.models import CloudStorageCleanupTask
from cloud_api.db.session import create_cloud_session_factory, create_pg_engine
from cloud_api.main import create_cloud_app
from cloud_api.schemas import CreateCloudProjectRequest, CreateCloudSnapshotRequest, StartChainTestJobRequest
from cloud_api.service import CloudService
from cloud_api.storage import create_private_storage
from cloud_api.worker import CloudWorker
from tests.helpers import FIXTURES_DIR, REPO_ROOT, find_free_port, run_uvicorn_server

_THIS_DIR = str(Path(__file__).resolve().parent)
if _THIS_DIR not in sys.path:
    sys.path.insert(0, _THIS_DIR)

from s3_test_server import MockS3State, create_mock_s3_app


class _FakeClock:
    def __init__(self, start: datetime) -> None:
        self.now = start

    def __call__(self) -> datetime:
        return self.now


def _upload_complete_4_stages(svc: CloudService, owner_id: str, website_id: str) -> dict[str, str]:
    nv_dir = FIXTURES_DIR / "novel_site"
    snaps: dict[str, str] = {}
    for st, url, fname in (
        ("search", "https://fixture.example.test/search?q=%E6%98%9F%E6%B5%B7", "search.html"),
        ("detail", "https://fixture.example.test/book/1001.html", "detail.html"),
        ("toc", "https://fixture.example.test/book/1001/toc.html", "toc.html"),
        ("content", "https://fixture.example.test/book/1001/ch-1.html", "chapter1.html"),
    ):
        sn = svc.create_snapshot(
            owner_id,
            website_id,
            CreateCloudSnapshotRequest(stage=st, pageUrl=url, html=(nv_dir / fname).read_text(encoding="utf-8")),
        )
        snaps[st] = sn.snapshotId
    return snaps


def test_cloud_08_worker_scheduled_cleanup_batching_scope_disabled_and_restart(
    tmp_path: Path,
    cloud_database_url: str,
) -> None:
    ak = f"AKIA_C08_{uuid.uuid4().hex[:8]}"
    sk = f"sk-c08-{uuid.uuid4().hex[:12]}"
    s3_state = MockS3State(bucket="bss-c08-bucket", access_key_id=ak, secret_access_key=sk)
    s3_port = find_free_port()
    s3_endpoint = f"http://127.0.0.1:{s3_port}"

    default_cfg = CloudConfig(database_url=cloud_database_url)
    assert default_cfg.storage_cleanup_enabled is True
    assert default_cfg.storage_cleanup_interval_seconds == 60.0
    assert default_cfg.storage_cleanup_batch_size == 50

    with pytest.raises(ValueError):
        CloudConfig(database_url=cloud_database_url, storage_cleanup_interval_seconds=0)
    with pytest.raises(ValueError):
        CloudConfig(database_url=cloud_database_url, storage_cleanup_batch_size=0)

    spec = json.loads((FIXTURES_DIR / "specs" / "valid_novel_v1.json").read_text(encoding="utf-8"))

    with run_uvicorn_server(create_mock_s3_app(s3_state), host="127.0.0.1", port=s3_port):
        cfg = CloudConfig(
            database_url=cloud_database_url,
            storage_backend="s3",
            storage_dir=tmp_path / "unused",
            s3_endpoint_url=s3_endpoint,
            s3_bucket="bss-c08-bucket",
            s3_region="us-east-1",
            s3_access_key_id=ak,
            s3_secret_access_key=sk,
            s3_key_prefix="c08",
            signing_secret="c08-secret",
            allowed_origins=[],
        )
        app = create_cloud_app(cfg)
        with app.state.session_factory() as db:
            pass
        engine = create_pg_engine(cloud_database_url)
        sf = create_cloud_session_factory(engine)
        storage = create_private_storage(cfg)
        try:
            from cloud_api.auth import AuthService

            svc = CloudService(session_factory=sf, storage=storage, config=cfg)
            alice = AuthService(sf).register_user(username="c08_alice", password="StrongPassword!1")
            proj = svc.create_project(
                alice.id,
                CreateCloudProjectRequest(name="C08 Cleanup", baseUrl="https://fixture.example.test", initialSpec=spec),
            )
            snaps = _upload_complete_4_stages(svc, alice.id, proj.project.websiteId)
            live_search = svc.get_snapshot_content(alice.id, snaps["search"]).snapshot

            # Put 3 uncommitted orphan objects + 1 unregistered external object directly in S3.
            orphan_keys: list[str] = []
            for idx in range(3):
                stored = storage.put_bytes(
                    owner_id=alice.id,
                    project_id=proj.project.projectId,
                    kind="snapshots",
                    object_name=f"orphan-{idx}.html",
                    data=f"<html>orphan-{idx}</html>".encode("utf-8"),
                )
                orphan_keys.append(stored.storage_key)

            unregistered = storage.put_bytes(
                owner_id=alice.id,
                project_id=proj.project.projectId,
                kind="snapshots",
                object_name="unregistered-object.html",
                data=b"<html>not-in-cleanup-queue</html>",
            )

            base_now = datetime(2026, 12, 10, 12, 0, 0, tzinfo=timezone.utc)
            with sf() as db:
                for idx, k in enumerate(orphan_keys):
                    db.add(
                        CloudStorageCleanupTask(
                            storage_key=k,
                            attempts=1,
                            last_error="503 transient",
                            created_at=base_now + timedelta(seconds=idx),
                            updated_at=base_now + timedelta(seconds=idx),
                        )
                    )
                # Also enqueue an already-referenced snapshot key -> Worker must NOT delete it!
                db.add(
                    CloudStorageCleanupTask(
                        storage_key=live_search.storageKey,
                        attempts=1,
                        last_error="stale cleanup row",
                        created_at=base_now + timedelta(seconds=10),
                        updated_at=base_now + timedelta(seconds=10),
                    )
                )
                db.commit()

            # 1. Disabled Worker never cleans queue even when processing jobs or advancing time.
            clock = _FakeClock(base_now + timedelta(hours=1))
            w_disabled = CloudWorker(
                session_factory=sf,
                storage=storage,
                worker_id="c08-disabled",
                storage_cleanup_enabled=False,
                storage_cleanup_interval_seconds=1.0,
                clock=clock,
            )
            assert w_disabled.run_once() is None
            assert w_disabled.run_storage_cleanup_once() is None
            with sf() as db:
                assert len(db.execute(select(CloudStorageCleanupTask)).scalars().all()) == 4

            # 2. Enabled Worker with batch_size=2 only runs when due and processes in bounded batches.
            clock.now = base_now
            w_a = CloudWorker(
                session_factory=sf,
                storage=storage,
                worker_id="c08-worker-a",
                storage_cleanup_enabled=True,
                storage_cleanup_interval_seconds=30.0,
                storage_cleanup_batch_size=2,
                clock=clock,
            )
            # Before due -> skipped
            clock.now = base_now + timedelta(seconds=10)
            assert w_a.run_once() is None
            assert all(s3_state.has_object(f"c08/{k}") for k in orphan_keys)

            # First due tick -> cleans batch of 2 orphans, leaves 3rd orphan + referenced entry in queue.
            clock.now = base_now + timedelta(seconds=31)
            assert w_a.run_once() is None
            assert w_a._last_storage_cleanup_stats == {"processed": 2, "deleted": 2, "skippedReferenced": 0, "failed": 0}
            remaining_orphans = [k for k in orphan_keys if s3_state.has_object(f"c08/{k}")]
            assert len(remaining_orphans) == 1

            # Restart Worker (new instance) -> next CLI --once --run-storage-cleanup finishes remaining queue, skips referenced!
            cli_env = {
                **dict(__import__("os").environ),
                "PYTHONPATH": f"{REPO_ROOT};{REPO_ROOT / 'apps' / 'cloud-api'};{REPO_ROOT / 'apps' / 'local-engine'}",
                "PYTHONUTF8": "1",
                "BSS_CLOUD_STORAGE_BACKEND": "s3",
                "BSS_CLOUD_STORAGE_DIR": str(tmp_path / "cli-unused"),
                "BSS_CLOUD_S3_ENDPOINT_URL": s3_endpoint,
                "BSS_CLOUD_S3_BUCKET": "bss-c08-bucket",
                "BSS_CLOUD_S3_REGION": "us-east-1",
                "BSS_CLOUD_S3_ACCESS_KEY_ID": ak,
                "BSS_CLOUD_S3_SECRET_ACCESS_KEY": sk,
                "BSS_CLOUD_S3_KEY_PREFIX": "c08",
                "BSS_CLOUD_STORAGE_CLEANUP_BATCH_SIZE": "10",
            }
            proc = subprocess.run(
                [
                    sys.executable,
                    "-m",
                    "cloud_api.worker",
                    "--database-url",
                    cloud_database_url,
                    "--storage-backend",
                    "s3",
                    "--worker-id",
                    "c08-cli-restart",
                    "--run-storage-cleanup",
                    "--once",
                ],
                cwd=str(REPO_ROOT),
                env=cli_env,
                capture_output=True,
                text=True,
                encoding="utf-8",
                timeout=30,
            )
            assert proc.returncode == 0, proc.stdout + "\n" + proc.stderr
            assert sk not in proc.stdout + proc.stderr and ak not in proc.stdout + proc.stderr

            for k in orphan_keys:
                assert not s3_state.has_object(f"c08/{k}")
            assert s3_state.has_object(f"c08/{unregistered.storage_key}")
            assert s3_state.has_object(f"c08/{live_search.storageKey}")
            assert "星海" in svc.get_snapshot_content(alice.id, snaps["search"]).html
            with sf() as db:
                assert db.execute(select(CloudStorageCleanupTask)).scalars().all() == []
        finally:
            storage.close()
            engine.dispose()


def test_cloud_08_two_workers_concurrent_same_cleanup_task_coordination(
    tmp_path: Path,
    cloud_database_url: str,
) -> None:
    ak = f"AKIA_CONC_{uuid.uuid4().hex[:8]}"
    sk = f"sk-conc-{uuid.uuid4().hex[:12]}"
    s3_state = MockS3State(bucket="bss-conc-bucket", access_key_id=ak, secret_access_key=sk)
    s3_port = find_free_port()
    s3_endpoint = f"http://127.0.0.1:{s3_port}"

    with run_uvicorn_server(create_mock_s3_app(s3_state), host="127.0.0.1", port=s3_port):
        cfg = CloudConfig(
            database_url=cloud_database_url,
            storage_backend="s3",
            storage_dir=tmp_path / "unused",
            s3_endpoint_url=s3_endpoint,
            s3_bucket="bss-conc-bucket",
            s3_region="us-east-1",
            s3_access_key_id=ak,
            s3_secret_access_key=sk,
            s3_key_prefix="conc",
            signing_secret="conc-secret",
            allowed_origins=[],
        )
        create_cloud_app(cfg)
        engine = create_pg_engine(cloud_database_url)
        sf = create_cloud_session_factory(engine)
        storage_a = create_private_storage(cfg)
        storage_b = create_private_storage(cfg)
        try:
            owner_id = str(uuid.uuid4())
            proj_id = str(uuid.uuid4())
            k1 = storage_a.put_bytes(
                owner_id=owner_id, project_id=proj_id, kind="snapshots", object_name="lock-1.html", data=b"one"
            ).storage_key
            k2 = storage_a.put_bytes(
                owner_id=owner_id, project_id=proj_id, kind="snapshots", object_name="lock-2.html", data=b"two"
            ).storage_key

            t0 = datetime(2026, 12, 10, 12, 0, 0, tzinfo=timezone.utc)
            with sf() as db:
                db.add(CloudStorageCleanupTask(storage_key=k1, attempts=1, last_error="503", created_at=t0, updated_at=t0))
                db.add(
                    CloudStorageCleanupTask(
                        storage_key=k2,
                        attempts=1,
                        last_error="503",
                        created_at=t0 + timedelta(seconds=1),
                        updated_at=t0 + timedelta(seconds=1),
                    )
                )
                db.commit()

            # Pause Worker A inside storage_a.delete_key(k1) while Worker A holds the FOR UPDATE SKIP LOCKED row lock on k1.
            entered_k1 = threading.Event()
            release_k1 = threading.Event()
            orig_delete_a = storage_a.delete_key

            def _pausing_delete(key: str) -> None:
                if key == k1 and not entered_k1.is_set():
                    entered_k1.set()
                    assert release_k1.wait(timeout=10.0)
                orig_delete_a(key)

            storage_a.delete_key = _pausing_delete  # type: ignore[method-assign]

            clock = _FakeClock(t0 + timedelta(minutes=2))
            w_a = CloudWorker(
                session_factory=sf,
                storage=storage_a,
                worker_id="worker-lock-a",
                storage_cleanup_interval_seconds=1.0,
                storage_cleanup_batch_size=10,
                clock=clock,
            )
            w_b = CloudWorker(
                session_factory=sf,
                storage=storage_b,
                worker_id="worker-lock-b",
                storage_cleanup_interval_seconds=1.0,
                storage_cleanup_batch_size=10,
                clock=clock,
            )

            stats_a: dict[str, int] = {}

            def _run_a() -> None:
                res = w_a.run_storage_cleanup_once(now=clock.now)
                assert res is not None
                stats_a.update(res)

            ta = threading.Thread(target=_run_a)
            ta.start()
            assert entered_k1.wait(timeout=5.0)

            # Worker B runs while k1 is locked by Worker A -> SKIP LOCKED claims k2 ONLY, deletes k2 once.
            stats_b = w_b.run_storage_cleanup_once(now=clock.now)
            assert stats_b == {"processed": 1, "deleted": 1, "skippedReferenced": 0, "failed": 0}

            release_k1.set()
            ta.join(timeout=10.0)
            assert stats_a["deleted"] == 1 and stats_a["failed"] == 0

            delete_log = [e["physicalKey"] for e in s3_state.audit_log if e["authenticated"] and e["method"] == "DELETE"]
            assert delete_log.count(f"conc/{k1}") == 1
            assert delete_log.count(f"conc/{k2}") == 1
            with sf() as db:
                assert db.execute(select(CloudStorageCleanupTask)).scalars().all() == []
        finally:
            storage_a.close()
            storage_b.close()
            engine.dispose()


def test_cloud_08_cleanup_s3_and_db_failure_retries_logging_and_normal_jobs_continue(
    tmp_path: Path,
    cloud_database_url: str,
) -> None:
    ak = f"AKIA_FAIL_{uuid.uuid4().hex[:8]}"
    sk = f"sk-fail-c08-{uuid.uuid4().hex[:12]}"
    s3_state = MockS3State(bucket="bss-fail08-bucket", access_key_id=ak, secret_access_key=sk)
    s3_port = find_free_port()
    s3_endpoint = f"http://127.0.0.1:{s3_port}"

    spec = json.loads((FIXTURES_DIR / "specs" / "valid_novel_v1.json").read_text(encoding="utf-8"))
    log_buf = StringIO()
    handler = logging.StreamHandler(log_buf)
    storage_logger = logging.getLogger("cloud_api.storage")
    worker_logger = logging.getLogger("cloud_api.worker")
    storage_logger.addHandler(handler)
    worker_logger.addHandler(handler)

    with run_uvicorn_server(create_mock_s3_app(s3_state), host="127.0.0.1", port=s3_port):
        cfg = CloudConfig(
            database_url=cloud_database_url,
            storage_backend="s3",
            storage_dir=tmp_path / "unused",
            s3_endpoint_url=s3_endpoint,
            s3_bucket="bss-fail08-bucket",
            s3_region="us-east-1",
            s3_access_key_id=ak,
            s3_secret_access_key=sk,
            s3_key_prefix="fail08",
            signing_secret="fail08-secret",
            allowed_origins=[],
        )
        create_cloud_app(cfg)
        engine = create_pg_engine(cloud_database_url)
        sf = create_cloud_session_factory(engine)
        storage = create_private_storage(cfg)
        try:
            from cloud_api.auth import AuthService
            from cloud_api.schemas import CreateCloudVersionRequest

            svc = CloudService(session_factory=sf, storage=storage, config=cfg)
            alice = AuthService(sf).register_user(username="c08_fail_alice", password="StrongPassword!1")
            proj = svc.create_project(
                alice.id,
                CreateCloudProjectRequest(name="C08 Failures", baseUrl="https://fixture.example.test", initialSpec=spec),
            )
            snaps = _upload_complete_4_stages(svc, alice.id, proj.project.websiteId)
            ver = svc.create_rule_version(
                alice.id,
                proj.project.sourceId,
                CreateCloudVersionRequest(spec=spec, stageSnapshotIds=snaps, changeSummary="v1"),
            )

            orphan_key = storage.put_bytes(
                owner_id=alice.id,
                project_id=proj.project.projectId,
                kind="snapshots",
                object_name="retry-orphan.html",
                data=b"<html>orphan</html>",
            ).storage_key

            t0 = datetime(2026, 12, 10, 12, 0, 0, tzinfo=timezone.utc)
            with sf() as db:
                db.add(
                    CloudStorageCleanupTask(
                        storage_key=orphan_key,
                        attempts=1,
                        last_error="initial 503",
                        created_at=t0,
                        updated_at=t0,
                    )
                )
                db.commit()

            clock = _FakeClock(t0)
            w = CloudWorker(
                session_factory=sf,
                storage=storage,
                worker_id="worker-fail-c08",
                storage_cleanup_enabled=True,
                storage_cleanup_interval_seconds=10.0,
                storage_cleanup_batch_size=10,
                clock=clock,
            )

            # 1. S3 503 delete failure -> preserved with incremented attempts + diagnostic log + normal chain job still runs!
            s3_state.fail_delete = True
            job1 = svc.submit_chain_test_job(
                alice.id,
                StartChainTestJobRequest(sourceId=proj.project.sourceId, ruleSetId=ver.ruleSetId, keyword="星海"),
            )
            clock.now = t0 + timedelta(seconds=15)
            assert w.run_once() == "SUCCEEDED"
            assert w._last_storage_cleanup_stats == {"processed": 1, "deleted": 0, "skippedReferenced": 0, "failed": 1}
            assert s3_state.has_object(f"fail08/{orphan_key}")
            assert svc.get_test_run(alice.id, svc.get_job(alice.id, job1.jobId).result["testRunId"]).ok is True
            with sf() as db:
                row = db.get(CloudStorageCleanupTask, orphan_key)
                assert row is not None and row.attempts == 2

            # 2. DB outage during cleanup round -> caught & logged cleanly; normal chain test job still executes!
            orig_sf = w._session_factory

            def _failing_cleanup_sf():
                raise RuntimeError("Simulated temporary DB timeout during cleanup")

            w._session_factory = _failing_cleanup_sf  # type: ignore[assignment]
            clock.now = t0 + timedelta(seconds=30)
            assert w.run_storage_cleanup_if_due() is None
            assert w._storage_cleanup_errors == 1
            w._session_factory = orig_sf

            # 3. S3 recovers -> next due round removes orphan and leaves referenced live snapshots readable!
            s3_state.fail_delete = False
            job2 = svc.submit_chain_test_job(
                alice.id,
                StartChainTestJobRequest(sourceId=proj.project.sourceId, ruleSetId=ver.ruleSetId, keyword="星海"),
            )
            clock.now = t0 + timedelta(seconds=45)
            assert w.run_once() == "SUCCEEDED"
            assert w._last_storage_cleanup_stats == {"processed": 1, "deleted": 1, "skippedReferenced": 0, "failed": 0}
            assert svc.get_test_run(alice.id, svc.get_job(alice.id, job2.jobId).result["testRunId"]).ok is True
            assert not s3_state.has_object(f"fail08/{orphan_key}")
            assert s3_state.has_object(f"fail08/{svc.get_snapshot_content(alice.id, snaps['search']).snapshot.storageKey}")
            assert "星海" in svc.get_snapshot_content(alice.id, snaps["search"]).html
            with sf() as db:
                assert db.execute(select(CloudStorageCleanupTask)).scalars().all() == []

            logs = log_buf.getvalue()
            assert "Cleanup retry failed for" in logs
            assert "Storage cleanup round failed" in logs
            assert sk not in logs and ak not in logs
        finally:
            storage_logger.removeHandler(handler)
            worker_logger.removeHandler(handler)
            storage.close()
            engine.dispose()
