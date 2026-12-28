"""Roadmap Item 4 Batch 2: Playwright browser E2E for XPath, JSONPath, Regex workbench flow & immutable replay."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from playwright.async_api import async_playwright

from local_engine.config import EngineConfig
from local_engine.main import create_app
from tests.helpers import WEB_DIST_DIR, find_free_port, run_uvicorn_server
from tests.test_roadmap4_batch2_xpath_jsonpath_regex import _hybrid_stage_samples


@pytest.mark.asyncio
async def test_r4_b2_workbench_xpath_jsonpath_regex_e2e(tmp_path: Path) -> None:
    assert (WEB_DIST_DIR / "index.html").is_file(), "Run Vue build before Batch 2 browser E2E."

    samples = _hybrid_stage_samples("https://fixture.example.test")
    data_dir = tmp_path / "r4-b2-e2e-data"
    port = find_free_port()
    app = create_app(
        EngineConfig(
            host="127.0.0.1",
            port=port,
            data_dir=data_dir,
            web_dist_dir=WEB_DIST_DIR,
        )
    )

    with run_uvicorn_server(app, host="127.0.0.1", port=port):
        async with async_playwright() as pw:
            browser = await pw.chromium.launch(channel="chrome", headless=True)
            try:
                ctx = await browser.new_context(accept_downloads=True)
                page = await ctx.new_page()
                await page.goto(f"http://127.0.0.1:{port}/#/workbench?view=all", wait_until="networkidle")
                await page.wait_for_selector('[data-testid="capabilities-box"]')

                # 1. Create project
                await page.fill('[data-testid="new-project-name-input"]', "Batch2混合规则工作台")
                await page.fill('[data-testid="new-project-baseurl-input"]', "https://fixture.example.test")
                await page.click('[data-testid="create-project-btn"]')
                await page.wait_for_selector('[data-testid="active-project-workspace"]')

                # 2. Enter JSON search sample & HTML detail/toc/content samples via UI
                await page.click('[data-testid="sample-tab-search"]')
                await page.select_option('[data-testid="sample-mode-select"]', "manual")
                await page.select_option('[data-testid="sample-format-select"]', "json")
                await page.fill('[data-testid="sample-url-input-search"]', samples["search"].pageUrl)
                await page.fill('[data-testid="sample-html-textarea"]', samples["search"].html)
                await page.click('[data-testid="capture-sample-btn"]')
                await page.wait_for_selector('[data-testid="sample-capture-notice"]')
                assert (await page.text_content('[data-testid="bound-snapshot-format-search"]')) == "json"

                for st in ("detail", "toc", "content"):
                    await page.click(f'[data-testid="sample-tab-{st}"]')
                    await page.select_option('[data-testid="sample-format-select"]', "html")
                    await page.fill(f'[data-testid="sample-url-input-{st}"]', samples[st].pageUrl)
                    await page.fill('[data-testid="sample-html-textarea"]', samples[st].html)
                    await page.click('[data-testid="capture-sample-btn"]')
                    await page.wait_for_selector('[data-testid="sample-capture-notice"]')

                # 3. Edit mixed JSONPath (search), XPath+Regex (detail, content), CSS (toc) rules in UI
                await page.fill('[data-testid="spec-search-url-template"]', "https://fixture.example.test/api/search?q={keyword}")
                await page.select_option('[data-testid="spec-search-list-rule-type"]', "jsonpath")
                await page.fill('[data-testid="spec-search-list-selector"]', "$.data.books[*]")
                await page.select_option('[data-testid="spec-search-title-rule-type"]', "jsonpath")
                await page.fill('[data-testid="spec-search-title-selector"]', "$.name")
                await page.fill('[data-testid="spec-search-title-regex-pattern"]', "^《(.+)》$")
                await page.fill('[data-testid="spec-search-title-regex-group"]', "1")
                await page.select_option('[data-testid="spec-search-bookurl-rule-type"]', "jsonpath")
                await page.fill('[data-testid="spec-search-bookurl-selector"]', "$.url")

                # Deliberate regex mismatch on detail.title to verify fieldPath diagnostic in stage preview
                await page.select_option('[data-testid="spec-detail-title-rule-type"]', "xpath")
                await page.fill('[data-testid="spec-detail-title-selector"]', "//div[@id='book-detail']/h1[@class='detail-title']")
                await page.fill('[data-testid="spec-detail-title-regex-pattern"]', "^不存在：(.+)$")
                await page.fill('[data-testid="spec-detail-title-regex-group"]', "1")
                await page.fill('[data-testid="spec-detail-tocurl-selector"]', "")

                # Keep toc CSS
                await page.fill('[data-testid="spec-toc-list-selector"]', "#chapter-list > li > a")
                await page.select_option('[data-testid="spec-toc-title-scope"]', "self")
                await page.select_option('[data-testid="spec-toc-chapterurl-scope"]', "self")

                # XPath + Regex on content.body, CSS on content.title
                await page.select_option('[data-testid="spec-content-body-rule-type"]', "xpath")
                await page.fill('[data-testid="spec-content-body-selector"]', "//div[@id='chapter-content']")
                await page.fill('[data-testid="spec-content-body-regex-pattern"]', "^([\\s\\S]+?)\\n\\[广告\\]")
                await page.fill('[data-testid="spec-content-body-regex-group"]', "1")
                await page.fill('[data-testid="spec-content-title-selector"]', "#chapter .chapter-heading")

                # Preview broken detail regex -> assert fieldPath diagnostic
                await page.select_option('[data-testid="preview-stage-select"]', "detail")
                await page.click('[data-testid="run-stage-preview-btn"]')
                await page.wait_for_selector('[data-testid="stage-preview-diagnostic-item"]')
                diag_text = await page.text_content('[data-testid="stage-preview-result"]')
                assert diag_text and "detail.title" in diag_text and "REGEX_NO_MATCH" in diag_text

                # Fix detail regex & preview search JSONPath + detail XPath -> Save draft
                await page.fill('[data-testid="spec-detail-title-regex-pattern"]', "^书名：(.+)$")
                await page.click('[data-testid="run-stage-preview-btn"]')
                await page.wait_for_function(
                    """() => {
                        const el = document.querySelector('[data-testid="stage-preview-extracted"]');
                        return el && el.textContent && el.textContent.includes('星海归途');
                    }"""
                )

                await page.select_option('[data-testid="preview-stage-select"]', "search")
                await page.click('[data-testid="run-stage-preview-btn"]')
                await page.wait_for_function(
                    """() => {
                        const el = document.querySelector('[data-testid="stage-preview-extracted"]');
                        return el && el.textContent && el.textContent.includes('星海归途');
                    }"""
                )

                await page.click('[data-testid="save-draft-btn"]')
                await page.wait_for_selector('[data-testid="draft-save-notice"]')

                # 4. Run Debug Inspector on JSON search stage -> verify format + JSON empty DOM notice
                await page.select_option('[data-testid="debug-stage-select"]', "search")
                await page.click('[data-testid="run-stage-debug-btn"]')
                await page.wait_for_selector('[data-testid="stage-debug-result-box"]')
                assert (await page.text_content('[data-testid="debug-snapshot-format"]')) == "json"
                dom_text = await page.text_content('[data-testid="html-dom-tree"]')
                assert dom_text and "JSON 样本无 HTML DOM 树" in dom_text
                hits_text = await page.text_content('[data-testid="field-hits-table"]')
                assert hits_text and "jsonpath" in hits_text

                # 5. Run 4-stage chain test -> save immutable formal v1
                await page.get_by_test_id("chain-keyword-input").fill("星海")
                await page.click('[data-testid="run-chain-test-btn"]')
                await page.wait_for_selector('[data-testid="latest-test-run-box"]')
                run_notice = await page.text_content('[data-testid="chain-export-notice"]')
                assert run_notice and "通过" in run_notice

                await page.click('[data-testid="save-version-btn"]')
                await page.wait_for_function(
                    """() => {
                        const sel = document.querySelector('[data-testid="chain-target-select"]');
                        return sel && Array.from(sel.options).some(o => o.value && o.textContent.includes('v1'));
                    }"""
                )

                # 6. Mutate draft to broken selector & save draft -> replay formal v1 & verify pass
                await page.fill('[data-testid="spec-detail-title-selector"]', "//div[@id='broken-draft']")
                await page.click('[data-testid="save-draft-btn"]')
                await page.wait_for_selector('[data-testid="draft-save-notice"]')

                # Select formal v1 option
                v1_value = await page.evaluate(
                    """() => {
                        const sel = document.querySelector('[data-testid="chain-target-select"]');
                        const opt = Array.from(sel.options).find(o => o.textContent && o.textContent.includes('v1'));
                        return opt ? opt.value : '';
                    }"""
                )
                assert v1_value
                await page.select_option('[data-testid="chain-target-select"]', v1_value)
                await page.click('[data-testid="run-chain-test-btn"]')
                await page.wait_for_function(
                    """() => {
                        const box = document.querySelector('[data-testid="latest-test-run-box"]');
                        return box && box.textContent && box.textContent.includes('正式版本 v1') && box.textContent.includes('四段通过');
                    }"""
                )

                # 7. Check & export Legado 3.26101819 (passes) vs Code Novel Reader 0.7.4 (blocked with fieldPath)
                await page.select_option('[data-testid="export-adapter-select"]', "legado-3::3.26101819")
                await page.click('[data-testid="check-adapter-btn"]')
                await page.wait_for_selector('[data-testid="adapter-check-box"]')
                assert "通过" in (await page.text_content('[data-testid="adapter-check-box"]') or "")

                await page.click('[data-testid="export-legado-btn"]')
                await page.wait_for_selector('[data-testid="chain-export-notice"]')

                await page.select_option('[data-testid="export-adapter-select"]', "code-novel-reader::0.7.4")
                await page.click('[data-testid="check-adapter-btn"]')
                await page.wait_for_selector('[data-testid="adapter-check-diagnostics"]')
                cnr_diag = await page.text_content('[data-testid="adapter-check-diagnostics"]')
                assert cnr_diag and "ADAPTER_CNR_JSONPATH_UNSUPPORTED" in cnr_diag
                assert "search.listRuleType" in cnr_diag
            finally:
                await browser.close()
