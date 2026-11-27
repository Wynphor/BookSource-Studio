import { getInMemorySession } from '../api/client';

export const MAX_COMMUNITY_INDEX_BYTES = 1024 * 1024;
export const MAX_COMMUNITY_FILE_BYTES = 256 * 1024;

const SHA256_RE = /^[a-f0-9]{64}$/;
const ENTRY_ID_RE = /^[a-z0-9][a-z0-9-]{2,63}$/;

export interface CommunityFileRef {
  path: string;
  sha256: string;
  byteSize: number;
}

export interface CommunityTargetArtifact {
  adapterId: string;
  adapterDisplayName: string;
  adapterVersion: string;
  targetVersion: string;
  compatibilityStatus: 'fixture-verified' | 'device-verified' | 'unverified-on-device' | string;
  evidenceType: 'controlled-fixture' | 'local-mock' | 'real-reader' | string;
  filename: string;
  path: string;
  sha256: string;
  byteSize: number;
  warnings: Array<{ severity: string; category: string; code: string; message: string; fieldPath: string }>;
  unavailableReason?: string;
}

export interface CommunityStageEvidence {
  ok: boolean;
  matchCount: number;
  sampleSha256: string;
  sampleByteSize: number;
  inputKind: string;
}

export interface CommunityTestEvidence {
  evidenceType: string;
  verifiedAt: string;
  sourceVersionNumber: number;
  allStagesPassed: boolean;
  stages: Record<string, CommunityStageEvidence>;
  assertionTypes: string[];
  samplesFingerprint: string;
  specSha256: string;
}

export interface CommunityRevisionRef {
  revision: number;
  changeSummary: string;
  specSha256: string;
  manifestPath: string;
  manifestSha256: string;
  sourcePath: string;
  sourceFileSha256: string;
  verifiedAt: string;
}

export interface CommunityIndexEntry {
  id: string;
  revision: number;
  kind: string;
  name: string;
  baseUrl: string;
  contributor: string;
  license: string;
  changeSummary: string;
  summary: string;
  specSha256: string;
  adapters: string[];
  source: {
    siteName: string;
    baseUrl: string;
    originType: string;
    sourceSpecId: string;
  };
  sourceFile: CommunityFileRef;
  manifestFile: CommunityFileRef;
  importBundleFile: CommunityFileRef;
  targets: CommunityTargetArtifact[];
  testEvidence: CommunityTestEvidence;
  revisions: CommunityRevisionRef[];
}

export interface TakedownRecord {
  id: string;
  lastRevision: number;
  reason: string;
  reference: string;
  delistedAt: string;
}

export interface CatalogEntryView {
  entry: CommunityIndexEntry;
  corrupted: boolean;
  corruptionReasons: string[];
}

export interface LoadedCommunityCatalog {
  indexVersion: number;
  catalogSha256: string;
  entries: CatalogEntryView[];
  takedowns: TakedownRecord[];
}

export function isSameOriginEngineMode(): boolean {
  return Boolean(getInMemorySession().token) || isServedByLocalEngine();
}

export function isServedByLocalEngine(): boolean {
  if (typeof document === 'undefined') return false;
  return Boolean(document.querySelector('meta[name="booksource-engine-mode"][content="same-origin"]'));
}

export function getCommunityBaseUrl(): URL {
  return new URL('community/', document.baseURI);
}

export function validateSafeCommunityPath(relPath: unknown, communityBaseUrl = getCommunityBaseUrl()): string {
  if (typeof relPath !== 'string' || !relPath.trim()) {
    throw new Error('社区文件路径为空');
  }
  const clean = relPath.trim();
  if (clean.startsWith('/') || clean.startsWith('\\') || clean.includes('\\')) {
    throw new Error(`非法绝对或反斜杠路径: ${clean}`);
  }
  if (/^[a-zA-Z][a-zA-Z0-9+.-]*:/.test(clean)) {
    throw new Error(`禁止携带协议前缀的跨源路径: ${clean}`);
  }
  if (clean.includes('?') || clean.includes('#') || /%2e|%2f|%5c/i.test(clean)) {
    throw new Error(`路径包含不允许的查询参数或编码穿越字符: ${clean}`);
  }
  const segments = clean.split('/');
  if (segments.some((s) => !s || s === '.' || s === '..')) {
    throw new Error(`路径存在目录穿越片段: ${clean}`);
  }
  if (!clean.startsWith('sources/') && !clean.startsWith('downloads/') && !clean.startsWith('packages/')) {
    throw new Error(`路径超出社区静态目录范围 (sources/、downloads/ 或 packages/): ${clean}`);
  }
  const resolved = new URL(clean, communityBaseUrl);
  if (resolved.origin !== communityBaseUrl.origin || !resolved.pathname.startsWith(communityBaseUrl.pathname)) {
    throw new Error(`路径越界至社区根目录之外: ${resolved.toString()}`);
  }
  return resolved.toString();
}

const SHA256_K = new Uint32Array([
  0x428a2f98, 0x71374491, 0xb5c0fbcf, 0xe9b5dba5, 0x3956c25b, 0x59f111f1, 0x923f82a4, 0xab1c5ed5,
  0xd807aa98, 0x12835b01, 0x243185be, 0x550c7dc3, 0x72be5d74, 0x80deb1fe, 0x9bdc06a7, 0xc19bf174,
  0xe49b69c1, 0xefbe4786, 0x0fc19dc6, 0x240ca1cc, 0x2de92c6f, 0x4a7484aa, 0x5cb0a9dc, 0x76f988da,
  0x983e5152, 0xa831c66d, 0xb00327c8, 0xbf597fc7, 0xc6e00bf3, 0xd5a79147, 0x06ca6351, 0x14292967,
  0x27b70a85, 0x2e1b2138, 0x4d2c6dfc, 0x53380d13, 0x650a7354, 0x766a0abb, 0x81c2c92e, 0x92722c85,
  0xa2bfe8a1, 0xa81a664b, 0xc24b8b70, 0xc76c51a3, 0xd192e819, 0xd6990624, 0xf40e3585, 0x106aa070,
  0x19a4c116, 0x1e376c08, 0x2748774c, 0x34b0bcb5, 0x391c0cb3, 0x4ed8aa4a, 0x5b9cca4f, 0x682e6ff3,
  0x748f82ee, 0x78a5636f, 0x84c87814, 0x8cc70208, 0x90befffa, 0xa4506ceb, 0xbef9a3f7, 0xc67178f2,
]);

function sha256FallbackHex(bytes: Uint8Array): string {
  const h = new Uint32Array([
    0x6a09e667, 0xbb67ae85, 0x3c6ef372, 0xa54ff53a,
    0x510e527f, 0x9b05688c, 0x1f83d9ab, 0x5be0cd19,
  ]);
  const bitLen = bytes.length * 8;
  const paddedLen = Math.ceil((bytes.length + 9) / 64) * 64;
  const padded = new Uint8Array(paddedLen);
  padded.set(bytes);
  padded[bytes.length] = 0x80;
  const view = new DataView(padded.buffer);
  view.setUint32(paddedLen - 8, Math.floor(bitLen / 0x100000000), false);
  view.setUint32(paddedLen - 4, bitLen >>> 0, false);

  const w = new Uint32Array(64);
  for (let offset = 0; offset < paddedLen; offset += 64) {
    for (let i = 0; i < 16; i += 1) {
      w[i] = view.getUint32(offset + i * 4, false);
    }
    for (let i = 16; i < 64; i += 1) {
      const s0 = ((w[i - 15]! >>> 7) | (w[i - 15]! << 25)) ^ ((w[i - 15]! >>> 18) | (w[i - 15]! << 14)) ^ (w[i - 15]! >>> 3);
      const s1 = ((w[i - 2]! >>> 17) | (w[i - 2]! << 15)) ^ ((w[i - 2]! >>> 19) | (w[i - 2]! << 13)) ^ (w[i - 2]! >>> 10);
      w[i] = (w[i - 16]! + s0 + w[i - 7]! + s1) >>> 0;
    }
    let [a, b, c, d, e, f, g, hh] = [h[0]!, h[1]!, h[2]!, h[3]!, h[4]!, h[5]!, h[6]!, h[7]!];
    for (let i = 0; i < 64; i += 1) {
      const S1 = ((e >>> 6) | (e << 26)) ^ ((e >>> 11) | (e << 21)) ^ ((e >>> 25) | (e << 7));
      const ch = (e & f) ^ (~e & g);
      const temp1 = (hh + S1 + ch + SHA256_K[i]! + w[i]!) >>> 0;
      const S0 = ((a >>> 2) | (a << 30)) ^ ((a >>> 13) | (a << 19)) ^ ((a >>> 22) | (a << 10));
      const maj = (a & b) ^ (a & c) ^ (b & c);
      const temp2 = (S0 + maj) >>> 0;
      hh = g;
      g = f;
      f = e;
      e = (d + temp1) >>> 0;
      d = c;
      c = b;
      b = a;
      a = (temp1 + temp2) >>> 0;
    }
    h[0] = (h[0]! + a) >>> 0;
    h[1] = (h[1]! + b) >>> 0;
    h[2] = (h[2]! + c) >>> 0;
    h[3] = (h[3]! + d) >>> 0;
    h[4] = (h[4]! + e) >>> 0;
    h[5] = (h[5]! + f) >>> 0;
    h[6] = (h[6]! + g) >>> 0;
    h[7] = (h[7]! + hh) >>> 0;
  }
  return Array.from(h)
    .map((val) => val.toString(16).padStart(8, '0'))
    .join('');
}

export async function sha256Hex(bytes: Uint8Array): Promise<string> {
  if (typeof crypto !== 'undefined' && crypto.subtle) {
    try {
      const copy = new Uint8Array(bytes.byteLength);
      copy.set(bytes);
      const buf = await crypto.subtle.digest('SHA-256', copy.buffer);
      return Array.from(new Uint8Array(buf))
        .map((b) => b.toString(16).padStart(2, '0'))
        .join('');
    } catch {
      return sha256FallbackHex(bytes);
    }
  }
  return sha256FallbackHex(bytes);
}

function validateFileRef(ref: unknown, label: string, reasons: string[]): CommunityFileRef | null {
  if (!ref || typeof ref !== 'object') {
    reasons.push(`${label} 缺失`);
    return null;
  }
  const obj = ref as Record<string, unknown>;
  try {
    validateSafeCommunityPath(obj.path);
  } catch (err) {
    reasons.push(`${label}.path 校验失败: ${err instanceof Error ? err.message : String(err)}`);
  }
  if (typeof obj.sha256 !== 'string' || !SHA256_RE.test(obj.sha256)) {
    reasons.push(`${label}.sha256 格式无效`);
  }
  if (typeof obj.byteSize !== 'number' || !Number.isInteger(obj.byteSize) || obj.byteSize <= 0 || obj.byteSize > MAX_COMMUNITY_FILE_BYTES) {
    reasons.push(`${label}.byteSize 超出允许范围`);
  }
  return reasons.length === 0 ? (obj as unknown as CommunityFileRef) : null;
}

function validateCatalogEntry(raw: unknown, idx: number): CatalogEntryView {
  const reasons: string[] = [];
  const obj = (raw && typeof raw === 'object' ? raw : {}) as Record<string, unknown>;

  if (typeof obj.id !== 'string' || !ENTRY_ID_RE.test(obj.id)) {
    reasons.push(`条目 #${idx + 1} id 格式无效`);
  }
  if (typeof obj.revision !== 'number' || !Number.isInteger(obj.revision) || obj.revision < 1) {
    reasons.push('revision 必须为正整数');
  }
  if (typeof obj.name !== 'string' || !obj.name.trim()) {
    reasons.push('name 缺失');
  }
  if (typeof obj.baseUrl !== 'string' || !obj.baseUrl.startsWith('https://')) {
    reasons.push('baseUrl 必须为 https:// 绝对地址');
  }
  if (typeof obj.license !== 'string' || !obj.license.trim()) {
    reasons.push('license 缺失');
  }
  if (typeof obj.specSha256 !== 'string' || !SHA256_RE.test(obj.specSha256)) {
    reasons.push('specSha256 格式无效');
  }
  validateFileRef(obj.sourceFile, 'sourceFile', reasons);
  validateFileRef(obj.manifestFile, 'manifestFile', reasons);
  validateFileRef(obj.importBundleFile, 'importBundleFile', reasons);

  const rawTargets = Array.isArray(obj.targets) ? obj.targets : [];
  if (rawTargets.length === 0) {
    reasons.push('targets 不能为空');
  }
  const validatedTargets: CommunityTargetArtifact[] = [];
  for (const rawTarget of rawTargets) {
    if (!rawTarget || typeof rawTarget !== 'object') {
      reasons.push('目标导出项结构无效');
      continue;
    }
    const t = { ...(rawTarget as Record<string, unknown>) } as unknown as CommunityTargetArtifact;
    const tReasons: string[] = [];
    try {
      validateSafeCommunityPath(t.path);
    } catch (err) {
      tReasons.push(err instanceof Error ? err.message : String(err));
    }
    if (typeof t.sha256 !== 'string' || !SHA256_RE.test(t.sha256)) {
      tReasons.push('目标文件 sha256 无效');
    }
    if (typeof t.byteSize !== 'number' || !Number.isInteger(t.byteSize) || t.byteSize <= 0 || t.byteSize > MAX_COMMUNITY_FILE_BYTES) {
      tReasons.push('目标文件大小超出允许范围');
    }
    if (tReasons.length > 0) {
      t.unavailableReason = tReasons.join('；');
      reasons.push(`目标 ${t.adapterId || 'unknown'}: ${t.unavailableReason}`);
    }
    validatedTargets.push(t);
  }

  const normalizedEntry: CommunityIndexEntry = {
    id: typeof obj.id === 'string' ? obj.id : `corrupted-${idx}`,
    revision: typeof obj.revision === 'number' ? obj.revision : 0,
    kind: typeof obj.kind === 'string' ? obj.kind : 'novel',
    name: typeof obj.name === 'string' ? obj.name : '(损坏条目)',
    baseUrl: typeof obj.baseUrl === 'string' ? obj.baseUrl : '',
    contributor: typeof obj.contributor === 'string' ? obj.contributor : '',
    license: typeof obj.license === 'string' ? obj.license : '',
    changeSummary: typeof obj.changeSummary === 'string' ? obj.changeSummary : '',
    summary: typeof obj.summary === 'string' ? obj.summary : '',
    specSha256: typeof obj.specSha256 === 'string' ? obj.specSha256 : '',
    adapters: Array.isArray(obj.adapters) ? obj.adapters.filter((a): a is string => typeof a === 'string') : [],
    source: (obj.source as CommunityIndexEntry['source']) ?? {
      siteName: '',
      baseUrl: '',
      originType: '',
      sourceSpecId: '',
    },
    sourceFile: (obj.sourceFile as CommunityFileRef) ?? { path: '', sha256: '', byteSize: 0 },
    manifestFile: (obj.manifestFile as CommunityFileRef) ?? { path: '', sha256: '', byteSize: 0 },
    importBundleFile: (obj.importBundleFile as CommunityFileRef) ?? { path: '', sha256: '', byteSize: 0 },
    targets: validatedTargets,
    testEvidence: (obj.testEvidence as CommunityTestEvidence) ?? {
      evidenceType: '',
      verifiedAt: '',
      sourceVersionNumber: 0,
      allStagesPassed: false,
      stages: {},
      assertionTypes: [],
      samplesFingerprint: '',
      specSha256: '',
    },
    revisions: Array.isArray(obj.revisions) ? (obj.revisions as CommunityRevisionRef[]) : [],
  };

  return {
    entry: normalizedEntry,
    corrupted: reasons.length > 0,
    corruptionReasons: reasons,
  };
}

export async function loadAndValidateCommunityIndex(): Promise<LoadedCommunityCatalog> {
  const indexUrl = new URL('community/index.json', document.baseURI).toString();
  const resp = await fetch(indexUrl, { cache: 'no-store' });
  if (!resp.ok) {
    throw new Error(`HTTP ${resp.status}`);
  }
  const buf = new Uint8Array(await resp.arrayBuffer());
  if (buf.byteLength === 0 || buf.byteLength > MAX_COMMUNITY_INDEX_BYTES) {
    throw new Error(`索引文件大小异常 (${buf.byteLength} 字节，上限 ${MAX_COMMUNITY_INDEX_BYTES} 字节)`);
  }
  const rawText = new TextDecoder('utf-8', { fatal: true }).decode(buf);
  const payload = JSON.parse(rawText) as Record<string, unknown>;
  if (!payload || typeof payload !== 'object' || payload.indexVersion !== 1 || !Array.isArray(payload.entries)) {
    throw new Error('社区索引结构无效（需要 indexVersion=1 与 entries 数组）');
  }

  const entries = payload.entries.map((item, idx) => validateCatalogEntry(item, idx));
  const takedowns = Array.isArray(payload.takedowns) ? (payload.takedowns as TakedownRecord[]) : [];
  return {
    indexVersion: 1,
    catalogSha256: typeof payload.catalogSha256 === 'string' ? payload.catalogSha256 : '',
    entries,
    takedowns,
  };
}

export async function fetchVerifiedCommunityFile<T = Record<string, unknown>>(
  fileRef: CommunityFileRef,
  maxBytes = MAX_COMMUNITY_FILE_BYTES,
): Promise<{ rawText: string; parsed: T; actualSha256: string; actualByteSize: number }> {
  const resolvedUrl = validateSafeCommunityPath(fileRef.path);
  const resp = await fetch(resolvedUrl, { cache: 'no-store' });
  if (!resp.ok) {
    throw new Error(`读取文件失败 (${resp.status}): ${fileRef.path}`);
  }
  const buf = new Uint8Array(await resp.arrayBuffer());
  if (buf.byteLength === 0 || buf.byteLength > maxBytes) {
    throw new Error(`文件体积超限 (${buf.byteLength} > ${maxBytes}): ${fileRef.path}`);
  }
  if (fileRef.byteSize > 0 && buf.byteLength !== fileRef.byteSize) {
    throw new Error(
      `文件大小校验失败 (${fileRef.path}): 预期 ${fileRef.byteSize} 字节，实际 ${buf.byteLength} 字节`,
    );
  }
  const actualSha = await sha256Hex(buf);
  if (actualSha !== fileRef.sha256.toLowerCase()) {
    throw new Error(
      `SHA-256 摘要校验失败 (${fileRef.path}): 预期 ${fileRef.sha256.slice(0, 12)}...，实际 ${actualSha.slice(0, 12)}...`,
    );
  }
  const rawText = new TextDecoder('utf-8', { fatal: true }).decode(buf);
  const parsed = JSON.parse(rawText) as T;
  return {
    rawText,
    parsed,
    actualSha256: actualSha,
    actualByteSize: buf.byteLength,
  };
}
