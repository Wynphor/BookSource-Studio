"""Configuration and structured /api/v1 error contracts for BookSource Studio Cloud API."""

from __future__ import annotations

import os
import re
import secrets
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import urlsplit

from pydantic import BaseModel, ConfigDict

DEFAULT_CLOUD_DATABASE_URL = "postgresql+psycopg://bss_cloud:bss_cloud_dev_pw@127.0.0.1:54329/bss_cloud"
_S3_BUCKET_RE = re.compile(r"^[a-z0-9][a-z0-9.-]{1,61}[a-z0-9]$")
_S3_REGION_RE = re.compile(r"^[A-Za-z0-9_-]{1,64}$")
_SAFE_PREFIX_SEG_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")
_AUTH_HDR_RE = re.compile(r"AWS4-HMAC-SHA256\s+Credential=[^,\s]+,\s*SignedHeaders=[^,\s]+,\s*Signature=[0-9a-fA-F]+")
_SIG_TOKEN_RE = re.compile(r"(X-Amz-(?:Signature|Security-Token)=)[^&\s'\"]+")


def _parse_bool_env(name: str, *, default: bool) -> bool:
    raw = os.environ.get(name)
    if raw is None or not raw.strip():
        return default
    norm = raw.strip().lower()
    if norm in ("1", "true", "yes", "on"):
        return True
    if norm in ("0", "false", "no", "off"):
        return False
    raise ValueError(f"{name} must be a boolean value ('true'/'false').")


class ApiErrorDetail(BaseModel):
    model_config = ConfigDict(extra="forbid")

    code: str
    message: str
    fieldPath: str | None = None
    requestId: str


class ApiErrorEnvelope(BaseModel):
    model_config = ConfigDict(extra="forbid")

    error: ApiErrorDetail


class CloudAppError(Exception):
    """Structured domain/security exception mapped to /api/v1 ApiErrorEnvelope."""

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
class CloudConfig:
    host: str = "127.0.0.1"
    port: int = 18520
    database_url: str = field(
        default_factory=lambda: os.environ.get("BSS_CLOUD_DATABASE_URL", DEFAULT_CLOUD_DATABASE_URL)
    )
    storage_backend: str = field(
        default_factory=lambda: os.environ.get("BSS_CLOUD_STORAGE_BACKEND", "local")
    )
    storage_dir: Path = field(
        default_factory=lambda: Path(os.environ.get("BSS_CLOUD_STORAGE_DIR", "./data/cloud-storage"))
    )
    s3_endpoint_url: str | None = field(
        default_factory=lambda: os.environ.get("BSS_CLOUD_S3_ENDPOINT_URL") or None
    )
    s3_bucket: str | None = field(
        default_factory=lambda: os.environ.get("BSS_CLOUD_S3_BUCKET") or None
    )
    s3_region: str = field(
        default_factory=lambda: os.environ.get("BSS_CLOUD_S3_REGION", "us-east-1")
    )
    s3_access_key_id: str | None = field(
        default_factory=lambda: os.environ.get("BSS_CLOUD_S3_ACCESS_KEY_ID") or None,
        repr=False,
    )
    s3_secret_access_key: str | None = field(
        default_factory=lambda: os.environ.get("BSS_CLOUD_S3_SECRET_ACCESS_KEY") or None,
        repr=False,
    )
    s3_session_token: str | None = field(
        default_factory=lambda: os.environ.get("BSS_CLOUD_S3_SESSION_TOKEN") or None,
        repr=False,
    )
    s3_key_prefix: str = field(
        default_factory=lambda: os.environ.get("BSS_CLOUD_S3_KEY_PREFIX", "")
    )
    s3_addressing_style: str = field(
        default_factory=lambda: os.environ.get("BSS_CLOUD_S3_ADDRESSING_STYLE", "path")
    )
    s3_tls_verify: bool = field(
        default_factory=lambda: _parse_bool_env("BSS_CLOUD_S3_TLS_VERIFY", default=True)
    )
    s3_ca_bundle: Path | None = field(
        default_factory=lambda: Path(v) if (v := os.environ.get("BSS_CLOUD_S3_CA_BUNDLE", "").strip()) else None
    )
    s3_timeout_seconds: float = field(
        default_factory=lambda: float(os.environ.get("BSS_CLOUD_S3_TIMEOUT_SECONDS", "15.0"))
    )
    session_ttl_seconds: int = 86400
    worker_lease_seconds: int = 30
    storage_cleanup_enabled: bool = field(
        default_factory=lambda: _parse_bool_env("BSS_CLOUD_STORAGE_CLEANUP_ENABLED", default=True)
    )
    storage_cleanup_interval_seconds: float = field(
        default_factory=lambda: float(os.environ.get("BSS_CLOUD_STORAGE_CLEANUP_INTERVAL_SECONDS", "60.0"))
    )
    storage_cleanup_batch_size: int = field(
        default_factory=lambda: int(os.environ.get("BSS_CLOUD_STORAGE_CLEANUP_BATCH_SIZE", "50"))
    )
    max_snapshot_bytes: int = 2 * 1024 * 1024
    max_export_bytes: int = 8 * 1024 * 1024
    max_package_bytes: int = 16 * 1024 * 1024
    signing_secret: str = field(
        default_factory=lambda: os.environ.get("BSS_CLOUD_SIGNING_SECRET") or secrets.token_urlsafe(32),
        repr=False,
    )
    allow_registration: bool = True
    allowed_origins: list[str] = field(default_factory=lambda: os.environ.get("BSS_CLOUD_ALLOWED_ORIGINS", "").split(","))

    def __post_init__(self) -> None:
        backend = (self.storage_backend or "local").strip().lower()
        if backend not in ("local", "s3"):
            raise ValueError(
                f"Unsupported BSS_CLOUD_STORAGE_BACKEND '{self.storage_backend}'; expected 'local' or 's3'."
            )
        self.storage_backend = backend

        if backend == "s3":
            ep_raw = (self.s3_endpoint_url or "").strip()
            ep_parts = urlsplit(ep_raw)
            if (
                not ep_raw
                or ep_parts.scheme not in ("http", "https")
                or not ep_parts.hostname
                or ep_parts.username is not None
                or ep_parts.password is not None
                or ep_parts.query
                or ep_parts.fragment
                or any(ch.isspace() for ch in ep_raw)
            ):
                raise ValueError(
                    "BSS_CLOUD_S3_ENDPOINT_URL must be an explicit http(s) URL without embedded credentials, query, or fragment."
                )
            self.s3_endpoint_url = ep_raw.rstrip("/")

            bucket = (self.s3_bucket or "").strip()
            if not _S3_BUCKET_RE.fullmatch(bucket) or ".." in bucket:
                raise ValueError("BSS_CLOUD_S3_BUCKET must be a valid 3-63 character lowercase S3 bucket name.")
            self.s3_bucket = bucket

            region = (self.s3_region or "").strip()
            if not _S3_REGION_RE.fullmatch(region):
                raise ValueError("BSS_CLOUD_S3_REGION must be non-empty and contain only [A-Za-z0-9_-].")
            self.s3_region = region

            access_key = (self.s3_access_key_id or "").strip()
            secret_key = (self.s3_secret_access_key or "").strip()
            if not access_key or not secret_key:
                raise ValueError(
                    "BSS_CLOUD_S3_ACCESS_KEY_ID and BSS_CLOUD_S3_SECRET_ACCESS_KEY are required when BSS_CLOUD_STORAGE_BACKEND=s3."
                )
            self.s3_access_key_id = access_key
            self.s3_secret_access_key = secret_key
            self.s3_session_token = self.s3_session_token.strip() if self.s3_session_token and self.s3_session_token.strip() else None

            style = (self.s3_addressing_style or "path").strip().lower()
            if style not in ("path", "virtual"):
                raise ValueError("BSS_CLOUD_S3_ADDRESSING_STYLE must be 'path' or 'virtual'.")
            self.s3_addressing_style = style

            clean_prefix = (self.s3_key_prefix or "").strip().replace("\\", "/").strip("/")
            if clean_prefix:
                segs = clean_prefix.split("/")
                for seg in segs:
                    if not seg or seg == ".." or not _SAFE_PREFIX_SEG_RE.fullmatch(seg):
                        raise ValueError(
                            "BSS_CLOUD_S3_KEY_PREFIX segments must contain only safe [A-Za-z0-9._-] characters without traversal."
                        )
            self.s3_key_prefix = clean_prefix

            if float(self.s3_timeout_seconds) <= 0:
                raise ValueError("BSS_CLOUD_S3_TIMEOUT_SECONDS must be positive.")
            self.s3_timeout_seconds = float(self.s3_timeout_seconds)

        if float(self.storage_cleanup_interval_seconds) <= 0:
            raise ValueError("BSS_CLOUD_STORAGE_CLEANUP_INTERVAL_SECONDS must be positive.")
        self.storage_cleanup_interval_seconds = float(self.storage_cleanup_interval_seconds)
        batch_size = int(self.storage_cleanup_batch_size)
        if batch_size < 1 or batch_size > 500:
            raise ValueError("BSS_CLOUD_STORAGE_CLEANUP_BATCH_SIZE must be between 1 and 500.")
        self.storage_cleanup_batch_size = batch_size

        origins: set[str] = set()
        for value in self.allowed_origins:
            value = value.strip()
            if not value:
                continue
            url = urlsplit(value)
            port = url.port
            if (
                url.scheme not in ("http", "https") or not url.hostname or url.username is not None
                or url.path not in ("", "/") or url.query or url.fragment
                or any(char.isspace() for char in value) or "*" in value
            ):
                raise ValueError("BSS_CLOUD_ALLOWED_ORIGINS must list explicit HTTP(S) origins.")
            host = f"[{url.hostname}]" if ":" in url.hostname else url.hostname
            default_port = 443 if url.scheme == "https" else 80
            origins.add(f"{url.scheme}://{host}:{port}" if port is not None and port != default_port else f"{url.scheme}://{host}")
        self.allowed_origins = sorted(origins)


def redact_storage_text(text: str, config: CloudConfig | None = None) -> str:
    """Scrub storage credentials and AWS SigV4 tokens/signatures from log or error messages."""
    clean = str(text)
    if config is not None:
        for secret in (config.s3_secret_access_key, config.s3_session_token, config.s3_access_key_id):
            if secret and secret in clean:
                clean = clean.replace(secret, "[REDACTED]")
    clean = _AUTH_HDR_RE.sub("AWS4-HMAC-SHA256 [REDACTED]", clean)
    clean = _SIG_TOKEN_RE.sub(r"\1[REDACTED]", clean)
    return clean
