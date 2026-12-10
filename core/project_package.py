"""Shared ProjectPackageV1 format, sample validation, replay scope and preview tokens."""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import time
from datetime import datetime
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from core.rule_engines import SampleFormat
from core.runner import PageSample, StageName, extract_toc_stop_urls, normalize_observed_redirects, test_stage
from core.source_spec import validate_source


class ProjectPackageError(Exception):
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


class PackageSampleEntry(BaseModel):
    model_config = ConfigDict(extra="forbid")

    sourceSnapshotId: str
    stage: StageName
    pageUrl: str
    requestedUrl: str | None = None
    requestMethod: Literal["GET", "POST"] | None = None
    requestBodySha256: str | None = Field(default=None, pattern=r"^[a-fA-F0-9]{64}$")
    observedRedirects: list[dict[str, Any]] | None = None
    inputKind: str
    encoding: str
    sampleFormat: SampleFormat | None = None
    sha256: str
    byteSize: int
    capturedAt: str
    htmlBase64: str


class PackageRuleVersionEntry(BaseModel):
    model_config = ConfigDict(extra="forbid")

    sourceRuleSetId: str
    version: int
    schemaVersion: int
    spec: dict[str, Any]
    specSha256: str
    parentSourceRuleSetId: str | None = None
    origin: str
    stageSnapshotRefs: dict[str, str] = Field(default_factory=dict)
    contentPageSnapshotRefs: list[str] = Field(default_factory=list)
    omittedStageBindings: list[StageName] = Field(default_factory=list)
    omittedContentPageCount: int = 0
    replayScope: Literal[
        "FULL_CHAPTER_REPLAYABLE",
        "SINGLE_PAGE_REPLAYABLE",
        "PARTIAL_SAMPLES_ONLY",
        "NO_SAMPLES",
    ] = "NO_SAMPLES"
    restoredFromSourceRuleSetId: str | None = None
    changeSummary: str | None = None
    createdAt: str


class PackageCommunityOrigin(BaseModel):
    model_config = ConfigDict(extra="forbid")

    communityEntryId: str
    communityRevision: int
    communitySpecSha256: str
    communityName: str
    communityContributor: str
    communityLicense: str
    importedSpec: dict[str, Any]
    importedAt: str


class ProjectPackageV1(BaseModel):
    model_config = ConfigDict(extra="forbid")

    packageVersion: Literal[1] = 1
    exportedAt: str
    sourceProjectId: str
    projectName: str
    kind: Literal["novel"] = "novel"
    baseUrl: str
    fetchStrategy: Literal["http", "dynamic"] = "http"
    currentVersionNumber: int | None = None
    draftSpec: dict[str, Any] | None = None
    versions: list[PackageRuleVersionEntry] = Field(default_factory=list)
    communityOrigin: PackageCommunityOrigin | None = None
    samplesIncluded: bool = False
    samples: list[PackageSampleEntry] = Field(default_factory=list)
    excludedLocalOnlyCategories: list[str] = Field(default_factory=list)
    exportDiagnostics: list[str] = Field(default_factory=list)




def decode_snapshot_bytes(raw: bytes, encoding: str | None = "utf-8") -> str:
    """Decode snapshot bytes defensively, mapping GBK labels to WHATWG gb18030 superset."""
    enc = (encoding or "utf-8").strip().lower()
    if enc in ("", "utf-8", "utf8"):
        return raw.decode("utf-8")
    if enc in ("gbk", "gb2312", "gb18030", "cp936"):
        return raw.decode("gb18030", errors="replace")
    return raw.decode(enc, errors="replace")


def build_page_sample_from_bytes(
    *,
    raw: bytes,
    page_url: str,
    stage: StageName,
    input_kind: str,
    encoding: str | None = "utf-8",
    sample_format: Literal["html", "json"] | None = None,
    requested_url: str | None = None,
    expected_sha256: str | None = None,
    expected_byte_size: int | None = None,
    captured_at: datetime | None = None,
    request_method: Literal["GET", "POST"] | None = None,
    request_body_sha256: str | None = None,
    observed_redirects: list[dict[str, Any]] | None = None,
) -> PageSample:
    """Build PageSample from verified raw bytes while preserving UTF-8 digest invariants."""
    enc = (encoding or "utf-8").strip().lower()
    html = decode_snapshot_bytes(raw, enc)
    is_utf8 = enc in ("", "utf-8", "utf8")
    norm_input_kind = input_kind if input_kind in ("fixture", "memory", "http", "playwright") else "memory"
    kwargs: dict[str, Any] = {
        "pageUrl": page_url,
        "requestedUrl": requested_url,
        "stage": stage,
        "inputKind": norm_input_kind,
        "html": html,
    }
    if sample_format in ("html", "json"):
        kwargs["sampleFormat"] = sample_format
    if is_utf8:
        if expected_sha256 is not None:
            kwargs["sha256"] = expected_sha256
        if expected_byte_size is not None:
            kwargs["byteSize"] = expected_byte_size
    if captured_at is not None:
        kwargs["capturedAt"] = captured_at
    if request_method is not None:
        kwargs["requestMethod"] = request_method
    if request_body_sha256 is not None:
        kwargs["requestBodySha256"] = request_body_sha256.strip().lower()
    if observed_redirects is not None:
        kwargs["observedRedirects"] = normalize_observed_redirects(observed_redirects)
    return PageSample(**kwargs)

PackageReplayScope = Literal[
    "FULL_CHAPTER_REPLAYABLE",
    "SINGLE_PAGE_REPLAYABLE",
    "PARTIAL_SAMPLES_ONLY",
    "NO_SAMPLES",
]

_STAGE_ORDER: tuple[StageName, ...] = ("search", "detail", "toc", "content")


def resolve_version_export_bindings(
    *,
    version: int,
    spec_dict: dict[str, Any],
    raw_stage_refs: dict[str, str],
    raw_cp_refs: list[str],
    include_samples: bool,
    included_sample_ids: set[str],
    exported_samples_by_id: dict[str, PageSample] | None = None,
    required_stages: tuple[StageName, ...] = _STAGE_ORDER,
) -> tuple[
    dict[str, str],
    list[str],
    list[StageName],
    int,
    PackageReplayScope,
    list[str],
]:
    """Filter version sample bindings to exported snapshots and verify actual chapter replayability."""
    all_bound_stages: list[StageName] = [st for st in _STAGE_ORDER if st in raw_stage_refs]
    has_pagination = bool((spec_dict.get("content") or {}).get("pagination") is not None)

    if not include_samples:
        replay_scope: PackageReplayScope = "NO_SAMPLES"
        diags: list[str] = []
        if all_bound_stages or raw_cp_refs:
            diags.append(
                f"版本 v{version} 未导出样本（samplesIncluded=false），省略 {len(all_bound_stages)} 个阶段绑定与 {len(raw_cp_refs)} 个续页绑定，replayScope=NO_SAMPLES。"
            )
        return {}, [], all_bound_stages, len(raw_cp_refs), replay_scope, diags

    stage_refs = {st: sid for st, sid in raw_stage_refs.items() if sid in included_sample_ids}
    omitted_stages: list[StageName] = [st for st in _STAGE_ORDER if st in raw_stage_refs and st not in stage_refs]
    cp_refs = [sid for sid in raw_cp_refs if sid in included_sample_ids]
    omitted_cp = len(raw_cp_refs) - len(cp_refs)

    required_samples_present = all(st in stage_refs for st in required_stages)
    diags: list[str] = []

    if not stage_refs and not cp_refs:
        replay_scope = "NO_SAMPLES"
    elif required_samples_present and omitted_cp == 0:
        if has_pagination:
            if (
                exported_samples_by_id is not None
                and stage_refs.get("content") in exported_samples_by_id
                and stage_refs.get("toc") in exported_samples_by_id
                and all(cid in exported_samples_by_id for cid in cp_refs)
            ):
                val = validate_source(spec_dict)
                if val.valid and val.spec is not None:
                    content_p1 = exported_samples_by_id[stage_refs["content"]]
                    toc_sample = exported_samples_by_id[stage_refs["toc"]]
                    cont_samples = [exported_samples_by_id[cid] for cid in cp_refs]
                    stop_urls = extract_toc_stop_urls(val.spec, toc_sample, current_content_url=content_p1.pageUrl)
                    replayed = test_stage(
                        val.spec,
                        "content",
                        content_p1,
                        continuation_samples=cont_samples,
                        stop_urls=stop_urls,
                    )
                    pg_rep = replayed.pagination
                    if replayed.ok and pg_rep is not None and pg_rep.verificationScope == "FULL_CHAPTER_VERIFIED":
                        replay_scope = "FULL_CHAPTER_REPLAYABLE"
                    else:
                        replay_scope = "PARTIAL_SAMPLES_ONLY"
                        rep_scope = pg_rep.verificationScope if pg_rep is not None else "FIRST_PAGE_SAMPLE"
                        rep_stop = pg_rep.stopReason if pg_rep is not None else "FIRST_PAGE_NO_NEXT_LINK"
                        missing_detail = (
                            f"（缺失续页={pg_rep.missingNextUrl}）"
                            if pg_rep is not None and pg_rep.missingNextUrl
                            else ""
                        )
                        diags.append(
                            f"版本 v{version} 虽包含全部 {len(cp_refs)} 个已绑定续页，但实测整章回放未达到完整终章"
                            f"（verificationScope={rep_scope}, stopReason={rep_stop}{missing_detail}），replayScope={replay_scope}。"
                        )
                else:
                    replay_scope = "PARTIAL_SAMPLES_ONLY"
                    diags.append(f"版本 v{version} 规则校验未通过，无法证明整章可重放（replayScope={replay_scope}）。")
            elif len(cp_refs) > 0:
                replay_scope = "PARTIAL_SAMPLES_ONLY"
                diags.append(
                    f"版本 v{version} 缺少整章正文回放证明（仅核对绑定存在，replayScope={replay_scope}）。"
                )
            else:
                replay_scope = "SINGLE_PAGE_REPLAYABLE"
                diags.append(f"版本 v{version} 配置了正文分页但未绑定续页样本，当前可重放范围={replay_scope}。")
        else:
            replay_scope = "SINGLE_PAGE_REPLAYABLE"
    else:
        replay_scope = "PARTIAL_SAMPLES_ONLY"

    if omitted_stages or omitted_cp > 0:
        parts: list[str] = []
        if omitted_stages:
            parts.append(f"省略阶段绑定 {', '.join(omitted_stages)}")
        if omitted_cp > 0:
            parts.append(f"省略 {omitted_cp} 个正文续页绑定（保留 {len(cp_refs)}/{len(raw_cp_refs)}）")
        diags.append(f"版本 v{version} 部分导出：{'；'.join(parts)}，当前可重放范围={replay_scope}。")

    return stage_refs, cp_refs, omitted_stages, omitted_cp, replay_scope, diags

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
                raise ProjectPackageError(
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
        raise ProjectPackageError(
            422,
            "INVALID_PROJECT_PACKAGE",
            f"Project package validation failed: {exc.errors()[0].get('msg', 'invalid schema')}",
            field_path="package",
        ) from exc

    if not pkg.samplesIncluded and pkg.samples:
        raise ProjectPackageError(
            422,
            "UNEXPECTED_PACKAGE_SAMPLES",
            "Package declares samplesIncluded=false but contains sample payloads.",
            field_path="package.samples",
        )
    if pkg.samplesIncluded and not pkg.samples:
        raise ProjectPackageError(
            422,
            "EMPTY_PACKAGE_SAMPLES",
            "Package declares samplesIncluded=true but contains no sample payloads.",
            field_path="package.samples",
        )

    for idx, sample in enumerate(pkg.samples):
        try:
            raw = base64.b64decode(sample.htmlBase64.encode("ascii"), validate=True)
        except Exception as exc:
            raise ProjectPackageError(
                422,
                "INVALID_SAMPLE_BASE64",
                f"Sample[{idx}] contains malformed base64 HTML payload.",
                field_path=f"package.samples[{idx}].htmlBase64",
            ) from exc
        if len(raw) > max_snapshot_bytes:
            raise ProjectPackageError(
                413,
                "STORAGE_PAYLOAD_TOO_LARGE",
                f"Sample[{idx}] byteSize {len(raw)} exceeds limit {max_snapshot_bytes}.",
                field_path=f"package.samples[{idx}].byteSize",
            )
        if len(raw) != sample.byteSize:
            raise ProjectPackageError(
                422,
                "OBJECT_SIZE_MISMATCH",
                f"Sample[{idx}] declared byteSize {sample.byteSize} does not match decoded {len(raw)}.",
                field_path=f"package.samples[{idx}].byteSize",
            )
        actual_sha = hashlib.sha256(raw).hexdigest()
        if actual_sha != sample.sha256.strip().lower():
            raise ProjectPackageError(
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
        raise ProjectPackageError(409, "INVALID_PREVIEW_TOKEN", "Malformed import preview token.", field_path="previewToken")
    body_b64, sig = parts
    expected_sig = hmac.new(
        signing_secret.encode("utf-8"), body_b64.encode("ascii"), hashlib.sha256
    ).hexdigest()
    if not hmac.compare_digest(sig, expected_sig):
        raise ProjectPackageError(409, "INVALID_PREVIEW_TOKEN", "Import preview token signature mismatch.", field_path="previewToken")
    try:
        claims = json.loads(base64.urlsafe_b64decode(body_b64.encode("ascii")).decode("utf-8"))
    except Exception as exc:
        raise ProjectPackageError(409, "INVALID_PREVIEW_TOKEN", "Unreadable import preview token.", field_path="previewToken") from exc
    if int(claims.get("exp", 0)) < int(time.time()):
        raise ProjectPackageError(409, "PREVIEW_TOKEN_EXPIRED", "Import preview token has expired; preview again.", field_path="previewToken")
    if claims.get("o") != expected_owner_id:
        raise ProjectPackageError(
            403,
            "PREVIEW_OWNER_MISMATCH",
            "Import preview token belongs to a different owner account.",
            field_path="previewToken",
        )
    if claims.get("k") != expected_import_kind or claims.get("d") != expected_scope_digest:
        raise ProjectPackageError(
            409,
            "PREVIEW_MISMATCH",
            "Import parameters or package payload changed after preview; run import preview again before confirming.",
            field_path="previewToken",
        )
