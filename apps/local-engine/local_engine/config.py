"""Minimal configuration and directory layout for BookSource Studio V2."""

from __future__ import annotations

from pathlib import Path

from pydantic import BaseModel, ConfigDict


class EngineConfig(BaseModel):
    """Local engine runtime configuration (no SSRF/Fake-IP restrictions)."""

    model_config = ConfigDict(extra="forbid")

    host: str = "127.0.0.1"
    port: int = 18420
    data_dir: Path = Path("data")
    web_dist_dir: Path | None = None
    default_timeout: float = 15.0
    verify_ssl: bool = True
    browser_channel: str | None = None


def ensure_data_dirs(data_dir: Path) -> dict[str, Path]:
    """Create local data subdirectories under data_dir."""
    root = data_dir.resolve()
    dirs = {
        "root": root,
        "db": root / "db",
        "snapshots": root / "snapshots",
        "profiles": root / "profiles",
    }
    for path in dirs.values():
        path.mkdir(parents=True, exist_ok=True)
    return dirs
