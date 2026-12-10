"""Browser and isolated PostgreSQL acceptance for cloud chain jobs."""

from __future__ import annotations

import json
import os
import threading
import uuid
from collections import Counter
from datetime import datetime, timedelta, timezone
from urllib.parse import parse_qs, urlsplit

import httpx
import pytest
from playwright.sync_api import expect, sync_playwright

from helpers import FIXTURES_DIR, REPO_ROOT, WEB_DIST_DIR, find_free_port, run_static_server, run_uvicorn_server

PASSWORD = "fixture-password-123"
SITE = "https://fixture.example.test"
MOCK = "https://cloud.fixture.test"


def _ok(response, status=200):
    assert response.status_code == status, response.text
    return response.json()


def _login(page, username, address):
    page.get_by_test_id("cloud-address").fill(address)
    page.get_by_test_id("cloud-username").fill(username)
    page.get_by_test_id("cloud-password").fill(PASSWORD)
    page.get_by_test_id("cloud-auth-submit").click()
    expect(page.get_by_test_id("cloud-current-account")).to_contain_text(username)


def test_cloud_job_browser_monitor_retry_cancel_switch_and_session_end():
    assert (WEB_DIST_DIR / "index.html").is_file(), "Build Vue before cloud job Playwright tests."
    project, incomplete, empty = "owner-project", "incomplete-project", "empty-project"
    now = datetime.now(timezone.utc).isoformat()
    owner = {"userId": "owner", "username": "fixture_owner", "displayName": "夹具账号"}
    projects = [
        {
            "projectId": pid, "name": name, "ownerId": owner["userId"], "sourceId": f"src-{pid}",
            "baseUrl": SITE, "revision": 1, "fetchStrategy": "http", "updatedAt": now,
        }
        for pid, name in [(project, "分页项目"), (incomplete, "缺样本项目"), (empty, "缺版本项目")]
    ]
    failed_job = {
        "jobId": "previous-failure", "projectId": project, "status": "FAILED", "operation": "chain_test",
        "message": "执行失败", "progress": 35, "errorCode": "WORKER_EXECUTION_FAILED",
        "errorMessage": "快照摘要核对失败", "lastSeq": 3, "createdAt": now, "updatedAt": now,
    }
    jobs = {failed_job["jobId"]: failed_job}
    submissions = []
    poll_requests = Counter()
    revoked = False

    with run_static_server(WEB_DIST_DIR) as web_origin, sync_playwright() as playwright:
        browser = playwright.chromium.launch(channel="chrome", headless=True)
        page = browser.new_page()

        def respond(route):
            nonlocal revoked
            request = route.request
            url = urlsplit(request.url)
            path = url.path.removeprefix("/api/v1")
            cors = {
                "Access-Control-Allow-Origin": web_origin,
                "Access-Control-Allow-Headers": "authorization,content-type",
                "Access-Control-Allow-Methods": "GET,POST",
            }
            if request.method == "OPTIONS":
                route.fulfill(status=204, headers=cors)
            elif path == "/system/health":
                route.fulfill(json={"mode": "cloud", "status": "ok", "apiVersion": "1"}, headers=cors)
            elif path == "/auth/login":
                revoked = False
                route.fulfill(json={
                    "token": "fixture-bearer", "user": owner,
                    "expiresAt": (datetime.now(timezone.utc) + timedelta(minutes=5)).isoformat(),
                }, headers=cors)
            elif path == "/auth/me":
                assert request.all_headers()["authorization"] == "Bearer fixture-bearer"
                route.fulfill(json=owner, headers=cors)
            elif path == "/auth/logout":
                revoked = True
                route.fulfill(status=204, headers=cors)
            elif path == "/projects":
                route.fulfill(json=projects, headers=cors)
            elif path.startswith("/projects/"):
                pid = path.split("/")[-1]
                summary = next(item for item in projects if item["projectId"] == pid)
                stages = ["search", "detail", "toc", "content"] if pid == project else ["search"]
                v1 = {
                    "ruleSetId": f"rule-{pid}", "sourceId": summary["sourceId"], "version": 1,
                    "sampleRefs": {stage: {"snapshotId": f"{pid}-{stage}"} for stage in stages},
                    "contentPageRefs": [],
                }
                route.fulfill(json={
                    "project": {**summary, "currentVersionId": v1["ruleSetId"] if pid != empty else None},
                    "draftSpec": {}, "draftValidation": {"valid": True}, "versions": [v1] if pid != empty else [],
                }, headers=cors)
            elif path == "/jobs":
                pid = parse_qs(url.query)["projectId"][0]
                route.fulfill(json=[job for job in jobs.values() if job["projectId"] == pid], headers=cors)
            elif path == "/tests/jobs":
                payload = request.post_data_json
                submissions.append(payload)
                key = payload["idempotencyKey"]
                existing = next((job for job in jobs.values() if job.get("idempotencyKey") == key), None)
                if existing:
                    route.fulfill(status=202, json={**existing, "deduplicated": True}, headers=cors)
                    return
                job_id = "lost-response" if len(submissions) == 1 else "next-run"
                jobs[job_id] = {
                    **failed_job, "jobId": job_id, "status": "RUNNING", "progress": 35, "stage": "search",
                    "message": "Worker 已认领", "errorCode": None, "errorMessage": None,
                    "idempotencyKey": key, "lastSeq": 2,
                }
                if len(submissions) == 1:
                    route.abort("failed")
                else:
                    route.fulfill(status=202, json=jobs[job_id], headers=cors)
            elif path.endswith("/cancel"):
                job_id = path.split("/")[-2]
                jobs[job_id] = {**jobs[job_id], "cancelRequested": True, "lastSeq": 3}
                route.fulfill(json=jobs[job_id], headers=cors)
            elif path.startswith("/jobs/"):
                job_id = path.split("/")[-1]
                poll_requests[job_id] += 1
                if revoked:
                    route.fulfill(status=401, json={"error": {"code": "SESSION_EXPIRED", "message": "Expired"}}, headers=cors)
                else:
                    route.fulfill(json=jobs[job_id], headers=cors)
            else:
                raise AssertionError(f"Unexpected request {path}")

        page.route(f"{MOCK}/api/v1/**", respond)
        page.goto(f"{web_origin}/#/cloud")
        _login(page, owner["username"], MOCK)

        page.get_by_test_id(f"cloud-project-{empty}").click()
        expect(page.get_by_test_id("cloud-chain-no-version")).to_be_visible()
        page.get_by_test_id(f"cloud-project-{incomplete}").click()
        expect(page.get_by_test_id("cloud-chain-missing")).to_contain_text("详情、目录、正文")
        expect(page.get_by_test_id("cloud-chain-submit")).to_be_disabled()
        page.get_by_test_id(f"cloud-project-{project}").click()
        expect(page.get_by_test_id("cloud-job-failure")).to_contain_text("快照摘要核对失败")

        page.get_by_test_id("cloud-chain-keyword").fill("星海")
        submit = page.get_by_test_id("cloud-chain-submit")
        submit.click()
        expect(submit).to_have_text("重试提交")
        expect(page.get_by_test_id("cloud-chain-submit-error")).to_contain_text("无法连接云端")
        submit.click()
        expect(submit).to_be_disabled()
        expect(submit).to_have_text("已提交")
        assert len(submissions) == 2 and submissions[0] == submissions[1]
        assert list(jobs).count("lost-response") == 1

        first = page.get_by_test_id("cloud-job-lost-response")
        expect(first.get_by_test_id("cloud-job-progress")).to_have_text("35%")
        first.get_by_test_id("cloud-job-cancel").click()
        expect(first.get_by_test_id("cloud-job-cancel-requested")).to_contain_text("等待 Worker")
        expect(first.get_by_test_id("cloud-job-status")).to_have_text("运行中")
        jobs["lost-response"] = {**jobs["lost-response"], "status": "CANCELLED", "lastSeq": 4, "message": "Worker 已取消"}
        expect(first.get_by_test_id("cloud-job-status")).to_have_text("已取消")
        stopped = poll_requests["lost-response"]
        page.wait_for_timeout(1200)
        assert poll_requests["lost-response"] == stopped

        page.get_by_test_id("cloud-chain-submit-again").click()
        expect(page.get_by_test_id("cloud-job-next-run")).to_be_visible()
        assert len(submissions) == 3 and submissions[-1]["idempotencyKey"] != submissions[0]["idempotencyKey"]
        with page.expect_request(f"{MOCK}/api/v1/jobs/next-run"):
            pass
        page.get_by_test_id(f"cloud-project-{empty}").click()
        expect(page.get_by_test_id("cloud-chain-no-version")).to_be_visible()
        stopped = poll_requests["next-run"]
        page.wait_for_timeout(1200)
        assert poll_requests["next-run"] == stopped

        page.get_by_test_id(f"cloud-project-{project}").click()
        expect(page.get_by_test_id("cloud-job-next-run")).to_be_visible()
        revoked = True
        expect(page.get_by_test_id("cloud-login-view")).to_be_visible()
        expect(page.get_by_test_id("cloud-chain-panel")).to_have_count(0)
        expect(page.get_by_test_id("cloud-session-notice")).to_contain_text("会话已失效")
        stopped = poll_requests["next-run"]
        page.wait_for_timeout(1200)
        assert poll_requests["next-run"] == stopped

        _login(page, owner["username"], MOCK)
        page.get_by_test_id(f"cloud-project-{project}").click()
        expect(page.get_by_test_id("cloud-job-next-run")).to_be_visible()
        page.get_by_test_id("cloud-logout").click()
        expect(page.get_by_test_id("cloud-login-view")).to_be_visible()
        stopped = poll_requests["next-run"]
        page.wait_for_timeout(1200)
        assert poll_requests["next-run"] == stopped
        browser.close()


def _authorize(api, username):
    payload = {"username": username, "password": PASSWORD}
    _ok(api.post("/api/v1/auth/register", json=payload), 201)
    token = _ok(api.post("/api/v1/auth/login", json=payload))["token"]
    return {"Authorization": f"Bearer {token}"}


def _seed_paginated_project(api, headers, session_factory):
    from cloud_api.db.models import CloudRuleSetContentPage

    spec = json.loads((FIXTURES_DIR / "specs/valid_novel_paginated_v1.json").read_text(encoding="utf-8"))
    project = _ok(api.post("/api/v1/projects", headers=headers, json={
        "name": "Worker 分页联测夹具", "baseUrl": SITE, "initialSpec": spec,
    }), 201)["project"]
    paths = [
        ("search", "/search?q=%E6%98%9F%E6%B5%B7", "search.html"),
        ("detail", "/book/1001.html", "detail.html"),
        ("toc", "/book/1001/toc.html", "toc.html"),
        ("content", "/book/1001/ch-1-p1.html", "book/1001/ch-1-p1.html"),
        ("content", "/book/1001/sub/ch-1-p2.html", "book/1001/sub/ch-1-p2.html"),
    ]
    snapshots = []
    for stage, url, fixture in paths:
        snapshot = _ok(api.post(f"/api/v1/websites/{project['websiteId']}/snapshots", headers=headers, json={
            "stage": stage, "pageUrl": SITE + url,
            "html": (FIXTURES_DIR / "novel_site_paginated" / fixture).read_text(encoding="utf-8"),
        }), 201)
        snapshots.append(snapshot)
    v1 = _ok(api.post(f"/api/v1/sources/{project['sourceId']}/versions", headers=headers, json={
        "spec": spec, "stageSnapshotIds": {s["stage"]: s["snapshotId"] for s in snapshots[:4]},
    }), 201)
    # The public create-version request binds the four primary samples. Seed one ordered continuation as a fixture.
    with session_factory() as session:
        session.add(CloudRuleSetContentPage(
            rule_set_id=v1["ruleSetId"], page_index=2, snapshot_id=snapshots[-1]["snapshotId"],
        ))
        session.commit()
    return project, v1


def test_cloud_browser_to_actual_worker_on_isolated_postgres(tmp_path, monkeypatch):
    if not os.environ.get("BSS_CLOUD_TEST_DATABASE_URL"):
        pytest.skip("Requires a marked ephemeral PostgreSQL database for the Worker acceptance.")
    monkeypatch.syspath_prepend(str(REPO_ROOT / "apps/cloud-api"))
    from cloud_api.config import CloudConfig
    from cloud_api.db.safety import verify_test_env_or_raise
    from cloud_api.main import create_cloud_app
    from cloud_api.worker import CloudWorker

    database_url = verify_test_env_or_raise()
    assert (WEB_DIST_DIR / "index.html").is_file(), "Build Vue before cloud job Playwright tests."
    with run_static_server(WEB_DIST_DIR) as web_origin:
        port = find_free_port()
        cloud_origin = f"http://127.0.0.1:{port}"
        app = create_cloud_app(CloudConfig(
            database_url=database_url, storage_dir=tmp_path / "cloud-storage", allowed_origins=[web_origin],
        ))
        with run_uvicorn_server(app, port=port), httpx.Client(base_url=cloud_origin) as api, sync_playwright() as playwright:
            suffix = uuid.uuid4().hex[:10]
            alice = f"chain_alice_{suffix}"
            alice_auth = _authorize(api, alice)
            bob_auth = _authorize(api, f"chain_bob_{suffix}")
            project, v1 = _seed_paginated_project(api, alice_auth, app.state.session_factory)
            project_id = project["projectId"]

            browser = playwright.chromium.launch(channel="chrome", headless=True)
            page = browser.new_page()
            page.goto(f"{web_origin}/#/cloud")
            _login(page, alice, cloud_origin)
            page.get_by_test_id(f"cloud-project-{project_id}").click()
            page.get_by_test_id("cloud-chain-version").select_option(v1["ruleSetId"])
            expect(page.get_by_test_id("cloud-chain-bound-pages")).to_contain_text("1 份正文续页")
            page.get_by_test_id("cloud-chain-keyword").fill("星海")
            page.get_by_text("联测断言（可选）").click()
            page.get_by_test_id("cloud-assert-expectedBookTitle").fill("星海远航")
            page.get_by_test_id("cloud-assert-expectedContinuationSnippet").fill("ALPHA-CONTINUE-99")
            page.get_by_test_id("cloud-assert-forbiddenNextChapterSnippet").fill("BETA-CHAPTER2-FORBIDDEN")
            page.get_by_test_id("cloud-assert-expectedMinContentPages").fill("2")
            with page.expect_response(lambda response: response.url.endswith("/api/v1/tests/jobs") and response.status == 202) as accepted:
                page.get_by_test_id("cloud-chain-submit").click()
            job = accepted.value.json()
            payload = accepted.value.request.post_data_json
            assert payload["ruleSetId"] == v1["ruleSetId"] and payload["idempotencyKey"]
            repeat = _ok(api.post("/api/v1/tests/jobs", headers=alice_auth, json=payload), 202)
            assert repeat["jobId"] == job["jobId"] and repeat["deduplicated"] is True
            all_jobs = _ok(api.get("/api/v1/jobs", headers=alice_auth, params={"projectId": project_id}))
            assert [item["jobId"] for item in all_jobs] == [job["jobId"]]

            entered = threading.Event()
            release = threading.Event()
            outcomes = []

            def hold(_job_id, _attempt):
                entered.set()
                if not release.wait(20):
                    raise RuntimeError("timed out waiting for browser progress assertion")

            worker = CloudWorker(
                session_factory=app.state.session_factory, storage=app.state.storage,
                worker_id="cloud-workbench-chain-fixture", mid_execution_hook=hold,
            )
            thread = threading.Thread(target=lambda: outcomes.append(worker.run_once()), daemon=True)
            thread.start()
            try:
                assert entered.wait(10)
                job_row = page.get_by_test_id(f"cloud-job-{job['jobId']}")
                expect(job_row.get_by_test_id("cloud-job-status")).to_have_text("运行中")
                expect(job_row.get_by_test_id("cloud-job-progress")).to_have_text("30%")
                job_path = f"/api/v1/jobs/{job['jobId']}"
                for response in (
                    api.get("/api/v1/jobs", headers=bob_auth, params={"projectId": project_id}),
                    api.get(job_path, headers=bob_auth),
                    api.post(f"{job_path}/cancel", headers=bob_auth),
                ):
                    assert _ok(response, 403)["error"]["code"] == "FORBIDDEN"
            finally:
                release.set()
                thread.join(12)
            assert outcomes == ["SUCCEEDED"]

            expect(job_row.get_by_test_id("cloud-job-status")).to_have_text("已完成")
            job_row.get_by_test_id("cloud-job-open-report").click()
            report = page.get_by_test_id("cloud-chain-report")
            expect(report).to_contain_text("联测通过")
            expect(page.get_by_test_id("cloud-report-pagination")).to_contain_text("整章已验证")
            expect(page.get_by_test_id("cloud-report-pagination")).to_contain_text("合并 2 页")
            for stage in ("search", "detail", "toc", "content"):
                expect(page.get_by_test_id(f"cloud-report-stage-{stage}")).to_contain_text("通过")
            done = _ok(api.get(job_path, headers=alice_auth))
            test_run_id = done["result"]["testRunId"]
            actual = _ok(api.get(f"/api/v1/tests/runs/{test_run_id}", headers=alice_auth))
            assert actual["jobId"] == job["jobId"] and actual["contentVerificationScope"] == "FULL_CHAPTER_VERIFIED"
            assert _ok(api.get(f"/api/v1/tests/runs/{test_run_id}", headers=bob_auth), 403)["error"]["code"] == "FORBIDDEN"

            # Worker success means a report was produced, even when a rule assertion failed.
            page.get_by_test_id("cloud-assert-expectedBookTitle").fill("故意不匹配")
            with page.expect_response(lambda response: response.url.endswith("/api/v1/tests/jobs") and response.status == 202) as second:
                page.get_by_test_id("cloud-chain-submit").click()
            second_job = second.value.json()
            assert second_job["jobId"] != job["jobId"]
            assert worker.run_once() == "SUCCEEDED"
            second_row = page.get_by_test_id(f"cloud-job-{second_job['jobId']}")
            expect(second_row).to_contain_text("联测未通过")
            second_row.get_by_test_id("cloud-job-open-report").click()
            expect(page.get_by_test_id("cloud-report-diagnostics")).to_contain_text("ASSERTION_FAILED")
            browser.close()
