"""Configuration and isolated data directory layout for the Local Engine."""

from __future__ import annotations

import ipaddress
import os
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator


class EngineConfig(BaseModel):
    """Runtime configuration enforcing loopback binding and explicit origin/target policies."""

    model_config = ConfigDict(extra="forbid")

    host: str = "127.0.0.1"
    port: int = 18420
    data_dir: Path = Path("data")
    web_dist_dir: Path | None = None
    allowed_cross_origins: list[str] = Field(default_factory=list)
    pairing_ttl_seconds: int = 120
    max_upload_bytes: int = 512 * 1024
    max_fetch_bytes: int = 2 * 1024 * 1024
    runtime_mode: Literal["production", "controlled_test"] = "production"
    allowed_fetch_hosts: list[str] = Field(default_factory=list)
    controlled_test_ca_file: Path | None = None
    default_fetch_timeout_seconds: float = Field(default=10.0, gt=0.0, le=60.0)
    max_fetch_redirects: int = Field(default=5, ge=0, le=10)
    browser_channel: str = "chrome"
    credential_backend: Literal["auto", "windows_credential_manager", "session_memory"] = "auto"
    credential_namespace: str | None = None
    snapshot_cleanup_enabled: bool = False
    snapshot_cleanup_interval_seconds: float = Field(default=3600.0, gt=0.0, le=2592000.0)

    @field_validator("host")
    @classmethod
    def _validate_loopback_host(cls, v: str) -> str:
        cleaned = v.strip()
        try:
            addr = ipaddress.ip_address(cleaned)
        except ValueError as exc:
            raise ValueError(f"Engine host '{cleaned}' must be a literal loopback IP (127.0.0.1 or ::1).") from exc
        if not addr.is_loopback:
            raise ValueError(f"Engine host '{cleaned}' is not a loopback address; binding non-loopback is forbidden.")
        return cleaned

    @field_validator("allowed_cross_origins")
    @classmethod
    def _validate_cross_origins(cls, origins: list[str]) -> list[str]:
        normalized: list[str] = []
        for origin in origins:
            o = origin.strip().rstrip("/")
            if not o or o == "*" or "*" in o:
                raise ValueError(f"Wildcard or empty cross-origin '{origin}' is forbidden.")
            if not (o.startswith("https://") or o.startswith("http://")):
                raise ValueError(f"Cross-origin '{origin}' must include http:// or https:// scheme.")
            normalized.append(o)
        return normalized

    @model_validator(mode="after")
    def _isolate_test_fetch_exceptions(self) -> EngineConfig:
        if self.runtime_mode == "production":
            if any(h.strip() for h in self.allowed_fetch_hosts):
                raise ValueError(
                    "Test fetch allowlist exceptions (allowed_fetch_hosts) are forbidden in production EngineConfig."
                )
            if self.controlled_test_ca_file is not None:
                raise ValueError(
                    "controlled_test_ca_file is forbidden in production EngineConfig."
                )
        return self


def ensure_data_layout(data_dir: Path) -> dict[str, Path]:
    """Create isolated application subdirectories under data_dir."""
    root = data_dir.resolve()
    subdirs = {
        "root": root,
        "profiles": root / "profiles",
        "snapshots": root / "snapshots",
        "db": root / "db",
        "exports": root / "exports",
    }
    for key, path in subdirs.items():
        if key == "profiles" and os.path.lexists(path):
            # Never follow or normalize an existing profiles symlink/junction during startup layout.
            continue
        path.mkdir(parents=True, exist_ok=True)
    return subdirs
