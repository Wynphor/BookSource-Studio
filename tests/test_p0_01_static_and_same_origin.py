"""P0-01: Static deployment (root & subpath without engine) and FastAPI same-origin workbench."""

from __future__ import annotations

from pathlib import Path

import pytest
from playwright.async_api import async_playwright

from local_engine.config import EngineConfig
from local_engine.main import create_app
from tests.helpers import (
    WEB_DIST_DIR,
    WEB_SUBPATH_DIST_DIR,
    find_free_port,
    run_static_server,
    run_uvicorn_server,
)


@pytest.mark.asyncio
async def test_p0_01_static_root_subpath_and_same_origin(tmp_path: Path) -> None:
    assert (WEB_DIST_DIR / "index.html").is_file(), "Run Vue root build before P0-01."
    assert (WEB_SUBPATH_DIST_DIR / "index.html").is_file(), "Run Vue subpath build before P0-01."

    async with async_playwright() as pw:
        browser = await pw.chromium.launch(channel="chrome", headless=True)
        try:
            # 1. Root static deployment WITHOUT local engine running
            with run_static_server(WEB_DIST_DIR) as root_url:
                page = await browser.new_page()
                failed_requests: list[str] = []
                page_errors: list[str] = []
                page.on("response", lambda r: failed_requests.append(f"{r.status} {r.url}") if r.status >= 400 else None)
                page.on("pageerror", lambda e: page_errors.append(str(e)))

                await page.goto(f"{root_url}/#/community", wait_until="networkidle")
                await page.wait_for_selector('[data-testid="community-count"]')
                assert await page.text_content('[data-testid="community-count"]') == "2"

                # Direct hash route refresh must keep working cleanly
                await page.reload(wait_until="networkidle")
                await page.wait_for_selector('[data-testid="community-entry"]')
                assert len(await page.query_selector_all('[data-testid="community-entry"]')) == 2
                assert not failed_requests, f"Unexpected HTTP errors on static root: {failed_requests}"
                assert not page_errors, f"Unexpected page errors on static root: {page_errors}"
                await page.close()

            # 2. GitHub Pages repository subpath deployment (/booksource-studio/) WITHOUT engine
            with run_static_server(WEB_SUBPATH_DIST_DIR, mount_prefix="/booksource-studio") as sub_url:
                page = await browser.new_page()
                failed_requests = []
                page_errors = []
                page.on("response", lambda r: failed_requests.append(f"{r.status} {r.url}") if r.status >= 400 else None)
                page.on("pageerror", lambda e: page_errors.append(str(e)))

                await page.goto(f"{sub_url}/#/community", wait_until="networkidle")
                await page.wait_for_selector('[data-testid="community-count"]')
                assert await page.text_content('[data-testid="community-count"]') == "2"

                await page.reload(wait_until="networkidle")
                await page.wait_for_selector('[data-testid="community-entry"]')
                await page.goto(f"{sub_url}/#/workbench", wait_until="networkidle")
                local_link = page.get_by_test_id("workbench-local-link")
                await local_link.wait_for()
                assert await local_link.get_attribute("href") == "http://127.0.0.1:18420/#/workbench"
                assert not failed_requests, f"Unexpected HTTP errors on subpath: {failed_requests}"
                assert not page_errors, f"Unexpected page errors on subpath: {page_errors}"
                await page.close()

            # 3. FastAPI same-origin workbench deployment
            port = find_free_port()
            cfg = EngineConfig(host="127.0.0.1", port=port, data_dir=tmp_path / "engine-data", web_dist_dir=WEB_DIST_DIR)
            app = create_app(cfg)
            with run_uvicorn_server(app, host="127.0.0.1", port=port):
                page = await browser.new_page()
                await page.goto(f"http://127.0.0.1:{port}/#/workbench", wait_until="networkidle")
                await page.wait_for_selector('[data-testid="capabilities-box"]')
                status_text = await page.text_content('[data-testid="same-origin-status"]')
                assert status_text and "已连接（同源工作台）" in status_text

                # Refresh directly on hash workbench route
                await page.reload(wait_until="networkidle")
                await page.wait_for_selector('[data-testid="capabilities-box"]')
                caps_text = await page.text_content('[data-testid="capabilities-box"]')
                assert caps_text and "same-origin" in caps_text
                await page.close()
        finally:
            await browser.close()
