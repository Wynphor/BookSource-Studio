"""Explicit Project Package v1 sync boundary and signed preview token helpers."""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import time
from typing import Any

from pydantic import ValidationError

from .config import CloudAppError
from .schemas import ProjectPackageV1

EXCLUDED_LOCAL_ONLY_CATEGORIES: tuple[str, ...] = (
    "browserProfiles",
    "browserSessions",
    "cookies",
    "localCredentials",
    "aiProviders",
    "aiRequestHistory",
    "rawDiagnostics",
)

FORBIDDEN_SYNC_KEYS_LOWER: frozenset[str] = frozenset(
    {
        "browserprofile",
        "browserprofiles",
        "browser_profile",
        "browser_profiles",
        "browsersession",
        "browsersessions",
        "browser_session",
        "browser_sessions",
        "profiledir",
        "profile_dir",
        "cookie",
        "cookies",
        "localstorage",
        "local_storage",
        "sessionstorage",
        "session_storage",
        "credential",
        "credentials",
        "credentialref",
        "credential_ref",
        "apikey",
        "api_key",
        "aiprovider",
        "aiproviders",
        "ai_provider",
        "ai_providers",
        "modelbinding",
        "modelbindings",
        "model_binding",
        "model_bindings",
        "modelcall",
        "modelcalls",
        "model_call",
        "model_calls",
        "airequesthistory",
        "ai_request_history",
        "rawdiagnostics",
        "raw_diagnostics",
    }
)


def canonical_sha256(obj: Any) -> str:
    raw = json.dumps(obj, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()


def scan_forbidden_sync_keys(payload: Any, path: str = "package") -> None:
    """Reject any local-only credential, cookie, browser profile, or AI history fields recursively."""
    if isinstance(payload, dict):
        for key, value in payload.items():
            key_str = str(key)
            key_lower = key_str.strip().lower()
            cur_path = f"{path}.{key_str}"
            if key_lower in FORBIDDEN_SYNC_KEYS_LOWER:
                raise CloudAppError(
                    422,
                    "FORBIDDEN_SYNC_FIELD",
                    f"Sync boundary violation: local-only field '{key_str}' is forbidden in cloud packages.",
                    field_path=cur_path,
                )
            scan_forbidden_sync_keys(value, cur_path)
    elif isinstance(payload, list):
        for idx, item in enumerate(payload):
            scan_forbidden_sync_keys(item, f"{path}[{idx}]")


def parse_and_validate_package(
    raw_package: dict[str, Any],
    *,
    max_snapshot_bytes: int = 2 * 1024 * 1024,
) -> tuple[ProjectPackageV1, str]:
    scan_forbidden_sync_keys(raw_package)
    try:
        pkg = ProjectPackageV1.model_validate(raw_package)
    except ValidationError as exc:
        raise CloudAppError(
            422,
            "INVALID_PROJECT_PACKAGE",
            f"Project package validation failed: {exc.errors()[0].get('msg', 'invalid schema')}",
            field_path="package",
        ) from exc

    if not pkg.samplesIncluded and pkg.samples:
        raise CloudAppError(
            422,
            "UNEXPECTED_PACKAGE_SAMPLES",
            "Package declares samplesIncluded=false but contains sample payloads.",
            field_path="package.samples",
        )
    if pkg.samplesIncluded and not pkg.samples:
        raise CloudAppError(
            422,
            "EMPTY_PACKAGE_SAMPLES",
            "Package declares samplesIncluded=true but contains no sample payloads.",
            field_path="package.samples",
        )

    for idx, sample in enumerate(pkg.samples):
        try:
            raw = base64.b64decode(sample.htmlBase64.encode("ascii"), validate=True)
        except Exception as exc:
            raise CloudAppError(
                422,
                "INVALID_SAMPLE_BASE64",
                f"Sample[{idx}] contains malformed base64 HTML payload.",
                field_path=f"package.samples[{idx}].htmlBase64",
            ) from exc
        if len(raw) > max_snapshot_bytes:
            raise CloudAppError(
                413,
                "STORAGE_PAYLOAD_TOO_LARGE",
                f"Sample[{idx}] byteSize {len(raw)} exceeds limit {max_snapshot_bytes}.",
                field_path=f"package.samples[{idx}].byteSize",
            )
        if len(raw) != sample.byteSize:
            raise CloudAppError(
                422,
                "OBJECT_SIZE_MISMATCH",
                f"Sample[{idx}] declared byteSize {sample.byteSize} does not match decoded {len(raw)}.",
                field_path=f"package.samples[{idx}].byteSize",
            )
        actual_sha = hashlib.sha256(raw).hexdigest()
        if actual_sha != sample.sha256.strip().lower():
            raise CloudAppError(
                422,
                "OBJECT_DIGEST_MISMATCH",
                f"Sample[{idx}] sha256 '{sample.sha256}' does not match decoded '{actual_sha}'.",
                field_path=f"package.samples[{idx}].sha256",
            )

    payload_sha = canonical_sha256(pkg.model_dump(mode="json"))
    return pkg, payload_sha


def issue_import_preview_token(
    *,
    signing_secret: str,
    owner_id: str,
    import_kind: str,
    scope_digest: str,
    ttl_seconds: int = 1800,
) -> str:
    exp = int(time.time()) + ttl_seconds
    claims = {"o": owner_id, "k": import_kind, "d": scope_digest, "exp": exp}
    body_b64 = base64.urlsafe_b64encode(
        json.dumps(claims, sort_keys=True, separators=(",", ":")).encode("utf-8")
    ).decode("ascii")
    sig = hmac.new(signing_secret.encode("utf-8"), body_b64.encode("ascii"), hashlib.sha256).hexdigest()
    return f"{body_b64}.{sig}"


def verify_import_preview_token(
    *,
    token: str,
    signing_secret: str,
    expected_owner_id: str,
    expected_import_kind: str,
    expected_scope_digest: str,
) -> None:
    parts = token.strip().split(".")
    if len(parts) != 2:
        raise CloudAppError(409, "INVALID_PREVIEW_TOKEN", "Malformed import preview token.", field_path="previewToken")
    body_b64, sig = parts
    expected_sig = hmac.new(
        signing_secret.encode("utf-8"), body_b64.encode("ascii"), hashlib.sha256
    ).hexdigest()
    if not hmac.compare_digest(sig, expected_sig):
        raise CloudAppError(409, "INVALID_PREVIEW_TOKEN", "Import preview token signature mismatch.", field_path="previewToken")
    try:
        claims = json.loads(base64.urlsafe_b64decode(body_b64.encode("ascii")).decode("utf-8"))
    except Exception as exc:
        raise CloudAppError(409, "INVALID_PREVIEW_TOKEN", "Unreadable import preview token.", field_path="previewToken") from exc
    if int(claims.get("exp", 0)) < int(time.time()):
        raise CloudAppError(409, "PREVIEW_TOKEN_EXPIRED", "Import preview token has expired; preview again.", field_path="previewToken")
    if claims.get("o") != expected_owner_id:
        raise CloudAppError(
            403,
            "PREVIEW_OWNER_MISMATCH",
            "Import preview token belongs to a different owner account.",
            field_path="previewToken",
        )
    if claims.get("k") != expected_import_kind or claims.get("d") != expected_scope_digest:
        raise CloudAppError(
            409,
            "PREVIEW_MISMATCH",
            "Import parameters or package payload changed after preview; run import preview again before confirming.",
            field_path="previewToken",
        )
