"""P0-09: Local engine loopback/Host/Origin/auth/SSRF/size boundaries and XSS-safe browser preview."""

from __future__ import annotations

import json
from pathlib import Path

import httpcore
import httpx
import pytest
from playwright.async_api import async_playwright
from pydantic import ValidationError

from local_engine.ai import (
    GenerateRequest,
    InMemoryCredentialStore,
    MockProviderState,
    OpenAICompatibleMockAdapter,
    ProviderConfig,
    create_mock_provider_app,
)
from local_engine.browser_profile import DedicatedProfileManager
from local_engine.config import EngineConfig
from local_engine.fetcher import DynamicBrowserFetcher, HttpFetcher
from local_engine.main import create_app
from local_engine.security import EngineAppError, TargetUrlPolicy
from tests.helpers import (
    FIXTURES_DIR,
    WEB_DIST_DIR,
    find_free_port,
    run_controlled_novel_site,
    run_uvicorn_server,
)


def test_p0_09_loopback_binding_enforced() -> None:
    with pytest.raises(ValidationError):
        EngineConfig(host="0.0.0.0")
    with pytest.raises(ValidationError):
        EngineConfig(host="192.168.1.10")
    cfg = EngineConfig(host="127.0.0.1")
    assert cfg.host == "127.0.0.1"


@pytest.mark.asyncio
async def test_p0_09_http_host_origin_auth_and_size_boundaries(tmp_path: Path) -> None:
    port = find_free_port()
    cfg = EngineConfig(
        host="127.0.0.1",
        port=port,
        data_dir=tmp_path / "sec-data",
        max_upload_bytes=16 * 1024,
        allowed_cross_origins=["https://pages.example.test"],
    )
    app = create_app(cfg)
    same_origin = f"http://127.0.0.1:{port}"
    valid_spec = json.loads((FIXTURES_DIR / "specs" / "valid_novel_v1.json").read_text(encoding="utf-8"))

    with run_uvicorn_server(app, host="127.0.0.1", port=port):
        async with httpx.AsyncClient(base_url=same_origin) as client:
            # 1. Health endpoint exposes minimal status without auth
            h = await client.get("/api/v1/system/health")
            assert h.status_code == 200 and h.json() == {"status": "ok", "apiVersion": "1"}

            # 2. Invalid Host header rejected (403)
            bad_host = await client.get("/api/v1/system/health", headers={"Host": "evil.example.com"})
            assert bad_host.status_code == 403
            assert bad_host.json()["error"]["code"] == "INVALID_HOST"

            # 3. Unauthenticated access rejected (401)
            unauth_caps = await client.get("/api/v1/system/capabilities")
            assert unauth_caps.status_code == 401

            unauth_write = await client.post(
                "/api/v1/rules/validate",
                headers={"Origin": same_origin},
                json={"spec": valid_spec},
            )
            assert unauth_write.status_code == 401

            # 4. Write request without Origin or disallowed Origin rejected (403)
            no_origin = await client.post("/api/v1/rules/validate", json={"spec": valid_spec})
            assert no_origin.status_code == 403
            assert no_origin.json()["error"]["code"] == "ORIGIN_REQUIRED"

            bad_origin = await client.post(
                "/api/v1/rules/validate",
                headers={"Origin": "https://evil.example.com"},
                json={"spec": valid_spec},
            )
            assert bad_origin.status_code == 403
            assert bad_origin.json()["error"]["code"] == "ORIGIN_NOT_ALLOWED"

            # 5. Obtain same-origin session & verify oversized upload rejection (413)
            sess = await client.post("/api/v1/system/local-session", headers={"Origin": same_origin})
            assert sess.status_code == 200
            token = sess.json()["token"]

            oversized_html = "<div>" + ("X" * 20_000) + "</div>"
            too_big = await client.post(
                "/api/v1/rules/preview",
                headers={"Origin": same_origin, "Authorization": f"Bearer {token}"},
                json={
                    "spec": valid_spec,
                    "stage": "content",
                    "pageUrl": "https://fixture.example.test/book/1001/ch-1.html",
                    "html": oversized_html,
                },
            )
            assert too_big.status_code == 413
            assert too_big.json()["error"]["code"] == "PAYLOAD_TOO_LARGE"


@pytest.mark.asyncio
async def test_p0_09_ssrf_targets_and_dynamic_subresource_blocking(tmp_path: Path) -> None:
    with run_controlled_novel_site() as (site_url, site_port):
        policy = TargetUrlPolicy(allowed_fetch_hosts=[f"127.0.0.1:{site_port}"])
        http_fetcher = HttpFetcher(policy, timeout_seconds=2.0)

        for forbidden_url in (
            "file:///C:/Windows/win.ini",
            "http://169.254.169.254/latest/meta-data",
            "http://user:pass@127.0.0.1:8080/",
            f"{site_url}/redirect-blocked",
        ):
            with pytest.raises(EngineAppError) as exc:
                await http_fetcher.fetch(forbidden_url)
            assert exc.value.status_code == 403

        profile_mgr = DedicatedProfileManager(tmp_path / "ssrf-prof", browser_channel="chrome")
        dyn_fetcher = DynamicBrowserFetcher(policy, profile_mgr, timeout_seconds=4.0)
        dyn_res = await dyn_fetcher.fetch(
            f"{site_url}/dynamic-blocked-subresource.html",
            profile_id="ssrf-check",
            wait_selector="#ready-flag",
        )
        assert any("169.254.169.254" in url for url in dyn_res.blocked_subresources)

        # Dynamic fetch with controlled_test_only=True rejects non-allowlisted targets upfront
        with pytest.raises(EngineAppError) as dyn_unlisted:
            await dyn_fetcher.fetch("https://example.com/", profile_id="ssrf-check")
        assert dyn_unlisted.value.status_code == 403
        assert dyn_unlisted.value.code == "DYNAMIC_FETCH_TEST_ALLOWLIST_REQUIRED"


@pytest.mark.asyncio
async def test_p0_09_pinned_egress_and_dns_rebinding_protection(tmp_path: Path) -> None:
    connected_hosts: list[tuple[str, int]] = []

    class _MockStream(httpcore.AsyncNetworkStream):
        def __init__(self, body: bytes) -> None:
            self._chunks = [body]
            self._closed = False

        async def read(self, max_bytes: int, timeout: float | None = None) -> bytes:
            if not self._chunks:
                return b""
            chunk = self._chunks.pop(0)
            if len(chunk) > max_bytes:
                self._chunks.insert(0, chunk[max_bytes:])
                return chunk[:max_bytes]
            return chunk

        async def write(self, buffer: bytes, timeout: float | None = None) -> None:
            return None

        async def aclose(self) -> None:
            self._closed = True

        async def start_tls(self, ssl_context, server_hostname=None, timeout=None):
            return self

        def get_extra_info(self, info: str):
            return None

    class _MockBackend(httpcore.AsyncNetworkBackend):
        def __init__(self, payload: bytes) -> None:
            self._payload = payload

        async def connect_tcp(self, host: str, port: int, timeout=None, local_address=None, socket_options=None):
            connected_hosts.append((host, port))
            return _MockStream(self._payload)

        async def connect_unix_socket(self, path: str, timeout=None, socket_options=None):
            raise AssertionError("unix socket must not be called")

        async def sleep(self, seconds: float) -> None:
            return None

    # 1. Pinned IP verification: connect_tcp receives resolved public IP, never raw hostname
    ok_http = b"HTTP/1.1 200 OK\r\nContent-Type: text/html\r\nContent-Length: 11\r\nConnection: close\r\n\r\n<p>ok</p>\r\n"
    pinned_policy = TargetUrlPolicy(dns_resolver=lambda _h, _p: ["93.184.216.34"])
    fetcher = HttpFetcher(pinned_policy, network_backend=_MockBackend(ok_http))
    res = await fetcher.fetch("http://public.example.test/novel")
    assert res.status_code == 200
    assert connected_hosts == [("93.184.216.34", 80)]

    # 2. DNS rebinding check: validate_url gets public IP, connect_tcp gets link-local 169.254.169.254 -> 403 blocked
    connected_hosts.clear()
    rebind_calls = 0

    def _rebinding_resolver(_h: str, _p: int) -> list[str]:
        nonlocal rebind_calls
        rebind_calls += 1
        return ["93.184.216.34"] if rebind_calls == 1 else ["169.254.169.254"]

    rebind_policy = TargetUrlPolicy(dns_resolver=_rebinding_resolver)
    rebind_fetcher = HttpFetcher(rebind_policy, network_backend=_MockBackend(ok_http))
    with pytest.raises(EngineAppError) as exc_rebind:
        await rebind_fetcher.fetch("http://rebind.example.test/secret")
    assert exc_rebind.value.status_code == 403
    assert exc_rebind.value.code == "DISALLOWED_TARGET_ADDRESS"
    assert connected_hosts == []

    # 3. Redirect to private/rebinding target is rejected before connect_tcp
    redir_http = b"HTTP/1.1 302 Found\r\nLocation: http://127.0.0.1:9000/internal\r\nContent-Length: 0\r\nConnection: close\r\n\r\n"
    redir_fetcher = HttpFetcher(pinned_policy, network_backend=_MockBackend(redir_http))
    with pytest.raises(EngineAppError) as exc_redir:
        await redir_fetcher.fetch("http://public.example.test/jump")
    assert exc_redir.value.status_code == 403

    # 4. Malformed port rejected cleanly
    with pytest.raises(EngineAppError) as exc_port:
        await fetcher.fetch("http://public.example.test:99999/")
    assert exc_port.value.status_code == 403
    assert exc_port.value.code == "INVALID_URL_PORT"

    # 5. Capabilities explicitly report dynamic-fetch-controlled-test-only
    port = find_free_port()
    app = create_app(EngineConfig(host="127.0.0.1", port=port, data_dir=tmp_path / "caps-data"))
    same_origin = f"http://127.0.0.1:{port}"
    with run_uvicorn_server(app, host="127.0.0.1", port=port):
        async with httpx.AsyncClient(base_url=same_origin) as client:
            sess = await client.post("/api/v1/system/local-session", headers={"Origin": same_origin})
            token = sess.json()["token"]
            caps = await client.get(
                "/api/v1/system/capabilities",
                headers={"Authorization": f"Bearer {token}"},
            )
            assert caps.status_code == 200
            assert "dynamic-fetch-controlled-test-only" in caps.json()["features"]


@pytest.mark.asyncio
async def test_p0_09_xss_payload_html_and_ai_output_rendered_as_data(tmp_path: Path) -> None:
    # Prepare malicious mock AI output
    valid_spec = json.loads((FIXTURES_DIR / "specs" / "valid_novel_v1.json").read_text(encoding="utf-8"))
    mock_state = MockProviderState(expected_api_key="k", scenario="xss_output", valid_spec_payload=valid_spec)
    mock_app = create_mock_provider_app(mock_state)
    mock_port = find_free_port()
    cred_store = InMemoryCredentialStore()
    cred_store.put_secret("c1", "k")

    with run_uvicorn_server(mock_app, host="127.0.0.1", port=mock_port):
        adapter = OpenAICompatibleMockAdapter(cred_store)
        ai_cfg = ProviderConfig(
            providerId="mock",
            endpoint=f"http://127.0.0.1:{mock_port}",
            defaultModel="mock-novel-v1",
            credentialRef="c1",
        )
        ai_resp = await adapter.generate(
            ai_cfg,
            "mock-novel-v1",
            GenerateRequest(task="rule_candidate", stage="content", pageUrl="https://fixture.example.test/c", htmlSnippet="<p>hi</p>"),
        )
        assert ai_resp.ok is True
        assert "<script>" in ai_resp.rationale

    engine_port = find_free_port()
    cfg = EngineConfig(
        host="127.0.0.1",
        port=engine_port,
        data_dir=tmp_path / "xss-engine",
        web_dist_dir=WEB_DIST_DIR,
    )
    app = create_app(cfg)
    xss_html = (FIXTURES_DIR / "novel_site" / "xss_payload.html").read_text(encoding="utf-8")

    with run_uvicorn_server(app, host="127.0.0.1", port=engine_port):
        async with async_playwright() as pw:
            browser = await pw.chromium.launch(channel="chrome", headless=True)
            try:
                page = await browser.new_page()
                await page.goto(f"http://127.0.0.1:{engine_port}/#/workbench?view=all", wait_until="networkidle")
                await page.wait_for_selector('[data-testid="capabilities-box"]')

                await page.fill('[data-testid="preview-html-input"]', xss_html)
                await page.click('[data-testid="run-preview-btn"]')
                await page.wait_for_selector('[data-testid="preview-extracted-text"]')

                # Also inject malicious AI rationale into Vue data-bound box
                await page.evaluate("(txt) => window.__setMockAiRationale(txt)", ai_resp.rationale)
                await page.wait_for_selector('[data-testid="ai-rationale-box"]')

                preview_text = await page.text_content('[data-testid="preview-extracted-text"]')
                rationale_text = await page.text_content('[data-testid="ai-rationale-box"]')
                assert preview_text and "第一段安全正文内容。" in preview_text
                assert rationale_text and "<img src=x" in rationale_text

                xss_flags = await page.evaluate("() => ({ htmlXss: window.__xss ?? null, aiXss: window.__ai_xss ?? null })")
                assert xss_flags == {"htmlXss": None, "aiXss": None}
            finally:
                await browser.close()
