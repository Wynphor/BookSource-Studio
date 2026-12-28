<template>
  <section class="card" data-testid="community-view">
    <div style="display: flex; justify-content: space-between; align-items: center; flex-wrap: wrap; gap: 10px;">
      <div>
        <h2 style="margin: 0 0 4px 0;">公开书源社区目录（静态可离线浏览）</h2>
        <div style="font-size: 0.9em; color: #475569;">
          运行环境：
          <strong data-testid="community-engine-mode-badge">
            {{ sameOriginMode ? '本地同源工作台已连接（可直接预览导入与更新比对）' : '静态 Pages 模式（无需本地引擎即可浏览与下载）' }}
          </strong>
        </div>
      </div>
      <div style="display: flex; gap: 8px; flex-wrap: wrap;">
        <a
          v-if="!sameOriginMode"
          href="http://127.0.0.1:18420/#/workbench"
          data-testid="open-local-workbench-link"
        >
          打开本地同源工作台
        </a>
        <RouterLink v-else to="/workbench" data-testid="open-local-workbench-link">
          前往本地工作台
        </RouterLink>
        <button type="button" data-testid="community-reload-btn" @click="loadCatalog">
          刷新社区目录
        </button>
      </div>
    </div>

    <div
      style="display: grid; grid-template-columns: 2fr 1fr; gap: 10px; margin-top: 12px;"
      data-testid="community-filters"
    >
      <label>
        关键词检索（名称 / ID / 域名 / 贡献者 / 变更摘要）：
        <input
          v-model="searchQuery"
          type="text"
          style="width: 100%"
          placeholder="例如 fixture / 同页 / legado"
          data-testid="community-search-input"
        />
      </label>
      <label>
        按适配器筛选：
        <select v-model="selectedAdapterFilter" style="width: 100%" data-testid="community-adapter-filter">
          <option value="">全部适配器</option>
          <option v-for="ad in availableAdapters" :key="ad" :value="ad">
            {{ ad }}
          </option>
        </select>
      </label>
    </div>

    <p v-if="loading" data-testid="community-loading">正在加载并校验静态社区索引...</p>
    <p v-else-if="errorMsg" style="color: #b91c1c;" data-testid="community-error">{{ errorMsg }}</p>

    <div v-else style="margin-top: 10px;">
      <p>
        索引版本：<code>{{ indexVersion }}</code> ·
        目录条目数：<span data-testid="community-count">{{ entries.length }}</span> ·
        当前筛选命中：<strong data-testid="community-filtered-count">{{ filteredEntries.length }}</strong>
        <span v-if="takedowns.length > 0"> · 已下架记录：{{ takedowns.length }}</span>
      </p>

      <p v-if="actionNotice" style="color: #047857;" data-testid="community-action-notice">{{ actionNotice }}</p>
      <p v-if="actionError" style="color: #b91c1c;" data-testid="community-action-error">{{ actionError }}</p>

      <div v-if="filteredEntries.length === 0" class="card" data-testid="community-empty">
        未找到匹配当前检索条件或适配器筛选的社区书源。
      </div>

      <ul v-else class="community-list" style="list-style: none; padding: 0;">
        <li
          v-for="item in filteredEntries"
          :key="item.entry.id"
          class="card"
          data-testid="community-entry"
          :data-entry-id="item.entry.id"
        >
          <div style="display: flex; justify-content: space-between; align-items: start; flex-wrap: wrap; gap: 8px;">
            <div>
              <strong>{{ item.entry.name }}</strong>
              <span style="margin-left: 6px;">
                <code>{{ item.entry.id }}</code> · <code>r{{ item.entry.revision }}</code> ({{ item.entry.kind }})
              </span>
            </div>
            <div v-if="entryUpdateOrigin(item.entry)" style="color: #b45309; font-weight: 600;" :data-testid="`community-update-badge-${item.entry.id}`">
              发现社区更新：已导入 r{{ entryUpdateOrigin(item.entry)!.importedRevision }} → 社区 r{{ item.entry.revision }}
            </div>
          </div>

          <div
            v-if="isItemCorrupted(item)"
            class="card"
            style="background: #fef2f2; border-color: #fecaca; color: #991b1b; margin-top: 8px;"
            data-testid="community-entry-corrupted"
          >
            <strong>条目完整性校验失败（已阻止下载与导入）：</strong>
            {{ itemCorruptionMessage(item) }}
          </div>

          <div style="margin-top: 6px; font-size: 0.92em;">
            <div>
              基准域名：<code>{{ item.entry.baseUrl }}</code> ·
              贡献者：<strong>{{ item.entry.contributor }}</strong> ·
              许可：<code>{{ item.entry.license }}</code>
            </div>
            <div>
              规则摘要：<code>{{ item.entry.specSha256.slice(0, 16) }}...</code> ·
              测试证据：<code>{{ item.entry.testEvidence?.evidenceType || 'unknown' }}</code>
              （四段通过：<code>{{ item.entry.testEvidence?.allStagesPassed ? '是' : '否' }}</code> ·
              断言类型：<code>{{ (item.entry.testEvidence?.assertionTypes ?? []).join(', ') || '无' }}</code> ·
              验证时间 {{ item.entry.testEvidence?.verifiedAt || '-' }}）
            </div>
            <p style="margin: 6px 0;">{{ item.entry.changeSummary || item.entry.summary }}</p>
          </div>

          <div style="display: flex; gap: 8px; flex-wrap: wrap; align-items: center; margin-top: 8px;">
            <button
              type="button"
              :disabled="isItemCorrupted(item)"
              :data-testid="`inspect-entry-btn-${item.entry.id}`"
              @click="inspectEntry(item)"
            >
              查看规则与版本
            </button>
            <button
              type="button"
              :disabled="isItemCorrupted(item)"
              :data-testid="`download-source-btn-${item.entry.id}`"
              @click="downloadSourceSpec(item)"
            >
              下载规范 source.json
            </button>
            <button
              v-if="item.entry.importBundleFile && item.entry.importBundleFile.path"
              type="button"
              :disabled="isItemCorrupted(item)"
              :data-testid="`download-import-bundle-btn-${item.entry.id}`"
              @click="downloadImportBundle(item)"
            >
              下载社区导入包 (.json)
            </button>

            <template v-for="t in item.entry.targets" :key="`${t.adapterId}-${t.targetVersion}`">
              <span
                v-if="t.unavailableReason || isItemCorrupted(item)"
                style="color: #b91c1c; font-size: 0.9em;"
                data-testid="community-target-unavailable"
              >
                [目标不可用: {{ t.adapterId }} {{ t.targetVersion }} — {{ t.unavailableReason || '条目损坏' }}]
              </span>
              <button
                v-else
                type="button"
                :data-testid="`download-target-btn-${item.entry.id}-${t.adapterId}`"
                @click="downloadTargetArtifact(item, t)"
              >
                下载 {{ t.adapterId }} ({{ t.targetVersion }} · {{ t.compatibilityStatus }})
              </button>
            </template>

            <button
              v-if="sameOriginMode"
              type="button"
              :disabled="isItemCorrupted(item) || busy"
              :data-testid="`import-preview-btn-${item.entry.id}`"
              @click="openImportPreview(item)"
            >
              预览并复制到本地工作台
            </button>
            <button
              v-if="sameOriginMode && entryUpdateOrigin(item.entry)"
              type="button"
              :disabled="isItemCorrupted(item) || busy"
              :data-testid="`compare-update-btn-${item.entry.id}`"
              @click="openUpdateCompare(item, entryUpdateOrigin(item.entry)!)"
            >
              比较新版本差异 (r{{ entryUpdateOrigin(item.entry)!.importedRevision }} → r{{ item.entry.revision }})
            </button>
          </div>
          <template v-for="target in item.entry.targets" :key="target.path">
            <LegadoImportLinks
              v-if="communityUsesHttps && !isItemCorrupted(item) && !target.unavailableReason && target.adapterId === 'legado-3'"
              :published-url="validateSafeCommunityPath(target.path)"
              :sha256="target.sha256"
              :byte-size="target.byteSize"
            />
          </template>
        </li>
      </ul>

      <div v-if="inspectedEntry" class="card" data-testid="community-entry-detail">
        <div style="display: flex; justify-content: space-between; align-items: center;">
          <h3>条目详情与规范规则预览：{{ inspectedEntry.entry.name }} (r{{ inspectedEntry.entry.revision }})</h3>
          <button type="button" @click="inspectedEntry = null">关闭详情</button>
        </div>
        <div>
          <strong>版本历史 ({{ inspectedEntry.entry.revisions.length }})：</strong>
          <ul>
            <li v-for="rev in inspectedEntry.entry.revisions" :key="rev.revision">
              <code>r{{ rev.revision }}</code> · <code>{{ rev.specSha256.slice(0, 12) }}...</code> · {{ rev.changeSummary }}
            </li>
          </ul>
        </div>
        <div>
          <strong>四段公开测试摘要：</strong>
          <ul>
            <li v-for="(st, stKey) in inspectedEntry.entry.testEvidence.stages" :key="stKey">
              <code>{{ stKey }}</code>: ok={{ st.ok }}, 命中 {{ st.matchCount }}, 样本 SHA-256 <code>{{ st.sampleSha256.slice(0, 12) }}...</code> ({{ st.inputKind }})
            </li>
          </ul>
        </div>
        <div>
          <strong>已校验规范规则 (source.json)：</strong>
          <pre data-testid="community-detail-spec-json" style="max-height: 240px; overflow: auto;">{{ inspectedEntry.sourceRaw }}</pre>
        </div>
      </div>

      <div v-if="importPreview" class="card" style="border-color: #2563eb;" data-testid="community-import-preview-box">
        <h3>确认导入到本地工作台：{{ importPreview.response.name }} (r{{ importPreview.response.revision }})</h3>
        <div>
          来源条目：<code>{{ importPreview.response.entryId }}</code> ·
          贡献者：<strong>{{ importPreview.response.contributor }}</strong> ·
          许可：<code>{{ importPreview.response.license }}</code> ·
          规则摘要：<code>{{ importPreview.response.specSha256.slice(0, 16) }}...</code>
        </div>
        <p style="color: #b45309; margin: 6px 0;" data-testid="community-import-verification-note">
          {{ importPreview.response.localVerificationNote }}
        </p>
        <div v-if="(importPreview.response.existingProjects ?? []).length > 0" style="margin-bottom: 8px;">
          <strong>本机已导入关联项目（导入将创建独立新项目，不会覆盖已有项目与草稿）：</strong>
          <ul>
            <li v-for="ex in (importPreview.response.existingProjects ?? [])" :key="ex.projectId">
              {{ ex.projectName }} (已导入 r{{ ex.importedRevision }} · 项目 rev {{ ex.projectRevision }})
            </li>
          </ul>
        </div>
        <div>
          <strong>本地适配器兼容性预检：</strong>
          <ul>
            <li v-for="chk in (importPreview.response.adapterChecks ?? [])" :key="chk.adapterId">
              <code>{{ chk.adapterId }}</code> ({{ chk.targetVersion }}): {{ chk.ok ? '兼容通过' : '存在阻断项' }}
            </li>
          </ul>
        </div>
        <label style="display: block; margin: 8px 0;">
          新本地项目名称：
          <input v-model="importProjectName" type="text" style="width: 100%" data-testid="community-import-project-name" />
        </label>
        <pre data-testid="community-import-spec-preview" style="max-height: 200px; overflow: auto;">{{ JSON.stringify(importPreview.response.spec, null, 2) }}</pre>
        <div style="display: flex; gap: 8px; margin-top: 8px;">
          <button
            type="button"
            :disabled="busy"
            data-testid="confirm-community-import-btn"
            @click="confirmImport"
          >
            确认创建新本地项目
          </button>
          <button type="button" :disabled="busy" @click="importPreview = null">取消</button>
        </div>
      </div>

      <div v-if="updateComparison" class="card" style="border-color: #d97706;" data-testid="community-update-compare-box">
        <h3>
          社区新版本差异比对：{{ updateComparison.compare.entryId }}
          (已导入 r{{ updateComparison.compare.importedRevision }} → 社区 r{{ updateComparison.compare.communityRevision }})
        </h3>
        <div>
          本地项目：<strong>{{ updateComparison.compare.projectName }}</strong> ·
          本地是否已修改草稿：<strong>{{ updateComparison.compare.hasLocalEdits ? '是（存在本地修改）' : '否' }}</strong>
        </div>
        <div style="margin-top: 8px;">
          <strong>社区原版本 → 社区新版差异 ({{ (updateComparison.compare.importedToCommunityDiff ?? []).length }})：</strong>
          <ul data-testid="community-update-imported-diff">
            <li v-for="(d, idx) in (updateComparison.compare.importedToCommunityDiff ?? [])" :key="idx">
              [{{ d.changeType }}] <code>{{ d.fieldPath }}</code>: {{ JSON.stringify(d.before) }} → {{ JSON.stringify(d.after) }}
            </li>
          </ul>
        </div>
        <div style="margin-top: 8px;">
          <strong>本地当前草稿 → 社区新版差异 ({{ (updateComparison.compare.localDraftToCommunityDiff ?? []).length }})：</strong>
          <ul data-testid="community-update-draft-diff">
            <li v-for="(d, idx) in (updateComparison.compare.localDraftToCommunityDiff ?? [])" :key="idx">
              [{{ d.changeType }}] <code>{{ d.fieldPath }}</code>: {{ JSON.stringify(d.before) }} → {{ JSON.stringify(d.after) }}
            </li>
          </ul>
        </div>
        <div style="display: flex; gap: 8px; margin-top: 8px; flex-wrap: wrap;">
          <button
            type="button"
            :disabled="busy"
            data-testid="save-update-as-new-project-btn"
            @click="saveUpdateAsNewProject"
          >
            保留原项目与草稿，另存社区 r{{ updateComparison.compare.communityRevision }} 为新项目
          </button>
          <button type="button" :disabled="busy" @click="updateComparison = null">关闭比对</button>
        </div>
      </div>
    </div>
  </section>
</template>

<script setup lang="ts">
import { computed, onBeforeUnmount, onMounted, ref } from 'vue';
import { RouterLink, useRouter } from 'vue-router';
import LegadoImportLinks from '../components/workbench/LegadoImportLinks.vue';
import {
  ApiClientError,
  bootstrapSameOrigin,
  compareCommunityUpdate,
  importCommunitySource,
  listProjects,
  previewCommunityImport,
  type CommunityImportPreviewResponse,
  type CommunityUpdateCompareResponse,
  type ProjectSummary,
} from '../api/client';
import {
  fetchVerifiedCommunityFile,
  isSameOriginEngineMode,
  loadAndValidateCommunityIndex,
  validateSafeCommunityPath,
  type CatalogEntryView,
  type CommunityIndexEntry,
  type CommunityTargetArtifact,
  type TakedownRecord,
} from '../utils/communityCatalog';

const router = useRouter();
const communityUsesHttps = new URL(document.baseURI).protocol === 'https:';

const loading = ref(true);
const busy = ref(false);
const errorMsg = ref('');
const actionError = ref('');
const actionNotice = ref('');
const indexVersion = ref<number | null>(null);
const entries = ref<CatalogEntryView[]>([]);
const takedowns = ref<TakedownRecord[]>([]);
const runtimeCorrupted = ref<Record<string, string>>({});

const searchQuery = ref('');
const selectedAdapterFilter = ref('');
const sameOriginMode = ref(false);
const localProjects = ref<ProjectSummary[]>([]);

const inspectedEntry = ref<{ entry: CommunityIndexEntry; sourceRaw: string } | null>(null);
const importPreview = ref<{
  entry: CommunityIndexEntry;
  spec: Record<string, unknown>;
  response: CommunityImportPreviewResponse;
} | null>(null);
const importProjectName = ref('');
const updateComparison = ref<{
  entry: CommunityIndexEntry;
  spec: Record<string, unknown>;
  compare: CommunityUpdateCompareResponse;
} | null>(null);

const activeBlobUrls: string[] = [];

function triggerSafeDownload(filename: string, contentText: string) {
  const blob = new Blob([contentText], { type: 'application/json;charset=utf-8' });
  const url = URL.createObjectURL(blob);
  activeBlobUrls.push(url);
  const a = document.createElement('a');
  a.href = url;
  a.download = filename;
  a.style.display = 'none';
  document.body.appendChild(a);
  a.click();
  document.body.removeChild(a);
}

onBeforeUnmount(() => {
  for (const url of activeBlobUrls) {
    URL.revokeObjectURL(url);
  }
});

function isItemCorrupted(item: CatalogEntryView): boolean {
  return item.corrupted || Boolean(runtimeCorrupted.value[item.entry.id]);
}

function itemCorruptionMessage(item: CatalogEntryView): string {
  const parts = [...item.corruptionReasons];
  const rt = runtimeCorrupted.value[item.entry.id];
  if (rt) parts.push(rt);
  return parts.join('；');
}

const availableAdapters = computed(() => {
  const set = new Set<string>();
  for (const item of entries.value) {
    for (const a of item.entry.adapters) {
      set.add(a);
    }
  }
  return Array.from(set).sort();
});

const filteredEntries = computed(() => {
  const q = searchQuery.value.trim().toLowerCase();
  const ad = selectedAdapterFilter.value;
  return entries.value.filter((item) => {
    const e = item.entry;
    if (ad && !e.adapters.includes(ad)) return false;
    if (!q) return true;
    const haystack = [e.id, e.name, e.baseUrl, e.contributor, e.license, e.changeSummary, e.summary, ...e.adapters]
      .join(' ')
      .toLowerCase();
    return haystack.includes(q);
  });
});

function entryUpdateOrigin(entry: CommunityIndexEntry): { projectId: string; importedRevision: number } | null {
  for (const proj of localProjects.value) {
    if (proj.communityOrigin?.entryId === entry.id && entry.revision > proj.communityOrigin.revision) {
      return {
        projectId: proj.projectId,
        importedRevision: proj.communityOrigin.revision,
      };
    }
  }
  return null;
}

async function refreshLocalProjectsIfConnected() {
  if (!sameOriginMode.value) return;
  try {
    await bootstrapSameOrigin();
    localProjects.value = await listProjects();
  } catch {
    localProjects.value = [];
  }
}

async function loadCatalog() {
  loading.value = true;
  errorMsg.value = '';
  actionError.value = '';
  runtimeCorrupted.value = {};
  try {
    const catalog = await loadAndValidateCommunityIndex();
    indexVersion.value = catalog.indexVersion;
    entries.value = catalog.entries;
    takedowns.value = catalog.takedowns;
    await refreshLocalProjectsIfConnected();
  } catch (err) {
    errorMsg.value = `加载静态社区索引失败: ${err instanceof Error ? err.message : String(err)}`;
  } finally {
    loading.value = false;
  }
}

async function inspectEntry(item: CatalogEntryView) {
  actionError.value = '';
  actionNotice.value = '';
  try {
    const verified = await fetchVerifiedCommunityFile<Record<string, unknown>>(item.entry.sourceFile);
    inspectedEntry.value = {
      entry: item.entry,
      sourceRaw: verified.rawText,
    };
  } catch (err) {
    const msg = err instanceof Error ? err.message : String(err);
    runtimeCorrupted.value = { ...runtimeCorrupted.value, [item.entry.id]: msg };
    actionError.value = `条目 ${item.entry.id} 文件校验失败: ${msg}`;
  }
}

async function downloadSourceSpec(item: CatalogEntryView) {
  actionError.value = '';
  actionNotice.value = '';
  try {
    const verified = await fetchVerifiedCommunityFile(item.entry.sourceFile);
    triggerSafeDownload(`${item.entry.id}-r${item.entry.revision}-source.json`, verified.rawText);
    actionNotice.value = `已校验并下载规范规则 ${item.entry.id}-r${item.entry.revision}-source.json`;
  } catch (err) {
    const msg = err instanceof Error ? err.message : String(err);
    runtimeCorrupted.value = { ...runtimeCorrupted.value, [item.entry.id]: msg };
    actionError.value = `下载失败（完整性校验未通过）: ${msg}`;
  }
}

async function downloadImportBundle(item: CatalogEntryView) {
  actionError.value = '';
  actionNotice.value = '';
  try {
    const verified = await fetchVerifiedCommunityFile(item.entry.importBundleFile);
    const filename = `${item.entry.id}-r${item.entry.revision}.community-import.json`;
    triggerSafeDownload(filename, verified.rawText);
    actionNotice.value = `已校验 SHA-256 并下载可携带社区导入包 ${filename}`;
  } catch (err) {
    const msg = err instanceof Error ? err.message : String(err);
    runtimeCorrupted.value = { ...runtimeCorrupted.value, [item.entry.id]: msg };
    actionError.value = `下载社区导入包失败（完整性校验未通过）: ${msg}`;
  }
}

async function downloadTargetArtifact(item: CatalogEntryView, target: CommunityTargetArtifact) {
  actionError.value = '';
  actionNotice.value = '';
  try {
    const verified = await fetchVerifiedCommunityFile({
      path: target.path,
      sha256: target.sha256,
      byteSize: target.byteSize,
    });
    triggerSafeDownload(target.filename, verified.rawText);
    actionNotice.value = `已校验 SHA-256 并下载 ${target.filename}`;
  } catch (err) {
    const msg = err instanceof Error ? err.message : String(err);
    runtimeCorrupted.value = { ...runtimeCorrupted.value, [item.entry.id]: msg };
    actionError.value = `下载 ${target.adapterId} 文件失败: ${msg}`;
  }
}

async function openImportPreview(item: CatalogEntryView) {
  busy.value = true;
  actionError.value = '';
  actionNotice.value = '';
  try {
    const verified = await fetchVerifiedCommunityFile<Record<string, unknown>>(item.entry.sourceFile);
    const previewResp = await previewCommunityImport({
      entryId: item.entry.id,
      revision: item.entry.revision,
      name: item.entry.name,
      contributor: item.entry.contributor,
      license: item.entry.license,
      specSha256: item.entry.specSha256,
      spec: verified.parsed,
      changeSummary: item.entry.changeSummary,
    });
    importPreview.value = {
      entry: item.entry,
      spec: verified.parsed,
      response: previewResp,
    };
    importProjectName.value = item.entry.name;
  } catch (err) {
    const msg = err instanceof ApiClientError ? `${err.code}: ${err.message}` : err instanceof Error ? err.message : String(err);
    actionError.value = `导入预览失败: ${msg}`;
  } finally {
    busy.value = false;
  }
}

async function confirmImport() {
  if (!importPreview.value) return;
  busy.value = true;
  actionError.value = '';
  actionNotice.value = '';
  try {
    const created = await importCommunitySource({
      entryId: importPreview.value.entry.id,
      revision: importPreview.value.entry.revision,
      name: importPreview.value.entry.name,
      contributor: importPreview.value.entry.contributor,
      license: importPreview.value.entry.license,
      specSha256: importPreview.value.entry.specSha256,
      spec: importPreview.value.spec,
      changeSummary: importPreview.value.entry.changeSummary,
      projectName: importProjectName.value.trim() || importPreview.value.entry.name,
      userConfirmedImport: true,
    });
    importPreview.value = null;
    await refreshLocalProjectsIfConnected();
    actionNotice.value = `已创建本地项目「${created.project.name}」(id=${created.project.projectId}, 状态=${created.project.verificationStatus})。`;
    await router.push({ path: '/workbench', query: { projectId: created.project.projectId } });
  } catch (err) {
    actionError.value = err instanceof ApiClientError ? `${err.code}: ${err.message}` : String(err);
  } finally {
    busy.value = false;
  }
}

async function openUpdateCompare(
  item: CatalogEntryView,
  originRef: { projectId: string; importedRevision: number },
) {
  busy.value = true;
  actionError.value = '';
  actionNotice.value = '';
  try {
    const verified = await fetchVerifiedCommunityFile<Record<string, unknown>>(item.entry.sourceFile);
    const compare = await compareCommunityUpdate(originRef.projectId, {
      entryId: item.entry.id,
      communityRevision: item.entry.revision,
      communitySpecSha256: item.entry.specSha256,
      communitySpec: verified.parsed,
      communityName: item.entry.name,
      communityContributor: item.entry.contributor,
      communityLicense: item.entry.license,
    });
    updateComparison.value = {
      entry: item.entry,
      spec: verified.parsed,
      compare,
    };
  } catch (err) {
    actionError.value = err instanceof ApiClientError ? `${err.code}: ${err.message}` : String(err);
  } finally {
    busy.value = false;
  }
}

async function saveUpdateAsNewProject() {
  if (!updateComparison.value) return;
  busy.value = true;
  actionError.value = '';
  actionNotice.value = '';
  try {
    const entry = updateComparison.value.entry;
    const created = await importCommunitySource({
      entryId: entry.id,
      revision: entry.revision,
      name: entry.name,
      contributor: entry.contributor,
      license: entry.license,
      specSha256: entry.specSha256,
      spec: updateComparison.value.spec,
      changeSummary: entry.changeSummary,
      projectName: `${entry.name} (r${entry.revision})`,
      userConfirmedImport: true,
    });
    updateComparison.value = null;
    await refreshLocalProjectsIfConnected();
    actionNotice.value = `已将社区 r${entry.revision} 另存为新项目「${created.project.name}」，原项目草稿与版本保持不变。`;
  } catch (err) {
    actionError.value = err instanceof ApiClientError ? `${err.code}: ${err.message}` : String(err);
  } finally {
    busy.value = false;
  }
}

onMounted(async () => {
  sameOriginMode.value = isSameOriginEngineMode();
  await loadCatalog();
});
</script>
