"""P3-04: End-to-end Playwright Chrome verification of task bindings, review/repair preview, diff/retest, XSS safety, apply, rollback, and usage audit."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from playwright.async_api import async_playwright

from local_engine.ai import MockProviderState, create_mock_provider_app
from local_engine.config import EngineConfig
from local_engine.main import create_app
from tests.helpers import FIXTURES_DIR, WEB_DIST_DIR, find_free_port, run_uvicorn_server


@pytest.mark.asyncio
async def test_p3_04_workbench_review_repair_apply_rollback_and_xss_safety(tmp_path: Path) -> None:
    assert (WEB_DIST_DIR / "index.html").is_file(), "Run Vue build before P3-04 browser E2E."

    novel_dir = FIXTURES_DIR / "novel_site"
    valid_spec = json.loads((FIXTURES_DIR / "specs" / "valid_novel_v1.json").read_text(encoding="utf-8"))

    rev_secret = "sk-e2e-rev-secret-777"
    rep_secret = "sk-e2e-rep-secret-888"
    rev_state = MockProviderState(
        expected_api_key=rev_secret,
        models=["mock-review-v1"],
        repair_scenario="repair_xss_output",
    )
    rep_state = MockProviderState(
        expected_api_key=rep_secret,
        models=["mock-repair-v1"],
        repair_scenario="repair_xss_output",
    )
    rev_port = find_free_port()
    rep_port = find_free_port()

    port = find_free_port()
    app = create_app(
        EngineConfig(
            host="127.0.0.1",
            port=port,
            data_dir=tmp_path / "p3-e2e-data",
            web_dist_dir=WEB_DIST_DIR,
        )
    )

    with (
        run_uvicorn_server(create_mock_provider_app(rev_state), host="127.0.0.1", port=rev_port),
        run_uvicorn_server(create_mock_provider_app(rep_state), host="127.0.0.1", port=rep_port),
        run_uvicorn_server(app, host="127.0.0.1", port=port),
    ):
        async with async_playwright() as pw:
            browser = await pw.chromium.launch(channel="chrome", headless=True)
            try:
                ctx = await browser.new_context()
                page = await ctx.new_page()
                await page.goto(f"http://127.0.0.1:{port}/#/workbench?view=all", wait_until="networkidle")
                await page.wait_for_selector('[data-testid="capabilities-box"]')

                # Create project
                await page.fill('[data-testid="new-project-name-input"]', "P3 闭环修复站")
                await page.fill('[data-testid="new-project-baseurl-input"]', "https://fixture.example.test")
                await page.click('[data-testid="create-project-btn"]')
                await page.wait_for_selector('[data-testid="active-project-workspace"]')

                # Open AI Provider section and register 2 providers + bind review & repair independently
                await page.locator('[data-testid="ai-provider-section"] > summary').click()

                await page.fill('[data-testid="ai-provider-id-input"]', "prov-rev")
                await page.fill('[data-testid="ai-provider-name-input"]', "Review Provider")
                await page.fill('[data-testid="ai-provider-endpoint-input"]', f"http://127.0.0.1:{rev_port}")
                await page.fill('[data-testid="ai-provider-model-input"]', "mock-review-v1")
                await page.fill('[data-testid="ai-provider-apikey-input"]', rev_secret)
                await page.click('[data-testid="save-ai-provider-btn"]')
                await page.wait_for_function(
                    "() => document.querySelector('[data-testid=\"ai-providers-list\"]')?.textContent?.includes('prov-rev')"
                )

                await page.fill('[data-testid="ai-provider-id-input"]', "prov-rep")
                await page.fill('[data-testid="ai-provider-name-input"]', "Repair Provider")
                await page.fill('[data-testid="ai-provider-endpoint-input"]', f"http://127.0.0.1:{rep_port}")
                await page.fill('[data-testid="ai-provider-model-input"]', "mock-repair-v1")
                await page.fill('[data-testid="ai-provider-apikey-input"]', rep_secret)
                await page.click('[data-testid="save-ai-provider-btn"]')
                await page.wait_for_function(
                    "() => document.querySelector('[data-testid=\"ai-providers-list\"]')?.textContent?.includes('prov-rep')"
                )

                await page.select_option('[data-testid="binding-provider-rule_review"]', "prov-rev")
                await page.fill('[data-testid="binding-model-rule_review"]', "mock-review-v1")
                await page.click('[data-testid="save-binding-btn-rule_review"]')
                await page.wait_for_function(
                    "() => document.querySelector('[data-testid=\"ai-bindings-list\"]')?.textContent?.includes('rule_review')"
                )

                await page.select_option('[data-testid="binding-provider-rule_repair"]', "prov-rep")
                await page.fill('[data-testid="binding-model-rule_repair"]', "mock-repair-v1")
                await page.click('[data-testid="save-binding-btn-rule_repair"]')
                await page.wait_for_function(
                    "() => document.querySelector('[data-testid=\"ai-bindings-list\"]')?.textContent?.includes('mock-repair-v1')"
                )

                # Upload 4 baseline samples & configure rules to match novel_site
                for st, url, fname in (
                    ("search", "https://fixture.example.test/search?q=%E6%98%9F%E6%B5%B7", "search.html"),
                    ("detail", "https://fixture.example.test/book/1001.html", "detail.html"),
                    ("toc", "https://fixture.example.test/book/1001/toc.html", "toc.html"),
                    ("content", "https://fixture.example.test/book/1001/ch-1.html", "chapter1.html"),
                ):
                    await page.click(f'[data-testid="sample-tab-{st}"]')
                    await page.fill(f'[data-testid="sample-url-input-{st}"]', url)
                    await page.fill('[data-testid="sample-html-textarea"]', (novel_dir / fname).read_text(encoding="utf-8"))
                    await page.click('[data-testid="capture-sample-btn"]')
                    await page.wait_for_function(
                        f"() => document.querySelector('[data-testid=\"bound-snapshot-card-{st}\"]')?.textContent?.includes('SHA-256')"
                    )

                await page.fill('[data-testid="spec-search-list-selector"]', "#search-results .book-card")
                await page.fill('[data-testid="spec-search-title-selector"]', ".book-title a")
                await page.fill('[data-testid="spec-detail-title-selector"]', "#book-detail .detail-title")
                await page.fill('[data-testid="spec-detail-tocurl-selector"]', "#book-detail a.toc-entry")
                await page.fill('[data-testid="spec-content-title-selector"]', "#chapter .chapter-heading")
                await page.click('[data-testid="save-draft-btn"]')
                await page.wait_for_selector('[data-testid="draft-save-notice"]')

                # Run 4-stage chain test -> pass -> save v1
                await page.get_by_test_id("chain-keyword-input").fill("星海")
                await page.click('[data-testid="run-chain-test-btn"]')
                await page.wait_for_function(
                    "() => document.querySelector('[data-testid=\"latest-test-run-ok\"]')?.textContent?.includes('四段通过')"
                )
                await page.click('[data-testid="save-version-btn"]')
                await page.wait_for_selector('[data-testid="version-item-v1"]')

                # Replace TOC with changed DOM -> chain test fails
                await page.click('[data-testid="sample-tab-toc"]')
                await page.fill('[data-testid="sample-url-input-toc"]', "https://fixture.example.test/book/1001/toc.html")
                await page.fill('[data-testid="sample-html-textarea"]', (novel_dir / "toc_changed.html").read_text(encoding="utf-8"))
                await page.click('[data-testid="capture-sample-btn"]')
                await page.wait_for_selector('[data-testid="sample-capture-notice"]')

                await page.click('[data-testid="run-chain-test-btn"]')
                await page.wait_for_function(
                    "() => document.querySelector('[data-testid=\"latest-test-run-ok\"]')?.textContent?.trim() === '失败'"
                )

                # Trigger AI review from failed chain test -> preview -> submit -> SSE completes
                await page.click('[data-testid="trigger-review-from-chain-btn"]')
                await page.click('[data-testid="preview-repair-payload-btn"]')
                await page.wait_for_selector('[data-testid="repair-payload-preview-box"]')
                assert (await page.text_content('[data-testid="repair-payload-model"]') or "").strip() == "mock-review-v1"

                await page.click('[data-testid="confirm-send-repair-job-btn"]')
                await page.wait_for_function(
                    "() => document.querySelector('[data-testid=\"repairs-list\"]')?.textContent?.includes('模型审查')"
                )

                # Trigger AI repair from failed chain test -> preview -> submit -> SSE completes
                await page.click('[data-testid="trigger-repair-from-chain-btn"]')
                await page.click('[data-testid="preview-repair-payload-btn"]')
                await page.wait_for_selector('[data-testid="repair-payload-preview-box"]')
                assert (await page.text_content('[data-testid="repair-payload-model"]') or "").strip() == "mock-repair-v1"

                await page.click('[data-testid="confirm-send-repair-job-btn"]')
                await page.wait_for_function(
                    "() => document.querySelector('[data-testid=\"repairs-list\"]')?.textContent?.includes('规则修复候选')"
                )

                # Verify XSS payloads in review/repair rationale & uncertainties did NOT execute
                xss_val = await page.evaluate("() => window.__repair_xss ?? null")
                assert xss_val is None

                # Verify diff, snapshot IDs, and retest passed are rendered, then click Apply -> v2
                repairs_text = await page.text_content('[data-testid="repairs-list"]') or ""
                assert "toc.listSelector" in repairs_text
                assert "四段通过" in repairs_text

                apply_btn = page.locator('[data-testid^="apply-repair-btn-"]').first
                await apply_btn.click()
                await page.wait_for_selector('[data-testid="version-item-v2"]')

                # Rollback to v1 -> v3 created with [回滚自 v1]
                await page.click('[data-testid="rollback-version-btn-v1"]')
                await page.wait_for_selector('[data-testid="version-item-v3"]')
                v3_text = await page.text_content('[data-testid="version-item-v3"]') or ""
                assert "rollback" in v3_text and "回滚自 v1" in v3_text

                # Verify ModelCall audit table & zero API keys exposed in DOM
                await page.click('[data-testid="refresh-model-calls-btn"]')
                await page.wait_for_selector('[data-testid="model-calls-table"]')
                body_text = await page.evaluate("() => document.body.innerText")
                assert rev_secret not in body_text and rep_secret not in body_text

                await ctx.close()
            finally:
                await browser.close()


@pytest.mark.asyncio
async def test_p3_04_debug_v1_failure_preserves_version_context_and_shows_apply_limitation(tmp_path: Path) -> None:
    """Chrome E2E: formal version v1 fails while current draft passes; initiating repair from v1 debug uses v1 & explains apply restriction."""
    assert (WEB_DIST_DIR / "index.html").is_file(), "Run Vue build before P3-04 browser E2E."

    novel_dir = FIXTURES_DIR / "novel_site"
    rep_secret = "sk-e2e-v1-rep-secret"
    rep_state = MockProviderState(expected_api_key=rep_secret, models=["mock-repair-v1"])
    rep_port = find_free_port()
    port = find_free_port()
    app = create_app(
        EngineConfig(
            host="127.0.0.1",
            port=port,
            data_dir=tmp_path / "p3-e2e-v1-data",
            web_dist_dir=WEB_DIST_DIR,
        )
    )

    with (
        run_uvicorn_server(create_mock_provider_app(rep_state), host="127.0.0.1", port=rep_port),
        run_uvicorn_server(app, host="127.0.0.1", port=port),
    ):
        async with async_playwright() as pw:
            browser = await pw.chromium.launch(channel="chrome", headless=True)
            try:
                ctx = await browser.new_context()
                page = await ctx.new_page()
                await page.goto(f"http://127.0.0.1:{port}/#/workbench?view=all", wait_until="networkidle")
                await page.wait_for_selector('[data-testid="capabilities-box"]')

                await page.fill('[data-testid="new-project-name-input"]', "P3 v1 上下文回归")
                await page.fill('[data-testid="new-project-baseurl-input"]', "https://fixture.example.test")
                await page.click('[data-testid="create-project-btn"]')
                await page.wait_for_selector('[data-testid="active-project-workspace"]')

                # Configure rule_repair provider
                await page.locator('[data-testid="ai-provider-section"] > summary').click()
                await page.fill('[data-testid="ai-provider-id-input"]', "prov-v1-rep")
                await page.fill('[data-testid="ai-provider-name-input"]', "V1 Repair Provider")
                await page.fill('[data-testid="ai-provider-endpoint-input"]', f"http://127.0.0.1:{rep_port}")
                await page.fill('[data-testid="ai-provider-model-input"]', "mock-repair-v1")
                await page.fill('[data-testid="ai-provider-apikey-input"]', rep_secret)
                await page.click('[data-testid="save-ai-provider-btn"]')
                await page.wait_for_function(
                    "() => document.querySelector('[data-testid=\"ai-providers-list\"]')?.textContent?.includes('prov-v1-rep')"
                )
                await page.select_option('[data-testid="binding-provider-rule_repair"]', "prov-v1-rep")
                await page.fill('[data-testid="binding-model-rule_repair"]', "mock-repair-v1")
                await page.click('[data-testid="save-binding-btn-rule_repair"]')
                await page.wait_for_function(
                    "() => document.querySelector('[data-testid=\"ai-bindings-list\"]')?.textContent?.includes('rule_repair')"
                )

                # Capture 4 samples where TOC already uses toc_changed.html -> old toc selector in v1 will fail!
                for st, url, fname in (
                    ("search", "https://fixture.example.test/search?q=%E6%98%9F%E6%B5%B7", "search.html"),
                    ("detail", "https://fixture.example.test/book/1001.html", "detail.html"),
                    ("toc", "https://fixture.example.test/book/1001/toc.html", "toc_changed.html"),
                    ("content", "https://fixture.example.test/book/1001/ch-1.html", "chapter1.html"),
                ):
                    await page.click(f'[data-testid="sample-tab-{st}"]')
                    await page.fill(f'[data-testid="sample-url-input-{st}"]', url)
                    await page.fill('[data-testid="sample-html-textarea"]', (novel_dir / fname).read_text(encoding="utf-8"))
                    await page.click('[data-testid="capture-sample-btn"]')
                    await page.wait_for_function(
                        f"() => document.querySelector('[data-testid=\"bound-snapshot-card-{st}\"]')?.textContent?.includes('SHA-256')"
                    )

                await page.fill('[data-testid="spec-search-list-selector"]', "#search-results .book-card")
                await page.fill('[data-testid="spec-search-title-selector"]', ".book-title a")
                await page.fill('[data-testid="spec-detail-title-selector"]', "#book-detail .detail-title")
                await page.fill('[data-testid="spec-detail-tocurl-selector"]', "#book-detail a.toc-entry")
                await page.fill('[data-testid="spec-content-title-selector"]', "#chapter .chapter-heading")
                await page.click('[data-testid="save-draft-btn"]')
                await page.wait_for_selector('[data-testid="draft-save-notice"]')

                # Run chain test on broken draft to capture v1_toc_snap_id from UI, then save formal version v1
                await page.get_by_test_id("chain-keyword-input").fill("星海")
                await page.click('[data-testid="run-chain-test-btn"]')
                await page.wait_for_function(
                    "() => document.querySelector('[data-testid=\"latest-test-run-ok\"]')?.textContent?.trim() === '失败'"
                )
                v1_toc_snap_id = (await page.text_content('[data-testid="chain-stage-snapshot-id-toc"]') or "").strip()
                assert v1_toc_snap_id

                await page.click('[data-testid="save-version-btn"]')
                await page.wait_for_selector('[data-testid="version-item-v1"]')
                v1_value = await page.locator('[data-testid="debug-target-select"] option').nth(1).get_attribute("value")
                assert v1_value and v1_value != "draft"

                # Update CURRENT DRAFT with original toc.html snapshot & passing selector so CURRENT DRAFT PASSES stage debug
                await page.click('[data-testid="sample-tab-toc"]')
                await page.fill('[data-testid="sample-url-input-toc"]', "https://fixture.example.test/book/1001/toc.html")
                await page.fill('[data-testid="sample-html-textarea"]', (novel_dir / "toc.html").read_text(encoding="utf-8"))
                await page.click('[data-testid="capture-sample-btn"]')
                await page.wait_for_function(
                    "() => document.querySelector('[data-testid=\"project-revision-badge\"]')?.textContent?.trim() === '8'"
                )

                await page.select_option('[data-testid="debug-target-select"]', "draft")
                await page.select_option('[data-testid="debug-stage-select"]', "toc")
                await page.click('[data-testid="run-stage-debug-btn"]')
                await page.wait_for_function(
                    "() => document.querySelector('[data-testid=\"stage-debug-result-box\"]')?.textContent?.includes('结果：通过')"
                )
                draft_snap_id = (await page.text_content('[data-testid="debug-snapshot-id"]') or "").strip()
                assert draft_snap_id != v1_toc_snap_id

                # Switch Debug Inspector back to formal version v1 -> FAILS on v1's bound snapshot!
                await page.select_option('[data-testid="debug-target-select"]', v1_value)
                await page.select_option('[data-testid="debug-stage-select"]', "toc")
                await page.click('[data-testid="run-stage-debug-btn"]')
                await page.wait_for_function(
                    "() => document.querySelector('[data-testid=\"debug-target-info\"]')?.textContent?.includes('正式版本 v1') && "
                    "document.querySelector('[data-testid=\"stage-debug-result-box\"]')?.textContent?.includes('结果：失败')"
                )
                debug_snap_id = (await page.text_content('[data-testid="debug-snapshot-id"]') or "").strip()
                assert debug_snap_id == v1_toc_snap_id

                # Click Initiate AI Repair directly from v1's failed stage-debug result
                await page.click('[data-testid="trigger-repair-from-debug-btn"]')
                banner_text = await page.text_content('[data-testid="repair-target-context-banner"]') or ""
                assert "正式版本 v1" in banner_text
                assert debug_snap_id in banner_text

                # Preview payload -> MUST use v1's failing selector & v1's bound toc_changed snapshot, NOT passing draft!
                await page.click('[data-testid="preview-repair-payload-btn"]')
                await page.wait_for_selector('[data-testid="repair-payload-preview-box"]')
                base_target_text = await page.text_content('[data-testid="repair-payload-base-target"]') or ""
                rule_fields_text = await page.text_content('[data-testid="repair-preview-rule-fields"]') or ""
                snippets_text = await page.text_content('[data-testid="repair-preview-snippets"]') or ""
                restriction_preview_text = await page.text_content('[data-testid="repair-apply-restriction-notice"]') or ""
                assert "正式版本 v1" in base_target_text
                assert "#chapter-list > li > a" in rule_fields_text
                assert v1_toc_snap_id in snippets_text
                assert "catalog-panel" in snippets_text
                assert draft_snap_id not in snippets_text
                assert "REPAIR_DRAFT_DIVERGED_FROM_VERSION" in restriction_preview_text
                assert "偏离正式版本 v1" in restriction_preview_text

                # Submit repair -> executes against v1 & v1's snapshot, retest passes, UI disables Apply and shows actual limitation!
                await page.click('[data-testid="confirm-send-repair-job-btn"]')
                await page.wait_for_function(
                    "() => document.querySelector('[data-testid=\"repairs-list\"]')?.textContent?.includes('REVIEW_REQUIRED')"
                )
                repairs_text = await page.text_content('[data-testid="repairs-list"]') or ""
                assert "正式版本 v1" in repairs_text
                assert v1_toc_snap_id in repairs_text
                assert "绑定快照复测=通过" in repairs_text
                card_restriction = await page.text_content('[data-testid="repair-card-apply-restriction"]') or ""
                assert "REPAIR_DRAFT_DIVERGED_FROM_VERSION" in card_restriction
                apply_btn = page.locator('[data-testid^="apply-repair-btn-"]').first
                assert await apply_btn.is_disabled() is True

                # Verify passing draft and v1 remained untouched
                assert await page.input_value('[data-testid="spec-toc-list-selector"]') == "#chapter-list > li > a"
                assert rep_state.last_requests[-1]["payload"]["ruleFields"]["toc"]["listSelector"] == "#chapter-list > li > a"
                assert rep_state.last_requests[-1]["payload"]["sampleSnippets"][0]["snapshotId"] == v1_toc_snap_id

                await ctx.close()
            finally:
                await browser.close()
