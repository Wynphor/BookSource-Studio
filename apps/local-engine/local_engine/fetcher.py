"""Controlled HTTP and Playwright dynamic page fetchers with boundary enforcement."""

from __future__ import annotations

import asyncio
import hashlib
import ssl
import time
from dataclasses import dataclass, field
from typing import Any, Iterable, Literal
from urllib.parse import urljoin

import httpcore
import httpx
from playwright.async_api import Frame, Page, Response, Route

from core.css_subset import parse_http_url_origin

from .browser_profile import DedicatedProfileManager
from .security import (
    EngineAppError,
    TargetUrlPolicy,
    extract_safe_net_error_code,
    sanitize_text_urls,
    sanitize_url_for_diagnostics,
)


def _decode_html_bytes(raw: bytes, response_encoding: str = "utf-8") -> tuple[str, Literal["utf-8", "gbk"], int]:
    """Decode raw HTML response bytes using explicit UTF-8 or GBK (WHATWG gb18030 superset)."""
    clean = (response_encoding or "utf-8").strip().lower()
    if clean in ("utf-8", "utf8"):
        normalized: Literal["utf-8", "gbk"] = "utf-8"
        codec = "utf-8"
    elif clean in ("gbk", "gb2312", "gb18030", "cp936"):
        normalized = "gbk"
        codec = "gb18030"
    else:
        raise EngineAppError(
            422,
            "UNSUPPORTED_RESPONSE_ENCODING",
            f"Unsupported response encoding '{response_encoding}'. Expected 'utf-8' or 'gbk'.",
            field_path="responseEncoding",
            step="response_decode",
            category="validation_error",
            recovery_hint="响应解码仅支持 'utf-8' 或 'gbk'，请检查规则或采集参数中的编码设置。",
        )
    html = raw.decode(codec, errors="replace")
    return html, normalized, html.count("\ufffd")


def _normalize_allowed_origins(
    allowed_origins: Iterable[str] | None,
) -> frozenset[str] | None:
    if allowed_origins is None:
        return None
    normalized: set[str] = set()
    for raw in allowed_origins:
        origin, err_code, _err_msg = parse_http_url_origin(raw)
        if err_code is None and origin is not None:
            normalized.add(origin)
    return frozenset(normalized)


def _assert_origin_allowed(
    url: str,
    allowed_origins: frozenset[str] | None,
    *,
    is_redirect: bool,
    from_url: str | None = None,
) -> None:
    if allowed_origins is None:
        return
    step = "redirect_origin_check" if is_redirect else "origin_policy_check"
    origin, err_code, err_msg = parse_http_url_origin(url)
    if err_code is not None or origin is None:
        raise EngineAppError(
            403,
            err_code or "INVALID_URL",
            err_msg or f"Target URL '{sanitize_url_for_diagnostics(url)}' has an invalid origin.",
            field_path="url",
            step=step,
            category="address_policy_rejected",
            recovery_hint="目标 URL 缺少有效来源，请核对网址或改用人工粘贴/上传 HTML。",
        )
    if origin in allowed_origins:
        return
    sorted_origins = sorted(allowed_origins)
    if is_redirect:
        raise EngineAppError(
            403,
            "DISALLOWED_REDIRECT_ORIGIN",
            (
                f"Redirect target origin '{origin}' is not in stage allowed origins "
                f"({', '.join(sorted_origins)})."
            ),
            field_path="url",
            step=step,
            category="address_policy_rejected",
            recovery_hint="重定向跳转到了未声明的第三方来源，本地引擎已在发起连接前拦截。请核对搜索/跳转配置，或在下方改用人工粘贴/上传 HTML。",
            details={
                "fromUrl": sanitize_url_for_diagnostics(from_url),
                "toUrl": sanitize_url_for_diagnostics(url),
                "targetOrigin": origin,
                "allowedOrigins": sorted_origins,
            },
        )
    raise EngineAppError(
        403,
        "DISALLOWED_TARGET_ORIGIN",
        (
            f"Target origin '{origin}' is not in stage allowed origins "
            f"({', '.join(sorted_origins)})."
        ),
        field_path="url",
        step=step,
        category="address_policy_rejected",
        recovery_hint="目标地址来源不在当前阶段允许列表中（跨域搜索需先显式声明 search.allowedOrigin；详情/目录/正文阶段仅允许站源同源）。请检查规则配置，或在下方改用人工粘贴/上传 HTML。",
        details={
            "url": sanitize_url_for_diagnostics(url),
            "targetOrigin": origin,
            "allowedOrigins": sorted_origins,
        },
    )


def _build_origin_redirect_hop(
    from_url: str,
    to_url: str,
    *,
    status: int,
    from_method: Literal["GET", "POST"],
    to_method: Literal["GET", "POST"],
    body_preserved: bool,
) -> dict[str, Any]:
    """Build an origin-only sanitized redirect observation (zero path/query/userinfo)."""
    from_origin, from_err, _ = parse_http_url_origin(from_url)
    to_origin, to_err, _ = parse_http_url_origin(to_url)
    safe_from = from_origin if (from_err is None and from_origin is not None) else "[redacted-origin]"
    safe_to = to_origin if (to_err is None and to_origin is not None) else "[redacted-origin]"
    return {
        "fromOrigin": safe_from,
        "toOrigin": safe_to,
        "fromUrl": safe_from,
        "toUrl": safe_to,
        "status": int(status),
        "fromMethod": from_method,
        "toMethod": to_method,
        "bodyPreserved": bool(body_preserved),
    }


@dataclass(slots=True)
class FetchResult:
    final_url: str
    status_code: int
    html: str
    byte_size: int
    mode: str  # "http" | "playwright"
    blocked_subresources: list[str] = field(default_factory=list)
    observed_redirects: list[dict[str, Any]] = field(default_factory=list)
    decoded_charset: str = "utf-8"
    replacement_count: int = 0
    response_content_type: str | None = None
    request_method: str = "GET"
    request_body_sha256: str | None = None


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
            raise EngineAppError(
                504,
                "FETCH_TIMEOUT",
                "HTTP fetch exceeded total timeout budget.",
                field_path="url",
                step="tcp_connect",
                category="timeout",
                recovery_hint="建立连接前已超过总超时预算。请稍后重试，或改用人工粘贴/上传 HTML。",
            )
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
        validated_ips = await self.policy.resolve_and_validate_endpoints_async(
            host,
            port,
            timeout=rem,
            step="tcp_connect_policy_check",
        )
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
                raise EngineAppError(
                    504,
                    "FETCH_TIMEOUT",
                    "TCP connection exceeded total timeout budget.",
                    field_path="url",
                    step="tcp_connect",
                    category="timeout",
                    recovery_hint="TCP 连接超时。请检查目标站可达性或改用人工粘贴/上传 HTML。",
                ) from exc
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
    def _remaining_budget(deadline: float, *, step: str = "http_response") -> float:
        rem = deadline - time.monotonic()
        if rem <= 0:
            raise EngineAppError(
                504,
                "FETCH_TIMEOUT",
                "HTTP fetch exceeded total timeout budget.",
                field_path="url",
                step=step,
                category="timeout",
                recovery_hint="请求总耗时超出超时限制。请确认站点可达性或稍后重试，也可改用人工粘贴/上传 HTML。",
            )
        return rem

    @staticmethod
    def _has_ssl_error(exc: BaseException) -> bool:
        cur: BaseException | None = exc
        seen: set[int] = set()
        while cur is not None and id(cur) not in seen:
            seen.add(id(cur))
            if isinstance(cur, ssl.SSLError):
                return True
            cur = cur.__cause__ or cur.__context__
        return "SSL" in str(exc) or "CERTIFICATE" in str(exc).upper()

    async def fetch(
        self,
        url: str,
        *,
        method: Literal["GET", "POST"] = "GET",
        body: bytes | None = None,
        headers: dict[str, str] | None = None,
        response_encoding: Literal["utf-8", "gbk"] = "utf-8",
        allowed_origins: set[str] | frozenset[str] | Iterable[str] | None = None,
    ) -> FetchResult:
        if method not in ("GET", "POST"):
            raise EngineAppError(
                422,
                "UNSUPPORTED_HTTP_METHOD",
                f"HTTP fetch method '{method}' is not supported. Expected 'GET' or 'POST'.",
                field_path="method",
                step="request_validation",
                category="validation_error",
            )
        # Validate response_encoding eagerly before touching the network
        _, normalized_encoding, _ = _decode_html_bytes(b"", response_encoding)
        norm_origins = _normalize_allowed_origins(allowed_origins)

        deadline = time.monotonic() + self.timeout_seconds
        transport = self._build_transport(deadline=deadline)
        current_step = "url_policy_check"
        current_url = url
        current_method: Literal["GET", "POST"] = method
        current_body: bytes | None = body if method == "POST" else None
        current_headers: dict[str, str] = (
            dict(headers or {})
            if method == "POST"
            else {
                k: v
                for k, v in (headers or {}).items()
                if k.lower() not in ("content-type", "content-length")
            }
        )
        observed_redirects: list[dict[str, Any]] = []
        try:
            async with asyncio.timeout(self.timeout_seconds):
                # 1. Syntax & literal IP check (pure in-memory, 0 DNS/TCP)
                current_url, init_host, init_port = self.policy._parse_and_check_url_syntax(
                    url, step="url_policy_check"
                )
                clean_host, literal_ip = self.policy._prepare_host_and_literal(
                    init_host, init_port, step="url_policy_check"
                )
                if literal_ip is not None:
                    self.policy._check_literal_ip(
                        clean_host, init_port, literal_ip, step="url_policy_check"
                    )
                # 2. Pre-connect stage origin check (before DNS / TCP)
                current_step = "origin_policy_check"
                _assert_origin_allowed(current_url, norm_origins, is_redirect=False)
                # 3. Full TargetUrlPolicy check (DNS + public IP / allowlist)
                current_step = "url_policy_check"
                current_url = await self.policy.validate_url_async(
                    current_url,
                    timeout=self._remaining_budget(deadline, step=current_step),
                    step="url_policy_check",
                )
                async with httpx.AsyncClient(
                    transport=transport,
                    follow_redirects=False,
                    timeout=httpx.Timeout(self.timeout_seconds),
                    trust_env=False,
                ) as client:
                    for _ in range(self.max_redirects + 1):
                        current_step = "http_request"
                        rem = self._remaining_budget(deadline, step=current_step)
                        stream_kwargs: dict[str, Any] = {"timeout": httpx.Timeout(rem)}
                        if current_headers:
                            stream_kwargs["headers"] = current_headers
                        if current_body is not None:
                            stream_kwargs["content"] = current_body
                        async with client.stream(current_method, current_url, **stream_kwargs) as resp:
                            if resp.status_code in (301, 302, 303, 307, 308):
                                current_step = "redirect_policy_check"
                                location = resp.headers.get("location")
                                if not location:
                                    raise EngineAppError(
                                        502,
                                        "INVALID_REDIRECT",
                                        "Redirect response missing Location header.",
                                        field_path="url",
                                        step=current_step,
                                        category="upstream_error",
                                        recovery_hint="上游返回了重定向但缺少 Location 头，请检查目标网址或改用人工导入。",
                                    )
                                next_url = urljoin(str(resp.url), location)
                                from_method = current_method
                                if resp.status_code in (301, 302, 303) and current_method == "POST":
                                    next_method: Literal["GET", "POST"] = "GET"
                                    next_body: bytes | None = None
                                    next_headers = {
                                        k: v
                                        for k, v in current_headers.items()
                                        if k.lower() not in ("content-type", "content-length")
                                    }
                                    body_preserved = False
                                else:
                                    next_method = current_method
                                    next_body = current_body
                                    next_headers = dict(current_headers)
                                    body_preserved = bool(current_body is not None and next_method == "POST")

                                observed_redirects.append(
                                    _build_origin_redirect_hop(
                                        str(resp.url),
                                        next_url,
                                        status=resp.status_code,
                                        from_method=from_method,
                                        to_method=next_method,
                                        body_preserved=body_preserved,
                                    )
                                )

                                # Per-hop syntax + literal IP check, then stage origin check BEFORE DNS/TCP
                                next_clean, next_host, next_port = self.policy._parse_and_check_url_syntax(
                                    next_url, step="redirect_policy_check"
                                )
                                next_clean_host, next_literal_ip = self.policy._prepare_host_and_literal(
                                    next_host, next_port, step="redirect_policy_check"
                                )
                                if next_literal_ip is not None:
                                    self.policy._check_literal_ip(
                                        next_clean_host,
                                        next_port,
                                        next_literal_ip,
                                        step="redirect_policy_check",
                                    )
                                current_step = "redirect_origin_check"
                                _assert_origin_allowed(
                                    next_clean,
                                    norm_origins,
                                    is_redirect=True,
                                    from_url=str(resp.url),
                                )
                                current_step = "redirect_policy_check"
                                current_url = await self.policy.validate_url_async(
                                    next_clean,
                                    timeout=self._remaining_budget(deadline, step=current_step),
                                    step="redirect_policy_check",
                                )
                                current_method = next_method
                                current_body = next_body
                                current_headers = next_headers
                                continue

                            current_step = "response_size_check"
                            content_len = resp.headers.get("content-length")
                            if content_len and int(content_len) > self.max_bytes:
                                raise EngineAppError(
                                    413,
                                    "PAYLOAD_TOO_LARGE",
                                    f"Response Content-Length {content_len} exceeds limit {self.max_bytes} bytes.",
                                    field_path="url",
                                    step=current_step,
                                    category="payload_too_large",
                                    recovery_hint="目标页面体积超过本地引擎限制，可下载 HTML 后裁剪或人工导入。",
                                )

                            current_step = "http_response"
                            chunks: list[bytes] = []
                            total = 0
                            async for chunk in resp.aiter_bytes():
                                self._remaining_budget(deadline, step=current_step)
                                total += len(chunk)
                                if total > self.max_bytes:
                                    raise EngineAppError(
                                        413,
                                        "PAYLOAD_TOO_LARGE",
                                        f"Response body exceeded limit {self.max_bytes} bytes.",
                                        field_path="url",
                                        step="response_size_check",
                                        category="payload_too_large",
                                        recovery_hint="目标页面响应体超过本地引擎限制，可人工导入关键 HTML。",
                                    )
                                chunks.append(chunk)

                            raw = b"".join(chunks)
                            html, decoded_charset, replacement_count = _decode_html_bytes(
                                raw, normalized_encoding
                            )
                            initial_body_sha256 = (
                                hashlib.sha256(body).hexdigest()
                                if (method == "POST" and body is not None)
                                else None
                            )
                            return FetchResult(
                                final_url=str(resp.url),
                                status_code=resp.status_code,
                                html=html,
                                byte_size=len(raw),
                                mode="http",
                                observed_redirects=observed_redirects,
                                decoded_charset=decoded_charset,
                                replacement_count=replacement_count,
                                response_content_type=resp.headers.get("content-type"),
                                request_method=method,
                                request_body_sha256=initial_body_sha256,
                            )

                    raise EngineAppError(
                        502,
                        "TOO_MANY_REDIRECTS",
                        f"Exceeded {self.max_redirects} redirects.",
                        field_path="url",
                        step="redirect_policy_check",
                        category="upstream_error",
                        recovery_hint="目标 URL 重定向次数过多，请直接使用最终页面 URL 或人工导入 HTML。",
                    )
        except asyncio.CancelledError:
            raise
        except EngineAppError:
            raise
        except TimeoutError as exc:
            sanitized_current = sanitize_url_for_diagnostics(current_url) or "[redacted-url]"
            raise EngineAppError(
                504,
                "FETCH_TIMEOUT",
                (
                    f"HTTP fetch timed out at step '{current_step}' for '{sanitized_current}' "
                    f"(budget {self.timeout_seconds}s)."
                ),
                field_path="url",
                step=current_step,
                category="timeout",
                recovery_hint="HTTP 采集超时，请检查目标站点响应或网络代理设置，也可在下方改用人工粘贴/上传 HTML。",
                details={"url": sanitized_current, "exceptionType": type(exc).__name__},
            ) from exc
        except httpx.TimeoutException as exc:
            sanitized_current = sanitize_url_for_diagnostics(current_url) or "[redacted-url]"
            raise EngineAppError(
                504,
                "FETCH_TIMEOUT",
                f"HTTP fetch timed out at step '{current_step}' for '{sanitized_current}' ({type(exc).__name__}).",
                field_path="url",
                step=current_step,
                category="timeout",
                recovery_hint="HTTP 请求或读取响应超时，请稍后重试或改用人工粘贴/上传 HTML。",
                details={"url": sanitized_current, "exceptionType": type(exc).__name__},
            ) from exc
        except httpx.RequestError as exc:
            is_tls = self._has_ssl_error(exc)
            err_step = "tls_handshake" if is_tls else current_step
            sanitized_current = sanitize_url_for_diagnostics(current_url) or "[redacted-url]"
            raise EngineAppError(
                502,
                "FETCH_UPSTREAM_ERROR",
                f"HTTP fetch failed at step '{err_step}' for '{sanitized_current}' ({type(exc).__name__}).",
                field_path="url",
                step=err_step,
                category="upstream_error",
                recovery_hint=(
                    "TLS 证书校验失败或连接被拒绝，请确认站点 HTTPS 证书有效，或改用人工粘贴/上传 HTML。"
                    if is_tls
                    else "无法连接目标站点，请检查域名与网络可达性，或改用人工粘贴/上传 HTML。"
                ),
                details={
                    "url": sanitized_current,
                    "tlsError": is_tls,
                    "exceptionType": type(exc).__name__,
                },
            ) from exc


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

    def _validate_target(self, target_url: str, *, step: str = "url_policy_check") -> str:
        if self.controlled_test_only and not self.policy.is_explicitly_allowlisted(target_url):
            raise EngineAppError(
                403,
                "DYNAMIC_FETCH_TEST_ALLOWLIST_REQUIRED",
                "Playwright dynamic fetch is restricted to targets explicitly declared in allowed_fetch_hosts.",
                field_path="url",
                step="dynamic_allowlist_check",
                category="address_policy_rejected",
                recovery_hint="动态浏览器采集仅在受控测试白名单模式下可用。当前模式请使用 HTTP 采集或人工粘贴/上传 HTML。",
            )
        return self.policy.validate_url(target_url, step=step)

    def _assert_allowed_document_url(
        self,
        doc_url: str,
        *,
        initial_url: str,
        step: str,
        allowed_origins: frozenset[str] | None = None,
    ) -> str:
        clean_doc = doc_url.strip()
        if not clean_doc.startswith(("http://", "https://")):
            raise EngineAppError(
                403,
                "DYNAMIC_REDIRECT_TARGET_DISALLOWED",
                f"Dynamic browser fetch landed on non-HTTP document '{sanitize_url_for_diagnostics(clean_doc)}'.",
                field_path="url",
                step=step,
                category="address_policy_rejected",
                recovery_hint="动态采集跟随跳转或页面切换后到达非 HTTP(S) 文档，已拒绝保存该样本。",
                details={
                    "initialUrl": sanitize_url_for_diagnostics(initial_url),
                    "finalUrl": sanitize_url_for_diagnostics(clean_doc),
                },
            )
        try:
            validated = self._validate_target(clean_doc, step=step)
        except EngineAppError as exc:
            raise EngineAppError(
                403,
                "DYNAMIC_REDIRECT_TARGET_DISALLOWED",
                f"Dynamic browser fetch landed on disallowed document '{sanitize_url_for_diagnostics(clean_doc)}'.",
                field_path="url",
                step=step,
                category="address_policy_rejected",
                recovery_hint="动态采集跟随跳转或页面切换后到达未放行地址，已拒绝保存该样本。请检查跳转链路或改用人工导入 HTML。",
                details={
                    "initialUrl": sanitize_url_for_diagnostics(initial_url),
                    "finalUrl": sanitize_url_for_diagnostics(clean_doc),
                },
            ) from exc
        _assert_origin_allowed(validated, allowed_origins, is_redirect=True, from_url=initial_url)
        return validated

    async def _read_document_snapshot(self, page: Page) -> tuple[str, str]:
        """Atomically read location.href and serialized DOM from the same document."""
        payload = await page.evaluate(
            """() => {
                const dt = document.doctype;
                let doctypeStr = '';
                if (dt) {
                    doctypeStr = '<!DOCTYPE ' + dt.name
                        + (dt.publicId ? ' PUBLIC "' + dt.publicId + '"' : '')
                        + (!dt.publicId && dt.systemId ? ' SYSTEM "' + dt.systemId + '"' : '')
                        + '>\\n';
                }
                const root = document.documentElement;
                return [String(window.location.href || ''), doctypeStr + (root ? root.outerHTML : '')];
            }"""
        )
        return str(payload[0]), str(payload[1])

    async def fetch(
        self,
        url: str,
        *,
        profile_id: str = "fetcher-default",
        wait_selector: str | None = None,
        channel: str | None = None,
        method: Literal["GET", "POST"] = "GET",
        allowed_origins: set[str] | frozenset[str] | Iterable[str] | None = None,
    ) -> FetchResult:
        if method != "GET":
            raise EngineAppError(
                422,
                "PLAYWRIGHT_POST_UNSUPPORTED",
                "Playwright dynamic fetch only supports GET navigation; use HTTP mode for POST requests.",
                field_path="mode",
                step="request_validation",
                category="validation_error",
                recovery_hint="POST 表单搜索仅支持 HTTP 采集模式，请切换为 HTTP 模式或人工粘贴 HTML。",
            )
        norm_origins = _normalize_allowed_origins(allowed_origins)
        validated_url = self._validate_target(url, step="url_policy_check")
        _assert_origin_allowed(validated_url, norm_origins, is_redirect=False)
        session = await self.profile_manager.open_session(
            profile_id,
            headless=True,
            channel=channel,
            ignore_https_errors=self.ignore_https_errors,
            owner="dynamic_fetch",
        )
        blocked: list[str] = []
        observed_redirects: list[dict[str, Any]] = []
        page = None
        current_step = "browser_navigation"
        main_frame_nav_seq = 0
        disallowed_nav_url: str | None = None
        latest_main_status: int | None = None

        async def _handle_route(route: Route) -> None:
            req_url = route.request.url
            if req_url.startswith(("data:", "about:", "blob:")):
                await route.continue_()
                return
            try:
                self._validate_target(req_url, step="subresource_policy_check")
                if route.request.is_navigation_request() and page is not None and route.request.frame == page.main_frame:
                    _assert_origin_allowed(req_url, norm_origins, is_redirect=True, from_url=validated_url)
            except EngineAppError:
                blocked.append(sanitize_url_for_diagnostics(req_url) or "[redacted-url]")
                await route.abort("blockedbyclient")
                return
            await route.continue_()

        def _on_response(resp: Response) -> None:
            nonlocal latest_main_status
            if 300 <= resp.status < 400:
                location = resp.headers.get("location")
                if location and len(observed_redirects) < 50:
                    resolved_to = urljoin(resp.url, location)
                    observed_redirects.append(
                        _build_origin_redirect_hop(
                            resp.url,
                            resolved_to,
                            status=resp.status,
                            from_method="GET",
                            to_method="GET",
                            body_preserved=False,
                        )
                    )
            elif page is not None and resp.request.is_navigation_request() and resp.frame == page.main_frame:
                latest_main_status = resp.status

        def _on_frame_navigated(frame: Frame) -> None:
            nonlocal main_frame_nav_seq, disallowed_nav_url
            if page is None or frame != page.main_frame:
                return
            main_frame_nav_seq += 1
            frame_url = (frame.url or "").strip()
            if not frame_url.startswith(("http://", "https://")):
                disallowed_nav_url = frame_url or "about:blank"
                return
            try:
                self._validate_target(frame_url, step="document_navigation_check")
                _assert_origin_allowed(frame_url, norm_origins, is_redirect=True, from_url=validated_url)
            except EngineAppError:
                disallowed_nav_url = frame_url

        try:
            await session.context.route("**/*", _handle_route)
            page = await session.context.new_page()
            page.on("response", _on_response)
            page.on("framenavigated", _on_frame_navigated)
            timeout_ms = int(self.timeout_seconds * 1000)
            response = await page.goto(validated_url, wait_until="domcontentloaded", timeout=timeout_ms)
            if disallowed_nav_url is not None:
                self._assert_allowed_document_url(
                    disallowed_nav_url,
                    initial_url=validated_url,
                    step="redirect_post_check",
                    allowed_origins=norm_origins,
                )
            self._assert_allowed_document_url(
                page.url,
                initial_url=validated_url,
                step="redirect_post_check",
                allowed_origins=norm_origins,
            )

            if wait_selector:
                current_step = "wait_selector"
                await page.wait_for_selector(wait_selector, state="visible", timeout=timeout_ms)
                current_step = "wait_selector_document_check"
                if disallowed_nav_url is not None:
                    self._assert_allowed_document_url(
                        disallowed_nav_url,
                        initial_url=validated_url,
                        step="wait_selector_document_check",
                        allowed_origins=norm_origins,
                    )
                self._assert_allowed_document_url(
                    page.url,
                    initial_url=validated_url,
                    step="wait_selector_document_check",
                    allowed_origins=norm_origins,
                )

            current_step = "document_read_check"
            nav_seq_before = main_frame_nav_seq
            url_before = page.url
            self._assert_allowed_document_url(
                url_before,
                initial_url=validated_url,
                step="document_read_check",
                allowed_origins=norm_origins,
            )
            doc_href, html = await self._read_document_snapshot(page)
            nav_seq_after = main_frame_nav_seq
            url_after = page.url

            if disallowed_nav_url is not None:
                self._assert_allowed_document_url(
                    disallowed_nav_url,
                    initial_url=validated_url,
                    step="document_read_check",
                    allowed_origins=norm_origins,
                )
            self._assert_allowed_document_url(
                doc_href,
                initial_url=validated_url,
                step="document_read_check",
                allowed_origins=norm_origins,
            )
            self._assert_allowed_document_url(
                url_after,
                initial_url=validated_url,
                step="document_read_check",
                allowed_origins=norm_origins,
            )
            if nav_seq_after != nav_seq_before or doc_href != url_before or url_after != url_before:
                raise EngineAppError(
                    409,
                    "DYNAMIC_DOCUMENT_CHANGED",
                    (
                        f"Main document changed while reading HTML (before '{sanitize_url_for_diagnostics(url_before)}', "
                        f"after '{sanitize_url_for_diagnostics(url_after)}')."
                    ),
                    field_path="url",
                    step="document_read_check",
                    category="document_navigation_conflict",
                    recovery_hint="读取 HTML 期间主文档发生跳转或切换，无法确认页面归属，已拒绝本次样本。请重试或改用人工导入 HTML。",
                    details={
                        "initialUrl": sanitize_url_for_diagnostics(validated_url),
                        "beforeUrl": sanitize_url_for_diagnostics(url_before),
                        "documentUrl": sanitize_url_for_diagnostics(doc_href),
                        "afterUrl": sanitize_url_for_diagnostics(url_after),
                    },
                )

            current_step = "response_size_check"
            raw = html.encode("utf-8")
            if len(raw) > self.max_bytes:
                raise EngineAppError(
                    413,
                    "PAYLOAD_TOO_LARGE",
                    f"Rendered DOM size {len(raw)} exceeds limit {self.max_bytes} bytes.",
                    field_path="url",
                    step="response_size_check",
                    category="payload_too_large",
                    recovery_hint="渲染后 DOM 体积超出限制，请使用人工导入关键区域 HTML。",
                )
            status = (
                latest_main_status
                if latest_main_status is not None
                else (response.status if response is not None else 200)
            )
            return FetchResult(
                final_url=doc_href,
                status_code=status,
                html=html,
                byte_size=len(raw),
                mode="playwright",
                blocked_subresources=blocked,
                observed_redirects=observed_redirects,
                decoded_charset="utf-8",
                replacement_count=0,
                request_method="GET",
            )
        except asyncio.CancelledError:
            raise
        except EngineAppError:
            raise
        except Exception as exc:
            if disallowed_nav_url is not None:
                self._assert_allowed_document_url(
                    disallowed_nav_url,
                    initial_url=validated_url,
                    step=current_step,
                    allowed_origins=norm_origins,
                )
            raw_msg = str(exc)
            if "Execution context was destroyed" in raw_msg and current_step in ("wait_selector", "document_read_check"):
                if page is not None:
                    self._assert_allowed_document_url(
                        page.url,
                        initial_url=validated_url,
                        step=current_step,
                        allowed_origins=norm_origins,
                    )
                raise EngineAppError(
                    409,
                    "DYNAMIC_DOCUMENT_CHANGED",
                    "Main document navigated during selector wait or HTML extraction.",
                    field_path="url",
                    step=current_step,
                    category="document_navigation_conflict",
                    recovery_hint="等待或读取期间页面发生跳转，无法确认 DOM 归属，已拒绝本次样本。请重试或改用人工导入 HTML。",
                    details={"initialUrl": sanitize_url_for_diagnostics(validated_url)},
                ) from exc
            sanitized_initial = sanitize_url_for_diagnostics(validated_url) or "[redacted-url]"
            sanitized_current = (
                sanitize_url_for_diagnostics(page.url)
                if (page is not None and getattr(page, "url", None))
                else None
            )
            err_details: dict[str, Any] = {
                "initialUrl": sanitized_initial,
                "exceptionType": type(exc).__name__,
            }
            if sanitized_current:
                err_details["currentUrl"] = sanitized_current
            if isinstance(exc, TimeoutError) or "Timeout" in raw_msg or "timeout" in raw_msg:
                raise EngineAppError(
                    504,
                    "FETCH_TIMEOUT",
                    (
                        f"Dynamic browser fetch timed out at step '{current_step}' for "
                        f"'{sanitized_initial}' ({self.timeout_seconds}s)."
                    ),
                    field_path="url",
                    step=current_step,
                    category="timeout",
                    recovery_hint="动态采集加载页面或等待选择器超时。请检查等待选择器是否正确，或改用人工粘贴/上传 HTML。",
                    details=err_details,
                ) from exc
            net_code = extract_safe_net_error_code(raw_msg)
            if net_code:
                err_details["netError"] = net_code
            reason = net_code or type(exc).__name__
            raise EngineAppError(
                502,
                "FETCH_UPSTREAM_ERROR",
                f"Dynamic browser fetch failed at step '{current_step}' for '{sanitized_initial}' ({reason}).",
                field_path="url",
                step=current_step,
                category="upstream_error",
                recovery_hint="动态浏览器采集失败，请检查目标站点可达性，或改用人工粘贴/上传 HTML。",
                details=err_details,
            ) from exc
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
