"""P2-05: End-to-end Playwright browser verification of P2 debugging workbench, SSE job reload resume, cancel, and dual-format export."""

from __future__ import annotations

import asyncio
import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlparse

import pytest
from playwright.async_api import async_playwright

from local_engine.config import EngineConfig
from local_engine.main import create_app
from tests.helpers import FIXTURES_DIR, WEB_DIST_DIR, find_free_port, run_uvicorn_server, wait_for_port


@pytest.mark.asyncio
async def test_p2_05_workbench_debug_jobs_reload_resume_cancel_and_dual_export(tmp_path: Path) -> None:
    assert (WEB_DIST_DIR / "index.html").is_file(), "Run Vue build before P2-05 browser E2E."

    sp_dir = FIXTURES_DIR / "novel_site_same_page"
    novel_dir = FIXTURES_DIR / "novel_site"
    search_bytes = (sp_dir / "search.html").read_bytes()

    gate_event = threading.Event()
    fetch_started = threading.Event()

    class GatedHandler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args) -> None:
            return

        def do_GET(self) -> None:
            if urlparse(self.path).path == "/slow-search":
                fetch_started.set()
                gate_event.wait(timeout=10.0)
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(search_bytes)))
                self.end_headers()
                try:
                    self.wfile.write(search_bytes)
                except OSError:
                    pass
                return
            self.send_response(404)
            self.end_headers()

    site_port = find_free_port()
    httpd = ThreadingHTTPServer(("127.0.0.1", site_port), GatedHandler)
    t = threading.Thread(target=httpd.serve_forever, daemon=True)
    t.start()
    wait_for_port("127.0.0.1", site_port)

    data_dir = tmp_path / "p2-e2e-data"
    port = find_free_port()
    app = create_app(
        EngineConfig(
            host="127.0.0.1",
            port=port,
            data_dir=data_dir,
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
                    ctx = await browser.new_context(accept_downloads=True)
                    page = await ctx.new_page()
                    await page.goto(f"http://127.0.0.1:{port}/#/workbench?view=all", wait_until="networkidle")
                    await page.wait_for_selector('[data-testid="capabilities-box"]')

                    # Create project
                    await page.fill('[data-testid="new-project-name-input"]', "P2同页工作台站")
                    await page.fill('[data-testid="new-project-baseurl-input"]', "https://fixture.example.test")
                    await page.click('[data-testid="create-project-btn"]')
                    await page.wait_for_selector('[data-testid="active-project-workspace"]')

                    # Import 4 samples where detail and toc share exact URL
                    shared_url = "https://fixture.example.test/book/2001.html"
                    detail_html = (
                        "<!doctype html><html><body><section id='book-detail'>"
                        "<h1 class='detail-title'>轨道回声</h1>"
                        "<div class='detail-author'>作者：<span>陈昼</span></div>"
                        "</section></body></html>"
                    )
                    toc_html = (
                        "<!doctype html><html><body><ul id='chapter-list'>"
                        "<li><a href='/book/2001/ch-1.html'>第一章 静止轨道</a></li>"
                        "<li><a href='/book/2001/ch-2.html'>第二章 蓝移脉冲</a></li>"
                        "</ul></body></html>"
                    )
                    for st, url, html in (
                        ("search", "https://fixture.example.test/search?q=%E6%98%9F%E6%B5%B7", (sp_dir / "search.html").read_text(encoding="utf-8")),
                        ("detail", shared_url, detail_html),
                        ("toc", shared_url, toc_html),
                        ("content", "https://fixture.example.test/book/2001/ch-1.html", (sp_dir / "chapter1.html").read_text(encoding="utf-8")),
                    ):
                        await page.click(f'[data-testid="sample-tab-{st}"]')
                        await page.fill(f'[data-testid="sample-url-input-{st}"]', url)
                        await page.fill('[data-testid="sample-html-textarea"]', html)
                        await page.click('[data-testid="capture-sample-btn"]')
                        await page.wait_for_function(
                            f"() => document.querySelector('[data-testid=\"bound-snapshot-card-{st}\"]')?.textContent?.includes('SHA-256')"
                        )

                    # Configure rules for same-page subset (including content.title) and save draft
                    await page.fill('[data-testid="spec-search-list-selector"]', "#search-results .book-card")
                    await page.fill('[data-testid="spec-search-title-selector"]', ".book-title a")
                    await page.fill('[data-testid="spec-detail-title-selector"]', "#book-detail .detail-title")
                    await page.fill('[data-testid="spec-content-title-selector"]', "#chapter .chapter-heading")
                    await page.click('[data-testid="save-draft-btn"]')
                    await page.wait_for_selector('[data-testid="draft-save-notice"]')

                    # Debug inspector: load DOM tree & field hits for detail stage
                    await page.select_option('[data-testid="debug-stage-select"]', "detail")
                    await page.click('[data-testid="run-stage-debug-btn"]')
                    await page.wait_for_selector('[data-testid="html-dom-tree"]')
                    await page.wait_for_selector('[data-testid="field-hits-table"]')
                    hits_text = await page.text_content('[data-testid="field-hits-table"]')
                    assert hits_text and "detail.title" in hits_text and "轨道回声" in hits_text

                    # Run 4-stage chain test and save v1
                    await page.fill('[data-testid="chain-keyword-input"]', "星海")
                    await page.click('[data-testid="run-chain-test-btn"]')
                    await page.wait_for_function(
                        "() => document.querySelector('[data-testid=\"latest-test-run-ok\"]')?.textContent?.includes('四段通过')"
                    )
                    await page.click('[data-testid="save-version-btn"]')
                    await page.wait_for_selector('[data-testid="version-item-v1"]')

                    # Edit draft & save v2, then compare v1 vs v2 in UI
                    await page.fill('[data-testid="spec-content-title-selector"]', "h1.chapter-heading")
                    await page.click('[data-testid="save-draft-btn"]')
                    await page.wait_for_selector('[data-testid="draft-save-notice"]')
                    await page.click('[data-testid="save-version-btn"]')
                    await page.wait_for_selector('[data-testid="version-item-v2"]')

                    await page.click('[data-testid="compare-versions-btn"]')
                    await page.wait_for_selector('[data-testid="version-spec-diff-list"]')
                    diff_txt = await page.text_content('[data-testid="version-spec-diff-list"]')
                    assert diff_txt and "content.title.selector" in diff_txt

                    # Export BOTH formats on v1 (which uses #chapter .chapter-heading)
                    await page.locator('[data-testid="version-item-v1"] input[type="radio"]').check()
                    await page.select_option('[data-testid="export-adapter-select"]', "code-novel-reader::0.7.4")
                    await page.click('[data-testid="check-adapter-btn"]')
                    await page.wait_for_function(
                        "() => document.querySelector('[data-testid=\"adapter-check-box\"]')?.textContent?.includes('通过')"
                    )
                    await page.click('[data-testid="export-legado-btn"]')
                    await page.wait_for_function(
                        "() => document.querySelector('[data-testid=\"export-json-preview\"]')?.textContent?.includes('chapterSelector')"
                    )

                    await page.select_option('[data-testid="export-adapter-select"]', "legado-3::3.26101819")
                    await page.click('[data-testid="export-legado-btn"]')
                    await page.wait_for_function(
                        "() => document.querySelector('[data-testid=\"export-json-preview\"]')?.textContent?.includes('bookSourceUrl')"
                    )

                    # Incompatible export blocked in UI when detail.tocUrl is set
                    await page.fill('[data-testid="spec-detail-tocurl-selector"]', "a.toc-entry")
                    await page.click('[data-testid="save-draft-btn"]')
                    await page.wait_for_selector('[data-testid="draft-save-notice"]')
                    await page.click('[data-testid="save-version-btn"]')
                    await page.wait_for_selector('[data-testid="version-item-v3"]')
                    await page.select_option('[data-testid="export-adapter-select"]', "code-novel-reader::0.7.4")
                    await page.click('[data-testid="check-adapter-btn"]')
                    await page.wait_for_selector('[data-testid="adapter-check-diagnostics"]')
                    diag_txt = await page.text_content('[data-testid="adapter-check-diagnostics"]')
                    assert diag_txt and "ADAPTER_SEPARATE_TOC_UNSUPPORTED" in diag_txt

                    # Async capture job -> browser reload while active -> reconnect & complete same jobId
                    await page.click('[data-testid="sample-tab-search"]')
                    await page.select_option('[data-testid="sample-mode-select"]', "http")
                    await page.fill('[data-testid="sample-url-input-search"]', f"http://127.0.0.1:{site_port}/slow-search")
                    await page.click('[data-testid="capture-sample-job-btn"]')
                    await page.wait_for_selector('[data-testid="active-job-id"]')
                    job_id_before_reload = (await page.text_content('[data-testid="active-job-id"]')).strip()
                    assert fetch_started.wait(timeout=3.0)

                    # Reload browser page mid-flight (domcontentloaded avoids hanging on open SSE stream)
                    await page.reload(wait_until="domcontentloaded")
                    await page.wait_for_selector('[data-testid="active-job-id"]')
                    job_id_after_reload = (await page.text_content('[data-testid="active-job-id"]')).strip()
                    assert job_id_after_reload == job_id_before_reload

                    # Release upstream response and watch reconnected SSE complete
                    gate_event.set()
                    await page.wait_for_function(
                        "() => document.querySelector('[data-testid=\"active-job-status\"]')?.textContent?.includes('SUCCEEDED')"
                    )

                    # Start another slow job and cancel from UI
                    gate_event.clear()
                    fetch_started.clear()
                    await page.click('[data-testid="sample-tab-search"]')
                    await page.select_option('[data-testid="sample-mode-select"]', "http")
                    await page.fill('[data-testid="sample-url-input-search"]', f"http://127.0.0.1:{site_port}/slow-search")
                    await page.click('[data-testid="capture-sample-job-btn"]')
                    await page.wait_for_function(
                        f"() => {{ const el = document.querySelector('[data-testid=\"active-job-id\"]'); return el && el.textContent.trim() !== '{job_id_before_reload}'; }}"
                    )
                    cancel_job_id = (await page.text_content('[data-testid="active-job-id"]')).strip()
                    assert fetch_started.wait(timeout=3.0)
                    await page.wait_for_selector(f'[data-testid="cancel-job-btn-{cancel_job_id}"]')
                    await page.click(f'[data-testid="cancel-job-btn-{cancel_job_id}"]')
                    await page.wait_for_function(
                        f"() => document.querySelector('[data-testid=\"job-status-{cancel_job_id}\"]')?.textContent?.includes('CANCELLED')"
                    )
                    gate_event.set()

                    # Verify XSS safety on DOM tree using xss_payload.html
                    await page.click('[data-testid="sample-tab-content"]')
                    await page.select_option('[data-testid="sample-mode-select"]', "manual")
                    await page.fill('[data-testid="sample-url-input-content"]', "https://fixture.example.test/book/2001/ch-1.html")
                    await page.fill('[data-testid="sample-html-textarea"]', (novel_dir / "xss_payload.html").read_text(encoding="utf-8"))
                    await page.click('[data-testid="capture-sample-btn"]')
                    await page.wait_for_selector('[data-testid="sample-capture-notice"]')
                    await page.select_option('[data-testid="debug-target-select"]', "draft")
                    await page.select_option('[data-testid="debug-stage-select"]', "content")
                    await page.click('[data-testid="run-stage-debug-btn"]')
                    await page.wait_for_selector('[data-testid="html-dom-tree"]')
                    xss_val = await page.evaluate("() => window.__xss ?? null")
                    assert xss_val is None

                    await ctx.close()
                finally:
                    await browser.close()
    finally:
        gate_event.set()
        httpd.shutdown()
        httpd.server_close()


@pytest.mark.asyncio
async def test_p2_05_job_monitor_selection_race_and_cancel_isolation(tmp_path: Path) -> None:
    assert (WEB_DIST_DIR / "index.html").is_file(), "Run Vue build before P2-05 browser E2E."

    sp_dir = FIXTURES_DIR / "novel_site_same_page"
    search_bytes = (sp_dir / "search.html").read_bytes()
    detail_bytes = (sp_dir / "book_and_toc.html").read_bytes()

    detail_gate = threading.Event()
    detail_started = threading.Event()
    toc_gate = threading.Event()
    toc_started = threading.Event()

    class RaceHandler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args) -> None:
            return

        def do_GET(self) -> None:
            path = urlparse(self.path).path
            if path == "/fast-search":
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(search_bytes)))
                self.end_headers()
                self.wfile.write(search_bytes)
                return
            if path == "/slow-detail":
                detail_started.set()
                detail_gate.wait(timeout=10.0)
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(detail_bytes)))
                self.end_headers()
                try:
                    self.wfile.write(detail_bytes)
                except OSError:
                    pass
                return
            if path == "/slow-toc":
                toc_started.set()
                toc_gate.wait(timeout=10.0)
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(detail_bytes)))
                self.end_headers()
                try:
                    self.wfile.write(detail_bytes)
                except OSError:
                    pass
                return
            self.send_response(404)
            self.end_headers()

    site_port = find_free_port()
    httpd = ThreadingHTTPServer(("127.0.0.1", site_port), RaceHandler)
    t = threading.Thread(target=httpd.serve_forever, daemon=True)
    t.start()
    wait_for_port("127.0.0.1", site_port)

    data_dir = tmp_path / "p2-race-e2e-data"
    port = find_free_port()
    app = create_app(
        EngineConfig(
            host="127.0.0.1",
            port=port,
            data_dir=data_dir,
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

                    await page.fill('[data-testid="new-project-name-input"]', "任务竞态回归站")
                    await page.fill('[data-testid="new-project-baseurl-input"]', "https://fixture.example.test")
                    await page.click('[data-testid="create-project-btn"]')
                    await page.wait_for_selector('[data-testid="active-project-workspace"]')

                    # Job A: fast search job -> SUCCEEDED (100%) and wait for onReload to advance expectedRevision
                    await page.click('[data-testid="sample-tab-search"]')
                    await page.select_option('[data-testid="sample-mode-select"]', "http")
                    await page.fill('[data-testid="sample-url-input-search"]', f"http://127.0.0.1:{site_port}/fast-search")
                    await page.click('[data-testid="capture-sample-job-btn"]')
                    await page.wait_for_function(
                        "() => document.querySelector('[data-testid=\"active-job-status\"]')?.textContent?.includes('SUCCEEDED') "
                        "&& document.querySelector('[data-testid=\"bound-snapshot-card-search\"]')?.textContent?.includes('SHA-256')"
                    )
                    job_a_id = (await page.text_content('[data-testid="active-job-id"]')).strip()

                    # Job B: slow detail job -> RUNNING (45%)
                    await page.click('[data-testid="sample-tab-detail"]')
                    await page.select_option('[data-testid="sample-mode-select"]', "http")
                    await page.fill('[data-testid="sample-url-input-detail"]', f"http://127.0.0.1:{site_port}/slow-detail")
                    await page.click('[data-testid="capture-sample-job-btn"]')
                    await page.wait_for_function(
                        f"() => {{ const el = document.querySelector('[data-testid=\"active-job-id\"]'); return el && el.textContent.trim() !== '{job_a_id}'; }}"
                    )
                    job_b_id = (await page.text_content('[data-testid="active-job-id"]')).strip()
                    assert detail_started.wait(timeout=3.0)
                    await page.wait_for_function(
                        "() => document.querySelector('[data-testid=\"active-job-progress\"]')?.textContent?.includes('45%')"
                    )

                    # Delay GET /api/v1/jobs/{job_a_id}, click A then immediately switch to B
                    async def _delay_job_a(route):
                        if route.request.method == "GET" and route.request.url.endswith(f"/api/v1/jobs/{job_a_id}"):
                            await asyncio.sleep(0.8)
                        await route.continue_()

                    await page.route(f"**/api/v1/jobs/{job_a_id}", _delay_job_a)
                    await page.click(f'[data-testid="watch-job-btn-{job_a_id}"]')
                    await asyncio.sleep(0.05)
                    await page.click(f'[data-testid="watch-job-btn-{job_b_id}"]')

                    # Wait well past delayed A response arrival
                    await asyncio.sleep(1.1)
                    assert (await page.text_content('[data-testid="active-job-id"]')).strip() == job_b_id
                    assert "detail" in (await page.text_content('[data-testid="active-job-title"]') or "")
                    assert "45%" in (await page.text_content('[data-testid="active-job-progress"]') or "")
                    assert (await page.text_content('[data-testid="active-job-sse-status"]')).strip() == "已连接"
                    events_text = await page.text_content('[data-testid="job-events-list"]') or ""
                    assert "detail" in events_text
                    assert "已完成 search" not in events_text

                    await page.unroute(f"**/api/v1/jobs/{job_a_id}")

                    # Job C: slow toc job; switch back to B (SSE active), cancel C, and confirm B keeps streaming
                    await page.click('[data-testid="sample-tab-toc"]')
                    await page.select_option('[data-testid="sample-mode-select"]', "http")
                    await page.fill('[data-testid="sample-url-input-toc"]', f"http://127.0.0.1:{site_port}/slow-toc")
                    await page.click('[data-testid="capture-sample-job-btn"]')
                    await page.wait_for_function(
                        f"() => {{ const el = document.querySelector('[data-testid=\"active-job-id\"]'); return el && el.textContent.trim() !== '{job_b_id}'; }}"
                    )
                    job_c_id = (await page.text_content('[data-testid="active-job-id"]')).strip()
                    assert toc_started.wait(timeout=3.0)

                    # Re-select B and wait for its SSE connection
                    await page.click(f'[data-testid="watch-job-btn-{job_b_id}"]')
                    await page.wait_for_function(
                        f"() => document.querySelector('[data-testid=\"active-job-id\"]')?.textContent?.trim() === '{job_b_id}' "
                        "&& document.querySelector('[data-testid=\"active-job-sse-status\"]')?.textContent?.trim() === '已连接'"
                    )

                    # Cancel C while watching B -> C cancels, B keeps active SSE subscription
                    await page.click(f'[data-testid="cancel-job-btn-{job_c_id}"]')
                    await page.wait_for_function(
                        f"() => document.querySelector('[data-testid=\"job-status-{job_c_id}\"]')?.textContent?.includes('CANCELLED')"
                    )
                    assert (await page.text_content('[data-testid="active-job-id"]')).strip() == job_b_id
                    assert (await page.text_content('[data-testid="active-job-sse-status"]')).strip() == "已连接"

                    # Release B and verify SSE delivers SUCCEEDED (100%) on uninterrupted connection
                    detail_gate.set()
                    toc_gate.set()
                    await page.wait_for_function(
                        "() => { const s = document.querySelector('[data-testid=\"active-job-status\"]')?.textContent || ''; return s.includes('SUCCEEDED') || s.includes('FAILED') || s.includes('CANCELLED'); }"
                    )
                    final_b_status = (await page.text_content('[data-testid="active-job-status"]') or "").strip()
                    final_b_progress = (await page.text_content('[data-testid="active-job-progress"]') or "").strip()
                    final_b_err = await page.text_content('[data-testid="jobs-panel-error"]') if await page.locator('[data-testid="jobs-panel-error"]').count() else ""
                    final_card_txt = await page.text_content(f'[data-testid="job-card-{job_b_id}"]') or ""
                    assert final_b_status == "SUCCEEDED" and "100%" in final_b_progress, (
                        f"B ended with status={final_b_status}, progress={final_b_progress}, err={final_b_err}, card={final_card_txt}"
                    )

                    await ctx.close()
                finally:
                    await browser.close()
    finally:
        detail_gate.set()
        toc_gate.set()
        httpd.shutdown()
        httpd.server_close()
