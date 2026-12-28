"""P3-01: P2 regression fixes (capture idempotency sha256/byteSize + late-completing job sync)."""

from __future__ import annotations

import asyncio
import hashlib
import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlparse

import httpx
import pytest
from playwright.async_api import async_playwright

from local_engine.config import EngineConfig
from local_engine.main import create_app
from tests.helpers import FIXTURES_DIR, WEB_DIST_DIR, find_free_port, run_uvicorn_server, wait_for_port


@pytest.mark.asyncio
async def test_p3_01_capture_idempotency_covers_sha256_and_bytesize(tmp_path: Path) -> None:
    novel_dir = FIXTURES_DIR / "novel_site"
    search_html = (novel_dir / "search.html").read_text(encoding="utf-8")
    raw_bytes = search_html.encode("utf-8")
    digest = hashlib.sha256(raw_bytes).hexdigest()
    byte_size = len(raw_bytes)

    port = find_free_port()
    app = create_app(EngineConfig(host="127.0.0.1", port=port, data_dir=tmp_path / "p3-idem-data"))
    base = f"http://127.0.0.1:{port}"

    with run_uvicorn_server(app, host="127.0.0.1", port=port):
        async with httpx.AsyncClient(base_url=base, timeout=15.0) as client:
            sess = await client.post("/api/v1/system/local-session", headers={"Origin": base})
            headers = {"Origin": base, "Authorization": f"Bearer {sess.json()['token']}"}

            proj = await client.post(
                "/api/v1/projects",
                headers=headers,
                json={"name": "Capture Idempotency Sha256", "baseUrl": "https://fixture.example.test"},
            )
            wid = proj.json()["project"]["websiteId"]
            rev = proj.json()["project"]["revision"]

            req_with_digest = {
                "stage": "search",
                "mode": "manual",
                "pageUrl": "https://fixture.example.test/search?q=%E6%98%9F%E6%B5%B7",
                "html": search_html,
                "sha256": digest,
                "byteSize": byte_size,
                "expectedRevision": rev,
                "idempotencyKey": "cap-digest-key-1",
            }
            j1 = await client.post(f"/api/v1/websites/{wid}/capture/jobs", headers=headers, json=req_with_digest)
            assert j1.status_code == 202
            job1_id = j1.json()["jobId"]

            async with client.stream("GET", f"/api/v1/jobs/{job1_id}/events", headers=headers) as st:
                async for _ in st.aiter_text():
                    pass

            # Exact retry reuses original job
            j1_dup = await client.post(f"/api/v1/websites/{wid}/capture/jobs", headers=headers, json=req_with_digest)
            assert j1_dup.status_code == 202
            assert j1_dup.json()["jobId"] == job1_id
            assert j1_dup.json()["deduplicated"] is True

            # Mutating sha256 or byteSize or omitting them under same idempotencyKey -> 409 IDEMPOTENCY_KEY_CONFLICT
            for mutated in (
                {**req_with_digest, "sha256": "0" * 64},
                {**req_with_digest, "byteSize": byte_size + 1},
                {**req_with_digest, "sha256": None},
                {**req_with_digest, "byteSize": None},
            ):
                conflict = await client.post(f"/api/v1/websites/{wid}/capture/jobs", headers=headers, json=mutated)
                assert conflict.status_code == 409
                assert conflict.json()["error"]["code"] == "IDEMPOTENCY_KEY_CONFLICT"

            # Submitting without sha256/byteSize, retrying same works, adding sha256/byteSize conflicts
            req_no_digest = {
                "stage": "detail",
                "mode": "manual",
                "pageUrl": "https://fixture.example.test/book/1001.html",
                "html": (novel_dir / "detail.html").read_text(encoding="utf-8"),
                "expectedRevision": rev + 1,
                "idempotencyKey": "cap-digest-key-2",
            }
            j2 = await client.post(f"/api/v1/websites/{wid}/capture/jobs", headers=headers, json=req_no_digest)
            assert j2.status_code == 202
            j2_id = j2.json()["jobId"]

            j2_dup = await client.post(f"/api/v1/websites/{wid}/capture/jobs", headers=headers, json=req_no_digest)
            assert j2_dup.status_code == 202
            assert j2_dup.json()["jobId"] == j2_id
            assert j2_dup.json()["deduplicated"] is True

            detail_bytes = (novel_dir / "detail.html").read_bytes()
            j2_conflict = await client.post(
                f"/api/v1/websites/{wid}/capture/jobs",
                headers=headers,
                json={
                    **req_no_digest,
                    "sha256": hashlib.sha256(detail_bytes).hexdigest(),
                    "byteSize": len(detail_bytes),
                },
            )
            assert j2_conflict.status_code == 409
            assert j2_conflict.json()["error"]["code"] == "IDEMPOTENCY_KEY_CONFLICT"


@pytest.mark.asyncio
async def test_p3_01_workbench_syncs_job_completed_between_project_detail_and_jobs_list(tmp_path: Path) -> None:
    assert (WEB_DIST_DIR / "index.html").is_file(), "Run Vue build before P3-01 browser E2E."

    novel_dir = FIXTURES_DIR / "novel_site"
    detail_bytes = (novel_dir / "detail.html").read_bytes()
    detail_gate = threading.Event()
    detail_started = threading.Event()

    class SlowSiteHandler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args) -> None:
            return

        def do_GET(self) -> None:
            if urlparse(self.path).path == "/slow-detail":
                detail_started.set()
                detail_gate.wait(timeout=10.0)
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(detail_bytes)))
                self.end_headers()
                self.wfile.write(detail_bytes)
                return
            self.send_response(404)
            self.end_headers()

    site_port = find_free_port()
    httpd = ThreadingHTTPServer(("127.0.0.1", site_port), SlowSiteHandler)
    t = threading.Thread(target=httpd.serve_forever, daemon=True)
    t.start()
    wait_for_port("127.0.0.1", site_port)

    port = find_free_port()
    app = create_app(
        EngineConfig(
            host="127.0.0.1",
            port=port,
            data_dir=tmp_path / "p3-sync-e2e",
            web_dist_dir=WEB_DIST_DIR,
            runtime_mode="controlled_test",
            allowed_fetch_hosts=[f"127.0.0.1:{site_port}"],
        )
    )

    try:
        with run_uvicorn_server(app, host="127.0.0.1", port=port):
            async with async_playwright() as pw:
                browser = await pw.chromium.launch(channel="chrome", headless=True)
                try:
                    ctx = await browser.new_context()
                    page = await ctx.new_page()
                    await page.goto(f"http://127.0.0.1:{port}/#/workbench?view=all", wait_until="networkidle")
                    await page.wait_for_selector('[data-testid="capabilities-box"]')

                    await page.fill('[data-testid="new-project-name-input"]', "任务同步竞态站")
                    await page.fill('[data-testid="new-project-baseurl-input"]', "https://fixture.example.test")
                    await page.click('[data-testid="create-project-btn"]')
                    await page.wait_for_selector('[data-testid="active-project-workspace"]')

                    # Start slow capture job for detail stage
                    await page.click('[data-testid="sample-tab-detail"]')
                    await page.select_option('[data-testid="sample-mode-select"]', "http")
                    await page.fill('[data-testid="sample-url-input-detail"]', f"http://127.0.0.1:{site_port}/slow-detail")
                    await page.click('[data-testid="capture-sample-job-btn"]')
                    await page.wait_for_selector('[data-testid="active-job-id"]')
                    job_id = (await page.text_content('[data-testid="active-job-id"]')).strip()
                    assert detail_started.wait(timeout=3.0)

                    # Intercept GET /api/v1/jobs* on next reload so GET /projects/{id} returns BEFORE job completes,
                    # then job completes BEFORE GET /api/v1/jobs* returns to JobsMonitorPanel!
                    jobs_list_gate = asyncio.Event()
                    jobs_list_intercepted = asyncio.Event()
                    intercept_once = True

                    async def _delay_jobs_list(route):
                        nonlocal intercept_once
                        url = route.request.url
                        if intercept_once and route.request.method == "GET" and "/api/v1/jobs?projectId=" in url:
                            intercept_once = False
                            jobs_list_intercepted.set()
                            await jobs_list_gate.wait()
                        await route.continue_()

                    await page.route("**/api/v1/jobs*", _delay_jobs_list)
                    await page.reload(wait_until="domcontentloaded")
                    await page.wait_for_selector('[data-testid="active-project-workspace"]')
                    await jobs_list_intercepted.wait()

                    # Confirm project detail was loaded BEFORE capture finished (rev == 1, no detail snapshot yet)
                    rev_before = (await page.text_content('[data-testid="project-revision-badge"]') or "").strip()
                    assert rev_before == "1"

                    # Now release upstream site so capture job finishes on backend WHILE GET /api/v1/jobs is still pending
                    detail_gate.set()
                    async with httpx.AsyncClient(base_url=f"http://127.0.0.1:{port}") as api_client:
                        sess = await api_client.post("/api/v1/system/local-session", headers={"Origin": f"http://127.0.0.1:{port}"})
                        auth = {"Authorization": f"Bearer {sess.json()['token']}"}
                        for _ in range(40):
                            jr = await api_client.get(f"/api/v1/jobs/{job_id}", headers=auth)
                            if jr.json()["status"] == "SUCCEEDED":
                                break
                            await asyncio.sleep(0.05)
                        assert jr.json()["status"] == "SUCCEEDED"

                    # Unblock GET /api/v1/jobs?projectId=... and verify workbench auto-syncs to rev 2 & detail snapshot!
                    jobs_list_gate.set()
                    await page.wait_for_function(
                        "() => document.querySelector('[data-testid=\"project-revision-badge\"]')?.textContent?.trim() === '2' "
                        "&& document.querySelector('[data-testid=\"bound-snapshot-card-detail\"]')?.textContent?.includes('SHA-256')"
                    )
                    await page.unroute("**/api/v1/jobs*")
                    await ctx.close()
                finally:
                    await browser.close()
    finally:
        detail_gate.set()
        httpd.shutdown()
        httpd.server_close()
