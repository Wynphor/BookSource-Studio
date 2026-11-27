"""P0-04: Controlled HTTP static fetch and Playwright dynamic DOM fetch behaviors."""

from __future__ import annotations

import asyncio
import ssl
from pathlib import Path

import pytest

from local_engine.browser_profile import DedicatedProfileManager
from local_engine.fetcher import DynamicBrowserFetcher, HttpFetcher
from local_engine.security import EngineAppError, TargetUrlPolicy
from tests.helpers import WEB_DIST_DIR, find_free_port, run_controlled_novel_site, run_static_server


@pytest.mark.asyncio
async def test_p0_04_http_and_dynamic_fetch_behaviors(tmp_path: Path) -> None:
    with run_controlled_novel_site() as (site_url, port):
        policy = TargetUrlPolicy(allowed_fetch_hosts=[f"127.0.0.1:{port}"])

        # 1. Static HTTP fetch success
        http_fetcher = HttpFetcher(policy, max_bytes=64 * 1024, timeout_seconds=1.0)
        static_res = await http_fetcher.fetch(f"{site_url}/search")
        assert static_res.status_code == 200
        assert "星海漫游指南" in static_res.html

        # 2. HTTP timeout (504)
        with pytest.raises(EngineAppError) as exc_timeout:
            await http_fetcher.fetch(f"{site_url}/slow")
        assert exc_timeout.value.status_code == 504
        assert exc_timeout.value.code == "FETCH_TIMEOUT"

        # 3. HTTP response size limit (413)
        with pytest.raises(EngineAppError) as exc_size:
            await http_fetcher.fetch(f"{site_url}/oversized")
        assert exc_size.value.status_code == 413
        assert exc_size.value.code == "PAYLOAD_TOO_LARGE"

        # 4. HTTP unreachable target (502)
        unused_port = find_free_port()
        policy_unused = TargetUrlPolicy(allowed_fetch_hosts=[f"127.0.0.1:{unused_port}"])
        with pytest.raises(EngineAppError) as exc_unreach:
            await HttpFetcher(policy_unused, timeout_seconds=5.0).fetch(f"http://127.0.0.1:{unused_port}/")
        assert exc_unreach.value.status_code == 502

        # 5. HTTP task cancellation
        task = asyncio.create_task(HttpFetcher(policy, timeout_seconds=5.0).fetch(f"{site_url}/slow"))
        await asyncio.sleep(0.1)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

        # 6. Dynamic Playwright fetch waiting for deterministic DOM render
        profile_mgr = DedicatedProfileManager(tmp_path / "fetch-data", browser_channel="chrome")
        dyn_fetcher = DynamicBrowserFetcher(policy, profile_mgr, max_bytes=64 * 1024, timeout_seconds=3.0)
        dyn_res = await dyn_fetcher.fetch(
            f"{site_url}/dynamic.html",
            profile_id="dyn-test",
            wait_selector="#dynamic-list[data-ready='true'] .item",
        )
        assert "动态条目一：黎明轨道" in dyn_res.html
        assert "动态条目二：深海回声" in dyn_res.html

        # 7. Dynamic fetch timeout when wait selector never appears (504)
        dyn_short = DynamicBrowserFetcher(policy, profile_mgr, max_bytes=64 * 1024, timeout_seconds=0.6)
        with pytest.raises(EngineAppError) as dyn_timeout:
            await dyn_short.fetch(
                f"{site_url}/dynamic.html",
                profile_id="dyn-test",
                wait_selector="#nonexistent-element",
            )
        assert dyn_timeout.value.status_code == 504

        # 8. Dynamic fetch size cap (413)
        with pytest.raises(EngineAppError) as dyn_size:
            await dyn_fetcher.fetch(f"{site_url}/oversized", profile_id="dyn-test")
        assert dyn_size.value.status_code == 413

        # 9. Dynamic fetch cancellation leaves profile unlocked for reuse
        dyn_task = asyncio.create_task(
            DynamicBrowserFetcher(policy, profile_mgr, timeout_seconds=5.0).fetch(
                f"{site_url}/slow",
                profile_id="dyn-cancel",
            )
        )
        await asyncio.sleep(0.3)
        dyn_task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await dyn_task
        reused = await dyn_fetcher.fetch(f"{site_url}/search", profile_id="dyn-cancel")
        assert reused.status_code == 200


@pytest.mark.asyncio
async def test_p0_04_http_tls_verification_enabled_by_default(tmp_path: Path) -> None:
    tls_port = find_free_port()
    tls_dir = tmp_path / "tls-fetch"
    with run_static_server(WEB_DIST_DIR, host="localhost", port=tls_port, tls_cert_dir=tls_dir) as https_url:
        policy = TargetUrlPolicy(allowed_fetch_hosts=[f"localhost:{tls_port}"])

        # Default tls_verify=True rejects untrusted self-signed cert
        strict_fetcher = HttpFetcher(policy, timeout_seconds=3.0)
        with pytest.raises(EngineAppError) as exc_tls:
            await strict_fetcher.fetch(f"{https_url}/")
        assert exc_tls.value.status_code == 502

        # Explicit test CA context succeeds
        ca_ctx = ssl.create_default_context(cafile=str(tls_dir / "cert.pem"))
        trusted_fetcher = HttpFetcher(policy, timeout_seconds=3.0, tls_verify=ca_ctx)
        res = await trusted_fetcher.fetch(f"{https_url}/")
        assert res.status_code == 200
        assert "<div id=\"app\">" in res.html
