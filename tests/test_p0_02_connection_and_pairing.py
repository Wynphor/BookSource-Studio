"""P0-02: Loopback connection & cross-origin HTTPS pairing across Chrome, Edge, Firefox."""

from __future__ import annotations

import json
import time
from pathlib import Path
from typing import Any

import pytest
from playwright.async_api import async_playwright

from local_engine.config import EngineConfig
from local_engine.main import create_app
from tests.helpers import (
    REPO_ROOT,
    WEB_DIST_DIR,
    find_free_port,
    run_static_server,
    run_uvicorn_server,
)

ARTIFACTS_PATH = REPO_ROOT / "tests" / "artifacts" / "p0_02_browser_matrix.json"


async def _launch_browser(pw, target: str):
    if target in ("chrome", "msedge"):
        return await pw.chromium.launch(channel=target, headless=True)
    if target == "firefox":
        return await pw.firefox.launch(headless=True)
    raise ValueError(f"Unknown browser target {target}")


async def _run_cross_origin_cases_for_browser(
    pw,
    target: str,
    https_origin_url: str,
    disallowed_https_url: str,
    engine_base_url: str,
    engine_app,
    *,
    block_loopback_permission: bool = False,
) -> dict[str, Any]:
    browser = await _launch_browser(pw, target)
    version = browser.version
    results: dict[str, Any] = {
        "browser": target,
        "version": version,
        "allow_and_pair": None,
        "replay_rejected": None,
        "expired_rejected": None,
        "wrong_origin_rejected": None,
        "permission_denied_fallback_to_same_origin": None,
    }
    try:
        # Case A: Allowed HTTPS origin + valid single-use pairing code -> then replay -> fail
        ctx = await browser.new_context(ignore_https_errors=True)
        page = await ctx.new_page()
        code = engine_app.state.pairing_manager.issue_code(ttl_seconds=60)
        await page.goto(f"{https_origin_url}/#/diagnostics", wait_until="networkidle")
        await page.fill('[data-testid="engine-url-input"]', engine_base_url)
        await page.fill('[data-testid="pairing-code-input"]', code)
        await page.click('[data-testid="pair-connect-btn"]')
        await page.wait_for_selector('[data-testid="diag-capabilities"]')
        diag_status = await page.text_content('[data-testid="diag-status"]')
        caps_text = await page.text_content('[data-testid="diag-capabilities"]')
        results["allow_and_pair"] = {
            "ok": bool(diag_status and "跨源配对成功" in diag_status and caps_text and "paired-cross-origin" in caps_text),
            "status": diag_status,
        }

        # Replay same code -> 401 PAIRING_CODE_REPLAYED
        await page.click('[data-testid="pair-connect-btn"]')
        await page.wait_for_selector('[data-testid="diag-error-code"]')
        err_code = await page.text_content('[data-testid="diag-error-code"]')
        results["replay_rejected"] = {
            "ok": bool(err_code and "PAIRING_CODE_REPLAYED" in err_code),
            "errorCode": err_code,
        }

        # Expired pairing code -> 401 PAIRING_CODE_EXPIRED
        expired_code = engine_app.state.pairing_manager.issue_code(ttl_seconds=-1)
        await page.fill('[data-testid="pairing-code-input"]', expired_code)
        await page.click('[data-testid="pair-connect-btn"]')
        await page.wait_for_selector('[data-testid="diag-error-code"]')
        exp_err = await page.text_content('[data-testid="diag-error-code"]')
        results["expired_rejected"] = {
            "ok": bool(exp_err and "PAIRING_CODE_EXPIRED" in exp_err),
            "errorCode": exp_err,
        }
        await ctx.close()

        # Case B: Wrong origin (https://localhost:<other>) -> CORS/403 blocked + fallback shown
        ctx_wrong = await browser.new_context(ignore_https_errors=True)
        page_wrong = await ctx_wrong.new_page()
        fresh_code = engine_app.state.pairing_manager.issue_code(ttl_seconds=60)
        await page_wrong.goto(f"{disallowed_https_url}/#/diagnostics", wait_until="networkidle")
        await page_wrong.fill('[data-testid="engine-url-input"]', engine_base_url)
        await page_wrong.fill('[data-testid="pairing-code-input"]', fresh_code)
        await page_wrong.click('[data-testid="pair-connect-btn"]')
        await page_wrong.wait_for_selector('[data-testid="diag-fallback"]')
        wrong_err = await page_wrong.text_content('[data-testid="diag-error-code"]')
        fallback_href = await page_wrong.get_attribute('[data-testid="same-origin-fallback-link"]', "href")
        results["wrong_origin_rejected"] = {
            "ok": bool(wrong_err and fallback_href == f"{engine_base_url}/#/workbench"),
            "errorCode": wrong_err,
            "fallbackHref": fallback_href,
        }
        await ctx_wrong.close()

        # Case C: Browser permission / local-network access denied -> fallback link opens same-origin workbench cleanly
        ctx_denied = await browser.new_context(ignore_https_errors=True)
        page_denied = await ctx_denied.new_page()
        await page_denied.route(
            f"{engine_base_url}/api/**",
            lambda route: route.abort("accessdenied")
            if route.request.frame.url.startswith(https_origin_url)
            else route.continue_(),
        )
        await page_denied.goto(f"{https_origin_url}/#/diagnostics", wait_until="networkidle")
        await page_denied.fill('[data-testid="engine-url-input"]', engine_base_url)
        await page_denied.fill('[data-testid="pairing-code-input"]', "any-code")
        await page_denied.click('[data-testid="pair-connect-btn"]')
        await page_denied.wait_for_selector('[data-testid="diag-fallback"]')
        denied_err = await page_denied.text_content('[data-testid="diag-error-code"]')
        await page_denied.click('[data-testid="same-origin-fallback-link"]')
        await page_denied.wait_for_selector('[data-testid="capabilities-box"]')
        wb_status = await page_denied.text_content('[data-testid="same-origin-status"]')
        results["permission_denied_fallback_to_same_origin"] = {
            "ok": bool(denied_err and "NETWORK_OR_PERMISSION_BLOCKED" in denied_err and wb_status and "已连接（同源工作台）" in wb_status),
            "deniedErrorCode": denied_err,
            "fallbackWorkbenchStatus": wb_status,
        }
        await ctx_denied.close()
    finally:
        await browser.close()

    return results


@pytest.mark.asyncio
async def test_p0_02_same_origin_and_cross_origin_browser_matrix(tmp_path: Path) -> None:
    engine_port = find_free_port()
    https_allowed_port = find_free_port()
    https_wrong_port = find_free_port()

    allowed_origin = f"https://localhost:{https_allowed_port}"
    cfg = EngineConfig(
        host="127.0.0.1",
        port=engine_port,
        data_dir=tmp_path / "p0-02-data",
        web_dist_dir=WEB_DIST_DIR,
        allowed_cross_origins=[allowed_origin],
    )
    app = create_app(cfg)
    engine_base_url = f"http://127.0.0.1:{engine_port}"

    matrix_report: list[dict[str, Any]] = []
    with (
        run_uvicorn_server(app, host="127.0.0.1", port=engine_port),
        run_static_server(
            WEB_DIST_DIR,
            host="localhost",
            port=https_allowed_port,
            tls_cert_dir=tmp_path / "tls-allowed",
        ) as allowed_https_url,
        run_static_server(
            WEB_DIST_DIR,
            host="localhost",
            port=https_wrong_port,
            tls_cert_dir=tmp_path / "tls-wrong",
        ) as wrong_https_url,
    ):
        async with async_playwright() as pw:
            for target in ("chrome", "msedge", "firefox"):
                entry = await _run_cross_origin_cases_for_browser(
                    pw,
                    target,
                    allowed_https_url,
                    wrong_https_url,
                    engine_base_url,
                    app,
                )
                matrix_report.append(entry)
                assert entry["allow_and_pair"]["ok"], entry
                assert entry["replay_rejected"]["ok"], entry
                assert entry["expired_rejected"]["ok"], entry
                assert entry["wrong_origin_rejected"]["ok"], entry
                assert entry["permission_denied_fallback_to_same_origin"]["ok"], entry

    ARTIFACTS_PATH.parent.mkdir(parents=True, exist_ok=True)
    ARTIFACTS_PATH.write_text(json.dumps(matrix_report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
