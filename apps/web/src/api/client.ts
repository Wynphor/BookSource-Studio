import type { components } from '@contracts/generated/openapi';

export type HealthResponse = components['schemas']['HealthResponse'];
export type SessionTokenResponse = components['schemas']['SessionTokenResponse'];
export type CapabilitiesResponse = components['schemas']['CapabilitiesResponse'];
export type PreviewRuleRequest = components['schemas']['PreviewRuleRequest'];
export type PreviewRuleResponse = components['schemas']['PreviewRuleResponse'];
export type ValidationResult = components['schemas']['ValidationResult'];
export type ApiErrorEnvelope = components['schemas']['ApiErrorEnvelope'];

export interface ObservedRedirectHopDto {
  fromOrigin?: string;
  toOrigin?: string;
  fromUrl?: string;
  toUrl?: string;
  status?: number;
  fromMethod?: string;
  toMethod?: string;
  bodyPreserved?: boolean;
  [key: string]: unknown;
}

export type ProjectSummary = components['schemas']['ProjectSummary'];
export type StageSnapshotSummary = Omit<components['schemas']['StageSnapshotSummary'], 'observedRedirects'> & {
  observedRedirects?: ObservedRedirectHopDto[] | null;
};
export type ProjectDetailResponse = components['schemas']['ProjectDetailResponse'];
export type CreateProjectRequest = components['schemas']['CreateProjectRequest'];
export type UpdateProjectRequest = components['schemas']['UpdateProjectRequest'];
export type CharsetEncoding = 'utf-8' | 'gbk';
export type SampleFormat = 'html' | 'json';
export type RuleType = 'css_v1' | 'xpath' | 'jsonpath';

export interface SearchRequestSummaryDto {
  method?: 'GET' | 'POST';
  url?: string;
  finalUrl?: string;
  contentType?: string | null;
  bodyText?: string | null;
  bodySha256?: string | null;
  requestCharset?: string;
  responseCharset?: string;
  keywordTarget?: Record<string, string>;
  displaySummary?: string;
  statusCode?: number;
  observedRedirects?: ObservedRedirectHopDto[];
  replacementCount?: number;
  [key: string]: unknown;
}

export type CaptureSnapshotRequest = components['schemas']['CaptureSnapshotRequest'];
export type CaptureSnapshotResponse = Omit<components['schemas']['CaptureSnapshotResponse'], 'searchRequest'> & {
  searchRequest?: SearchRequestSummaryDto | null;
};
export type CaptureSearchRequest = components['schemas']['CaptureSearchRequest'];
export type SnapshotContentResponse = components['schemas']['SnapshotContentResponse'];
export type AnalyzeWebsiteRequest = components['schemas']['AnalyzeWebsiteRequest'];
export type RunChainTestRequest = components['schemas']['RunChainTestRequest'];
export type ChainAssertions = components['schemas']['ChainAssertions'];
export type SaveTestCaseRequest = components['schemas']['SaveTestCaseRequest'];
export type TestCaseResponse = components['schemas']['TestCaseResponse'];
export type TestRunResponse = Omit<components['schemas']['TestRunResponse'], 'renderedSearchRequest'> & {
  renderedSearchRequest?: SearchRequestSummaryDto | null;
};
export type CreateRuleVersionRequest = components['schemas']['CreateRuleVersionRequest'];
export type RuleVersionSummary = components['schemas']['RuleVersionSummary'];
export type SourceExportRequest = components['schemas']['SourceExportRequest'];
export type ExportRecordResponse = components['schemas']['ExportRecordResponse'];
export type ProviderKind = components['schemas']['ProviderKindInfo']['kind'];
export type ProviderKindInfo = components['schemas']['ProviderKindInfo'];
export type CredentialStoreStatus = components['schemas']['CredentialStoreStatus'];
export type UpsertProviderRequest = components['schemas']['UpsertProviderRequest'];
export type RotateCredentialRequest = components['schemas']['RotateCredentialRequest'];
export type SetCredentialStoreModeRequest = components['schemas']['SetCredentialStoreModeRequest'];
export type ProviderSummaryResponse = components['schemas']['ProviderSummaryResponse'];
export type ConnectionValidationResult = components['schemas']['ConnectionValidationResult'];
export type UpsertBindingRequest = components['schemas']['UpsertBindingRequest'];
export type TaskBindingResponse = components['schemas']['TaskBindingResponse'];
export type PreviewGeneratePayloadRequest = components['schemas']['PreviewGeneratePayloadRequest'];
export type PreviewGeneratePayloadResponse = components['schemas']['PreviewGeneratePayloadResponse'];
export type GenerateCandidateRequest = components['schemas']['GenerateCandidateRequest'];
export type GenerateCandidateResponse = components['schemas']['GenerateCandidateResponse'];
export type RuleCandidateResponse = components['schemas']['RuleCandidateResponse'];
export type ApplyCandidateRequest = components['schemas']['ApplyCandidateRequest'];
export type AdapterCapabilitiesResponse = components['schemas']['AdapterCapabilitiesResponse'];
export type AdapterCapabilities = components['schemas']['AdapterCapabilities'];
export type SnapshotDomTreeResponse = components['schemas']['SnapshotDomTreeResponse'];
export type DomTreeNode = components['schemas']['DomTreeNode'];
export type FieldHitPreview = components['schemas']['FieldHitPreview'];
export type StageDebugRequest = components['schemas']['StageDebugRequest'];
export type StageDebugResponse = components['schemas']['StageDebugResponse'];
export type SampleDiffEntry = components['schemas']['SampleDiffEntry'];
export type VersionCompareResponse = components['schemas']['VersionCompareResponse'];
export type AdapterCheckRequest = components['schemas']['AdapterCheckRequest'];
export type AdapterCheckResult = components['schemas']['AdapterCheckResult'];
export type JobStatus = components['schemas']['JobResponse']['status'];
export type JobEventDto = components['schemas']['JobEventDto'];
export type JobResponse = components['schemas']['JobResponse'];
export type StartCaptureJobRequest = components['schemas']['StartCaptureJobRequest'];
export type StartAiGenerateJobRequest = components['schemas']['StartAiGenerateJobRequest'];

export type AiTaskName = components['schemas']['TaskBindingResponse']['task'];
export type TargetAdapterRef = components['schemas']['TargetAdapterRef'];
export type RepairSampleSnippetPreview = components['schemas']['RepairSampleSnippetPreview'];
export type PreviewRepairPayloadRequest = components['schemas']['PreviewRepairPayloadRequest'];
export type PreviewRepairPayloadResponse = components['schemas']['PreviewRepairPayloadResponse'];
export type StartRepairRequest = components['schemas']['StartRepairRequest'];
export type StartRepairJobRequest = components['schemas']['StartRepairJobRequest'];
export type RepairStageRetestDto = components['schemas']['RepairStageRetestDto'];
export type RepairChainRetestDto = components['schemas']['RepairChainRetestDto'];
export type RepairRetestReportDto = components['schemas']['RepairRetestReportDto'];
export type RepairRunResponse = components['schemas']['RepairRunResponse'];
export type ApplyRepairRequest = components['schemas']['ApplyRepairRequest'];
export type ApplyRepairResponse = components['schemas']['ApplyRepairResponse'];
export type RollbackRuleVersionRequest = components['schemas']['RollbackRuleVersionRequest'];
export type RollbackVersionResponse = components['schemas']['RollbackVersionResponse'];
export type ModelCallDto = components['schemas']['ModelCallDto'];
export type ModelUsageSummaryDto = components['schemas']['ModelUsageSummaryDto'];
export type ModelCallHistoryResponse = components['schemas']['ModelCallHistoryResponse'];

export type CommunityOriginSummary = components['schemas']['CommunityOriginSummary'];
export type SubmissionTargetInput = components['schemas']['SubmissionTargetInput'];
export type PreviewSubmissionPackageRequest = components['schemas']['PreviewSubmissionPackageRequest'];
export type PublicFieldItem = components['schemas']['PublicFieldItem'];
export type PreviewSubmissionPackageResponse = components['schemas']['PreviewSubmissionPackageResponse'];
export type GenerateSubmissionPackageRequest = components['schemas']['GenerateSubmissionPackageRequest'];
export type SubmissionPackageResponse = components['schemas']['SubmissionPackageResponse'];
export type CommunityImportPreviewRequest = components['schemas']['CommunityImportPreviewRequest'];
export type ExistingImportedProjectRef = components['schemas']['ExistingImportedProjectRef'];
export type CommunityImportPreviewResponse = components['schemas']['CommunityImportPreviewResponse'];
export type CommunityImportConfirmRequest = components['schemas']['CommunityImportConfirmRequest'];
export type CommunityImportFilePreviewRequest = components['schemas']['CommunityImportFilePreviewRequest'];
export type CommunityImportFileConfirmRequest = components['schemas']['CommunityImportFileConfirmRequest'];
export type CommunityUpdateCompareRequest = components['schemas']['CommunityUpdateCompareRequest'];
export type CommunityUpdateCompareResponse = components['schemas']['CommunityUpdateCompareResponse'];
export type ContentPageTrace = components['schemas']['ContentPageTrace'];
export type ContentPaginationReport = components['schemas']['ContentPaginationReport'];
export type TocPageTrace = components['schemas']['TocPageTrace'];
export type TocPaginationReport = components['schemas']['TocPaginationReport'];
export type PreviewContinuationSample = components['schemas']['PreviewContinuationSample'];
export type AutoCaptureContentPagesRequest = components['schemas']['AutoCaptureContentPagesRequest'];
export type AutoCaptureContentPagesResponse = components['schemas']['AutoCaptureContentPagesResponse'];
export type DeleteContentPageRequest = components['schemas']['DeleteContentPageRequest'];
export type AutoCaptureTocPagesRequest = components['schemas']['AutoCaptureTocPagesRequest'];
export type AutoCaptureTocPagesResponse = components['schemas']['AutoCaptureTocPagesResponse'];
export type DeleteTocPageRequest = components['schemas']['DeleteTocPageRequest'];
export type CandidateStagePreview = components['schemas']['CandidateStagePreview'];
export type ExploreListResult = components['schemas']['ExploreListResult'];
export type ExploreBookChainSummary = components['schemas']['ExploreBookChainSummary'];
export type InlineStageSampleInput = components['schemas']['InlineStageSampleInput'];
export type TestExploreRequest = components['schemas']['TestExploreRequest'];
export type TestExploreResponse = components['schemas']['TestExploreResponse'];
export type AcquisitionPolicyCapabilities = components['schemas']['AcquisitionPolicyCapabilities'];
export type RedirectObservation = components['schemas']['RedirectObservation'];
export type InteractiveProfileSessionDto = components['schemas']['InteractiveProfileSessionDto'];
export type WebsiteProfileBoundaryDto = components['schemas']['WebsiteProfileBoundaryDto'];
export type WebsiteProfileStatusResponse = components['schemas']['WebsiteProfileStatusResponse'];
export type LaunchWebsiteProfileRequest = components['schemas']['LaunchWebsiteProfileRequest'];
export type LaunchWebsiteProfileResponse = components['schemas']['LaunchWebsiteProfileResponse'];
export type CloseWebsiteProfileResponse = components['schemas']['CloseWebsiteProfileResponse'];
export type ClearWebsiteProfileRequest = components['schemas']['ClearWebsiteProfileRequest'];
export type ClearWebsiteProfileResponse = components['schemas']['ClearWebsiteProfileResponse'];

// Session token lives strictly in JS memory, never in localStorage/sessionStorage/cookies.
let inMemoryToken: string | null = null;
let inMemoryBaseUrl = '';

export function getInMemorySession(): { token: string | null; baseUrl: string } {
  return { token: inMemoryToken, baseUrl: inMemoryBaseUrl };
}

export function clearInMemorySession(): void {
  inMemoryToken = null;
  inMemoryBaseUrl = '';
}

export class ApiClientError extends Error {
  readonly status: number;
  readonly code: string;
  readonly fieldPath?: string;
  readonly step?: string;
  readonly category?: string;
  readonly recoveryHint?: string;
  readonly details?: Record<string, unknown>;

  constructor(
    status: number,
    code: string,
    message: string,
    fieldPath?: string,
    extra?: {
      step?: string;
      category?: string;
      recoveryHint?: string;
      details?: Record<string, unknown>;
    },
  ) {
    super(message);
    this.status = status;
    this.code = code;
    this.fieldPath = fieldPath;
    this.step = extra?.step;
    this.category = extra?.category;
    this.recoveryHint = extra?.recoveryHint;
    this.details = extra?.details;
  }
}

async function parseError(resp: Response): Promise<never> {
  let code = `HTTP_${resp.status}`;
  let message = resp.statusText || 'Request failed';
  let fieldPath: string | undefined;
  let step: string | undefined;
  let category: string | undefined;
  let recoveryHint: string | undefined;
  let details: Record<string, unknown> | undefined;
  try {
    const body = (await resp.json()) as Partial<ApiErrorEnvelope>;
    if (body?.error) {
      code = body.error.code || code;
      message = body.error.message || message;
      fieldPath = body.error.fieldPath ?? undefined;
      step = body.error.step ?? undefined;
      category = body.error.category ?? undefined;
      recoveryHint = body.error.recoveryHint ?? undefined;
      details = (body.error.details as Record<string, unknown> | null) ?? undefined;
    }
  } catch {
    // ignore non-json error body
  }
  throw new ApiClientError(resp.status, code, message, fieldPath, {
    step,
    category,
    recoveryHint,
    details,
  });
}

async function authedRequest<T>(
  method: string,
  path: string,
  body?: unknown,
  baseUrl = inMemoryBaseUrl,
  token = inMemoryToken,
): Promise<T> {
  if (!token) {
    throw new ApiClientError(401, 'NO_SESSION', 'Session token is not initialized.');
  }
  const cleanBase = baseUrl.replace(/\/$/, '');
  const headers: Record<string, string> = {
    Authorization: `Bearer ${token}`,
  };
  if (body !== undefined) {
    headers['Content-Type'] = 'application/json';
  }
  const resp = await fetch(`${cleanBase}${path}`, {
    method,
    headers,
    body: body !== undefined ? JSON.stringify(body) : undefined,
  });
  if (!resp.ok) await parseError(resp);
  if (resp.status === 204) return undefined as T;
  return (await resp.json()) as T;
}

export async function checkHealth(baseUrl = ''): Promise<HealthResponse> {
  const url = `${baseUrl.replace(/\/$/, '')}/api/v1/system/health`;
  const resp = await fetch(url, { method: 'GET' });
  if (!resp.ok) await parseError(resp);
  return (await resp.json()) as HealthResponse;
}

export async function bootstrapSameOrigin(): Promise<SessionTokenResponse> {
  const resp = await fetch('/api/v1/system/local-session', { method: 'POST' });
  if (!resp.ok) await parseError(resp);
  const data = (await resp.json()) as SessionTokenResponse;
  inMemoryToken = data.token;
  inMemoryBaseUrl = '';
  return data;
}

export async function pairCrossOrigin(baseUrl: string, code: string): Promise<SessionTokenResponse> {
  const cleanBase = baseUrl.replace(/\/$/, '');
  const resp = await fetch(`${cleanBase}/api/v1/system/pair`, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ code }),
  });
  if (!resp.ok) await parseError(resp);
  const data = (await resp.json()) as SessionTokenResponse;
  inMemoryToken = data.token;
  inMemoryBaseUrl = cleanBase;
  return data;
}

export async function getCapabilities(baseUrl = inMemoryBaseUrl, token = inMemoryToken): Promise<CapabilitiesResponse> {
  return authedRequest<CapabilitiesResponse>('GET', '/api/v1/system/capabilities', undefined, baseUrl, token);
}

export async function validateRule(
  spec: Record<string, unknown>,
  baseUrl = inMemoryBaseUrl,
  token = inMemoryToken,
): Promise<ValidationResult> {
  return authedRequest<ValidationResult>('POST', '/api/v1/rules/validate', { spec }, baseUrl, token);
}

export async function testExplore(
  payload: TestExploreRequest,
  baseUrl = inMemoryBaseUrl,
  token = inMemoryToken,
): Promise<TestExploreResponse> {
  return authedRequest<TestExploreResponse>('POST', '/api/v1/rules/explore/test', payload, baseUrl, token);
}

export async function previewRule(
  payload: PreviewRuleRequest,
  baseUrl = inMemoryBaseUrl,
  token = inMemoryToken,
): Promise<PreviewRuleResponse> {
  return authedRequest<PreviewRuleResponse>('POST', '/api/v1/rules/preview', payload, baseUrl, token);
}

export async function listProjects(): Promise<ProjectSummary[]> {
  return authedRequest<ProjectSummary[]>('GET', '/api/v1/projects');
}

export async function createProject(payload: CreateProjectRequest): Promise<ProjectDetailResponse> {
  return authedRequest<ProjectDetailResponse>('POST', '/api/v1/projects', payload);
}

export async function getProjectDetail(projectId: string): Promise<ProjectDetailResponse> {
  return authedRequest<ProjectDetailResponse>('GET', `/api/v1/projects/${encodeURIComponent(projectId)}`);
}

export type SnapshotRetentionSettings = components['schemas']['SnapshotRetentionSettings'];
export type SnapshotCleanupPreview = components['schemas']['SnapshotCleanupPreview'];
export type SnapshotCleanupResult = components['schemas']['SnapshotCleanupResult'];

export function getSnapshotRetention(projectId: string): Promise<SnapshotRetentionSettings> {
  return authedRequest('GET', `/api/v1/projects/${encodeURIComponent(projectId)}/snapshot-retention`);
}

export function saveSnapshotRetention(projectId: string, retentionDays: number | null): Promise<SnapshotRetentionSettings> {
  return authedRequest('PUT', `/api/v1/projects/${encodeURIComponent(projectId)}/snapshot-retention`, { retentionDays });
}

export function previewSnapshotCleanup(projectId: string): Promise<SnapshotCleanupPreview> {
  return authedRequest('POST', `/api/v1/projects/${encodeURIComponent(projectId)}/snapshot-cleanup/preview`);
}

export function confirmSnapshotCleanup(projectId: string, previewId: string): Promise<SnapshotCleanupResult> {
  return authedRequest('POST', `/api/v1/projects/${encodeURIComponent(projectId)}/snapshot-cleanup/confirm`, { previewId });
}

export type BackupSampleOption = components['schemas']['BackupSampleOption'];
export type ProjectBackupResponse = components['schemas']['ProjectBackupResponse'];
export type ProjectBackupScope = components['schemas']['ProjectBackupScope'];
export type ProjectRestorePreviewResponse = components['schemas']['ProjectRestorePreviewResponse'];

export function listBackupSamples(projectId: string): Promise<BackupSampleOption[]> {
  return authedRequest('GET', `/api/v1/projects/${projectId}/backup/samples`);
}

export function prepareProjectBackup(projectId: string, snapshotIds: string[]): Promise<ProjectBackupResponse> {
  return authedRequest('POST', `/api/v1/projects/${projectId}/backup`, { snapshotIds });
}

export function previewProjectRestore(backup: Record<string, unknown>): Promise<ProjectRestorePreviewResponse> {
  return authedRequest('POST', '/api/v1/projects/restore/preview', { package: backup });
}

export function confirmProjectRestore(
  backup: Record<string, unknown>,
  preview: ProjectRestorePreviewResponse,
): Promise<components['schemas']['ProjectRestoreResponse']> {
  return authedRequest('POST', '/api/v1/projects/restore/confirm', {
    package: backup,
    targetProjectId: preview.targetProjectId,
    previewToken: preview.previewToken,
  });
}

export async function updateProject(
  projectId: string,
  payload: UpdateProjectRequest,
): Promise<ProjectDetailResponse> {
  return authedRequest<ProjectDetailResponse>('PATCH', `/api/v1/projects/${encodeURIComponent(projectId)}`, payload);
}

export async function captureSnapshot(
  websiteId: string,
  payload: CaptureSnapshotRequest,
): Promise<CaptureSnapshotResponse> {
  return authedRequest<CaptureSnapshotResponse>(
    'POST',
    `/api/v1/websites/${encodeURIComponent(websiteId)}/capture`,
    payload,
  );
}

export async function captureSearchSnapshot(
  websiteId: string,
  payload: CaptureSearchRequest,
): Promise<CaptureSnapshotResponse> {
  return authedRequest<CaptureSnapshotResponse>(
    'POST',
    `/api/v1/websites/${encodeURIComponent(websiteId)}/capture/search`,
    payload,
  );
}

export async function getWebsiteProfile(websiteId: string): Promise<WebsiteProfileStatusResponse> {
  return authedRequest<WebsiteProfileStatusResponse>(
    'GET',
    `/api/v1/websites/${encodeURIComponent(websiteId)}/profile`,
  );
}

export async function launchWebsiteProfile(
  websiteId: string,
  payload: LaunchWebsiteProfileRequest,
): Promise<LaunchWebsiteProfileResponse> {
  return authedRequest<LaunchWebsiteProfileResponse>(
    'POST',
    `/api/v1/websites/${encodeURIComponent(websiteId)}/profile/launch`,
    payload,
  );
}

export async function closeWebsiteProfile(websiteId: string): Promise<CloseWebsiteProfileResponse> {
  return authedRequest<CloseWebsiteProfileResponse>(
    'POST',
    `/api/v1/websites/${encodeURIComponent(websiteId)}/profile/close`,
  );
}

export async function clearWebsiteProfile(
  websiteId: string,
  payload: ClearWebsiteProfileRequest,
): Promise<ClearWebsiteProfileResponse> {
  return authedRequest<ClearWebsiteProfileResponse>(
    'POST',
    `/api/v1/websites/${encodeURIComponent(websiteId)}/profile/clear`,
    payload,
  );
}

export async function autoCaptureContentPages(
  websiteId: string,
  payload: AutoCaptureContentPagesRequest,
): Promise<AutoCaptureContentPagesResponse> {
  return authedRequest<AutoCaptureContentPagesResponse>(
    'POST',
    `/api/v1/websites/${encodeURIComponent(websiteId)}/capture/content-pages`,
    payload,
  );
}

export async function removeContentPage(
  projectId: string,
  snapshotId: string,
  payload: DeleteContentPageRequest,
): Promise<ProjectDetailResponse> {
  return authedRequest<ProjectDetailResponse>(
    'DELETE',
    `/api/v1/projects/${encodeURIComponent(projectId)}/content-pages/${encodeURIComponent(snapshotId)}`,
    payload,
  );
}

export async function clearContentPages(
  projectId: string,
  payload: DeleteContentPageRequest,
): Promise<ProjectDetailResponse> {
  return authedRequest<ProjectDetailResponse>(
    'DELETE',
    `/api/v1/projects/${encodeURIComponent(projectId)}/content-pages`,
    payload,
  );
}

export async function autoCaptureTocPages(
  websiteId: string,
  payload: AutoCaptureTocPagesRequest,
): Promise<AutoCaptureTocPagesResponse> {
  return authedRequest<AutoCaptureTocPagesResponse>(
    'POST',
    `/api/v1/websites/${encodeURIComponent(websiteId)}/capture/toc-pages`,
    payload,
  );
}

export async function removeTocPage(
  projectId: string,
  snapshotId: string,
  payload: DeleteTocPageRequest,
): Promise<ProjectDetailResponse> {
  return authedRequest<ProjectDetailResponse>(
    'DELETE',
    `/api/v1/projects/${encodeURIComponent(projectId)}/toc-pages/${encodeURIComponent(snapshotId)}`,
    payload,
  );
}

export async function clearTocPages(
  projectId: string,
  payload: DeleteTocPageRequest,
): Promise<ProjectDetailResponse> {
  return authedRequest<ProjectDetailResponse>(
    'DELETE',
    `/api/v1/projects/${encodeURIComponent(projectId)}/toc-pages`,
    payload,
  );
}

export async function getSnapshot(snapshotId: string): Promise<SnapshotContentResponse> {
  return authedRequest<SnapshotContentResponse>('GET', `/api/v1/snapshots/${encodeURIComponent(snapshotId)}`);
}

export async function analyzeWebsite(
  websiteId: string,
  payload: AnalyzeWebsiteRequest,
): Promise<RuleCandidateResponse> {
  return authedRequest<RuleCandidateResponse>(
    'POST',
    `/api/v1/websites/${encodeURIComponent(websiteId)}/analyze`,
    payload,
  );
}

export async function runChainTest(payload: RunChainTestRequest): Promise<TestRunResponse> {
  return authedRequest<TestRunResponse>('POST', '/api/v1/tests/runs', payload);
}

export async function getTestRun(runId: string): Promise<TestRunResponse> {
  return authedRequest<TestRunResponse>('GET', `/api/v1/tests/runs/${encodeURIComponent(runId)}`);
}

function testCasesPath(projectId: string): string {
  return `/api/v1/projects/${encodeURIComponent(projectId)}/test-cases`;
}

export function listTestCases(projectId: string): Promise<TestCaseResponse[]> {
  return authedRequest('GET', testCasesPath(projectId));
}

export function createTestCase(projectId: string, payload: SaveTestCaseRequest): Promise<TestCaseResponse> {
  return authedRequest('POST', testCasesPath(projectId), payload);
}

export function updateTestCase(
  projectId: string, caseId: string, payload: components['schemas']['UpdateTestCaseRequest'],
): Promise<TestCaseResponse> {
  return authedRequest('PUT', `${testCasesPath(projectId)}/${encodeURIComponent(caseId)}`, payload);
}

export function deleteTestCase(projectId: string, caseId: string): Promise<void> {
  return authedRequest('DELETE', `${testCasesPath(projectId)}/${encodeURIComponent(caseId)}`);
}

export function runTestCase(
  projectId: string, caseId: string, payload: components['schemas']['RunTestCaseRequest'],
): Promise<TestRunResponse> {
  return authedRequest('POST', `${testCasesPath(projectId)}/${encodeURIComponent(caseId)}/runs`, payload);
}

export async function listVersions(sourceId: string): Promise<RuleVersionSummary[]> {
  return authedRequest<RuleVersionSummary[]>('GET', `/api/v1/sources/${encodeURIComponent(sourceId)}/versions`);
}

export async function createRuleVersion(
  sourceId: string,
  payload: CreateRuleVersionRequest,
): Promise<RuleVersionSummary> {
  return authedRequest<RuleVersionSummary>(
    'POST',
    `/api/v1/sources/${encodeURIComponent(sourceId)}/versions`,
    payload,
  );
}

export async function exportSource(
  sourceId: string,
  payload: SourceExportRequest,
): Promise<ExportRecordResponse> {
  return authedRequest<ExportRecordResponse>(
    'POST',
    `/api/v1/sources/${encodeURIComponent(sourceId)}/export`,
    payload,
  );
}

export async function getAdapterCapabilities(adapterId: string): Promise<AdapterCapabilitiesResponse> {
  return authedRequest<AdapterCapabilitiesResponse>(
    'GET',
    `/api/v1/adapters/${encodeURIComponent(adapterId)}/capabilities`,
  );
}

export async function getCredentialStoreStatus(): Promise<CredentialStoreStatus> {
  return authedRequest<CredentialStoreStatus>('GET', '/api/v1/ai/credential-store');
}

export async function setCredentialStoreMode(
  payload: SetCredentialStoreModeRequest,
): Promise<CredentialStoreStatus> {
  return authedRequest<CredentialStoreStatus>('PUT', '/api/v1/ai/credential-store/mode', payload);
}

export async function listAiProviderKinds(): Promise<ProviderKindInfo[]> {
  return authedRequest<ProviderKindInfo[]>('GET', '/api/v1/ai/provider-kinds');
}

export async function listAiProviders(): Promise<ProviderSummaryResponse[]> {
  return authedRequest<ProviderSummaryResponse[]>('GET', '/api/v1/ai/providers');
}

export async function upsertAiProvider(payload: UpsertProviderRequest): Promise<ProviderSummaryResponse> {
  return authedRequest<ProviderSummaryResponse>('POST', '/api/v1/ai/providers', payload);
}

export async function deleteAiProvider(providerId: string): Promise<void> {
  return authedRequest<void>('DELETE', `/api/v1/ai/providers/${encodeURIComponent(providerId)}`);
}

export async function rotateProviderCredential(
  providerId: string,
  payload: RotateCredentialRequest,
): Promise<ProviderSummaryResponse> {
  return authedRequest<ProviderSummaryResponse>(
    'PUT',
    `/api/v1/ai/providers/${encodeURIComponent(providerId)}/credential`,
    payload,
  );
}

export async function deleteProviderCredential(providerId: string): Promise<ProviderSummaryResponse> {
  return authedRequest<ProviderSummaryResponse>(
    'DELETE',
    `/api/v1/ai/providers/${encodeURIComponent(providerId)}/credential`,
  );
}

export async function validateAiProvider(providerId: string): Promise<ConnectionValidationResult> {
  return authedRequest<ConnectionValidationResult>(
    'POST',
    `/api/v1/ai/providers/${encodeURIComponent(providerId)}/validate`,
  );
}

export async function listAiBindings(): Promise<TaskBindingResponse[]> {
  return authedRequest<TaskBindingResponse[]>('GET', '/api/v1/ai/bindings');
}

export async function upsertAiBinding(
  task: AiTaskName,
  payload: UpsertBindingRequest,
): Promise<TaskBindingResponse> {
  return authedRequest<TaskBindingResponse>('PUT', `/api/v1/ai/bindings/${encodeURIComponent(task)}`, payload);
}

export async function previewGeneratePayload(
  payload: PreviewGeneratePayloadRequest,
): Promise<PreviewGeneratePayloadResponse> {
  return authedRequest<PreviewGeneratePayloadResponse>('POST', '/api/v1/rules/generate/preview-payload', payload);
}

export async function generateAiCandidate(payload: GenerateCandidateRequest): Promise<GenerateCandidateResponse> {
  return authedRequest<GenerateCandidateResponse>('POST', '/api/v1/rules/generate', payload);
}

export async function applyCandidate(
  candidateId: string,
  payload: ApplyCandidateRequest,
): Promise<ProjectDetailResponse> {
  return authedRequest<ProjectDetailResponse>(
    'POST',
    `/api/v1/rules/candidates/${encodeURIComponent(candidateId)}/apply`,
    payload,
  );
}

export async function discardCandidate(candidateId: string): Promise<RuleCandidateResponse> {
  return authedRequest<RuleCandidateResponse>(
    'POST',
    `/api/v1/rules/candidates/${encodeURIComponent(candidateId)}/discard`,
  );
}

export async function getSnapshotDomTree(snapshotId: string): Promise<SnapshotDomTreeResponse> {
  return authedRequest<SnapshotDomTreeResponse>(
    'GET',
    `/api/v1/snapshots/${encodeURIComponent(snapshotId)}/dom-tree`,
  );
}

export async function debugStage(projectId: string, payload: StageDebugRequest): Promise<StageDebugResponse> {
  return authedRequest<StageDebugResponse>(
    'POST',
    `/api/v1/projects/${encodeURIComponent(projectId)}/debug/stage`,
    payload,
  );
}

export async function compareVersions(
  sourceId: string,
  left: string,
  right: string,
): Promise<VersionCompareResponse> {
  const qs = new URLSearchParams({ left, right }).toString();
  return authedRequest<VersionCompareResponse>(
    'GET',
    `/api/v1/sources/${encodeURIComponent(sourceId)}/versions/compare?${qs}`,
  );
}

export async function checkAdapter(adapterId: string, payload: AdapterCheckRequest): Promise<AdapterCheckResult> {
  return authedRequest<AdapterCheckResult>(
    'POST',
    `/api/v1/adapters/${encodeURIComponent(adapterId)}/check`,
    payload,
  );
}

export async function startCaptureJob(websiteId: string, payload: StartCaptureJobRequest): Promise<JobResponse> {
  return authedRequest<JobResponse>(
    'POST',
    `/api/v1/websites/${encodeURIComponent(websiteId)}/capture/jobs`,
    payload,
  );
}

export async function startAiGenerateJob(payload: StartAiGenerateJobRequest): Promise<JobResponse> {
  return authedRequest<JobResponse>('POST', '/api/v1/rules/generate/jobs', payload);
}

export async function listJobs(projectId?: string): Promise<JobResponse[]> {
  const qs = projectId ? `?projectId=${encodeURIComponent(projectId)}` : '';
  return authedRequest<JobResponse[]>('GET', `/api/v1/jobs${qs}`);
}

export async function getJob(jobId: string): Promise<JobResponse> {
  return authedRequest<JobResponse>('GET', `/api/v1/jobs/${encodeURIComponent(jobId)}`);
}

export async function cancelJob(jobId: string): Promise<JobResponse> {
  return authedRequest<JobResponse>('POST', `/api/v1/jobs/${encodeURIComponent(jobId)}/cancel`);
}

export async function previewRepairPayload(
  payload: PreviewRepairPayloadRequest,
): Promise<PreviewRepairPayloadResponse> {
  return authedRequest<PreviewRepairPayloadResponse>('POST', '/api/v1/repairs/preview-payload', payload);
}

export async function createRepair(payload: StartRepairRequest): Promise<RepairRunResponse> {
  return authedRequest<RepairRunResponse>('POST', '/api/v1/repairs', payload);
}

export async function startRepairJob(payload: StartRepairJobRequest): Promise<JobResponse> {
  return authedRequest<JobResponse>('POST', '/api/v1/repairs/jobs', payload);
}

export async function listRepairs(projectId: string): Promise<RepairRunResponse[]> {
  return authedRequest<RepairRunResponse[]>('GET', `/api/v1/repairs?projectId=${encodeURIComponent(projectId)}`);
}

export async function getRepair(repairId: string): Promise<RepairRunResponse> {
  return authedRequest<RepairRunResponse>('GET', `/api/v1/repairs/${encodeURIComponent(repairId)}`);
}

export async function applyRepair(repairId: string, payload: ApplyRepairRequest): Promise<ApplyRepairResponse> {
  return authedRequest<ApplyRepairResponse>('POST', `/api/v1/repairs/${encodeURIComponent(repairId)}/apply`, payload);
}

export async function discardRepair(repairId: string): Promise<RepairRunResponse> {
  return authedRequest<RepairRunResponse>('POST', `/api/v1/repairs/${encodeURIComponent(repairId)}/discard`);
}

export async function rollbackRuleVersion(
  sourceId: string,
  versionId: string,
  payload: RollbackRuleVersionRequest,
): Promise<RollbackVersionResponse> {
  return authedRequest<RollbackVersionResponse>(
    'POST',
    `/api/v1/sources/${encodeURIComponent(sourceId)}/versions/${encodeURIComponent(versionId)}/rollback`,
    payload,
  );
}

export async function listModelCalls(projectId: string): Promise<ModelCallHistoryResponse> {
  return authedRequest<ModelCallHistoryResponse>(
    'GET',
    `/api/v1/projects/${encodeURIComponent(projectId)}/model-calls`,
  );
}

export async function previewSubmissionPackage(
  sourceId: string,
  payload: PreviewSubmissionPackageRequest,
): Promise<PreviewSubmissionPackageResponse> {
  return authedRequest<PreviewSubmissionPackageResponse>(
    'POST',
    `/api/v1/sources/${encodeURIComponent(sourceId)}/submission-package/preview`,
    payload,
  );
}

export async function generateSubmissionPackage(
  sourceId: string,
  payload: GenerateSubmissionPackageRequest,
): Promise<SubmissionPackageResponse> {
  return authedRequest<SubmissionPackageResponse>(
    'POST',
    `/api/v1/sources/${encodeURIComponent(sourceId)}/submission-package`,
    payload,
  );
}

export async function previewCommunityImport(
  payload: CommunityImportPreviewRequest,
): Promise<CommunityImportPreviewResponse> {
  return authedRequest<CommunityImportPreviewResponse>('POST', '/api/v1/community/import/preview', payload);
}

export async function importCommunitySource(payload: CommunityImportConfirmRequest): Promise<ProjectDetailResponse> {
  return authedRequest<ProjectDetailResponse>('POST', '/api/v1/community/import', payload);
}

export async function previewCommunityImportFile(
  payload: CommunityImportFilePreviewRequest,
): Promise<CommunityImportPreviewResponse> {
  return authedRequest<CommunityImportPreviewResponse>('POST', '/api/v1/community/import-file/preview', payload);
}

export async function importCommunityFile(
  payload: CommunityImportFileConfirmRequest,
): Promise<ProjectDetailResponse> {
  return authedRequest<ProjectDetailResponse>('POST', '/api/v1/community/import-file', payload);
}

export async function compareCommunityUpdate(
  projectId: string,
  payload: CommunityUpdateCompareRequest,
): Promise<CommunityUpdateCompareResponse> {
  return authedRequest<CommunityUpdateCompareResponse>(
    'POST',
    `/api/v1/projects/${encodeURIComponent(projectId)}/community-update/compare`,
    payload,
  );
}

export interface SubscribeJobEventsOptions {
  lastEventId?: number;
  signal?: AbortSignal;
  onEvent: (event: JobEventDto) => void;
  onComplete?: () => void;
  onError?: (err: unknown) => void;
}

export async function subscribeJobEvents(jobId: string, options: SubscribeJobEventsOptions): Promise<void> {
  if (!inMemoryToken) {
    throw new ApiClientError(401, 'NO_SESSION', 'Session token is not initialized.');
  }
  const cleanBase = inMemoryBaseUrl.replace(/\/$/, '');
  const headers: Record<string, string> = {
    Authorization: `Bearer ${inMemoryToken}`,
    Accept: 'text/event-stream',
  };
  if (options.lastEventId !== undefined && options.lastEventId > 0) {
    headers['Last-Event-ID'] = String(options.lastEventId);
  }
  const afterQuery = options.lastEventId && options.lastEventId > 0 ? `?afterSeq=${options.lastEventId}` : '';
  const resp = await fetch(`${cleanBase}/api/v1/jobs/${encodeURIComponent(jobId)}/events${afterQuery}`, {
    method: 'GET',
    headers,
    signal: options.signal,
  });
  if (!resp.ok) {
    await parseError(resp);
  }
  const reader = resp.body?.getReader();
  if (!reader) {
    options.onComplete?.();
    return;
  }
  const decoder = new TextDecoder('utf-8');
  let buffer = '';
  try {
    while (true) {
      const { value, done } = await reader.read();
      if (done) break;
      buffer += decoder.decode(value, { stream: true });
      const normalized = buffer.replace(/\r\n/g, '\n');
      const blocks = normalized.split('\n\n');
      buffer = blocks.pop() ?? '';
      for (const block of blocks) {
        if (!block.trim() || block.trim().startsWith(':')) continue;
        const dataLines: string[] = [];
        for (const line of block.split('\n')) {
          if (line.startsWith('data:')) {
            dataLines.push(line.slice(5).trimStart());
          }
        }
        if (dataLines.length > 0) {
          const parsed = JSON.parse(dataLines.join('\n')) as JobEventDto;
          options.onEvent(parsed);
        }
      }
    }
    options.onComplete?.();
  } catch (err) {
    if ((err as { name?: string })?.name === 'AbortError') return;
    options.onError?.(err);
  } finally {
    try {
      await reader.cancel();
    } catch {
      // ignore reader cleanup error
    }
  }
}

export type LegadoImportPreviewRequest = components['schemas']['LegadoImportPreviewRequest'];
export type LegadoImportPreviewResponse = components['schemas']['LegadoImportPreviewResponse'];
export type LegadoImportCreateRequest = components['schemas']['LegadoImportCreateRequest'];
export type LegadoImportCreateResponse = components['schemas']['LegadoImportCreateResponse'];

export async function previewLegadoImport(
  payload: LegadoImportPreviewRequest,
): Promise<LegadoImportPreviewResponse> {
  return authedRequest<LegadoImportPreviewResponse>('POST', '/api/v1/legado/import/preview', payload);
}

export async function importLegadoProject(
  payload: LegadoImportCreateRequest,
): Promise<LegadoImportCreateResponse> {
  return authedRequest<LegadoImportCreateResponse>('POST', '/api/v1/legado/import', payload);
}
