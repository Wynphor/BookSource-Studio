"""Playwright browser E2E: OS credential store banner, Anthropic provider, rotate/delete key, fallback mode."""

from __future__ import annotations

import json
import uuid
from pathlib import Path

import pytest
from playwright.async_api import async_playwright

from local_engine.ai import MockProviderState, create_mock_anthropic_app
from local_engine.config import EngineConfig
from local_engine.main import create_app
from tests.helpers import FIXTURES_DIR, REPO_ROOT, find_free_port, run_uvicorn_server


@pytest.mark.asyncio
async def test_r4_b3_workbench_credentials_and_native_anthropic_e2e(tmp_path: Path) -> None:
    dist_dir = REPO_ROOT / "apps" / "web" / "dist"
    assert (dist_dir / "index.html").is_file()

    valid_spec = json.loads((FIXTURES_DIR / "specs" / "valid_novel_v1.json").read_text(encoding="utf-8"))
    ant_key_1 = f"sk-ant-e2e-1-{uuid.uuid4().hex[:8]}"
    ant_key_2 = f"sk-ant-e2e-2-{uuid.uuid4().hex[:8]}"

    ant_state = MockProviderState(
        expected_api_key=ant_key_1,
        models=["claude-e2e-sonnet", "claude-e2e-haiku"],
        valid_spec_payload=valid_spec,
    )
    ant_port = find_free_port()
    eng_port = find_free_port()

    cfg = EngineConfig(
        host="127.0.0.1",
        port=eng_port,
        data_dir=tmp_path / "r4-b3-e2e-engine",
        web_dist_dir=dist_dir,
        credential_namespace=f"BookSourceStudioTest:{uuid.uuid4().hex[:12]}",
    )
    app = create_app(cfg)
    base_url = f"http://127.0.0.1:{eng_port}"
    novel_dir = FIXTURES_DIR / "novel_site"

    with run_uvicorn_server(create_mock_anthropic_app(ant_state), host="127.0.0.1", port=ant_port), run_uvicorn_server(
        app, host="127.0.0.1", port=eng_port
    ):
        async with async_playwright() as p:
            browser = await p.chromium.launch(channel="chrome", headless=True)
            context = await browser.new_context()
            page = await context.new_page()
            try:
                await page.goto(f"{base_url}/#/workbench?view=all", wait_until="networkidle")
                await page.wait_for_selector('[data-testid="capabilities-box"]')
                await page.fill('[data-testid="new-project-name-input"]', "Batch3 Anthropic E2E")
                await page.fill('[data-testid="new-project-baseurl-input"]', "https://fixture.example.test")
                await page.click('[data-testid="create-project-btn"]')
                await page.wait_for_selector('[data-testid="active-project-workspace"]')

                # Upload search HTML sample
                await page.click('[data-testid="sample-tab-search"]')
                await page.fill('[data-testid="sample-url-input-search"]', "https://fixture.example.test/search?q=星海")
                await page.fill('[data-testid="sample-html-textarea"]', (novel_dir / "search.html").read_text(encoding="utf-8"))
                await page.click('[data-testid="capture-sample-btn"]')
                await page.wait_for_function(
                    "() => document.querySelector('[data-testid=\"bound-snapshot-card-search\"]')?.textContent?.includes('SHA-256')"
                )

                # Open AI Provider section, verify Windows Credential Manager banner active
                await page.locator('[data-testid="ai-provider-section"] > summary').click()
                await page.wait_for_selector('[data-testid="ai-credential-mode-badge"]')
                mode_text = await page.locator('[data-testid="ai-credential-mode-badge"]').inner_text()
                assert mode_text.strip() == "windows_credential_manager"

                # Configure Anthropic native provider
                await page.select_option('[data-testid="ai-provider-kind-select"]', "anthropic")
                await page.fill('[data-testid="ai-provider-id-input"]', "e2e-ant")
                await page.fill('[data-testid="ai-provider-name-input"]', "E2E Anthropic")
                await page.fill('[data-testid="ai-provider-endpoint-input"]', f"http://127.0.0.1:{ant_port}")
                await page.fill('[data-testid="ai-provider-model-input"]', "claude-e2e-sonnet")
                await page.fill('[data-testid="ai-provider-apikey-input"]', ant_key_1)
                await page.click('[data-testid="save-ai-provider-btn"]')

                await page.wait_for_selector('[data-testid="provider-cred-status-e2e-ant"]')
                assert "configured" in await page.locator('[data-testid="provider-cred-status-e2e-ant"]').inner_text()

                # Validate connection -> discovers models
                await page.click('[data-testid="validate-provider-btn-e2e-ant"]')
                await page.wait_for_selector('[data-testid="provider-models-e2e-ant"]')
                models_text = await page.locator('[data-testid="provider-models-e2e-ant"]').inner_text()
                assert "claude-e2e-sonnet" in models_text

                # Rotate credential in UI, update mock server expected key, verify send preview + confirm works
                await page.fill('[data-testid="rotate-credential-input-e2e-ant"]', ant_key_2)
                ant_state.expected_api_key = ant_key_2
                await page.click('[data-testid="rotate-credential-btn-e2e-ant"]')
                await page.wait_for_function(
                    "() => document.querySelector('[data-testid=\"ai-provider-msg\"]')?.textContent?.includes('e2e-ant')"
                )

                await page.select_option('[data-testid="ai-snippet-limit-select"]', "10000")
                await page.click('[data-testid="preview-ai-payload-btn"]')
                await page.wait_for_selector('[data-testid="ai-payload-preview-box"]')
                assert (await page.locator('[data-testid="ai-payload-provider-kind"]').inner_text()).strip() == "anthropic"
                await page.select_option('[data-testid="ai-snippet-limit-select"]', "16000")
                await page.wait_for_selector('[data-testid="ai-preview-stale-notice"]')
                await page.click('[data-testid="preview-ai-payload-btn"]')
                await page.wait_for_selector('[data-testid="ai-payload-preview-box"]')
                await page.click('[data-testid="confirm-send-ai-btn"]')
                await page.wait_for_selector('[data-testid="candidates-list"]')

                # Delete credential only -> status becomes missing and preview marks config issue
                await page.click('[data-testid="delete-credential-btn-e2e-ant"]')
                await page.wait_for_function(
                    "() => document.querySelector('[data-testid=\"provider-cred-status-e2e-ant\"]')?.textContent?.includes('missing')"
                )
                await page.click('[data-testid="preview-ai-payload-btn"]')
                await page.wait_for_selector('[data-testid="ai-payload-config-issue"]')
                assert "AI_CREDENTIAL_MISSING" in await page.locator('[data-testid="ai-payload-config-issue"]').inner_text()

                # Switch credential mode to session_memory and back to windows_credential_manager
                await page.click('[data-testid="enable-session-memory-btn"]')
                await page.wait_for_function(
                    "() => document.querySelector('[data-testid=\"ai-credential-mode-badge\"]')?.textContent?.trim() === 'session_memory'"
                )
                await page.click('[data-testid="enable-os-credential-btn"]')
                await page.wait_for_function(
                    "() => document.querySelector('[data-testid=\"ai-credential-mode-badge\"]')?.textContent?.trim() === 'windows_credential_manager'"
                )
            finally:
                await context.close()
                await browser.close()
