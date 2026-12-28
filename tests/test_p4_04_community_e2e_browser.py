"""P4-04: Playwright browser E2E for static community browse/download, corruption isolation, import, v2 diff, and submission package."""

from __future__ import annotations

import json
import shutil
import zipfile
from pathlib import Path
from urllib.parse import parse_qs, urlparse

import pytest
from playwright.async_api import async_playwright, expect

from core.community import build_community_catalog, validate_community_directory
from local_engine.config import EngineConfig
from local_engine.main import create_app
from tests.helpers import (
    FIXTURES_DIR,
    REPO_ROOT,
    WEB_DIST_DIR,
    WEB_SUBPATH_DIST_DIR,
    find_free_port,
    run_static_server,
    run_uvicorn_server,
)


@pytest.mark.asyncio
async def test_public_legado_import_link_preserves_pages_subpath(tmp_path: Path) -> None:
    with run_static_server(WEB_SUBPATH_DIST_DIR, mount_prefix="/booksource-studio", tls_cert_dir=tmp_path) as base_url:
        async with async_playwright() as pw:
            browser = await pw.chromium.launch(channel="chrome", headless=True)
            try:
                page = await browser.new_page(ignore_https_errors=True)
                await page.goto(f"{base_url}/#/community")
                entry = page.locator('[data-entry-id="fixture-novel-site"]')
                await entry.get_by_text("网络导入与一键导入", exact=True).click()
                await entry.get_by_test_id("legado-verify-published-url").click()
                url = f"{base_url}/community/downloads/fixture-novel-site/r1/legado-3-3.26101819.json"
                await expect(entry.get_by_test_id("legado-network-url")).to_have_value(url)
                href = await entry.get_by_test_id("legado-one-click-import").get_attribute("href")
                assert parse_qs(urlparse(href or "").query)["src"] == [url]
            finally:
                await browser.close()


@pytest.mark.asyncio
async def test_p4_04_static_community_browse_download_and_corruption_isolation(tmp_path: Path) -> None:
    assert (WEB_DIST_DIR / "index.html").is_file()
    assert (WEB_SUBPATH_DIST_DIR / "index.html").is_file()

    async with async_playwright() as pw:
        browser = await pw.chromium.launch(channel="chrome", headless=True)
        try:
            # 1. Static root & /booksource-studio/ subpath WITHOUT local engine: browse, search, filter, inspect, download, reload
            for label, dist_dir, prefix in (
                ("root", WEB_DIST_DIR, ""),
                ("subpath", WEB_SUBPATH_DIST_DIR, "/booksource-studio"),
            ):
                with run_static_server(dist_dir, mount_prefix=prefix) as base_url:
                    ctx = await browser.new_context(accept_downloads=True)
                    page = await ctx.new_page()
                    failed_reqs: list[str] = []
                    page_errors: list[str] = []
                    page.on("response", lambda r: failed_reqs.append(f"{r.status} {r.url}") if r.status >= 400 else None)
                    page.on("pageerror", lambda e: page_errors.append(str(e)))

                    await page.goto(f"{base_url}/#/community", wait_until="networkidle")
                    await page.wait_for_selector('[data-testid="community-count"]')
                    assert await page.text_content('[data-testid="community-count"]') == "2"

                    # Static Pages guide link points to same-origin workbench
                    guide_href = await page.get_attribute('[data-testid="open-local-workbench-link"]', "href")
                    assert guide_href == "http://127.0.0.1:18420/#/workbench"

                    # Filter by adapter code-novel-reader -> only 1 entry matches
                    await page.select_option('[data-testid="community-adapter-filter"]', "code-novel-reader")
                    assert await page.text_content('[data-testid="community-filtered-count"]') == "1"
                    assert len(await page.query_selector_all('[data-testid="community-entry"]')) == 1

                    # Inspect verified rules
                    await page.click('[data-testid="inspect-entry-btn-fixture-novel-same-page"]')
                    await page.wait_for_selector('[data-testid="community-detail-spec-json"]')
                    spec_text = await page.text_content('[data-testid="community-detail-spec-json"]')
                    assert spec_text and "22222222-3333-4444-8555-666666666666" in spec_text

                    # Download verified Code Novel Reader export without engine running
                    async with page.expect_download() as dl_info:
                        await page.click('[data-testid="download-target-btn-fixture-novel-same-page-code-novel-reader"]')
                    download = await dl_info.value
                    dl_path = tmp_path / f"{label}-{download.suggested_filename}"
                    await download.save_as(dl_path)
                    assert dl_path.read_text(encoding="utf-8") == (
                        FIXTURES_DIR / "golden" / "code-novel-reader-sample.json"
                    ).read_text(encoding="utf-8")

                    # Search with unmatched keyword -> empty state
                    await page.fill('[data-testid="community-search-input"]', "nonexistent-keyword-xyz")
                    await page.wait_for_selector('[data-testid="community-empty"]')
                    await page.fill('[data-testid="community-search-input"]', "")
                    await page.select_option('[data-testid="community-adapter-filter"]', "")

                    # Direct refresh preserves static community view
                    await page.reload(wait_until="networkidle")
                    await page.wait_for_selector('[data-testid="community-count"]')
                    assert await page.text_content('[data-testid="community-count"]') == "2"
                    assert not failed_reqs, f"{label} HTTP errors: {failed_reqs}"
                    assert not page_errors, f"{label} JS errors: {page_errors}"
                    await ctx.close()

            # 2. Tampered / corrupted entry + XSS payload + out-of-bounds path isolation
            tampered_dist = tmp_path / "tampered-dist"
            shutil.copytree(WEB_DIST_DIR, tampered_dist)
            idx_file = tampered_dist / "community" / "index.json"
            idx_data = json.loads(idx_file.read_text(encoding="utf-8"))
            for entry in idx_data["entries"]:
                if entry["id"] == "fixture-novel-site":
                    entry["name"] = "恶意损坏条目 <img src=x onerror=\"window.__comm_xss=1\">"
                    entry["changeSummary"] = "<script>window.__comm_xss=2</script>"
                    entry["targets"][0]["path"] = "../outside-secret.json"
                    entry["sourceFile"]["sha256"] = "0" * 64
            idx_file.write_text(json.dumps(idx_data, ensure_ascii=False, indent=2), encoding="utf-8")

            with run_static_server(tampered_dist) as tamp_url:
                ctx = await browser.new_context(accept_downloads=True)
                page = await ctx.new_page()
                await page.add_init_script("window.__comm_xss = null;")
                await page.goto(f"{tamp_url}/#/community", wait_until="networkidle")
                await page.wait_for_selector('[data-testid="community-entry-corrupted"]')
                await page.wait_for_selector('[data-testid="community-target-unavailable"]')

                # Corrupted entry buttons must be disabled and XSS payload must NOT execute
                assert await page.is_disabled('[data-testid="download-source-btn-fixture-novel-site"]')
                assert await page.evaluate("window.__comm_xss") is None

                # Valid sibling entry remains fully browsable & downloadable
                async with page.expect_download() as dl_valid:
                    await page.click('[data-testid="download-target-btn-fixture-novel-same-page-legado-3"]')
                valid_dl = await dl_valid.value
                assert valid_dl.suggested_filename.endswith(".json")
                await ctx.close()
        finally:
            await browser.close()


@pytest.mark.asyncio
async def test_p4_04_same_origin_import_v2_conflict_and_submission_package_e2e(tmp_path: Path) -> None:
    assert (WEB_DIST_DIR / "index.html").is_file()
    sp_dir = FIXTURES_DIR / "novel_site_same_page"
    data_dir = tmp_path / "p4-e2e-data"

    # Prepare a mutable dist copy so we can publish community r2 mid-test without mutating workspace dist
    live_dist = tmp_path / "live-dist"
    shutil.copytree(WEB_DIST_DIR, live_dist)

    port = find_free_port()
    app = create_app(EngineConfig(host="127.0.0.1", port=port, data_dir=data_dir, web_dist_dir=live_dist))
    base_url = f"http://127.0.0.1:{port}"

    with run_uvicorn_server(app, host="127.0.0.1", port=port):
        async with async_playwright() as pw:
            browser = await pw.chromium.launch(channel="chrome", headless=True)
            try:
                ctx = await browser.new_context(accept_downloads=True)
                page = await ctx.new_page()

                # 1. Browse community on same-origin engine, preview & confirm import fixture-novel-same-page r1
                await page.goto(f"{base_url}/#/community", wait_until="networkidle")
                await page.wait_for_selector('[data-testid="import-preview-btn-fixture-novel-same-page"]')
                await page.click('[data-testid="import-preview-btn-fixture-novel-same-page"]')
                await page.wait_for_selector('[data-testid="community-import-preview-box"]')
                note = await page.text_content('[data-testid="community-import-verification-note"]')
                assert note and "UNTESTED" in note

                await page.fill('[data-testid="community-import-project-name"]', "E2E 导入同页项目")
                await page.click('[data-testid="confirm-community-import-btn"]')
                await page.get_by_test_id("toggle-workbench-view").click()
                await page.get_by_test_id("sample-mode-select").select_option("manual")
                await page.wait_for_selector('[data-testid="active-project-workspace"]')

                assert await page.text_content('[data-testid="project-verification-status"]') == "待联测"
                origin_badge = await page.text_content('[data-testid="project-community-origin-badge"]')
                assert origin_badge and "fixture-novel-same-page" in origin_badge and "r1" in origin_badge

                # 2. Capture 4 snapshots, save formal v1, run v1 chain test, and verify submission package flow
                for stage, url, fname in (
                    ("search", "https://fixture.example.test/search?q=%E6%98%9F%E6%B5%B7", "search.html"),
                    ("detail", "https://fixture.example.test/book/2001.html", "book_and_toc.html"),
                    ("toc", "https://fixture.example.test/book/2001.html", "book_and_toc.html"),
                    ("content", "https://fixture.example.test/book/2001/ch-1.html", "chapter1.html"),
                ):
                    await page.click(f'[data-testid="sample-tab-{stage}"]')
                    await page.fill(f'[data-testid="sample-url-input-{stage}"]', url)
                    await page.fill('[data-testid="sample-html-textarea"]', (sp_dir / fname).read_text(encoding="utf-8"))
                    await page.click('[data-testid="capture-sample-btn"]')
                    await page.wait_for_function(
                        f"() => document.querySelector('[data-testid=\"bound-snapshot-card-{stage}\"]')?.textContent?.includes('SHA-256')"
                    )

                await page.click('[data-testid="save-version-btn"]')
                await page.wait_for_selector('[data-testid="version-item-v1"]')

                # Select formal version v1 for chain test so v1 itself has 4-stage evidence
                v1_opt_val = await page.evaluate(
                    """() => {
                        const sel = document.querySelector('[data-testid="chain-target-select"]');
                        return sel && sel.options.length > 1 ? sel.options[1].value : '';
                    }"""
                )
                assert v1_opt_val
                await page.select_option('[data-testid="chain-target-select"]', v1_opt_val)
                await page.fill('[data-testid="chain-expected-title-input"]', "轨道回声")
                await page.get_by_test_id("chain-keyword-input").fill("星海")
                await page.click('[data-testid="run-chain-test-btn"]')
                await page.wait_for_selector('[data-testid="latest-test-run-box"]')
                assert await page.text_content('[data-testid="latest-test-run-ok"]') == "四段通过"

                # Preview & confirm download submission package for v1 (both adapters!)
                await page.fill('[data-testid="submission-entry-id-input"]', "e2e-dual-novel")
                await page.check('[data-testid="submission-target-legado"]')
                await page.check('[data-testid="submission-target-cnr"]')
                await page.click('[data-testid="preview-submission-btn"]')
                await page.wait_for_selector('[data-testid="submission-eligible-box"]')
                manifest_preview_text = await page.text_content('[data-testid="submission-manifest-preview"]')
                assert manifest_preview_text and "allStagesPassed" in manifest_preview_text
                assert "expectedBookTitle" in manifest_preview_text
                assert "轨道回声" not in manifest_preview_text
                assert '"keyword"' not in manifest_preview_text
                await page.check('[data-testid="confirm-submission-checkbox"]')
                await page.click('[data-testid="generate-submission-btn"]')
                await page.wait_for_selector('[data-testid="download-submission-zip-link"]')

                async with page.expect_download() as zip_dl_info:
                    await page.click('[data-testid="download-submission-zip-link"]')
                zip_dl = await zip_dl_info.value
                zip_path = tmp_path / zip_dl.suggested_filename
                await zip_dl.save_as(zip_path)
                extract_dir = tmp_path / "e2e-zip-out"
                with zipfile.ZipFile(zip_path, "r") as zf:
                    zf.extractall(extract_dir)
                assert validate_community_directory(extract_dir / "community", allow_empty_baseline=True).ok

                # 3. Make a local draft edit on v1 project, then publish community r2 into live_dist/community
                await page.fill('[data-testid="spec-name-input"]', "本地修改后的书源名称")
                await page.click('[data-testid="save-draft-btn"]')
                await page.wait_for_selector('[data-testid="draft-save-notice"]')
                await page.wait_for_function(
                    """() => document.querySelector('[data-testid="project-verification-status"]')?.textContent?.includes('需要重新联测')"""
                )

                seed_r2 = tmp_path / "seed-r2"
                shutil.copytree(REPO_ROOT / "community" / "submissions", seed_r2 / "submissions")
                shutil.copy2(REPO_ROOT / "community" / "takedowns.json", seed_r2 / "takedowns.json")
                shutil.copytree(
                    FIXTURES_DIR / "community" / "fixture-novel-same-page-r2",
                    seed_r2 / "submissions" / "fixture-novel-same-page" / "r2",
                )
                build_community_catalog(seed_r2, output_dir=live_dist / "community", allow_empty_baseline=True)

                # Check update directly from workbench -> inspect diffs -> save r2 as new project
                await page.click('[data-testid="check-community-update-btn"]')
                await page.wait_for_selector('[data-testid="workbench-community-update-box"]')
                imported_diff_text = await page.text_content('[data-testid="workbench-update-imported-diff"]')
                draft_diff_text = await page.text_content('[data-testid="workbench-update-draft-diff"]')
                assert imported_diff_text and "toc.listSelector" in imported_diff_text
                assert draft_diff_text and "name" in draft_diff_text

                await page.click('[data-testid="workbench-save-update-new-project-btn"]')
                await page.wait_for_function(
                    """() => document.querySelector('[data-testid="project-community-origin-badge"]')?.textContent?.includes('r2')"""
                )
                assert await page.text_content('[data-testid="project-verification-status"]') == "待联测"

                # Switch back to original E2E v1 project and confirm draft, v1, samples & test history remain intact!
                proj_btns = await page.query_selector_all('[data-testid^="select-project-btn-"]')
                assert len(proj_btns) == 2
                switched = False
                for btn in proj_btns:
                    txt = await btn.text_content()
                    if txt and "本地修改后的书源名称" in txt:
                        await btn.click()
                        switched = True
                        break
                assert switched is True
                await page.wait_for_function(
                    """() => document.querySelector('[data-testid="project-community-origin-badge"]')?.textContent?.includes('r1')"""
                )
                assert await page.input_value('[data-testid="spec-name-input"]') == "本地修改后的书源名称"
                for st in ("search", "detail", "toc", "content"):
                    await page.wait_for_function(
                        f"() => document.querySelector('[data-testid=\"bound-snapshot-card-{st}\"]')?.textContent?.includes('SHA-256')"
                    )
                await page.wait_for_selector('[data-testid="version-item-v1"]')
                await page.wait_for_selector('[data-testid="latest-test-run-box"]')
                await ctx.close()
            finally:
                await browser.close()


@pytest.mark.asyncio
async def test_p4_04_static_pages_download_to_local_workbench_file_import_e2e(tmp_path: Path) -> None:
    """Static Pages serves r2 while local workbench holds r1; user downloads r2 bundle and imports via file input."""
    assert (WEB_DIST_DIR / "index.html").is_file()

    # Local engine serves r1 catalog
    local_r1_dist = tmp_path / "local-r1-dist"
    shutil.copytree(WEB_DIST_DIR, local_r1_dist)

    # Static Pages server serves updated r2 catalog
    static_r2_dist = tmp_path / "static-r2-dist"
    shutil.copytree(WEB_DIST_DIR, static_r2_dist)
    seed_r2 = tmp_path / "pages-seed-r2"
    shutil.copytree(REPO_ROOT / "community" / "submissions", seed_r2 / "submissions")
    shutil.copy2(REPO_ROOT / "community" / "takedowns.json", seed_r2 / "takedowns.json")
    shutil.copytree(
        FIXTURES_DIR / "community" / "fixture-novel-same-page-r2",
        seed_r2 / "submissions" / "fixture-novel-same-page" / "r2",
    )
    build_community_catalog(seed_r2, output_dir=static_r2_dist / "community", allow_empty_baseline=True)

    data_dir = tmp_path / "local-workbench-data"
    port = find_free_port()
    app = create_app(EngineConfig(host="127.0.0.1", port=port, data_dir=data_dir, web_dist_dir=local_r1_dist))
    local_url = f"http://127.0.0.1:{port}"

    with run_uvicorn_server(app, host="127.0.0.1", port=port), run_static_server(static_r2_dist) as static_url:
        async with async_playwright() as pw:
            browser = await pw.chromium.launch(channel="chrome", headless=True)
            try:
                ctx = await browser.new_context(accept_downloads=True)
                page = await ctx.new_page()

                # 1. On local workbench (still holding r1 catalog), import r1 and customize its draft + formal v1
                await page.goto(f"{local_url}/#/community", wait_until="networkidle")
                await page.click('[data-testid="import-preview-btn-fixture-novel-same-page"]')
                await page.wait_for_selector('[data-testid="confirm-community-import-btn"]')
                await page.fill('[data-testid="community-import-project-name"]', "本机原 r1 项目")
                await page.click('[data-testid="confirm-community-import-btn"]')
                await page.get_by_test_id("toggle-workbench-view").click()
                await page.get_by_test_id("sample-mode-select").select_option("manual")
                await page.wait_for_selector('[data-testid="active-project-workspace"]')

                await page.click('[data-testid="save-version-btn"]')
                await page.wait_for_selector('[data-testid="version-item-v1"]')
                await page.fill('[data-testid="spec-name-input"]', "本机保留 r1 草稿修改")
                await page.click('[data-testid="save-draft-btn"]')
                await page.wait_for_selector('[data-testid="draft-save-notice"]')

                # 2. Visit separate Static Pages server (serving r2) and download r2 portable community import bundle
                await page.goto(f"{static_url}/#/community", wait_until="networkidle")
                await page.wait_for_selector('[data-testid="download-import-bundle-btn-fixture-novel-same-page"]')
                async with page.expect_download() as bundle_dl_info:
                    await page.click('[data-testid="download-import-bundle-btn-fixture-novel-same-page"]')
                bundle_dl = await bundle_dl_info.value
                assert bundle_dl.suggested_filename == "fixture-novel-same-page-r2.community-import.json"
                downloaded_r2_path = tmp_path / bundle_dl.suggested_filename
                await bundle_dl.save_as(downloaded_r2_path)

                # Create a corrupted import file to ensure invalid files are rejected BEFORE creating any project
                corrupted_r2_path = tmp_path / "corrupted-r2.community-import.json"
                corrupted_obj = json.loads(downloaded_r2_path.read_text(encoding="utf-8"))
                corrupted_obj["manifest"]["name"] = "恶意篡改 r2"
                corrupted_r2_path.write_text(json.dumps(corrupted_obj, ensure_ascii=False), encoding="utf-8")

                # 3. Return to local workbench and import the downloaded r2 bundle via explicit file selector
                await page.goto(f"{local_url}/#/workbench?view=all", wait_until="networkidle")
                await page.wait_for_selector('[data-testid="workbench-file-import-panel"]')

                await page.set_input_files('[data-testid="workbench-import-file-input"]', str(corrupted_r2_path))
                await page.wait_for_selector('[data-testid="workbench-file-import-error"]')
                assert len(await page.query_selector_all('[data-testid^="select-project-btn-"]')) == 1

                await page.set_input_files('[data-testid="workbench-import-file-input"]', str(downloaded_r2_path))
                await page.wait_for_selector('[data-testid="workbench-file-import-preview"]')
                prev_text = await page.text_content('[data-testid="workbench-file-import-preview"]')
                assert prev_text and "fixture-novel-same-page" in prev_text and "r2" in prev_text and "MIT" in prev_text
                note_text = await page.text_content('[data-testid="workbench-file-import-note"]')
                assert note_text and "UNTESTED" in note_text

                await page.click('[data-testid="confirm-workbench-file-import-btn"]')
                await page.wait_for_function(
                    """() => document.querySelectorAll('[data-testid^="select-project-btn-"]').length === 2"""
                )
                await page.wait_for_function(
                    """() => document.querySelector('[data-testid="project-community-origin-badge"]')?.textContent?.includes('r2')"""
                )
                assert await page.text_content('[data-testid="project-verification-status"]') == "待联测"

                # 4. Verify original r1 project's draft & v1 history remain untouched
                proj_btns = await page.query_selector_all('[data-testid^="select-project-btn-"]')
                assert len(proj_btns) == 2
                found_orig = False
                for btn in proj_btns:
                    txt = await btn.text_content()
                    if txt and "本机保留 r1 草稿修改" in txt:
                        await btn.click()
                        found_orig = True
                        break
                assert found_orig
                await page.wait_for_function(
                    """() => document.querySelector('[data-testid="project-community-origin-badge"]')?.textContent?.includes('r1')"""
                )
                assert await page.input_value('[data-testid="spec-name-input"]') == "本机保留 r1 草稿修改"
                await page.wait_for_selector('[data-testid="version-item-v1"]')
                await ctx.close()
            finally:
                await browser.close()
