"""Roadmap 3: Acquisition, error recovery, network/data boundaries, and dedicated browser profile lifecycle."""

from __future__ import annotations

import asyncio
import json
import os
import sqlite3
import subprocess
import threading
from contextlib import ExitStack, asynccontextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import AsyncIterator

import httpcore
import httpx
import pytest
import uvicorn
from playwright.async_api import async_playwright

import local_engine.browser_profile as bp_mod
from local_engine.browser_profile import DedicatedProfileManager
from local_engine.config import EngineConfig
from local_engine.fetcher import DynamicBrowserFetcher, HttpFetcher
from local_engine.main import create_app
from local_engine.security import EngineAppError, TargetUrlPolicy, sanitize_diagnostic_value, sanitize_text_urls
from tests.helpers import (
    FIXTURES_DIR,
    WEB_DIST_DIR,
    find_free_port,
    run_controlled_auth_novel_site,
    run_controlled_novel_site,
    run_static_server,
    run_uvicorn_server,
    wait_for_port,
)


@asynccontextmanager
async def _run_uvicorn_in_same_loop(app, *, host: str = "127.0.0.1", port: int | None = None) -> AsyncIterator[int]:
    """Run Uvicorn on the test's own event loop so interactive Playwright contexts share the loop."""
    bound_port = port or find_free_port()
    config = uvicorn.Config(app, host=host, port=bound_port, log_level="warning")
    server = uvicorn.Server(config)
    task = asyncio.create_task(server.serve())
    try:
        deadline = asyncio.get_running_loop().time() + 10.0
        while asyncio.get_running_loop().time() < deadline:
            try:
                _reader, writer = await asyncio.open_connection(host, bound_port)
                writer.close()
                await writer.wait_closed()
                break
            except OSError:
                await asyncio.sleep(0.05)
        else:
            raise TimeoutError(f"Uvicorn server at {host}:{bound_port} did not become ready.")
        yield bound_port
    finally:
        server.should_exit = True
        await task


@pytest.mark.asyncio
async def test_roadmap3_profile_lifecycle_conflicts_manual_close_and_shutdown(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    data_dir = tmp_path / "profile-lifecycle"
    with run_controlled_novel_site() as (site_url, site_port):
        port1 = find_free_port()
        cfg1 = EngineConfig(
            host="127.0.0.1",
            port=port1,
            data_dir=data_dir,
            runtime_mode="controlled_test",
            allowed_fetch_hosts=[f"127.0.0.1:{site_port}"],
        )
        app1 = create_app(cfg1)
        base1 = f"http://127.0.0.1:{port1}"

        async with _run_uvicorn_in_same_loop(app1, host="127.0.0.1", port=port1):
            async with httpx.AsyncClient(base_url=base1, timeout=15.0) as client:
                sess = await client.post("/api/v1/system/local-session", headers={"Origin": base1})
                headers = {"Origin": base1, "Authorization": f"Bearer {sess.json()['token']}"}

                proj = await client.post(
                    "/api/v1/projects",
                    headers=headers,
                    json={"name": "Profile Lifecycle", "baseUrl": "https://fixture.example.test"},
                )
                assert proj.status_code == 201
                wid = proj.json()["project"]["websiteId"]
                expected_profile_id = f"site-{wid}"

                # 1. Initial status is uninitialized
                st0 = await client.get(f"/api/v1/websites/{wid}/profile", headers=headers)
                assert st0.status_code == 200
                assert st0.json()["profileId"] == expected_profile_id
                assert st0.json()["state"] == "uninitialized"
                assert st0.json()["locked"] is False

                # 2. Launch failure (simulated Playwright launch error) releases lock and refreshes status
                orig_async_pw = bp_mod.async_playwright

                class _FailingStarter:
                    async def start(self):
                        raise RuntimeError("simulated browser driver start failure")

                monkeypatch.setattr(bp_mod, "async_playwright", lambda: _FailingStarter())
                fail_launch = await client.post(
                    f"/api/v1/websites/{wid}/profile/launch",
                    headers=headers,
                    json={"url": f"{site_url}/search", "headless": True},
                )
                assert fail_launch.status_code == 502
                assert fail_launch.json()["error"]["code"] == "BROWSER_LAUNCH_FAILED"
                assert fail_launch.json()["error"]["step"] == "browser_launch"
                monkeypatch.setattr(bp_mod, "async_playwright", orig_async_pw)

                st_after_fail = await client.get(f"/api/v1/websites/{wid}/profile", headers=headers)
                assert st_after_fail.status_code == 200
                assert st_after_fail.json()["locked"] is False
                assert st_after_fail.json()["session"]["active"] is False
                assert st_after_fail.json()["session"]["lastCloseReason"] == "launch_failed"

                # 3. Launch succeeds immediately after failure; state becomes running_interactive
                launch1 = await client.post(
                    f"/api/v1/websites/{wid}/profile/launch",
                    headers=headers,
                    json={"url": f"{site_url}/search", "headless": True},
                )
                assert launch1.status_code == 200
                assert launch1.json()["launched"] is True
                assert launch1.json()["profile"]["state"] == "running_interactive"
                assert launch1.json()["profile"]["locked"] is True
                assert launch1.json()["profile"]["lockOwner"] == "interactive"

                # 4. Concurrent capture (sync + job) and clear return explicit 409 PROFILE_LOCKED
                cap_conflict = await client.post(
                    f"/api/v1/websites/{wid}/capture",
                    headers=headers,
                    json={"stage": "search", "mode": "playwright", "pageUrl": f"{site_url}/search"},
                )
                assert cap_conflict.status_code == 409
                assert cap_conflict.json()["error"]["code"] == "PROFILE_LOCKED"
                assert cap_conflict.json()["error"]["category"] == "profile_locked"
                assert cap_conflict.json()["error"]["step"] == "profile_lock_acquire"
                assert cap_conflict.json()["error"]["details"]["lockOwner"] == "interactive"

                job_conflict = await client.post(
                    f"/api/v1/websites/{wid}/capture/jobs",
                    headers=headers,
                    json={"stage": "search", "mode": "playwright", "pageUrl": f"{site_url}/search"},
                )
                assert job_conflict.status_code == 202
                job_id = job_conflict.json()["jobId"]
                for _ in range(40):
                    jr = await client.get(f"/api/v1/jobs/{job_id}", headers=headers)
                    if jr.json()["status"] in ("SUCCEEDED", "FAILED", "CANCELLED"):
                        break
                    await asyncio.sleep(0.05)
                assert jr.json()["status"] == "FAILED"
                assert jr.json()["errorCode"] == "PROFILE_LOCKED"
                assert jr.json()["result"]["category"] == "profile_locked"
                assert jr.json()["result"]["step"] == "profile_lock_acquire"

                clear_conflict = await client.post(
                    f"/api/v1/websites/{wid}/profile/clear",
                    headers=headers,
                    json={"confirmProfileId": expected_profile_id, "confirmWebsiteId": wid, "confirmClear": True},
                )
                assert clear_conflict.status_code == 409
                assert clear_conflict.json()["error"]["code"] == "PROFILE_LOCKED"
                assert clear_conflict.json()["error"]["step"] == "profile_clear_lock_check"

                # 5. User manually closes browser window -> lock released and status refreshes to idle
                rec = app1.state.interactive_browser._records[expected_profile_id]
                assert rec.session is not None
                await rec.session.context.close()
                for _ in range(30):
                    st_manual_closed = await client.get(f"/api/v1/websites/{wid}/profile", headers=headers)
                    if not st_manual_closed.json()["locked"]:
                        break
                    await asyncio.sleep(0.05)
                assert st_manual_closed.json()["state"] == "idle"
                assert st_manual_closed.json()["locked"] is False
                assert st_manual_closed.json()["session"]["active"] is False
                assert st_manual_closed.json()["session"]["lastCloseReason"] == "user_closed"

                # 6. Repeated close is idempotent
                close_again1 = await client.post(f"/api/v1/websites/{wid}/profile/close", headers=headers)
                assert close_again1.status_code == 200
                assert close_again1.json()["closed"] is False
                assert close_again1.json()["alreadyClosed"] is True
                assert close_again1.json()["profile"]["state"] == "idle"

                # 7. Launch again and leave open across engine shutdown -> lifespan releases resources cleanly
                launch2 = await client.post(
                    f"/api/v1/websites/{wid}/profile/launch",
                    headers=headers,
                    json={"url": f"{site_url}/search", "headless": True},
                )
                assert launch2.status_code == 200
                assert launch2.json()["profile"]["locked"] is True

        # Engine #1 shut down cleanly; verify fresh Engine #2 sees unlocked idle profile on same data_dir
        port2 = find_free_port()
        cfg2 = EngineConfig(
            host="127.0.0.1",
            port=port2,
            data_dir=data_dir,
            runtime_mode="controlled_test",
            allowed_fetch_hosts=[f"127.0.0.1:{site_port}"],
        )
        app2 = create_app(cfg2)
        base2 = f"http://127.0.0.1:{port2}"
        async with _run_uvicorn_in_same_loop(app2, host="127.0.0.1", port=port2):
            async with httpx.AsyncClient(base_url=base2, timeout=15.0) as client2:
                sess2 = await client2.post("/api/v1/system/local-session", headers={"Origin": base2})
                headers2 = {"Origin": base2, "Authorization": f"Bearer {sess2.json()['token']}"}
                st_restart = await client2.get(f"/api/v1/websites/{wid}/profile", headers=headers2)
                assert st_restart.status_code == 200
                assert st_restart.json()["state"] == "idle"
                assert st_restart.json()["locked"] is False
                assert st_restart.json()["exists"] is True

                # Capture now succeeds on restarted engine
                cap_ok = await client2.post(
                    f"/api/v1/websites/{wid}/capture",
                    headers=headers2,
                    json={"stage": "search", "mode": "playwright", "pageUrl": f"{site_url}/search"},
                )
                assert cap_ok.status_code == 200


@pytest.mark.asyncio
async def test_roadmap3_login_state_reuse_across_restart_isolation_and_clear(tmp_path: Path) -> None:
    assert (WEB_DIST_DIR / "index.html").is_file(), "Build Vue frontend before browser E2E."
    data_dir = tmp_path / "auth-reuse-data"

    with run_controlled_auth_novel_site() as (auth_url, auth_port):
        port1 = find_free_port()
        cfg1 = EngineConfig(
            host="127.0.0.1",
            port=port1,
            data_dir=data_dir,
            web_dist_dir=WEB_DIST_DIR,
            runtime_mode="controlled_test",
            allowed_fetch_hosts=[f"127.0.0.1:{auth_port}"],
        )
        app1 = create_app(cfg1)
        base1 = f"http://127.0.0.1:{port1}"

        async with async_playwright() as pw:
            wb_browser = await pw.chromium.launch(channel="chrome", headless=True)
            try:
                async with _run_uvicorn_in_same_loop(app1, host="127.0.0.1", port=port1):
                    page = await wb_browser.new_page()
                    await page.goto(f"{base1}/#/workbench?view=all", wait_until="networkidle")
                    await page.wait_for_selector('[data-testid="capabilities-box"]')

                    # Create Project A & Project B
                    await page.fill('[data-testid="new-project-name-input"]', "需登录站点A")
                    await page.fill('[data-testid="new-project-baseurl-input"]', "https://auth-a.example.test")
                    await page.click('[data-testid="create-project-btn"]')
                    await page.wait_for_function(
                        "() => document.querySelector('[data-testid=\"active-project-header\"]')?.textContent?.includes('需登录站点A')"
                    )
                    await page.fill('[data-testid="new-project-name-input"]', "隔离站点B")
                    await page.fill('[data-testid="new-project-baseurl-input"]', "https://auth-b.example.test")
                    await page.click('[data-testid="create-project-btn"]')
                    await page.wait_for_function(
                        "() => document.querySelector('[data-testid=\"active-project-header\"]')?.textContent?.includes('隔离站点B')"
                    )

                    projects = app1.state.workbench_service.list_projects()
                    proj_a = [p for p in projects if p.name == "需登录站点A"][0]
                    proj_b = [p for p in projects if p.name == "隔离站点B"][0]
                    profile_a = f"site-{proj_a.websiteId}"
                    profile_b = f"site-{proj_b.websiteId}"

                    # Switch to Project A and launch visible dedicated browser to login page
                    await page.click(f'[data-testid="select-project-btn-{proj_a.projectId}"]')
                    await page.wait_for_function(
                        "() => document.querySelector('[data-testid=\"active-project-header\"]')?.textContent?.includes('需登录站点A')"
                    )
                    await page.fill('[data-testid="profile-launch-url-input"]', f"{auth_url}/login")
                    await page.click('[data-testid="profile-launch-btn"]')
                    await page.wait_for_function(
                        "() => document.querySelector('[data-testid=\"profile-status-badge\"]')?.textContent?.includes('running_interactive')"
                    )

                    # Simulate user logging in inside the launched visible browser window
                    rec_a = app1.state.interactive_browser._records[profile_a]
                    assert rec_a.session is not None and rec_a.session.owner == "interactive"
                    assert rec_a.headless is False
                    assert rec_a.page is not None
                    await rec_a.page.fill("#username", "reader_demo")
                    await rec_a.page.fill("#password", "secret_pass_2026")
                    await rec_a.page.click("#login-submit")
                    await rec_a.page.wait_for_selector("#login-ok")
                    ls_val = await rec_a.page.evaluate("() => localStorage.getItem('bss_member_ls')")
                    assert ls_val == "valid-member-ls"

                    # Close dedicated browser from Workbench UI
                    await page.click('[data-testid="profile-close-btn"]')
                    await page.wait_for_function(
                        "() => document.querySelector('[data-testid=\"profile-status-badge\"]')?.textContent?.includes('idle')"
                    )
                    await page.close()

                # Restart engine completely on same data_dir
                port2 = find_free_port()
                cfg2 = EngineConfig(
                    host="127.0.0.1",
                    port=port2,
                    data_dir=data_dir,
                    web_dist_dir=WEB_DIST_DIR,
                    runtime_mode="controlled_test",
                    allowed_fetch_hosts=[f"127.0.0.1:{auth_port}"],
                )
                app2 = create_app(cfg2)
                base2 = f"http://127.0.0.1:{port2}"

                async with _run_uvicorn_in_same_loop(app2, host="127.0.0.1", port=port2):
                    page2 = await wb_browser.new_page()
                    await page2.goto(f"{base2}/#/workbench?view=all&projectId={proj_a.projectId}", wait_until="networkidle")
                    await page2.wait_for_selector('[data-testid="browser-profile-panel"]')

                    # Site A dynamic capture reuses login state after engine restart
                    await page2.click('[data-testid="sample-tab-search"]')
                    await page2.select_option('[data-testid="sample-mode-select"]', "playwright")
                    await page2.fill('[data-testid="sample-url-input-search"]', f"{auth_url}/search")
                    await page2.click('[data-testid="capture-sample-btn"]')
                    await page2.wait_for_function(
                        "() => document.querySelector('[data-testid=\"bound-snapshot-card-search\"]')?.textContent?.includes('playwright')"
                    )
                    detail_a = app2.state.workbench_service.get_project_detail(proj_a.projectId)
                    snap_a = app2.state.workbench_service.get_snapshot(detail_a.stageSnapshots["search"].snapshotId)
                    assert "已登录：reader_demo" in snap_a.html
                    assert "《星海会员篇》" in snap_a.html

                    # Also verify opening interactive browser again on Site A stays logged in
                    await page2.fill('[data-testid="profile-launch-url-input"]', f"{auth_url}/search")
                    await page2.click('[data-testid="profile-launch-btn"]')
                    await page2.wait_for_function(
                        "() => document.querySelector('[data-testid=\"profile-status-badge\"]')?.textContent?.includes('running_interactive')"
                    )
                    rec_a2 = app2.state.interactive_browser._records[profile_a]
                    assert rec_a2.page is not None
                    await rec_a2.page.wait_for_selector("#member-status")
                    await page2.click('[data-testid="profile-close-btn"]')
                    await page2.wait_for_function(
                        "() => document.querySelector('[data-testid=\"profile-status-badge\"]')?.textContent?.includes('idle')"
                    )

                    # Site B uses separate isolated profile and sees login wall instead of Site A's cookie
                    await page2.click(f'[data-testid="select-project-btn-{proj_b.projectId}"]')
                    await page2.wait_for_function(
                        "() => document.querySelector('[data-testid=\"active-project-header\"]')?.textContent?.includes('隔离站点B')"
                    )
                    await page2.click('[data-testid="sample-tab-search"]')
                    await page2.select_option('[data-testid="sample-mode-select"]', "playwright")
                    await page2.fill('[data-testid="sample-url-input-search"]', f"{auth_url}/search")
                    await page2.click('[data-testid="capture-sample-btn"]')
                    await page2.wait_for_function(
                        "() => document.querySelector('[data-testid=\"bound-snapshot-card-search\"]')?.textContent?.includes('playwright')"
                    )
                    detail_b = app2.state.workbench_service.get_project_detail(proj_b.projectId)
                    snap_b = app2.state.workbench_service.get_snapshot(detail_b.stageSnapshots["search"].snapshotId)
                    assert "请先登录后查看搜索结果" in snap_b.html
                    assert "reader_demo" not in snap_b.html

                    # Verify credentials/cookies/storage live ONLY inside dedicated profile dir, NOT in SQLite DB
                    db_bytes = (data_dir / "db" / "studio.db").read_bytes()
                    for secret in (b"secret_pass_2026", b"valid-member-cookie", b"valid-member-ls"):
                        assert secret not in db_bytes

                    # Switch back to Site A and clear its Profile via UI confirmation
                    await page2.click(f'[data-testid="select-project-btn-{proj_a.projectId}"]')
                    await page2.wait_for_function(
                        "() => document.querySelector('[data-testid=\"active-project-header\"]')?.textContent?.includes('需登录站点A')"
                    )
                    await page2.click('[data-testid="profile-clear-open-btn"]')
                    await page2.wait_for_selector('[data-testid="profile-clear-confirm-box"]')
                    confirm_text = await page2.text_content('[data-testid="profile-clear-confirm-box"]')
                    assert confirm_text and profile_a in confirm_text
                    await page2.check('[data-testid="profile-clear-confirm-checkbox"]')
                    await page2.click('[data-testid="profile-clear-confirm-btn"]')
                    await page2.wait_for_function(
                        "() => document.querySelector('[data-testid=\"profile-status-badge\"]')?.textContent?.includes('uninitialized')"
                    )
                    assert not (data_dir / "profiles" / profile_a).exists()
                    assert (data_dir / "profiles" / profile_b).exists()

                    # Re-capturing Site A after clear loses login state
                    await page2.select_option('[data-testid="sample-mode-select"]', "playwright")
                    await page2.fill('[data-testid="sample-url-input-search"]', f"{auth_url}/search")
                    await page2.click('[data-testid="capture-sample-btn"]')
                    await page2.wait_for_function(
                        "() => document.querySelector('[data-testid=\"sample-capture-notice\"]')?.textContent?.includes('已保存')"
                    )
                    detail_a_after = app2.state.workbench_service.get_project_detail(proj_a.projectId)
                    snap_a_after = app2.state.workbench_service.get_snapshot(
                        detail_a_after.stageSnapshots["search"].snapshotId
                    )
                    assert "请先登录后查看搜索结果" in snap_a_after.html
                    assert "reader_demo" not in snap_a_after.html
                    await page2.close()
            finally:
                await wb_browser.close()


@pytest.mark.asyncio
async def test_roadmap3_capture_errors_classification_and_manual_recovery_e2e(tmp_path: Path) -> None:
    assert (WEB_DIST_DIR / "index.html").is_file(), "Build Vue frontend before browser E2E."
    novel_dir = FIXTURES_DIR / "novel_site"

    # 1. Verify structured error categories and step names at policy/fetcher level
    fake_ip_policy = TargetUrlPolicy.for_production(dns_resolver=lambda _h, _p: ["198.18.0.209"])
    with pytest.raises(EngineAppError) as exc_fake_ip:
        await fake_ip_policy.validate_url_async("https://blqiuge.example.test/book/212/")
    assert exc_fake_ip.value.status_code == 403
    assert exc_fake_ip.value.code == "DISALLOWED_TARGET_ADDRESS"
    assert exc_fake_ip.value.category == "suspected_proxy_fake_ip"
    assert exc_fake_ip.value.step == "dns_policy_check"
    assert exc_fake_ip.value.details == {
        "host": "blqiuge.example.test:443",
        "resolvedIp": "198.18.0.209",
        "cidr": "198.18.0.0/15",
        "suspectedFakeIp": True,
    }

    private_ip_policy = TargetUrlPolicy.for_production(dns_resolver=lambda _h, _p: ["10.0.0.15"])
    with pytest.raises(EngineAppError) as exc_private:
        await private_ip_policy.validate_url_async("https://intranet.example.test/")
    assert exc_private.value.category == "address_policy_rejected"
    assert exc_private.value.step == "dns_policy_check"

    with run_controlled_novel_site() as (site_url, site_port):
        test_policy = TargetUrlPolicy.for_controlled_test([f"127.0.0.1:{site_port}"])
        with pytest.raises(EngineAppError) as exc_timeout:
            await HttpFetcher(test_policy, timeout_seconds=0.3).fetch(f"{site_url}/slow")
        assert exc_timeout.value.status_code == 504
        assert exc_timeout.value.code == "FETCH_TIMEOUT"
        assert exc_timeout.value.category == "timeout"
        assert exc_timeout.value.step in ("http_request", "http_response")

    # 2. Full Workbench E2E: Fake-IP capture rejected -> recover via manual paste/upload -> heuristics -> 4-stage chain test passes
    port = find_free_port()
    cfg = EngineConfig(
        host="127.0.0.1",
        port=port,
        data_dir=tmp_path / "recovery-e2e",
        web_dist_dir=WEB_DIST_DIR,
        runtime_mode="production",
    )
    app = create_app(cfg)
    app.state.workbench_service._http_fetcher.policy = TargetUrlPolicy.for_production(
        dns_resolver=lambda host, _p: ["198.18.0.209"] if host == "fakeip.example.test" else ["10.0.0.8"]
    )
    same_origin = f"http://127.0.0.1:{port}"

    with run_uvicorn_server(app, host="127.0.0.1", port=port):
        async with async_playwright() as pw:
            browser = await pw.chromium.launch(channel="chrome", headless=True)
            try:
                page = await browser.new_page()
                await page.goto(f"{same_origin}/#/workbench?view=all", wait_until="networkidle")
                await page.wait_for_selector('[data-testid="capabilities-box"]')

                await page.fill('[data-testid="new-project-name-input"]', "FakeIP恢复测试")
                await page.fill('[data-testid="new-project-baseurl-input"]', "https://fakeip.example.test")
                await page.click('[data-testid="create-project-btn"]')
                await page.wait_for_selector('[data-testid="active-project-workspace"]')

                # Trigger HTTP capture on search -> rejected as suspected proxy Fake-IP
                await page.click('[data-testid="sample-tab-search"]')
                await page.select_option('[data-testid="sample-mode-select"]', "http")
                await page.fill('[data-testid="sample-url-input-search"]', "https://fakeip.example.test/search?q=%E6%98%9F%E6%B5%B7")
                await page.click('[data-testid="capture-sample-btn"]')
                await page.wait_for_selector('[data-testid="sample-capture-error-card"]')

                cat_txt = await page.text_content('[data-testid="capture-error-category"]')
                step_txt = await page.text_content('[data-testid="capture-error-step"]')
                err_txt = await page.text_content('[data-testid="sample-capture-error"]')
                hint_txt = await page.text_content('[data-testid="capture-error-hint"]')
                assert cat_txt and "198.18.0.0/15" in cat_txt
                assert step_txt and "dns_policy_check" in step_txt
                assert err_txt and "DISALLOWED_TARGET_ADDRESS" in err_txt
                assert hint_txt and "人工粘贴" in hint_txt

                # Recover via inline "改用人工粘贴 HTML" button -> preserves URL and saves search snapshot
                await page.click('[data-testid="recover-manual-paste-btn"]')
                assert await page.input_value('[data-testid="sample-mode-select"]') == "manual"
                assert "fakeip.example.test/search" in await page.input_value('[data-testid="sample-url-input-search"]')
                await page.fill(
                    '[data-testid="sample-html-textarea"]',
                    (novel_dir / "search.html").read_text(encoding="utf-8"),
                )
                await page.click('[data-testid="capture-sample-btn"]')
                await page.wait_for_function(
                    "() => document.querySelector('[data-testid=\"bound-snapshot-card-search\"]')?.textContent?.includes('manual')"
                )

                # On detail tab: trigger address policy rejection -> recover via inline HTML file upload
                await page.click('[data-testid="sample-tab-detail"]')
                await page.select_option('[data-testid="sample-mode-select"]', "http")
                await page.fill('[data-testid="sample-url-input-detail"]', "https://intranet.example.test/book/1001.html")
                await page.click('[data-testid="capture-sample-btn"]')
                await page.wait_for_selector('[data-testid="sample-capture-error-card"]')
                cat_txt2 = await page.text_content('[data-testid="capture-error-category"]')
                assert cat_txt2 and "地址策略拒绝" in cat_txt2

                await page.fill('[data-testid="sample-url-input-detail"]', "https://fakeip.example.test/book/1001.html")
                await page.set_input_files('[data-testid="recover-file-upload-input"]', str(novel_dir / "detail.html"))
                await page.wait_for_function(
                    "() => document.querySelector('[data-testid=\"sample-html-textarea\"]')?.value?.includes('星海漫游指南')"
                )
                await page.click('[data-testid="capture-sample-btn"]')
                await page.wait_for_function(
                    "() => document.querySelector('[data-testid=\"bound-snapshot-card-detail\"]')?.textContent?.includes('manual')"
                )

                # Import toc & content manually
                for st, url, fname in (
                    ("toc", "https://fakeip.example.test/book/1001/toc.html", "toc.html"),
                    ("content", "https://fakeip.example.test/book/1001/ch-1.html", "chapter1.html"),
                ):
                    await page.click(f'[data-testid="sample-tab-{st}"]')
                    await page.fill(f'[data-testid="sample-url-input-{st}"]', url)
                    await page.fill(
                        '[data-testid="sample-html-textarea"]',
                        (novel_dir / fname).read_text(encoding="utf-8"),
                    )
                    await page.click('[data-testid="capture-sample-btn"]')
                    await page.wait_for_function(
                        f"() => document.querySelector('[data-testid=\"bound-snapshot-card-{st}\"]')?.textContent?.includes('SHA-256')"
                    )

                # Run heuristic analysis, apply candidate, and pass 4-stage chain test
                await page.click('[data-testid="run-heuristic-btn"]')
                await page.wait_for_selector('[data-testid="candidate-diff-box"]')
                await page.locator('[data-testid^="apply-candidate-btn-"]').first.click()
                await page.wait_for_function(
                    "() => document.querySelector('[data-testid=\"candidate-panel-notice\"]')?.textContent?.includes('已应用')"
                )
                await page.fill('[data-testid="chain-keyword-input"]', "星海")
                await page.click('[data-testid="run-chain-test-btn"]')
                await page.wait_for_selector('[data-testid="latest-test-run-box"]')
                run_ok = await page.text_content('[data-testid="latest-test-run-ok"]')
                assert run_ok and "四段通过" in run_ok
                await page.close()
            finally:
                await browser.close()


@pytest.mark.asyncio
async def test_roadmap3_network_data_boundaries_and_profile_auth_isolation(tmp_path: Path) -> None:
    # Start an unlisted local HTTP probe server to count whether any disallowed requests actually reach the wire
    unlisted_requests: list[str] = []

    class UnlistedHandler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args) -> None:
            return

        def do_GET(self) -> None:
            unlisted_requests.append(self.path)
            body = b"<html><body>unlisted-probe</body></html>"
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    unlisted_port = find_free_port()
    unlisted_httpd = ThreadingHTTPServer(("127.0.0.1", unlisted_port), UnlistedHandler)
    unlisted_thread = threading.Thread(target=unlisted_httpd.serve_forever, daemon=True)
    unlisted_thread.start()
    wait_for_port("127.0.0.1", unlisted_port)

    try:
        # 1. Production HTTP: public IP validation + pinned TCP IP + redirect block before connect_tcp
        connected_targets: list[tuple[str, int]] = []

        class _MockStream(httpcore.AsyncNetworkStream):
            def __init__(self, body: bytes) -> None:
                self._chunks = [body]

            async def read(self, max_bytes: int, timeout: float | None = None) -> bytes:
                return self._chunks.pop(0) if self._chunks else b""

            async def write(self, buffer: bytes, timeout: float | None = None) -> None:
                return None

            async def aclose(self) -> None:
                return None

            async def start_tls(self, ssl_context, server_hostname=None, timeout=None):
                return self

            def get_extra_info(self, info: str):
                return None

        class _MockBackend(httpcore.AsyncNetworkBackend):
            def __init__(self, payload: bytes) -> None:
                self._payload = payload

            async def connect_tcp(self, host: str, port: int, timeout=None, local_address=None, socket_options=None):
                connected_targets.append((host, port))
                return _MockStream(self._payload)

            async def connect_unix_socket(self, path: str, timeout=None, socket_options=None):
                raise AssertionError("unix socket forbidden")

            async def sleep(self, seconds: float) -> None:
                return None

        prod_policy = TargetUrlPolicy.for_production(dns_resolver=lambda _h, _p: ["93.184.216.34"])
        redir_to_unlisted = (
            f"HTTP/1.1 302 Found\r\nLocation: http://127.0.0.1:{unlisted_port}/secret\r\n"
            "Content-Length: 0\r\nConnection: close\r\n\r\n"
        ).encode("ascii")
        http_fetcher = HttpFetcher(prod_policy, network_backend=_MockBackend(redir_to_unlisted))
        with pytest.raises(EngineAppError) as exc_redir:
            await http_fetcher.fetch("http://public.example.test/start")
        assert exc_redir.value.status_code == 403
        assert exc_redir.value.code == "DISALLOWED_TARGET_ADDRESS"
        assert exc_redir.value.step == "redirect_policy_check"
        assert connected_targets == [("93.184.216.34", 80)]
        assert unlisted_requests == []

        # 2. Controlled-test Playwright dynamic fetch: main doc, subresources, allowed redirect, disallowed redirect
        with run_controlled_auth_novel_site(
            disallowed_redirect_target=f"http://127.0.0.1:{unlisted_port}/redirect-target",
            disallowed_subresource_url=f"http://127.0.0.1:{unlisted_port}/subresource-leak.png",
        ) as (auth_url, auth_port):
            ctrl_policy = TargetUrlPolicy.for_controlled_test([f"127.0.0.1:{auth_port}"])
            prof_mgr = DedicatedProfileManager(tmp_path / "dyn-boundary-prof", browser_channel="chrome")
            dyn_fetcher = DynamicBrowserFetcher(ctrl_policy, prof_mgr, timeout_seconds=4.0)

            # Main document not in allowlist -> rejected upfront, 0 wire requests
            with pytest.raises(EngineAppError) as exc_main:
                await dyn_fetcher.fetch(f"http://127.0.0.1:{unlisted_port}/main", profile_id="dyn-main-block")
            assert exc_main.value.status_code == 403
            assert exc_main.value.code == "DYNAMIC_FETCH_TEST_ALLOWLIST_REQUIRED"
            assert unlisted_requests == []

            # Disallowed subresource -> blocked by context.route, 0 wire requests, sanitized URL in diagnostics
            sub_res = await dyn_fetcher.fetch(
                f"{auth_url}/subresource-check",
                profile_id="dyn-sub-block",
                wait_selector="#ready-flag",
            )
            assert any(f"http://127.0.0.1:{unlisted_port}" == u for u in sub_res.blocked_subresources)
            assert not any("subresource-leak.png" in u for u in sub_res.blocked_subresources)
            assert unlisted_requests == []

            # Same-host allowed 302 redirect succeeds and records observed_redirects
            redir_ok = await dyn_fetcher.fetch(f"{auth_url}/redirect-allowed", profile_id="dyn-redir-ok")
            assert redir_ok.final_url == f"{auth_url}/book/2001.html"
            assert len(redir_ok.observed_redirects) == 1
            assert redir_ok.observed_redirects[0]["status"] == 302

            # Disallowed 302 redirect -> post-navigation check rejects saving disallowed DOM
            with pytest.raises(EngineAppError) as exc_dyn_redir:
                await dyn_fetcher.fetch(f"{auth_url}/redirect-disallowed", profile_id="dyn-redir-block")
            assert exc_dyn_redir.value.status_code == 403
            assert exc_dyn_redir.value.code == "DYNAMIC_REDIRECT_TARGET_DISALLOWED"
            assert exc_dyn_redir.value.step == "redirect_post_check"

        # 3. Profile API auth, Origin checks, production rejection, cross-site clear block, and path isolation
        prod_port = find_free_port()
        prod_data = tmp_path / "prod-profile-sec"
        prod_app = create_app(
            EngineConfig(
                host="127.0.0.1",
                port=prod_port,
                data_dir=prod_data,
                web_dist_dir=WEB_DIST_DIR,
                runtime_mode="production",
                allowed_cross_origins=["https://pages.example.test"],
            )
        )
        prod_origin = f"http://127.0.0.1:{prod_port}"

        with run_uvicorn_server(prod_app, host="127.0.0.1", port=prod_port):
            async with httpx.AsyncClient(base_url=prod_origin, timeout=15.0) as client:
                # Unauthenticated rejected (401)
                assert (await client.get("/api/v1/websites/fake-id/profile")).status_code == 401

                sess = await client.post("/api/v1/system/local-session", headers={"Origin": prod_origin})
                token = sess.json()["token"]
                headers = {"Origin": prod_origin, "Authorization": f"Bearer {token}"}

                # Capabilities accurately report production policy & controlled-test-only flags
                caps = await client.get("/api/v1/system/capabilities", headers={"Authorization": f"Bearer {token}"})
                assert caps.status_code == 200
                caps_json = caps.json()
                assert "dynamic-fetch-controlled-test-only" in caps_json["features"]
                assert "interactive-browser-controlled-test-only" in caps_json["features"]
                assert caps_json["acquisitionPolicy"]["runtimeMode"] == "production"
                assert caps_json["acquisitionPolicy"]["dynamicFetchEnabled"] is False
                assert caps_json["acquisitionPolicy"]["interactiveBrowserEnabled"] is False

                p1 = await client.post(
                    "/api/v1/projects",
                    headers=headers,
                    json={"name": "Site One", "baseUrl": "https://site-one.example.test"},
                )
                p2 = await client.post(
                    "/api/v1/projects",
                    headers=headers,
                    json={"name": "Site Two", "baseUrl": "https://site-two.example.test"},
                )
                wid1 = p1.json()["project"]["websiteId"]
                wid2 = p2.json()["project"]["websiteId"]
                prof2 = f"site-{wid2}"

                # Seed sentinel file in site2 profile dir to verify cross-site clear cannot touch it
                prof2_dir = prod_data / "profiles" / prof2
                prof2_dir.mkdir(parents=True, exist_ok=True)
                sentinel_file = prof2_dir / "keep.txt"
                sentinel_file.write_text("site2-intact", encoding="utf-8")

                # Production mode rejects interactive browser launch
                prod_launch = await client.post(
                    f"/api/v1/websites/{wid1}/profile/launch",
                    headers=headers,
                    json={"url": "https://site-one.example.test/login", "headless": True},
                )
                assert prod_launch.status_code == 403
                assert prod_launch.json()["error"]["code"] == "DYNAMIC_FETCH_TEST_ALLOWLIST_REQUIRED"

                # Missing Origin or disallowed Origin rejected (403)
                no_origin = await client.post(
                    f"/api/v1/websites/{wid1}/profile/close",
                    headers={"Authorization": f"Bearer {token}"},
                )
                assert no_origin.status_code == 403
                assert no_origin.json()["error"]["code"] == "ORIGIN_REQUIRED"

                bad_origin = await client.post(
                    f"/api/v1/websites/{wid1}/profile/close",
                    headers={"Origin": "https://evil.example.test", "Authorization": f"Bearer {token}"},
                )
                assert bad_origin.status_code == 403
                assert bad_origin.json()["error"]["code"] == "ORIGIN_NOT_ALLOWED"

                # Unconfirmed clear rejected (422)
                unconfirmed = await client.post(
                    f"/api/v1/websites/{wid1}/profile/clear",
                    headers=headers,
                    json={"confirmProfileId": f"site-{wid1}", "confirmClear": False},
                )
                assert unconfirmed.status_code == 422
                assert unconfirmed.json()["error"]["code"] == "PROFILE_CLEAR_CONFIRMATION_REQUIRED"

                # Cross-site clear rejected (403) & site2 sentinel untouched
                cross_clear = await client.post(
                    f"/api/v1/websites/{wid1}/profile/clear",
                    headers=headers,
                    json={"confirmProfileId": prof2, "confirmWebsiteId": wid1, "confirmClear": True},
                )
                assert cross_clear.status_code == 403
                assert cross_clear.json()["error"]["code"] == "PROFILE_SITE_MISMATCH"
                assert sentinel_file.read_text(encoding="utf-8") == "site2-intact"

                cross_wid_clear = await client.post(
                    f"/api/v1/websites/{wid1}/profile/clear",
                    headers=headers,
                    json={"confirmProfileId": f"site-{wid1}", "confirmWebsiteId": wid2, "confirmClear": True},
                )
                assert cross_wid_clear.status_code == 403
                assert cross_wid_clear.json()["error"]["code"] == "PROFILE_SITE_MISMATCH"

                # Path traversal rejected (422) & db untouched
                traversal_clear = await client.post(
                    f"/api/v1/websites/{wid1}/profile/clear",
                    headers=headers,
                    json={"confirmProfileId": "../db", "confirmClear": True},
                )
                assert traversal_clear.status_code == 422
                assert traversal_clear.json()["error"]["code"] == "INVALID_PROFILE_ID"
                assert (prod_data / "db" / "studio.db").is_file()

            # Verify Workbench renders honest acquisition policy summary in production mode
            async with async_playwright() as pw:
                browser = await pw.chromium.launch(channel="chrome", headless=True)
                try:
                    page = await browser.new_page()
                    await page.goto(f"{prod_origin}/#/workbench?view=all", wait_until="networkidle")
                    await page.wait_for_selector('[data-testid="acquisition-policy-summary"]')
                    policy_txt = await page.text_content('[data-testid="acquisition-policy-summary"]')
                    assert policy_txt and "production" in policy_txt and "生产已关闭" in policy_txt
                    await page.close()
                finally:
                    await browser.close()
    finally:
        unlisted_httpd.shutdown()
        unlisted_httpd.server_close()


def _create_dir_link(link_path: Path, target_path: Path) -> None:
    if os.name == "nt":
        subprocess.run(
            ["cmd", "/c", "mklink", "/J", str(link_path), str(target_path)],
            check=True,
            capture_output=True,
            text=True,
        )
    else:
        os.symlink(target_path, link_path, target_is_directory=True)


def _remove_dir_link(link_path: Path) -> None:
    if os.name == "nt":
        os.rmdir(link_path)
    else:
        link_path.unlink()


@pytest.mark.asyncio
async def test_roadmap3_fix1_profile_symlink_junction_isolation_and_stable_lock(tmp_path: Path) -> None:
    data_dir = tmp_path / "profile-isolation-data"
    outside_dir = tmp_path / "outside-secret"
    outside_dir.mkdir(parents=True, exist_ok=True)
    outside_sentinel = outside_dir / "outside_sentinel.txt"
    outside_sentinel.write_text("outside-must-survive", encoding="utf-8")

    port = find_free_port()
    app = create_app(
        EngineConfig(
            host="127.0.0.1",
            port=port,
            data_dir=data_dir,
            runtime_mode="controlled_test",
            allowed_fetch_hosts=["127.0.0.1:18499"],
        )
    )
    base = f"http://127.0.0.1:{port}"

    with run_uvicorn_server(app, host="127.0.0.1", port=port):
        async with httpx.AsyncClient(base_url=base, timeout=15.0) as client:
            sess = await client.post("/api/v1/system/local-session", headers={"Origin": base})
            headers = {"Origin": base, "Authorization": f"Bearer {sess.json()['token']}"}

            pa = await client.post(
                "/api/v1/projects",
                headers=headers,
                json={"name": "Site A", "baseUrl": "https://site-a.example.test"},
            )
            pb = await client.post(
                "/api/v1/projects",
                headers=headers,
                json={"name": "Site B", "baseUrl": "https://site-b.example.test"},
            )
            wid_a = pa.json()["project"]["websiteId"]
            wid_b = pb.json()["project"]["websiteId"]
            prof_a = f"site-{wid_a}"
            prof_b = f"site-{wid_b}"

            profiles_root = data_dir / "profiles"
            prof_a_dir = profiles_root / prof_a
            prof_b_dir = profiles_root / prof_b
            prof_b_dir.mkdir(parents=True, exist_ok=True)
            sentinel_b = prof_b_dir / "sentinel.txt"
            sentinel_b.write_text("site-b-must-survive", encoding="utf-8")

            mgr: DedicatedProfileManager = app.state.profile_manager
            dyn_fetcher = DynamicBrowserFetcher(
                TargetUrlPolicy.for_controlled_test(["127.0.0.1:18499"]),
                mgr,
                timeout_seconds=3.0,
            )

            # 1. Site A top-level directory junction/symlink pointing to Site B -> all operations reject with 403
            _create_dir_link(prof_a_dir, prof_b_dir)
            try:
                st_resp = await client.get(f"/api/v1/websites/{wid_a}/profile", headers=headers)
                assert st_resp.status_code == 403
                assert st_resp.json()["error"]["code"] == "INVALID_PROFILE_PATH"

                launch_resp = await client.post(
                    f"/api/v1/websites/{wid_a}/profile/launch",
                    headers=headers,
                    json={"url": "http://127.0.0.1:18499/", "headless": True},
                )
                assert launch_resp.status_code == 403
                assert launch_resp.json()["error"]["code"] == "INVALID_PROFILE_PATH"

                with pytest.raises(EngineAppError) as exc_open:
                    await mgr.open_session(prof_a, headless=True)
                assert exc_open.value.code == "INVALID_PROFILE_PATH"

                with pytest.raises(EngineAppError) as exc_dyn:
                    await dyn_fetcher.fetch("http://127.0.0.1:18499/", profile_id=prof_a)
                assert exc_dyn.value.code == "INVALID_PROFILE_PATH"

                with pytest.raises(EngineAppError) as exc_clear_direct:
                    mgr.clear_profile(prof_a)
                assert exc_clear_direct.value.code == "INVALID_PROFILE_PATH"

                clear_resp = await client.post(
                    f"/api/v1/websites/{wid_a}/profile/clear",
                    headers=headers,
                    json={"confirmProfileId": prof_a, "confirmWebsiteId": wid_a, "confirmClear": True},
                )
                assert clear_resp.status_code == 403
                assert clear_resp.json()["error"]["code"] == "INVALID_PROFILE_PATH"
                assert sentinel_b.read_text(encoding="utf-8") == "site-b-must-survive"
            finally:
                _remove_dir_link(prof_a_dir)

            # 2. Site A top-level junction/symlink pointing outside profiles_root -> rejected, outside intact
            _create_dir_link(prof_a_dir, outside_dir)
            try:
                assert (await client.get(f"/api/v1/websites/{wid_a}/profile", headers=headers)).status_code == 403
                clear_out = await client.post(
                    f"/api/v1/websites/{wid_a}/profile/clear",
                    headers=headers,
                    json={"confirmProfileId": prof_a, "confirmWebsiteId": wid_a, "confirmClear": True},
                )
                assert clear_out.status_code == 403
                assert clear_out.json()["error"]["code"] == "INVALID_PROFILE_PATH"
                assert outside_sentinel.read_text(encoding="utf-8") == "outside-must-survive"
            finally:
                _remove_dir_link(prof_a_dir)

            # 3. Genuine Site A containing a nested junction/symlink to Site B -> clear rejects, Site B intact
            prof_a_dir.mkdir(parents=True, exist_ok=True)
            nested_link = prof_a_dir / "nested-to-b"
            _create_dir_link(nested_link, prof_b_dir)
            try:
                clear_nested = await client.post(
                    f"/api/v1/websites/{wid_a}/profile/clear",
                    headers=headers,
                    json={"confirmProfileId": prof_a, "confirmWebsiteId": wid_a, "confirmClear": True},
                )
                assert clear_nested.status_code == 403
                assert clear_nested.json()["error"]["code"] == "INVALID_PROFILE_PATH"
                assert sentinel_b.read_text(encoding="utf-8") == "site-b-must-survive"
            finally:
                _remove_dir_link(nested_link)

            # 4. Stable lock file across processes & clean vs locked clear behavior
            (prof_a_dir / "cookies.sqlite").write_text("site-a-cookie", encoding="utf-8")
            other_proc_mgr = DedicatedProfileManager(data_dir, browser_channel="chrome")
            ext_fd = other_proc_mgr._acquire_lock(prof_a, owner="dynamic_fetch")
            lock_path = mgr.lock_file_path(prof_a)
            lock_stat_before = os.stat(lock_path)
            try:
                locked_clear = await client.post(
                    f"/api/v1/websites/{wid_a}/profile/clear",
                    headers=headers,
                    json={"confirmProfileId": prof_a, "confirmWebsiteId": wid_a, "confirmClear": True},
                )
                assert locked_clear.status_code == 409
                assert locked_clear.json()["error"]["code"] == "PROFILE_LOCKED"
                assert (prof_a_dir / "cookies.sqlite").exists()
            finally:
                other_proc_mgr._release_lock(prof_a, ext_fd)

            ok_clear = await client.post(
                f"/api/v1/websites/{wid_a}/profile/clear",
                headers=headers,
                json={"confirmProfileId": prof_a, "confirmWebsiteId": wid_a, "confirmClear": True},
            )
            assert ok_clear.status_code == 200
            assert ok_clear.json()["cleared"] is True
            assert ok_clear.json()["existed"] is True
            assert not prof_a_dir.exists()
            assert sentinel_b.read_text(encoding="utf-8") == "site-b-must-survive"
            # Stable lock file persists with identical file identity across cleanups
            assert lock_path.exists()
            lock_stat_after = os.stat(lock_path)
            assert (lock_stat_before.st_dev, lock_stat_before.st_ino) == (
                lock_stat_after.st_dev,
                lock_stat_after.st_ino,
            )


@pytest.mark.asyncio
async def test_roadmap3_fix2_dynamic_fetch_document_ownership_and_no_side_effects(tmp_path: Path) -> None:
    # Unlisted server renders a tempting #late-ready element to ensure wait_selector cannot accept foreign HTML
    class ProbeHandler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args) -> None:
            return

        def do_GET(self) -> None:
            body = b'<!doctype html><html><body><div id="late-ready">unlisted-probe-secret</div></body></html>'
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    probe_port = find_free_port()
    probe_httpd = ThreadingHTTPServer(("127.0.0.1", probe_port), ProbeHandler)
    probe_thread = threading.Thread(target=probe_httpd.serve_forever, daemon=True)
    probe_thread.start()
    wait_for_port("127.0.0.1", probe_port)

    try:
        with run_controlled_auth_novel_site(
            disallowed_redirect_target=f"http://127.0.0.1:{probe_port}/late"
        ) as (auth_url, auth_port):
            ctrl_policy = TargetUrlPolicy.for_controlled_test([f"127.0.0.1:{auth_port}"])
            prof_mgr = DedicatedProfileManager(tmp_path / "doc-owner-prof", browser_channel="chrome")
            dyn_fetcher = DynamicBrowserFetcher(ctrl_policy, prof_mgr, timeout_seconds=4.0)

            # 1a. Allowed redirect succeeds
            ok_redir = await dyn_fetcher.fetch(f"{auth_url}/redirect-allowed", profile_id="doc-ok-redir")
            assert ok_redir.final_url == f"{auth_url}/book/2001.html"
            assert "《星海会员篇》" in ok_redir.html

            # 1b. Initial 3xx disallowed target fails
            with pytest.raises(EngineAppError) as exc_init:
                await dyn_fetcher.fetch(f"{auth_url}/redirect-disallowed", profile_id="doc-init-3xx")
            assert exc_init.value.status_code == 403
            assert exc_init.value.code == "DYNAMIC_REDIRECT_TARGET_DISALLOWED"

            # 1c. Switch to disallowed URL during wait_selector fails and never returns probe HTML
            with pytest.raises(EngineAppError) as exc_wait_switch:
                await dyn_fetcher.fetch(
                    f"{auth_url}/switch-during-wait",
                    profile_id="doc-wait-switch",
                    wait_selector="#late-ready",
                )
            assert exc_wait_switch.value.status_code == 403
            assert exc_wait_switch.value.code == "DYNAMIC_REDIRECT_TARGET_DISALLOWED"

            # 1d. Address change mid-read: allowed transition -> 409 DYNAMIC_DOCUMENT_CHANGED; disallowed -> 403
            orig_read = dyn_fetcher._read_document_snapshot

            async def _read_with_allowed_nav(page):
                await page.goto(f"{auth_url}/book/2001/toc.html", wait_until="domcontentloaded")
                return await orig_read(page)

            dyn_fetcher._read_document_snapshot = _read_with_allowed_nav  # type: ignore[method-assign]
            try:
                with pytest.raises(EngineAppError) as exc_mid_allowed:
                    await dyn_fetcher.fetch(f"{auth_url}/book/2001.html", profile_id="doc-mid-allowed")
                assert exc_mid_allowed.value.status_code == 409
                assert exc_mid_allowed.value.code == "DYNAMIC_DOCUMENT_CHANGED"
            finally:
                dyn_fetcher._read_document_snapshot = orig_read  # type: ignore[method-assign]

            async def _read_with_disallowed_nav(page):
                await page.goto(f"{auth_url}/redirect-disallowed", wait_until="domcontentloaded")
                return await orig_read(page)

            dyn_fetcher._read_document_snapshot = _read_with_disallowed_nav  # type: ignore[method-assign]
            try:
                with pytest.raises(EngineAppError) as exc_mid_disallowed:
                    await dyn_fetcher.fetch(f"{auth_url}/book/2001.html", profile_id="doc-mid-disallowed")
                assert exc_mid_disallowed.value.status_code == 403
                assert exc_mid_disallowed.value.code == "DYNAMIC_REDIRECT_TARGET_DISALLOWED"
            finally:
                dyn_fetcher._read_document_snapshot = orig_read  # type: ignore[method-assign]

            # 2. Verify sync capture & async capture job leave zero snapshot/DB side effects on failures
            data_dir = tmp_path / "doc-owner-engine"
            port = find_free_port()
            app = create_app(
                EngineConfig(
                    host="127.0.0.1",
                    port=port,
                    data_dir=data_dir,
                    runtime_mode="controlled_test",
                    allowed_fetch_hosts=[f"127.0.0.1:{auth_port}"],
                    default_fetch_timeout_seconds=4.0,
                )
            )
            base = f"http://127.0.0.1:{port}"
            with run_uvicorn_server(app, host="127.0.0.1", port=port):
                async with httpx.AsyncClient(base_url=base, timeout=15.0) as client:
                    sess = await client.post("/api/v1/system/local-session", headers={"Origin": base})
                    headers = {"Origin": base, "Authorization": f"Bearer {sess.json()['token']}"}
                    proj = await client.post(
                        "/api/v1/projects",
                        headers=headers,
                        json={"name": "Doc Ownership", "baseUrl": "https://doc-owner.example.test"},
                    )
                    pid = proj.json()["project"]["projectId"]
                    wid = proj.json()["project"]["websiteId"]

                    # Seed an existing manual search snapshot binding to verify it stays untouched
                    seed = await client.post(
                        f"/api/v1/websites/{wid}/capture",
                        headers=headers,
                        json={
                            "stage": "search",
                            "mode": "manual",
                            "pageUrl": "https://doc-owner.example.test/search",
                            "html": "<html><body><div class='book-card'>seed</div></body></html>",
                        },
                    )
                    assert seed.status_code == 200
                    seed_snap_id = seed.json()["snapshot"]["snapshotId"]
                    seed_rev = seed.json()["projectRevision"]

                    def _snapshot_file_count() -> int:
                        return len(list((data_dir / "snapshots").rglob("*.html")))

                    def _snapshot_row_count() -> int:
                        with sqlite3.connect(data_dir / "db" / "studio.db") as conn:
                            return int(conn.execute("SELECT COUNT(*) FROM page_snapshots").fetchone()[0])

                    assert _snapshot_file_count() == 1
                    assert _snapshot_row_count() == 1

                    # Sync capture failing during wait_selector switch
                    sync_fail = await client.post(
                        f"/api/v1/websites/{wid}/capture",
                        headers=headers,
                        json={
                            "stage": "search",
                            "mode": "playwright",
                            "pageUrl": f"{auth_url}/switch-during-wait",
                            "waitSelector": "#late-ready",
                        },
                    )
                    assert sync_fail.status_code == 403
                    assert sync_fail.json()["error"]["code"] == "DYNAMIC_REDIRECT_TARGET_DISALLOWED"
                    assert _snapshot_file_count() == 1
                    assert _snapshot_row_count() == 1

                    # Async capture job failing during wait_selector switch
                    job_fail = await client.post(
                        f"/api/v1/websites/{wid}/capture/jobs",
                        headers=headers,
                        json={
                            "stage": "search",
                            "mode": "playwright",
                            "pageUrl": f"{auth_url}/switch-during-wait",
                            "waitSelector": "#late-ready",
                        },
                    )
                    assert job_fail.status_code == 202
                    jid1 = job_fail.json()["jobId"]
                    for _ in range(50):
                        jr1 = await client.get(f"/api/v1/jobs/{jid1}", headers=headers)
                        if jr1.json()["status"] in ("SUCCEEDED", "FAILED", "CANCELLED"):
                            break
                        await asyncio.sleep(0.1)
                    assert jr1.json()["status"] == "FAILED"
                    assert jr1.json()["errorCode"] == "DYNAMIC_REDIRECT_TARGET_DISALLOWED"
                    assert _snapshot_file_count() == 1
                    assert _snapshot_row_count() == 1

                    # Mid-read navigation failure in engine DynamicBrowserFetcher (sync + async job)
                    svc_dyn = app.state.workbench_service._dynamic_fetcher
                    svc_orig_read = svc_dyn._read_document_snapshot

                    async def _svc_mid_read(page):
                        await page.goto(f"{auth_url}/book/2001/toc.html", wait_until="domcontentloaded")
                        return await svc_orig_read(page)

                    svc_dyn._read_document_snapshot = _svc_mid_read  # type: ignore[method-assign]
                    try:
                        sync_mid = await client.post(
                            f"/api/v1/websites/{wid}/capture",
                            headers=headers,
                            json={
                                "stage": "search",
                                "mode": "playwright",
                                "pageUrl": f"{auth_url}/book/2001.html",
                            },
                        )
                        assert sync_mid.status_code == 409
                        assert sync_mid.json()["error"]["code"] == "DYNAMIC_DOCUMENT_CHANGED"

                        job_mid = await client.post(
                            f"/api/v1/websites/{wid}/capture/jobs",
                            headers=headers,
                            json={
                                "stage": "search",
                                "mode": "playwright",
                                "pageUrl": f"{auth_url}/book/2001.html",
                            },
                        )
                        assert job_mid.status_code == 202
                        jid2 = job_mid.json()["jobId"]
                        for _ in range(50):
                            jr2 = await client.get(f"/api/v1/jobs/{jid2}", headers=headers)
                            if jr2.json()["status"] in ("SUCCEEDED", "FAILED", "CANCELLED"):
                                break
                            await asyncio.sleep(0.1)
                        assert jr2.json()["status"] == "FAILED"
                        assert jr2.json()["errorCode"] == "DYNAMIC_DOCUMENT_CHANGED"
                    finally:
                        svc_dyn._read_document_snapshot = svc_orig_read  # type: ignore[method-assign]

                    detail_after = await client.get(f"/api/v1/projects/{pid}", headers=headers)
                    assert detail_after.json()["project"]["revision"] == seed_rev
                    assert detail_after.json()["stageSnapshots"]["search"]["snapshotId"] == seed_snap_id
                    assert _snapshot_file_count() == 1
                    assert _snapshot_row_count() == 1
    finally:
        probe_httpd.shutdown()
        probe_httpd.server_close()


@pytest.mark.asyncio
async def test_roadmap3_fix3_diagnostic_url_sanitization_across_profile_errors_jobs_and_db(tmp_path: Path) -> None:
    tickets = (
        "SYNTHETIC_USERINFO_PASS_999",
        "SYNTHETIC_PATH_TICKET_777",
        "SYNTHETIC_QUERY_TICKET_888",
        "SYNTHETIC_FRAG_TICKET_666",
        "SYNTHETIC_REDIR_TICKET_555",
        "SYNTHETIC_SUBRES_TICKET_444",
    )

    def _assert_no_tickets(payload: object, label: str) -> None:
        raw = payload if isinstance(payload, str) else json.dumps(payload, ensure_ascii=False)
        for ticket in tickets:
            assert ticket not in raw, f"Ticket '{ticket}' leaked in {label}: {raw}"

    class _TargetProbeHandler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args) -> None:
            return

        def do_GET(self) -> None:
            body = b"<html><body>probe</body></html>"
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    unlisted_port = find_free_port()
    unlisted_httpd = ThreadingHTTPServer(("127.0.0.1", unlisted_port), _TargetProbeHandler)
    unlisted_thread = threading.Thread(target=unlisted_httpd.serve_forever, daemon=True)
    unlisted_thread.start()
    wait_for_port("127.0.0.1", unlisted_port)
    try:
        with run_controlled_auth_novel_site(
            disallowed_redirect_target=f"http://127.0.0.1:{unlisted_port}/leak/SYNTHETIC_REDIR_TICKET_555?tok=SYNTHETIC_QUERY_TICKET_888#SYNTHETIC_FRAG_TICKET_666",
            disallowed_subresource_url=f"http://127.0.0.1:{unlisted_port}/subres/SYNTHETIC_SUBRES_TICKET_444.png?auth=SYNTHETIC_QUERY_TICKET_888",
        ) as (auth_url, auth_port):
            data_dir = tmp_path / "sanitize-data"
            port = find_free_port()
            app = create_app(
                EngineConfig(
                    host="127.0.0.1",
                    port=port,
                    data_dir=data_dir,
                    runtime_mode="controlled_test",
                    allowed_fetch_hosts=[f"127.0.0.1:{auth_port}"],
                    default_fetch_timeout_seconds=0.8,
                )
            )
            base = f"http://127.0.0.1:{port}"
            ticket_url = (
                f"{auth_url}/sso/ticket/SYNTHETIC_PATH_TICKET_777/callback"
                "?auth_ticket=SYNTHETIC_QUERY_TICKET_888#session_token=SYNTHETIC_FRAG_TICKET_666"
            )
            ticket_redir_url = (
                f"{auth_url}/sso/ticket/SYNTHETIC_PATH_TICKET_777/callback"
                "?redirect=1&auth_ticket=SYNTHETIC_QUERY_TICKET_888"
            )
            ticket_disallowed_redir_url = (
                f"{auth_url}/sso/ticket/SYNTHETIC_PATH_TICKET_777/callback"
                "?redirect_disallowed=1&auth_ticket=SYNTHETIC_QUERY_TICKET_888"
            )
            ticket_slow_url = (
                f"{auth_url}/slow-ticket/SYNTHETIC_PATH_TICKET_777"
                "?auth_ticket=SYNTHETIC_QUERY_TICKET_888#SYNTHETIC_FRAG_TICKET_666"
            )
            ticket_userinfo_url = (
                f"http://reader:SYNTHETIC_USERINFO_PASS_999@127.0.0.1:{auth_port}/sso/ticket/"
                "SYNTHETIC_PATH_TICKET_777?auth_ticket=SYNTHETIC_QUERY_TICKET_888#SYNTHETIC_FRAG_TICKET_666"
            )

            async with _run_uvicorn_in_same_loop(app, host="127.0.0.1", port=port):
                async with httpx.AsyncClient(base_url=base, timeout=15.0) as client:
                    sess = await client.post("/api/v1/system/local-session", headers={"Origin": base})
                    headers = {"Origin": base, "Authorization": f"Bearer {sess.json()['token']}"}
                    proj = await client.post(
                        "/api/v1/projects",
                        headers=headers,
                        json={"name": "Sanitize Diagnostics", "baseUrl": "https://sanitize.example.test"},
                    )
                    wid = proj.json()["project"]["websiteId"]

                    # 1. Profile status with ticketed URL + ticketed blocked subresource + ticketed redirect
                    l1 = await client.post(
                        f"/api/v1/websites/{wid}/profile/launch",
                        headers=headers,
                        json={"url": ticket_url, "headless": True},
                    )
                    assert l1.status_code == 200
                    prof1 = l1.json()["profile"]
                    for _ in range(30):
                        if prof1["session"]["blockedSubresourcesCount"] >= 1:
                            break
                        await asyncio.sleep(0.05)
                        prof1 = (await client.get(f"/api/v1/websites/{wid}/profile", headers=headers)).json()
                    assert prof1["session"]["initialUrl"] == auth_url
                    assert prof1["session"]["currentUrl"] == auth_url
                    assert prof1["session"]["blockedSubresourcesCount"] >= 1
                    assert f"http://127.0.0.1:{unlisted_port}" in prof1["session"]["blockedSubresourcesSample"]
                    _assert_no_tickets(prof1, "launch response profile")
                    await client.post(f"/api/v1/websites/{wid}/profile/close", headers=headers)

                    l2 = await client.post(
                        f"/api/v1/websites/{wid}/profile/launch",
                        headers=headers,
                        json={"url": ticket_redir_url, "headless": True},
                    )
                    assert l2.status_code == 200
                    prof2 = l2.json()["profile"]
                    assert len(prof2["session"]["observedRedirects"]) >= 1
                    assert prof2["session"]["observedRedirects"][0]["fromUrl"] == auth_url
                    assert prof2["session"]["observedRedirects"][0]["toUrl"] == auth_url
                    _assert_no_tickets(prof2, "redirect profile status")
                    await client.post(f"/api/v1/websites/{wid}/profile/close", headers=headers)

                    # Launch failure (timeout on ticket_slow_url) -> error & status sanitized
                    l3 = await client.post(
                        f"/api/v1/websites/{wid}/profile/launch",
                        headers=headers,
                        json={"url": ticket_slow_url, "headless": True},
                    )
                    assert l3.status_code == 504
                    _assert_no_tickets(l3.json(), "launch timeout error")
                    st_timeout = await client.get(f"/api/v1/websites/{wid}/profile", headers=headers)
                    assert st_timeout.status_code == 200
                    assert st_timeout.json()["session"]["lastErrorCode"] == "FETCH_TIMEOUT"
                    _assert_no_tickets(st_timeout.json(), "profile status after launch timeout")

                    # 2. Error responses across userinfo, disallowed redirect, and HTTP/Playwright timeout
                    err_userinfo = await client.post(
                        f"/api/v1/websites/{wid}/capture",
                        headers=headers,
                        json={"stage": "search", "mode": "http", "pageUrl": ticket_userinfo_url},
                    )
                    assert err_userinfo.status_code == 403
                    assert err_userinfo.json()["error"]["code"] == "URL_USERINFO_FORBIDDEN"
                    _assert_no_tickets(err_userinfo.json(), "userinfo error")

                    err_dyn_redir = await client.post(
                        f"/api/v1/websites/{wid}/capture",
                        headers=headers,
                        json={"stage": "search", "mode": "playwright", "pageUrl": ticket_disallowed_redir_url},
                    )
                    assert err_dyn_redir.status_code == 403
                    assert err_dyn_redir.json()["error"]["code"] == "DYNAMIC_REDIRECT_TARGET_DISALLOWED"
                    assert err_dyn_redir.json()["error"]["details"]["initialUrl"] == auth_url
                    assert err_dyn_redir.json()["error"]["details"]["finalUrl"] == f"http://127.0.0.1:{unlisted_port}"
                    _assert_no_tickets(err_dyn_redir.json(), "dynamic redirect error")

                    err_http_to = await client.post(
                        f"/api/v1/websites/{wid}/capture",
                        headers=headers,
                        json={"stage": "search", "mode": "http", "pageUrl": ticket_slow_url},
                    )
                    assert err_http_to.status_code == 504
                    assert err_http_to.json()["error"]["code"] == "FETCH_TIMEOUT"
                    _assert_no_tickets(err_http_to.json(), "http timeout error")

                    # 3. Async capture jobs (failed redirect/timeout + succeeded capture) + SSE + SQLite persistence
                    job_fail = await client.post(
                        f"/api/v1/websites/{wid}/capture/jobs",
                        headers=headers,
                        json={"stage": "search", "mode": "playwright", "pageUrl": ticket_disallowed_redir_url},
                    )
                    assert job_fail.status_code == 202
                    jf_id = job_fail.json()["jobId"]
                    _assert_no_tickets(job_fail.json(), "initial failed job response")

                    async with client.stream("GET", f"/api/v1/jobs/{jf_id}/events", headers=headers) as sse_fail:
                        sse_fail_text = (await sse_fail.aread()).decode("utf-8")
                    _assert_no_tickets(sse_fail_text, "failed job SSE stream")

                    jf_detail = await client.get(f"/api/v1/jobs/{jf_id}", headers=headers)
                    assert jf_detail.json()["status"] == "FAILED"
                    assert jf_detail.json()["errorCode"] == "DYNAMIC_REDIRECT_TARGET_DISALLOWED"
                    assert jf_detail.json()["result"]["details"]["finalUrl"] == f"http://127.0.0.1:{unlisted_port}"
                    _assert_no_tickets(jf_detail.json(), "failed job detail")

                    job_ok = await client.post(
                        f"/api/v1/websites/{wid}/capture/jobs",
                        headers=headers,
                        json={"stage": "search", "mode": "playwright", "pageUrl": ticket_url},
                    )
                    assert job_ok.status_code == 202
                    jo_id = job_ok.json()["jobId"]
                    _assert_no_tickets(job_ok.json(), "initial succeeded job response")

                    async with client.stream("GET", f"/api/v1/jobs/{jo_id}/events", headers=headers) as sse_ok:
                        sse_ok_text = (await sse_ok.aread()).decode("utf-8")
                    _assert_no_tickets(sse_ok_text, "succeeded job SSE stream")

                    jo_detail = await client.get(f"/api/v1/jobs/{jo_id}", headers=headers)
                    assert jo_detail.json()["status"] == "SUCCEEDED"
                    assert jo_detail.json()["result"]["pageUrl"] == auth_url
                    _assert_no_tickets(jo_detail.json(), "succeeded job detail")

                    # Verify persisted jobs & job_events rows in SQLite contain zero synthetic tickets
                    with sqlite3.connect(data_dir / "db" / "studio.db") as conn:
                        job_rows = conn.execute(
                            "SELECT payload_summary_json, message, error_message, result_json FROM jobs"
                        ).fetchall()
                        event_rows = conn.execute("SELECT message, data_json FROM job_events").fetchall()
                    _assert_no_tickets(job_rows, "sqlite jobs table")
                    _assert_no_tickets(event_rows, "sqlite job_events table")

                    # 4. Saved sample URL & rule preview continue to follow existing contract
                    snap_id = jo_detail.json()["result"]["snapshotId"]
                    saved_snap = await client.get(f"/api/v1/snapshots/{snap_id}", headers=headers)
                    assert saved_snap.status_code == 200
                    assert saved_snap.json()["snapshot"]["pageUrl"] == ticket_url

                    https_ticket_url = (
                        "https://sanitize.example.test/sso/ticket/SYNTHETIC_PATH_TICKET_777/callback"
                        "?auth_ticket=SYNTHETIC_QUERY_TICKET_888#session_token=SYNTHETIC_FRAG_TICKET_666"
                    )
                    manual_cap = await client.post(
                        f"/api/v1/websites/{wid}/capture",
                        headers=headers,
                        json={
                            "stage": "search",
                            "mode": "manual",
                            "pageUrl": https_ticket_url,
                            "html": saved_snap.json()["html"],
                        },
                    )
                    assert manual_cap.status_code == 200
                    manual_snap_id = manual_cap.json()["snapshot"]["snapshotId"]
                    manual_snap = await client.get(f"/api/v1/snapshots/{manual_snap_id}", headers=headers)
                    assert manual_snap.status_code == 200
                    assert manual_snap.json()["snapshot"]["pageUrl"] == https_ticket_url

                    preview_resp = await client.post(
                        "/api/v1/rules/preview",
                        headers=headers,
                        json={
                            "spec": {
                                "schemaVersion": 1,
                                "id": "11111111-2222-4333-8444-555555555555",
                                "kind": "novel",
                                "name": "Ticket Contract",
                                "baseUrl": "https://sanitize.example.test",
                                "search": {
                                    "method": "GET",
                                    "charset": "utf-8",
                                    "urlTemplate": "https://sanitize.example.test/search?q={keyword}",
                                    "listSelector": ".book-card",
                                    "title": {"selector": ".book-title", "extract": "text", "scope": "item"},
                                    "bookUrl": {"selector": "a.book-link", "extract": "attr", "attr": "href", "scope": "item"},
                                },
                                "detail": {"title": {"selector": ".book-title", "extract": "text", "scope": "document"}},
                                "toc": {
                                    "listSelector": "#chapter-list > li > a",
                                    "title": {"extract": "text", "scope": "self"},
                                    "chapterUrl": {"extract": "attr", "attr": "href", "scope": "self"},
                                },
                                "content": {"body": {"selector": "#chapter-content", "extract": "text", "scope": "document"}},
                            },
                            "stage": "search",
                            "pageUrl": manual_snap.json()["snapshot"]["pageUrl"],
                            "html": manual_snap.json()["html"],
                        },
                    )
                    assert preview_resp.status_code == 200
                    assert preview_resp.json()["ok"] is True
                    assert preview_resp.json()["matchCount"] == 1
    finally:
        unlisted_httpd.shutdown()
        unlisted_httpd.server_close()


@pytest.mark.asyncio
async def test_roadmap3_fix4_profiles_root_junction_rejected_before_resolve(tmp_path: Path) -> None:
    """Reject <data_dir>/profiles itself when it is a junction/symlink before resolve()."""
    outside_root = tmp_path / "outside-profiles-root"
    outside_root.mkdir(parents=True, exist_ok=True)
    root_sentinel = outside_root / "outside_root_sentinel.txt"
    root_sentinel.write_text("root-sentinel-intact", encoding="utf-8")

    # Scenario A: <data_dir>/profiles is already a junction/symlink BEFORE init & create_app
    data_dir_pre = tmp_path / "data-pre-junction"
    data_dir_pre.mkdir(parents=True, exist_ok=True)
    pre_profiles = data_dir_pre / "profiles"
    _create_dir_link(pre_profiles, outside_root)

    # Scenario B directory setup for runtime replacement test
    data_dir_rt = tmp_path / "data-runtime-junction"
    rt_profiles = data_dir_rt / "profiles"

    try:
        # Both direct DedicatedProfileManager and full create_app must tolerate startup without touching outside_root
        mgr_pre = DedicatedProfileManager(data_dir_pre)
        assert mgr_pre.profiles_root == data_dir_pre.resolve() / "profiles"

        port = find_free_port()
        app = create_app(
            EngineConfig(
                host="127.0.0.1",
                port=port,
                data_dir=data_dir_pre,
                runtime_mode="controlled_test",
                allowed_fetch_hosts=["127.0.0.1:18499"],
            )
        )
        base = f"http://127.0.0.1:{port}"

        with run_uvicorn_server(app, host="127.0.0.1", port=port):
            async with httpx.AsyncClient(base_url=base, timeout=15.0) as client:
                sess = await client.post("/api/v1/system/local-session", headers={"Origin": base})
                headers = {"Origin": base, "Authorization": f"Bearer {sess.json()['token']}"}
                proj = await client.post(
                    "/api/v1/projects",
                    headers=headers,
                    json={"name": "Root Junction Site", "baseUrl": "https://root-junction.example.test"},
                )
                wid = proj.json()["project"]["websiteId"]
                pid = f"site-{wid}"

                outside_site = outside_root / pid
                outside_site.mkdir(parents=True, exist_ok=True)
                site_sentinel = outside_site / "site_sentinel.txt"
                site_sentinel.write_text("site-sentinel-intact", encoding="utf-8")

                # Direct manager methods must reject BEFORE touching outside_root or creating .lock
                for call in (
                    lambda: mgr_pre.profile_dir(pid),
                    lambda: mgr_pre.lock_file_path(pid),
                    lambda: mgr_pre.get_disk_stats(pid),
                    lambda: mgr_pre.probe_external_lock(pid),
                    lambda: mgr_pre.get_lock_owner(pid),
                    lambda: mgr_pre._acquire_lock(pid),
                    lambda: mgr_pre.clear_profile(pid),
                ):
                    with pytest.raises(EngineAppError) as exc_info:
                        call()
                    assert exc_info.value.status_code == 403
                    assert exc_info.value.code == "INVALID_PROFILE_PATH"
                    assert exc_info.value.step == "profile_path_isolation"

                with pytest.raises(EngineAppError) as exc_open:
                    await mgr_pre.open_session(pid, headless=True)
                assert exc_open.value.status_code == 403
                assert exc_open.value.code == "INVALID_PROFILE_PATH"

                dyn_fetcher = DynamicBrowserFetcher(
                    TargetUrlPolicy.for_controlled_test(["127.0.0.1:18499"]),
                    app.state.profile_manager,
                    timeout_seconds=3.0,
                )
                with pytest.raises(EngineAppError) as exc_dyn:
                    await dyn_fetcher.fetch("http://127.0.0.1:18499/", profile_id=pid)
                assert exc_dyn.value.status_code == 403
                assert exc_dyn.value.code == "INVALID_PROFILE_PATH"

                # HTTP Profile endpoints (status query, launch, clear) must all return 403 INVALID_PROFILE_PATH
                st_resp = await client.get(f"/api/v1/websites/{wid}/profile", headers=headers)
                assert st_resp.status_code == 403
                assert st_resp.json()["error"]["code"] == "INVALID_PROFILE_PATH"

                launch_resp = await client.post(
                    f"/api/v1/websites/{wid}/profile/launch",
                    headers=headers,
                    json={"url": "http://127.0.0.1:18499/", "headless": True},
                )
                assert launch_resp.status_code == 403
                assert launch_resp.json()["error"]["code"] == "INVALID_PROFILE_PATH"

                clear_resp = await client.post(
                    f"/api/v1/websites/{wid}/profile/clear",
                    headers=headers,
                    json={"confirmProfileId": pid, "confirmClear": True},
                )
                assert clear_resp.status_code == 403
                assert clear_resp.json()["error"]["code"] == "INVALID_PROFILE_PATH"

                assert root_sentinel.read_text(encoding="utf-8") == "root-sentinel-intact"
                assert site_sentinel.read_text(encoding="utf-8") == "site-sentinel-intact"
                assert list(outside_root.glob("*.lock")) == []

        # Scenario B: profiles root starts valid, then gets replaced with a junction at runtime
        mgr_rt = DedicatedProfileManager(data_dir_rt)
        assert mgr_rt.profile_dir("site-rt") == data_dir_rt.resolve() / "profiles" / "site-rt"
        rt_profiles.rmdir()
        _create_dir_link(rt_profiles, outside_root)

        for call in (
            lambda: mgr_rt.profile_dir("site-site_a"),
            lambda: mgr_rt.lock_file_path("site-site_a"),
            lambda: mgr_rt.get_disk_stats("site-site_a"),
            lambda: mgr_rt._acquire_lock("site-site_a"),
            lambda: mgr_rt.clear_profile("site-site_a"),
        ):
            with pytest.raises(EngineAppError) as exc_rt:
                call()
            assert exc_rt.value.status_code == 403
            assert exc_rt.value.code == "INVALID_PROFILE_PATH"

        with pytest.raises(EngineAppError) as exc_rt_open:
            await mgr_rt.open_session("site-site_a", headless=True)
        assert exc_rt_open.value.status_code == 403
        assert exc_rt_open.value.code == "INVALID_PROFILE_PATH"

        assert root_sentinel.read_text(encoding="utf-8") == "root-sentinel-intact"
        assert list(outside_root.glob("*.lock")) == []
    finally:
        for link in (pre_profiles, rt_profiles):
            if os.path.lexists(link):
                _remove_dir_link(link)


@pytest.mark.asyncio
async def test_roadmap3_fix5_parentheses_ticket_sanitization_and_structured_errors(tmp_path: Path) -> None:
    """Sanitize URLs containing parentheses and build failure diagnostics from structured sanitized fields."""
    # Unit checks for parentheses inside URLs and surrounding prose
    unit_tickets = (
        "PAREN_PASS_(999)",
        "PAREN_PATH_(111)",
        "PAREN_QUERY_(222)",
        "PAREN_FRAG_(333)",
    )
    sample_raw = (
        'navigating to "http://reader:PAREN_PASS_(999)@127.0.0.1:8080/sso/ticket(PAREN_PATH_(111))/cb'
        '?tok=a(PAREN_QUERY_(222))#frag(PAREN_FRAG_(333))", failed.'
    )
    sanitized_msg = sanitize_text_urls(sample_raw)
    assert sanitized_msg == 'navigating to "http://127.0.0.1:8080", failed.'
    for t in unit_tickets:
        assert t not in sanitized_msg

    wrapped = "(see https://example.test:8443/path(PAREN_PATH_(111))?q=b(PAREN_QUERY_(222))#f)."
    assert sanitize_text_urls(wrapped) == "(see https://example.test:8443)."

    diag_prose = sanitize_diagnostic_value(
        {
            "message": f"Page.goto: timeout at {sample_raw}",
            "target": "http://127.0.0.1:8080/sso/ticket(PAREN_PATH_(111))?q=x(PAREN_QUERY_(222))",
        }
    )
    assert diag_prose["target"] == "http://127.0.0.1:8080"
    assert "http://127.0.0.1:8080" in diag_prose["message"]
    for t in unit_tickets:
        assert t not in json.dumps(diag_prose, ensure_ascii=False)

    tickets = (
        "SYNTH_PASS_(TKT_666)",
        "SYNTH_PATH_(TKT_111)",
        "SYNTH_QUERY_(TKT_222)",
        "SYNTH_FRAG_(TKT_333)",
        "SYNTH_NAV_(TKT_444)",
        "SYNTH_WAIT_(TKT_555)",
    )

    def _assert_no_tickets(payload: object, label: str) -> None:
        raw = payload if isinstance(payload, str) else json.dumps(payload, ensure_ascii=False)
        for ticket in tickets:
            assert ticket not in raw, f"Ticket '{ticket}' leaked in {label}: {raw}"

    import socket as _socket

    # Start a tiny TCP listener that accepts and immediately closes with zero bytes
    # so both HttpFetcher and Playwright fail deterministically with 502 upstream/navigation errors.
    broken_srv = _socket.socket(_socket.AF_INET, _socket.SOCK_STREAM)
    broken_srv.bind(("127.0.0.1", 0))
    broken_srv.listen(32)
    closed_port = broken_srv.getsockname()[1]
    stop_broken = threading.Event()

    def _drop_connections() -> None:
        broken_srv.settimeout(0.1)
        while not stop_broken.is_set():
            try:
                conn, _addr = broken_srv.accept()
            except TimeoutError:
                continue
            except OSError:
                break
            conn.close()

    broken_thread = threading.Thread(target=_drop_connections, daemon=True)
    broken_thread.start()

    with ExitStack() as stack:
        stack.callback(broken_thread.join, 2.0)
        stack.callback(broken_srv.close)
        stack.callback(stop_broken.set)
        auth_url, auth_port = stack.enter_context(run_controlled_auth_novel_site())
        data_dir = tmp_path / "paren-sanitize-data"
        port = find_free_port()
        app = create_app(
            EngineConfig(
                host="127.0.0.1",
                port=port,
                data_dir=data_dir,
                runtime_mode="controlled_test",
                allowed_fetch_hosts=[f"127.0.0.1:{auth_port}", f"127.0.0.1:{closed_port}"],
                default_fetch_timeout_seconds=0.8,
            )
        )
        base = f"http://127.0.0.1:{port}"
        closed_origin = f"http://127.0.0.1:{closed_port}"

        slow_paren_url = (
            f"{auth_url}/slow-ticket/step(SYNTH_NAV_(TKT_444))"
            "?auth_ticket=v(SYNTH_QUERY_(TKT_222))#frag(SYNTH_FRAG_(TKT_333))"
        )
        wait_paren_url = (
            f"{auth_url}/sso/ticket/p(SYNTH_WAIT_(TKT_555))/callback"
            "?auth_ticket=v(SYNTH_QUERY_(TKT_222))#frag(SYNTH_FRAG_(TKT_333))"
        )
        closed_paren_url = (
            f"{closed_origin}/down/ticket(SYNTH_PATH_(TKT_111))/cb"
            "?auth_ticket=v(SYNTH_QUERY_(TKT_222))#frag(SYNTH_FRAG_(TKT_333))"
        )
        userinfo_paren_url = (
            f"http://reader:SYNTH_PASS_(TKT_666)@127.0.0.1:{auth_port}/sso/ticket/p(SYNTH_PATH_(TKT_111))"
            "?auth_ticket=v(SYNTH_QUERY_(TKT_222))#frag(SYNTH_FRAG_(TKT_333))"
        )
        ok_paren_url = (
            f"{auth_url}/sso/ticket/p(SYNTH_PATH_(TKT_111))/callback"
            "?auth_ticket=v(SYNTH_QUERY_(TKT_222))#frag(SYNTH_FRAG_(TKT_333))"
        )

        async with _run_uvicorn_in_same_loop(app, host="127.0.0.1", port=port):
            async with httpx.AsyncClient(base_url=base, timeout=15.0) as client:
                sess = await client.post("/api/v1/system/local-session", headers={"Origin": base})
                headers = {"Origin": base, "Authorization": f"Bearer {sess.json()['token']}"}
                proj = await client.post(
                    "/api/v1/projects",
                    headers=headers,
                    json={"name": "Paren Sanitize", "baseUrl": "https://paren.example.test"},
                )
                wid = proj.json()["project"]["websiteId"]

                # 1. Interactive launch timeout & connection failure + GET /profile status
                l_to = await client.post(
                    f"/api/v1/websites/{wid}/profile/launch",
                    headers=headers,
                    json={"url": slow_paren_url, "headless": True},
                )
                assert l_to.status_code == 504
                l_to_err = l_to.json()["error"]
                assert l_to_err["code"] == "FETCH_TIMEOUT"
                assert l_to_err["step"] == "browser_navigation"
                assert auth_url in l_to_err["message"]
                _assert_no_tickets(l_to.json(), "interactive launch timeout")

                st_to = await client.get(f"/api/v1/websites/{wid}/profile", headers=headers)
                assert st_to.status_code == 200
                assert st_to.json()["session"]["lastErrorCode"] == "FETCH_TIMEOUT"
                assert auth_url in st_to.json()["session"]["lastErrorMessage"]
                _assert_no_tickets(st_to.json(), "profile status after launch timeout")

                l_conn = await client.post(
                    f"/api/v1/websites/{wid}/profile/launch",
                    headers=headers,
                    json={"url": closed_paren_url, "headless": True},
                )
                assert l_conn.status_code == 502
                l_conn_err = l_conn.json()["error"]
                assert l_conn_err["code"] == "BROWSER_LAUNCH_FAILED"
                assert l_conn_err["step"] == "browser_launch"
                assert closed_origin in l_conn_err["message"]
                _assert_no_tickets(l_conn.json(), "interactive launch connection error")

                st_conn = await client.get(f"/api/v1/websites/{wid}/profile", headers=headers)
                assert st_conn.status_code == 200
                assert st_conn.json()["session"]["lastErrorCode"] == "BROWSER_LAUNCH_FAILED"
                assert closed_origin in st_conn.json()["session"]["lastErrorMessage"]
                _assert_no_tickets(st_conn.json(), "profile status after launch connection error")

                # 2. Sync capture error responses (HTTP timeout, HTTP conn error, Dynamic page/waitSelector timeout, Dynamic nav error, userinfo)
                err_http_to = await client.post(
                    f"/api/v1/websites/{wid}/capture",
                    headers=headers,
                    json={"stage": "search", "mode": "http", "pageUrl": slow_paren_url},
                )
                assert err_http_to.status_code == 504
                assert err_http_to.json()["error"]["code"] == "FETCH_TIMEOUT"
                assert auth_url in err_http_to.json()["error"]["message"]
                _assert_no_tickets(err_http_to.json(), "sync http timeout")

                err_http_conn = await client.post(
                    f"/api/v1/websites/{wid}/capture",
                    headers=headers,
                    json={"stage": "search", "mode": "http", "pageUrl": closed_paren_url},
                )
                assert err_http_conn.status_code == 502
                assert err_http_conn.json()["error"]["code"] == "FETCH_UPSTREAM_ERROR"
                assert closed_origin in err_http_conn.json()["error"]["message"]
                _assert_no_tickets(err_http_conn.json(), "sync http connection error")

                err_dyn_to = await client.post(
                    f"/api/v1/websites/{wid}/capture",
                    headers=headers,
                    json={"stage": "search", "mode": "playwright", "pageUrl": slow_paren_url},
                )
                assert err_dyn_to.status_code == 504
                assert err_dyn_to.json()["error"]["code"] == "FETCH_TIMEOUT"
                assert err_dyn_to.json()["error"]["step"] == "browser_navigation"
                assert auth_url in err_dyn_to.json()["error"]["message"]
                _assert_no_tickets(err_dyn_to.json(), "sync dynamic page timeout")

                err_dyn_wait = await client.post(
                    f"/api/v1/websites/{wid}/capture",
                    headers=headers,
                    json={
                        "stage": "search",
                        "mode": "playwright",
                        "pageUrl": wait_paren_url,
                        "waitSelector": "#never-present-selector",
                    },
                )
                assert err_dyn_wait.status_code == 504
                assert err_dyn_wait.json()["error"]["code"] == "FETCH_TIMEOUT"
                assert err_dyn_wait.json()["error"]["step"] == "wait_selector"
                assert auth_url in err_dyn_wait.json()["error"]["message"]
                _assert_no_tickets(err_dyn_wait.json(), "sync dynamic wait_selector timeout")

                err_dyn_conn = await client.post(
                    f"/api/v1/websites/{wid}/capture",
                    headers=headers,
                    json={"stage": "search", "mode": "playwright", "pageUrl": closed_paren_url},
                )
                assert err_dyn_conn.status_code == 502
                assert err_dyn_conn.json()["error"]["code"] == "FETCH_UPSTREAM_ERROR"
                assert err_dyn_conn.json()["error"]["step"] == "browser_navigation"
                assert closed_origin in err_dyn_conn.json()["error"]["message"]
                _assert_no_tickets(err_dyn_conn.json(), "sync dynamic navigation failure")

                err_userinfo = await client.post(
                    f"/api/v1/websites/{wid}/capture",
                    headers=headers,
                    json={"stage": "search", "mode": "http", "pageUrl": userinfo_paren_url},
                )
                assert err_userinfo.status_code == 403
                assert err_userinfo.json()["error"]["code"] == "URL_USERINFO_FORBIDDEN"
                _assert_no_tickets(err_userinfo.json(), "sync userinfo rejected")

                # 3. Async capture jobs + SSE stream + SQLite persistence across failed HTTP & Dynamic captures
                failed_cases = [
                    ("http", closed_paren_url, "FETCH_UPSTREAM_ERROR", "http_request", closed_origin),
                    ("http", slow_paren_url, "FETCH_TIMEOUT", "http_request", auth_url),
                    ("playwright", closed_paren_url, "FETCH_UPSTREAM_ERROR", "browser_navigation", closed_origin),
                ]
                for mode, req_url, exp_code, exp_step, exp_origin in failed_cases:
                    submit = await client.post(
                        f"/api/v1/websites/{wid}/capture/jobs",
                        headers=headers,
                        json={"stage": "search", "mode": mode, "pageUrl": req_url},
                    )
                    assert submit.status_code == 202
                    jid = submit.json()["jobId"]
                    _assert_no_tickets(submit.json(), f"job submit {mode} {exp_code}")

                    async with client.stream("GET", f"/api/v1/jobs/{jid}/events", headers=headers) as sse_resp:
                        sse_text = (await sse_resp.aread()).decode("utf-8")
                    _assert_no_tickets(sse_text, f"job SSE {mode} {exp_code}")
                    assert exp_origin in sse_text
                    assert exp_step in sse_text

                    detail = await client.get(f"/api/v1/jobs/{jid}", headers=headers)
                    dj = detail.json()
                    assert dj["status"] == "FAILED"
                    assert dj["errorCode"] == exp_code
                    assert dj["result"]["step"] == exp_step
                    assert exp_origin in dj["errorMessage"]
                    _assert_no_tickets(dj, f"job detail {mode} {exp_code}")

                with sqlite3.connect(data_dir / "db" / "studio.db") as conn:
                    job_rows = conn.execute(
                        "SELECT payload_summary_json, message, error_message, result_json FROM jobs"
                    ).fetchall()
                    event_rows = conn.execute("SELECT message, data_json FROM job_events").fetchall()
                _assert_no_tickets(job_rows, "sqlite jobs table (paren)")
                _assert_no_tickets(event_rows, "sqlite job_events table (paren)")

                # 4. Explicit saved sample URL & rule preview still work under existing contract
                cap_ok = await client.post(
                    f"/api/v1/websites/{wid}/capture",
                    headers=headers,
                    json={"stage": "search", "mode": "http", "pageUrl": ok_paren_url},
                )
                assert cap_ok.status_code == 200
                snap_id = cap_ok.json()["snapshot"]["snapshotId"]
                snap_data = (await client.get(f"/api/v1/snapshots/{snap_id}", headers=headers)).json()
                assert snap_data["snapshot"]["pageUrl"] == ok_paren_url

                https_sample_url = (
                    "https://paren.example.test/sso/ticket(SYNTH_PATH_(TKT_111))/callback"
                    "?auth_ticket=v(SYNTH_QUERY_(TKT_222))#frag(SYNTH_FRAG_(TKT_333))"
                )
                cap_manual = await client.post(
                    f"/api/v1/websites/{wid}/capture",
                    headers=headers,
                    json={
                        "stage": "search",
                        "mode": "manual",
                        "pageUrl": https_sample_url,
                        "html": snap_data["html"],
                    },
                )
                assert cap_manual.status_code == 200
                assert cap_manual.json()["snapshot"]["pageUrl"] == https_sample_url

                preview_resp = await client.post(
                    "/api/v1/rules/preview",
                    headers=headers,
                    json={
                        "spec": {
                            "schemaVersion": 1,
                            "id": "22222222-3333-4444-8555-666666666666",
                            "kind": "novel",
                            "name": "Paren Ticket Contract",
                            "baseUrl": "https://paren.example.test",
                            "search": {
                                "method": "GET",
                                "charset": "utf-8",
                                "urlTemplate": "https://paren.example.test/search?q={keyword}",
                                "listSelector": ".book-card",
                                "title": {"selector": ".book-title", "extract": "text", "scope": "item"},
                                "bookUrl": {"selector": "a.book-link", "extract": "attr", "attr": "href", "scope": "item"},
                            },
                            "detail": {"title": {"selector": ".book-title", "extract": "text", "scope": "document"}},
                            "toc": {
                                "listSelector": "#chapter-list > li > a",
                                "title": {"extract": "text", "scope": "self"},
                                "chapterUrl": {"extract": "attr", "attr": "href", "scope": "self"},
                            },
                            "content": {"body": {"selector": "#chapter-content", "extract": "text", "scope": "document"}},
                        },
                        "stage": "search",
                        "pageUrl": https_sample_url,
                        "html": snap_data["html"],
                    },
                )
                assert preview_resp.status_code == 200
                assert preview_resp.json()["ok"] is True
                assert preview_resp.json()["matchCount"] == 1
