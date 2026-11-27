"""Loopback, Host/Origin, session/pairing auth, and SSRF target policies."""

from __future__ import annotations

import asyncio
import ipaddress
import secrets
import socket
import time
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from typing import Any
from urllib.parse import urlparse

from pydantic import BaseModel, ConfigDict


class ApiErrorDetail(BaseModel):
    model_config = ConfigDict(extra="forbid")

    code: str
    message: str
    fieldPath: str | None = None
    requestId: str


class ApiErrorEnvelope(BaseModel):
    model_config = ConfigDict(extra="forbid")

    error: ApiErrorDetail


class EngineAppError(Exception):
    """Structured domain/security exception mapped to ApiErrorEnvelope."""

    def __init__(
        self,
        status_code: int,
        code: str,
        message: str,
        field_path: str | None = None,
    ) -> None:
        self.status_code = status_code
        self.code = code
        self.message = message
        self.field_path = field_path
        super().__init__(message)


@dataclass(slots=True)
class SessionRecord:
    token: str
    origin: str
    mode: str  # "same-origin" | "paired-cross-origin"
    created_at: float
    expires_at: float | None = None


class SessionManager:
    """In-memory bearer token registry bound to origin."""

    def __init__(self) -> None:
        self._sessions: dict[str, SessionRecord] = {}

    def issue(self, *, origin: str, mode: str, ttl_seconds: int | None = None) -> SessionRecord:
        token = secrets.token_urlsafe(32)
        now = time.monotonic()
        expires_at = now + ttl_seconds if ttl_seconds is not None else None
        record = SessionRecord(
            token=token,
            origin=origin,
            mode=mode,
            created_at=now,
            expires_at=expires_at,
        )
        self._sessions[token] = record
        return record

    def authenticate(self, auth_header: str | None, request_origin: str | None) -> SessionRecord:
        if not auth_header or not auth_header.startswith("Bearer "):
            raise EngineAppError(401, "UNAUTHORIZED", "Missing or malformed Bearer authorization token.")
        token = auth_header.removeprefix("Bearer ").strip()
        record = self._sessions.get(token)
        if record is None:
            raise EngineAppError(401, "INVALID_SESSION", "Session token is invalid or has been revoked.")
        if record.expires_at is not None and time.monotonic() > record.expires_at:
            self._sessions.pop(token, None)
            raise EngineAppError(401, "SESSION_EXPIRED", "Session token has expired.")
        if request_origin and request_origin != record.origin:
            raise EngineAppError(
                403,
                "ORIGIN_MISMATCH",
                f"Request Origin '{request_origin}' does not match session Origin '{record.origin}'.",
            )
        return record

    def revoke_all(self) -> None:
        self._sessions.clear()


@dataclass(slots=True)
class PairingCodeRecord:
    code: str
    expires_at: float
    used: bool = False


class PairingManager:
    """Single-use, short-lived pairing code manager for explicit cross-origin pairing."""

    def __init__(self, default_ttl_seconds: int = 120) -> None:
        self._default_ttl_seconds = default_ttl_seconds
        self._codes: dict[str, PairingCodeRecord] = {}

    def issue_code(self, ttl_seconds: int | None = None) -> str:
        ttl = self._default_ttl_seconds if ttl_seconds is None else ttl_seconds
        code = secrets.token_urlsafe(18)
        self._codes[code] = PairingCodeRecord(
            code=code,
            expires_at=time.monotonic() + ttl,
            used=False,
        )
        return code

    def redeem(self, code: str) -> None:
        record = self._codes.get(code)
        if record is None:
            raise EngineAppError(401, "PAIRING_CODE_INVALID", "Pairing code is invalid.", field_path="code")
        if record.used:
            raise EngineAppError(
                401,
                "PAIRING_CODE_REPLAYED",
                "Pairing code has already been redeemed.",
                field_path="code",
            )
        if time.monotonic() > record.expires_at:
            raise EngineAppError(
                401,
                "PAIRING_CODE_EXPIRED",
                "Pairing code has expired.",
                field_path="code",
            )
        record.used = True


def build_allowed_hosts(host: str, port: int) -> set[str]:
    """Build exact allowed Host header values for loopback binding."""
    allowed = {f"{host}:{port}", f"localhost:{port}"}
    if host == "::1":
        allowed.add(f"[::1]:{port}")
    return allowed


def build_same_origins(host: str, port: int) -> set[str]:
    """Build exact same-origin values served by the local engine."""
    origins = {f"http://{host}:{port}", f"http://localhost:{port}"}
    if host == "::1":
        origins.add(f"http://[::1]:{port}")
    return origins


_DNS_EXECUTOR = ThreadPoolExecutor(max_workers=8, thread_name_prefix="bss-dns")

_NON_PUBLIC_IPV4_NETS = (
    ipaddress.IPv4Network("0.0.0.0/8"),
    ipaddress.IPv4Network("10.0.0.0/8"),
    ipaddress.IPv4Network("100.64.0.0/10"),
    ipaddress.IPv4Network("127.0.0.0/8"),
    ipaddress.IPv4Network("169.254.0.0/16"),
    ipaddress.IPv4Network("172.16.0.0/12"),
    ipaddress.IPv4Network("192.0.0.0/24"),
    ipaddress.IPv4Network("192.0.2.0/24"),
    ipaddress.IPv4Network("192.88.99.0/24"),
    ipaddress.IPv4Network("192.168.0.0/16"),
    ipaddress.IPv4Network("198.18.0.0/15"),
    ipaddress.IPv4Network("198.51.100.0/24"),
    ipaddress.IPv4Network("203.0.113.0/24"),
    ipaddress.IPv4Network("224.0.0.0/4"),
    ipaddress.IPv4Network("240.0.0.0/4"),
    ipaddress.IPv4Network("255.255.255.255/32"),
)

_NAT64_NETS = (
    ipaddress.IPv6Network("64:ff9b::/96"),
    ipaddress.IPv6Network("64:ff9b:1::/48"),
)


class TargetUrlPolicy:
    """Outbound URL and SSRF target validation policy with default-deny public IP enforcement."""

    def __init__(
        self,
        allowed_fetch_hosts: list[str] | None = None,
        *,
        dns_resolver: Callable[[str, int], list[str]] | None = None,
        strict_public_only: bool = False,
    ) -> None:
        cleaned_hosts = {h.strip().lower() for h in (allowed_fetch_hosts or []) if h.strip()}
        if strict_public_only and cleaned_hosts:
            raise ValueError("allowed_fetch_hosts exceptions are forbidden when strict_public_only=True.")
        self.strict_public_only = strict_public_only
        self.allowed_fetch_hosts = cleaned_hosts
        self._dns_resolver = dns_resolver or self._default_dns_resolve

    @classmethod
    def for_production(
        cls,
        *,
        dns_resolver: Callable[[str, int], list[str]] | None = None,
    ) -> TargetUrlPolicy:
        """Create strict production policy allowing only verified public destinations."""
        return cls(allowed_fetch_hosts=None, dns_resolver=dns_resolver, strict_public_only=True)

    @classmethod
    def for_controlled_test(
        cls,
        allowed_fetch_hosts: list[str],
        *,
        dns_resolver: Callable[[str, int], list[str]] | None = None,
    ) -> TargetUrlPolicy:
        """Create controlled-test policy isolating explicit local fixture allowlist exceptions."""
        return cls(allowed_fetch_hosts=allowed_fetch_hosts, dns_resolver=dns_resolver, strict_public_only=False)

    @staticmethod
    def _default_dns_resolve(hostname: str, port: int) -> list[str]:
        addr_infos = socket.getaddrinfo(hostname, port, type=socket.SOCK_STREAM)
        ips: list[str] = []
        for _family, _type, _proto, _canonname, sockaddr in addr_infos:
            ip_str = sockaddr[0].split("%")[0]
            if ip_str not in ips:
                ips.append(ip_str)
        return ips

    @staticmethod
    def _safe_parse_port(parsed: Any) -> int:
        scheme = parsed.scheme.lower()
        try:
            port = parsed.port
        except ValueError as exc:
            raise EngineAppError(
                403,
                "INVALID_URL_PORT",
                f"Target URL has an invalid port: {exc}",
                field_path="url",
            ) from exc
        if port is None:
            return 443 if scheme == "https" else 80
        if not (1 <= port <= 65535):
            raise EngineAppError(
                403,
                "INVALID_URL_PORT",
                f"Target URL port {port} is out of range.",
                field_path="url",
            )
        return port

    @staticmethod
    def _host_port_key(parsed: Any, port: int) -> str:
        host = (parsed.hostname or "").lower()
        return f"{host}:{port}"

    @classmethod
    def is_public_ip(cls, ip_str: str) -> bool:
        """Default-deny check returning True strictly for globally routable public unicast IPs."""
        clean = ip_str.split("%")[0].strip()
        ip = ipaddress.ip_address(clean)

        if isinstance(ip, ipaddress.IPv6Address):
            if ip.ipv4_mapped is not None:
                return cls.is_public_ip(str(ip.ipv4_mapped))
            if ip.sixtofour is not None or ip.teredo is not None:
                return False
            if any(ip in net for net in _NAT64_NETS):
                return False

        if not ip.is_global:
            return False
        if (
            ip.is_private
            or ip.is_loopback
            or ip.is_link_local
            or ip.is_multicast
            or ip.is_reserved
            or ip.is_unspecified
        ):
            return False

        if isinstance(ip, ipaddress.IPv4Address):
            if any(ip in net for net in _NON_PUBLIC_IPV4_NETS):
                return False

        return True

    @classmethod
    def _is_non_public_ip(cls, ip_str: str) -> bool:
        return not cls.is_public_ip(ip_str)

    def is_explicitly_allowlisted(self, raw_url: str) -> bool:
        if self.strict_public_only:
            return False
        try:
            parsed = urlparse(raw_url.strip())
            scheme = parsed.scheme.lower()
            if scheme not in ("http", "https") or not parsed.hostname:
                return False
            if parsed.username or parsed.password:
                return False
            port = self._safe_parse_port(parsed)
        except EngineAppError:
            return False
        except ValueError:
            return False
        return self._host_port_key(parsed, port) in self.allowed_fetch_hosts

    def _validate_resolved_ips(self, clean_host: str, port: int, ips: list[str]) -> list[str]:
        if not ips:
            raise EngineAppError(
                502,
                "DNS_RESOLUTION_FAILED",
                f"No IP addresses returned for target host '{clean_host}'.",
                field_path="url",
            )
        host_port = f"{clean_host}:{port}"
        if not self.strict_public_only and host_port in self.allowed_fetch_hosts:
            return ips

        for ip_str in ips:
            try:
                if not self.is_public_ip(ip_str):
                    raise EngineAppError(
                        403,
                        "DISALLOWED_TARGET_ADDRESS",
                        f"Target '{host_port}' resolved to non-public address '{ip_str}'.",
                        field_path="url",
                    )
            except ValueError as exc:
                raise EngineAppError(
                    502,
                    "DNS_RESOLUTION_FAILED",
                    f"Resolver returned invalid IP '{ip_str}' for '{clean_host}'.",
                    field_path="url",
                ) from exc
        return ips

    def _prepare_host_and_literal(self, hostname: str, port: int) -> tuple[str, str | None]:
        if not (1 <= port <= 65535):
            raise EngineAppError(
                403,
                "INVALID_URL_PORT",
                f"Target port {port} is out of range.",
                field_path="url",
            )
        clean_host = hostname.strip().strip("[]").lower()
        if not clean_host:
            raise EngineAppError(
                403,
                "INVALID_TARGET_HOST",
                "Target host is empty.",
                field_path="url",
            )
        try:
            literal_ip = str(ipaddress.ip_address(clean_host.split("%")[0]))
        except ValueError:
            literal_ip = None
        return clean_host, literal_ip

    def _check_literal_ip(self, clean_host: str, port: int, literal_ip: str) -> list[str]:
        host_port = f"{clean_host}:{port}"
        if not self.strict_public_only and host_port in self.allowed_fetch_hosts:
            return [literal_ip]
        if not self.is_public_ip(literal_ip):
            raise EngineAppError(
                403,
                "DISALLOWED_TARGET_ADDRESS",
                f"Target '{host_port}' is non-public address '{literal_ip}'.",
                field_path="url",
            )
        return [literal_ip]

    def resolve_and_validate_endpoints(self, hostname: str, port: int) -> list[str]:
        """Resolve hostname synchronously and return validated IPs."""
        clean_host, literal_ip = self._prepare_host_and_literal(hostname, port)
        if literal_ip is not None:
            return self._check_literal_ip(clean_host, port, literal_ip)

        try:
            ips = self._dns_resolver(clean_host, port)
        except socket.gaierror as exc:
            raise EngineAppError(
                502,
                "DNS_RESOLUTION_FAILED",
                f"Failed to resolve target host '{clean_host}': {exc}",
                field_path="url",
            ) from exc

        return self._validate_resolved_ips(clean_host, port, ips)

    async def resolve_and_validate_endpoints_async(
        self,
        hostname: str,
        port: int,
        *,
        timeout: float | None = None,
    ) -> list[str]:
        """Resolve hostname without blocking the event loop, enforcing optional timeout budget."""
        clean_host, literal_ip = self._prepare_host_and_literal(hostname, port)
        if literal_ip is not None:
            return self._check_literal_ip(clean_host, port, literal_ip)

        loop = asyncio.get_running_loop()
        fut = loop.run_in_executor(_DNS_EXECUTOR, self._dns_resolver, clean_host, port)
        try:
            if timeout is not None:
                if timeout <= 0:
                    raise TimeoutError("DNS timeout budget exhausted")
                ips = await asyncio.wait_for(asyncio.shield(fut), timeout=timeout)
            else:
                ips = await fut
        except TimeoutError as exc:
            raise EngineAppError(
                504,
                "FETCH_TIMEOUT",
                f"DNS resolution timed out for '{clean_host}'.",
                field_path="url",
            ) from exc
        except socket.gaierror as exc:
            raise EngineAppError(
                502,
                "DNS_RESOLUTION_FAILED",
                f"Failed to resolve target host '{clean_host}': {exc}",
                field_path="url",
            ) from exc

        return self._validate_resolved_ips(clean_host, port, ips)

    def resolve_and_validate_endpoint(self, hostname: str, port: int) -> str:
        return self.resolve_and_validate_endpoints(hostname, port)[0]

    def _parse_and_check_url_syntax(self, raw_url: str) -> tuple[str, str, int]:
        candidate = raw_url.strip()
        try:
            parsed = urlparse(candidate)
        except ValueError as exc:
            raise EngineAppError(
                403,
                "INVALID_URL",
                f"Malformed target URL: {exc}",
                field_path="url",
            ) from exc

        scheme = parsed.scheme.lower()
        if scheme not in ("http", "https") or not parsed.hostname:
            raise EngineAppError(
                403,
                "DISALLOWED_URL_SCHEME",
                f"Target URL scheme '{scheme or 'none'}' is not allowed.",
                field_path="url",
            )
        if parsed.username or parsed.password:
            raise EngineAppError(
                403,
                "URL_USERINFO_FORBIDDEN",
                "Target URL must not contain embedded credentials.",
                field_path="url",
            )

        port = self._safe_parse_port(parsed)
        return candidate, parsed.hostname, port

    def validate_url(self, raw_url: str) -> str:
        candidate, hostname, port = self._parse_and_check_url_syntax(raw_url)
        self.resolve_and_validate_endpoint(hostname, port)
        return candidate

    async def validate_url_async(self, raw_url: str, *, timeout: float | None = None) -> str:
        candidate, hostname, port = self._parse_and_check_url_syntax(raw_url)
        await self.resolve_and_validate_endpoints_async(hostname, port, timeout=timeout)
        return candidate


def validate_ai_provider_endpoint(raw_url: str) -> str:
    """Validate manual OpenAI-compatible endpoint URL (allows loopback/public, blocks link-local metadata & userinfo)."""
    candidate = raw_url.strip().rstrip("/")
    try:
        parsed = urlparse(candidate)
    except ValueError as exc:
        raise EngineAppError(422, "INVALID_PROVIDER_ENDPOINT", f"Malformed endpoint URL: {exc}", field_path="endpoint") from exc

    scheme = parsed.scheme.lower()
    if scheme not in ("http", "https") or not parsed.hostname:
        raise EngineAppError(
            422,
            "INVALID_PROVIDER_ENDPOINT",
            "Provider endpoint must be an http:// or https:// URL.",
            field_path="endpoint",
        )
    if parsed.username or parsed.password:
        raise EngineAppError(
            422,
            "URL_USERINFO_FORBIDDEN",
            "Provider endpoint must not contain embedded credentials.",
            field_path="endpoint",
        )
    try:
        port = parsed.port
    except ValueError as exc:
        raise EngineAppError(422, "INVALID_URL_PORT", f"Invalid endpoint port: {exc}", field_path="endpoint") from exc
    if port is not None and not (1 <= port <= 65535):
        raise EngineAppError(422, "INVALID_URL_PORT", "Endpoint port out of range.", field_path="endpoint")

    host = parsed.hostname.strip().strip("[]").lower()
    try:
        ip = ipaddress.ip_address(host.split("%")[0])
        if ip.is_link_local or ip.is_multicast or ip.is_unspecified:
            raise EngineAppError(
                403,
                "DISALLOWED_PROVIDER_ADDRESS",
                f"Provider endpoint address '{ip}' is forbidden.",
                field_path="endpoint",
            )
    except ValueError:
        pass

    return candidate
