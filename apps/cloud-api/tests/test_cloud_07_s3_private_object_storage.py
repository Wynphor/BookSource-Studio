"""Cloud-07: Production S3-compatible private object storage, separate API/Worker dirs, rollback retry, and cutover."""

from __future__ import annotations

import json
import logging
import subprocess
import sys
import uuid
from io import StringIO
from pathlib import Path
from typing import Any

import httpx
import pytest
from sqlalchemy import select

from cloud_api.config import CloudAppError, CloudConfig
from cloud_api.db.models import CloudPageSnapshot, CloudStorageCleanupTask
from cloud_api.db.session import create_cloud_session_factory, create_pg_engine
from cloud_api.main import create_cloud_app
from cloud_api.schemas import CreateCloudProjectRequest, CreateCloudSnapshotRequest, ProjectPackageExportRequest
from cloud_api.service import CloudService
from cloud_api.storage import PrivateObjectStorage, S3PrivateObjectStorage, create_private_storage
from cloud_api.storage_migration import migrate_local_to_s3
from tests.helpers import FIXTURES_DIR, REPO_ROOT, find_free_port, run_uvicorn_server

_THIS_DIR = str(Path(__file__).resolve().parent)
if _THIS_DIR not in sys.path:
    sys.path.insert(0, _THIS_DIR)

from s3_test_server import MockS3State, create_mock_s3_app


def _auth_header(client: httpx.Client, *, username: str, password: str) -> tuple[dict[str, str], str]:
    reg = client.post("/api/v1/auth/register", json={"username": username, "password": password})
    assert reg.status_code == 201, reg.text
    user_id = reg.json()["userId"]
    login = client.post("/api/v1/auth/login", json={"username": username, "password": password})
    assert login.status_code == 200, login.text
    return {"Authorization": f"Bearer {login.json()['token']}"}, user_id


def _run_worker_cli(
    *,
    database_url: str,
    s3_env: dict[str, str],
    worker_storage_dir: Path,
    worker_id: str,
) -> subprocess.CompletedProcess[str]:
    env = {
        **dict(__import__("os").environ),
        **s3_env,
        "PYTHONPATH": f"{REPO_ROOT};{REPO_ROOT / 'apps' / 'cloud-api'};{REPO_ROOT / 'apps' / 'local-engine'}",
        "PYTHONUTF8": "1",
        "BSS_CLOUD_STORAGE_BACKEND": "s3",
        "BSS_CLOUD_STORAGE_DIR": str(worker_storage_dir),
    }
    return subprocess.run(
        [
            sys.executable,
            "-m",
            "cloud_api.worker",
            "--database-url",
            database_url,
            "--storage-backend",
            "s3",
            "--storage-dir",
            str(worker_storage_dir),
            "--worker-id",
            worker_id,
            "--once",
        ],
        cwd=str(REPO_ROOT),
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=30,
    )


def test_cloud_07_s3_config_validation_fail_closed_and_secret_isolation(
    tmp_path: Path,
    cloud_database_url: str,
) -> None:
    with pytest.raises(ValueError):
        CloudConfig(database_url=cloud_database_url, storage_backend="invalid_backend")

    with pytest.raises(ValueError):
        CloudConfig(database_url=cloud_database_url, storage_backend="s3")

    with pytest.raises(ValueError):
        CloudConfig(
            database_url=cloud_database_url,
            storage_backend="s3",
            s3_endpoint_url="http://127.0.0.1:9000",
            s3_bucket="valid-bucket",
            s3_access_key_id="ak-only",
            s3_secret_access_key="",
        )

    dead_s3_port = find_free_port()
    ak = f"AKIA_MOCK_{uuid.uuid4().hex[:8]}"
    sk = f"s3-super-secret-{uuid.uuid4().hex[:12]}"
    api_dir = tmp_path / "api-dead-local"

    cfg_dead = CloudConfig(
        database_url=cloud_database_url,
        storage_backend="s3",
        storage_dir=api_dir,
        s3_endpoint_url=f"http://127.0.0.1:{dead_s3_port}",
        s3_bucket="bss-private-test",
        s3_region="us-east-1",
        s3_access_key_id=ak,
        s3_secret_access_key=sk,
        s3_key_prefix="env-prod",
        s3_timeout_seconds=1.5,
        signing_secret="jwt-signing-test",
        allowed_origins=[],
    )
    # Secrets MUST NEVER leak through dataclass repr
    assert sk not in repr(cfg_dead) and ak not in repr(cfg_dead)

    log_buf = StringIO()
    handler = logging.StreamHandler(log_buf)
    storage_logger = logging.getLogger("cloud_api")
    storage_logger.addHandler(handler)
    app = create_cloud_app(cfg_dead)
    try:
        from fastapi.testclient import TestClient

        with TestClient(app) as client:
            h, owner_id = _auth_header(client, username="s3_dead_u", password="StrongPassword!1")
            proj = client.post(
                "/api/v1/projects",
                headers=h,
                json={"name": "Dead S3 Proj", "baseUrl": "https://fixture.example.test"},
            ).json()
            wid = proj["project"]["websiteId"]

            # Remote unreachable -> explicit 503 error, 0 DB rows, 0 local fallback files
            res = client.post(
                f"/api/v1/websites/{wid}/snapshots",
                headers=h,
                json={
                    "stage": "search",
                    "pageUrl": "https://fixture.example.test/search?q=x",
                    "html": "<html>dead s3</html>",
                },
            )
            assert res.status_code == 503
            assert res.json()["error"]["code"] == "STORAGE_BACKEND_UNAVAILABLE"
            assert sk not in res.text and ak not in res.text
            assert not api_dir.exists()

            with app.state.session_factory() as db:
                assert db.execute(select(CloudPageSnapshot)).scalars().all() == []

            # Bad S3 credentials -> explicit 503 STORAGE_AUTH_ERROR, no fallback to local disk
            s3_state = MockS3State(bucket="bss-private-test", access_key_id="expected-ak", secret_access_key="expected-sk")
            s3_port = find_free_port()
            with run_uvicorn_server(create_mock_s3_app(s3_state), host="127.0.0.1", port=s3_port):
                cfg_bad_auth = CloudConfig(
                    database_url=cloud_database_url,
                    storage_backend="s3",
                    storage_dir=api_dir,
                    s3_endpoint_url=f"http://127.0.0.1:{s3_port}",
                    s3_bucket="bss-private-test",
                    s3_region="us-east-1",
                    s3_access_key_id=ak,
                    s3_secret_access_key=sk,
                    s3_timeout_seconds=3.0,
                    signing_secret="jwt-signing-test",
                    allowed_origins=[],
                )
                bad_store = create_private_storage(cfg_bad_auth)
                assert isinstance(bad_store, S3PrivateObjectStorage)
                svc_bad = CloudService(session_factory=app.state.session_factory, storage=bad_store, config=cfg_bad_auth)
                try:
                    with pytest.raises(CloudAppError) as auth_exc:
                        svc_bad.create_snapshot(
                            owner_id,
                            wid,
                            CreateCloudSnapshotRequest(
                                stage="search",
                                pageUrl="https://fixture.example.test/search?q=x",
                                html="<html>bad creds</html>",
                            ),
                        )
                    assert auth_exc.value.status_code == 503
                    assert auth_exc.value.code == "STORAGE_AUTH_ERROR"
                    assert sk not in str(auth_exc.value) and ak not in str(auth_exc.value)
                    assert not api_dir.exists()
                finally:
                    bad_store.close()

            assert sk not in log_buf.getvalue()
            assert ak not in log_buf.getvalue()
    finally:
        storage_logger.removeHandler(handler)


def test_cloud_07_s3_api_worker_separate_dirs_paginated_replay_export_and_cross_account(
    tmp_path: Path,
    cloud_database_url: str,
) -> None:
    ak = f"AKIA_LIVE_{uuid.uuid4().hex[:8]}"
    sk = f"sk-live-s3-{uuid.uuid4().hex[:12]}"
    s3_state = MockS3State(bucket="bss-prod-bucket", access_key_id=ak, secret_access_key=sk)
    s3_port = find_free_port()
    s3_endpoint = f"http://127.0.0.1:{s3_port}"

    api_dir = tmp_path / "api-isolated-dir"
    worker_dir = tmp_path / "worker-isolated-dir"

    spec = json.loads((FIXTURES_DIR / "specs" / "valid_novel_paginated_v1.json").read_text(encoding="utf-8"))
    pag_dir = FIXTURES_DIR / "novel_site_paginated"

    s3_env = {
        "BSS_CLOUD_S3_ENDPOINT_URL": s3_endpoint,
        "BSS_CLOUD_S3_BUCKET": "bss-prod-bucket",
        "BSS_CLOUD_S3_REGION": "us-east-1",
        "BSS_CLOUD_S3_ACCESS_KEY_ID": ak,
        "BSS_CLOUD_S3_SECRET_ACCESS_KEY": sk,
        "BSS_CLOUD_S3_KEY_PREFIX": "tenant-objects/v1",
        "BSS_CLOUD_S3_ADDRESSING_STYLE": "path",
    }

    with run_uvicorn_server(create_mock_s3_app(s3_state), host="127.0.0.1", port=s3_port):
        cfg_api = CloudConfig(
            database_url=cloud_database_url,
            storage_backend="s3",
            storage_dir=api_dir,
            s3_endpoint_url=s3_endpoint,
            s3_bucket="bss-prod-bucket",
            s3_region="us-east-1",
            s3_access_key_id=ak,
            s3_secret_access_key=sk,
            s3_key_prefix="tenant-objects/v1",
            s3_addressing_style="path",
            signing_secret="cloud-api-s3-e2e-secret",
            allowed_origins=[],
        )
        app = create_cloud_app(cfg_api)
        api_port = find_free_port()
        with run_uvicorn_server(app, host="127.0.0.1", port=api_port):
            with httpx.Client(base_url=f"http://127.0.0.1:{api_port}", timeout=20.0) as client:
                ha, alice_id = _auth_header(client, username="alice_s3", password="AlicePassword!1")
                hb, _bob_id = _auth_header(client, username="bob_s3", password="BobPassword!1")

                # Capabilities advertise private-object-storage, never exposing S3 secrets
                caps = client.get("/api/v1/system/capabilities", headers=ha)
                assert caps.status_code == 200 and "private-object-storage" in caps.json()["features"]
                assert sk not in caps.text and ak not in caps.text

                proj_res = client.post(
                    "/api/v1/projects",
                    headers=ha,
                    json={"name": "S3 Paginated Novel", "baseUrl": "https://fixture.example.test", "initialSpec": spec},
                )
                assert proj_res.status_code == 201
                pid = proj_res.json()["project"]["projectId"]
                wid = proj_res.json()["project"]["websiteId"]
                sid = proj_res.json()["project"]["sourceId"]

                snap_ids: dict[str, str] = {}
                for st, url, rel_path in (
                    ("search", "https://fixture.example.test/search?q=%E6%98%9F%E6%B5%B7", "search.html"),
                    ("detail", "https://fixture.example.test/book/1001.html", "detail.html"),
                    ("toc", "https://fixture.example.test/book/1001/toc.html", "toc.html"),
                    ("content", "https://fixture.example.test/book/1001/ch-1-p1.html", "book/1001/ch-1-p1.html"),
                ):
                    snap = client.post(
                        f"/api/v1/websites/{wid}/snapshots",
                        headers=ha,
                        json={"stage": st, "pageUrl": url, "html": (pag_dir / rel_path).read_text(encoding="utf-8")},
                    )
                    assert snap.status_code == 201, snap.text
                    assert sk not in snap.text and ak not in snap.text
                    snap_ids[st] = snap.json()["snapshotId"]

                cont_snap = client.post(
                    f"/api/v1/websites/{wid}/snapshots",
                    headers=ha,
                    json={
                        "stage": "content",
                        "pageUrl": "https://fixture.example.test/book/1001/sub/ch-1-p2.html",
                        "html": (pag_dir / "book/1001/sub/ch-1-p2.html").read_text(encoding="utf-8"),
                    },
                )
                assert cont_snap.status_code == 201
                cont_id = cont_snap.json()["snapshotId"]

                ver = client.post(
                    f"/api/v1/sources/{sid}/versions",
                    headers=ha,
                    json={
                        "spec": spec,
                        "stageSnapshotIds": snap_ids,
                        "changeSummary": "s3 v1",
                    },
                )
                assert ver.status_code == 201, ver.text

                # Export project package including continuation page sample, attach contentPageSnapshotRefs, upload & import via S3
                pkg = client.post(
                    f"/api/v1/projects/{pid}/package/export",
                    headers=ha,
                    json={"includeSamples": True, "snapshotIds": list(snap_ids.values()) + [cont_id]},
                )
                assert pkg.status_code == 200, pkg.text
                assert sk not in pkg.text and ak not in pkg.text
                pkg_dict = pkg.json()
                pkg_dict["sourceProjectId"] = str(uuid.uuid4())
                pkg_dict["projectName"] = "S3 Paginated Imported"
                pkg_dict["versions"][0]["contentPageSnapshotRefs"] = [cont_id]
                pkg_dict["versions"][0]["replayScope"] = "FULL_CHAPTER_REPLAYABLE"

                up_res = client.post("/api/v1/import/uploads", headers=ha, json={"package": pkg_dict})
                assert up_res.status_code == 201, up_res.text
                upload_id = up_res.json()["uploadId"]
                prev_res = client.post("/api/v1/import/package/preview", headers=ha, json={"uploadId": upload_id})
                assert prev_res.status_code == 200, prev_res.text
                conf_res = client.post(
                    "/api/v1/import/package/confirm",
                    headers=ha,
                    json={"uploadId": upload_id, "previewToken": prev_res.json()["previewToken"]},
                )
                assert conf_res.status_code == 201, conf_res.text
                imp_proj = conf_res.json()["project"]
                imp_pid = imp_proj["project"]["projectId"]
                imp_sid = imp_proj["project"]["sourceId"]
                imp_rs_id = imp_proj["project"]["currentVersionId"]

                # Enqueue Worker job & run standalone Worker subprocess with its OWN separate empty dir!
                job = client.post(
                    "/api/v1/tests/jobs",
                    headers=ha,
                    json={
                        "sourceId": imp_sid,
                        "ruleSetId": imp_rs_id,
                        "keyword": "星海",
                        "idempotencyKey": "s3-job-1",
                    },
                )
                assert job.status_code == 202, job.text
                job_id = job.json()["jobId"]

                worker_res = _run_worker_cli(
                    database_url=cloud_database_url,
                    s3_env=s3_env,
                    worker_storage_dir=worker_dir,
                    worker_id="worker-s3-isolated",
                )
                assert worker_res.returncode == 0, worker_res.stdout + "\n" + worker_res.stderr
                assert sk not in worker_res.stdout + worker_res.stderr

                job_done = client.get(f"/api/v1/jobs/{job_id}", headers=ha).json()
                assert job_done["status"] == "SUCCEEDED", job_done
                run_id = job_done["result"]["testRunId"]
                run_detail = client.get(f"/api/v1/tests/runs/{run_id}", headers=ha).json()
                assert run_detail["ok"] is True
                assert run_detail["contentVerificationScope"] == "FULL_CHAPTER_VERIFIED"
                assert run_detail["stages"]["content"]["pagination"]["pagesMerged"] == 2

                # Export & download from S3 + verify authenticated isolation
                exp = client.post(
                    f"/api/v1/sources/{imp_sid}/export",
                    headers=ha,
                    json={"adapterId": "legado-3", "targetVersion": "3.26101819", "ruleSetId": imp_rs_id},
                )
                assert exp.status_code == 200, exp.text
                exp_id = exp.json()["exportId"]
                assert sk not in exp.text and ak not in exp.text

                dl = client.get(f"/api/v1/exports/{exp_id}/download", headers=ha)
                assert dl.status_code == 200
                assert len(dl.content) > 50 and sk not in dl.text

                # Cross-account access rejected for snapshots, exports, and upload packages
                assert client.get(f"/api/v1/snapshots/{snap_ids['search']}", headers=hb).status_code == 403
                assert client.get(f"/api/v1/exports/{exp_id}/download", headers=hb).status_code == 403
                assert (
                    client.post(
                        "/api/v1/import/package/preview",
                        headers=hb,
                        json={"uploadId": upload_id},
                    ).status_code
                    == 403
                )

                # Unauthenticated direct S3 access is ALWAYS rejected (private bucket!)
                sample_logical_key = f"owners/{alice_id}/projects/{pid}/snapshots/{snap_ids['search']}.html"
                direct_s3_key = f"tenant-objects/v1/{sample_logical_key}"
                anon = httpx.get(f"{s3_endpoint}/bss-prod-bucket/{direct_s3_key}")
                assert anon.status_code == 403

                # Verify BOTH API & Worker touched the exact same remote S3 objects and ZERO local files were written
                assert not api_dir.exists()
                assert not worker_dir.exists()
                put_keys = {e["physicalKey"] for e in s3_state.audit_log if e["authenticated"] and e["method"] == "PUT"}
                get_keys = {e["physicalKey"] for e in s3_state.audit_log if e["authenticated"] and e["method"] == "GET"}
                assert direct_s3_key in put_keys
                assert f"tenant-objects/v1/{exp.json()['storageKey']}" in put_keys & get_keys
                assert f"tenant-objects/v1/{up_res.json()['storageKey']}" in put_keys & get_keys
                imp_detail = client.get(f"/api/v1/projects/{imp_pid}", headers=ha).json()
                bound_refs = list(imp_detail["versions"][0]["sampleRefs"].values()) + imp_detail["versions"][0]["contentPageRefs"]
                assert len(bound_refs) == 5
                for ref in bound_refs:
                    expected_phys = f"tenant-objects/v1/{ref['storageKey']}"
                    assert expected_phys in put_keys and expected_phys in get_keys


def test_cloud_07_s3_write_failures_commit_rollback_cleanup_retry_and_corruption(
    tmp_path: Path,
    cloud_database_url: str,
) -> None:
    ak = f"AKIA_FAIL_{uuid.uuid4().hex[:8]}"
    sk = f"sk-fail-s3-{uuid.uuid4().hex[:12]}"
    s3_state = MockS3State(bucket="bss-fail-bucket", access_key_id=ak, secret_access_key=sk)
    s3_port = find_free_port()
    s3_endpoint = f"http://127.0.0.1:{s3_port}"

    spec = json.loads((FIXTURES_DIR / "specs" / "valid_novel_v1.json").read_text(encoding="utf-8"))
    nv_dir = FIXTURES_DIR / "novel_site"

    with run_uvicorn_server(create_mock_s3_app(s3_state), host="127.0.0.1", port=s3_port):
        cfg = CloudConfig(
            database_url=cloud_database_url,
            storage_backend="s3",
            storage_dir=tmp_path / "unused-local",
            s3_endpoint_url=s3_endpoint,
            s3_bucket="bss-fail-bucket",
            s3_region="us-east-1",
            s3_access_key_id=ak,
            s3_secret_access_key=sk,
            signing_secret="cloud-fail-retry-secret",
            allowed_origins=[],
        )
        engine = create_pg_engine(cloud_database_url)
        storage = create_private_storage(cfg)
        try:
            sf = create_cloud_session_factory(engine)
            from cloud_api.auth import AuthService

            auth = AuthService(sf)
            svc = CloudService(session_factory=sf, storage=storage, config=cfg)
            alice = auth.register_user(username="s3_retry_alice", password="StrongPassword!1")
            proj = svc.create_project(
                alice.id,
                CreateCloudProjectRequest(name="S3 Fault Retry", baseUrl="https://fixture.example.test", initialSpec=spec),
            )
            wid = proj.project.websiteId

            # 1. Remote PUT failure -> zero DB rows -> retry after recovery succeeds
            s3_state.fail_put = True
            with pytest.raises(CloudAppError) as put_exc:
                svc.create_snapshot(
                    alice.id,
                    wid,
                    CreateCloudSnapshotRequest(
                        stage="search",
                        pageUrl="https://fixture.example.test/search?q=%E6%98%9F%E6%B5%B7",
                        html=(nv_dir / "search.html").read_text(encoding="utf-8"),
                    ),
                )
            assert put_exc.value.status_code == 503
            with sf() as db:
                assert db.execute(select(CloudPageSnapshot)).scalars().all() == []

            s3_state.fail_put = False
            snap_search = svc.create_snapshot(
                alice.id,
                wid,
                CreateCloudSnapshotRequest(
                    stage="search",
                    pageUrl="https://fixture.example.test/search?q=%E6%98%9F%E6%B5%B7",
                    html=(nv_dir / "search.html").read_text(encoding="utf-8"),
                ),
            )

            # 2. DB commit failure -> clean S3 delete removes newly uploaded object
            keys_before = set(s3_state.list_keys())
            orig_sf = svc._session_factory

            class _BoomSessionFactory:
                def __init__(self, fail_commits: int = 1) -> None:
                    self.remaining = fail_commits

                def __call__(self):
                    sess = orig_sf()
                    orig_commit = sess.commit
                    parent = self

                    def _boom():
                        if parent.remaining > 0:
                            parent.remaining -= 1
                            raise RuntimeError("Simulated PostgreSQL commit failure")
                        return orig_commit()

                    sess.commit = _boom
                    return sess

            svc._session_factory = _BoomSessionFactory(fail_commits=1)  # type: ignore[assignment]
            with pytest.raises(RuntimeError):
                svc.create_snapshot(
                    alice.id,
                    wid,
                    CreateCloudSnapshotRequest(
                        stage="detail",
                        pageUrl="https://fixture.example.test/book/1001.html",
                        html=(nv_dir / "detail.html").read_text(encoding="utf-8"),
                    ),
                )
            svc._session_factory = orig_sf
            assert set(s3_state.list_keys()) == keys_before

            # 3. DB commit failure + S3 DELETE failure -> orphan persisted in cloud_storage_cleanup_tasks -> safe retry cleans it
            s3_state.fail_delete = True
            svc._session_factory = _BoomSessionFactory(fail_commits=1)  # type: ignore[assignment]
            with pytest.raises(RuntimeError):
                svc.create_snapshot(
                    alice.id,
                    wid,
                    CreateCloudSnapshotRequest(
                        stage="detail",
                        pageUrl="https://fixture.example.test/book/1001.html",
                        html=(nv_dir / "detail.html").read_text(encoding="utf-8"),
                    ),
                )
            svc._session_factory = orig_sf
            orphan_keys = set(s3_state.list_keys()) - keys_before
            assert len(orphan_keys) == 1
            orphan_key = next(iter(orphan_keys))

            with sf() as db:
                task = db.get(CloudStorageCleanupTask, orphan_key)
                assert task is not None and task.attempts == 1

            # Retry while S3 delete still failing -> increments attempts and preserves task
            r1 = svc.retry_pending_storage_cleanups()
            assert r1["failed"] == 1 and r1["deleted"] == 0
            with sf() as db:
                assert db.get(CloudStorageCleanupTask, orphan_key).attempts == 2

            # S3 delete recovers -> retry removes remote orphan AND deletes cleanup task row
            s3_state.fail_delete = False
            r2 = svc.retry_pending_storage_cleanups()
            assert r2["deleted"] == 1 and r2["failed"] == 0
            assert orphan_key not in s3_state.list_keys()
            with sf() as db:
                assert db.execute(select(CloudStorageCleanupTask)).scalars().all() == []

            # 3b. Deterministic sync retry commits the same key -> cleanup retry preserves referenced object!
            with sf() as db:
                now = svc.get_snapshot_content(alice.id, snap_search.snapshotId).snapshot.capturedAt
                db.add(
                    CloudStorageCleanupTask(
                        storage_key=snap_search.storageKey,
                        attempts=1,
                        last_error="transient delete fail before deterministic retry committed",
                        created_at=__import__("datetime").datetime.fromisoformat(now),
                        updated_at=__import__("datetime").datetime.fromisoformat(now),
                    )
                )
                db.commit()
            r3 = svc.retry_pending_storage_cleanups()
            assert r3["skippedReferenced"] == 1 and r3["deleted"] == 0
            assert s3_state.has_object(snap_search.storageKey)

            # 4. Complete 4 stages + version -> test remote tamper, remote object deletion, and Worker outage retry
            stage_snaps = {"search": snap_search.snapshotId}
            for st, url, fname in (
                ("detail", "https://fixture.example.test/book/1001.html", "detail.html"),
                ("toc", "https://fixture.example.test/book/1001/toc.html", "toc.html"),
                ("content", "https://fixture.example.test/book/1001/ch-1.html", "chapter1.html"),
            ):
                sn = svc.create_snapshot(
                    alice.id,
                    wid,
                    CreateCloudSnapshotRequest(stage=st, pageUrl=url, html=(nv_dir / fname).read_text(encoding="utf-8")),
                )
                stage_snaps[st] = sn.snapshotId
            ver = svc.create_rule_version(
                alice.id,
                proj.project.sourceId,
                __import__("cloud_api.schemas", fromlist=["CreateCloudVersionRequest"]).CreateCloudVersionRequest(
                    spec=spec, stageSnapshotIds=stage_snaps, changeSummary="v1"
                ),
            )
            job = svc.submit_chain_test_job(
                alice.id,
                __import__("cloud_api.schemas", fromlist=["StartChainTestJobRequest"]).StartChainTestJobRequest(
                    sourceId=proj.project.sourceId, ruleSetId=ver.ruleSetId, keyword="星海"
                ),
            )

            # Corrupt remote S3 bytes -> API get_snapshot_content AND Worker both detect STORAGE_INTEGRITY_MISMATCH
            orig_bytes = s3_state.objects[snap_search.storageKey]
            s3_state.tamper_object(snap_search.storageKey, b"<html>corrupted remote object</html>")
            with pytest.raises(CloudAppError) as tamper_exc:
                svc.get_snapshot_content(alice.id, snap_search.snapshotId)
            assert tamper_exc.value.code == "STORAGE_INTEGRITY_MISMATCH"

            from cloud_api.worker import CloudWorker

            w = CloudWorker(session_factory=sf, storage=storage, worker_id="w-corrupt")
            assert w.run_once() == "FAILED"
            assert svc.get_job(alice.id, job.jobId).errorCode == "STORAGE_INTEGRITY_MISMATCH"

            # Delete remote S3 object directly -> API & Worker detect STORAGE_OBJECT_MISSING
            s3_state.delete_object_direct(snap_search.storageKey)
            with pytest.raises(CloudAppError) as miss_exc:
                svc.get_snapshot_content(alice.id, snap_search.snapshotId)
            assert miss_exc.value.code == "STORAGE_OBJECT_MISSING"

            job2 = svc.submit_chain_test_job(
                alice.id,
                __import__("cloud_api.schemas", fromlist=["StartChainTestJobRequest"]).StartChainTestJobRequest(
                    sourceId=proj.project.sourceId, ruleSetId=ver.ruleSetId, keyword="星海"
                ),
            )
            assert w.run_once() == "FAILED"
            assert svc.get_job(alice.id, job2.jobId).errorCode == "STORAGE_OBJECT_MISSING"

            # Restore remote bytes, simulate transient GET outage, then retry and succeed
            s3_state.objects[snap_search.storageKey] = orig_bytes
            s3_state.fail_get = True
            job3 = svc.submit_chain_test_job(
                alice.id,
                __import__("cloud_api.schemas", fromlist=["StartChainTestJobRequest"]).StartChainTestJobRequest(
                    sourceId=proj.project.sourceId, ruleSetId=ver.ruleSetId, keyword="星海"
                ),
            )
            assert w.run_once() == "FAILED"
            assert svc.get_job(alice.id, job3.jobId).errorCode == "STORAGE_BACKEND_UNAVAILABLE"

            s3_state.fail_get = False
            job4 = svc.submit_chain_test_job(
                alice.id,
                __import__("cloud_api.schemas", fromlist=["StartChainTestJobRequest"]).StartChainTestJobRequest(
                    sourceId=proj.project.sourceId, ruleSetId=ver.ruleSetId, keyword="星海"
                ),
            )
            assert w.run_once() == "SUCCEEDED"
            assert svc.get_test_run(alice.id, svc.get_job(alice.id, job4.jobId).result["testRunId"]).ok is True
        finally:
            storage.close()
            engine.dispose()


def test_cloud_07_s3_local_to_s3_migration_verify_and_cutover(
    tmp_path: Path,
    cloud_database_url: str,
) -> None:
    ak = f"AKIA_MIG_{uuid.uuid4().hex[:8]}"
    sk = f"sk-mig-s3-{uuid.uuid4().hex[:12]}"
    s3_state = MockS3State(bucket="bss-mig-bucket", access_key_id=ak, secret_access_key=sk)
    s3_port = find_free_port()
    s3_endpoint = f"http://127.0.0.1:{s3_port}"

    local_dir = tmp_path / "legacy-local-storage"
    spec = json.loads((FIXTURES_DIR / "specs" / "valid_novel_v1.json").read_text(encoding="utf-8"))
    nv_dir = FIXTURES_DIR / "novel_site"

    engine = create_pg_engine(cloud_database_url)
    local_cfg = CloudConfig(
        database_url=cloud_database_url,
        storage_backend="local",
        storage_dir=local_dir,
        signing_secret="mig-cutover-secret",
        allowed_origins=[],
    )
    local_storage = create_private_storage(local_cfg)
    assert isinstance(local_storage, PrivateObjectStorage)

    try:
        sf = create_cloud_session_factory(engine)
        from cloud_api.auth import AuthService
        from cloud_api.schemas import CloudExportRequest, CreateCloudVersionRequest, ProjectPackageUploadRequest, StartChainTestJobRequest
        from cloud_api.worker import CloudWorker

        auth = AuthService(sf)
        svc_local = CloudService(session_factory=sf, storage=local_storage, config=local_cfg)
        alice = auth.register_user(username="mig_alice", password="StrongPassword!1")
        proj = svc_local.create_project(
            alice.id,
            CreateCloudProjectRequest(name="Cutover Project", baseUrl="https://fixture.example.test", initialSpec=spec),
        )
        wid = proj.project.websiteId
        sid = proj.project.sourceId
        snaps: dict[str, str] = {}
        snap_keys: list[str] = []
        for st, url, fname in (
            ("search", "https://fixture.example.test/search?q=%E6%98%9F%E6%B5%B7", "search.html"),
            ("detail", "https://fixture.example.test/book/1001.html", "detail.html"),
            ("toc", "https://fixture.example.test/book/1001/toc.html", "toc.html"),
            ("content", "https://fixture.example.test/book/1001/ch-1.html", "chapter1.html"),
        ):
            sn = svc_local.create_snapshot(
                alice.id,
                wid,
                CreateCloudSnapshotRequest(stage=st, pageUrl=url, html=(nv_dir / fname).read_text(encoding="utf-8")),
            )
            snaps[st] = sn.snapshotId
            snap_keys.append(sn.storageKey)

        ver = svc_local.create_rule_version(
            alice.id,
            sid,
            CreateCloudVersionRequest(spec=spec, stageSnapshotIds=snaps, changeSummary="pre-cutover v1"),
        )
        exp = svc_local.export_rule_version(
            alice.id, sid, CloudExportRequest(adapterId="legado-3", targetVersion="3.26101819", ruleSetId=ver.ruleSetId)
        )
        pkg = svc_local.export_project_package(alice.id, proj.project.projectId, ProjectPackageExportRequest(includeSamples=False))
        svc_local.stage_import_upload(alice.id, ProjectPackageUploadRequest(package=pkg.model_dump(mode="json")))

        with run_uvicorn_server(create_mock_s3_app(s3_state), host="127.0.0.1", port=s3_port):
            s3_cfg = CloudConfig(
                database_url=cloud_database_url,
                storage_backend="s3",
                storage_dir=tmp_path / "post-cutover-empty",
                s3_endpoint_url=s3_endpoint,
                s3_bucket="bss-mig-bucket",
                s3_region="us-east-1",
                s3_access_key_id=ak,
                s3_secret_access_key=sk,
                s3_key_prefix="cutover",
                signing_secret="mig-cutover-secret",
                allowed_origins=[],
            )
            s3_storage = create_private_storage(s3_cfg)
            assert isinstance(s3_storage, S3PrivateObjectStorage)
            try:
                # Corrupt one local source object -> migration detects source mismatch BEFORE cutover
                local_snap_file = local_dir / snap_keys[0]
                orig_local_bytes = local_snap_file.read_bytes()
                local_snap_file.write_bytes(b"<html>corrupted-local</html>")
                rep_bad_src = migrate_local_to_s3(
                    session_factory=sf, source=local_storage, destination=s3_storage, verify_only=False
                )
                assert rep_bad_src.ok is False and rep_bad_src.mismatched == 1
                local_snap_file.write_bytes(orig_local_bytes)

                # Copy + verify all 6 objects (4 snapshots + 1 export + 1 upload)
                rep = migrate_local_to_s3(session_factory=sf, source=local_storage, destination=s3_storage, verify_only=False)
                assert rep.ok is True
                assert rep.totalReferenced == 6 and rep.copied == 6 and rep.verified == 6
                rep_ver = migrate_local_to_s3(session_factory=sf, source=local_storage, destination=s3_storage, verify_only=True)
                assert rep_ver.ok is True and rep_ver.verified == 6 and rep_ver.copied == 0

                # Cut over: remove local_dir completely and serve API + Worker via S3!
                __import__("shutil").rmtree(local_dir)
                svc_s3 = CloudService(session_factory=sf, storage=s3_storage, config=s3_cfg)
                for sn_id in snaps.values():
                    assert svc_s3.get_snapshot_content(alice.id, sn_id).html
                _, dl_sha, dl_raw = svc_s3.download_export_bytes(alice.id, exp.exportId)
                assert dl_sha == exp.sha256 and len(dl_raw) > 10

                job = svc_s3.submit_chain_test_job(
                    alice.id,
                    StartChainTestJobRequest(sourceId=proj.project.sourceId, ruleSetId=ver.ruleSetId, keyword="星海"),
                )
                w = CloudWorker(session_factory=sf, storage=s3_storage, worker_id="w-post-cutover")
                assert w.run_once() == "SUCCEEDED"
                assert svc_s3.get_test_run(alice.id, svc_s3.get_job(alice.id, job.jobId).result["testRunId"]).ok is True

                # Tamper destination S3 object -> verify-only rejects cutover with mismatch error
                s3_state.tamper_object(f"cutover/{snap_keys[0]}", b"tampered!")
                rep_bad = migrate_local_to_s3(session_factory=sf, source=local_storage, destination=s3_storage, verify_only=True)
                assert rep_bad.ok is False and rep_bad.mismatched == 1
            finally:
                s3_storage.close()
    finally:
        local_storage.close()
        engine.dispose()
