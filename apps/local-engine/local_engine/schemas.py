"""Pydantic v2 request and response contracts for BookSource Studio P1 Novel MVP."""

from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

from adapters.base import AdapterCapabilities, AdapterCheckResult
from core.inspector import DomTreeNode, FieldHitPreview
from core.repair import RepairPatchOp, ReviewFinding
from core.rule_engines import SampleFormat
from core.runner import (
    MAX_TOC_MAX_PAGES,
    ChainAssertions,
    ChainMode,
    ContentPaginationReport,
    ContentVerificationScope,
    ExploreListResult,
    StageName,
    StageVerificationStatus,
    TocPaginationReport,
    TocVerificationScope,
)
from core.source_spec import Diagnostic

from .ai.contracts import ProviderKind, ProviderKindInfo
from .ai.credentials import CredentialStoreMode, CredentialStoreStatus

AiTaskName = Literal["rule_candidate", "rule_review", "rule_repair"]
VerificationStatus = Literal["UNTESTED", "PASSED", "PARTIAL_PASSED", "FAILED", "STALE"]
CaptureMode = Literal["manual", "http", "playwright"]


class StageSnapshotSummary(BaseModel):
    model_config = ConfigDict(extra="forbid")

    snapshotId: str
    stage: StageName
    pageUrl: str
    requestedUrl: str | None = None
    inputKind: str
    sha256: str
    byteSize: int
    encoding: str
    sampleFormat: SampleFormat | None = None
    requestMethod: Literal["GET", "POST"] | None = None
    requestBodySha256: str | None = None
    observedRedirects: list[dict[str, Any]] | None = None
    capturedAt: str


class SnapshotContentResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")

    snapshot: StageSnapshotSummary
    html: str


class CreateProjectRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str = Field(min_length=1, max_length=120)
    baseUrl: str | None = Field(default=None, min_length=8, max_length=256)
    bookUrl: str | None = Field(default=None, min_length=8, max_length=1024)
    fetchStrategy: Literal["http", "playwright"] = "http"
    initialSpec: dict[str, Any] | None = None

    @model_validator(mode="after")
    def _validate_entry_url(self) -> CreateProjectRequest:
        if not (self.baseUrl and self.baseUrl.strip()) and not (self.bookUrl and self.bookUrl.strip()):
            raise ValueError("Provide either 'baseUrl' or 'bookUrl'.")
        return self


class UpdateProjectRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    expectedRevision: int = Field(ge=1)
    name: str | None = Field(default=None, min_length=1, max_length=120)
    baseUrl: str | None = Field(default=None, min_length=8, max_length=256)
    fetchStrategy: Literal["http", "playwright"] | None = None
    draftSpec: dict[str, Any] | None = None


class CommunityOriginSummary(BaseModel):
    model_config = ConfigDict(extra="forbid")

    entryId: str
    revision: int
    specSha256: str
    name: str
    contributor: str
    license: str
    importedAt: str


class ProjectSummary(BaseModel):
    model_config = ConfigDict(extra="forbid")

    projectId: str
    websiteId: str
    sourceId: str
    name: str
    kind: Literal["novel"] = "novel"
    baseUrl: str
    entryBookUrl: str | None = None
    fetchStrategy: str
    revision: int
    currentVersionId: str | None = None
    currentVersionNumber: int | None = None
    verificationStatus: VerificationStatus
    communityOrigin: CommunityOriginSummary | None = None
    createdAt: str
    updatedAt: str


class RuleVersionSummary(BaseModel):
    model_config = ConfigDict(extra="forbid")

    versionId: str
    sourceId: str
    version: int
    schemaVersion: int
    spec: dict[str, Any]
    parentVersionId: str | None = None
    origin: str
    immutable: bool = True
    sampleRefs: dict[str, StageSnapshotSummary] = Field(default_factory=dict)
    contentPageRefs: list[StageSnapshotSummary] = Field(default_factory=list)
    tocPageRefs: list[StageSnapshotSummary] = Field(default_factory=list)
    changeSummary: str | None = None
    sourceRepairId: str | None = None
    restoredFromVersionId: str | None = None
    restoredFromVersion: int | None = None
    createdAt: str


class StageTestResultDto(BaseModel):
    model_config = ConfigDict(extra="forbid")

    stage: StageName
    ok: bool
    matchCount: int
    missingFields: list[str]
    extracted: dict[str, Any] | list[dict[str, Any]] | None = None
    diagnostics: list[Diagnostic]
    sampleSummary: dict[str, Any]
    snapshotId: str | None = None
    pagination: ContentPaginationReport | None = None
    tocPagination: TocPaginationReport | None = None
    durationMs: int


class TestCaseRunSnapshot(BaseModel):
    model_config = ConfigDict(extra="forbid")

    caseId: str
    name: str


class TestRunResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")

    runId: str
    projectId: str
    sourceId: str
    testCase: TestCaseRunSnapshot | None = None
    ruleSetId: str | None = None
    targetKind: Literal["draft", "version"] = "draft"
    targetVersionNumber: int | None = None
    chainMode: ChainMode = "full_chain"
    entryBookUrl: str | None = None
    verifiedStages: list[StageName] = Field(default_factory=list)
    unverifiedStages: list[StageName] = Field(default_factory=list)
    stageStatuses: dict[str, StageVerificationStatus] = Field(default_factory=dict)
    keyword: str
    renderedSearchUrl: str
    renderedSearchRequest: dict[str, Any] | None = None
    ok: bool
    isStale: bool
    staleReasons: list[str] = Field(default_factory=list)
    specSha256: str
    samplesFingerprint: str
    stageSnapshotIds: dict[str, str] = Field(default_factory=dict)
    sampleRefs: dict[str, StageSnapshotSummary] = Field(default_factory=dict)
    contentPageRefs: list[StageSnapshotSummary] = Field(default_factory=list)
    tocPageRefs: list[StageSnapshotSummary] = Field(default_factory=list)
    contentVerificationScope: ContentVerificationScope | None = None
    tocVerificationScope: TocVerificationScope | None = None
    assertions: ChainAssertions | None = None
    diagnostics: list[Diagnostic] = Field(default_factory=list)
    stages: dict[str, StageTestResultDto] = Field(default_factory=dict)
    durationMs: int
    createdAt: str


class ExportRecordResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")

    exportId: str
    projectId: str
    sourceId: str
    ruleSetId: str | None = None
    adapterId: str
    adapterVersion: str
    targetVersion: str
    filename: str
    mimeType: str = "application/json"
    sha256: str
    content: str
    warnings: list[Diagnostic] = Field(default_factory=list)
    createdAt: str


class SpecDiffEntry(BaseModel):
    model_config = ConfigDict(extra="forbid")

    fieldPath: str
    before: Any = None
    after: Any = None
    changeType: Literal["added", "modified", "removed"]


class CandidateStagePreview(BaseModel):
    model_config = ConfigDict(extra="forbid")

    stage: StageName
    ok: bool = False
    matchCount: int = 0
    firstHit: Any = None
    missingFields: list[str] = Field(default_factory=list)
    diagnostics: list[Diagnostic] = Field(default_factory=list)
    noiseSignals: list[str] = Field(default_factory=list)
    needsManualReview: bool = False
    manualReviewReason: str | None = None
    selectedSelector: str | None = None


class RuleCandidateResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")

    candidateId: str
    projectId: str
    sourceId: str
    origin: Literal["heuristic", "ai"]
    providerId: str | None = None
    model: str | None = None
    stage: str
    status: Literal["REVIEW_REQUIRED", "APPLIED", "DISCARDED"]
    baseRevision: int
    candidateSpec: dict[str, Any]
    diff: list[SpecDiffEntry] = Field(default_factory=list)
    rationale: str = ""
    uncertainties: list[str] = Field(default_factory=list)
    diagnostics: list[Diagnostic] = Field(default_factory=list)
    schemaValid: bool
    stagePreviews: dict[str, CandidateStagePreview] = Field(default_factory=dict)
    sentPreview: dict[str, Any] | None = None
    createdAt: str
    appliedAt: str | None = None


class ProjectDetailResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")

    project: ProjectSummary
    draftSpec: dict[str, Any]
    draftValidation: dict[str, Any]
    stageSnapshots: dict[str, StageSnapshotSummary] = Field(default_factory=dict)
    contentContinuationSnapshots: list[StageSnapshotSummary] = Field(default_factory=list)
    tocContinuationSnapshots: list[StageSnapshotSummary] = Field(default_factory=list)
    versions: list[RuleVersionSummary] = Field(default_factory=list)
    latestTestRun: TestRunResponse | None = None
    testRuns: list[TestRunResponse] = Field(default_factory=list)
    candidates: list[RuleCandidateResponse] = Field(default_factory=list)
    exports: list[ExportRecordResponse] = Field(default_factory=list)
    repairs: list[RepairRunResponse] = Field(default_factory=list)
    modelUsage: ModelUsageSummaryDto | None = None


class CaptureSnapshotRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    stage: StageName
    mode: CaptureMode
    pageUrl: str = Field(min_length=1, max_length=1024)
    requestedUrl: str | None = Field(default=None, max_length=1024)
    html: str | None = None
    sha256: str | None = None
    byteSize: int | None = None
    waitSelector: str | None = None
    expectedRevision: int | None = Field(default=None, ge=1)
    contentPageRole: Literal["primary", "continuation"] = "primary"
    tocPageRole: Literal["primary", "continuation"] = "primary"
    responseEncoding: Literal["utf-8", "gbk"] | None = None
    sampleFormat: SampleFormat | None = None


class CaptureSearchRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    keyword: str = Field(min_length=1, max_length=120)
    mode: Literal["http", "playwright"] = "http"
    waitSelector: str | None = None
    expectedRevision: int | None = Field(default=None, ge=1)
    spec: dict[str, Any] | None = None


class CaptureSnapshotResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")

    projectRevision: int
    snapshot: StageSnapshotSummary
    verificationStatus: VerificationStatus
    decodedCharset: str | None = None
    searchRequest: dict[str, Any] | None = None


class AutoCaptureContentPagesRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    mode: Literal["http", "playwright"] = "http"
    waitSelector: str | None = None
    expectedRevision: int | None = Field(default=None, ge=1)


class AutoCaptureContentPagesResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")

    projectRevision: int
    capturedSnapshots: list[StageSnapshotSummary] = Field(default_factory=list)
    pagination: ContentPaginationReport
    verificationStatus: VerificationStatus


class DeleteContentPageRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    expectedRevision: int = Field(ge=1)


class AutoCaptureTocPagesRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    mode: Literal["http", "playwright"] = "http"
    waitSelector: str | None = None
    expectedRevision: int | None = Field(default=None, ge=1)
    maxPages: int = Field(default=10, ge=2, le=MAX_TOC_MAX_PAGES)


class AutoCaptureTocPagesResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")

    projectRevision: int
    capturedSnapshots: list[StageSnapshotSummary] = Field(default_factory=list)
    tocPagination: TocPaginationReport
    verificationStatus: VerificationStatus


class DeleteTocPageRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    expectedRevision: int = Field(ge=1)


class AnalyzeWebsiteRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    stage: Literal["all", "search", "detail", "toc", "content"] = "all"


class ChainTestInputs(BaseModel):
    model_config = ConfigDict(extra="forbid")

    chainMode: ChainMode = "full_chain"
    keyword: str | None = Field(default=None, min_length=1, max_length=120)
    bookUrl: str | None = Field(default=None, min_length=8, max_length=1024)
    assertions: ChainAssertions | None = None


class RunChainTestRequest(ChainTestInputs):
    projectId: str
    ruleSetId: str | None = None


class SaveTestCaseRequest(ChainTestInputs):
    name: str = Field(min_length=1, max_length=120)


class UpdateTestCaseRequest(SaveTestCaseRequest):
    expectedRevision: int = Field(ge=1)


class TestCaseResponse(SaveTestCaseRequest):
    caseId: str
    projectId: str
    revision: int
    createdAt: str
    updatedAt: str


class RunTestCaseRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    ruleSetId: str | None = None
    expectedRevision: int = Field(ge=1)


class InlineStageSampleInput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    pageUrl: str = Field(min_length=1, max_length=1024)
    html: str = Field(min_length=1)
    sampleFormat: SampleFormat | None = None
    requestedUrl: str | None = None
    sha256: str | None = None
    byteSize: int | None = None


class ExploreBookChainSummary(BaseModel):
    model_config = ConfigDict(extra="forbid")

    ok: bool
    chainMode: ChainMode
    entryBookUrl: str | None = None
    verifiedStages: list[StageName] = Field(default_factory=list)
    unverifiedStages: list[StageName] = Field(default_factory=list)
    stageStatuses: dict[str, StageVerificationStatus] = Field(default_factory=dict)
    contentVerificationScope: ContentVerificationScope | None = None
    stages: dict[str, StageTestResultDto] = Field(default_factory=dict)
    diagnostics: list[Diagnostic] = Field(default_factory=list)


class TestExploreRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    spec: dict[str, Any] | None = None
    projectId: str | None = None
    ruleSetId: str | None = None
    exploreSample: InlineStageSampleInput
    detailSample: InlineStageSampleInput | None = None
    tocSample: InlineStageSampleInput | None = None
    contentSample: InlineStageSampleInput | None = None
    continuationSamples: list[InlineStageSampleInput] | None = None
    bookIndex: int = Field(default=0, ge=0, le=50)
    assertions: ChainAssertions | None = None


class TestExploreResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")

    ok: bool
    categoryTitle: str | None = None
    categoryUrl: str
    selectedBookIndex: int = 0
    selectedBookUrl: str | None = None
    searchStatus: Literal["UNVERIFIED"] = "UNVERIFIED"
    unverifiedStages: list[StageName] = Field(default_factory=lambda: ["search"])
    explore: ExploreListResult
    bookChain: ExploreBookChainSummary | None = None
    diagnostics: list[Diagnostic] = Field(default_factory=list)


class CreateRuleVersionRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    expectedRevision: int | None = Field(default=None, ge=1)
    expectedParentVersionId: str | None = None
    spec: dict[str, Any] | None = None
    origin: Literal["manual", "heuristic", "ai", "ai_repair", "rollback"] = "manual"
    changeSummary: str | None = Field(default=None, max_length=500)


class SourceExportRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    versionId: str | None = None
    spec: dict[str, Any] | None = None
    adapterId: str = "legado-3"
    targetVersion: str | None = None


class UpsertProviderRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    providerId: str = Field(min_length=1, max_length=64, pattern=r"^[a-zA-Z0-9_-]+$")
    name: str = Field(min_length=1, max_length=120)
    kind: ProviderKind = "openai_compatible"
    endpoint: str = Field(min_length=8, max_length=512)
    defaultModel: str = Field(min_length=1, max_length=120)
    apiKey: str | None = Field(default=None, max_length=512)
    timeoutSeconds: float = Field(default=15.0, gt=0.1, le=120.0)
    enabled: bool = True


class RotateCredentialRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    apiKey: str = Field(min_length=1, max_length=512)


class SetCredentialStoreModeRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    mode: Literal["windows_credential_manager", "session_memory"]


class ProviderSummaryResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")

    providerId: str
    name: str
    kind: ProviderKind
    endpoint: str
    defaultModel: str
    credentialRef: str
    credentialMode: CredentialStoreMode = "windows_credential_manager"
    credentialStatus: Literal["configured", "missing", "store_unavailable"] = "missing"
    hasCredential: bool
    supportsListModels: bool = True
    timeoutSeconds: float
    enabled: bool
    createdAt: str
    updatedAt: str


class UpsertBindingRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    providerId: str = Field(min_length=1, max_length=64)
    model: str = Field(min_length=1, max_length=120)


class TaskBindingResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")

    task: AiTaskName
    providerId: str
    model: str
    updatedAt: str


class PreviewGeneratePayloadRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    projectId: str
    stage: StageName
    task: AiTaskName = "rule_candidate"
    maxSnippetChars: int = Field(default=6000, ge=200, le=20000)
    failureContext: str | None = Field(default=None, max_length=2000)


class PreviewGeneratePayloadResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")

    configured: bool
    previewToken: str | None = None
    previewDigest: str
    projectId: str
    projectRevision: int
    task: AiTaskName
    providerId: str | None = None
    providerKind: ProviderKind | None = None
    providerEndpoint: str | None = None
    model: str | None = None
    hasCredential: bool = False
    configIssueCode: str | None = None
    stage: StageName
    snapshotId: str
    snapshotSha256: str
    pageUrl: str
    htmlSnippet: str
    currentSpec: dict[str, Any]
    failureContext: str | None = None
    snippetChars: int
    snippetBytes: int
    estimatedPromptTokens: int
    truncated: bool


class GenerateCandidateRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    projectId: str
    stage: StageName
    task: AiTaskName = "rule_candidate"
    maxSnippetChars: int = Field(default=6000, ge=200, le=20000)
    userConfirmedSend: bool
    previewToken: str | None = Field(default=None, max_length=128)
    failureContext: str | None = Field(default=None, max_length=2000)


class GenerateCandidateResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")

    ok: bool
    providerId: str | None = None
    model: str | None = None
    errorCode: str | None = None
    errorMessage: str | None = None
    usage: dict[str, Any] = Field(default_factory=dict)
    candidate: RuleCandidateResponse | None = None


class ApplyCandidateRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    expectedRevision: int = Field(ge=1)


class AdapterCapabilitiesResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")

    adapter: AdapterCapabilities


class SnapshotDomTreeResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")

    snapshot: StageSnapshotSummary
    totalElements: int
    truncated: bool
    root: DomTreeNode | None = None


class StageDebugRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    stage: StageName
    ruleSetId: str | None = None
    spec: dict[str, Any] | None = None
    snapshotId: str | None = None


class StageDebugResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")

    targetKind: Literal["draft", "version"]
    ruleSetId: str | None = None
    targetVersionNumber: int | None = None
    stage: StageName
    snapshot: StageSnapshotSummary
    ok: bool
    matchCount: int
    missingFields: list[str]
    extracted: dict[str, Any] | list[dict[str, Any]] | None = None
    fieldHits: list[FieldHitPreview] = Field(default_factory=list)
    diagnostics: list[Diagnostic] = Field(default_factory=list)
    failureSummary: list[str] = Field(default_factory=list)
    pagination: ContentPaginationReport | None = None
    tocPagination: TocPaginationReport | None = None
    contentPageRefs: list[StageSnapshotSummary] = Field(default_factory=list)
    tocPageRefs: list[StageSnapshotSummary] = Field(default_factory=list)
    durationMs: int = 0


class SampleDiffEntry(BaseModel):
    model_config = ConfigDict(extra="forbid")

    stage: StageName
    changeType: Literal["unchanged", "added", "removed", "modified"]
    left: StageSnapshotSummary | None = None
    right: StageSnapshotSummary | None = None


class VersionCompareResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")

    sourceId: str
    leftLabel: str
    rightLabel: str
    leftVersionId: str | None = None
    rightVersionId: str | None = None
    leftSpecSha256: str
    rightSpecSha256: str
    leftSampleRefs: dict[str, StageSnapshotSummary] = Field(default_factory=dict)
    rightSampleRefs: dict[str, StageSnapshotSummary] = Field(default_factory=dict)
    leftContentPageRefs: list[StageSnapshotSummary] = Field(default_factory=list)
    rightContentPageRefs: list[StageSnapshotSummary] = Field(default_factory=list)
    specDiff: list[SpecDiffEntry] = Field(default_factory=list)
    sampleDiff: list[SampleDiffEntry] = Field(default_factory=list)
    leftLatestRun: TestRunResponse | None = None
    rightLatestRun: TestRunResponse | None = None


class AdapterCheckRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    spec: dict[str, Any] | None = None
    sourceId: str | None = None
    versionId: str | None = None
    targetVersion: str | None = None


JobStatus = Literal["QUEUED", "RUNNING", "SUCCEEDED", "FAILED", "CANCELLED"]


class JobEventDto(BaseModel):
    model_config = ConfigDict(extra="forbid")

    jobId: str
    seq: int
    eventType: str
    status: JobStatus
    progress: int
    message: str
    data: dict[str, Any] = Field(default_factory=dict)
    createdAt: str


class JobResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")

    jobId: str
    projectId: str
    operation: Literal["capture_snapshot", "ai_generate", "rule_review", "rule_repair"]
    status: JobStatus
    idempotencyKey: str | None = None
    deduplicated: bool = False
    stage: str | None = None
    progress: int
    message: str
    result: dict[str, Any] | None = None
    errorCode: str | None = None
    errorMessage: str | None = None
    cancelRequested: bool = False
    lastSeq: int = 0
    events: list[JobEventDto] = Field(default_factory=list)
    createdAt: str
    startedAt: str | None = None
    finishedAt: str | None = None
    updatedAt: str


class StartCaptureJobRequest(CaptureSnapshotRequest):
    model_config = ConfigDict(extra="forbid")

    idempotencyKey: str | None = Field(default=None, min_length=1, max_length=128)


class StartAiGenerateJobRequest(GenerateCandidateRequest):
    model_config = ConfigDict(extra="forbid")

    idempotencyKey: str | None = Field(default=None, min_length=1, max_length=128)


# ---- P3 Model Review, Rule Repair, Retest, Confirmation & Rollback ----


class TargetAdapterRef(BaseModel):
    model_config = ConfigDict(extra="forbid")

    adapterId: str = Field(min_length=1, max_length=64)
    targetVersion: str | None = Field(default=None, max_length=64)


class RepairSampleSnippetPreview(BaseModel):
    model_config = ConfigDict(extra="forbid")

    stage: StageName
    snapshotId: str
    snapshotSha256: str
    pageUrl: str
    snippetChars: int
    snippetBytes: int
    truncated: bool
    htmlSnippet: str


class PreviewRepairPayloadRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    projectId: str
    task: Literal["rule_review", "rule_repair"]
    triggerKind: Literal["chain_test", "stage_debug"]
    testRunId: str | None = None
    stage: StageName | None = None
    baseVersionId: str | None = None
    snapshotId: str | None = None
    reviewRunId: str | None = None
    targetAdapters: list[TargetAdapterRef] = Field(default_factory=list)
    keyword: str | None = Field(default=None, min_length=1, max_length=120)
    assertions: ChainAssertions | None = None
    maxSnippetChars: int = Field(default=4000, ge=200, le=20000)
    userNote: str | None = Field(default=None, max_length=2000)


class PreviewRepairPayloadResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")

    configured: bool
    previewToken: str | None = None
    previewDigest: str
    projectId: str
    projectRevision: int
    task: Literal["rule_review", "rule_repair"]
    triggerKind: Literal["chain_test", "stage_debug"]
    chainMode: ChainMode = "full_chain"
    entryBookUrl: str | None = None
    sourceTestRunId: str | None = None
    sourceReviewId: str | None = None
    baseVersionId: str | None = None
    baseVersionNumber: int | None = None
    baseSpecSha256: str
    providerId: str | None = None
    providerKind: ProviderKind | None = None
    providerEndpoint: str | None = None
    model: str | None = None
    hasCredential: bool = False
    configIssueCode: str | None = None
    keyword: str = "星海"
    assertions: ChainAssertions | None = None
    affectedStages: list[StageName] = Field(default_factory=list)
    failureDiagnostics: list[Diagnostic] = Field(default_factory=list)
    ruleFields: dict[str, Any] = Field(default_factory=dict)
    sampleSnippets: list[RepairSampleSnippetPreview] = Field(default_factory=list)
    boundSampleRefs: dict[str, StageSnapshotSummary] = Field(default_factory=dict)
    allowedPatchPaths: list[str] = Field(default_factory=list)
    targetAdapters: list[TargetAdapterRef] = Field(default_factory=list)
    reviewSummary: str = ""
    reviewFindings: list[ReviewFinding] = Field(default_factory=list)
    userNote: str | None = None
    requestPayload: dict[str, Any] = Field(default_factory=dict)
    estimatedPromptTokens: int = 0
    canApply: bool = True
    applyRestrictionCode: str | None = None
    applyRestrictionReason: str | None = None


class StartRepairRequest(PreviewRepairPayloadRequest):
    model_config = ConfigDict(extra="forbid")

    userConfirmedSend: bool
    previewToken: str | None = Field(default=None, max_length=128)


class StartRepairJobRequest(StartRepairRequest):
    model_config = ConfigDict(extra="forbid")

    idempotencyKey: str | None = Field(default=None, min_length=1, max_length=128)


class RepairStageRetestDto(BaseModel):
    model_config = ConfigDict(extra="forbid")

    stage: StageName
    snapshotId: str
    pageUrl: str
    sha256: str
    ok: bool
    matchCount: int
    missingFields: list[str] = Field(default_factory=list)
    extracted: dict[str, Any] | list[dict[str, Any]] | None = None
    fieldHits: list[FieldHitPreview] = Field(default_factory=list)
    diagnostics: list[Diagnostic] = Field(default_factory=list)
    failureSummary: list[str] = Field(default_factory=list)
    pagination: ContentPaginationReport | None = None
    tocPagination: TocPaginationReport | None = None
    contentPageRefs: list[StageSnapshotSummary] = Field(default_factory=list)
    tocPageRefs: list[StageSnapshotSummary] = Field(default_factory=list)
    durationMs: int = 0


class RepairChainRetestDto(BaseModel):
    model_config = ConfigDict(extra="forbid")

    ok: bool
    chainMode: ChainMode = "full_chain"
    entryBookUrl: str | None = None
    verifiedStages: list[StageName] = Field(default_factory=list)
    unverifiedStages: list[StageName] = Field(default_factory=list)
    stageStatuses: dict[str, StageVerificationStatus] = Field(default_factory=dict)
    keyword: str
    assertions: ChainAssertions | None = None
    renderedSearchUrl: str
    renderedSearchRequest: dict[str, Any] | None = None
    stageSnapshotIds: dict[str, str] = Field(default_factory=dict)
    sampleRefs: dict[str, StageSnapshotSummary] = Field(default_factory=dict)
    contentPageRefs: list[StageSnapshotSummary] = Field(default_factory=list)
    contentVerificationScope: ContentVerificationScope | None = None
    diagnostics: list[Diagnostic] = Field(default_factory=list)
    stages: dict[str, StageTestResultDto] = Field(default_factory=dict)
    durationMs: int = 0


class RepairRetestReportDto(BaseModel):
    model_config = ConfigDict(extra="forbid")

    affectedStages: list[RepairStageRetestDto] = Field(default_factory=list)
    chainRegression: RepairChainRetestDto | None = None


RepairRunStatus = Literal["REVIEW_REQUIRED", "RETEST_FAILED", "APPLIED", "DISCARDED", "FAILED"]


class RepairRunResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")

    repairId: str
    projectId: str
    sourceId: str
    task: Literal["rule_review", "rule_repair"]
    triggerKind: Literal["chain_test", "stage_debug"]
    chainMode: ChainMode = "full_chain"
    entryBookUrl: str | None = None
    sourceTestRunId: str | None = None
    sourceReviewId: str | None = None
    affectedStages: list[StageName] = Field(default_factory=list)
    status: RepairRunStatus
    providerId: str | None = None
    model: str | None = None
    modelCallId: str | None = None
    baseRevision: int
    baseVersionId: str | None = None
    baseVersionNumber: int | None = None
    baseSpecSha256: str
    boundSamplesFingerprint: str
    boundSampleRefs: dict[str, StageSnapshotSummary] = Field(default_factory=dict)
    targetAdapters: list[TargetAdapterRef] = Field(default_factory=list)
    keyword: str | None = None
    assertions: ChainAssertions | None = None
    sentPreview: dict[str, Any] | None = None
    failureDiagnostics: list[Diagnostic] = Field(default_factory=list)
    reviewSummary: str = ""
    reviewFindings: list[ReviewFinding] = Field(default_factory=list)
    suspectedFields: list[str] = Field(default_factory=list)
    patches: list[RepairPatchOp] = Field(default_factory=list)
    candidateSpec: dict[str, Any] | None = None
    diff: list[SpecDiffEntry] = Field(default_factory=list)
    rationale: str = ""
    uncertainties: list[str] = Field(default_factory=list)
    validationDiagnostics: list[Diagnostic] = Field(default_factory=list)
    adapterChecks: list[AdapterCheckResult] = Field(default_factory=list)
    patchValid: bool = False
    schemaValid: bool = False
    adapterValid: bool = False
    retestOk: bool = False
    retestReport: RepairRetestReportDto | None = None
    canApply: bool = True
    applyRestrictionCode: str | None = None
    applyRestrictionReason: str | None = None
    usage: dict[str, Any] = Field(default_factory=dict)
    errorCode: str | None = None
    errorMessage: str | None = None
    appliedVersionId: str | None = None
    createdAt: str
    appliedAt: str | None = None
    discardedAt: str | None = None


class ApplyRepairRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    expectedRevision: int = Field(ge=1)
    expectedBaseVersionId: str | None = None
    changeSummary: str | None = Field(default=None, max_length=500)


class ApplyRepairResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")

    project: ProjectDetailResponse
    appliedVersion: RuleVersionSummary
    repair: RepairRunResponse


class RollbackRuleVersionRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    expectedRevision: int = Field(ge=1)
    expectedCurrentVersionId: str | None = None
    reason: str | None = Field(default=None, max_length=500)


class RollbackVersionResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")

    project: ProjectDetailResponse
    createdVersion: RuleVersionSummary
    restoredFromVersionId: str
    restoredFromVersion: int


class ModelCallDto(BaseModel):
    model_config = ConfigDict(extra="forbid")

    callId: str
    projectId: str
    providerId: str
    task: str
    model: str
    stage: str
    status: str
    promptTokens: int
    completionTokens: int
    totalTokens: int
    latencyMs: int
    errorCode: str | None = None
    errorMessage: str | None = None
    createdAt: str


class ModelUsageSummaryDto(BaseModel):
    model_config = ConfigDict(extra="forbid")

    totalCalls: int
    succeededCalls: int
    failedCalls: int
    cancelledCalls: int
    promptTokens: int
    completionTokens: int
    totalTokens: int


class ModelCallHistoryResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")

    summary: ModelUsageSummaryDto
    calls: list[ModelCallDto] = Field(default_factory=list)


# ---- P4 Static Community Submission Package, Local Import & Update Diff ----


class SubmissionTargetInput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    adapterId: str = Field(min_length=1, max_length=64)
    targetVersion: str = Field(min_length=1, max_length=64)
    evidenceType: Literal["controlled-fixture", "local-mock", "real-reader"] = "controlled-fixture"
    notes: str | None = Field(default=None, max_length=300)


class PreviewSubmissionPackageRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    versionId: str = Field(min_length=1, max_length=64)
    entryId: str = Field(min_length=1, max_length=64)
    revision: int = Field(default=1, ge=1)
    displayName: str | None = Field(default=None, min_length=1, max_length=120)
    contributor: str = Field(min_length=1, max_length=80)
    license: str = Field(default="MIT", min_length=1, max_length=64)
    changeSummary: str = Field(min_length=1, max_length=500)
    originType: Literal["controlled-fixture", "public-site"] = "controlled-fixture"
    targets: list[SubmissionTargetInput] = Field(min_length=1, max_length=16)


class PublicFieldItem(BaseModel):
    model_config = ConfigDict(extra="forbid")

    fieldPath: str
    label: str
    valueSummary: str


class PreviewSubmissionPackageResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")

    eligible: bool
    versionId: str
    versionNumber: int
    entryId: str
    revision: int
    targetDirectory: str
    previewToken: str | None = None
    previewExpiresInSeconds: int | None = None
    previewDigest: str | None = None
    specSha256: str | None = None
    matchedTestRunId: str | None = None
    diagnostics: list[Diagnostic] = Field(default_factory=list)
    manifest: dict[str, Any] | None = None
    sourceSpec: dict[str, Any] | None = None
    manifestJson: str | None = None
    sourceJson: str | None = None
    publicFields: list[PublicFieldItem] = Field(default_factory=list)
    excludedPrivateData: list[str] = Field(default_factory=list)
    onlinePublishSupport: Literal["SUPPORTED", "LOCAL_VERIFICATION_ONLY"] = "SUPPORTED"
    onlinePublishNote: str | None = None


class GenerateSubmissionPackageRequest(PreviewSubmissionPackageRequest):
    model_config = ConfigDict(extra="forbid")

    userConfirmedPublicFields: bool
    previewToken: str | None = Field(default=None, max_length=128)
    expectedPreviewDigest: str | None = Field(default=None, max_length=128)


class SubmissionPackageResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")

    entryId: str
    revision: int
    versionId: str
    versionNumber: int
    targetDirectory: str
    manifestFilename: str
    sourceFilename: str
    archiveFilename: str
    manifestJson: str
    sourceJson: str
    manifestSha256: str
    sourceSha256: str
    specSha256: str
    archiveSha256: str
    archiveBase64: str
    publicFields: list[PublicFieldItem] = Field(default_factory=list)
    excludedPrivateData: list[str] = Field(default_factory=list)
    onlinePublishSupport: Literal["SUPPORTED", "LOCAL_VERIFICATION_ONLY"] = "SUPPORTED"
    onlinePublishNote: str | None = None


class CommunityImportPreviewRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    entryId: str = Field(min_length=3, max_length=64)
    revision: int = Field(ge=1)
    name: str = Field(min_length=1, max_length=120)
    contributor: str = Field(min_length=1, max_length=80)
    license: str = Field(min_length=1, max_length=64)
    specSha256: str = Field(min_length=64, max_length=64)
    spec: dict[str, Any]
    changeSummary: str | None = Field(default=None, max_length=500)


class ExistingImportedProjectRef(BaseModel):
    model_config = ConfigDict(extra="forbid")

    projectId: str
    projectName: str
    importedRevision: int
    projectRevision: int


class CommunityImportPreviewResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")

    entryId: str
    revision: int
    name: str
    contributor: str
    license: str
    specSha256: str
    spec: dict[str, Any]
    adapterChecks: list[AdapterCheckResult] = Field(default_factory=list)
    existingProjects: list[ExistingImportedProjectRef] = Field(default_factory=list)
    localVerificationNote: str


class CommunityImportConfirmRequest(CommunityImportPreviewRequest):
    model_config = ConfigDict(extra="forbid")

    projectName: str | None = Field(default=None, min_length=1, max_length=120)
    userConfirmedImport: bool


class CommunityImportFilePreviewRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    filename: str | None = Field(default=None, max_length=260)
    bundleContent: str = Field(min_length=1, max_length=524_288)


class CommunityImportFileConfirmRequest(CommunityImportFilePreviewRequest):
    model_config = ConfigDict(extra="forbid")

    projectName: str | None = Field(default=None, min_length=1, max_length=120)
    userConfirmedImport: bool


class CommunityUpdateCompareRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    entryId: str = Field(min_length=3, max_length=64)
    communityRevision: int = Field(ge=1)
    communitySpecSha256: str = Field(min_length=64, max_length=64)
    communitySpec: dict[str, Any]
    communityName: str | None = Field(default=None, max_length=120)
    communityContributor: str | None = Field(default=None, max_length=80)
    communityLicense: str | None = Field(default=None, max_length=64)


class CommunityUpdateCompareResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")

    projectId: str
    projectName: str
    entryId: str
    importedRevision: int
    importedSpecSha256: str
    communityRevision: int
    communitySpecSha256: str
    hasUpdate: bool
    hasLocalEdits: bool
    importedToCommunityDiff: list[SpecDiffEntry] = Field(default_factory=list)
    localDraftToCommunityDiff: list[SpecDiffEntry] = Field(default_factory=list)
    recommendedAction: Literal["save_as_new_project", "up_to_date"]


# ---- Roadmap 3: Browser Profile Lifecycle & Acquisition Policy ----


class AcquisitionPolicyCapabilities(BaseModel):
    model_config = ConfigDict(extra="forbid")

    runtimeMode: Literal["production", "controlled_test"]
    httpProductionEnforced: bool
    httpGuarantees: list[str]
    dynamicFetchScope: str
    interactiveBrowserScope: str
    dynamicFetchEnabled: bool
    interactiveBrowserEnabled: bool
    allowedTestHosts: list[str] = Field(default_factory=list)
    playwrightBoundaryNotes: list[str] = Field(default_factory=list)


class RedirectObservation(BaseModel):
    model_config = ConfigDict(extra="forbid")

    fromUrl: str
    toUrl: str
    status: int


class InteractiveProfileSessionDto(BaseModel):
    model_config = ConfigDict(extra="forbid")

    active: bool
    headless: bool | None = None
    currentUrl: str | None = None
    initialUrl: str | None = None
    startedAt: str | None = None
    lastClosedAt: str | None = None
    lastCloseReason: str | None = None
    lastErrorCode: str | None = None
    lastErrorMessage: str | None = None
    blockedSubresourcesCount: int = 0
    blockedSubresourcesSample: list[str] = Field(default_factory=list)
    observedRedirects: list[RedirectObservation] = Field(default_factory=list)


class WebsiteProfileBoundaryDto(BaseModel):
    model_config = ConfigDict(extra="forbid")

    runtimeMode: Literal["production", "controlled_test"]
    interactiveAllowed: bool
    dynamicFetchAllowed: bool
    allowedHosts: list[str] = Field(default_factory=list)
    scopeSummary: str


class WebsiteProfileStatusResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")

    websiteId: str
    projectId: str
    baseUrl: str
    profileId: str
    profilePathHint: str
    state: Literal["uninitialized", "idle", "running_interactive", "busy_capture", "locked_external"]
    locked: bool
    lockOwner: Literal["interactive", "dynamic_fetch", "external"] | None = None
    exists: bool
    diskSizeBytes: int
    lastModifiedAt: str | None = None
    session: InteractiveProfileSessionDto
    boundary: WebsiteProfileBoundaryDto


class LaunchWebsiteProfileRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    url: str | None = Field(default=None, min_length=1, max_length=1024)
    headless: bool = False


class LaunchWebsiteProfileResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")

    launched: bool = True
    profile: WebsiteProfileStatusResponse


class CloseWebsiteProfileResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")

    closed: bool
    alreadyClosed: bool
    profile: WebsiteProfileStatusResponse


class ClearWebsiteProfileRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    confirmProfileId: str = Field(min_length=1, max_length=64)
    confirmWebsiteId: str | None = Field(default=None, min_length=1, max_length=64)
    confirmClear: bool


class ClearWebsiteProfileResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")

    cleared: bool
    existed: bool
    profile: WebsiteProfileStatusResponse


class LegadoImportPreviewRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    rawJson: str = Field(min_length=2, max_length=524_288)
    index: int = Field(default=0, ge=0, le=500)


class LegadoImportPreviewResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")

    ok: bool
    sourceName: str | None = None
    baseUrl: str | None = None
    candidateSpec: dict[str, Any] | None = None
    schemaValid: bool = False
    importedFields: list[str] = Field(default_factory=list)
    droppedFields: list[str] = Field(default_factory=list)
    diagnostics: list[dict[str, Any]] = Field(default_factory=list)
    validationDiagnostics: list[Diagnostic] = Field(default_factory=list)


class LegadoImportCreateRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    rawJson: str = Field(min_length=2, max_length=524_288)
    index: int = Field(default=0, ge=0, le=500)
    projectName: str | None = Field(default=None, min_length=1, max_length=120)


class LegadoImportCreateResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")

    project: ProjectDetailResponse
    schemaValid: bool = False
    importedFields: list[str] = Field(default_factory=list)
    droppedFields: list[str] = Field(default_factory=list)
    diagnostics: list[dict[str, Any]] = Field(default_factory=list)
    validationDiagnostics: list[Diagnostic] = Field(default_factory=list)


ProjectDetailResponse.model_rebuild()
