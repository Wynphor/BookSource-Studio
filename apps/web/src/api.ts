export type StageName = 'search' | 'detail' | 'toc' | 'content' | 'explore';

export interface SnapshotInfo {
  id: string;
  stage: string;
  pageIndex: number;
  pageUrl: string;
  finalUrl: string;
  requestMethod: string;
  charset: string;
  fetchMode: string;
  sampleFormat: string;
  sha256: string;
  byteSize: number;
  createdAt: string;
}

export interface ProjectSummary {
  id: string;
  name: string;
  baseUrl: string;
  hasSpec: boolean;
  lastKeyword: string;
  lastTestOk: boolean | null;
  readerTestOk: boolean | null;
  stageCounts: Record<string, number>;
  createdAt: string;
  updatedAt: string;
}

export interface DiagnosticItem {
  code: string;
  fieldPath?: string;
  severity?: string;
  message: string;
}

export interface EvalGate {
  id: string;
  label: string;
  ok: boolean;
  detail: string;
}

export interface EvalChecklistItem {
  id: string;
  label: string;
  status: 'pass' | 'warn' | 'info';
  detail: string;
}

export interface CrossCheckStep {
  id: string;
  label: string;
  status: 'pass' | 'fail' | 'skip';
  latencyMs: number;
  error?: string | null;
  bookUrl?: string;
  bookTitle?: string;
  chapterCount?: number;
  bodyChars?: number;
  bodySnippet?: string;
  categoryTitle?: string;
  url?: string;
  matchCount?: number;
  sampleTitles?: string[];
  newBookCount?: number;
}

export interface CrossCheckResult {
  ok: boolean;
  executedCount: number;
  passedCount: number;
  failedCount: number;
  skippedCount: number;
  totalLatencyMs: number;
  error?: string;
  steps: CrossCheckStep[];
}

export interface EvalResult {
  ok: boolean;
  score: number;
  schemaValid: boolean;
  schemaErrors: DiagnosticItem[];
  adapterOk: boolean;
  adapterErrors: DiagnosticItem[];
  adapterWarnings?: DiagnosticItem[];
  qualityWarnings?: DiagnosticItem[];
  gates?: EvalGate[];
  checklist?: EvalChecklistItem[];
  chainOk: boolean;
  chainResult: {
    ok: boolean;
    stages?: Record<string, {
      ok: boolean;
      matchCount: number;
      extracted: any;
      diagnostics: DiagnosticItem[];
      pagination?: {
        pagesMerged: number;
        stopReason: string;
        fullChapterVerified: boolean;
      };
      tocPagination?: {
        pagesMerged: number;
        totalUniqueChapters: number;
        duplicateChaptersRemoved: number;
        stopReason: string;
      };
    }>;
    diagnostics?: DiagnosticItem[];
  } | null;
  exploreResult?: {
    ok: boolean;
    matchCount: number;
    extracted: any[];
    diagnostics: DiagnosticItem[];
  } | null;
  stageSummaries: Record<string, {
    ok: boolean;
    matchCount: number;
    diagnostics: DiagnosticItem[];
    preview?: any;
  }>;
}

export interface ReaderVerifyStep {
  step: string;
  ok: boolean;
  latencyMs: number;
  preview: any;
  error: string | null;
}

export interface ReaderVerifyResult {
  ok: boolean;
  sourceUrl?: string;
  keyword?: string;
  steps: ReaderVerifyStep[];
  error?: string;
}

export interface ProjectDetail {
  id: string;
  name: string;
  baseUrl: string;
  spec: Record<string, any> | null;
  lastKeyword: string;
  lastTest: EvalResult | null;
  readerTest: ReaderVerifyResult | null;
  snapshots: SnapshotInfo[];
  createdAt: string;
  updatedAt: string;
}

export interface SettingsData {
  ai: {
    baseUrl: string;
    apiKey?: string;
    hasApiKey?: boolean;
    apiKeyPreview?: string;
    model: string;
    timeoutSeconds: number;
  };
  reader: {
    baseUrl: string;
    timeoutSeconds: number;
  };
  legado: {
    webUrl: string;
    token?: string;
    hasToken?: boolean;
    tokenPreview?: string;
    timeoutSeconds: number;
  };
}

export interface LegadoSharePayload {
  minifiedBytes: number;
  offlineQrMaxBytes: number;
  offlineQrReady: boolean;
  offlineQrSvg: string | null;
  minifiedJson: string;
  lanIpCandidates: string[];
  selectedLanIp: string;
  lanListening: boolean;
  lanJsonUrl: string;
  legadoImportUrl: string;
  lanUrlQrSvg: string;
  legadoImportQrSvg: string;
  recommendedMode: 'offline_qr' | 'lan_url_qr';
}

export interface PushLegadoResult {
  ok: boolean;
  latencyMs?: number;
  sourceName?: string;
  error?: string | null;
}

export interface RoundTrace {
  round: number;
  source: string;
  ok: boolean;
  score: number;
  summary: string;
  notes?: string[];
  schemaErrors: DiagnosticItem[];
  adapterErrors: DiagnosticItem[];
  stageSummaries?: Record<string, { ok: boolean; matchCount: number }>;
}

export interface PreflightIssue {
  code: string;
  severity: 'error' | 'warning';
  message: string;
}

export interface PreflightSiteResult {
  url: string;
  normalizedUrl: string;
  finalUrl: string;
  title: string;
  statusCode: number | null;
  charset: string | null;
  latencyMs: number;
  searchMode: 'form' | 'js_inline' | 'js_external' | 'none';
  searchEndpoint: string | null;
  exploreCount: number;
  sampleBookUrl: string | null;
  sampleChapterUrl: string | null;
  proseChars: number | null;
  obfuscationRatio: number | null;
  issues: PreflightIssue[];
  verdict: 'recommended' | 'caution' | 'reject';
  verdictLabel: string;
  reason: string;
}

export interface PreflightBatchResult {
  total: number;
  recommended: number;
  caution: number;
  reject: number;
  results: PreflightSiteResult[];
}

async function req<T>(path: string, init?: RequestInit): Promise<T> {
  const res = await fetch(path, {
    ...init,
    headers: {
      'Content-Type': 'application/json',
      ...(init?.headers ?? {}),
    },
  });
  const text = await res.text();
  let data: any = null;
  try {
    data = text ? JSON.parse(text) : null;
  } catch {
    data = { detail: text };
  }
  if (!res.ok) {
    const msg =
      data?.detail ||
      (Array.isArray(data?.diagnostics) ? data.diagnostics.map((d: any) => d.message).join('；') : '') ||
      `HTTP ${res.status}`;
    throw new Error(String(msg));
  }
  return data as T;
}

export const api = {
  health: () =>
    req<{ ok: boolean; aiConfigured: boolean; legadoConfigured: boolean; lanListening: boolean; readerUrl: string }>(
      '/api/health',
    ),
  getSettings: () => req<SettingsData>('/api/settings'),
  saveSettings: (body: { ai?: Record<string, any>; reader?: Record<string, any>; legado?: Record<string, any> }) =>
    req<SettingsData>('/api/settings', { method: 'PUT', body: JSON.stringify(body) }),
  testAi: (body: Record<string, any>) =>
    req<{ ok: boolean; modelCount?: number; models?: string[]; error?: string }>('/api/settings/test-ai', {
      method: 'POST',
      body: JSON.stringify(body),
    }),
  testReader: (baseUrl: string) =>
    req<{ ok: boolean; latencyMs?: number; sourceCount?: number; error?: string }>('/api/settings/test-reader', {
      method: 'POST',
      body: JSON.stringify({ baseUrl }),
    }),
  testLegado: (body: { webUrl: string; token?: string }) =>
    req<{ ok: boolean; latencyMs?: number; sourceCount?: number; error?: string }>('/api/settings/test-legado', {
      method: 'POST',
      body: JSON.stringify(body),
    }),

  listProjects: () => req<ProjectSummary[]>('/api/projects'),
  createProject: (body: { name: string; baseUrl: string; lastKeyword?: string }) =>
    req<ProjectDetail>('/api/projects', { method: 'POST', body: JSON.stringify(body) }),
  getProject: (id: string) => req<ProjectDetail>(`/api/projects/${id}`),
  updateProject: (id: string, body: { name?: string; baseUrl?: string; lastKeyword?: string; spec?: any }) =>
    req<ProjectDetail>(`/api/projects/${id}`, { method: 'PUT', body: JSON.stringify(body) }),
  deleteProject: (id: string) => req<{ ok: boolean }>(`/api/projects/${id}`, { method: 'DELETE' }),

  importLegado: (body: { rawJson: string; index?: number; projectName?: string; createProject?: boolean }) =>
    req<{ importResult: any; project: ProjectDetail | null }>('/api/projects/import-legado', {
      method: 'POST',
      body: JSON.stringify(body),
    }),

  fetchStage: (
    id: string,
    body: {
      stage: StageName;
      pageUrl: string;
      pageIndex?: number;
      mode?: 'auto' | 'http' | 'browser';
      method?: 'GET' | 'POST';
      charset?: 'auto' | 'utf-8' | 'gbk';
      html?: string;
    },
  ) => req<{ snapshot: SnapshotInfo; notes: string[]; project: ProjectDetail }>(`/api/projects/${id}/fetch`, {
    method: 'POST',
    body: JSON.stringify(body),
  }),

  autoCrawl: (id: string, body: { baseUrl?: string; keyword?: string; bookUrl?: string; mode?: 'auto' | 'http' | 'browser' }) =>
    req<{ saved: SnapshotInfo[]; notes: string[]; project: ProjectDetail }>(`/api/projects/${id}/auto-crawl`, {
      method: 'POST',
      body: JSON.stringify(body),
    }),

  openBrowser: (id: string, url?: string) =>
    req<{ ok: boolean; savedCookies: number }>(`/api/projects/${id}/browser/open`, {
      method: 'POST',
      body: JSON.stringify({ url }),
    }),

  testProject: (id: string, body: { keyword?: string; spec?: any }) =>
    req<EvalResult>(`/api/projects/${id}/test`, { method: 'POST', body: JSON.stringify(body) }),

  crossCheck: (id: string, body?: { spec?: any; timeoutSeconds?: number }) =>
    req<CrossCheckResult>(`/api/projects/${id}/cross-check`, {
      method: 'POST',
      body: JSON.stringify(body ?? {}),
    }),

  generate: (id: string, body: { keyword?: string; instruction?: string; useAi: boolean; maxRounds?: number }) =>
    req<{ spec: Record<string, any> | null; eval: EvalResult | null; rounds: RoundTrace[]; usedAi: boolean; project: ProjectDetail }>(
      `/api/projects/${id}/generate`,
      { method: 'POST', body: JSON.stringify(body) },
    ),

  repair: (id: string, body: { keyword?: string; instruction: string; maxRounds?: number }) =>
    req<{ spec: Record<string, any> | null; eval: EvalResult | null; rounds: RoundTrace[]; project: ProjectDetail }>(
      `/api/projects/${id}/repair`,
      { method: 'POST', body: JSON.stringify(body) },
    ),

  exportLegado: (id: string) =>
    req<{ ok: boolean; filename: string; content: string; sha256: string; warnings: DiagnosticItem[] }>(
      `/api/projects/${id}/export/legado`,
    ),

  getLegadoShare: (id: string, lanIp?: string) =>
    req<LegadoSharePayload>(
      `/api/projects/${id}/share/legado${lanIp ? `?lanIp=${encodeURIComponent(lanIp)}` : ''}`,
    ),

  pushToLegado: (id: string, body?: { webUrl?: string; token?: string }) =>
    req<PushLegadoResult>(`/api/projects/${id}/push-legado`, {
      method: 'POST',
      body: JSON.stringify(body ?? {}),
    }),

  verifyReader: (id: string, body: { keyword?: string; readerUrl?: string; keepInReader?: boolean; chapterIndex?: number }) =>
    req<ReaderVerifyResult>(`/api/projects/${id}/verify-reader`, {
      method: 'POST',
      body: JSON.stringify(body),
    }),

  preflightSites: (body: { urls: string[]; deepSample?: boolean; timeoutSeconds?: number }) =>
    req<PreflightBatchResult>('/api/preflight', {
      method: 'POST',
      body: JSON.stringify(body),
    }),
};
