"""Controlled HTTP and Playwright dynamic page fetchers with boundary enforcement."""

from __future__ import annotations

import asyncio
import ssl
import time
from dataclasses import dataclass, field
from typing import Iterable
from urllib.parse import urljoin

import httpcore
import httpx
from playwright.async_api import Route

from .browser_profile import DedicatedProfileManager
from .security import EngineAppError, TargetUrlPolicy


@dataclass(slots=True)
class FetchResult:
    final_url: str
    status_code: int
    html: str
    byte_size: int
    mode: str  # "http" | "playwright"
    blocked_subresources: list[str] = field(default_factory=list)


class PolicyEnforcingNetworkBackend(httpcore.AsyncNetworkBackend):
    """Network backend that validates and pins actual TCP connections to policy-approved IPs within deadline."""

    def __init__(
        self,
        policy: TargetUrlPolicy,
        inner: httpcore.AsyncNetworkBackend | None = None,
        *,
        deadline: float | None = None,
    ) -> None:
        self.policy = policy
        self.inner = inner or httpcore.AnyIOBackend()
        self.deadline = deadline

    def _remaining(self) -> float | None:
        if self.deadline is None:
            return None
        rem = self.deadline - time.monotonic()
        if rem <= 0:
            raise EngineAppError(504, "FETCH_TIMEOUT", "HTTP fetch exceeded total timeout budget.")
        return rem

    async def connect_tcp(
        self,
        host: str,
        port: int,
        timeout: float | None = None,
        local_address: str | None = None,
        socket_options: Iterable[httpcore._backends.base.SOCKET_OPTION] | None = None,
    ) -> httpcore.AsyncNetworkStream:
        rem = self._remaining()
        validated_ips = await self.policy.resolve_and_validate_endpoints_async(host, port, timeout=rem)
        last_exc: Exception | None = None
        for ip in validated_ips:
            rem = self._remaining()
            effective_timeout = timeout
            if rem is not None:
                effective_timeout = rem if timeout is None else min(timeout, rem)
            try:
                coro = self.inner.connect_tcp(
                    ip,
                    port,
                    timeout=effective_timeout,
                    local_address=local_address,
                    socket_options=socket_options,
                )
                if rem is not None:
                    return await asyncio.wait_for(coro, timeout=rem)
                return await coro
            except TimeoutError as exc:
                raise EngineAppError(504, "FETCH_TIMEOUT", "TCP connection exceeded total timeout budget.") from exc
            except Exception as exc:
                last_exc = exc
        assert last_exc is not None
        raise last_exc

    async def connect_unix_socket(
        self,
        path: str,
        timeout: float | None = None,
        socket_options: Iterable[httpcore._backends.base.SOCKET_OPTION] | None = None,
    ) -> httpcore.AsyncNetworkStream:
        raise EngineAppError(403, "UNIX_SOCKET_FORBIDDEN", "Unix domain sockets are forbidden for outbound fetch.")

    async def sleep(self, seconds: float) -> None:
        await self.inner.sleep(seconds)


class HttpFetcher:
    """Static HTTP fetcher enforcing TLS verification, pinned egress IP, unified deadline, redirect policy, size cap, and cancel."""

    def __init__(
        self,
        policy: TargetUrlPolicy,
        *,
        max_bytes: int = 2 * 1024 * 1024,
        timeout_seconds: float = 10.0,
        max_redirects: int = 5,
        tls_verify: bool | ssl.SSLContext | str = True,
        network_backend: httpcore.AsyncNetworkBackend | None = None,
    ) -> None:
        self.policy = policy
        self.max_bytes = max_bytes
        self.timeout_seconds = timeout_seconds
        self.max_redirects = max_redirects
        self.tls_verify = tls_verify
        self._cached_ssl_context = ssl.create_default_context() if tls_verify is True else tls_verify
        self._inner_backend = network_backend

    def _build_transport(self, deadline: float | None = None) -> httpx.AsyncHTTPTransport:
        transport = httpx.AsyncHTTPTransport(verify=self._cached_ssl_context, trust_env=False)
        ssl_context = getattr(transport._pool, "_ssl_context", None)
        enforcing_backend = PolicyEnforcingNetworkBackend(self.policy, self._inner_backend, deadline=deadline)
        transport._pool = httpcore.AsyncConnectionPool(
            ssl_context=ssl_context,
            network_backend=enforcing_backend,
        )
        return transport

    @staticmethod
    def _remaining_budget(deadline: float) -> float:
        rem = deadline - time.monotonic()
        if rem <= 0:
            raise EngineAppError(504, "FETCH_TIMEOUT", "HTTP fetch exceeded total timeout budget.")
        return rem

    async def fetch(self, url: str) -> FetchResult:
        deadline = time.monotonic() + self.timeout_seconds
        transport = self._build_transport(deadline=deadline)
        try:
            async with asyncio.timeout(self.timeout_seconds):
                current_url = await self.policy.validate_url_async(
                    url,
                    timeout=self._remaining_budget(deadline),
                )
                async with httpx.AsyncClient(
                    transport=transport,
                    follow_redirects=False,
                    timeout=httpx.Timeout(self.timeout_seconds),
                    trust_env=False,
                ) as client:
                    for _ in range(self.max_redirects + 1):
                        rem = self._remaining_budget(deadline)
                        async with client.stream("GET", current_url, timeout=httpx.Timeout(rem)) as resp:
                            if resp.status_code in (301, 302, 303, 307, 308):
                                location = resp.headers.get("location")
                                if not location:
                                    raise EngineAppError(502, "INVALID_REDIRECT", "Redirect response missing Location header.")
                                next_url = urljoin(str(resp.url), location)
                                current_url = await self.policy.validate_url_async(
                                    next_url,
                                    timeout=self._remaining_budget(deadline),
                                )
                                continue

                            content_len = resp.headers.get("content-length")
                            if content_len and int(content_len) > self.max_bytes:
                                raise EngineAppError(
                                    413,
                                    "PAYLOAD_TOO_LARGE",
                                    f"Response Content-Length {content_len} exceeds limit {self.max_bytes} bytes.",
                                )

                            chunks: list[bytes] = []
                            total = 0
                            async for chunk in resp.aiter_bytes():
                                self._remaining_budget(deadline)
                                total += len(chunk)
                                if total > self.max_bytes:
                                    raise EngineAppError(
                                        413,
                                        "PAYLOAD_TOO_LARGE",
                                        f"Response body exceeded limit {self.max_bytes} bytes.",
                                    )
                                chunks.append(chunk)

                            raw = b"".join(chunks)
                            html = raw.decode("utf-8", errors="replace")
                            return FetchResult(
                                final_url=str(resp.url),
                                status_code=resp.status_code,
                                html=html,
                                byte_size=len(raw),
                                mode="http",
                            )

                    raise EngineAppError(502, "TOO_MANY_REDIRECTS", f"Exceeded {self.max_redirects} redirects.")
        except asyncio.CancelledError:
            raise
        except EngineAppError:
            raise
        except TimeoutError as exc:
            raise EngineAppError(
                504,
                "FETCH_TIMEOUT",
                f"HTTP fetch exceeded unified timeout budget ({self.timeout_seconds}s).",
            ) from exc
        except httpx.TimeoutException as exc:
            raise EngineAppError(504, "FETCH_TIMEOUT", f"HTTP fetch timed out: {exc}") from exc
        except httpx.RequestError as exc:
            raise EngineAppError(502, "FETCH_UPSTREAM_ERROR", f"HTTP fetch failed: {exc}") from exc


class DynamicBrowserFetcher:
    """Controlled-test Playwright dynamic DOM fetcher.

    Note: ``context.route("**/*", ...)`` intercepts initial page requests and HTTP(S)
    subresources, but does not reliably intercept server-side HTTP 3xx redirects after
    ``route.continue_()`` nor browser-internal non-HTTP/DNS channels. Therefore,
    dynamic fetching remains restricted to ``controlled_test_only=True``.
    """

    def __init__(
        self,
        policy: TargetUrlPolicy,
        profile_manager: DedicatedProfileManager,
        *,
        max_bytes: int = 2 * 1024 * 1024,
        timeout_seconds: float = 10.0,
        controlled_test_only: bool = True,
        ignore_https_errors: bool = False,
    ) -> None:
        self.policy = policy
        self.profile_manager = profile_manager
        self.max_bytes = max_bytes
        self.timeout_seconds = timeout_seconds
        self.controlled_test_only = controlled_test_only
        self.ignore_https_errors = ignore_https_errors

    def _validate_target(self, target_url: str) -> str:
        if self.controlled_test_only and not self.policy.is_explicitly_allowlisted(target_url):
            raise EngineAppError(
                403,
                "DYNAMIC_FETCH_TEST_ALLOWLIST_REQUIRED",
                "Playwright dynamic fetch is restricted to targets explicitly declared in allowed_fetch_hosts.",
                field_path="url",
            )
        return self.policy.validate_url(target_url)

    async def fetch(
        self,
        url: str,
        *,
        profile_id: str = "fetcher-default",
        wait_selector: str | None = None,
        channel: str | None = None,
    ) -> FetchResult:
        validated_url = self._validate_target(url)
        session = await self.profile_manager.open_session(
            profile_id,
            headless=True,
            channel=channel,
            ignore_https_errors=self.ignore_https_errors,
        )
        blocked: list[str] = []
        page = None

        async def _handle_route(route: Route) -> None:
            req_url = route.request.url
            if req_url.startswith(("data:", "about:", "blob:")):
                await route.continue_()
                return
            try:
                self._validate_target(req_url)
            except EngineAppError:
                blocked.append(req_url)
                await route.abort("blockedbyclient")
                return
            await route.continue_()

        try:
            await session.context.route("**/*", _handle_route)
            page = await session.context.new_page()
            timeout_ms = int(self.timeout_seconds * 1000)
            response = await page.goto(validated_url, wait_until="domcontentloaded", timeout=timeout_ms)
            if wait_selector:
                await page.wait_for_selector(wait_selector, state="visible", timeout=timeout_ms)
            html = await page.content()
            raw = html.encode("utf-8")
            if len(raw) > self.max_bytes:
                raise EngineAppError(
                    413,
                    "PAYLOAD_TOO_LARGE",
                    f"Rendered DOM size {len(raw)} exceeds limit {self.max_bytes} bytes.",
                )
            status = response.status if response is not None else 200
            return FetchResult(
                final_url=page.url,
                status_code=status,
                html=html,
                byte_size=len(raw),
                mode="playwright",
                blocked_subresources=blocked,
            )
        except asyncio.CancelledError:
            raise
        except EngineAppError:
            raise
        except Exception as exc:
            msg = str(exc)
            if "Timeout" in msg or "timeout" in msg:
                raise EngineAppError(504, "FETCH_TIMEOUT", f"Dynamic browser fetch timed out: {msg}") from exc
            raise EngineAppError(502, "FETCH_UPSTREAM_ERROR", f"Dynamic browser fetch failed: {msg}") from exc
        finally:
            try:
                await session.context.unroute("**/*", _handle_route)
            except BaseException:
                pass
            if page is not None:
                try:
                    await page.close()
                except BaseException:
                    pass
            await session.close()
