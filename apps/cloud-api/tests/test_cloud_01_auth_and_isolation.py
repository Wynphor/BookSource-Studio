"""Cloud-01: Two-account tenant isolation, RBAC/ownership checks, and Cloud-off local independence."""

from __future__ import annotations

import json
from pathlib import Path

import httpx
import pytest

from cloud_api.config import CloudConfig
from cloud_api.main import create_cloud_app
from cloud_api.worker import CloudWorker
from core.community import validate_community_directory
from local_engine.config import EngineConfig
from local_engine.main import create_app as create_local_app
from tests.helpers import FIXTURES_DIR, REPO_ROOT

CLOUD_ISOLATION_ARTIFACT = REPO_ROOT / "tests" / "artifacts" / "p4_cloud_isolation_report.json"


def _load_same_page_samples() -> list[tuple[str, str, str]]:
    sp = FIXTURES_DIR / "novel_site_same_page"
    return [
        ("search", "https://fixture.example.test/search?q=%E6%98%9F%E6%B5%B7", (sp / "search.html").read_text(encoding="utf-8")),
        ("detail", "https://fixture.example.test/book/2001.html", (sp / "book_and_toc.html").read_text(encoding="utf-8")),
        ("toc", "https://fixture.example.test/book/2001.html", (sp / "book_and_toc.html").read_text(encoding="utf-8")),
        ("content", "https://fixture.example.test/book/2001/ch-1.html", (sp / "chapter1.html").read_text(encoding="utf-8")),
    ]


async def _run_owner_workflow(
    client: httpx.AsyncClient,
    *,
    worker: CloudWorker,
    username: str,
    password: str,
    project_name: str,
    spec: dict,
) -> dict:
    reg = await client.post(
        "/api/v1/auth/register",
        json={"username": username, "password": password, "displayName": username.title()},
    )
    assert reg.status_code == 201, reg.text
    login = await client.post("/api/v1/auth/login", json={"username": username, "password": password})
    assert login.status_code == 200, login.text
    auth_payload = login.json()
    headers = {"Authorization": f"Bearer {auth_payload['token']}"}

    proj_resp = await client.post(
        "/api/v1/projects",
        headers=headers,
        json={"name": project_name, "baseUrl": "https://fixture.example.test", "initialSpec": spec},
    )
    assert proj_resp.status_code == 201, proj_resp.text
    proj_detail = proj_resp.json()
    pid = proj_detail["project"]["projectId"]
    wid = proj_detail["project"]["websiteId"]
    sid = proj_detail["project"]["sourceId"]

    stage_snap_ids: dict[str, str] = {}
    for stage, page_url, html in _load_same_page_samples():
        snap_resp = await client.post(
            f"/api/v1/websites/{wid}/snapshots",
            headers=headers,
            json={"stage": stage, "pageUrl": page_url, "html": html, "inputKind": "fixture"},
        )
        assert snap_resp.status_code == 201, snap_resp.text
        stage_snap_ids[stage] = snap_resp.json()["snapshotId"]

    ver_resp = await client.post(
        f"/api/v1/sources/{sid}/versions",
        headers=headers,
        json={
            "spec": spec,
            "stageSnapshotIds": stage_snap_ids,
            "origin": "manual",
            "changeSummary": f"{username} 初始正式版本",
        },
    )
    assert ver_resp.status_code == 201, ver_resp.text
    rs_id = ver_resp.json()["ruleSetId"]

    job_resp = await client.post(
        "/api/v1/tests/jobs",
        headers=headers,
        json={
            "sourceId": sid,
            "ruleSetId": rs_id,
            "keyword": "星海",
            "idempotencyKey": f"{username}-run-1",
        },
    )
    assert job_resp.status_code == 202, job_resp.text
    job_id = job_resp.json()["jobId"]

    assert worker.run_once() == "SUCCEEDED"

    job_done = (await client.get(f"/api/v1/jobs/{job_id}", headers=headers)).json()
    assert job_done["status"] == "SUCCEEDED"
    assert job_done["result"]["ok"] is True
    test_run_id = job_done["result"]["testRunId"]

    exp_resp = await client.post(
        f"/api/v1/sources/{sid}/export",
        headers=headers,
        json={"ruleSetId": rs_id, "adapterId": "legado-3", "targetVersion": "3.26101819"},
    )
    assert exp_resp.status_code == 200, exp_resp.text
    export_id = exp_resp.json()["exportId"]

    return {
        "userId": auth_payload["user"]["userId"],
        "token": auth_payload["token"],
        "headers": headers,
        "projectId": pid,
        "websiteId": wid,
        "sourceId": sid,
        "ruleSetId": rs_id,
        "snapshotId": stage_snap_ids["search"],
        "jobId": job_id,
        "testRunId": test_run_id,
        "exportId": export_id,
    }


@pytest.mark.asyncio
async def test_cloud_01_two_account_isolation_and_local_independence(
    tmp_path: Path, cloud_database_url: str
) -> None:
    spec = json.loads((FIXTURES_DIR / "specs" / "valid_novel_same_page_v1.json").read_text(encoding="utf-8"))
    storage_dir = tmp_path / "cloud-storage"
    app = create_cloud_app(
        CloudConfig(
            database_url=cloud_database_url,
            storage_dir=storage_dir,
            signing_secret="cloud-01-test-signing-secret",
        )
    )
    try:
        worker = CloudWorker(
            session_factory=app.state.session_factory,
            storage=app.state.storage,
            worker_id="cloud-01-worker",
        )
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://cloud.test") as client:
            # 1. Unauthenticated requests reject with 401
            unauth = await client.get("/api/v1/projects")
            assert unauth.status_code == 401
            assert unauth.json()["error"]["code"] == "UNAUTHORIZED"

            # 2. Both Alice and Bob complete independent end-to-end flows
            alice = await _run_owner_workflow(
                client,
                worker=worker,
                username="alice_cloud",
                password="AliceStrongPassword!1",
                project_name="Alice 同页小说项目",
                spec=spec,
            )
            bob = await _run_owner_workflow(
                client,
                worker=worker,
                username="bob_cloud",
                password="BobStrongPassword!2",
                project_name="Bob 同页小说项目",
                spec=spec,
            )

            # 3. List endpoints strictly return only caller's resources
            alice_projs = (await client.get("/api/v1/projects", headers=alice["headers"])).json()
            bob_projs = (await client.get("/api/v1/projects", headers=bob["headers"])).json()
            assert [p["projectId"] for p in alice_projs] == [alice["projectId"]]
            assert [p["projectId"] for p in bob_projs] == [bob["projectId"]]

            alice_jobs = (await client.get("/api/v1/jobs", headers=alice["headers"])).json()
            assert [j["jobId"] for j in alice_jobs] == [alice["jobId"]]

            # 4. Cross-account direct requests by ID are rejected with 403 FORBIDDEN across all resource types
            cross_checks = [
                ("get_project", "GET", f"/api/v1/projects/{alice['projectId']}"),
                ("patch_project", "PATCH", f"/api/v1/projects/{alice['projectId']}"),
                ("get_snapshot", "GET", f"/api/v1/snapshots/{alice['snapshotId']}"),
                ("list_versions", "GET", f"/api/v1/sources/{alice['sourceId']}/versions"),
                ("get_version", "GET", f"/api/v1/versions/{alice['ruleSetId']}"),
                ("get_job", "GET", f"/api/v1/jobs/{alice['jobId']}"),
                ("cancel_job", "POST", f"/api/v1/jobs/{alice['jobId']}/cancel"),
                ("stream_job_events", "GET", f"/api/v1/jobs/{alice['jobId']}/events"),
                ("get_test_run", "GET", f"/api/v1/tests/runs/{alice['testRunId']}"),
                ("get_export", "GET", f"/api/v1/exports/{alice['exportId']}"),
                ("download_export", "GET", f"/api/v1/exports/{alice['exportId']}/download"),
            ]
            cross_results: list[dict] = []
            for label, method, path in cross_checks:
                kwargs = {"headers": bob["headers"]}
                if method == "PATCH":
                    kwargs["json"] = {"expectedRevision": 1, "name": "Hijacked"}
                resp = await client.request(method, path, **kwargs)
                assert resp.status_code == 403, f"{label} expected 403, got {resp.status_code}: {resp.text}"
                err_body = resp.json()
                assert err_body["error"]["code"] == "FORBIDDEN"
                assert err_body["error"]["requestId"]
                cross_results.append({"endpoint": label, "statusCode": resp.status_code, "code": err_body["error"]["code"]})

            # Bob CAN read his own SSE events and download his own export
            bob_sse = await client.get(f"/api/v1/jobs/{bob['jobId']}/events", headers=bob["headers"])
            assert bob_sse.status_code == 200
            assert "event: succeeded" in bob_sse.text
            bob_dl = await client.get(f"/api/v1/exports/{bob['exportId']}/download", headers=bob["headers"])
            assert bob_dl.status_code == 200
            assert bob_dl.headers.get("X-Content-Sha256")

            # Logout revokes token immediately
            lo = await client.post("/api/v1/auth/logout", headers=bob["headers"])
            assert lo.status_code == 204
            after_lo = await client.get("/api/v1/projects", headers=bob["headers"])
            assert after_lo.status_code == 401
            assert after_lo.json()["error"]["code"] == "SESSION_REVOKED"
    finally:
        app.state.engine.dispose()

    # 5. Cloud-off independence: Local Engine & static community index remain operational without Cloud API running
    local_app = create_local_app(EngineConfig(host="127.0.0.1", port=18499, data_dir=tmp_path / "local-engine-off"))
    try:
        local_transport = httpx.ASGITransport(app=local_app)
        async with httpx.AsyncClient(transport=local_transport, base_url="http://127.0.0.1:18499") as local_client:
            h = await local_client.get("/api/v1/system/health")
            assert h.status_code == 200 and h.json()["status"] == "ok"
            sess = await local_client.post(
                "/api/v1/system/local-session", headers={"Origin": "http://127.0.0.1:18499"}
            )
            assert sess.status_code == 200
            lh = {"Origin": "http://127.0.0.1:18499", "Authorization": f"Bearer {sess.json()['token']}"}
            lp = await local_client.post(
                "/api/v1/projects",
                headers=lh,
                json={"name": "离线独立本地项目", "baseUrl": "https://fixture.example.test", "initialSpec": spec},
            )
            assert lp.status_code == 201
    finally:
        local_app.state.session_factory.kw["bind"].dispose()

    val_res = validate_community_directory(
        REPO_ROOT / "community",
        baseline_state_path=REPO_ROOT / "community" / "state.json",
        candidate_state_path=REPO_ROOT / "community" / "state.json",
    )
    assert val_res.ok is True
    assert (REPO_ROOT / "apps" / "web" / "dist-subpath" / "community" / "index.json").is_file()

    CLOUD_ISOLATION_ARTIFACT.parent.mkdir(parents=True, exist_ok=True)
    CLOUD_ISOLATION_ARTIFACT.write_text(
        json.dumps(
            {
                "aliceUserId": alice["userId"],
                "bobUserId": bob["userId"],
                "crossAccountRejections": cross_results,
                "revokedSessionCode": "SESSION_REVOKED",
                "cloudOffLocalEngineOk": True,
                "cloudOffStaticCommunityOk": True,
            },
            ensure_ascii=False,
            indent=2,
        )
        + "\n",
        encoding="utf-8",
    )
