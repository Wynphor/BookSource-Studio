"""Browser acceptance for the independent cloud workbench."""

from __future__ import annotations

import json
import os
import uuid
from datetime import datetime, timedelta, timezone

import httpx
import pytest
from playwright.sync_api import expect, sync_playwright

from helpers import FIXTURES_DIR, REPO_ROOT, WEB_DIST_DIR, find_free_port, run_static_server, run_uvicorn_server
from local_engine.config import EngineConfig
from local_engine.main import create_app

MOCK = "https://cloud.fixture.test"
PASSWORD = "fixture-password-123"


def _login(page, username):
    page.get_by_test_id("cloud-username").fill(username)
    page.get_by_test_id("cloud-password").fill(PASSWORD)
    page.get_by_test_id("cloud-auth-submit").click()
    expect(page.get_by_test_id("cloud-current-account")).to_contain_text(username)


def _register(page, username, display_name):
    page.get_by_test_id("cloud-auth-switch").click()
    page.get_by_test_id("cloud-username").fill(username)
    page.get_by_test_id("cloud-display-name").fill(display_name)
    page.get_by_test_id("cloud-password").fill(PASSWORD)
    page.get_by_test_id("cloud-auth-submit").click()
    expect(page.get_by_test_id("cloud-login-status")).to_contain_text("注册成功")


def test_cloud_unreachable_does_not_block_local_workbench_or_community(tmp_path):
    local_port = find_free_port()
    local_origin = f"http://127.0.0.1:{local_port}"
    assert (WEB_DIST_DIR / "index.html").is_file(), "Build Vue before cloud workbench Playwright tests."
    app = create_app(EngineConfig(port=local_port, data_dir=tmp_path, web_dist_dir=WEB_DIST_DIR))
    with run_uvicorn_server(app, port=local_port), sync_playwright() as playwright:
        cloud_port = find_free_port()
        browser = playwright.chromium.launch(channel="chrome", headless=True)
        page = browser.new_page()
        auth_requests = []
        page.on("request", lambda request: auth_requests.append(request.url) if "/api/v1/auth/" in request.url else None)
        page.goto(f"{local_origin}/#/workbench")
        expect(page.get_by_test_id("projects-panel")).to_be_visible()
        page.get_by_test_id("workbench-cloud-link").click()
        expect(page.get_by_test_id("cloud-address-required")).to_be_visible()
        page.get_by_test_id("cloud-address").fill(local_origin)
        page.get_by_test_id("cloud-username").fill("unused_fixture")
        page.get_by_test_id("cloud-password").fill(PASSWORD)
        page.get_by_test_id("cloud-auth-submit").click()
        expect(page.get_by_test_id("cloud-login-error")).to_contain_text("没有提供可用的 BookSource Studio 云端 API")
        assert auth_requests == []

        page.get_by_test_id("cloud-address").fill(f"http://127.0.0.1:{cloud_port}")
        page.get_by_test_id("cloud-check-connection").click()
        expect(page.get_by_test_id("cloud-login-error")).to_contain_text("无法连接云端")

        page.get_by_role("link", name="本地工作台", exact=True).click()
        expect(page.get_by_test_id("projects-panel")).to_be_visible()
        page.get_by_role("link", name="社区目录", exact=True).click()
        expect(page.get_by_test_id("community-view")).to_be_visible()
        expect(page.get_by_test_id("community-count")).not_to_have_text("0")
        expect(page.get_by_test_id("community-error")).to_have_count(0)
        browser.close()


def test_mocked_cloud_failure_and_client_side_expiration():
    assert (WEB_DIST_DIR / "index.html").is_file(), "Build Vue before cloud workbench Playwright tests."
    with run_static_server(WEB_DIST_DIR) as web_origin, sync_playwright() as playwright:
        browser = playwright.chromium.launch(channel="chrome", headless=True)
        page = browser.new_page()
        account = {"userId": "fixture-account", "username": "mock_owner", "displayName": "模拟账号"}
        token = "fixture-memory-token"
        lifetime_seconds = 40
        fail_list = True
        fail_revoke = False
        login_requests = 0
        revoke_requests = 0

        def cloud_response(route):
            nonlocal login_requests, revoke_requests
            request = route.request
            path = request.url.removeprefix(f"{MOCK}/api/v1")
            cors = {
                "Access-Control-Allow-Origin": web_origin,
                "Access-Control-Allow-Headers": "authorization,content-type",
                "Access-Control-Allow-Methods": "GET,POST,PATCH",
            }
            if request.method == "OPTIONS":
                route.fulfill(status=204, headers=cors)
                return
            if path == "/system/health":
                route.fulfill(json={"mode": "cloud", "status": "ok", "apiVersion": "1"}, headers=cors)
            elif path == "/auth/login":
                login_requests += 1
                assert "authorization" not in request.all_headers()
                route.fulfill(json={
                    "token": token, "user": account,
                    "expiresAt": (datetime.now(timezone.utc) + timedelta(seconds=lifetime_seconds)).isoformat(),
                }, headers=cors)
            elif path == "/auth/me":
                assert request.all_headers()["authorization"] == f"Bearer {token}"
                route.fulfill(json=account, headers=cors)
            elif path == "/projects":
                assert request.all_headers()["authorization"] == f"Bearer {token}"
                if fail_list:
                    route.fulfill(status=503, json={"error": {"code": "UNAVAILABLE", "message": "临时无法读取项目"}}, headers=cors)
                else:
                    route.fulfill(json=[], headers=cors)
            elif path == "/auth/logout":
                revoke_requests += 1
                assert request.all_headers()["authorization"] == f"Bearer {token}"
                if fail_revoke:
                    route.abort()
                else:
                    route.fulfill(status=204, headers=cors)
            else:
                raise AssertionError(f"Unexpected cloud request {path}")

        page.route(f"{MOCK}/api/v1/**", cloud_response)
        page.goto(f"{web_origin}/#/cloud")
        expect(page.get_by_test_id("cloud-login-view")).to_be_visible()
        page.get_by_test_id("cloud-address").fill(MOCK)
        _login(page, account["username"])
        expect(page.get_by_test_id("cloud-list-error")).to_contain_text("临时无法读取项目")
        fail_list = False
        page.get_by_test_id("cloud-projects-refresh").click()
        expect(page.get_by_test_id("cloud-empty-projects")).to_be_visible()

        storage = page.evaluate("() => ({ local: {...localStorage}, session: {...sessionStorage}, cookie: document.cookie })")
        assert token not in json.dumps(storage)
        page.reload()
        expect(page.get_by_test_id("cloud-login-view")).to_be_visible()
        expect(page.get_by_test_id("cloud-workbench-view")).to_have_count(0)
        assert login_requests == 1

        page.get_by_test_id("cloud-address").fill(MOCK)
        _login(page, account["username"])
        fail_revoke = True
        page.get_by_test_id("cloud-logout").click()
        expect(page.get_by_test_id("cloud-session-notice")).to_contain_text("云端注销未获确认")
        expect(page.get_by_test_id("cloud-current-account")).to_have_count(0)
        assert revoke_requests == 1

        lifetime_seconds = 3
        _login(page, account["username"])
        expect(page.get_by_test_id("cloud-empty-projects")).to_be_visible()
        expect(page.get_by_test_id("cloud-login-view")).to_be_visible(timeout=6000)
        expect(page.get_by_test_id("cloud-session-notice")).to_contain_text("已过期")
        expect(page.get_by_test_id("cloud-project-list")).to_have_count(0)
        browser.close()


def test_real_cloud_browser_roundtrip_against_isolated_postgres(tmp_path, monkeypatch):
    if not os.environ.get("BSS_CLOUD_TEST_DATABASE_URL"):
        pytest.skip("Requires a marked ephemeral PostgreSQL database for the cloud browser acceptance.")
    monkeypatch.syspath_prepend(str(REPO_ROOT / "apps/cloud-api"))
    from sqlalchemy import update

    from cloud_api.auth import hash_session_token
    from cloud_api.config import CloudConfig
    from cloud_api.db.models import CloudSession
    from cloud_api.db.safety import verify_test_env_or_raise
    from cloud_api.main import create_cloud_app

    database_url = verify_test_env_or_raise()
    assert (WEB_DIST_DIR / "index.html").is_file(), "Build Vue before cloud workbench Playwright tests."
    with run_static_server(WEB_DIST_DIR) as web_origin:
        port = find_free_port()
        cloud_origin = f"http://127.0.0.1:{port}"
        app = create_cloud_app(CloudConfig(
            database_url=database_url, storage_dir=tmp_path / "cloud-storage", allowed_origins=[web_origin],
        ))
        contract = json.loads((REPO_ROOT / "packages/api-contracts/cloud-openapi.json").read_text(encoding="utf-8"))
        assert app.openapi() == contract
        with run_uvicorn_server(app, port=port), httpx.Client(base_url=cloud_origin) as api, sync_playwright() as playwright:
            cors_headers = {
                "Origin": web_origin, "Access-Control-Request-Method": "PATCH",
                "Access-Control-Request-Headers": "authorization,content-type",
            }
            approved = api.options("/api/v1/projects/example", headers=cors_headers)
            assert approved.status_code == 200 and approved.headers["access-control-allow-origin"] == web_origin
            rejected = api.options("/api/v1/projects/example", headers={**cors_headers, "Origin": "https://other.example.test"})
            assert rejected.status_code == 400 and "access-control-allow-origin" not in rejected.headers
            assert "access-control-allow-credentials" not in approved.headers

            browser = playwright.chromium.launch(channel="chrome", headless=True)
            page = browser.new_page()
            page.goto(f"{web_origin}/#/cloud")
            page.get_by_test_id("cloud-address").fill(cloud_origin)
            suffix = uuid.uuid4().hex[:10]
            alice, bob = f"fixture_alice_{suffix}", f"fixture_bob_{suffix}"
            _register(page, alice, "甲账号")
            with page.expect_request(lambda req: req.method == "GET" and req.url == f"{cloud_origin}/api/v1/auth/me") as alice_me:
                _login(page, alice)
            alice_auth = {"Authorization": alice_me.value.all_headers()["authorization"]}
            expect(page.get_by_test_id("cloud-current-account")).to_contain_text("甲账号")
            expect(page.get_by_test_id("cloud-empty-projects")).to_be_visible()

            page.get_by_test_id("cloud-project-name").fill("甲的项目")
            page.get_by_test_id("cloud-project-base-url").fill("https://fixture.example.test")
            page.get_by_test_id("cloud-project-save").click()
            expect(page.get_by_test_id("cloud-project-summary")).to_contain_text("甲的项目 · 修订号 1")
            owned = api.get("/api/v1/projects", headers=alice_auth).json()
            assert len(owned) == 1
            project_id = owned[0]["projectId"]
            project_api = f"/api/v1/projects/{project_id}"

            # Force a server-side revision conflict while the UI holds revision 1.
            external = api.patch(project_api, headers=alice_auth, json={"expectedRevision": 1, "name": "并行编辑"})
            assert external.status_code == 200
            page.get_by_test_id("cloud-project-name").fill("本页修改")
            page.get_by_test_id("cloud-project-save").click()
            expect(page.get_by_test_id("cloud-save-error")).to_contain_text("项目已在其他会话更新")
            expect(page.get_by_test_id("cloud-project-name")).to_have_value("本页修改")
            page.get_by_test_id("cloud-conflict-reload").click()
            expect(page.get_by_test_id("cloud-project-name")).to_have_value("并行编辑")

            page.get_by_test_id("cloud-project-name").fill("甲的已编辑项目")
            page.get_by_test_id("cloud-project-base-url").fill("https://updated.example.test")
            page.get_by_test_id("cloud-project-strategy").select_option("dynamic")
            page.get_by_text("编辑草稿规则 JSON").click()
            spec = json.loads((FIXTURES_DIR / "specs/valid_novel_v1.json").read_text(encoding="utf-8"))
            page.get_by_test_id("cloud-project-draft").fill(json.dumps(spec, ensure_ascii=False))
            page.get_by_test_id("cloud-project-save").click()
            expect(page.get_by_test_id("cloud-project-summary")).to_contain_text("甲的已编辑项目 · 修订号 3")
            saved = api.get(project_api, headers=alice_auth).json()
            assert saved["project"]["baseUrl"] == "https://updated.example.test"
            assert saved["project"]["fetchStrategy"] == "dynamic"
            assert saved["draftSpec"] == spec

            with page.expect_response(lambda resp: resp.url.endswith("/api/v1/auth/logout") and resp.status == 204):
                page.get_by_test_id("cloud-logout").click()
            expect(page.get_by_test_id("cloud-login-view")).to_be_visible()
            assert api.get("/api/v1/auth/me", headers=alice_auth).json()["error"]["code"] == "SESSION_REVOKED"
            _register(page, bob, "乙账号")
            with page.expect_request(lambda req: req.method == "GET" and req.url == f"{cloud_origin}/api/v1/auth/me") as bob_me:
                _login(page, bob)
            expect(page.get_by_test_id("cloud-empty-projects")).to_be_visible()
            expect(page.get_by_test_id("cloud-project-list")).to_have_count(0)
            bob_auth = {"Authorization": bob_me.value.all_headers()["authorization"]}
            assert api.get("/api/v1/projects", headers=bob_auth).json() == []
            page.evaluate("id => { window.location.hash = '/cloud?projectId=' + id; }", project_id)
            expect(page.get_by_test_id("cloud-detail-error")).to_contain_text("无权访问")
            expect(page.get_by_test_id("cloud-project-name")).to_have_count(0)
            forbidden = api.patch(project_api, headers=bob_auth, json={"expectedRevision": 3, "name": "越权修改"})
            assert forbidden.status_code == 403 and forbidden.json()["error"]["code"] == "FORBIDDEN"

            # Expire only Bob's browser session. His next request must use the backend's 401.
            with app.state.session_factory() as session:
                result = session.execute(update(CloudSession).where(
                    CloudSession.token_hash == hash_session_token(bob_auth["Authorization"].removeprefix("Bearer ")),
                ).values(expires_at=datetime.now(timezone.utc) - timedelta(seconds=1)))
                assert result.rowcount == 1
                session.commit()
            with page.expect_response(lambda resp: resp.url.endswith("/api/v1/projects") and resp.status == 401) as expired:
                page.get_by_test_id("cloud-projects-refresh").click()
            assert expired.value.json()["error"]["code"] == "SESSION_EXPIRED"
            expect(page.get_by_test_id("cloud-login-view")).to_be_visible()
            expect(page.get_by_test_id("cloud-current-account")).to_have_count(0)
            browser.close()
