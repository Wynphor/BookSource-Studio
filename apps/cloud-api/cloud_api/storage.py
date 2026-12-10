"""Owner- & project-isolated private object storage (local & S3-compatible) with SHA-256 and byte-size enforcement."""

from __future__ import annotations

import hashlib
import hmac
import logging
import os
import re
import ssl
import uuid
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Literal, Protocol, runtime_checkable
from urllib.parse import quote, urlsplit

import httpx
from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from .config import CloudAppError, CloudConfig, redact_storage_text

logger = logging.getLogger("cloud_api.storage")

ObjectKind = Literal["snapshots", "exports", "uploads"]
_SAFE_SEGMENT_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")
_EMPTY_SHA256 = hashlib.sha256(b"").hexdigest()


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


def build_storage_key(owner_id: str, project_id: str, kind: ObjectKind, object_name: str) -> str:
    safe_owner = _validate_segment(owner_id, "ownerId")
    safe_project = _validate_segment(project_id, "projectId")
    safe_name = _validate_segment(object_name, "objectName")
    if kind not in ("snapshots", "exports", "uploads"):
        raise CloudAppError(422, "INVALID_STORAGE_KIND", f"Unsupported object kind '{kind}'.")
    return f"owners/{safe_owner}/projects/{safe_project}/{kind}/{safe_name}"


def validate_storage_key(storage_key: str) -> tuple[str, str, str, str]:
    normalized = storage_key.replace("\\", "/").lstrip("/")
    parts = normalized.split("/")
    if len(parts) != 6 or parts[0] != "owners" or parts[2] != "projects" or parts[4] not in ("snapshots", "exports", "uploads"):
        raise CloudAppError(403, "INVALID_STORAGE_KEY", "Malformed private object storage key.")
    owner = _validate_segment(parts[1], "ownerId")
    project = _validate_segment(parts[3], "projectId")
    kind = parts[4]
    name = _validate_segment(parts[5], "objectName")
    return owner, project, kind, name


def validate_owner_project_scope(storage_key: str, *, expected_owner_id: str, expected_project_id: str) -> None:
    safe_owner = _validate_segment(expected_owner_id, "ownerId")
    safe_project = _validate_segment(expected_project_id, "projectId")
    required_prefix = f"owners/{safe_owner}/projects/{safe_project}/"
    if not storage_key.startswith(required_prefix):
        raise CloudAppError(
            403,
            "STORAGE_SCOPE_VIOLATION",
            "Storage object does not belong to the authenticated owner and project.",
        )


def validate_payload_for_put(
    data: bytes,
    *,
    limit: int,
    expected_sha256: str | None = None,
    expected_byte_size: int | None = None,
) -> tuple[str, int]:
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
    return actual_sha, actual_size


def verify_payload_on_read(
    storage_key: str,
    data: bytes,
    *,
    expected_sha256: str | None = None,
    expected_byte_size: int | None = None,
) -> bytes:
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


@runtime_checkable
class ObjectStorageBackend(Protocol):
    backend_name: str

    @staticmethod
    def build_key(owner_id: str, project_id: str, kind: ObjectKind, object_name: str) -> str: ...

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
    ) -> StoredObject: ...

    def get_bytes(
        self,
        storage_key: str,
        *,
        expected_owner_id: str,
        expected_project_id: str,
        expected_sha256: str | None = None,
        expected_byte_size: int | None = None,
    ) -> bytes: ...

    def delete_key(self, storage_key: str) -> None: ...

    def head_key(self, storage_key: str) -> tuple[bool, int | None]: ...

    def redact_text(self, text: str) -> str: ...

    def close(self) -> None: ...


class PrivateObjectStorage:
    """Local filesystem-backed private object store partitioned strictly by owner and project."""

    backend_name: str = "local"

    def __init__(self, root_dir: Path, *, max_object_bytes: int = 8 * 1024 * 1024) -> None:
        self._root = root_dir.resolve()
        self._root.mkdir(parents=True, exist_ok=True)
        self._max_object_bytes = max_object_bytes

    @property
    def root_dir(self) -> Path:
        return self._root

    @staticmethod
    def build_key(owner_id: str, project_id: str, kind: ObjectKind, object_name: str) -> str:
        return build_storage_key(owner_id, project_id, kind, object_name)

    def redact_text(self, text: str) -> str:
        return redact_storage_text(text)

    def close(self) -> None:
        return None

    def _resolve_key(self, storage_key: str) -> Path:
        normalized = storage_key.replace("\\", "/").lstrip("/")
        validate_storage_key(normalized)
        parts = normalized.split("/")

        candidate = (self._root / normalized).resolve()
        if self._root not in candidate.parents:
            raise CloudAppError(403, "STORAGE_PATH_ESCAPE", "Private storage key escapes root directory.")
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
        actual_sha, actual_size = validate_payload_for_put(
            data,
            limit=limit,
            expected_sha256=expected_sha256,
            expected_byte_size=expected_byte_size,
        )
        storage_key = self.build_key(owner_id, project_id, kind, object_name)
        target = self._resolve_key(storage_key)
        target.parent.mkdir(parents=True, exist_ok=True)
        tmp_path = target.with_name(f".{target.name}.{uuid.uuid4().hex}.tmp")
        try:
            with open(tmp_path, "wb") as fh:
                fh.write(data)
                fh.flush()
                os.fsync(fh.fileno())
            os.replace(tmp_path, target)
        finally:
            tmp_path.unlink(missing_ok=True)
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
        validate_owner_project_scope(
            storage_key,
            expected_owner_id=expected_owner_id,
            expected_project_id=expected_project_id,
        )
        target = self._resolve_key(storage_key)
        if target.is_symlink() or not target.is_file():
            raise CloudAppError(
                404,
                "STORAGE_OBJECT_MISSING",
                f"Private object '{storage_key}' was not found.",
            )
        data = target.read_bytes()
        return verify_payload_on_read(
            storage_key,
            data,
            expected_sha256=expected_sha256,
            expected_byte_size=expected_byte_size,
        )

    def head_key(self, storage_key: str) -> tuple[bool, int | None]:
        target = self._resolve_key(storage_key)
        if target.is_symlink() or not target.is_file():
            return False, None
        return True, target.stat().st_size

    def delete_key(self, storage_key: str) -> None:
        try:
            target = self._resolve_key(storage_key)
        except CloudAppError:
            return
        if target.is_file() and not target.is_symlink():
            target.unlink(missing_ok=True)


def _hmac_sha256(key: bytes, msg: str) -> bytes:
    return hmac.new(key, msg.encode("utf-8"), hashlib.sha256).digest()


def sign_s3_v4_request(
    *,
    method: str,
    url: str,
    region: str,
    access_key_id: str,
    secret_access_key: str,
    session_token: str | None = None,
    payload: bytes = b"",
    content_type: str | None = None,
    now: datetime | None = None,
) -> dict[str, str]:
    """Build AWS Signature Version 4 headers for an S3 HTTP request."""
    ts = now or datetime.now(timezone.utc)
    amz_date = ts.strftime("%Y%m%dT%H%M%SZ")
    date_stamp = amz_date[:8]

    parsed = urlsplit(url)
    host_header = parsed.netloc
    raw_path = parsed.path or "/"
    canonical_uri = quote(raw_path, safe="/-_.~")
    if not canonical_uri.startswith("/"):
        canonical_uri = "/" + canonical_uri

    if parsed.query:
        pairs = []
        for item in parsed.query.split("&"):
            if "=" in item:
                k, v = item.split("=", 1)
                pairs.append((quote(k, safe="-_.~"), quote(v, safe="-_.~")))
            else:
                pairs.append((quote(item, safe="-_.~"), ""))
        pairs.sort()
        canonical_query = "&".join(f"{k}={v}" for k, v in pairs)
    else:
        canonical_query = ""

    payload_hash = hashlib.sha256(payload).hexdigest() if payload else _EMPTY_SHA256

    headers_to_sign: dict[str, str] = {
        "host": host_header,
        "x-amz-content-sha256": payload_hash,
        "x-amz-date": amz_date,
    }
    if content_type:
        headers_to_sign["content-type"] = content_type.strip()
    if session_token:
        headers_to_sign["x-amz-security-token"] = session_token

    sorted_keys = sorted(headers_to_sign.keys())
    canonical_headers = "".join(f"{k}:{headers_to_sign[k].strip()}\n" for k in sorted_keys)
    signed_headers = ";".join(sorted_keys)

    canonical_request = "\n".join(
        [
            method.upper(),
            canonical_uri,
            canonical_query,
            canonical_headers,
            signed_headers,
            payload_hash,
        ]
    )
    credential_scope = f"{date_stamp}/{region}/s3/aws4_request"
    string_to_sign = "\n".join(
        [
            "AWS4-HMAC-SHA256",
            amz_date,
            credential_scope,
            hashlib.sha256(canonical_request.encode("utf-8")).hexdigest(),
        ]
    )

    k_date = _hmac_sha256(("AWS4" + secret_access_key).encode("utf-8"), date_stamp)
    k_region = _hmac_sha256(k_date, region)
    k_service = _hmac_sha256(k_region, "s3")
    k_signing = _hmac_sha256(k_service, "aws4_request")
    signature = hmac.new(k_signing, string_to_sign.encode("utf-8"), hashlib.sha256).hexdigest()

    out_headers: dict[str, str] = {
        "x-amz-date": amz_date,
        "x-amz-content-sha256": payload_hash,
        "Authorization": (
            f"AWS4-HMAC-SHA256 Credential={access_key_id}/{credential_scope}, "
            f"SignedHeaders={signed_headers}, Signature={signature}"
        ),
    }
    if content_type:
        out_headers["Content-Type"] = content_type.strip()
    if session_token:
        out_headers["x-amz-security-token"] = session_token
    return out_headers


class S3PrivateObjectStorage:
    """S3-compatible private object storage backend with SigV4 signing and strict integrity verification."""

    backend_name: str = "s3"

    def __init__(
        self,
        *,
        endpoint_url: str,
        bucket: str,
        region: str,
        access_key_id: str,
        secret_access_key: str,
        session_token: str | None = None,
        key_prefix: str = "",
        addressing_style: str = "path",
        tls_verify: bool = True,
        ca_bundle: Path | None = None,
        timeout_seconds: float = 15.0,
        max_object_bytes: int = 8 * 1024 * 1024,
        transport: httpx.BaseTransport | None = None,
    ) -> None:
        self._endpoint_url = endpoint_url.rstrip("/")
        self._bucket = bucket
        self._region = region
        self._access_key_id = access_key_id
        self._secret_access_key = secret_access_key
        self._session_token = session_token
        self._key_prefix = key_prefix.strip().replace("\\", "/").strip("/")
        self._addressing_style = addressing_style
        self._max_object_bytes = max_object_bytes

        verify_opt: bool | ssl.SSLContext = bool(tls_verify)
        if ca_bundle is not None:
            verify_opt = ssl.create_default_context(cafile=str(ca_bundle))
        self._client = httpx.Client(
            timeout=httpx.Timeout(timeout_seconds),
            verify=verify_opt,
            trust_env=False,
            follow_redirects=False,
            transport=transport,
        )

    @property
    def bucket(self) -> str:
        return self._bucket

    @property
    def key_prefix(self) -> str:
        return self._key_prefix

    @staticmethod
    def build_key(owner_id: str, project_id: str, kind: ObjectKind, object_name: str) -> str:
        return build_storage_key(owner_id, project_id, kind, object_name)

    def redact_text(self, text: str) -> str:
        clean = str(text)
        for sec in (self._secret_access_key, self._session_token, self._access_key_id):
            if sec and sec in clean:
                clean = clean.replace(sec, "[REDACTED]")
        return redact_storage_text(clean)

    def close(self) -> None:
        self._client.close()

    def _physical_key(self, storage_key: str) -> str:
        normalized = storage_key.replace("\\", "/").lstrip("/")
        validate_storage_key(normalized)
        if self._key_prefix:
            return f"{self._key_prefix}/{normalized}"
        return normalized

    def _object_url(self, storage_key: str) -> str:
        physical = self._physical_key(storage_key)
        encoded_key = quote(physical, safe="/-_.~")
        if self._addressing_style == "virtual":
            parts = urlsplit(self._endpoint_url)
            base_path = parts.path.rstrip("/")
            if base_path:
                return f"{parts.scheme}://{self._bucket}.{parts.netloc}{base_path}/{encoded_key}"
            return f"{parts.scheme}://{self._bucket}.{parts.netloc}/{encoded_key}"
        return f"{self._endpoint_url}/{quote(self._bucket, safe='-_.~')}/{encoded_key}"

    def _signed_headers(self, method: str, url: str, payload: bytes = b"", content_type: str | None = None) -> dict[str, str]:
        return sign_s3_v4_request(
            method=method,
            url=url,
            region=self._region,
            access_key_id=self._access_key_id,
            secret_access_key=self._secret_access_key,
            session_token=self._session_token,
            payload=payload,
            content_type=content_type,
        )

    def _raise_s3_error(self, op: str, resp: httpx.Response, storage_key: str) -> CloudAppError:
        if resp.status_code in (401, 403):
            return CloudAppError(
                503,
                "STORAGE_AUTH_ERROR",
                f"Remote object storage authentication failed during {op} (status {resp.status_code}).",
            )
        if resp.status_code == 404:
            if op == "get":
                return CloudAppError(
                    404,
                    "STORAGE_OBJECT_MISSING",
                    f"Private object '{storage_key}' was not found.",
                )
            return CloudAppError(
                503,
                "STORAGE_BUCKET_NOT_FOUND",
                f"Remote object storage bucket or target was not found during {op}.",
            )
        if op == "delete":
            return CloudAppError(
                503,
                "STORAGE_DELETE_FAILED",
                f"Remote object storage rejected delete for '{storage_key}' (status {resp.status_code}).",
            )
        return CloudAppError(
            503,
            "STORAGE_BACKEND_UNAVAILABLE",
            f"Remote object storage failed during {op} (status {resp.status_code}).",
        )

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
        actual_sha, actual_size = validate_payload_for_put(
            data,
            limit=limit,
            expected_sha256=expected_sha256,
            expected_byte_size=expected_byte_size,
        )
        storage_key = self.build_key(owner_id, project_id, kind, object_name)
        url = self._object_url(storage_key)
        headers = self._signed_headers("PUT", url, payload=data, content_type="application/octet-stream")
        try:
            resp = self._client.put(url, content=data, headers=headers)
        except httpx.HTTPError as exc:
            raise CloudAppError(
                503,
                "STORAGE_BACKEND_UNAVAILABLE",
                self.redact_text(f"Remote object storage write failed ({type(exc).__name__})."),
            ) from exc
        if resp.status_code not in (200, 201, 204):
            raise self._raise_s3_error("put", resp, storage_key)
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
        validate_owner_project_scope(
            storage_key,
            expected_owner_id=expected_owner_id,
            expected_project_id=expected_project_id,
        )
        url = self._object_url(storage_key)
        headers = self._signed_headers("GET", url)
        try:
            resp = self._client.get(url, headers=headers)
        except httpx.HTTPError as exc:
            raise CloudAppError(
                503,
                "STORAGE_BACKEND_UNAVAILABLE",
                self.redact_text(f"Remote object storage read failed ({type(exc).__name__})."),
            ) from exc
        if resp.status_code != 200:
            raise self._raise_s3_error("get", resp, storage_key)
        return verify_payload_on_read(
            storage_key,
            resp.content,
            expected_sha256=expected_sha256,
            expected_byte_size=expected_byte_size,
        )

    def head_key(self, storage_key: str) -> tuple[bool, int | None]:
        url = self._object_url(storage_key)
        headers = self._signed_headers("HEAD", url)
        try:
            resp = self._client.head(url, headers=headers)
        except httpx.HTTPError as exc:
            raise CloudAppError(
                503,
                "STORAGE_BACKEND_UNAVAILABLE",
                self.redact_text(f"Remote object storage head failed ({type(exc).__name__})."),
            ) from exc
        if resp.status_code == 404:
            return False, None
        if resp.status_code != 200:
            raise self._raise_s3_error("head", resp, storage_key)
        raw_len = resp.headers.get("content-length")
        try:
            size = int(raw_len) if raw_len is not None else None
        except ValueError:
            size = None
        return True, size

    def delete_key(self, storage_key: str) -> None:
        try:
            url = self._object_url(storage_key)
        except CloudAppError:
            return
        headers = self._signed_headers("DELETE", url)
        try:
            resp = self._client.delete(url, headers=headers)
        except httpx.HTTPError as exc:
            raise CloudAppError(
                503,
                "STORAGE_DELETE_FAILED",
                self.redact_text(f"Remote object storage delete failed ({type(exc).__name__})."),
            ) from exc
        if resp.status_code in (200, 204, 404):
            return
        raise self._raise_s3_error("delete", resp, storage_key)


def create_private_storage(config: CloudConfig) -> ObjectStorageBackend:
    """Create the configured private object storage backend without silent fallback."""
    if config.storage_backend == "local":
        return PrivateObjectStorage(config.storage_dir, max_object_bytes=config.max_export_bytes)
    if config.storage_backend == "s3":
        if not config.s3_endpoint_url or not config.s3_bucket or not config.s3_access_key_id or not config.s3_secret_access_key:
            raise ValueError(
                "Remote S3 storage requires endpoint_url, bucket, access_key_id, and secret_access_key."
            )
        return S3PrivateObjectStorage(
            endpoint_url=config.s3_endpoint_url,
            bucket=config.s3_bucket,
            region=config.s3_region,
            access_key_id=config.s3_access_key_id,
            secret_access_key=config.s3_secret_access_key,
            session_token=config.s3_session_token,
            key_prefix=config.s3_key_prefix,
            addressing_style=config.s3_addressing_style,
            tls_verify=config.s3_tls_verify,
            ca_bundle=config.s3_ca_bundle,
            timeout_seconds=config.s3_timeout_seconds,
            max_object_bytes=config.max_export_bytes,
        )
    raise ValueError(f"Unsupported storage backend '{config.storage_backend}'.")


def _record_cleanup_task(
    session_factory: sessionmaker[Session],
    storage_key: str,
    error_message: str,
) -> bool:
    from .db.models import CloudStorageCleanupTask

    now = datetime.now(timezone.utc)
    try:
        with session_factory() as session:
            row = session.get(CloudStorageCleanupTask, storage_key)
            if row is None:
                session.add(
                    CloudStorageCleanupTask(
                        storage_key=storage_key,
                        attempts=1,
                        last_error=error_message[:1000],
                        created_at=now,
                        updated_at=now,
                    )
                )
            else:
                row.attempts += 1
                row.last_error = error_message[:1000]
                row.updated_at = now
            session.commit()
        return True
    except Exception as exc:  # pragma: no cover - defensive fallback
        logger.warning("Failed to record storage cleanup task for '%s' (%s).", storage_key, type(exc).__name__)
        return False


def cleanup_uncommitted_keys(
    storage: ObjectStorageBackend,
    session_factory: sessionmaker[Session],
    keys: list[str] | tuple[str, ...],
    *,
    fallback_queue: set[str] | None = None,
) -> None:
    """Best-effort delete all uncommitted objects; persist retry tasks for any deletion failures."""
    for key in keys:
        try:
            storage.delete_key(key)
        except Exception as exc:
            safe_err = storage.redact_text(str(exc))
            logger.warning("Rollback cleanup failed for '%s': %s", key, safe_err)
            recorded = _record_cleanup_task(session_factory, key, safe_err)
            if not recorded and fallback_queue is not None:
                fallback_queue.add(key)


def _is_storage_key_referenced(session: Session, storage_key: str) -> bool:
    from .db.models import CloudExportRecord, CloudImportUpload, CloudPageSnapshot

    for model_cls in (CloudPageSnapshot, CloudExportRecord, CloudImportUpload):
        found = session.execute(
            select(model_cls.id).where(model_cls.storage_key == storage_key).limit(1)
        ).first()
        if found is not None:
            return True
    return False


def retry_pending_storage_cleanups(
    storage: ObjectStorageBackend,
    session_factory: sessionmaker[Session],
    *,
    fallback_queue: set[str] | None = None,
    limit: int = 100,
    now: datetime | None = None,
    worker_id: str | None = None,
) -> dict[str, int]:
    """Retry deletion of queued rollback objects with SKIP LOCKED coordination and DB ref checks."""
    from .db.models import CloudStorageCleanupTask

    effective_now = now if now is not None else datetime.now(timezone.utc)
    if effective_now.tzinfo is None:
        effective_now = effective_now.replace(tzinfo=timezone.utc)
    else:
        effective_now = effective_now.astimezone(timezone.utc)

    max_items = max(1, int(limit))
    stats = {"processed": 0, "deleted": 0, "skippedReferenced": 0, "failed": 0}
    seen_keys: set[str] = set()
    actor = worker_id or "cloud-cleanup"

    for _ in range(max_items):
        with session_factory() as session:
            stmt = select(CloudStorageCleanupTask)
            if seen_keys:
                stmt = stmt.where(CloudStorageCleanupTask.storage_key.notin_(seen_keys))
            stmt = (
                stmt.order_by(
                    CloudStorageCleanupTask.updated_at.asc(),
                    CloudStorageCleanupTask.created_at.asc(),
                    CloudStorageCleanupTask.storage_key.asc(),
                )
                .limit(1)
                .with_for_update(skip_locked=True)
            )
            row = session.execute(stmt).scalar_one_or_none()
            if row is None:
                break

            key = row.storage_key
            seen_keys.add(key)
            stats["processed"] += 1

            if _is_storage_key_referenced(session, key):
                session.delete(row)
                session.commit()
                if fallback_queue is not None:
                    fallback_queue.discard(key)
                stats["skippedReferenced"] += 1
                logger.info(
                    "Storage cleanup skipped referenced object '%s' (actor=%s).",
                    key,
                    actor,
                )
                continue

            try:
                storage.delete_key(key)
            except Exception as exc:
                safe_err = storage.redact_text(str(exc))
                row.attempts += 1
                row.last_error = safe_err[:1000]
                row.updated_at = effective_now
                session.commit()
                stats["failed"] += 1
                logger.warning(
                    "Cleanup retry failed for '%s' (actor=%s, attempts=%d): %s",
                    key,
                    actor,
                    row.attempts,
                    safe_err,
                )
            else:
                session.delete(row)
                session.commit()
                if fallback_queue is not None:
                    fallback_queue.discard(key)
                stats["deleted"] += 1
                logger.info(
                    "Storage cleanup deleted uncommitted object '%s' (actor=%s).",
                    key,
                    actor,
                )

    if fallback_queue and stats["processed"] < max_items:
        for key in list(sorted(fallback_queue)):
            if key in seen_keys:
                continue
            if stats["processed"] >= max_items:
                break
            seen_keys.add(key)
            stats["processed"] += 1
            with session_factory() as session:
                if _is_storage_key_referenced(session, key):
                    row = session.get(CloudStorageCleanupTask, key)
                    if row is not None:
                        session.delete(row)
                        session.commit()
                    fallback_queue.discard(key)
                    stats["skippedReferenced"] += 1
                    continue
            try:
                storage.delete_key(key)
            except Exception as exc:
                safe_err = storage.redact_text(str(exc))
                stats["failed"] += 1
                logger.warning("Cleanup retry failed for fallback key '%s' (actor=%s): %s", key, actor, safe_err)
                _record_cleanup_task(session_factory, key, safe_err)
            else:
                stats["deleted"] += 1
                fallback_queue.discard(key)
                logger.info("Storage cleanup deleted fallback object '%s' (actor=%s).", key, actor)

    return stats
