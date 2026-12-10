"""Pydantic v2 request and response schemas for BookSource Studio Cloud API."""

from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field

from adapters.base import AdapterCapabilities, AdapterCheckResult
from core.project_package import (
    PackageCommunityOrigin as PackageCommunityOrigin,
    PackageReplayScope,
    PackageRuleVersionEntry as PackageRuleVersionEntry,
    PackageSampleEntry as PackageSampleEntry,
    ProjectPackageV1 as ProjectPackageV1,
)
from core.rule_engines import SampleFormat
from core.runner import ChainAssertions, ContentPaginationReport, ContentVerificationScope, StageName
from core.source_spec import Diagnostic

CloudJobStatus = Literal["QUEUED", "RUNNING", "SUCCEEDED", "FAILED", "CANCELLED"]


class AuthRegisterRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    username: str = Field(min_length=2, max_length=64)
    password: str = Field(min_length=8, max_length=256)
    displayName: str | None = Field(default=None, max_length=120)


class AuthLoginRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    username: str = Field(min_length=2, max_length=64)
    password: str = Field(min_length=1, max_length=256)


class UserProfileResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")

    userId: str
    username: str
    displayName: str


class AuthSessionResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")

    token: str
    user: UserProfileResponse
    expiresAt: str


class CloudCapabilitiesResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")

    apiVersion: Literal["1"] = "1"
    mode: Literal["cloud"] = "cloud"
    features: list[str]
    adapters: list[AdapterCapabilities]


class CreateCloudProjectRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str = Field(min_length=1, max_length=120)
    baseUrl: str = Field(min_length=1, max_length=512)
    fetchStrategy: Literal["http", "dynamic"] = "http"
    initialSpec: dict[str, Any] | None = None


class UpdateCloudProjectRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    expectedRevision: int = Field(ge=1)
    name: str | None = Field(default=None, min_length=1, max_length=120)
    baseUrl: str | None = Field(default=None, min_length=1, max_length=512)
    fetchStrategy: Literal["http", "dynamic"] | None = None
    draftSpec: dict[str, Any] | None = None


class CreateCloudSnapshotRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    stage: StageName
    pageUrl: str = Field(min_length=1, max_length=1024)
    requestedUrl: str | None = Field(default=None, max_length=1024)
    html: str = Field(min_length=1)
    sha256: str | None = None
    byteSize: int | None = Field(default=None, ge=1)
    encoding: str = "utf-8"
    sampleFormat: SampleFormat | None = None
    inputKind: Literal["fixture", "memory", "http", "playwright"] = "fixture"
    requestMethod: Literal["GET", "POST"] | None = None
    requestBodySha256: str | None = Field(default=None, pattern=r"^[a-fA-F0-9]{64}$")
    observedRedirects: list[dict[str, Any]] | None = None


class CloudSnapshotSummary(BaseModel):
    model_config = ConfigDict(extra="forbid")

    snapshotId: str
    ownerId: str
    projectId: str
    websiteId: str
    stage: StageName
    status: str
    storageKey: str
    sha256: str
    byteSize: int
    encoding: str
    sampleFormat: SampleFormat | None = None
    pageUrl: str
    requestedUrl: str | None = None
    requestMethod: Literal["GET", "POST"] | None = None
    requestBodySha256: str | None = None
    observedRedirects: list[dict[str, Any]] | None = None
    inputKind: str
    capturedAt: str


class CloudSnapshotContentResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")

    snapshot: CloudSnapshotSummary
    html: str


class CreateCloudVersionRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    spec: dict[str, Any]
    stageSnapshotIds: dict[StageName, str]
    origin: Literal["manual", "heuristic", "ai_repair", "rollback", "sqlite_import", "package_import"] = "manual"
    changeSummary: str | None = None


class CloudProvenanceDto(BaseModel):
    model_config = ConfigDict(extra="forbid")

    sourceRepairId: str | None = None
    restoredFromVersionId: str | None = None
    restoredFromVersion: int | None = None
    changeSummary: str | None = None
    createdAt: str


class CloudRuleVersionSummary(BaseModel):
    model_config = ConfigDict(extra="forbid")

    ruleSetId: str
    ownerId: str
    sourceId: str
    version: int
    schemaVersion: int
    specSha256: str
    parentVersionId: str | None = None
    origin: str
    spec: dict[str, Any]
    sampleRefs: dict[str, CloudSnapshotSummary] = Field(default_factory=dict)
    contentPageRefs: list[CloudSnapshotSummary] = Field(default_factory=list)
    provenance: CloudProvenanceDto | None = None
    createdAt: str


class CloudStageResultDto(BaseModel):
    model_config = ConfigDict(extra="forbid")

    stage: StageName
    ok: bool
    matchCount: int
    missingFields: list[str]
    extracted: dict[str, Any] | list[dict[str, Any]] | None = None
    diagnostics: list[Diagnostic]
    sampleSummary: dict[str, Any]
    pagination: ContentPaginationReport | None = None
    durationMs: int


class CloudTestRunResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")

    testRunId: str
    ownerId: str
    projectId: str
    sourceId: str
    ruleSetId: str | None = None
    jobId: str | None = None
    keyword: str
    renderedSearchUrl: str
    specSha256: str
    samplesFingerprint: str
    contentPageRefs: list[CloudSnapshotSummary] = Field(default_factory=list)
    contentVerificationScope: ContentVerificationScope | None = None
    assertions: dict[str, Any] | None = None
    ok: bool
    diagnostics: list[Diagnostic]
    stages: dict[StageName, CloudStageResultDto]
    durationMs: int
    createdAt: str


class CloudExportRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    ruleSetId: str = Field(min_length=1)
    adapterId: str = "legado-3"
    targetVersion: str = "3.26101819"


class CloudExportResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")

    exportId: str
    ownerId: str
    projectId: str
    sourceId: str
    ruleSetId: str | None = None
    adapterId: str
    adapterVersion: str
    targetVersion: str
    filename: str
    storageKey: str
    sha256: str
    byteSize: int
    content: str
    warnings: list[Diagnostic] = Field(default_factory=list)
    createdAt: str


class CloudProjectSummary(BaseModel):
    model_config = ConfigDict(extra="forbid")

    projectId: str
    ownerId: str
    name: str
    kind: str
    revision: int
    websiteId: str
    sourceId: str
    baseUrl: str
    fetchStrategy: str
    currentVersionId: str | None = None
    currentVersionNumber: int | None = None
    latestTestOk: bool | None = None
    communityOrigin: dict[str, Any] | None = None
    createdAt: str
    updatedAt: str


class CloudProjectDetailResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")

    project: CloudProjectSummary
    draftSpec: dict[str, Any]
    draftValidation: dict[str, Any]
    stageSnapshots: dict[str, CloudSnapshotSummary] = Field(default_factory=dict)
    versions: list[CloudRuleVersionSummary] = Field(default_factory=list)
    latestTestRun: CloudTestRunResponse | None = None
    testRuns: list[CloudTestRunResponse] = Field(default_factory=list)
    exports: list[CloudExportResponse] = Field(default_factory=list)


class StartChainTestJobRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    sourceId: str = Field(min_length=1)
    ruleSetId: str = Field(min_length=1)
    keyword: str = Field(min_length=1, max_length=120)
    assertions: ChainAssertions | None = None
    idempotencyKey: str | None = Field(default=None, min_length=1, max_length=128)


class CloudJobEventDto(BaseModel):
    model_config = ConfigDict(extra="forbid")

    jobId: str
    seq: int
    eventType: str
    status: CloudJobStatus
    progress: int
    message: str
    data: dict[str, Any] = Field(default_factory=dict)
    createdAt: str


class CloudJobResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")

    jobId: str
    ownerId: str
    projectId: str
    operation: str
    status: CloudJobStatus
    idempotencyKey: str | None = None
    deduplicated: bool = False
    stage: str | None = None
    progress: int
    message: str
    result: dict[str, Any] | None = None
    errorCode: str | None = None
    errorMessage: str | None = None
    cancelRequested: bool = False
    workerId: str | None = None
    attemptCount: int = 0
    maxAttempts: int = 3
    leaseExpiresAt: str | None = None
    lastSeq: int = 0
    events: list[CloudJobEventDto] = Field(default_factory=list)
    createdAt: str
    startedAt: str | None = None
    finishedAt: str | None = None
    updatedAt: str


class ProjectPackageExportRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    includeSamples: bool = False
    snapshotIds: list[str] | None = None


class ImportUploadResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")

    uploadId: str
    ownerId: str
    storageKey: str
    sha256: str
    byteSize: int
    createdAt: str


class ProjectPackageUploadRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    package: dict[str, Any]


class ProjectPackageImportPreviewRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    package: dict[str, Any] | None = None
    uploadId: str | None = Field(default=None, min_length=1, max_length=64)
    importKey: str | None = Field(default=None, min_length=1, max_length=128)


class ProjectPackageImportConfirmRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    package: dict[str, Any] | None = None
    uploadId: str | None = Field(default=None, min_length=1, max_length=64)
    previewToken: str = Field(min_length=1)
    importKey: str | None = Field(default=None, min_length=1, max_length=128)


class ImportScopeSummary(BaseModel):
    model_config = ConfigDict(extra="forbid")

    importKind: Literal["package"]
    sourceKind: Literal["inline", "upload"]
    uploadId: str | None = None
    sourceProjectId: str
    projectName: str
    baseUrl: str
    sourceSchemaRevision: str | None = None
    payloadSha256: str
    importFingerprint: str
    ruleVersionCount: int
    versionNumbers: list[int]
    parentLinksCount: int
    provenanceCount: int
    communityOriginPresent: bool
    samplesIncluded: bool
    sampleRefsCount: int
    sampleFilesCount: int
    excludedLocalOnlyCategories: list[str]
    targetIdRewritten: bool = True


class ImportPreviewResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")

    previewToken: str
    alreadyImported: bool
    existingProjectId: str | None = None
    scope: ImportScopeSummary
    versionReplayScopes: dict[int, PackageReplayScope] = Field(default_factory=dict)
    diagnostics: list[str] = Field(default_factory=list)


class ImportConfirmResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")

    project: CloudProjectDetailResponse
    importedVersionCount: int
    importedSnapshotCount: int
    rewrittenIds: dict[str, Any]
    importFingerprint: str


class PackageSyncPreviewRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    uploadId: str = Field(min_length=1, max_length=64)


class PackageSyncConfirmRequest(PackageSyncPreviewRequest):
    previewToken: str = Field(min_length=1, max_length=2048)
    targetStateSha256: str = Field(pattern=r"^[0-9a-f]{64}$")


class PackageSyncSampleChange(BaseModel):
    version: int
    stages: list[str]
    continuationPages: bool


class PackageSyncChanges(BaseModel):
    projectFields: list[str] = Field(default_factory=list)
    draftFields: list[str] = Field(default_factory=list)
    addedVersions: list[int] = Field(default_factory=list)
    missingVersions: list[int] = Field(default_factory=list)
    changedVersions: list[int] = Field(default_factory=list)
    sampleChanges: list[PackageSyncSampleChange] = Field(default_factory=list)


class PackageSyncConflict(BaseModel):
    code: Literal["VERSION_CONTENT_CONFLICT", "VERSION_SAMPLE_CONFLICT", "MISSING_EXISTING_VERSION", "NON_APPEND_VERSION"]
    versions: list[int]


class PackageSyncPreviewResponse(BaseModel):
    status: Literal["UNCHANGED", "PACKAGE_CHANGED", "CLOUD_CHANGED", "BOTH_CHANGED", "NO_BASELINE"]
    baselineStatus: Literal["MATCHED", "MISSING", "DIFFERENT_SOURCE"]
    baselineAt: str | None = None
    targetRevision: int
    packageChanges: PackageSyncChanges
    cloudChanges: PackageSyncChanges | None = None
    conflicts: list[PackageSyncConflict]
    previewToken: str | None = None
    targetStateSha256: str


class PackageSyncConfirmResponse(BaseModel):
    projectId: str
    revision: int
    appendedVersionCount: int
    addedSnapshotCount: int
    alreadyApplied: bool
