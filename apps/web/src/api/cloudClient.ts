import type { components } from '@contracts/generated/cloud-openapi';

type Schema = components['schemas'];
export type CloudLoginInput = Schema['AuthLoginRequest'];
export type CloudRegistration = Schema['AuthRegisterRequest'];
export type CloudSessionResponse = Schema['AuthSessionResponse'];
export type CloudAccount = Schema['UserProfileResponse'];
export type CloudProjectDetail = Schema['CloudProjectDetailResponse'];
export type CloudProjectSummary = Schema['CloudProjectSummary'];
export type CloudProjectCreate = Schema['CreateCloudProjectRequest'];
export type CloudProjectUpdate = Schema['UpdateCloudProjectRequest'];
export type CloudRuleVersion = Schema['CloudRuleVersionSummary'];
export type CloudChainAssertions = Schema['ChainAssertions'];
export type CloudChainJobRequest = Schema['StartChainTestJobRequest'];
export type CloudJob = Schema['CloudJobResponse'];
export type CloudTestRun = Schema['CloudTestRunResponse'];
export type CloudSnapshot = Schema['CloudSnapshotSummary'];
export type CloudProjectPackage = Schema['ProjectPackageV1'];
export type CloudPackageImportPreview = Schema['ImportPreviewResponse'];
export type CloudPackageImportSource = Pick<Schema['ProjectPackageImportPreviewRequest'], 'uploadId' | 'importKey'>;
export type CloudPackageSyncPreview = Schema['PackageSyncPreviewResponse'];
export type CloudPackageSyncChanges = Schema['PackageSyncChanges'];

export class CloudApiError extends Error {
  constructor(readonly status: number, readonly code: string, message: string) {
    super(message);
  }
}

function cloudBaseUrl(address: string): string {
  if (!address.trim()) throw new CloudApiError(0, 'CLOUD_ADDRESS_REQUIRED', '请填写云端 API 地址。');
  let url: URL;
  try {
    url = new URL(address.trim());
  } catch {
    throw new CloudApiError(0, 'CLOUD_ADDRESS_INVALID', '请输入完整的云端 API 地址。');
  }
  const loopback = ['localhost', '127.0.0.1', '[::1]'].includes(url.hostname);
  if ((url.protocol !== 'https:' && !(url.protocol === 'http:' && loopback))
    || url.username || url.password || url.search || url.hash) {
    throw new CloudApiError(0, 'CLOUD_ADDRESS_INVALID', '请使用 HTTPS 地址。本机测试可使用回环 HTTP 地址。');
  }
  return url.href.replace(/\/+$/, '');
}

export function createCloudClient(address: string, session?: { token: string; onInvalid: (error: CloudApiError) => void }) {
  const baseUrl = cloudBaseUrl(address);
  const lifetime = new AbortController();

  async function request<T>(
    method: string, path: string, body?: unknown, signal?: AbortSignal, revoke = false,
  ): Promise<T> {
    const headers: Record<string, string> = { Accept: 'application/json' };
    if (session) headers.Authorization = `Bearer ${session.token}`;
    if (body !== undefined) headers['Content-Type'] = 'application/json';
    const signals = [AbortSignal.timeout(10000)];
    if (!revoke) signals.push(lifetime.signal);
    if (signal) signals.push(signal);
    let response: Response;
    try {
      response = await fetch(`${baseUrl}/api/v1${path}`, {
        method,
        headers,
        body: body === undefined ? undefined : JSON.stringify(body),
        signal: AbortSignal.any(signals),
        credentials: 'omit',
        cache: 'no-store',
        redirect: 'error',
      });
    } catch (error) {
      if ((!revoke && lifetime.signal.aborted) || signal?.aborted) throw error;
      throw new CloudApiError(0, 'CLOUD_UNREACHABLE', '无法连接云端。请检查 API 地址、服务状态和服务端允许的网页来源，再重试。');
    }
    if (!response.ok) {
      const data = await response.json().catch(() => null) as { error?: { code?: string; message?: string } } | null;
      const error = new CloudApiError(response.status, data?.error?.code ?? `HTTP_${response.status}`,
        data?.error?.message ?? `云端请求失败（HTTP ${response.status}）。`);
      if (!revoke && !lifetime.signal.aborted && (response.status === 401 || error.code === 'USER_DISABLED')) {
        session?.onInvalid(error);
      }
      throw error;
    }
    if (response.status === 204) return undefined as T;
    try {
      return await response.json() as T;
    } catch (error) {
      if (lifetime.signal.aborted || signal?.aborted) throw error;
      throw new CloudApiError(response.status, 'CLOUD_RESPONSE_INVALID', '服务未返回有效的云端 API 响应，请检查地址。');
    }
  }

  return {
    baseUrl,
    close: () => lifetime.abort(),
    async checkConnection(signal?: AbortSignal) {
      const health = await request<Schema['CloudHealthResponse']>('GET', '/system/health', undefined, signal);
      if (health?.mode !== 'cloud' || health.apiVersion !== '1' || health.status !== 'ok') {
        throw new CloudApiError(0, 'CLOUD_SERVICE_MISMATCH', '该地址没有提供可用的 BookSource Studio 云端 API。');
      }
    },
    register: (input: CloudRegistration, signal?: AbortSignal) =>
      request<CloudAccount>('POST', '/auth/register', input, signal),
    login: (input: CloudLoginInput, signal?: AbortSignal) =>
      request<CloudSessionResponse>('POST', '/auth/login', input, signal),
    me: (signal?: AbortSignal) => request<CloudAccount>('GET', '/auth/me', undefined, signal),
    logout: () => request<void>('POST', '/auth/logout', undefined, undefined, true),
    listProjects: () => request<CloudProjectSummary[]>('GET', '/projects'),
    createProject: (input: CloudProjectCreate) => request<CloudProjectDetail>('POST', '/projects', input),
    getProject: (id: string) => request<CloudProjectDetail>('GET', `/projects/${encodeURIComponent(id)}`),
    updateProject: (id: string, input: CloudProjectUpdate) =>
      request<CloudProjectDetail>('PATCH', `/projects/${encodeURIComponent(id)}`, input),
    listVersions: (sourceId: string, signal?: AbortSignal) =>
      request<CloudRuleVersion[]>('GET', `/sources/${encodeURIComponent(sourceId)}/versions`, undefined, signal),
    startChainTest: (input: CloudChainJobRequest, signal?: AbortSignal) =>
      request<CloudJob>('POST', '/tests/jobs', input, signal),
    listJobs: (projectId: string, signal?: AbortSignal) =>
      request<CloudJob[]>('GET', `/jobs?${new URLSearchParams({ projectId })}`, undefined, signal),
    getJob: (jobId: string, signal?: AbortSignal) =>
      request<CloudJob>('GET', `/jobs/${encodeURIComponent(jobId)}`, undefined, signal),
    cancelJob: (jobId: string, signal?: AbortSignal) =>
      request<CloudJob>('POST', `/jobs/${encodeURIComponent(jobId)}/cancel`, undefined, signal),
    getTestRun: (testRunId: string, signal?: AbortSignal) =>
      request<CloudTestRun>('GET', `/tests/runs/${encodeURIComponent(testRunId)}`, undefined, signal),
    uploadPackage: (projectPackage: Record<string, unknown>, signal?: AbortSignal) =>
      request<Schema['ImportUploadResponse']>('POST', '/import/uploads', { package: projectPackage }, signal),
    previewPackageImport: (input: CloudPackageImportSource, signal?: AbortSignal) =>
      request<CloudPackageImportPreview>('POST', '/import/package/preview', input, signal),
    confirmPackageImport: (input: CloudPackageImportSource & { previewToken: string }, signal?: AbortSignal) =>
      request<Schema['ImportConfirmResponse']>('POST', '/import/package/confirm', input, signal),
    previewPackageSync: (id: string, uploadId: string, signal?: AbortSignal) =>
      request<CloudPackageSyncPreview>('POST', `/projects/${encodeURIComponent(id)}/package/sync/preview`, { uploadId }, signal),
    confirmPackageSync: (id: string, input: Schema['PackageSyncConfirmRequest'], signal?: AbortSignal) =>
      request<Schema['PackageSyncConfirmResponse']>('POST', `/projects/${encodeURIComponent(id)}/package/sync/confirm`, input, signal),
    listPackageSamples: (id: string, signal?: AbortSignal) =>
      request<CloudSnapshot[]>('GET', `/projects/${encodeURIComponent(id)}/package/samples`, undefined, signal),
    exportPackage: (id: string, input: Schema['ProjectPackageExportRequest'], signal?: AbortSignal) =>
      request<CloudProjectPackage>('POST', `/projects/${encodeURIComponent(id)}/package/export`, input, signal),
  };
}

export type CloudClient = ReturnType<typeof createCloudClient>;
