"""Owner- & project-isolated private object storage with SHA-256 and byte-size enforcement."""

from __future__ import annotations

import hashlib
import os
import re
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

from .config import CloudAppError

ObjectKind = Literal["snapshots", "exports", "uploads"]
_SAFE_SEGMENT_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")


@dataclass(frozen=True, slots=True)
class StoredObject:
    storage_key: str
    sha256: str
    byte_size: int


def _validate_segment(value: str, label: str) -> str:
    clean = value.strip()
    if not clean or "/" in clean or "\\" in clean or ".." in clean or not _SAFE_SEGMENT_RE.fullmatch(clean):
        raise CloudAppError(
            422,
            "INVALID_STORAGE_PATH",
            f"Invalid {label} segment for private object storage.",
            field_path=label,
        )
    return clean


class PrivateObjectStorage:
    """Local filesystem-backed private object store partitioned strictly by owner and project."""

    def __init__(self, root_dir: Path, *, max_object_bytes: int = 8 * 1024 * 1024) -> None:
        self._root = root_dir.resolve()
        self._root.mkdir(parents=True, exist_ok=True)
        self._max_object_bytes = max_object_bytes

    @property
    def root_dir(self) -> Path:
        return self._root

    @staticmethod
    def build_key(owner_id: str, project_id: str, kind: ObjectKind, object_name: str) -> str:
        safe_owner = _validate_segment(owner_id, "ownerId")
        safe_project = _validate_segment(project_id, "projectId")
        safe_name = _validate_segment(object_name, "objectName")
        if kind not in ("snapshots", "exports", "uploads"):
            raise CloudAppError(422, "INVALID_STORAGE_KIND", f"Unsupported object kind '{kind}'.")
        return f"owners/{safe_owner}/projects/{safe_project}/{kind}/{safe_name}"

    def _resolve_key(self, storage_key: str) -> Path:
        normalized = storage_key.replace("\\", "/").lstrip("/")
        parts = normalized.split("/")
        if len(parts) != 6 or parts[0] != "owners" or parts[2] != "projects" or parts[4] not in ("snapshots", "exports", "uploads"):
            raise CloudAppError(403, "INVALID_STORAGE_KEY", "Malformed private object storage key.")
        _validate_segment(parts[1], "ownerId")
        _validate_segment(parts[3], "projectId")
        _validate_segment(parts[5], "objectName")

        candidate = (self._root / normalized).resolve()
        if self._root not in candidate.parents:
            raise CloudAppError(403, "STORAGE_PATH_ESCAPE", "Private storage key escapes root directory.")
        # Also verify no intermediate existing parent is a symlink escaping root
        cur = self._root
        for seg in parts[:-1]:
            cur = cur / seg
            if cur.exists() and cur.is_symlink():
                raise CloudAppError(403, "STORAGE_SYMLINK_FORBIDDEN", "Symlinks are forbidden inside private storage.")
        return candidate

    def put_bytes(
        self,
        *,
        owner_id: str,
        project_id: str,
        kind: ObjectKind,
        object_name: str,
        data: bytes,
        expected_sha256: str | None = None,
        expected_byte_size: int | None = None,
        max_bytes: int | None = None,
    ) -> StoredObject:
        limit = self._max_object_bytes if max_bytes is None else max_bytes
        actual_size = len(data)
        if actual_size == 0:
            raise CloudAppError(422, "EMPTY_OBJECT_PAYLOAD", "Private storage rejects empty payloads.")
        if actual_size > limit:
            raise CloudAppError(
                413,
                "STORAGE_PAYLOAD_TOO_LARGE",
                f"Object byteSize {actual_size} exceeds maximum {limit}.",
            )
        if expected_byte_size is not None and actual_size != expected_byte_size:
            raise CloudAppError(
                422,
                "OBJECT_SIZE_MISMATCH",
                f"Provided byteSize {expected_byte_size} does not match actual {actual_size}.",
                field_path="byteSize",
            )
        actual_sha = hashlib.sha256(data).hexdigest()
        if expected_sha256 is not None and expected_sha256.strip().lower() != actual_sha:
            raise CloudAppError(
                422,
                "OBJECT_DIGEST_MISMATCH",
                f"Provided sha256 '{expected_sha256}' does not match actual '{actual_sha}'.",
                field_path="sha256",
            )

        storage_key = self.build_key(owner_id, project_id, kind, object_name)
        target = self._resolve_key(storage_key)
        target.parent.mkdir(parents=True, exist_ok=True)
        tmp_path = target.with_name(f".{target.name}.{uuid.uuid4().hex}.tmp")
        with open(tmp_path, "wb") as fh:
            fh.write(data)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp_path, target)
        return StoredObject(storage_key=storage_key, sha256=actual_sha, byte_size=actual_size)

    def get_bytes(
        self,
        storage_key: str,
        *,
        expected_owner_id: str,
        expected_project_id: str,
        expected_sha256: str | None = None,
        expected_byte_size: int | None = None,
    ) -> bytes:
        safe_owner = _validate_segment(expected_owner_id, "ownerId")
        safe_project = _validate_segment(expected_project_id, "projectId")
        required_prefix = f"owners/{safe_owner}/projects/{safe_project}/"
        if not storage_key.startswith(required_prefix):
            raise CloudAppError(
                403,
                "STORAGE_SCOPE_VIOLATION",
                "Storage object does not belong to the authenticated owner and project.",
            )
        target = self._resolve_key(storage_key)
        if target.is_symlink() or not target.is_file():
            raise CloudAppError(
                404,
                "STORAGE_OBJECT_MISSING",
                f"Private object '{storage_key}' was not found.",
            )
        data = target.read_bytes()
        if expected_byte_size is not None and len(data) != expected_byte_size:
            raise CloudAppError(
                500,
                "STORAGE_INTEGRITY_MISMATCH",
                f"Stored object '{storage_key}' byteSize mismatch (expected {expected_byte_size}, got {len(data)}).",
            )
        actual_sha = hashlib.sha256(data).hexdigest()
        if expected_sha256 is not None and actual_sha != expected_sha256.lower():
            raise CloudAppError(
                500,
                "STORAGE_INTEGRITY_MISMATCH",
                f"Stored object '{storage_key}' sha256 mismatch (expected {expected_sha256}, got {actual_sha}).",
            )
        return data

    def delete_key(self, storage_key: str) -> None:
        try:
            target = self._resolve_key(storage_key)
        except CloudAppError:
            return
        if target.is_file() and not target.is_symlink():
            target.unlink(missing_ok=True)
