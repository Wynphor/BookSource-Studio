"""Roadmap Item 4 Batch 1: Playwright browser E2E for cross-origin POST+GBK workbench loop & Codex review fixes."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from playwright.async_api import async_playwright
from sqlalchemy import func, select

from local_engine.config import EngineConfig
from local_engine.db.models import PageSnapshot
from local_engine.main import create_app
from tests.helpers import WEB_DIST_DIR, find_free_port, run_uvicorn_server
from tests.test_roadmap4_batch1_search_post_gbk import (
    _count_snapshot_files,
    run_controlled_batch1_https_servers,
)


@pytest.mark.asyncio
async def test_r4_b1_workbench_cross_origin_post_gbk_e2e(tmp_path: Path) -> None:
    assert (WEB_DIST_DIR / "index.html").is_file(), "Run Vue build before Batch 1 browser E2E."

    with run_controlled_batch1_https_servers(tmp_path) as env:
        base_origin = env["base_origin"]
        search_origin = env["search_origin"]
        evil_origin = env["evil_origin"]
        logs = env["logs"]

        data_dir = tmp_path / "r4-b1-e2e-data"
        port = find_free_port()
        app = create_app(
            EngineConfig(
                host="127.0.0.1",
                port=port,
                data_dir=data_dir,
                web_dist_dir=WEB_DIST_DIR,
                runtime_mode="controlled_test",
            )
        )
        app.state.workbench_service._http_fetcher.policy = env["policy"]
        app.state.workbench_service._http_fetcher._cached_ssl_context = env["ca_ctx"]

        with run_uvicorn_server(app, host="127.0.0.1", port=port):
            async with async_playwright() as pw:
                browser = await pw.chromium.launch(channel="chrome", headless=True)
                try:
                    ctx = await browser.new_context(accept_downloads=True)
                    page = await ctx.new_page()
                    await page.goto(f"http://127.0.0.1:{port}/#/workbench?view=all", wait_until="networkidle")
                    await page.wait_for_selector('[data-testid="capabilities-box"]')

                    # 1. Create project targeting base_origin
                    await page.fill('[data-testid="new-project-name-input"]', "Batch1跨站POST-GBK工作台")
                    await page.fill('[data-testid="new-project-baseurl-input"]', base_origin)
                    await page.click('[data-testid="create-project-btn"]')
                    await page.wait_for_selector('[data-testid="active-project-workspace"]')

                    # 2. Configure cross-origin POST+GBK search and same-page selectors in RuleEditorPanel
                    await page.select_option('[data-testid="spec-response-charset"]', "gbk")
                    await page.select_option('[data-testid="spec-search-method"]', "POST")
                    await page.select_option('[data-testid="spec-search-request-charset"]', "gbk")
                    await page.select_option('[data-testid="spec-search-response-charset"]', "gbk")
                    await page.check('[data-testid="spec-search-cross-origin-toggle"]')
                    await page.fill('[data-testid="spec-search-origin-input"]', search_origin)
                    await page.fill('[data-testid="spec-search-url-template"]', f"{search_origin}/post_303")

                    # Edit POST form fields: searchkey={keyword}, type=articlename
                    await page.fill('[data-testid="spec-search-form-key-0"]', "searchkey")
                    await page.fill('[data-testid="spec-search-form-value-0"]', "{keyword}")
                    await page.wait_for_selector('[data-testid="spec-search-form-keyword-badge-0"]')
                    await page.click('[data-testid="spec-search-form-add-btn"]')
                    await page.fill('[data-testid="spec-search-form-key-1"]', "type")
                    await page.fill('[data-testid="spec-search-form-value-1"]', "articlename")

                    # Selectors matching controlled GBK fixture HTML (same-page detail+toc)
                    await page.fill('[data-testid="spec-search-list-selector"]', "#search-results .book-card")
                    await page.fill('[data-testid="spec-search-title-selector"]', ".book-title a")
                    await page.fill('[data-testid="spec-search-bookurl-selector"]', ".book-title a")
                    await page.fill('[data-testid="spec-detail-title-selector"]', "#book-detail .detail-title")
                    await page.fill('[data-testid="spec-detail-tocurl-selector"]', "")
                    await page.fill('[data-testid="spec-toc-list-selector"]', "#chapter-list > li > a")
                    await page.fill('[data-testid="spec-content-body-selector"]', "#chapter-content")
                    await page.fill('[data-testid="spec-content-title-selector"]', "#chapter .chapter-heading")

                    await page.click('[data-testid="save-draft-btn"]')
                    await page.wait_for_selector('[data-testid="draft-save-notice"]')

                    # Verify draft summary reflects cross-origin POST+GBK
                    draft_summary = await page.text_content('[data-testid="search-capture-draft-summary"]')
                    assert draft_summary and "POST" in draft_summary and search_origin in draft_summary
                    assert "gbk" in draft_summary and "searchkey={keyword}" in draft_summary

                    # 3. Rejected undeclared cross-origin capture error feedback -> confirm 0 snapshots written
                    await page.click('[data-testid="sample-tab-search"]')
                    await page.select_option('[data-testid="sample-mode-select"]', "http")
                    await page.fill('[data-testid="sample-url-input-search"]', f"{evil_origin}/s")
                    await page.click('[data-testid="capture-sample-btn"]')
                    await page.wait_for_selector('[data-testid="sample-capture-error-card"]')
                    err_text = await page.text_content('[data-testid="sample-capture-error"]')
                    assert err_text and "DISALLOWED_TARGET_ORIGIN" in err_text

                    with app.state.session_factory() as s:
                        snap_cnt = int(s.scalar(select(func.count()).select_from(PageSnapshot)) or 0)
                    assert snap_cnt == 0
                    assert _count_snapshot_files(data_dir) == 0
                    assert len(logs["evil"]) == 0

                    # 4. Capture valid cross-origin POST+GBK search (303 redirect to base_origin/search-landed)
                    await page.fill('[data-testid="search-capture-keyword-input"]', "星海")
                    await page.click('[data-testid="capture-search-request-btn"]')
                    await page.wait_for_selector('[data-testid="search-capture-result-box"]')
                    search_res_txt = await page.text_content('[data-testid="search-capture-result-box"]')
                    assert search_res_txt and "POST" in search_res_txt
                    assert "searchkey=%D0%C7%BA%A3&type=articlename" in search_res_txt
                    assert f"{base_origin}/search-landed" in search_res_txt
                    assert "gbk" in search_res_txt

                    req_url_badge = await page.text_content('[data-testid="bound-snapshot-requested-url-search"]')
                    assert req_url_badge and f"{search_origin}/post_303" in req_url_badge

                    # Verify UI displays bound snapshot request evidence (POST, body hash, redirect summary)
                    await page.wait_for_selector('[data-testid="bound-snapshot-request-evidence-search"]')
                    req_ev_txt = await page.text_content('[data-testid="bound-snapshot-request-evidence-search"]')
                    assert req_ev_txt and "POST" in req_ev_txt and "303" in req_ev_txt

                    # 5. Capture GBK detail, toc, and content via HTTP mode
                    for st, url in (
                        ("detail", f"{base_origin}/book/1001.html"),
                        ("toc", f"{base_origin}/book/1001.html"),
                        ("content", f"{base_origin}/book/1001/ch-1.html"),
                    ):
                        await page.click(f'[data-testid="sample-tab-{st}"]')
                        await page.select_option('[data-testid="sample-mode-select"]', "http")
                        await page.fill(f'[data-testid="sample-url-input-{st}"]', url)
                        await page.click('[data-testid="capture-sample-btn"]')
                        await page.wait_for_function(
                            f"() => document.querySelector('[data-testid=\"bound-snapshot-card-{st}\"]')?.textContent?.includes('SHA-256')"
                        )

                    # 6. Run 4-stage chain test on draft with captured keyword "星海"
                    await page.fill('[data-testid="chain-keyword-input"]', "星海")
                    await page.click('[data-testid="run-chain-test-btn"]')
                    await page.wait_for_function(
                        "() => document.querySelector('[data-testid=\"latest-test-run-ok\"]')?.textContent?.includes('四段通过')"
                    )
                    req_box = await page.text_content('[data-testid="latest-test-run-search-request"]')
                    assert req_box and "POST" in req_box and "searchkey=%D0%C7%BA%A3&type=articlename" in req_box
                    assert "gbk" in req_box

                    # 7. Save formal immutable v1 (POST+GBK with observed 303 redirect)
                    await page.click('[data-testid="save-version-btn"]')
                    await page.wait_for_selector('[data-testid="version-item-v1"]')

                    # 8. Edit draft: switch to GET+GBK and break detail selector
                    await page.select_option('[data-testid="spec-search-method"]', "GET")
                    await page.select_option('[data-testid="spec-search-request-charset"]', "gbk")
                    await page.fill('[data-testid="spec-search-url-template"]', f"{search_origin}/s.php?q={{keyword}}")
                    await page.fill('[data-testid="spec-detail-title-selector"]', ".broken-draft-selector")
                    await page.click('[data-testid="save-draft-btn"]')
                    await page.wait_for_selector('[data-testid="draft-save-notice"]')

                    # 9a. Replay formal v1 with mismatched keyword "灯塔" -> SEARCH_REQUEST_BODY_MISMATCH (search.formFields) in UI!
                    v1_option_value = await page.eval_on_selector(
                        '[data-testid="chain-target-select"]',
                        "el => Array.from(el.options).find(o => o.text.includes('v1'))?.value || ''",
                    )
                    assert v1_option_value
                    await page.select_option('[data-testid="chain-target-select"]', v1_option_value)
                    await page.fill('[data-testid="chain-keyword-input"]', "灯塔")
                    await page.click('[data-testid="run-chain-test-btn"]')
                    await page.wait_for_function(
                        "() => document.querySelector('[data-testid=\"latest-test-run-keyword\"]')?.textContent?.includes('灯塔') "
                        "&& document.querySelector('[data-testid=\"latest-test-run-ok\"]')?.textContent?.includes('失败')"
                    )
                    chain_box_txt = await page.text_content('[data-testid="latest-test-run-box"]')
                    assert chain_box_txt and "SEARCH_REQUEST_BODY_MISMATCH" in chain_box_txt
                    assert "search.formFields" in chain_box_txt

                    # 9b. Replay formal v1 with captured keyword "星海" -> PASSES!
                    await page.fill('[data-testid="chain-keyword-input"]', "星海")
                    await page.click('[data-testid="run-chain-test-btn"]')
                    await page.wait_for_function(
                        "() => document.querySelector('[data-testid=\"latest-test-run-keyword\"]')?.textContent?.includes('星海') "
                        "&& document.querySelector('[data-testid=\"latest-test-run-target\"]')?.textContent?.includes('正式版本 v1') "
                        "&& document.querySelector('[data-testid=\"latest-test-run-ok\"]')?.textContent?.includes('四段通过')"
                    )
                    replay_req_box = await page.text_content('[data-testid="latest-test-run-search-request"]')
                    assert replay_req_box and "POST" in replay_req_box
                    assert "searchkey=%D0%C7%BA%A3&type=articlename" in replay_req_box

                    # 10. Compatibility check & export on v1 (POST+GBK):
                    #     - Code Novel Reader PASSES with verificationScope=OBSERVED_REDIRECTS_VERIFIED & exports cleanly
                    #     - Legado 3 BLOCKS with ADAPTER_LEGADO_POST_FORM_UNSUPPORTED (fieldPath="search.method")
                    await page.locator('[data-testid="version-item-v1"] input[type="radio"]').check()

                    # 10a. Code Novel Reader 0.7.4 check & export on v1 (POST+GBK)
                    await page.select_option('[data-testid="export-adapter-select"]', "code-novel-reader::0.7.4")
                    await page.click('[data-testid="check-adapter-btn"]')
                    await page.wait_for_function(
                        "() => document.querySelector('[data-testid=\"adapter-check-box\"]')?.textContent?.includes('code-novel-reader') "
                        "&& document.querySelector('[data-testid=\"adapter-check-box\"]')?.textContent?.includes('通过')"
                    )
                    await page.wait_for_selector('[data-testid="adapter-check-verification-scope"]')
                    scope_txt = await page.text_content('[data-testid="adapter-check-verification-scope"]')
                    assert scope_txt and "OBSERVED_REDIRECTS_VERIFIED" in scope_txt

                    await page.click('[data-testid="export-legado-btn"]')
                    await page.wait_for_function(
                        "() => document.querySelector('[data-testid=\"export-json-preview\"]')?.textContent?.includes('chapterSelector')"
                    )
                    cnr_preview = await page.text_content('[data-testid="export-json-preview"]')
                    assert cnr_preview
                    cnr_exported = json.loads(cnr_preview)
                    assert cnr_exported["domains"] == ["book.example.test", "search.example.test"]
                    assert cnr_exported["search"]["method"] == "POST"
                    assert cnr_exported["search"]["charset"] == "gbk"
                    assert cnr_exported["search"]["form"] == {"searchkey": "{keyword}", "type": "articlename"}

                    # 10b. Legado 3.26101819 check & export on v1 (POST+GBK) -> PASSES with ADAPTER_LEGADO_POST_KEYWORD_SPLICE_WARNING at search.method
                    await page.select_option('[data-testid="export-adapter-select"]', "legado-3::3.26101819")
                    await page.click('[data-testid="check-adapter-btn"]')
                    await page.wait_for_function(
                        "() => document.querySelector('[data-testid=\"adapter-check-box\"]')?.textContent?.includes('legado-3') "
                        "&& document.querySelector('[data-testid=\"adapter-check-box\"]')?.textContent?.includes('通过')"
                    )
                    await page.wait_for_function(
                        "() => document.querySelector('[data-testid=\"adapter-check-diagnostics\"]')?.textContent?.includes('ADAPTER_LEGADO_POST_KEYWORD_SPLICE_WARNING')"
                    )
                    leg_diag_txt = await page.text_content('[data-testid="adapter-check-diagnostics"]')
                    assert leg_diag_txt and "ADAPTER_LEGADO_POST_KEYWORD_SPLICE_WARNING" in leg_diag_txt
                    assert "search.method" in leg_diag_txt
                    await page.click('[data-testid="export-legado-btn"]')
                    await page.wait_for_function(
                        "() => { const t = document.querySelector('[data-testid=\"export-json-preview\"]')?.textContent || ''; return t.includes('bookSourceUrl') && t.includes('post_303'); }"
                    )
                    leg_post_preview = await page.text_content('[data-testid="export-json-preview"]')
                    assert leg_post_preview
                    leg_post_exported = json.loads(leg_post_preview)
                    assert '"method":"POST"' in leg_post_exported[0]["searchUrl"]
                    assert '"charset":"gbk"' in leg_post_exported[0]["searchUrl"]

                    # 10c. Save GET+GBK draft as v2:
                    #      - Legado 3 PASSES & exports GET+GBK cleanly
                    #      - Code Novel Reader BLOCKS with ADAPTER_CNR_GET_CHARSET_UNSUPPORTED (fieldPath="search.charset")
                    await page.fill('[data-testid="spec-detail-title-selector"]', "#book-detail .detail-title")
                    await page.click('[data-testid="save-draft-btn"]')
                    await page.wait_for_selector('[data-testid="draft-save-notice"]')
                    await page.click('[data-testid="save-version-btn"]')
                    await page.wait_for_selector('[data-testid="version-item-v2"]')
                    await page.locator('[data-testid="version-item-v2"] input[type="radio"]').check()

                    await page.select_option('[data-testid="export-adapter-select"]', "legado-3::3.26101819")
                    await page.click('[data-testid="check-adapter-btn"]')
                    await page.wait_for_function(
                        "() => document.querySelector('[data-testid=\"adapter-check-box\"]')?.textContent?.includes('legado-3') "
                        "&& document.querySelector('[data-testid=\"adapter-check-box\"]')?.textContent?.includes('通过')"
                    )
                    await page.click('[data-testid="export-legado-btn"]')
                    await page.wait_for_function(
                        "() => document.querySelector('[data-testid=\"export-json-preview\"]')?.textContent?.includes('s.php?q={{key}}')"
                    )
                    leg_preview = await page.text_content('[data-testid="export-json-preview"]')
                    assert leg_preview
                    leg_exported = json.loads(leg_preview)
                    assert leg_exported[0]["searchUrl"] == f'{search_origin}/s.php?q={{{{key}}}},{{"charset":"gbk","type":"bin"}}'

                    await page.select_option('[data-testid="export-adapter-select"]', "code-novel-reader::0.7.4")
                    await page.click('[data-testid="check-adapter-btn"]')
                    await page.wait_for_function(
                        "() => document.querySelector('[data-testid=\"adapter-check-diagnostics\"]')?.textContent?.includes('ADAPTER_CNR_GET_CHARSET_UNSUPPORTED')"
                    )
                    diag_txt = await page.text_content('[data-testid="adapter-check-diagnostics"]')
                    assert diag_txt and "ADAPTER_CNR_GET_CHARSET_UNSUPPORTED" in diag_txt
                    assert "search.charset" in diag_txt

                    await ctx.close()
                finally:
                    await browser.close()
