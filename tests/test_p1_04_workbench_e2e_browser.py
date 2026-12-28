"""P1-04: End-to-end Playwright browser test driving the Vue 3 P1 Novel MVP Workbench."""

from __future__ import annotations

import json
from pathlib import Path
from urllib.parse import parse_qs, urlparse

import pytest
from playwright.async_api import async_playwright, expect

from local_engine.ai import MockProviderState, create_mock_provider_app
from local_engine.config import EngineConfig
from local_engine.main import create_app
from tests.helpers import (
    FIXTURES_DIR,
    REPO_ROOT,
    WEB_DIST_DIR,
    find_free_port,
    run_controlled_novel_site,
    run_static_server,
    run_uvicorn_server,
)

CHAIN_REPORT_ARTIFACT = REPO_ROOT / "tests" / "artifacts" / "p1_chain_test_report.json"
LEGADO_EXPORT_ARTIFACT = REPO_ROOT / "tests" / "artifacts" / "p1_legado_export_sample.json"


@pytest.mark.asyncio
async def test_workbench_guided_workflow_on_narrow_screen(tmp_path: Path) -> None:
    port = find_free_port()
    app = create_app(EngineConfig(
        host="127.0.0.1", port=port, data_dir=tmp_path / "guided", web_dist_dir=WEB_DIST_DIR,
    ))
    samples = (
        ("search", "/search?q=%E6%98%9F%E6%B5%B7", "search.html"),
        ("detail", "/book/1001.html", "detail.html"),
        ("toc", "/book/1001/toc.html", "toc.html"),
        ("content", "/book/1001/ch-1.html", "chapter1.html"),
    )
    with run_uvicorn_server(app, host="127.0.0.1", port=port):
        async with async_playwright() as pw:
            browser = await pw.chromium.launch(channel="chrome", headless=True)
            try:
                page = await browser.new_page(viewport={"width": 390, "height": 844}, accept_downloads=True)
                await page.goto(f"http://127.0.0.1:{port}/#/workbench")
                await page.get_by_test_id("new-project-baseurl-input").fill("fixture.example.test")
                await page.get_by_test_id("create-project-btn").click()
                await expect(page.get_by_role("heading", name="fixture.example.test")).to_be_visible()
                await expect(page.get_by_test_id("projects-panel")).to_be_hidden()
                await expect(page.get_by_test_id("run-heuristic-btn")).to_be_hidden()
                await expect(page.get_by_test_id("sample-mode-select")).to_have_value("http")
                await page.get_by_test_id("sample-mode-select").select_option("manual")
                for stage, path, filename in samples:
                    await page.get_by_test_id(f"sample-tab-{stage}").click()
                    await page.get_by_test_id(f"sample-url-input-{stage}").fill(f"https://fixture.example.test{path}")
                    await page.get_by_test_id("sample-html-textarea").fill(
                        (FIXTURES_DIR / "novel_site" / filename).read_text(encoding="utf-8")
                    )
                    await page.get_by_test_id("capture-sample-btn").click()
                    await expect(page.get_by_test_id(f"bound-snapshot-card-{stage}")).to_contain_text("SHA-256")

                await page.get_by_role("button", name="去生成规则").click()
                await expect(page.get_by_test_id("capture-sample-btn")).to_be_hidden()
                await expect(page.get_by_test_id("spec-detail-title-selector")).to_be_hidden()
                await page.get_by_text("使用 AI 辅助生成（可选）", exact=True).click()
                await expect(page.get_by_test_id("ai-provider-endpoint-input")).to_be_visible()
                await expect(page.get_by_test_id("ai-provider-timeout-input")).to_be_hidden()
                await page.get_by_text("服务名称、标识与超时", exact=True).click()
                await expect(page.get_by_test_id("ai-provider-timeout-input")).to_be_visible()
                await page.get_by_text("使用 AI 辅助生成（可选）", exact=True).click()
                await page.get_by_test_id("run-heuristic-btn").click()
                await page.locator('[data-testid^="apply-candidate-btn-"]').first.click()
                await expect(page.get_by_test_id("candidate-panel-notice")).to_contain_text("已应用")

                await page.get_by_role("button", name="去运行联测").click()
                keyword = page.get_by_test_id("chain-keyword-input")
                await expect(keyword).to_have_value("")
                await page.get_by_test_id("run-chain-test-btn").click()
                await expect(page.get_by_test_id("chain-export-error")).to_contain_text("请填写")
                await keyword.fill("星海")
                await page.get_by_test_id("workflow-step-export").click()
                await expect(keyword).to_be_hidden()
                await page.get_by_test_id("workflow-step-test").click()
                await expect(keyword).to_have_value("星海")
                await keyword.fill("灯塔")
                await page.get_by_test_id("run-chain-test-btn").click()
                await expect(page.get_by_test_id("latest-test-run-ok")).to_have_text("失败")
                await expect(page.get_by_test_id("latest-test-run-box")).to_be_focused()
                await expect(page.get_by_test_id("chain-primary-diagnostic")).to_be_visible()
                await expect(page.get_by_test_id("chain-report-details")).to_have_attribute("open", "")

                await keyword.fill("星海")
                await page.get_by_test_id("run-chain-test-btn").click()
                await expect(page.get_by_test_id("latest-test-run-ok")).to_contain_text("四段通过")
                for stage, _, _ in samples:
                    await expect(page.get_by_test_id(f"chain-stage-overview-{stage}")).to_have_text("通过")
                await expect(page.get_by_test_id("latest-test-run-assertions")).to_be_hidden()
                await page.get_by_text("查看联测明细", exact=True).click()
                await expect(page.get_by_test_id("latest-test-run-assertions")).to_be_visible()

                await page.get_by_role("button", name="去导出书源").click()
                assert await page.evaluate("document.documentElement.scrollWidth <= window.innerWidth")
                await page.get_by_test_id("save-version-btn").click()
                await expect(page.get_by_test_id("export-version-select")).to_be_visible()
                await page.get_by_test_id("workflow-step-rules").click()
                await page.get_by_text("手动编辑规则", exact=True).click()
                await page.get_by_test_id("spec-name-input").fill("修改后的草稿书源")
                await page.get_by_test_id("save-draft-btn").click()
                await expect(page.get_by_test_id("draft-save-notice")).to_be_visible()
                await page.get_by_test_id("workflow-step-export").click()
                await page.get_by_test_id("export-version-select").select_option(label="当前草稿")
                await page.get_by_test_id("export-legado-btn").click()
                await expect(page.get_by_test_id("export-output-box")).to_be_focused()
                async with page.expect_download() as download_info:
                    await page.get_by_test_id("download-legado-json-link").click()
                download = await download_info.value
                exported = json.loads((await download.path()).read_text(encoding="utf-8"))
                assert exported[0]["bookSourceName"] == "修改后的草稿书源"
                await expect(page.get_by_test_id("export-output-box")).to_contain_text("生成时的草稿")
                assert "ruleSearch" in exported[0] and "ruleContent" in exported[0]
                await expect(page.get_by_test_id("export-json-preview")).to_be_hidden()
                await page.get_by_text("查看文件详情", exact=True).click()
                await expect(page.get_by_test_id("export-json-preview")).to_be_visible()

                downloaded_bytes = (await download.path()).read_bytes()
                hosted_url = "https://files.example.test/legado.json?version=2&format=json"
                hosted_body = b"[]"

                async def serve_hosted_export(route):
                    await route.fulfill(body=hosted_body, content_type="application/json",
                                        headers={"Access-Control-Allow-Origin": "*"})

                await page.route("https://files.example.test/**", serve_hosted_export)
                await page.get_by_text("网络导入与一键导入", exact=True).click()
                await page.get_by_test_id("legado-hosted-url").fill(hosted_url)
                await page.get_by_test_id("legado-verify-hosted-url").click()
                await expect(page.get_by_role("alert").filter(has_text="托管文件和生成的书源不一致")).to_be_visible()
                await expect(page.get_by_test_id("legado-one-click-import")).to_be_hidden()
                hosted_body = downloaded_bytes
                await page.get_by_test_id("legado-verify-hosted-url").click()
                await expect(page.get_by_test_id("legado-network-url")).to_have_value(hosted_url)
                href = await page.get_by_test_id("legado-one-click-import").get_attribute("href")
                target = urlparse(href or "")
                assert (target.scheme, target.netloc, target.path) == ("legado", "import", "/bookSource")
                assert parse_qs(target.query)["src"] == [hosted_url]
                await page.get_by_test_id("legado-hosted-url").fill("http://files.example.test/legado.json")
                await expect(page.get_by_test_id("legado-one-click-import")).to_be_hidden()
                await page.get_by_test_id("legado-verify-hosted-url").click()
                await expect(page.get_by_role("alert").filter(has_text="HTTPS 文件地址")).to_be_visible()

                await page.reload()
                await expect(page.get_by_test_id("export-legado-btn")).to_be_visible()
                await expect(keyword).to_be_hidden()
                await page.get_by_test_id("workflow-step-tools").click()
                await page.get_by_test_id("workspace-tool-data").click()
                await expect(page.get_by_test_id("local-project-backup-panel")).to_be_visible()
            finally:
                await browser.close()


@pytest.mark.asyncio
async def test_p1_04_workbench_full_browser_e2e_and_restart(tmp_path: Path) -> None:
    assert (WEB_DIST_DIR / "index.html").is_file(), "Run Vue build before P1-04 browser E2E."

    novel_dir = FIXTURES_DIR / "novel_site"
    valid_spec = json.loads((FIXTURES_DIR / "specs" / "valid_novel_v1.json").read_text(encoding="utf-8"))
    data_dir = tmp_path / "e2e-data"
    downloads_dir = tmp_path / "downloads"
    downloads_dir.mkdir(parents=True, exist_ok=True)

    mock_state = MockProviderState(
        expected_api_key="sk-e2e-mock-key",
        scenario="valid",
        timeout_delay_seconds=0.8,
        valid_spec_payload=valid_spec,
    )
    mock_app = create_mock_provider_app(mock_state)
    mock_port = find_free_port()

    with run_controlled_novel_site() as (site_url, site_port), run_uvicorn_server(
        mock_app, host="127.0.0.1", port=mock_port
    ):
        # 1. Verify static Pages home & community work without engine running
        async with async_playwright() as pw:
            browser = await pw.chromium.launch(channel="chrome", headless=True)
            try:
                with run_static_server(WEB_DIST_DIR) as static_url:
                    static_page = await browser.new_page()
                    await static_page.goto(f"{static_url}/#/", wait_until="networkidle")
                    await static_page.wait_for_selector('[data-testid="local-workbench-guide"]')
                    guide_href = await static_page.get_attribute('[data-testid="local-workbench-guide-link"]', "href")
                    assert guide_href == "http://127.0.0.1:18420/#/workbench"
                    await static_page.close()

                # 2. Run full manual + heuristic + AI + controlled HTTP flow on local engine #1
                port1 = find_free_port()
                cfg1 = EngineConfig(
                    host="127.0.0.1",
                    port=port1,
                    data_dir=data_dir,
                    web_dist_dir=WEB_DIST_DIR,
                    runtime_mode="controlled_test",
                    allowed_fetch_hosts=[f"127.0.0.1:{site_port}"],
                )
                app1 = create_app(cfg1)

                with run_uvicorn_server(app1, host="127.0.0.1", port=port1):
                    ctx = await browser.new_context(accept_downloads=True)
                    await ctx.add_init_script(
                        """
                        window.__blobStats = { created: 0, revoked: 0 };
                        const origCreate = URL.createObjectURL.bind(URL);
                        const origRevoke = URL.revokeObjectURL.bind(URL);
                        URL.createObjectURL = (obj) => { window.__blobStats.created += 1; return origCreate(obj); };
                        URL.revokeObjectURL = (u) => { window.__blobStats.revoked += 1; return origRevoke(u); };
                        """
                    )
                    page = await ctx.new_page()
                    await page.goto(f"http://127.0.0.1:{port1}/#/workbench?view=all", wait_until="networkidle")
                    await page.wait_for_selector('[data-testid="capabilities-box"]')

                    # Create project
                    await page.fill('[data-testid="new-project-name-input"]', "星海小说测试站")
                    await page.fill('[data-testid="new-project-baseurl-input"]', "https://fixture.example.test")
                    await page.click('[data-testid="create-project-btn"]')
                    await page.wait_for_selector('[data-testid="active-project-workspace"]')

                    # Capture 4 controlled novel HTML samples manually
                    stage_data = [
                        ("search", "https://fixture.example.test/search?q=%E6%98%9F%E6%B5%B7", "search.html"),
                        ("detail", "https://fixture.example.test/book/1001.html", "detail.html"),
                        ("toc", "https://fixture.example.test/book/1001/toc.html", "toc.html"),
                        ("content", "https://fixture.example.test/book/1001/ch-1.html", "chapter1.html"),
                    ]
                    for st, url, fname in stage_data:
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

                    # Run heuristic analysis and apply candidate
                    await page.click('[data-testid="run-heuristic-btn"]')
                    await page.wait_for_selector('[data-testid="candidate-diff-box"]')
                    apply_btn = page.locator('[data-testid^="apply-candidate-btn-"]').first
                    await apply_btn.click()
                    await page.wait_for_function(
                        "() => document.querySelector('[data-testid=\"candidate-panel-notice\"]')?.textContent?.includes('已应用')"
                    )

                    # Edit detail title selector slightly & run stage preview + validate
                    await page.fill('[data-testid="spec-detail-title-selector"]', "#book-detail .detail-title")
                    await page.click('[data-testid="save-draft-btn"]')
                    await page.wait_for_selector('[data-testid="draft-save-notice"]')

                    await page.select_option('[data-testid="preview-stage-select"]', "detail")
                    await page.click('[data-testid="run-stage-preview-btn"]')
                    await page.wait_for_selector('[data-testid="stage-preview-extracted"]')
                    detail_preview_text = await page.text_content('[data-testid="stage-preview-extracted"]')
                    assert detail_preview_text and "星海漫游指南" in detail_preview_text

                    # Run 4-stage chain test
                    await page.fill('[data-testid="chain-keyword-input"]', "星海")
                    await page.fill('[data-testid="chain-expected-title-input"]', "星海漫游指南")
                    await page.fill('[data-testid="chain-expected-snippet-input"]', "木卫二监听站")
                    await page.click('[data-testid="run-chain-test-btn"]')
                    await page.wait_for_selector('[data-testid="latest-test-run-box"]')
                    run_ok_text = await page.text_content('[data-testid="latest-test-run-ok"]')
                    assert run_ok_text and "四段通过" in run_ok_text

                    # Save immutable version v1
                    await page.click('[data-testid="save-version-btn"]')
                    await page.wait_for_selector('[data-testid="version-item-v1"]')

                    # Edit draft spec -> old test run must become STALE
                    await page.fill('[data-testid="spec-content-title-selector"]', "h1.chapter-heading")
                    await page.click('[data-testid="save-draft-btn"]')
                    await page.wait_for_function(
                        "() => document.querySelector('[data-testid=\"project-verification-status\"]')?.textContent?.includes('需要重新联测')"
                    )
                    stale_badge = await page.text_content('[data-testid="latest-test-run-stale"]')
                    assert stale_badge and "已过期" in stale_badge

                    # Re-run chain test & save v2
                    await page.click('[data-testid="run-chain-test-btn"]')
                    await page.wait_for_function(
                        "() => document.querySelector('[data-testid=\"project-verification-status\"]')?.textContent?.includes('四段通过')"
                    )
                    await page.click('[data-testid="save-version-btn"]')
                    await page.wait_for_selector('[data-testid="version-item-v2"]')

                    # Export Legado JSON and download file
                    await page.click('[data-testid="export-legado-btn"]')
                    await page.wait_for_selector('[data-testid="download-legado-json-link"]')
                    async with page.expect_download() as download_info:
                        await page.click('[data-testid="download-legado-json-link"]')
                    download = await download_info.value
                    dl_path = downloads_dir / download.suggested_filename
                    await download.save_as(dl_path)
                    exported_payload = json.loads(dl_path.read_text(encoding="utf-8"))
                    assert isinstance(exported_payload, list) and len(exported_payload) == 1
                    assert exported_payload[0]["bookSourceName"] == "星海小说测试站"
                    assert exported_payload[0]["searchUrl"] == "https://fixture.example.test/search?q={{key}}"

                    # Persist artifacts for P1 report
                    LEGADO_EXPORT_ARTIFACT.parent.mkdir(parents=True, exist_ok=True)
                    LEGADO_EXPORT_ARTIFACT.write_text(dl_path.read_text(encoding="utf-8"), encoding="utf-8")

                    projects_api = app1.state.workbench_service.list_projects()
                    detail_api = app1.state.workbench_service.get_project_detail(projects_api[0].projectId)
                    assert detail_api.latestTestRun is not None
                    CHAIN_REPORT_ARTIFACT.write_text(
                        json.dumps(detail_api.latestTestRun.model_dump(mode="json"), ensure_ascii=False, indent=2) + "\n",
                        encoding="utf-8",
                    )

                    # Test running chain test directly on formal version v2 -> displays target + stage snapshot IDs
                    v2_id = detail_api.versions[0].versionId
                    await page.select_option('[data-testid="chain-target-select"]', v2_id)
                    await page.click('[data-testid="run-chain-test-btn"]')
                    await page.wait_for_function(
                        "() => document.querySelector('[data-testid=\"latest-test-run-target\"]')?.textContent?.includes('正式版本 v2')"
                    )
                    snap_id_text = await page.text_content('[data-testid="chain-stage-snapshot-id-content"]')
                    assert snap_id_text and len(snap_id_text.strip()) >= 8

                    # Manual OpenAI-compatible provider preview + generate + timeout degradation in browser
                    await page.click('[data-testid="ai-provider-section"] summary')
                    await page.fill('[data-testid="ai-provider-endpoint-input"]', f"http://127.0.0.1:{mock_port}")
                    await page.fill('[data-testid="ai-provider-model-input"]', "mock-novel-v1")
                    await page.fill('[data-testid="ai-provider-apikey-input"]', "sk-e2e-mock-key")
                    await page.fill('[data-testid="ai-provider-timeout-input"]', "0.35")
                    await page.click('[data-testid="save-ai-provider-btn"]')
                    await page.wait_for_function(
                        "() => document.querySelector('[data-testid=\"ai-provider-msg\"]')?.textContent?.includes('已保存')"
                    )
                    await page.click('[data-testid="validate-ai-provider-btn"]')
                    await page.wait_for_function(
                        "() => document.querySelector('[data-testid=\"ai-provider-msg\"]')?.textContent?.includes('连接成功')"
                    )

                    await page.fill('[data-testid="ai-failure-context-input"]', "验证搜索卡片选择器")
                    await page.click('[data-testid="preview-ai-payload-btn"]')
                    await page.wait_for_selector('[data-testid="ai-payload-snippet-text"]')
                    snippet_txt = await page.text_content('[data-testid="ai-payload-snippet-text"]')
                    endpoint_txt = await page.text_content('[data-testid="ai-payload-endpoint-text"]')
                    spec_txt = await page.text_content('[data-testid="ai-payload-spec-text"]')
                    context_txt = await page.text_content('[data-testid="ai-payload-context-text"]')
                    assert snippet_txt and "星海漫游指南" in snippet_txt
                    assert endpoint_txt and f"127.0.0.1:{mock_port}" in endpoint_txt
                    assert spec_txt and "fixture.example.test" in spec_txt
                    assert context_txt and "验证搜索卡片选择器" in context_txt

                    await page.click('[data-testid="confirm-send-ai-btn"]')
                    await page.wait_for_function(
                        "() => document.querySelector('[data-testid=\"candidate-panel-notice\"]')?.textContent?.includes('mock-novel-v1')"
                    )

                    # Simulate AI timeout in browser -> manual export still works
                    mock_state.scenario = "timeout"
                    await page.click('[data-testid="confirm-send-ai-btn"]')
                    await page.wait_for_function(
                        "() => document.querySelector('[data-testid=\"candidate-panel-error\"]')?.textContent?.includes('AI_TIMEOUT')"
                    )

                    # Controlled HTTP live capture in UI
                    await page.click('[data-testid="sample-tab-search"]')
                    await page.select_option('[data-testid="sample-mode-select"]', "http")
                    await page.fill('[data-testid="sample-url-input-search"]', f"{site_url}/search?q=%E6%98%9F%E6%B5%B7")
                    await page.click('[data-testid="capture-sample-btn"]')
                    await page.wait_for_function(
                        "() => document.querySelector('[data-testid=\"bound-snapshot-card-search\"]')?.textContent?.includes('http')"
                    )

                    # Regression 3: Switch from exported Project A -> empty Project B, verify Blob URL revoked & no state leak,
                    # plus fast consecutive switch (delayed Project A response ignored in favor of Project B).
                    project_a_id = detail_api.project.projectId
                    blob_before_switch = await page.evaluate("() => window.__blobStats")
                    assert blob_before_switch["created"] >= 1

                    await page.fill('[data-testid="new-project-name-input"]', "空白对比项目")
                    await page.fill('[data-testid="new-project-baseurl-input"]', "https://empty.example.test")
                    await page.click('[data-testid="create-project-btn"]')
                    await page.wait_for_function(
                        "() => document.querySelector('[data-testid=\"active-project-header\"]')?.textContent?.includes('空白对比项目')"
                    )
                    assert await page.query_selector('[data-testid="export-output-box"]') is None
                    assert await page.query_selector('[data-testid="ai-payload-preview-box"]') is None
                    blob_after_switch = await page.evaluate("() => window.__blobStats")
                    assert blob_after_switch["revoked"] >= 1

                    projects_list = app1.state.workbench_service.list_projects()
                    project_b_id = [p.projectId for p in projects_list if p.name == "空白对比项目"][0]

                    import asyncio as _asyncio

                    async def _delay_project_a(route):
                        await _asyncio.sleep(0.7)
                        await route.continue_()

                    await page.route(f"**/api/v1/projects/{project_a_id}", _delay_project_a)
                    await page.click(f'[data-testid="select-project-btn-{project_a_id}"]')
                    await page.click(f'[data-testid="select-project-btn-{project_b_id}"]')
                    await page.wait_for_timeout(1000)
                    final_header = await page.text_content('[data-testid="active-project-header"]')
                    assert final_header and "空白对比项目" in final_header
                    assert await page.query_selector('[data-testid="export-output-box"]') is None

                    await ctx.close()

                # 3. Restart engine on same data_dir & confirm browser reopens project and historical versions
                port2 = find_free_port()
                cfg2 = EngineConfig(
                    host="127.0.0.1",
                    port=port2,
                    data_dir=data_dir,
                    web_dist_dir=WEB_DIST_DIR,
                )
                app2 = create_app(cfg2)
                with run_uvicorn_server(app2, host="127.0.0.1", port=port2):
                    page2 = await browser.new_page()
                    await page2.goto(f"http://127.0.0.1:{port2}/#/workbench?view=all", wait_until="networkidle")
                    await page2.wait_for_selector('[data-testid="projects-panel"]')
                    proj_a_btn = page2.locator('[data-testid^="select-project-btn-"]', has_text="星海小说测试站")
                    await proj_a_btn.click()
                    await page2.wait_for_selector('[data-testid="version-item-v2"]')
                    await page2.wait_for_selector('[data-testid="version-item-v1"]')
                    header_txt = await page2.text_content('[data-testid="active-project-header"]')
                    assert header_txt and "星海小说测试站" in header_txt
                    await page2.close()
            finally:
                await browser.close()
