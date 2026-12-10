"""SQLite engine configuration, migrations, optimistic concurrency updates, and atomic file IO."""

from __future__ import annotations

import hashlib
import json
import os
import stat
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from alembic import command
from alembic.config import Config
from sqlalchemy import Engine, create_engine, event, select, update
from sqlalchemy.orm import Session, sessionmaker

from core.source_spec import canonical_spec_sha256

from .models import PageSnapshot, Project


class RevisionConflictError(Exception):
    """Raised when an optimistic concurrency update hits a stale expectedRevision."""


def _alembic_config(db_path: Path) -> Config:
    db_dir = Path(__file__).resolve().parent
    local_engine_root = db_dir.parent.parent
    cfg = Config(str(local_engine_root / "alembic.ini"))
    cfg.set_main_option("script_location", str(db_dir / "migrations"))
    cfg.set_main_option("sqlalchemy.url", f"sqlite:///{db_path.resolve().as_posix()}")
    return cfg


def run_migrations(db_path: Path) -> None:
    """Run Alembic migrations to head for the target SQLite database."""
    resolved = db_path.resolve()
    resolved.parent.mkdir(parents=True, exist_ok=True)
    command.upgrade(_alembic_config(resolved), "head")


def create_sqlite_engine(db_path: Path) -> Engine:
    db_path = db_path.resolve()
    db_path.parent.mkdir(parents=True, exist_ok=True)
    engine = create_engine(
        f"sqlite:///{db_path.as_posix()}",
        connect_args={"timeout": 5.0},
        future=True,
    )

    @event.listens_for(engine, "connect")
    def _set_sqlite_pragmas(dbapi_connection, _connection_record) -> None:
        cursor = dbapi_connection.cursor()
        cursor.execute("PRAGMA foreign_keys=ON")
        cursor.execute("PRAGMA journal_mode=WAL")
        cursor.execute("PRAGMA busy_timeout=5000")
        cursor.close()

    return engine


def create_session_factory(engine: Engine) -> sessionmaker[Session]:
    return sessionmaker(bind=engine, autoflush=False, expire_on_commit=False, future=True)


def update_project_name(
    session: Session,
    *,
    project_id: str,
    new_name: str,
    expected_revision: int,
) -> int:
    """Update project name using optimistic revision check; returns new revision."""
    stmt = (
        update(Project)
        .where(Project.id == project_id, Project.revision == expected_revision)
        .values(
            name=new_name,
            revision=expected_revision + 1,
            updated_at=datetime.now(timezone.utc),
        )
    )
    result = session.execute(stmt)
    if result.rowcount != 1:
        raise RevisionConflictError(
            f"Project '{project_id}' revision mismatch (expected {expected_revision})."
        )
    return expected_revision + 1


def resolve_snapshot_path(snapshots_dir: Path, rel_path: str, *, for_deletion: bool = False) -> Path:
    root = snapshots_dir.resolve()
    candidate = root / rel_path
    if for_deletion:
        parts = rel_path.replace("\\", "/").split("/")
        if any(part in ("", ".", "..") or ":" in part for part in parts):
            raise ValueError("Invalid relative snapshot path.")
        # Check the lexical path before resolving it so cleanup never follows a link or junction.
        candidate = root.joinpath(*parts)
        path = snapshots_dir
        for part in (None, *parts):
            if part is not None:
                path = path / part
            try:
                info = path.lstat()
            except FileNotFoundError:
                break
            reparse_flag = getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400)
            if stat.S_ISLNK(info.st_mode) or getattr(info, "st_file_attributes", 0) & reparse_flag:
                raise ValueError("Linked snapshot paths cannot be deleted.")
    target = candidate.resolve()
    if root not in target.parents or (for_deletion and target != candidate):
        raise ValueError(f"Snapshot rel_path '{rel_path}' escapes snapshots directory.")
    return target


def write_snapshot_atomic(
    snapshots_dir: Path,
    rel_path: str,
    content_bytes: bytes,
) -> tuple[Path, str, int]:
    """Write snapshot via temp file + os.replace and return (path, sha256, byte_size)."""
    root = snapshots_dir.resolve()
    root.mkdir(parents=True, exist_ok=True)
    target = resolve_snapshot_path(root, rel_path)
    target.parent.mkdir(parents=True, exist_ok=True)

    tmp_path = target.with_name(f".{target.name}.{uuid.uuid4().hex}.tmp")
    try:
        with open(tmp_path, "wb") as fh:
            fh.write(content_bytes)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp_path, target)
    finally:
        tmp_path.unlink(missing_ok=True)

    digest = hashlib.sha256(content_bytes).hexdigest()
    return target, digest, len(content_bytes)


def find_and_clean_orphan_snapshots(
    session: Session,
    snapshots_dir: Path,
    *,
    dry_run: bool = False,
) -> list[str]:
    """Identify and optionally delete files in snapshots_dir not indexed in page_snapshots."""
    root = snapshots_dir.resolve()
    if not root.exists():
        return []
    indexed = set(session.execute(select(PageSnapshot.rel_path)).scalars().all())
    orphans: list[str] = []
    for file_path in sorted(root.rglob("*")):
        if not file_path.is_file():
            continue
        if file_path.name.endswith(".tmp"):
            continue
        rel = file_path.relative_to(root).as_posix()
        if rel not in indexed:
            orphans.append(rel)
            if not dry_run:
                file_path.unlink(missing_ok=True)
    return orphans


def compute_samples_fingerprint(stage_snapshots: dict[str, Any]) -> str:
    """Compute deterministic fingerprint over bound stage samples and optional continuation pages."""
    normalized: dict[str, Any] = {}
    for stage, info in sorted(stage_snapshots.items()):
        if isinstance(info, list):
            items_norm: list[dict[str, Any]] = []
            for item in info:
                entry = {
                    "snapshotId": item.get("snapshotId", ""),
                    "pageUrl": item.get("pageUrl", ""),
                    "sha256": item.get("sha256", ""),
                }
                if item.get("requestedUrl"):
                    entry["requestedUrl"] = item["requestedUrl"]
                items_norm.append(entry)
            normalized[stage] = items_norm
        else:
            entry = {
                "snapshotId": info.get("snapshotId", ""),
                "pageUrl": info.get("pageUrl", ""),
                "sha256": info.get("sha256", ""),
            }
            if info.get("requestedUrl"):
                entry["requestedUrl"] = info["requestedUrl"]
            normalized[stage] = entry
    canonical = json.dumps(normalized, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def write_export_atomic(
    exports_dir: Path,
    rel_path: str,
    content_bytes: bytes,
) -> tuple[Path, str, int]:
    """Write export artifact via temp file + os.replace."""
    return write_snapshot_atomic(exports_dir, rel_path, content_bytes)


def read_snapshot_verified(
    snapshots_dir: Path,
    rel_path: str,
    expected_sha256: str,
) -> str:
    """Read snapshot HTML from disk and verify SHA-256 integrity."""
    target = resolve_snapshot_path(snapshots_dir, rel_path)
    if not target.is_file():
        raise FileNotFoundError(f"Snapshot file '{rel_path}' is missing.")
    raw = target.read_bytes()
    actual_sha = hashlib.sha256(raw).hexdigest()
    if actual_sha != expected_sha256.lower():
        raise ValueError(
            f"Snapshot '{rel_path}' integrity mismatch: expected {expected_sha256}, got {actual_sha}."
        )
    return raw.decode("utf-8")
