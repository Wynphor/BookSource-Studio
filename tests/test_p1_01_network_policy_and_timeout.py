"""P1-01: Default-deny public IP policy, prod/test config isolation, unified timeout budget, and non-blocking DNS."""

from __future__ import annotations

import asyncio
import time
from pathlib import Path

import httpx
import pytest
from pydantic import ValidationError

from local_engine.config import EngineConfig
from local_engine.fetcher import HttpFetcher
from local_engine.main import create_app
from local_engine.security import EngineAppError, TargetUrlPolicy
from tests.helpers import find_free_port, run_controlled_novel_site, run_uvicorn_server


def test_p1_01_default_deny_public_ip_classification() -> None:
    non_public_ips = [
        "0.0.0.1",
        "10.0.0.1",
        "100.64.0.1",       # CGNAT RFC 6598
        "127.0.0.1",
        "169.254.169.254",  # Cloud metadata / link-local
        "172.16.0.1",
        "192.0.0.1",        # IETF protocol assignments
        "192.0.2.1",        # TEST-NET-1
        "192.88.99.1",      # 6to4 relay anycast
        "192.168.1.10",
        "198.18.0.1",       # Benchmarking RFC 2544
        "198.51.100.1",     # TEST-NET-2
        "203.0.113.1",      # TEST-NET-3
        "224.0.0.1",        # Multicast
        "240.0.0.1",        # Reserved
        "255.255.255.255",  # Broadcast
        "::1",
        "::",
        "fe80::1",
        "fc00::1",
        "fd12:3456::1",
        "2001:db8::1",
        "::ffff:127.0.0.1",
        "::ffff:100.64.0.1",
        "::ffff:169.254.169.254",
        "64:ff9b::127.0.0.1",  # NAT64
        "2002:7f00:0001::1",   # 6to4 mapped 127.0.0.1
        "2001:0::1",           # Teredo
    ]
    for ip in non_public_ips:
        assert TargetUrlPolicy.is_public_ip(ip) is False, f"Expected {ip} to be rejected as non-public"

    for pub in ("93.184.216.34", "1.1.1.1", "8.8.8.8", "2606:4700:4700::1111"):
        assert TargetUrlPolicy.is_public_ip(pub) is True, f"Expected {pub} to be allowed as public"

    prod_policy = TargetUrlPolicy.for_production(dns_resolver=lambda _h, _p: ["100.64.0.1"])
    for bad_url in (
        "https://cgnat.example.test/book",
        "https://[::ffff:127.0.0.1]/book",
        "https://198.18.0.1/book",
    ):
        with pytest.raises(EngineAppError) as exc:
            prod_policy.validate_url(bad_url)
        assert exc.value.status_code == 403
        assert exc.value.code == "DISALLOWED_TARGET_ADDRESS"


@pytest.mark.asyncio
async def test_p1_01_production_config_isolated_from_test_exceptions(tmp_path: Path) -> None:
    with pytest.raises(ValidationError):
        EngineConfig(runtime_mode="production", allowed_fetch_hosts=["127.0.0.1:18421"])

    with pytest.raises(ValidationError):
        EngineConfig(runtime_mode="production", controlled_test_ca_file=tmp_path / "ca.pem")

    with pytest.raises(ValueError):
        TargetUrlPolicy(allowed_fetch_hosts=["127.0.0.1:18421"], strict_public_only=True)

    with run_controlled_novel_site() as (site_url, _site_port):
        port = find_free_port()
        prod_cfg = EngineConfig(
            host="127.0.0.1",
            port=port,
            data_dir=tmp_path / "prod-data",
            runtime_mode="production",
        )
        app = create_app(prod_cfg)
        same_origin = f"http://127.0.0.1:{port}"
        with run_uvicorn_server(app, host="127.0.0.1", port=port):
            async with httpx.AsyncClient(base_url=same_origin) as client:
                sess = await client.post("/api/v1/system/local-session", headers={"Origin": same_origin})
                token = sess.json()["token"]
                headers = {"Origin": same_origin, "Authorization": f"Bearer {token}"}

                proj = await client.post(
                    "/api/v1/projects",
                    headers=headers,
                    json={"name": "Prod Isolation Test", "baseUrl": "https://example.com"},
                )
                assert proj.status_code == 201
                wid = proj.json()["project"]["websiteId"]

                # Production blocks local/private HTTP fetch
                http_res = await client.post(
                    f"/api/v1/websites/{wid}/capture",
                    headers=headers,
                    json={"stage": "search", "mode": "http", "pageUrl": f"{site_url}/search"},
                )
                assert http_res.status_code == 403
                assert http_res.json()["error"]["code"] == "DISALLOWED_TARGET_ADDRESS"

                # Production blocks Playwright dynamic fetch (controlled-test allowlist required)
                pw_res = await client.post(
                    f"/api/v1/websites/{wid}/capture",
                    headers=headers,
                    json={"stage": "search", "mode": "playwright", "pageUrl": "https://example.com/search"},
                )
                assert pw_res.status_code == 403
                assert pw_res.json()["error"]["code"] == "DYNAMIC_FETCH_TEST_ALLOWLIST_REQUIRED"


@pytest.mark.asyncio
async def test_p1_01_unified_timeout_budget_and_nonblocking_dns(tmp_path: Path) -> None:
    # 1. Unified timeout across DNS + connect + redirects
    import httpcore

    class _SlowRedirectStream(httpcore.AsyncNetworkStream):
        def __init__(self, body: bytes) -> None:
            self._chunks = [body]

        async def read(self, max_bytes: int, timeout: float | None = None) -> bytes:
            await asyncio.sleep(0.18)
            return self._chunks.pop(0) if self._chunks else b""

        async def write(self, buffer: bytes, timeout: float | None = None) -> None:
            return None

        async def aclose(self) -> None:
            return None

        async def start_tls(self, ssl_context, server_hostname=None, timeout=None):
            return self

        def get_extra_info(self, info: str):
            return None

    class _SlowBackend(httpcore.AsyncNetworkBackend):
        def __init__(self) -> None:
            self.hop = 0

        async def connect_tcp(self, host: str, port: int, timeout=None, local_address=None, socket_options=None):
            await asyncio.sleep(0.15)
            self.hop += 1
            payload = (
                f"HTTP/1.1 302 Found\r\nLocation: http://public.example.test/hop-{self.hop}\r\n"
                "Content-Length: 0\r\nConnection: close\r\n\r\n"
            ).encode("ascii")
            return _SlowRedirectStream(payload)

        async def connect_unix_socket(self, path: str, timeout=None, socket_options=None):
            raise AssertionError("unix socket forbidden")

        async def sleep(self, seconds: float) -> None:
            await asyncio.sleep(seconds)

    def _slow_dns(_h: str, _p: int) -> list[str]:
        time.sleep(0.12)
        return ["93.184.216.34"]

    policy = TargetUrlPolicy.for_production(dns_resolver=_slow_dns)
    fetcher = HttpFetcher(policy, timeout_seconds=0.45, max_redirects=5, network_backend=_SlowBackend())

    started = time.monotonic()
    with pytest.raises(EngineAppError) as exc_budget:
        await fetcher.fetch("http://public.example.test/start")
    elapsed = time.monotonic() - started
    assert exc_budget.value.status_code == 504
    assert exc_budget.value.code == "FETCH_TIMEOUT"
    assert elapsed < 1.0, f"Unified timeout budget took too long: {elapsed:.2f}s"

    # 2. Blocking sync DNS resolver inside threadpool must NOT block FastAPI event loop
    def _blocking_dns(_h: str, _p: int) -> list[str]:
        time.sleep(1.2)
        return ["93.184.216.34"]

    port = find_free_port()
    app = create_app(
        EngineConfig(
            host="127.0.0.1",
            port=port,
            data_dir=tmp_path / "nonblock-dns",
            runtime_mode="production",
            default_fetch_timeout_seconds=0.6,
        )
    )
    app.state.workbench_service._http_fetcher.policy = TargetUrlPolicy.for_production(dns_resolver=_blocking_dns)
    same_origin = f"http://127.0.0.1:{port}"

    with run_uvicorn_server(app, host="127.0.0.1", port=port):
        async with httpx.AsyncClient(base_url=same_origin) as client:
            sess = await client.post("/api/v1/system/local-session", headers={"Origin": same_origin})
            token = sess.json()["token"]
            headers = {"Origin": same_origin, "Authorization": f"Bearer {token}"}
            proj = await client.post(
                "/api/v1/projects",
                headers=headers,
                json={"name": "DNS Nonblocking", "baseUrl": "https://slow-dns.example.test"},
            )
            wid = proj.json()["project"]["websiteId"]

            capture_task = asyncio.create_task(
                client.post(
                    f"/api/v1/websites/{wid}/capture",
                    headers=headers,
                    json={"stage": "search", "mode": "http", "pageUrl": "https://slow-dns.example.test/search"},
                )
            )
            await asyncio.sleep(0.1)

            # Health endpoint must respond immediately while DNS sleeps in executor
            h_start = time.monotonic()
            health_resp = await client.get("/api/v1/system/health")
            h_elapsed = time.monotonic() - h_start
            assert health_resp.status_code == 200
            assert h_elapsed < 0.25, f"Event loop blocked during DNS resolution ({h_elapsed:.3f}s)"

            cap_resp = await capture_task
            assert cap_resp.status_code == 504
            assert cap_resp.json()["error"]["code"] == "FETCH_TIMEOUT"
