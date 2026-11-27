"""Configuration and structured /api/v1 error contracts for BookSource Studio Cloud API."""

from __future__ import annotations

import os
import secrets
from dataclasses import dataclass, field
from pathlib import Path

from pydantic import BaseModel, ConfigDict

DEFAULT_CLOUD_DATABASE_URL = "postgresql+psycopg://bss_cloud:bss_cloud_dev_pw@127.0.0.1:54329/bss_cloud"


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
    storage_dir: Path = field(
        default_factory=lambda: Path(os.environ.get("BSS_CLOUD_STORAGE_DIR", "./data/cloud-storage"))
    )
    session_ttl_seconds: int = 86400
    worker_lease_seconds: int = 30
    max_snapshot_bytes: int = 2 * 1024 * 1024
    max_export_bytes: int = 8 * 1024 * 1024
    max_package_bytes: int = 16 * 1024 * 1024
    signing_secret: str = field(
        default_factory=lambda: os.environ.get("BSS_CLOUD_SIGNING_SECRET") or secrets.token_urlsafe(32)
    )
    allow_registration: bool = True
