"""P4 Static Community contracts, offline submission validator, and deterministic catalog builder."""

from __future__ import annotations

import hashlib
import inspect
import io
import json
import re
import shutil
import zipfile
from datetime import datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator, model_serializer, model_validator

from core.runner import (
    ContentVerificationScope,
    PageSample,
    PaginationStopReason,
    StageName,
    _normalize_url_for_compare,
    extract_toc_stop_urls,
    normalize_observed_redirects,
    test_stage,
)
from core.source_spec import Diagnostic, SourceSpec, canonical_spec_sha256, validate_source

if TYPE_CHECKING:
    from adapters.base import AdapterRegistry

ALLOWED_COMMUNITY_LICENSES: tuple[str, ...] = (
    "MIT",
    "Apache-2.0",
    "BSD-3-Clause",
    "CC0-1.0",
    "CC-BY-4.0",
    "Unlicense",
)
MAX_SUBMISSION_FILE_BYTES = 128 * 1024
MAX_COMMUNITY_IMPORT_BUNDLE_BYTES = 256 * 1024
MAX_STATE_FILE_BYTES = 1024 * 1024
ENTRY_ID_RE = re.compile(r"^[a-z0-9][a-z0-9-]{2,63}$")
REV_DIR_RE = re.compile(r"^r([1-9][0-9]*)$")
SHA256_RE = re.compile(r"^[a-f0-9]{64}$")
ASSERTION_TYPE_RE = re.compile(r"^[A-Za-z][A-Za-z0-9_]{1,63}$")
STAGES: tuple[StageName, ...] = ("search", "detail", "toc", "content")

EXCLUDED_PRIVATE_CATEGORIES: tuple[str, ...] = (
    "htmlSnapshots",
    "extractedChapterBody",
    "cookiesAndProfiles",
    "apiKeysAndCredentials",
    "localFilePaths",
    "rawDiagnostics",
    "aiRequestHistory",
)

PUBLIC_FIELD_WHITELIST: dict[str, tuple[str, ...]] = {
    "manifest.json": (
        "manifestVersion",
        "id",
        "revision",
        "kind",
        "name",
        "contributor",
        "source",
        "license",
        "changeSummary",
        "specSha256",
        "targets",
        "testEvidence",
    ),
    "source.json": (
        "schemaVersion",
        "id",
        "kind",
        "name",
        "baseUrl",
        "responseCharset",
        "search",
        "detail",
        "toc",
        "content",
        "explore",
    ),
}

_FORBIDDEN_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("API_KEY_OR_TOKEN", re.compile(r"\bsk-[a-zA-Z0-9_-]{6,}")),
    ("BEARER_TOKEN", re.compile(r"\bBearer\s+[a-zA-Z0-9._-]{6,}", re.IGNORECASE)),
    ("COOKIE_HEADER", re.compile(r"\b(?:Cookie|Set-Cookie)\s*:", re.IGNORECASE)),
    ("WINDOWS_LOCAL_PATH", re.compile(r"(?<![a-zA-Z0-9+.-])[A-Za-z]:[\\/]")),
    ("POSIX_HOME_PATH", re.compile(r"(?:^|[\s\"'(])/(?:Users|home)/[^\s\"')]+")),
    ("LOCAL_STORAGE_DIR", re.compile(r"(?:\bAppData\b|(?:^|[/\\])(?:profiles|snapshots)[/\\])", re.IGNORECASE)),
    ("HTML_OR_SCRIPT_PAYLOAD", re.compile(r"(?:<!doctype|<html\b|<script\b|data:text/html)", re.IGNORECASE)),
)


def _canonical_json_bytes(obj: Any) -> bytes:
    return (json.dumps(obj, ensure_ascii=False, indent=2, sort_keys=True) + "\n").encode("utf-8")


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


class SubmissionOrigin(BaseModel):
    """Public provenance metadata for a submitted SourceSpec."""

    model_config = ConfigDict(extra="forbid")

    siteName: str = Field(min_length=1, max_length=120)
    baseUrl: str = Field(min_length=8, max_length=256)
    originType: Literal["controlled-fixture", "public-site"] = "controlled-fixture"
    sourceSpecId: UUID


class SubmissionTarget(BaseModel):
    """Declared reader adapter target and evidence classification."""

    model_config = ConfigDict(extra="forbid")

    adapterId: str = Field(min_length=1, max_length=64)
    targetVersion: str = Field(min_length=1, max_length=64)
    compatibilityStatus: Literal["fixture-verified", "device-verified", "unverified-on-device"]
    evidenceType: Literal["controlled-fixture", "local-mock", "real-reader"]
    notes: str | None = Field(default=None, max_length=300)


class PublicStageEvidence(BaseModel):
    """Sanitized per-stage test summary safe for public community publication."""

    model_config = ConfigDict(extra="forbid")

    ok: Literal[True]
    matchCount: int = Field(ge=1)
    sampleSha256: str
    sampleByteSize: int = Field(ge=1)
    inputKind: Literal["manual", "http", "playwright", "controlled-fixture"]

    @field_validator("sampleSha256")
    @classmethod
    def _validate_sha(cls, v: str) -> str:
        low = v.strip().lower()
        if not SHA256_RE.match(low):
            raise ValueError("sampleSha256 must be a 64-character lowercase hex SHA-256 digest.")
        return low


class PublicPaginationPageEvidence(BaseModel):
    """Sanitized single-page trace inside public pagination evidence (no sampled URLs, HTML, cookies, or paths)."""

    model_config = ConfigDict(extra="forbid")

    pageIndex: int = Field(ge=1, le=50)
    sha256: str | None = None
    byteSize: int | None = Field(default=None, ge=1)
    status: Literal["merged", "stopped", "failed"]
    stopReason: PaginationStopReason | None = None
    redirected: bool = False

    @field_validator("sha256")
    @classmethod
    def _validate_sha(cls, v: str | None) -> str | None:
        if v is None:
            return None
        low = v.strip().lower()
        if not SHA256_RE.match(low):
            raise ValueError("sha256 must be a 64-character lowercase hex SHA-256 digest.")
        return low

    @model_validator(mode="after")
    def _validate_merged_digest(self) -> PublicPaginationPageEvidence:
        if self.status == "merged" and (self.sha256 is None or self.byteSize is None):
            raise ValueError("Merged pagination page evidence must include sha256 and byteSize.")
        return self


class PublicPaginationEvidence(BaseModel):
    """Sanitized pagination chain evidence safe for static community manifest publication."""

    model_config = ConfigDict(extra="forbid")

    verificationScope: ContentVerificationScope
    stopReason: PaginationStopReason
    pageCount: int = Field(ge=1, le=50)
    contentSampleSha256: str
    continuationPageRefs: list[PublicPaginationPageEvidence] = Field(default_factory=list, max_length=49)
    pages: list[PublicPaginationPageEvidence] = Field(min_length=1, max_length=51)

    @field_validator("contentSampleSha256")
    @classmethod
    def _validate_content_sha(cls, v: str) -> str:
        low = v.strip().lower()
        if not SHA256_RE.match(low):
            raise ValueError("contentSampleSha256 must be a 64-character lowercase hex SHA-256 digest.")
        return low


class PaginationVerificationPageSample(BaseModel):
    """External private verification sample page (loaded outside community/submissions/ via --verification-samples)."""

    model_config = ConfigDict(extra="forbid")

    pageUrl: str = Field(min_length=8, max_length=1024)
    html: str = Field(min_length=1)
    requestedUrl: str | None = Field(default=None, min_length=8, max_length=1024)


class PaginationVerificationEntry(BaseModel):
    """Ordered external samples needed to offline-replay a paginated submission."""

    model_config = ConfigDict(extra="forbid")

    toc: PaginationVerificationPageSample
    content: PaginationVerificationPageSample
    continuations: list[PaginationVerificationPageSample] = Field(default_factory=list)


def load_verification_samples_map(path: Path) -> dict[str, PaginationVerificationEntry]:
    """Load an external `--verification-samples` JSON file keyed by `<entryId>/r<rev>` or `<entryId>`."""
    raw = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(raw, dict):
        raise ValueError("Verification samples file must contain a JSON object.")
    entries_raw = raw.get("entries") if isinstance(raw.get("entries"), dict) and len(raw) <= 2 else raw
    if not isinstance(entries_raw, dict):
        raise ValueError("Verification samples 'entries' must be a JSON object.")
    out: dict[str, PaginationVerificationEntry] = {}
    for k, v in entries_raw.items():
        out[str(k)] = PaginationVerificationEntry.model_validate(v)
    return out


class PublicTestEvidence(BaseModel):
    """Sanitized 4-stage chain test evidence bound to a specific SourceSpec digest."""

    model_config = ConfigDict(extra="forbid")

    evidenceType: Literal["controlled-fixture", "local-verified"]
    verifiedAt: str
    sourceVersionNumber: int = Field(ge=1)
    allStagesPassed: bool = True
    stages: dict[StageName, PublicStageEvidence]
    assertionTypes: list[str] = Field(default_factory=list, max_length=20)
    samplesFingerprint: str
    specSha256: str
    paginationEvidence: PublicPaginationEvidence | None = None
    searchRequestMethod: Literal["GET", "POST"] | None = None
    searchRequestBodySha256: str | None = Field(default=None, pattern=r"^[a-f0-9]{64}$")
    searchObservedRedirects: list[dict[str, Any]] | None = None

    @field_validator("searchRequestBodySha256", mode="before")
    @classmethod
    def _normalize_search_body_sha(cls, v: Any) -> Any:
        if isinstance(v, str):
            return v.strip().lower()
        return v

    @field_validator("searchObservedRedirects")
    @classmethod
    def _validate_search_observed_redirects(cls, v: list[dict[str, Any]] | None) -> list[dict[str, Any]] | None:
        if v is None:
            return None
        return normalize_observed_redirects(v, strict_origin_only=True)

    @model_serializer(mode="wrap")
    def _serialize_model(self, handler: Any) -> dict[str, Any]:
        data = handler(self)
        if isinstance(data, dict):
            for opt_key in ("searchRequestMethod", "searchRequestBodySha256", "searchObservedRedirects"):
                if data.get(opt_key) is None:
                    data.pop(opt_key, None)
        return data

    @field_validator("verifiedAt")
    @classmethod
    def _validate_verified_at(cls, v: str) -> str:
        raw = v.strip()
        try:
            dt = datetime.fromisoformat(raw.replace("Z", "+00:00"))
        except ValueError as exc:
            raise ValueError("verifiedAt must be a valid UTC ISO 8601 timestamp.") from exc
        if dt.tzinfo is None:
            raise ValueError("verifiedAt must include UTC timezone offset or 'Z'.")
        return raw

    @field_validator("assertionTypes")
    @classmethod
    def _validate_assertion_types(cls, v: list[str]) -> list[str]:
        cleaned: list[str] = []
        for item in v:
            token = item.strip()
            if not ASSERTION_TYPE_RE.match(token):
                raise ValueError(
                    "assertionTypes entries must be concise assertion type identifiers (e.g. expectedBookTitle) without raw values."
                )
            if token not in cleaned:
                cleaned.append(token)
        return cleaned

    @field_validator("samplesFingerprint", "specSha256")
    @classmethod
    def _validate_digests(cls, v: str) -> str:
        low = v.strip().lower()
        if not SHA256_RE.match(low):
            raise ValueError("Digest must be a 64-character lowercase hex SHA-256 string.")
        return low

    @model_validator(mode="after")
    def _validate_all_four_stages(self) -> PublicTestEvidence:
        missing = [st for st in STAGES if st not in self.stages]
        if missing:
            raise ValueError(f"testEvidence.stages must include all 4 stages; missing: {', '.join(missing)}.")
        if not self.allStagesPassed or any(not self.stages[st].ok for st in STAGES):
            raise ValueError("testEvidence.allStagesPassed must be true and every stage must pass.")
        return self


class SubmissionManifest(BaseModel):
    """Public submission manifest contract (`community/submissions/<id>/r<rev>/manifest.json`)."""

    model_config = ConfigDict(extra="forbid")

    manifestVersion: Literal[1] = 1
    id: str = Field(min_length=3, max_length=64)
    revision: int = Field(ge=1)
    kind: Literal["novel"] = "novel"
    name: str = Field(min_length=1, max_length=120)
    contributor: str = Field(min_length=1, max_length=80)
    source: SubmissionOrigin
    license: str = Field(min_length=1, max_length=64)
    changeSummary: str = Field(min_length=1, max_length=500)
    specSha256: str
    targets: list[SubmissionTarget] = Field(min_length=1, max_length=16)
    testEvidence: PublicTestEvidence

    @field_validator("id")
    @classmethod
    def _validate_id(cls, v: str) -> str:
        clean = v.strip()
        if not ENTRY_ID_RE.match(clean):
            raise ValueError("id must match ^[a-z0-9][a-z0-9-]{2,63}$ (lowercase alphanumeric and hyphens).")
        return clean

    @field_validator("license")
    @classmethod
    def _validate_license(cls, v: str) -> str:
        clean = v.strip()
        if not clean:
            raise ValueError("[LICENSE:LICENSE_MISSING] license is required.")
        if clean not in ALLOWED_COMMUNITY_LICENSES:
            raise ValueError(
                f"[LICENSE:UNSUPPORTED_LICENSE] license '{clean}' must be one of: {', '.join(ALLOWED_COMMUNITY_LICENSES)}."
            )
        return clean

    @field_validator("specSha256")
    @classmethod
    def _validate_spec_sha(cls, v: str) -> str:
        low = v.strip().lower()
        if not SHA256_RE.match(low):
            raise ValueError("specSha256 must be a 64-character lowercase hex SHA-256 digest.")
        return low


class TakedownRecord(BaseModel):
    """Record of a delisted community entry (`community/takedowns.json`)."""

    model_config = ConfigDict(extra="forbid")

    id: str
    lastRevision: int = Field(ge=1)
    reason: str = Field(min_length=1, max_length=500)
    reference: str = Field(min_length=1, max_length=200)
    delistedAt: str

    @field_validator("id")
    @classmethod
    def _validate_id(cls, v: str) -> str:
        if not ENTRY_ID_RE.match(v.strip()):
            raise ValueError("Takedown id must match ^[a-z0-9][a-z0-9-]{2,63}$.")
        return v.strip()

    @field_validator("delistedAt")
    @classmethod
    def _validate_delisted_at(cls, v: str) -> str:
        try:
            dt = datetime.fromisoformat(v.strip().replace("Z", "+00:00"))
        except ValueError as exc:
            raise ValueError("delistedAt must be a valid UTC ISO 8601 timestamp.") from exc
        if dt.tzinfo is None:
            raise ValueError("delistedAt must include UTC timezone.")
        return v.strip()


class CommunityFileRef(BaseModel):
    """Relative static community artifact reference with integrity digest and size."""

    model_config = ConfigDict(extra="forbid")

    path: str
    sha256: str
    byteSize: int = Field(ge=1)


class CommunityTargetArtifact(BaseModel):
    """Built reader-specific export metadata in `community/index.json`."""

    model_config = ConfigDict(extra="forbid")

    adapterId: str
    adapterDisplayName: str
    adapterVersion: str
    targetVersion: str
    compatibilityStatus: Literal["fixture-verified", "device-verified", "unverified-on-device"]
    evidenceType: Literal["controlled-fixture", "local-mock", "real-reader"]
    filename: str
    path: str
    sha256: str
    byteSize: int = Field(ge=1)
    warnings: list[Diagnostic] = Field(default_factory=list)


class CommunityRevisionRef(BaseModel):
    """Immutable revision metadata recorded in `community/index.json` for regression checks."""

    model_config = ConfigDict(extra="forbid")

    revision: int = Field(ge=1)
    changeSummary: str
    specSha256: str
    manifestPath: str
    manifestSha256: str
    sourcePath: str
    sourceFileSha256: str
    verifiedAt: str


class CommunityIndexEntry(BaseModel):
    """Latest active catalog entry in `community/index.json`."""

    model_config = ConfigDict(extra="forbid")

    id: str
    revision: int = Field(ge=1)
    kind: Literal["novel"] = "novel"
    name: str
    baseUrl: str
    contributor: str
    license: str
    changeSummary: str
    summary: str
    specSha256: str
    adapters: list[str]
    source: SubmissionOrigin
    sourceFile: CommunityFileRef
    manifestFile: CommunityFileRef
    importBundleFile: CommunityFileRef
    targets: list[CommunityTargetArtifact]
    testEvidence: PublicTestEvidence
    revisions: list[CommunityRevisionRef]


class CommunityImportBundleIntegrity(BaseModel):
    """Integrity digests bound to a portable community import file."""

    model_config = ConfigDict(extra="forbid")

    specSha256: str
    manifestSha256: str
    bundleSha256: str

    @field_validator("specSha256", "manifestSha256", "bundleSha256")
    @classmethod
    def _validate_hex(cls, v: str) -> str:
        low = v.strip().lower()
        if not SHA256_RE.match(low):
            raise ValueError("Integrity digest must be a 64-character lowercase hex SHA-256 string.")
        return low


class CommunityImportBundle(BaseModel):
    """Portable community import bundle downloaded from static Pages for local workbench import."""

    model_config = ConfigDict(extra="forbid")

    bundleVersion: Literal[1] = 1
    kind: Literal["booksource-community-import"] = "booksource-community-import"
    entryId: str = Field(min_length=3, max_length=64)
    revision: int = Field(ge=1)
    manifest: SubmissionManifest
    source: SourceSpec
    integrity: CommunityImportBundleIntegrity

    @field_validator("entryId")
    @classmethod
    def _validate_entry_id(cls, v: str) -> str:
        clean = v.strip()
        if not ENTRY_ID_RE.match(clean):
            raise ValueError("entryId must match ^[a-z0-9][a-z0-9-]{2,63}$.")
        return clean


class CommunityIndex(BaseModel):
    """Deterministic built community catalog (`community/index.json`)."""

    model_config = ConfigDict(extra="forbid")

    indexVersion: Literal[1] = 1
    catalogSha256: str
    entries: list[CommunityIndexEntry] = Field(default_factory=list)
    takedowns: list[TakedownRecord] = Field(default_factory=list)


class CommunityHistoryRevision(BaseModel):
    """Permanent historical digest record for an accepted revision (retained even after takedown/deletion)."""

    model_config = ConfigDict(extra="forbid")

    revision: int = Field(ge=1)
    specSha256: str
    manifestSha256: str
    sourceSpecId: str
    verifiedAt: str

    @field_validator("specSha256", "manifestSha256")
    @classmethod
    def _validate_hex(cls, v: str) -> str:
        low = v.strip().lower()
        if not SHA256_RE.match(low):
            raise ValueError("Digest must be a 64-character lowercase hex SHA-256 string.")
        return low

    @field_validator("sourceSpecId")
    @classmethod
    def _validate_uuid(cls, v: str) -> str:
        return str(UUID(v.strip()))

    @field_validator("verifiedAt")
    @classmethod
    def _validate_verified_at(cls, v: str) -> str:
        raw = v.strip()
        try:
            dt = datetime.fromisoformat(raw.replace("Z", "+00:00"))
        except ValueError as exc:
            raise ValueError("verifiedAt must be a valid UTC ISO 8601 timestamp.") from exc
        if dt.tzinfo is None:
            raise ValueError("verifiedAt must include UTC timezone offset or 'Z'.")
        return raw


class CommunityHistoryEntry(BaseModel):
    """Accepted revision ledger and takedown cutoff for a community entry."""

    model_config = ConfigDict(extra="forbid")

    id: str = Field(min_length=3, max_length=64)
    maxRevision: int = Field(ge=1)
    takedownLastRevision: int | None = Field(default=None, ge=1)
    revisions: list[CommunityHistoryRevision] = Field(min_length=1)

    @field_validator("id")
    @classmethod
    def _validate_entry_id(cls, v: str) -> str:
        clean = v.strip()
        if not ENTRY_ID_RE.match(clean):
            raise ValueError("id must match ^[a-z0-9][a-z0-9-]{2,63}$.")
        return clean

    @model_validator(mode="after")
    def _validate_revisions(self) -> CommunityHistoryEntry:
        seen_revs: set[int] = set()
        revs = [r.revision for r in self.revisions]
        for r in revs:
            if r in seen_revs:
                raise ValueError(f"Duplicate revision {r} in history entry '{self.id}'.")
            seen_revs.add(r)
        if revs != sorted(revs):
            raise ValueError(f"History entry '{self.id}' revisions must be sorted ascending.")
        if self.maxRevision != max(revs):
            raise ValueError(
                f"History entry '{self.id}' maxRevision ({self.maxRevision}) must equal max(revisions) ({max(revs)})."
            )
        return self


class CommunityAcceptedState(BaseModel):
    """Trusted persistent accepted-history state (`community/state.json`) stored on the protected branch."""

    model_config = ConfigDict(extra="forbid")

    stateVersion: Literal[1] = 1
    stateSha256: str
    entries: list[CommunityHistoryEntry] = Field(default_factory=list)
    takedowns: list[TakedownRecord] = Field(default_factory=list)

    @field_validator("stateSha256")
    @classmethod
    def _validate_state_sha(cls, v: str) -> str:
        low = v.strip().lower()
        if not SHA256_RE.match(low):
            raise ValueError("stateSha256 must be a 64-character lowercase hex SHA-256 digest.")
        return low

    @model_validator(mode="after")
    def _validate_consistency(self) -> CommunityAcceptedState:
        seen_entries: set[str] = set()
        entry_by_id: dict[str, CommunityHistoryEntry] = {}
        for entry in self.entries:
            if entry.id in seen_entries:
                raise ValueError(f"Duplicate history entry '{entry.id}' in state.")
            seen_entries.add(entry.id)
            entry_by_id[entry.id] = entry

        seen_tds: set[str] = set()
        td_by_id: dict[str, TakedownRecord] = {}
        for td in self.takedowns:
            if td.id in seen_tds:
                raise ValueError(f"Duplicate takedown '{td.id}' in state.")
            seen_tds.add(td.id)
            td_by_id[td.id] = td

        for eid, entry in entry_by_id.items():
            td = td_by_id.get(eid)
            expected_cutoff = td.lastRevision if td is not None else None
            if entry.takedownLastRevision != expected_cutoff:
                raise ValueError(
                    f"Entry '{eid}' takedownLastRevision ({entry.takedownLastRevision}) does not match takedowns ({expected_cutoff})."
                )
        return self


class CommunityDiagnostic(BaseModel):
    """Localized validation diagnostic pointing to the exact submission file and field."""

    model_config = ConfigDict(extra="forbid")

    severity: Literal["error", "warning"] = "error"
    code: str
    message: str
    filePath: str
    fieldPath: str = "$"


class ValidatedSubmission(BaseModel):
    """Validated submission pair bound to its relative repository paths."""

    model_config = ConfigDict(extra="forbid")

    manifest: SubmissionManifest
    spec: SourceSpec
    manifestPath: str
    sourcePath: str
    canonicalManifestSha256: str


class CommunityValidationReport(BaseModel):
    """Result of validating `community/` offline."""

    model_config = ConfigDict(extra="forbid")

    ok: bool
    diagnostics: list[CommunityDiagnostic] = Field(default_factory=list)
    submissions: list[ValidatedSubmission] = Field(default_factory=list)
    takedowns: list[TakedownRecord] = Field(default_factory=list)
    derivedState: CommunityAcceptedState | None = None


class CommunityBuildArtifactInfo(BaseModel):
    """Metadata of an individual file produced during community build."""

    model_config = ConfigDict(extra="forbid")

    path: str
    sha256: str
    byteSize: int


class CommunityBuildResult(BaseModel):
    """Result of deterministic static community catalog generation."""

    model_config = ConfigDict(extra="forbid")

    ok: bool
    indexPath: str
    indexSha256: str
    catalogSha256: str
    entryCount: int
    takedownCount: int
    files: list[CommunityBuildArtifactInfo] = Field(default_factory=list)


_CREDENTIAL_EXACT_NAMES: frozenset[str] = frozenset(
    {
        "password",
        "passwd",
        "pwd",
        "passcode",
        "pass",
        "secret",
        "token",
        "cookie",
        "cookies",
        "authorization",
        "auth",
        "apikey",
        "api_key",
        "access_key",
        "secret_key",
        "private_key",
        "session",
        "sessionid",
        "session_id",
        "sid",
        "csrf",
        "xsrf",
        "credential",
        "credentials",
        "bearer",
        "jwt",
        "pin",
    }
)
_CREDENTIAL_SENSITIVE_TOKENS: frozenset[str] = frozenset(
    {
        "password",
        "passwd",
        "pwd",
        "passcode",
        "secret",
        "token",
        "cookie",
        "cookies",
        "authorization",
        "apikey",
        "credential",
        "credentials",
        "bearer",
        "jwt",
        "csrf",
        "xsrf",
        "sessionid",
    }
)
_CREDENTIAL_TOKEN_PAIRS: tuple[tuple[str, str], ...] = (
    ("api", "key"),
    ("access", "key"),
    ("secret", "key"),
    ("private", "key"),
    ("session", "id"),
    ("auth", "key"),
    ("user", "pass"),
    ("login", "pass"),
)
_CAMEL_BOUNDARY_1_RE = re.compile(r"([a-z0-9])([A-Z])")
_CAMEL_BOUNDARY_2_RE = re.compile(r"([A-Z]+)([A-Z][a-z])")
_TOKEN_SPLIT_RE = re.compile(r"[-_.\s\[\]'\"]+")


def is_credential_form_field_name(name: str) -> bool:
    """Return True if a POST form field name is an explicit credential/auth/session field."""
    clean = name.strip()
    if not clean:
        return False
    low = clean.lower()
    if low in _CREDENTIAL_EXACT_NAMES:
        return True
    raw_segments = [seg.lower() for seg in _TOKEN_SPLIT_RE.split(clean) if seg]
    if not raw_segments:
        return False
    non_index_segments = [seg for seg in raw_segments if not seg.isdigit()]
    if len(non_index_segments) == 1 and non_index_segments[0] in _CREDENTIAL_EXACT_NAMES:
        return True
    spaced = _CAMEL_BOUNDARY_2_RE.sub(r"\1 \2", _CAMEL_BOUNDARY_1_RE.sub(r"\1 \2", clean))
    tokens = [t.lower() for t in _TOKEN_SPLIT_RE.split(spaced) if t]
    token_set = set(tokens) | set(raw_segments)
    if token_set & _CREDENTIAL_SENSITIVE_TOKENS:
        return True
    for left, right in _CREDENTIAL_TOKEN_PAIRS:
        if left in token_set and right in token_set:
            return True
    return False


def scan_credential_form_fields(spec_payload: Any) -> list[Diagnostic]:
    """Detect credential-like POST form field names in a SourceSpec without ever echoing field values."""
    if isinstance(spec_payload, SourceSpec):
        payload: Any = spec_payload.model_dump(mode="json", exclude_none=True)
    else:
        payload = spec_payload
    if not isinstance(payload, dict):
        return []
    search_block = payload.get("search")
    if not isinstance(search_block, dict):
        return []
    form_fields = search_block.get("formFields")
    if not isinstance(form_fields, list):
        return []
    diagnostics: list[Diagnostic] = []
    for idx, item in enumerate(form_fields):
        if not isinstance(item, dict):
            continue
        raw_name = item.get("name")
        if not isinstance(raw_name, str):
            continue
        field_name = raw_name.strip()
        if is_credential_form_field_name(field_name):
            diagnostics.append(
                Diagnostic(
                    severity="error",
                    category="semantic",
                    code="COMMUNITY_CREDENTIAL_FORM_FIELD_FORBIDDEN",
                    message=(
                        f"Public community submission forbids credential-like POST form field "
                        f"'{field_name}' (value omitted). Keep credentialed sources private locally."
                    ),
                    fieldPath=f"search.formFields[{idx}].name",
                )
            )
    return diagnostics


def scan_forbidden_public_content(obj: Any, *, file_path: str, prefix: str = "") -> list[CommunityDiagnostic]:
    """Scan all string fields in a public submission object for secrets, paths, cookies, HTML, or credential form fields."""
    diagnostics: list[CommunityDiagnostic] = []
    if prefix == "" and isinstance(obj, dict):
        for cred_diag in scan_credential_form_fields(obj):
            diagnostics.append(
                CommunityDiagnostic(
                    severity="error",
                    code=cred_diag.code,
                    message=cred_diag.message,
                    filePath=file_path,
                    fieldPath=cred_diag.fieldPath,
                )
            )
    if isinstance(obj, dict):
        for key in sorted(obj.keys()):
            child_path = f"{prefix}.{key}" if prefix else str(key)
            diagnostics.extend(scan_forbidden_public_content(obj[key], file_path=file_path, prefix=child_path))
    elif isinstance(obj, list):
        for idx, item in enumerate(obj):
            child_path = f"{prefix}[{idx}]"
            diagnostics.extend(scan_forbidden_public_content(item, file_path=file_path, prefix=child_path))
    elif isinstance(obj, str):
        for label, pattern in _FORBIDDEN_PATTERNS:
            if pattern.search(obj):
                diagnostics.append(
                    CommunityDiagnostic(
                        severity="error",
                        code="FORBIDDEN_PUBLIC_CONTENT",
                        message=f"Forbidden private/unsafe content pattern ({label}) found in public field '{prefix or '$'}'.",
                        filePath=file_path,
                        fieldPath=prefix or "$",
                    )
                )
    return diagnostics


def _classify_manifest_error(err: dict[str, Any]) -> tuple[str, str]:
    err_type = str(err.get("type", ""))
    msg = str(err.get("msg", "Manifest validation error."))
    loc = tuple(str(p) for p in err.get("loc", ()))
    if err_type == "extra_forbidden":
        return "NON_PUBLIC_FIELD_FORBIDDEN", msg
    if loc == ("license",) and err_type == "missing":
        return "LICENSE_MISSING", "license is required for public community submissions."
    if "[LICENSE:" in msg:
        after = msg.split("[LICENSE:", 1)[1]
        code, _, rest = after.partition("]")
        return code.strip(), rest.strip()
    if loc and loc[0] == "testEvidence":
        return "INVALID_TEST_EVIDENCE", msg
    return "INVALID_MANIFEST", msg


def validate_submission_pair(
    manifest_raw: Any,
    source_raw: Any,
    *,
    manifest_path: str,
    source_path: str,
    adapter_registry: AdapterRegistry | None = None,
    content_samples: list[Any] | None = None,
    toc_sample: Any | None = None,
    verification_entry: PaginationVerificationEntry | None = None,
    require_paginated_replay_samples: bool = False,
) -> tuple[SubmissionManifest | None, SourceSpec | None, list[CommunityDiagnostic]]:
    """Validate one (manifest.json, source.json) pair with exact filePath and fieldPath diagnostics."""
    from adapters.base import build_default_registry

    diagnostics: list[CommunityDiagnostic] = []
    registry = adapter_registry or build_default_registry()

    if not isinstance(source_raw, dict):
        diagnostics.append(
            CommunityDiagnostic(
                severity="error",
                code="INVALID_SOURCE_SPEC",
                message="source.json must contain a JSON object.",
                filePath=source_path,
                fieldPath="$",
            )
        )
        spec: SourceSpec | None = None
    else:
        try:
            spec = SourceSpec.model_validate(source_raw)
        except ValidationError as exc:
            spec = None
            extra_paths: set[str] = set()
            has_other_errors = False
            for err in exc.errors():
                field_path = ".".join(str(p) for p in err.get("loc", ())) or "$"
                if err.get("type") == "extra_forbidden":
                    extra_paths.add(field_path)
                    diagnostics.append(
                        CommunityDiagnostic(
                            severity="error",
                            code="NON_PUBLIC_FIELD_FORBIDDEN",
                            message=f"Non-whitelisted field '{field_path}' is forbidden in source.json.",
                            filePath=source_path,
                            fieldPath=field_path,
                        )
                    )
                else:
                    has_other_errors = True
            if has_other_errors:
                src_val = validate_source({**source_raw})
                for d in src_val.diagnostics:
                    if d.fieldPath in extra_paths and d.code == "SCHEMA_VALIDATION_ERROR":
                        continue
                    diagnostics.append(
                        CommunityDiagnostic(
                            severity="error",
                            code=d.code,
                            message=d.message,
                            filePath=source_path,
                            fieldPath=d.fieldPath,
                        )
                    )
        diagnostics.extend(scan_forbidden_public_content(source_raw, file_path=source_path))

    if not isinstance(manifest_raw, dict):
        diagnostics.append(
            CommunityDiagnostic(
                severity="error",
                code="INVALID_MANIFEST",
                message="manifest.json must contain a JSON object.",
                filePath=manifest_path,
                fieldPath="$",
            )
        )
        manifest: SubmissionManifest | None = None
    else:
        try:
            manifest = SubmissionManifest.model_validate(manifest_raw)
        except ValidationError as exc:
            manifest = None
            for err in exc.errors():
                field_path = ".".join(str(p) for p in err.get("loc", ())) or "$"
                code, message = _classify_manifest_error(err)
                diagnostics.append(
                    CommunityDiagnostic(
                        severity="error",
                        code=code,
                        message=message,
                        filePath=manifest_path,
                        fieldPath=field_path,
                    )
                )
        diagnostics.extend(scan_forbidden_public_content(manifest_raw, file_path=manifest_path))

    if manifest is None or spec is None:
        return None, None, diagnostics

    actual_spec_sha = canonical_spec_sha256(spec.model_dump(mode="json", exclude_none=True))
    if manifest.specSha256 != actual_spec_sha:
        diagnostics.append(
            CommunityDiagnostic(
                severity="error",
                code="SOURCE_DIGEST_MISMATCH",
                message=f"manifest.specSha256 '{manifest.specSha256}' does not match source.json canonical SHA-256 '{actual_spec_sha}'.",
                filePath=manifest_path,
                fieldPath="specSha256",
            )
        )

    if manifest.testEvidence.specSha256 != manifest.specSha256:
        diagnostics.append(
            CommunityDiagnostic(
                severity="error",
                code="EVIDENCE_DIGEST_MISMATCH",
                message="manifest.testEvidence.specSha256 must match manifest.specSha256.",
                filePath=manifest_path,
                fieldPath="testEvidence.specSha256",
            )
        )

    if manifest.kind != spec.kind:
        diagnostics.append(
            CommunityDiagnostic(
                severity="error",
                code="SUBMISSION_KIND_MISMATCH",
                message=f"manifest.kind '{manifest.kind}' does not match source.kind '{spec.kind}'.",
                filePath=manifest_path,
                fieldPath="kind",
            )
        )

    if manifest.source.baseUrl.rstrip("/") != spec.baseUrl.rstrip("/"):
        diagnostics.append(
            CommunityDiagnostic(
                severity="error",
                code="SUBMISSION_BASEURL_MISMATCH",
                message=f"manifest.source.baseUrl '{manifest.source.baseUrl}' does not match source.baseUrl '{spec.baseUrl}'.",
                filePath=manifest_path,
                fieldPath="source.baseUrl",
            )
        )

    if str(manifest.source.sourceSpecId) != str(spec.id):
        diagnostics.append(
            CommunityDiagnostic(
                severity="error",
                code="SUBMISSION_SOURCE_ID_MISMATCH",
                message=f"manifest.source.sourceSpecId '{manifest.source.sourceSpecId}' does not match source.id '{spec.id}'.",
                filePath=manifest_path,
                fieldPath="source.sourceSpecId",
            )
        )

    resolved_content_samples: list[Any] | None = list(content_samples) if content_samples is not None else None
    resolved_toc_sample: Any | None = toc_sample
    legado_declared = any(t.adapterId == "legado-3" for t in manifest.targets)

    if spec.content.pagination is not None:
        pg_ev = manifest.testEvidence.paginationEvidence
        if pg_ev is None:
            diagnostics.append(
                CommunityDiagnostic(
                    severity="error",
                    code="MISSING_PAGINATION_EVIDENCE",
                    message=(
                        "Paginated submission must include sanitized testEvidence.paginationEvidence "
                        "(verificationScope, stopReason, pageCount, contentSampleSha256, pages)."
                    ),
                    filePath=manifest_path,
                    fieldPath="testEvidence.paginationEvidence",
                )
            )
        else:
            merged_pages = [p for p in pg_ev.pages if p.status == "merged"]
            expected_cont_refs = [p for p in merged_pages if p.pageIndex >= 2]
            if (
                pg_ev.verificationScope != "FULL_CHAPTER_VERIFIED"
                or pg_ev.contentSampleSha256 != manifest.testEvidence.stages["content"].sampleSha256
                or any(p.status == "failed" for p in pg_ev.pages)
                or len(merged_pages) != pg_ev.pageCount
                or expected_cont_refs != pg_ev.continuationPageRefs
            ):
                diagnostics.append(
                    CommunityDiagnostic(
                        severity="error",
                        code="INVALID_PAGINATION_EVIDENCE",
                        message=(
                            "testEvidence.paginationEvidence must prove FULL_CHAPTER_VERIFIED with matching "
                            "contentSampleSha256, consistent merged pageCount, ordered continuationPageRefs, and zero failed pages."
                        ),
                        filePath=manifest_path,
                        fieldPath="testEvidence.paginationEvidence",
                    )
                )

        if verification_entry is not None and pg_ev is not None:
            def _to_sample(stage_name: StageName, item: PaginationVerificationPageSample) -> PageSample:
                raw_bytes = item.html.encode("utf-8")
                return PageSample(
                    pageUrl=item.pageUrl,
                    requestedUrl=item.requestedUrl,
                    stage=stage_name,
                    inputKind="memory",
                    html=item.html,
                    sha256=_sha256_bytes(raw_bytes),
                    byteSize=len(raw_bytes),
                )

            ev_toc = _to_sample("toc", verification_entry.toc)
            ev_content = _to_sample("content", verification_entry.content)
            ev_conts = [_to_sample("content", item) for item in verification_entry.continuations]

            digest_ok = True
            if ev_toc.sha256 != manifest.testEvidence.stages["toc"].sampleSha256:
                digest_ok = False
                diagnostics.append(
                    CommunityDiagnostic(
                        severity="error",
                        code="PAGINATION_SAMPLE_DIGEST_MISMATCH",
                        message="External verification TOC sample SHA-256 does not match manifest.testEvidence.stages.toc.sampleSha256.",
                        filePath=manifest_path,
                        fieldPath="testEvidence.stages.toc.sampleSha256",
                    )
                )
            if ev_content.sha256 != manifest.testEvidence.stages["content"].sampleSha256:
                digest_ok = False
                diagnostics.append(
                    CommunityDiagnostic(
                        severity="error",
                        code="PAGINATION_SAMPLE_DIGEST_MISMATCH",
                        message="External verification content page 1 SHA-256 does not match manifest.testEvidence.stages.content.sampleSha256.",
                        filePath=manifest_path,
                        fieldPath="testEvidence.stages.content.sampleSha256",
                    )
                )
            expected_cont_shas = [c.sha256 for c in pg_ev.continuationPageRefs]
            actual_cont_shas = [c.sha256 for c in ev_conts[: len(expected_cont_shas)]]
            if len(ev_conts) < len(expected_cont_shas) or actual_cont_shas != expected_cont_shas:
                digest_ok = False
                diagnostics.append(
                    CommunityDiagnostic(
                        severity="error",
                        code="PAGINATION_SAMPLE_DIGEST_MISMATCH",
                        message="External verification continuation samples do not match ordered testEvidence.paginationEvidence.continuationPageRefs digests.",
                        filePath=manifest_path,
                        fieldPath="testEvidence.paginationEvidence.continuationPageRefs",
                    )
                )

            if digest_ok:
                ev_stops = extract_toc_stop_urls(spec, ev_toc, current_content_url=ev_content.pageUrl)
                replayed = test_stage(
                    spec,
                    "content",
                    ev_content,
                    continuation_samples=ev_conts,
                    stop_urls=ev_stops,
                )
                expected_pages: list[PublicPaginationPageEvidence] = []
                if replayed.pagination is not None:
                    for tr in replayed.pagination.pages:
                        sha_val = tr.sha256 or (ev_content.sha256 if tr.pageIndex == 1 else None)
                        size_val = tr.byteSize or (ev_content.byteSize if tr.pageIndex == 1 else None)
                        expected_pages.append(
                            PublicPaginationPageEvidence(
                                pageIndex=tr.pageIndex,
                                sha256=sha_val,
                                byteSize=size_val,
                                status=tr.status,  # type: ignore[arg-type]
                                stopReason=tr.stopReason,
                                redirected=bool(
                                    tr.requestedUrl
                                    and _normalize_url_for_compare(tr.requestedUrl)
                                    != _normalize_url_for_compare(tr.pageUrl)
                                ),
                            )
                        )
                if (
                    not replayed.ok
                    or replayed.pagination is None
                    or replayed.pagination.verificationScope != pg_ev.verificationScope
                    or replayed.pagination.stopReason != pg_ev.stopReason
                    or replayed.pagination.pagesMerged != pg_ev.pageCount
                    or expected_pages != pg_ev.pages
                ):
                    diagnostics.append(
                        CommunityDiagnostic(
                            severity="error",
                            code="PAGINATION_REPLAY_FAILED",
                            message=(
                                "Offline pagination replay using --verification-samples did not reproduce "
                                f"manifest testEvidence.paginationEvidence ({pg_ev.verificationScope}, {pg_ev.stopReason}, pages={pg_ev.pageCount})."
                            ),
                            filePath=manifest_path,
                            fieldPath="testEvidence.paginationEvidence",
                        )
                    )
                resolved_toc_sample = ev_toc
                resolved_content_samples = [ev_content, *ev_conts]

        if legado_declared and (resolved_content_samples is None or resolved_toc_sample is None):
            if pg_ev is not None and any(
                tr_pg.status == "stopped"
                and tr_pg.stopReason == "NEXT_CHAPTER_BOUNDARY"
                and tr_pg.redirected
                for tr_pg in pg_ev.pages
            ):
                diagnostics.append(
                    CommunityDiagnostic(
                        severity="error",
                        code="ADAPTER_LEGADO_REDIRECT_BOUNDARY_UNSUPPORTED",
                        message=(
                            "paginationEvidence shows a redirected nextPageUrl stopping at TOC next-chapter boundary; "
                            "Legado 3.26101819 cannot reproduce post-redirect boundary stops."
                        ),
                        filePath=source_path,
                        fieldPath="content.pagination.nextPageUrl",
                    )
                )
            if require_paginated_replay_samples:
                diagnostics.append(
                    CommunityDiagnostic(
                        severity="error",
                        code="PAGINATION_REPLAY_EVIDENCE_REQUIRED",
                        message=(
                            "Paginated submission targeting 'legado-3' requires external --verification-samples "
                            "during offline validation/build to verify single-branch multi-match and redirect boundaries."
                        ),
                        filePath=manifest_path,
                        fieldPath="testEvidence.paginationEvidence",
                    )
                )

    if spec.search.method == "POST":
        if (
            manifest.testEvidence.searchRequestMethod != "POST"
            or not manifest.testEvidence.searchRequestBodySha256
        ):
            diagnostics.append(
                CommunityDiagnostic(
                    severity="error",
                    code="COMMUNITY_POST_REQUEST_EVIDENCE_REQUIRED",
                    message=(
                        "POST search submission must include manifest.testEvidence.searchRequestMethod='POST' "
                        "and searchRequestBodySha256 from verified 4-stage POST execution."
                    ),
                    filePath=manifest_path,
                    fieldPath="search.formFields",
                )
            )

    seen_targets: set[tuple[str, str]] = set()
    for idx, target in enumerate(manifest.targets):
        t_key = (target.adapterId, target.targetVersion)
        if t_key in seen_targets:
            diagnostics.append(
                CommunityDiagnostic(
                    severity="error",
                    code="DUPLICATE_TARGET_DECLARATION",
                    message=f"Duplicate adapter target '{target.adapterId}@{target.targetVersion}'.",
                    filePath=manifest_path,
                    fieldPath=f"targets[{idx}]",
                )
            )
            continue
        seen_targets.add(t_key)

        adapter = registry.get(target.adapterId)
        if adapter is None:
            diagnostics.append(
                CommunityDiagnostic(
                    severity="error",
                    code="ADAPTER_NOT_FOUND",
                    message=f"Unknown reader adapter '{target.adapterId}'.",
                    filePath=manifest_path,
                    fieldPath=f"targets[{idx}].adapterId",
                )
            )
            continue

        caps = adapter.capabilities()
        if target.targetVersion not in caps.targetVersions:
            diagnostics.append(
                CommunityDiagnostic(
                    severity="error",
                    code="UNSUPPORTED_TARGET_VERSION",
                    message=f"Adapter '{target.adapterId}' does not support targetVersion '{target.targetVersion}'.",
                    filePath=manifest_path,
                    fieldPath=f"targets[{idx}].targetVersion",
                )
            )
            continue

        if target.adapterId == "legado-3" and (resolved_content_samples is not None or resolved_toc_sample is not None):
            check_res = adapter.check(
                spec,
                target.targetVersion,
                content_samples=resolved_content_samples,
                toc_sample=resolved_toc_sample,
            )  # type: ignore[call-arg]
        elif (
            target.adapterId == "code-novel-reader"
            and "search_observed_redirects" in inspect.signature(adapter.check).parameters
        ):
            check_res = adapter.check(
                spec,
                target.targetVersion,
                search_observed_redirects=manifest.testEvidence.searchObservedRedirects,
            )  # type: ignore[call-arg]
        else:
            check_res = adapter.check(spec, target.targetVersion)
        if not check_res.ok:
            for d in check_res.diagnostics:
                if d.severity == "error":
                    diagnostics.append(
                        CommunityDiagnostic(
                            severity="error",
                            code=d.code,
                            message=f"[{target.adapterId}@{target.targetVersion}] {d.message}",
                            filePath=source_path,
                            fieldPath=d.fieldPath,
                        )
                    )

    if diagnostics:
        return None, None, diagnostics
    return manifest, spec, []


def _ensure_within_root(path: Path, root: Path, *, rel_label: str) -> tuple[Path | None, CommunityDiagnostic | None]:
    if path.is_symlink():
        return None, CommunityDiagnostic(
            severity="error",
            code="SYMLINK_FORBIDDEN",
            message=f"Symlink '{rel_label}' is forbidden inside community submissions.",
            filePath=rel_label,
            fieldPath="$",
        )
    resolved = path.resolve()
    resolved_root = root.resolve()
    if resolved != resolved_root and resolved_root not in resolved.parents:
        return None, CommunityDiagnostic(
            severity="error",
            code="PATH_OUT_OF_BOUNDS",
            message=f"Path '{rel_label}' resolves outside community root.",
            filePath=rel_label,
            fieldPath="$",
        )
    return resolved, None


def _load_json_checked(path: Path, *, rel_label: str) -> tuple[Any | None, CommunityDiagnostic | None]:
    size = path.stat().st_size
    if size > MAX_SUBMISSION_FILE_BYTES:
        return None, CommunityDiagnostic(
            severity="error",
            code="FILE_TOO_LARGE",
            message=f"File '{rel_label}' ({size} bytes) exceeds limit {MAX_SUBMISSION_FILE_BYTES} bytes.",
            filePath=rel_label,
            fieldPath="$",
        )
    try:
        raw_text = path.read_text(encoding="utf-8")
    except UnicodeDecodeError as exc:
        return None, CommunityDiagnostic(
            severity="error",
            code="INVALID_ENCODING",
            message=f"File '{rel_label}' must be valid UTF-8: {exc}",
            filePath=rel_label,
            fieldPath="$",
        )
    try:
        return json.loads(raw_text), None
    except json.JSONDecodeError as exc:
        return None, CommunityDiagnostic(
            severity="error",
            code="INVALID_JSON",
            message=f"Malformed JSON in '{rel_label}': {exc}",
            filePath=rel_label,
            fieldPath="$",
        )


def _load_takedowns(
    community_dir: Path,
    diagnostics: list[CommunityDiagnostic],
) -> list[TakedownRecord]:
    td_path = community_dir / "takedowns.json"
    if not td_path.exists():
        return []
    resolved, path_err = _ensure_within_root(td_path, community_dir, rel_label="takedowns.json")
    if path_err is not None or resolved is None:
        if path_err:
            diagnostics.append(path_err)
        return []
    raw, json_err = _load_json_checked(resolved, rel_label="takedowns.json")
    if json_err is not None:
        diagnostics.append(json_err)
        return []
    if not isinstance(raw, list):
        diagnostics.append(
            CommunityDiagnostic(
                severity="error",
                code="INVALID_TAKEDOWNS",
                message="takedowns.json must be a JSON array.",
                filePath="takedowns.json",
                fieldPath="$",
            )
        )
        return []
    records: list[TakedownRecord] = []
    seen_ids: set[str] = set()
    for idx, item in enumerate(raw):
        try:
            rec = TakedownRecord.model_validate(item)
        except ValidationError as exc:
            for err in exc.errors():
                fp = ".".join(str(p) for p in err.get("loc", ())) or "$"
                diagnostics.append(
                    CommunityDiagnostic(
                        severity="error",
                        code="INVALID_TAKEDOWN_RECORD",
                        message=str(err.get("msg", "Invalid takedown record.")),
                        filePath="takedowns.json",
                        fieldPath=f"[{idx}].{fp}",
                    )
                )
            continue
        if rec.id in seen_ids:
            diagnostics.append(
                CommunityDiagnostic(
                    severity="error",
                    code="DUPLICATE_TAKEDOWN_ID",
                    message=f"Duplicate takedown record for id '{rec.id}'.",
                    filePath="takedowns.json",
                    fieldPath=f"[{idx}].id",
                )
            )
            continue
        seen_ids.add(rec.id)
        records.append(rec)
    return records


def compute_accepted_state_sha256(
    entries: list[CommunityHistoryEntry],
    takedowns: list[TakedownRecord],
) -> str:
    """Compute canonical SHA-256 digest of accepted community state body."""
    sorted_entries = sorted(entries, key=lambda e: e.id)
    sorted_takedowns = sorted(takedowns, key=lambda t: t.id)
    body = {
        "stateVersion": 1,
        "entries": [e.model_dump(mode="json") for e in sorted_entries],
        "takedowns": [t.model_dump(mode="json") for t in sorted_takedowns],
    }
    return _sha256_bytes(_canonical_json_bytes(body))


def accepted_state_from_index(base_index: CommunityIndex) -> CommunityAcceptedState:
    """Convert an existing verified CommunityIndex into a CommunityAcceptedState baseline."""
    td_by_id = {t.id: t for t in base_index.takedowns}
    history_entries: list[CommunityHistoryEntry] = []
    for entry in sorted(base_index.entries, key=lambda e: e.id):
        revs = [
            CommunityHistoryRevision(
                revision=ref.revision,
                specSha256=ref.specSha256,
                manifestSha256=ref.manifestSha256,
                sourceSpecId=str(entry.source.sourceSpecId),
                verifiedAt=ref.verifiedAt,
            )
            for ref in sorted(entry.revisions, key=lambda r: r.revision)
        ]
        td = td_by_id.get(entry.id)
        history_entries.append(
            CommunityHistoryEntry(
                id=entry.id,
                maxRevision=max(r.revision for r in revs),
                takedownLastRevision=td.lastRevision if td is not None else None,
                revisions=revs,
            )
        )
    sorted_takedowns = sorted(base_index.takedowns, key=lambda t: t.id)
    sha = compute_accepted_state_sha256(history_entries, sorted_takedowns)
    return CommunityAcceptedState(
        stateVersion=1,
        stateSha256=sha,
        entries=history_entries,
        takedowns=sorted_takedowns,
    )


def derive_accepted_state(
    base_state: CommunityAcceptedState | None,
    submissions: list[ValidatedSubmission],
    takedowns: list[TakedownRecord],
) -> CommunityAcceptedState:
    """Derive canonical accepted state by merging baseline history with current validated submissions & takedowns."""
    td_by_id = {t.id: t for t in takedowns}
    rev_map_by_id: dict[str, dict[int, CommunityHistoryRevision]] = {}

    if base_state is not None:
        for base_entry in base_state.entries:
            entry_revs: dict[int, CommunityHistoryRevision] = {}
            for rev_rec in base_entry.revisions:
                entry_revs[rev_rec.revision] = rev_rec
            rev_map_by_id[base_entry.id] = entry_revs

    for sub in submissions:
        entry_revs = rev_map_by_id.setdefault(sub.manifest.id, {})
        rev_num = sub.manifest.revision
        if rev_num not in entry_revs:
            entry_revs[rev_num] = CommunityHistoryRevision(
                revision=rev_num,
                specSha256=sub.manifest.specSha256,
                manifestSha256=sub.canonicalManifestSha256,
                sourceSpecId=str(sub.spec.id),
                verifiedAt=sub.manifest.testEvidence.verifiedAt,
            )

    merged_entries: list[CommunityHistoryEntry] = []
    for entry_id in sorted(rev_map_by_id.keys()):
        revs = [rev_map_by_id[entry_id][r] for r in sorted(rev_map_by_id[entry_id].keys())]
        td = td_by_id.get(entry_id)
        merged_entries.append(
            CommunityHistoryEntry(
                id=entry_id,
                maxRevision=revs[-1].revision,
                takedownLastRevision=td.lastRevision if td is not None else None,
                revisions=revs,
            )
        )

    sorted_takedowns = sorted(takedowns, key=lambda t: t.id)
    sha = compute_accepted_state_sha256(merged_entries, sorted_takedowns)
    return CommunityAcceptedState(
        stateVersion=1,
        stateSha256=sha,
        entries=merged_entries,
        takedowns=sorted_takedowns,
    )


def write_accepted_state(path: Path, state: CommunityAcceptedState) -> CommunityBuildArtifactInfo:
    """Write deterministic canonical `community/state.json` ledger."""
    data = _canonical_json_bytes(state.model_dump(mode="json"))
    return _write_deterministic_file(path, data)


def _load_and_verify_state_file(
    path: Path,
    *,
    role: Literal["baseline", "candidate"],
    diagnostics: list[CommunityDiagnostic],
) -> tuple[CommunityAcceptedState | None, bool]:
    missing_code = "MISSING_BASELINE_STATE" if role == "baseline" else "MISSING_CANDIDATE_STATE"
    invalid_code = "INVALID_BASELINE_STATE" if role == "baseline" else "INVALID_CANDIDATE_STATE"
    tamper_code = "TAMPERED_BASELINE_STATE" if role == "baseline" else "TAMPERED_CANDIDATE_STATE"
    rel_label = str(path) if role == "baseline" else "state.json"

    if path.is_symlink():
        diagnostics.append(
            CommunityDiagnostic(
                severity="error",
                code="SYMLINK_FORBIDDEN",
                message=f"Symlink '{rel_label}' is forbidden for {role} state.",
                filePath=rel_label,
                fieldPath="$",
            )
        )
        return None, False
    if not path.is_file():
        diagnostics.append(
            CommunityDiagnostic(
                severity="error",
                code=missing_code,
                message=f"{role.capitalize()} community state file '{path}' does not exist.",
                filePath=rel_label,
                fieldPath="$",
            )
        )
        return None, False
    size = path.stat().st_size
    if size > MAX_STATE_FILE_BYTES:
        diagnostics.append(
            CommunityDiagnostic(
                severity="error",
                code="FILE_TOO_LARGE",
                message=f"{role.capitalize()} state file '{path}' ({size} bytes) exceeds {MAX_STATE_FILE_BYTES} bytes.",
                filePath=rel_label,
                fieldPath="$",
            )
        )
        return None, False
    try:
        raw_obj = json.loads(path.read_text(encoding="utf-8"))
        state = CommunityAcceptedState.model_validate(raw_obj)
    except Exception as exc:
        diagnostics.append(
            CommunityDiagnostic(
                severity="error",
                code=invalid_code,
                message=f"{role.capitalize()} community state '{path}' is invalid: {exc}",
                filePath=rel_label,
                fieldPath="$",
            )
        )
        return None, False

    computed_sha = compute_accepted_state_sha256(state.entries, state.takedowns)
    if state.stateSha256 != computed_sha:
        diagnostics.append(
            CommunityDiagnostic(
                severity="error",
                code=tamper_code,
                message=(
                    f"{role.capitalize()} stateSha256 '{state.stateSha256}' "
                    f"does not match computed digest '{computed_sha}'."
                ),
                filePath=rel_label,
                fieldPath="stateSha256",
            )
        )
        return None, False
    return state, True


def validate_community_directory(
    community_dir: Path,
    *,
    baseline_state_path: Path | None = None,
    candidate_state_path: Path | None = None,
    baseline_index_path: Path | None = None,
    allow_empty_baseline: bool = False,
    verification_samples_path: Path | None = None,
    adapter_registry: AdapterRegistry | None = None,
) -> CommunityValidationReport:
    """Validate all submissions, directory conventions, uniqueness, and version monotonicity offline."""
    from adapters.base import build_default_registry

    diagnostics: list[CommunityDiagnostic] = []
    verification_samples_map: dict[str, PaginationVerificationEntry] = {}
    if verification_samples_path is not None:
        if not verification_samples_path.is_file():
            diagnostics.append(
                CommunityDiagnostic(
                    severity="error",
                    code="VERIFICATION_SAMPLES_NOT_FOUND",
                    message=f"Verification samples file '{verification_samples_path}' was not found.",
                    filePath=str(verification_samples_path),
                    fieldPath="$",
                )
            )
        else:
            try:
                verification_samples_map = load_verification_samples_map(verification_samples_path)
            except Exception as exc:
                diagnostics.append(
                    CommunityDiagnostic(
                        severity="error",
                        code="INVALID_VERIFICATION_SAMPLES",
                        message=f"Verification samples file '{verification_samples_path}' is invalid: {exc}",
                        filePath=str(verification_samples_path),
                        fieldPath="$",
                    )
                )

    root = community_dir.resolve()
    submissions_dir = root / "submissions"
    if not submissions_dir.is_dir():
        diagnostics.append(
            CommunityDiagnostic(
                severity="error",
                code="MISSING_SUBMISSIONS_DIR",
                message="Required directory 'community/submissions' does not exist.",
                filePath="submissions",
                fieldPath="$",
            )
        )
        return CommunityValidationReport(ok=False, diagnostics=diagnostics)

    _, sub_root_err = _ensure_within_root(submissions_dir, root, rel_label="submissions")
    if sub_root_err is not None:
        diagnostics.append(sub_root_err)
        return CommunityValidationReport(ok=False, diagnostics=diagnostics)

    takedowns = _load_takedowns(root, diagnostics)
    takedown_by_id = {td.id: td for td in takedowns}

    # Load baseline accepted state (preferred `--baseline-state`, or `--baseline-index` migration fallback)
    base_state: CommunityAcceptedState | None = None
    baseline_ok = True
    if baseline_state_path is not None and baseline_index_path is not None:
        diagnostics.append(
            CommunityDiagnostic(
                severity="error",
                code="CONFLICTING_BASELINE_OPTIONS",
                message="Specify at most one of baseline_state_path or baseline_index_path.",
                filePath="state.json",
                fieldPath="$",
            )
        )
        baseline_ok = False
    elif baseline_state_path is not None:
        base_state, baseline_ok = _load_and_verify_state_file(
            baseline_state_path, role="baseline", diagnostics=diagnostics
        )
    elif baseline_index_path is not None:
        if not baseline_index_path.is_file():
            diagnostics.append(
                CommunityDiagnostic(
                    severity="error",
                    code="MISSING_BASELINE_INDEX",
                    message=f"Baseline community index '{baseline_index_path}' does not exist.",
                    filePath=str(baseline_index_path),
                    fieldPath="$",
                )
            )
            baseline_ok = False
        else:
            try:
                base_raw = json.loads(baseline_index_path.read_text(encoding="utf-8"))
                base_index = CommunityIndex.model_validate(base_raw)
            except Exception as exc:
                diagnostics.append(
                    CommunityDiagnostic(
                        severity="error",
                        code="INVALID_BASELINE_INDEX",
                        message=f"Baseline community index '{baseline_index_path}' is invalid: {exc}",
                        filePath=str(baseline_index_path),
                        fieldPath="$",
                    )
                )
                baseline_ok = False
            else:
                expected_base_body = {
                    "indexVersion": base_index.indexVersion,
                    "entries": [e.model_dump(mode="json") for e in base_index.entries],
                    "takedowns": [t.model_dump(mode="json") for t in sorted(base_index.takedowns, key=lambda t: t.id)],
                }
                computed_base_sha = _sha256_bytes(_canonical_json_bytes(expected_base_body))
                if base_index.catalogSha256 != computed_base_sha:
                    diagnostics.append(
                        CommunityDiagnostic(
                            severity="error",
                            code="TAMPERED_BASELINE_INDEX",
                            message=(
                                f"Baseline index catalogSha256 '{base_index.catalogSha256}' "
                                f"does not match computed digest '{computed_base_sha}'."
                            ),
                            filePath=str(baseline_index_path),
                            fieldPath="catalogSha256",
                        )
                    )
                    baseline_ok = False
                else:
                    base_state = accepted_state_from_index(base_index)
    elif not allow_empty_baseline:
        diagnostics.append(
            CommunityDiagnostic(
                severity="error",
                code="BASELINE_REQUIRED",
                message="Baseline state or index is required unless --allow-empty-baseline is explicitly provided for initial bootstrap.",
                filePath="state.json",
                fieldPath="$",
            )
        )
        baseline_ok = False

    # Seed historical UUID ownership so delisted/deleted entries keep exclusive ownership of their sourceSpecId
    uuid_to_entry_id: dict[str, str] = {}
    if base_state is not None:
        for base_entry in base_state.entries:
            for hist_rev in base_entry.revisions:
                uuid_to_entry_id.setdefault(hist_rev.sourceSpecId, base_entry.id)

    # Check for any symlinks anywhere inside submissions_dir before traversal
    for child in sorted(submissions_dir.rglob("*")):
        rel = child.relative_to(root).as_posix()
        _, path_err = _ensure_within_root(child, root, rel_label=rel)
        if path_err is not None:
            diagnostics.append(path_err)

    validated: list[ValidatedSubmission] = []
    seen_entry_revs: dict[tuple[str, int], str] = {}
    registry = adapter_registry or build_default_registry()

    for entry_dir in sorted(submissions_dir.iterdir()):
        rel_entry = entry_dir.relative_to(root).as_posix()
        if not entry_dir.is_dir():
            diagnostics.append(
                CommunityDiagnostic(
                    severity="error",
                    code="INVALID_SUBMISSION_PATH",
                    message=f"Unexpected non-directory '{rel_entry}' inside submissions/.",
                    filePath=rel_entry,
                    fieldPath="$",
                )
            )
            continue
        if not ENTRY_ID_RE.match(entry_dir.name):
            diagnostics.append(
                CommunityDiagnostic(
                    severity="error",
                    code="INVALID_SUBMISSION_PATH",
                    message=f"Submission folder '{entry_dir.name}' does not match ^[a-z0-9][a-z0-9-]{{2,63}}$.",
                    filePath=rel_entry,
                    fieldPath="id",
                )
            )

        for rev_dir in sorted(entry_dir.iterdir()):
            rel_rev = rev_dir.relative_to(root).as_posix()
            if not rev_dir.is_dir():
                diagnostics.append(
                    CommunityDiagnostic(
                        severity="error",
                        code="INVALID_SUBMISSION_PATH",
                        message=f"Unexpected file '{rel_rev}' inside entry directory; expected r<revision>/ folders.",
                        filePath=rel_rev,
                        fieldPath="$",
                    )
                )
                continue
            rev_match = REV_DIR_RE.match(rev_dir.name)
            if not rev_match:
                diagnostics.append(
                    CommunityDiagnostic(
                        severity="error",
                        code="INVALID_SUBMISSION_PATH",
                        message=f"Revision folder '{rev_dir.name}' must match r<integer>=r1, r2, ...",
                        filePath=rel_rev,
                        fieldPath="revision",
                    )
                )

            extra_items = [p for p in sorted(rev_dir.iterdir()) if p.name not in ("manifest.json", "source.json")]
            for extra in extra_items:
                diagnostics.append(
                    CommunityDiagnostic(
                        severity="error",
                        code="UNEXPECTED_SUBMISSION_FILE",
                        message=f"Unexpected file/dir '{extra.name}' in submission revision folder; only manifest.json and source.json are allowed.",
                        filePath=extra.relative_to(root).as_posix(),
                        fieldPath="$",
                    )
                )

            manifest_file = rev_dir / "manifest.json"
            source_file = rev_dir / "source.json"
            rel_manifest = manifest_file.relative_to(root).as_posix()
            rel_source = source_file.relative_to(root).as_posix()

            if not manifest_file.is_file():
                diagnostics.append(
                    CommunityDiagnostic(
                        severity="error",
                        code="MISSING_SUBMISSION_FILE",
                        message="Missing required manifest.json.",
                        filePath=rel_manifest,
                        fieldPath="$",
                    )
                )
                continue
            if not source_file.is_file():
                diagnostics.append(
                    CommunityDiagnostic(
                        severity="error",
                        code="MISSING_SUBMISSION_FILE",
                        message="Missing required source.json.",
                        filePath=rel_source,
                        fieldPath="$",
                    )
                )
                continue

            manifest_raw, m_err = _load_json_checked(manifest_file, rel_label=rel_manifest)
            source_raw, s_err = _load_json_checked(source_file, rel_label=rel_source)
            if m_err is not None:
                diagnostics.append(m_err)
            if s_err is not None:
                diagnostics.append(s_err)
            if m_err is not None or s_err is not None:
                continue

            rev_key = f"{entry_dir.name}/r{rev_match.group(1)}" if rev_match else entry_dir.name
            ver_entry = verification_samples_map.get(rev_key) or verification_samples_map.get(entry_dir.name)
            manifest, spec, pair_diags = validate_submission_pair(
                manifest_raw,
                source_raw,
                manifest_path=rel_manifest,
                source_path=rel_source,
                adapter_registry=registry,
                verification_entry=ver_entry,
                require_paginated_replay_samples=True,
            )
            diagnostics.extend(pair_diags)
            if manifest is None or spec is None:
                continue

            if manifest.id != entry_dir.name:
                diagnostics.append(
                    CommunityDiagnostic(
                        severity="error",
                        code="DIRECTORY_ID_MISMATCH",
                        message=f"manifest.id '{manifest.id}' does not match directory '{entry_dir.name}'.",
                        filePath=rel_manifest,
                        fieldPath="id",
                    )
                )
            if rev_match and manifest.revision != int(rev_match.group(1)):
                diagnostics.append(
                    CommunityDiagnostic(
                        severity="error",
                        code="DIRECTORY_REVISION_MISMATCH",
                        message=f"manifest.revision {manifest.revision} does not match directory '{rev_dir.name}'.",
                        filePath=rel_manifest,
                        fieldPath="revision",
                    )
                )

            key = (manifest.id, manifest.revision)
            if key in seen_entry_revs:
                diagnostics.append(
                    CommunityDiagnostic(
                        severity="error",
                        code="DUPLICATE_ENTRY_REVISION",
                        message=f"Duplicate entry id '{manifest.id}' revision {manifest.revision} (already defined at '{seen_entry_revs[key]}').",
                        filePath=rel_manifest,
                        fieldPath="revision",
                    )
                )
            else:
                seen_entry_revs[key] = rel_manifest

            spec_uuid = str(spec.id)
            if spec_uuid in uuid_to_entry_id and uuid_to_entry_id[spec_uuid] != manifest.id:
                diagnostics.append(
                    CommunityDiagnostic(
                        severity="error",
                        code="DUPLICATE_SOURCE_UUID",
                        message=f"Source UUID '{spec_uuid}' is already used by entry '{uuid_to_entry_id[spec_uuid]}'.",
                        filePath=rel_source,
                        fieldPath="id",
                    )
                )
            else:
                uuid_to_entry_id[spec_uuid] = manifest.id

            manifest_sha = _sha256_bytes(_canonical_json_bytes(manifest.model_dump(mode="json", exclude_none=True)))
            validated.append(
                ValidatedSubmission(
                    manifest=manifest,
                    spec=spec,
                    manifestPath=rel_manifest,
                    sourcePath=rel_source,
                    canonicalManifestSha256=manifest_sha,
                )
            )

    # Check per-entry contiguous revision sequence (combining persistent baseline history + current submissions)
    by_entry: dict[str, list[ValidatedSubmission]] = {}
    for sub in validated:
        by_entry.setdefault(sub.manifest.id, []).append(sub)
    base_entry_by_id = {e.id: e for e in base_state.entries} if base_state is not None else {}

    for entry_id, subs in sorted(by_entry.items()):
        subs.sort(key=lambda s: s.manifest.revision)
        revs = [s.manifest.revision for s in subs]
        hist_entry = base_entry_by_id.get(entry_id)
        hist_revs = {r.revision for r in hist_entry.revisions} if hist_entry is not None else set()
        all_known_revs = sorted(hist_revs | set(revs))
        expected_revs = list(range(1, all_known_revs[-1] + 1)) if all_known_revs else []
        if all_known_revs != expected_revs:
            diagnostics.append(
                CommunityDiagnostic(
                    severity="error",
                    code="REVISION_SEQUENCE_INVALID",
                    message=(
                        f"Entry '{entry_id}' combined history+submitted revisions {all_known_revs} "
                        f"must be contiguous starting at 1 ({expected_revs})."
                    ),
                    filePath=subs[0].manifestPath,
                    fieldPath="revision",
                )
            )

    # Strict baseline checks against persisted accepted state (takedown immutability, delisted revision digests, no regression)
    if base_state is not None:
        for base_td in base_state.takedowns:
            curr_td = takedown_by_id.get(base_td.id)
            if curr_td is None:
                diagnostics.append(
                    CommunityDiagnostic(
                        severity="error",
                        code="TAKEDOWN_RECORD_REMOVED",
                        message=f"Existing takedown record for '{base_td.id}' (lastRevision={base_td.lastRevision}) was removed.",
                        filePath="takedowns.json",
                        fieldPath="$",
                    )
                )
                continue
            if curr_td.lastRevision < base_td.lastRevision:
                diagnostics.append(
                    CommunityDiagnostic(
                        severity="error",
                        code="TAKEDOWN_REVISION_REGRESSION",
                        message=(
                            f"Takedown lastRevision for '{base_td.id}' decreased from "
                            f"{base_td.lastRevision} to {curr_td.lastRevision}."
                        ),
                        filePath="takedowns.json",
                        fieldPath="lastRevision",
                    )
                )

        for base_entry in base_state.entries:
            subs = by_entry.get(base_entry.id, [])
            sub_by_rev = {s.manifest.revision: s for s in subs}
            max_rev = max(sub_by_rev.keys(), default=0)
            td = takedown_by_id.get(base_entry.id)
            delisted_cutoff = td.lastRevision if td is not None else 0

            if not subs:
                if delisted_cutoff < base_entry.maxRevision:
                    diagnostics.append(
                        CommunityDiagnostic(
                            severity="error",
                            code="VERSION_REGRESSION",
                            message=(
                                f"Entry '{base_entry.id}' (maxRevision {base_entry.maxRevision}) "
                                f"was removed without a matching takedown record covering r{base_entry.maxRevision}."
                            ),
                            filePath="takedowns.json",
                            fieldPath="$",
                        )
                    )
            elif max_rev < base_entry.maxRevision and delisted_cutoff < base_entry.maxRevision:
                diagnostics.append(
                    CommunityDiagnostic(
                        severity="error",
                        code="VERSION_REGRESSION",
                        message=f"Entry '{base_entry.id}' downgraded from baseline revision {base_entry.maxRevision} to {max_rev}.",
                        filePath=subs[-1].manifestPath,
                        fieldPath="revision",
                    )
                )

            for hist in base_entry.revisions:
                curr = sub_by_rev.get(hist.revision)
                if curr is None:
                    # Active revisions above takedown cutoff must stay present; delisted revisions may have raw files removed
                    # while remaining permanently pinned in community/state.json.
                    if hist.revision > delisted_cutoff:
                        diagnostics.append(
                            CommunityDiagnostic(
                                severity="error",
                                code="VERSION_REGRESSION",
                                message=f"Active historical revision {hist.revision} of '{base_entry.id}' was deleted.",
                                filePath=f"submissions/{base_entry.id}/r{hist.revision}/manifest.json",
                                fieldPath="revision",
                            )
                        )
                    continue
                if curr.manifest.specSha256 != hist.specSha256 or curr.canonicalManifestSha256 != hist.manifestSha256:
                    diagnostics.append(
                        CommunityDiagnostic(
                            severity="error",
                            code="SAME_REVISION_CONTENT_MUTATED",
                            message=(
                                f"Revision {hist.revision} of '{base_entry.id}' mutated historical content "
                                f"without incrementing revision."
                            ),
                            filePath=curr.manifestPath,
                            fieldPath="revision",
                        )
                    )

    derived_state: CommunityAcceptedState | None = None
    if baseline_ok and not diagnostics:
        derived_state = derive_accepted_state(base_state, validated, takedowns)

    if candidate_state_path is not None:
        cand_state, cand_ok = _load_and_verify_state_file(
            candidate_state_path, role="candidate", diagnostics=diagnostics
        )
        if cand_ok and cand_state is not None and derived_state is not None:
            if cand_state.model_dump(mode="json") != derived_state.model_dump(mode="json"):
                diagnostics.append(
                    CommunityDiagnostic(
                        severity="error",
                        code="CANDIDATE_STATE_MISMATCH",
                        message=(
                            "Candidate community/state.json does not match the exact deterministic state "
                            "derived from baseline state + submitted revisions + takedowns.json."
                        ),
                        filePath="state.json",
                        fieldPath="$",
                    )
                )

    return CommunityValidationReport(
        ok=len(diagnostics) == 0,
        diagnostics=diagnostics,
        submissions=validated,
        takedowns=takedowns,
        derivedState=derived_state if not diagnostics else None,
    )


def _write_deterministic_file(path: Path, data: bytes) -> CommunityBuildArtifactInfo:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
    return CommunityBuildArtifactInfo(
        path=path.as_posix(),
        sha256=_sha256_bytes(data),
        byteSize=len(data),
    )


def compute_import_bundle_sha256(
    *,
    entry_id: str,
    revision: int,
    manifest_obj: dict[str, Any],
    source_obj: dict[str, Any],
    spec_sha256: str,
    manifest_sha256: str,
) -> str:
    """Compute canonical SHA-256 over the immutable payload of a CommunityImportBundle."""
    payload = {
        "bundleVersion": 1,
        "kind": "booksource-community-import",
        "entryId": entry_id,
        "revision": revision,
        "manifest": manifest_obj,
        "source": source_obj,
        "specSha256": spec_sha256,
        "manifestSha256": manifest_sha256,
    }
    return _sha256_bytes(_canonical_json_bytes(payload))


def build_community_import_bundle(manifest: SubmissionManifest, spec: SourceSpec) -> CommunityImportBundle:
    """Construct a portable CommunityImportBundle with verified integrity digests."""
    manifest_obj = manifest.model_dump(mode="json", exclude_none=True)
    source_obj = spec.model_dump(mode="json", exclude_none=True)
    spec_sha = canonical_spec_sha256(source_obj)
    manifest_sha = _sha256_bytes(_canonical_json_bytes(manifest_obj))
    bundle_sha = compute_import_bundle_sha256(
        entry_id=manifest.id,
        revision=manifest.revision,
        manifest_obj=manifest_obj,
        source_obj=source_obj,
        spec_sha256=spec_sha,
        manifest_sha256=manifest_sha,
    )
    return CommunityImportBundle(
        bundleVersion=1,
        kind="booksource-community-import",
        entryId=manifest.id,
        revision=manifest.revision,
        manifest=manifest,
        source=spec,
        integrity=CommunityImportBundleIntegrity(
            specSha256=spec_sha,
            manifestSha256=manifest_sha,
            bundleSha256=bundle_sha,
        ),
    )


def validate_community_import_bundle_bytes(
    raw_bytes: bytes,
    *,
    max_bytes: int = MAX_COMMUNITY_IMPORT_BUNDLE_BYTES,
    adapter_registry: AdapterRegistry | None = None,
) -> tuple[CommunityImportBundle | None, str | None, str | None]:
    """Validate an uploaded portable `.community-import.json` file strictly before workbench preview/import."""
    if not raw_bytes:
        return None, "IMPORT_BUNDLE_EMPTY", "Community import file is empty."
    if len(raw_bytes) > max_bytes:
        return (
            None,
            "IMPORT_BUNDLE_TOO_LARGE",
            f"Community import file ({len(raw_bytes)} bytes) exceeds limit {max_bytes} bytes.",
        )
    try:
        raw_obj = json.loads(raw_bytes.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        return None, "INVALID_IMPORT_BUNDLE", f"Community import file is not valid UTF-8 JSON: {exc}"

    if not isinstance(raw_obj, dict):
        return None, "INVALID_IMPORT_BUNDLE", "Community import file must contain a JSON object."

    try:
        bundle = CommunityImportBundle.model_validate(raw_obj)
    except ValidationError as exc:
        return None, "INVALID_IMPORT_BUNDLE", f"Community import file failed schema validation: {exc}"

    if bundle.entryId != bundle.manifest.id or bundle.revision != bundle.manifest.revision:
        return (
            None,
            "IMPORT_BUNDLE_CONSISTENCY_ERROR",
            "Import bundle entryId/revision do not match embedded manifest.id/manifest.revision.",
        )

    manifest_obj = bundle.manifest.model_dump(mode="json", exclude_none=True)
    source_obj = bundle.source.model_dump(mode="json", exclude_none=True)
    _, _, pair_diags = validate_submission_pair(
        manifest_obj,
        source_obj,
        manifest_path=f"{bundle.entryId}/r{bundle.revision}/manifest.json",
        source_path=f"{bundle.entryId}/r{bundle.revision}/source.json",
        adapter_registry=adapter_registry,
    )
    if pair_diags:
        first = pair_diags[0]
        return None, first.code, f"{first.filePath}:{first.fieldPath} {first.message}"

    actual_spec_sha = canonical_spec_sha256(source_obj)
    actual_manifest_sha = _sha256_bytes(_canonical_json_bytes(manifest_obj))
    actual_bundle_sha = compute_import_bundle_sha256(
        entry_id=bundle.entryId,
        revision=bundle.revision,
        manifest_obj=manifest_obj,
        source_obj=source_obj,
        spec_sha256=actual_spec_sha,
        manifest_sha256=actual_manifest_sha,
    )
    if (
        bundle.integrity.specSha256 != actual_spec_sha
        or bundle.integrity.manifestSha256 != actual_manifest_sha
        or bundle.integrity.bundleSha256 != actual_bundle_sha
    ):
        return (
            None,
            "IMPORT_BUNDLE_DIGEST_MISMATCH",
            "Community import bundle integrity SHA-256 digest mismatch (file may be corrupted or tampered).",
        )

    return bundle, None, None


def _mirror_built_catalog(src_dir: Path, dest_dir: Path) -> None:
    dest = dest_dir.resolve()
    dest.mkdir(parents=True, exist_ok=True)
    for sub in ("sources", "downloads", "packages"):
        target_sub = dest / sub
        if target_sub.exists():
            shutil.rmtree(target_sub)
        src_sub = src_dir / sub
        if src_sub.exists():
            shutil.copytree(src_sub, target_sub)
    shutil.copy2(src_dir / "index.json", dest / "index.json")


def build_community_catalog(
    community_dir: Path,
    *,
    output_dir: Path | None = None,
    baseline_state_path: Path | None = None,
    candidate_state_path: Path | None = None,
    baseline_index_path: Path | None = None,
    allow_empty_baseline: bool = False,
    verification_samples_path: Path | None = None,
    write_state_path: Path | None = None,
    sync_web_public_dir: Path | None = None,
    adapter_registry: AdapterRegistry | None = None,
) -> CommunityBuildResult:
    """Validate submissions and deterministically build static community index, rules, and reader artifacts."""
    from adapters.base import AdapterExportError, build_default_registry

    registry = adapter_registry or build_default_registry()
    report = validate_community_directory(
        community_dir,
        baseline_state_path=baseline_state_path,
        candidate_state_path=candidate_state_path,
        baseline_index_path=baseline_index_path,
        allow_empty_baseline=allow_empty_baseline,
        verification_samples_path=verification_samples_path,
        adapter_registry=registry,
    )
    if not report.ok:
        summary = "; ".join(f"{d.filePath}:{d.fieldPath} [{d.code}] {d.message}" for d in report.diagnostics)
        raise ValueError(f"Community validation failed: {summary}")
    ver_samples_map: dict[str, PaginationVerificationEntry] = (
        load_verification_samples_map(verification_samples_path)
        if verification_samples_path is not None and verification_samples_path.is_file()
        else {}
    )

    out_root = (output_dir or community_dir).resolve()
    out_root.mkdir(parents=True, exist_ok=True)
    for clean_sub in ("sources", "downloads", "packages"):
        sub_path = out_root / clean_sub
        if sub_path.exists():
            shutil.rmtree(sub_path)

    takedown_by_id = {td.id: td for td in report.takedowns}
    by_entry: dict[str, list[ValidatedSubmission]] = {}
    for sub in report.submissions:
        by_entry.setdefault(sub.manifest.id, []).append(sub)

    written_files: list[CommunityBuildArtifactInfo] = []
    entries: list[CommunityIndexEntry] = []

    for entry_id in sorted(by_entry.keys()):
        subs = sorted(by_entry[entry_id], key=lambda s: s.manifest.revision)
        td = takedown_by_id.get(entry_id)
        delisted_cutoff = td.lastRevision if td is not None else 0
        # Filter out delisted revisions completely; publishing a higher revision only restores revisions above cutoff.
        active_subs = [s for s in subs if s.manifest.revision > delisted_cutoff]
        if not active_subs:
            continue
        latest = active_subs[-1]

        rev_refs: list[CommunityRevisionRef] = []
        latest_source_ref: CommunityFileRef | None = None
        latest_manifest_ref: CommunityFileRef | None = None

        for sub in active_subs:
            rev = sub.manifest.revision
            src_rel = f"sources/{entry_id}/r{rev}/source.json"
            man_rel = f"sources/{entry_id}/r{rev}/manifest.json"
            src_bytes = _canonical_json_bytes(sub.spec.model_dump(mode="json", exclude_none=True))
            man_bytes = _canonical_json_bytes(sub.manifest.model_dump(mode="json", exclude_none=True))

            src_info = _write_deterministic_file(out_root / src_rel, src_bytes)
            man_info = _write_deterministic_file(out_root / man_rel, man_bytes)
            written_files.append(
                CommunityBuildArtifactInfo(path=src_rel, sha256=src_info.sha256, byteSize=src_info.byteSize)
            )
            written_files.append(
                CommunityBuildArtifactInfo(path=man_rel, sha256=man_info.sha256, byteSize=man_info.byteSize)
            )

            rev_refs.append(
                CommunityRevisionRef(
                    revision=rev,
                    changeSummary=sub.manifest.changeSummary,
                    specSha256=sub.manifest.specSha256,
                    manifestPath=man_rel,
                    manifestSha256=man_info.sha256,
                    sourcePath=src_rel,
                    sourceFileSha256=src_info.sha256,
                    verifiedAt=sub.manifest.testEvidence.verifiedAt,
                )
            )
            if rev == latest.manifest.revision:
                latest_source_ref = CommunityFileRef(
                    path=src_rel, sha256=src_info.sha256, byteSize=src_info.byteSize
                )
                latest_manifest_ref = CommunityFileRef(
                    path=man_rel, sha256=man_info.sha256, byteSize=man_info.byteSize
                )

        assert latest_source_ref is not None and latest_manifest_ref is not None

        pkg_rel = f"packages/{entry_id}/r{latest.manifest.revision}/{entry_id}-r{latest.manifest.revision}.community-import.json"
        pkg_bundle = build_community_import_bundle(latest.manifest, latest.spec)
        pkg_bytes = _canonical_json_bytes(pkg_bundle.model_dump(mode="json", exclude_none=True))
        pkg_info = _write_deterministic_file(out_root / pkg_rel, pkg_bytes)
        written_files.append(
            CommunityBuildArtifactInfo(path=pkg_rel, sha256=pkg_info.sha256, byteSize=pkg_info.byteSize)
        )
        import_bundle_ref = CommunityFileRef(path=pkg_rel, sha256=pkg_info.sha256, byteSize=pkg_info.byteSize)

        target_artifacts: list[CommunityTargetArtifact] = []
        v_ent = ver_samples_map.get(f"{entry_id}/r{latest.manifest.revision}") or ver_samples_map.get(entry_id)
        for target in sorted(latest.manifest.targets, key=lambda t: (t.adapterId, t.targetVersion)):
            adapter = registry.get(target.adapterId)
            assert adapter is not None
            try:
                if target.adapterId == "legado-3" and latest.spec.content.pagination is not None and v_ent is not None:
                    ev_toc = PageSample(
                        pageUrl=v_ent.toc.pageUrl,
                        requestedUrl=v_ent.toc.requestedUrl,
                        stage="toc",
                        inputKind="memory",
                        html=v_ent.toc.html,
                        sha256=_sha256_bytes(v_ent.toc.html.encode("utf-8")),
                        byteSize=len(v_ent.toc.html.encode("utf-8")),
                    )
                    ev_c_samples = [
                        PageSample(
                            pageUrl=v_ent.content.pageUrl,
                            requestedUrl=v_ent.content.requestedUrl,
                            stage="content",
                            inputKind="memory",
                            html=v_ent.content.html,
                            sha256=_sha256_bytes(v_ent.content.html.encode("utf-8")),
                            byteSize=len(v_ent.content.html.encode("utf-8")),
                        ),
                        *[
                            PageSample(
                                pageUrl=item.pageUrl,
                                requestedUrl=item.requestedUrl,
                                stage="content",
                                inputKind="memory",
                                html=item.html,
                                sha256=_sha256_bytes(item.html.encode("utf-8")),
                                byteSize=len(item.html.encode("utf-8")),
                            )
                            for item in v_ent.continuations
                        ],
                    ]
                    exported = adapter.export(
                        latest.spec,
                        target.targetVersion,
                        content_samples=ev_c_samples,
                        toc_sample=ev_toc,
                    )  # type: ignore[call-arg]
                elif (
                    target.adapterId == "code-novel-reader"
                    and "search_observed_redirects" in inspect.signature(adapter.export).parameters
                ):
                    exported = adapter.export(
                        latest.spec,
                        target.targetVersion,
                        search_observed_redirects=latest.manifest.testEvidence.searchObservedRedirects,
                    )  # type: ignore[call-arg]
                else:
                    exported = adapter.export(latest.spec, target.targetVersion)
            except AdapterExportError as exc:
                raise ValueError(f"Export failed for '{entry_id}' ({target.adapterId}): {exc}") from exc

            dl_rel = f"downloads/{entry_id}/r{latest.manifest.revision}/{target.adapterId}-{target.targetVersion}.json"
            dl_bytes = exported.content.encode("utf-8")
            dl_info = _write_deterministic_file(out_root / dl_rel, dl_bytes)
            written_files.append(
                CommunityBuildArtifactInfo(path=dl_rel, sha256=dl_info.sha256, byteSize=dl_info.byteSize)
            )
            caps = adapter.capabilities()
            target_artifacts.append(
                CommunityTargetArtifact(
                    adapterId=exported.adapterId,
                    adapterDisplayName=caps.displayName,
                    adapterVersion=exported.adapterVersion,
                    targetVersion=exported.targetVersion,
                    compatibilityStatus=target.compatibilityStatus,
                    evidenceType=target.evidenceType,
                    filename=exported.filename,
                    path=dl_rel,
                    sha256=dl_info.sha256,
                    byteSize=dl_info.byteSize,
                    warnings=exported.warnings,
                )
            )

        entries.append(
            CommunityIndexEntry(
                id=latest.manifest.id,
                revision=latest.manifest.revision,
                kind=latest.manifest.kind,
                name=latest.manifest.name,
                baseUrl=latest.manifest.source.baseUrl,
                contributor=latest.manifest.contributor,
                license=latest.manifest.license,
                changeSummary=latest.manifest.changeSummary,
                summary=latest.manifest.changeSummary,
                specSha256=latest.manifest.specSha256,
                adapters=sorted({t.adapterId for t in target_artifacts}),
                source=latest.manifest.source,
                sourceFile=latest_source_ref,
                manifestFile=latest_manifest_ref,
                importBundleFile=import_bundle_ref,
                targets=target_artifacts,
                testEvidence=latest.manifest.testEvidence,
                revisions=rev_refs,
            )
        )

    sorted_takedowns = sorted(report.takedowns, key=lambda t: t.id)
    catalog_body = {
        "indexVersion": 1,
        "entries": [e.model_dump(mode="json") for e in entries],
        "takedowns": [t.model_dump(mode="json") for t in sorted_takedowns],
    }
    catalog_sha = _sha256_bytes(_canonical_json_bytes(catalog_body))
    index_obj = CommunityIndex(
        indexVersion=1,
        catalogSha256=catalog_sha,
        entries=entries,
        takedowns=sorted_takedowns,
    )
    index_bytes = _canonical_json_bytes(index_obj.model_dump(mode="json"))
    index_path = out_root / "index.json"
    index_info = _write_deterministic_file(index_path, index_bytes)
    written_files.append(
        CommunityBuildArtifactInfo(path="index.json", sha256=index_info.sha256, byteSize=index_info.byteSize)
    )
    written_files.sort(key=lambda item: item.path)

    if sync_web_public_dir is not None and sync_web_public_dir.resolve() != out_root:
        _mirror_built_catalog(out_root, sync_web_public_dir)

    if write_state_path is not None and report.derivedState is not None:
        write_accepted_state(write_state_path, report.derivedState)

    return CommunityBuildResult(
        ok=True,
        indexPath=index_path.as_posix(),
        indexSha256=index_info.sha256,
        catalogSha256=catalog_sha,
        entryCount=len(entries),
        takedownCount=len(sorted_takedowns),
        files=written_files,
    )


def export_community_state_schema() -> dict[str, Any]:
    """Export Draft 2020-12 JSON Schema for persistent `community/state.json`."""
    state_schema = CommunityAcceptedState.model_json_schema()
    state_schema["$schema"] = "https://json-schema.org/draft/2020-12/schema"
    state_schema["$id"] = "https://booksource-studio.local/schemas/community_state.v1.schema.json"
    return state_schema


def export_community_schemas() -> tuple[dict[str, Any], dict[str, Any]]:
    """Export Draft 2020-12 JSON Schemas for SubmissionManifest and CommunityIndex."""
    manifest_schema = SubmissionManifest.model_json_schema()
    manifest_schema["$schema"] = "https://json-schema.org/draft/2020-12/schema"
    manifest_schema["$id"] = "https://booksource-studio.local/schemas/community_manifest.v1.schema.json"

    index_schema = CommunityIndex.model_json_schema()
    index_schema["$schema"] = "https://json-schema.org/draft/2020-12/schema"
    index_schema["$id"] = "https://booksource-studio.local/schemas/community_index.v1.schema.json"
    return manifest_schema, index_schema


def build_deterministic_submission_zip(
    entry_id: str,
    revision: int,
    manifest_json: str,
    source_json: str,
) -> bytes:
    """Build a deterministic ZIP archive containing strictly manifest.json and source.json."""
    buf = io.BytesIO()
    fixed_dt = (2026, 1, 1, 0, 0, 0)
    prefix = f"community/submissions/{entry_id}/r{revision}"
    with zipfile.ZipFile(buf, mode="w", compression=zipfile.ZIP_DEFLATED) as zf:
        for name, content in (
            (f"{prefix}/manifest.json", manifest_json),
            (f"{prefix}/source.json", source_json),
        ):
            info = zipfile.ZipInfo(filename=name, date_time=fixed_dt)
            info.compress_type = zipfile.ZIP_DEFLATED
            info.external_attr = 0o644 << 16
            zf.writestr(info, content.encode("utf-8"))
    return buf.getvalue()
