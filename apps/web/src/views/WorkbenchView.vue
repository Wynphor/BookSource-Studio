<template>
  <section class="card" data-testid="workbench-view">
    <h2>本地同源工作台（P3 模型审查、规则修复与多格式）</h2>
    <p><RouterLink to="/cloud" data-testid="workbench-cloud-link">进入云端工作台</RouterLink></p>
    <div data-testid="same-origin-status">
      状态：<strong>{{ statusText }}</strong>
    </div>
    <p v-if="!localEnginePage">
      启动本机引擎后，<a href="http://127.0.0.1:18420/#/workbench" data-testid="workbench-local-link">打开本地工作台</a>。
      <RouterLink to="/">查看启动说明</RouterLink>
    </p>
    <p v-if="errorText" style="color: #b91c1c;" data-testid="same-origin-error">{{ errorText }}</p>

    <div v-if="capabilities" data-testid="capabilities-box">
      <p>连接模式：<code>{{ capabilities.mode }}</code> · API 版本：<code>{{ capabilities.apiVersion }}</code></p>
      <p>可用能力：{{ capabilities.features.join(', ') }}</p>
      <p>已注册适配器：{{ capabilities.adapters.map((a) => `${a.displayName} (${a.adapterVersion})`).join(', ') }}</p>
      <div
        v-if="capabilities.acquisitionPolicy"
        class="card"
        style="margin-top: 8px; background: #f8fafc; font-size: 0.9em;"
        data-testid="acquisition-policy-summary"
      >
        <div>
          <strong>采集与浏览器边界声明：</strong>
          运行模式 <code>{{ capabilities.acquisitionPolicy.runtimeMode }}</code> ·
          动态采集 <code>{{ capabilities.acquisitionPolicy.dynamicFetchScope }}</code>
          ({{ capabilities.acquisitionPolicy.dynamicFetchEnabled ? '白名单测试已启用' : '生产已关闭' }}) ·
          交互专用浏览器 <code>{{ capabilities.acquisitionPolicy.interactiveBrowserScope }}</code>
          ({{ capabilities.acquisitionPolicy.interactiveBrowserEnabled ? '白名单测试已启用' : '生产已关闭' }})
        </div>
        <div>
          HTTP 生产校验：{{ capabilities.acquisitionPolicy.httpGuarantees.join('；') }}
        </div>
        <div style="color: #475569;">
          {{ (capabilities.acquisitionPolicy.playwrightBoundaryNotes ?? []).join(' ') }}
        </div>
      </div>
    </div>

    <div v-if="capabilities" class="card" data-testid="projects-panel">
      <h3>项目管理（SQLite 持久化）</h3>
      <div style="display: grid; grid-template-columns: 1fr 1fr 1fr auto; gap: 8px; align-items: end;">
        <label>
          新项目名称：
          <input v-model="newProjectName" type="text" style="width: 100%" data-testid="new-project-name-input" placeholder="示例小说站" />
        </label>
        <label>
          站点基准 HTTPS URL：
          <input v-model="newProjectBaseUrl" type="text" style="width: 100%" data-testid="new-project-baseurl-input" placeholder="https://fixture.example.test" />
        </label>
        <label>
          从书籍详情链接开始（可选）：
          <input v-model="newProjectBookUrl" type="text" style="width: 100%" data-testid="new-project-bookurl-input" placeholder="https://example.com/book/123/" />
        </label>
        <button type="button" :disabled="busy" data-testid="create-project-btn" @click="handleCreateProject">
          创建小说项目
        </button>
      </div>

      <div style="margin-top: 10px; display: flex; gap: 8px; align-items: center; flex-wrap: wrap;">
        <strong>已有项目 ({{ projects.length }})：</strong>
        <button type="button" :disabled="busy" data-testid="refresh-projects-btn" @click="refreshProjects()">
          刷新列表
        </button>
        <button
          v-for="proj in projects"
          :key="proj.projectId"
          type="button"
          :data-testid="`select-project-btn-${proj.projectId}`"
          :style="{ fontWeight: activeDetail?.project.projectId === proj.projectId ? 'bold' : 'normal' }"
          @click="openProject(proj.projectId)"
        >
          {{ proj.name }} (rev {{ proj.revision }} · {{ proj.verificationStatus }})
        </button>
      </div>
    </div>

    <div v-if="capabilities" class="card" data-testid="workbench-file-import-panel">
      <h3>从社区导入包文件创建本地项目</h3>
      <p style="font-size: 0.9em; color: #475569; margin-top: 0;">
        选择从静态社区 Pages 下载的 <code>*.community-import.json</code> 文件，本机校验大小、结构与 SHA-256 摘要并预览来源、许可和规则后再确认创建新项目。
      </p>
      <div style="display: flex; gap: 10px; align-items: center; flex-wrap: wrap;">
        <input
          ref="fileImportInputEl"
          type="file"
          accept=".json,application/json"
          :disabled="busy"
          data-testid="workbench-import-file-input"
          @change="handleCommunityImportFileSelected"
        />
        <span v-if="fileImportFilename" style="font-size: 0.9em;">
          已选文件：<code>{{ fileImportFilename }}</code>
        </span>
      </div>
      <p v-if="fileImportError" style="color: #b91c1c;" data-testid="workbench-file-import-error">
        {{ fileImportError }}
      </p>
      <div
        v-if="fileImportPreview"
        class="card"
        style="border-color: #2563eb; margin-top: 8px;"
        data-testid="workbench-file-import-preview"
      >
        <strong>预览社区导入包：{{ fileImportPreview.name }} (r{{ fileImportPreview.revision }})</strong>
        <div style="margin-top: 4px;">
          条目 ID：<code>{{ fileImportPreview.entryId }}</code> ·
          贡献者：<strong>{{ fileImportPreview.contributor }}</strong> ·
          许可：<code>{{ fileImportPreview.license }}</code> ·
          规则摘要：<code>{{ fileImportPreview.specSha256.slice(0, 16) }}...</code>
        </div>
        <p style="color: #b45309; margin: 6px 0;" data-testid="workbench-file-import-note">
          {{ fileImportPreview.localVerificationNote }}
        </p>
        <div v-if="(fileImportPreview.existingProjects ?? []).length > 0" style="margin-bottom: 6px;">
          <strong>本机已有同源项目（将创建独立新项目，原项目草稿与版本不受影响）：</strong>
          <ul>
            <li v-for="ex in (fileImportPreview.existingProjects ?? [])" :key="ex.projectId">
              {{ ex.projectName }} (已导入 r{{ ex.importedRevision }} · 项目 rev {{ ex.projectRevision }})
            </li>
          </ul>
        </div>
        <label style="display: block; margin: 6px 0;">
          新本地项目名称：
          <input
            v-model="fileImportProjectName"
            type="text"
            style="width: 100%"
            data-testid="workbench-file-import-project-name"
          />
        </label>
        <pre data-testid="workbench-file-import-spec-preview" style="max-height: 180px; overflow: auto;">{{ JSON.stringify(fileImportPreview.spec, null, 2) }}</pre>
        <div style="display: flex; gap: 8px; margin-top: 8px;">
          <button
            type="button"
            :disabled="busy"
            data-testid="confirm-workbench-file-import-btn"
            @click="confirmWorkbenchFileImport"
          >
            确认从导入包创建新项目
          </button>
          <button type="button" :disabled="busy" @click="clearWorkbenchFileImport">取消</button>
        </div>
      </div>
    </div>

    <ProjectBackupPanel
      v-if="capabilities?.features.includes('local-project-backup-restore')"
      :project-id="activeDetail?.project.projectId"
      :project-revision="activeDetail?.project.revision"
      :snapshot-inventory-version="snapshotInventoryVersion"
      @restored="handleProjectRestored"
    />

    <div v-if="activeDetail" data-testid="active-project-workspace">
      <div class="card" data-testid="active-project-header">
        <strong>当前项目：{{ activeDetail.project.name }}</strong> ·
        基准站 <code data-testid="project-base-url">{{ activeDetail.project.baseUrl }}</code> ·
        <template v-if="activeDetail.project.entryBookUrl">
          书籍入口 <code data-testid="project-entry-book-url">{{ activeDetail.project.entryBookUrl }}</code> ·
        </template>
        Revision <code data-testid="project-revision-badge">{{ activeDetail.project.revision }}</code> ·
        当前版本 <code>{{ activeDetail.project.currentVersionNumber ? `v${activeDetail.project.currentVersionNumber}` : '草稿' }}</code> ·
        测试状态：
        <strong data-testid="project-verification-status">
          {{ verificationLabel(activeDetail.project.verificationStatus) }}
        </strong>
        <div
          v-if="activeDetail.project.communityOrigin"
          style="margin-top: 6px; display: flex; gap: 10px; align-items: center; flex-wrap: wrap;"
          data-testid="project-community-origin-badge"
        >
          <span>
            社区来源：<code>{{ activeDetail.project.communityOrigin.entryId }}</code>
            (已导入 <code>r{{ activeDetail.project.communityOrigin.revision }}</code> ·
            许可 <code>{{ activeDetail.project.communityOrigin.license }}</code>)
          </span>
          <button
            type="button"
            :disabled="busy"
            data-testid="check-community-update-btn"
            @click="checkCommunityUpdateForActiveProject"
          >
            检查社区新版本
          </button>
        </div>
      </div>

      <div
        v-if="communityUpdateState"
        class="card"
        style="border-color: #d97706;"
        data-testid="workbench-community-update-box"
      >
        <div style="display: flex; justify-content: space-between; align-items: center; flex-wrap: wrap; gap: 8px;">
          <strong>
            社区版本检查（{{ communityUpdateState.compare.entryId }}）：
            已导入 r{{ communityUpdateState.compare.importedRevision }} vs 社区 r{{ communityUpdateState.compare.communityRevision }}
          </strong>
          <button type="button" @click="communityUpdateState = null">关闭</button>
        </div>
        <div v-if="!communityUpdateState.compare.hasUpdate" style="color: #047857;" data-testid="workbench-community-up-to-date">
          当前项目已是社区最新版本。
        </div>
        <div v-else>
          <p style="margin: 6px 0;">
            发现社区新版 <code>r{{ communityUpdateState.compare.communityRevision }}</code> ·
            本地草稿是否已修改：<strong>{{ communityUpdateState.compare.hasLocalEdits ? '是' : '否' }}</strong>
          </p>
          <div>
            <strong>社区已导入版本 → 社区新版差异：</strong>
            <ul data-testid="workbench-update-imported-diff">
              <li v-for="(d, idx) in communityUpdateState.compare.importedToCommunityDiff" :key="idx">
                [{{ d.changeType }}] <code>{{ d.fieldPath }}</code>: {{ JSON.stringify(d.before) }} → {{ JSON.stringify(d.after) }}
              </li>
            </ul>
          </div>
          <div>
            <strong>本地当前草稿 → 社区新版差异：</strong>
            <ul data-testid="workbench-update-draft-diff">
              <li v-for="(d, idx) in communityUpdateState.compare.localDraftToCommunityDiff" :key="idx">
                [{{ d.changeType }}] <code>{{ d.fieldPath }}</code>: {{ JSON.stringify(d.before) }} → {{ JSON.stringify(d.after) }}
              </li>
            </ul>
          </div>
          <button
            type="button"
            :disabled="busy"
            data-testid="workbench-save-update-new-project-btn"
            @click="saveCommunityUpdateAsNewProject"
          >
            另存社区 r{{ communityUpdateState.compare.communityRevision }} 为新项目（不覆盖当前草稿与版本）
          </button>
        </div>
      </div>

      <SnapshotRetentionPanel
        v-if="capabilities?.features.includes('local-snapshot-retention')"
        :key="activeDetail.project.projectId"
        :project-id="activeDetail.project.projectId"
        @cleaned="snapshotInventoryVersion += 1"
      />

      <StageSamplesPanel
        :key="activeDetail.project.projectId"
        :project-id="activeDetail.project.projectId"
        :website-id="activeDetail.project.websiteId"
        :base-url="activeDetail.project.baseUrl"
        :expected-revision="activeDetail.project.revision"
        :draft-spec="activeDetail.draftSpec"
        :stage-snapshots="activeDetail.stageSnapshots ?? {}"
        :content-continuation-snapshots="activeDetail.contentContinuationSnapshots ?? []"
        :initial-book-url="activeBookUrl"
        :on-reload="reloadActiveProject"
        @job-started="handleJobStarted"
      />

      <RuleEditorPanel
        :key="activeDetail.project.projectId"
        :project-id="activeDetail.project.projectId"
        :expected-revision="activeDetail.project.revision"
        :draft-spec="activeDetail.draftSpec"
        :stage-snapshots="activeDetail.stageSnapshots ?? {}"
        :content-continuation-snapshots="activeDetail.contentContinuationSnapshots ?? []"
        :on-reload="reloadActiveProject"
      />

      <CandidatesAndAiPanel
        :key="activeDetail.project.projectId"
        :project-id="activeDetail.project.projectId"
        :website-id="activeDetail.project.websiteId"
        :expected-revision="activeDetail.project.revision"
        :candidates="activeDetail.candidates ?? []"
        :on-reload="reloadActiveProject"
        @job-started="handleJobStarted"
        @ai-config-changed="aiConfigVersion += 1"
      />

      <ChainTestAndExportPanel
        :key="activeDetail.project.projectId"
        :project-id="activeDetail.project.projectId"
        :source-id="activeDetail.project.sourceId"
        :expected-revision="activeDetail.project.revision"
        :current-version-id="activeDetail.project.currentVersionId ?? null"
        :versions="activeDetail.versions ?? []"
        :latest-test-run="activeDetail.latestTestRun ?? null"
        :test-runs="activeDetail.testRuns ?? []"
        :test-cases-enabled="capabilities?.features.includes('local-test-cases')"
        :exports="activeDetail.exports ?? []"
        :adapters="capabilities?.adapters ?? []"
        :stage-snapshots="activeDetail.stageSnapshots ?? {}"
        :initial-book-url="activeBookUrl"
        :on-reload="reloadActiveProject"
        @trigger-repair="handleTriggerRepair"
      />

      <DebugInspectorPanel
        :key="activeDetail.project.projectId"
        :project-id="activeDetail.project.projectId"
        :source-id="activeDetail.project.sourceId"
        :versions="activeDetail.versions ?? []"
        @trigger-repair="handleTriggerRepair"
      />

      <RepairAndReviewPanel
        :key="activeDetail.project.projectId"
        :project-id="activeDetail.project.projectId"
        :source-id="activeDetail.project.sourceId"
        :expected-revision="activeDetail.project.revision"
        :current-version-id="activeDetail.project.currentVersionId ?? null"
        :versions="activeDetail.versions ?? []"
        :latest-test-run="activeDetail.latestTestRun ?? null"
        :repairs="activeDetail.repairs ?? []"
        :adapters="capabilities?.adapters ?? []"
        :model-usage="activeDetail.modelUsage ?? null"
        :repair-trigger="repairTrigger"
        :ai-config-version="aiConfigVersion"
        :on-reload="reloadActiveProject"
        @job-started="handleJobStarted"
      />

      <JobsMonitorPanel
        :key="activeDetail.project.projectId"
        :project-id="activeDetail.project.projectId"
        :project-revision="activeDetail.project.revision"
        :stage-snapshots="activeDetail.stageSnapshots ?? {}"
        :candidate-ids="(activeDetail.candidates ?? []).map((c) => c.candidateId)"
        :repair-ids="(activeDetail.repairs ?? []).map((r) => r.repairId)"
        :watch-job-id="watchedJobId"
        :on-reload="reloadActiveProject"
      />

      <CommunitySubmissionPanel
        :key="`sub-${activeDetail.project.projectId}`"
        :source-id="activeDetail.project.sourceId"
        :project-name="activeDetail.project.name"
        :current-version-id="activeDetail.project.currentVersionId ?? null"
        :versions="activeDetail.versions ?? []"
      />
    </div>

    <details class="card" open>
      <summary style="cursor: pointer; font-weight: 600;">安全数据预览验证（仅纯文本插值，不执行 HTML）</summary>
      <label style="display: block; margin-top: 8px;">
        待预览 HTML 样本：
        <textarea v-model="sampleHtml" rows="4" style="width: 100%" data-testid="preview-html-input"></textarea>
      </label>
      <button type="button" @click="runSafePreview" data-testid="run-preview-btn">运行安全预览</button>
      <div v-if="previewResult" class="card" data-testid="preview-output">
        <div>匹配数：{{ previewResult.matchCount }} · 结果：{{ previewResult.ok ? '通过' : '失败' }}</div>
        <pre data-testid="preview-extracted-text">{{ JSON.stringify(previewResult.extracted, null, 2) }}</pre>
      </div>
      <div v-if="modelRationale" class="card" data-testid="ai-rationale-box">
        <strong>模型说明（按纯文本渲染）：</strong>
        <span>{{ modelRationale }}</span>
      </div>
    </details>
  </section>
</template>

<script setup lang="ts">
import { computed, onMounted, ref, watch } from 'vue';
import { RouterLink, useRoute, useRouter } from 'vue-router';
import {
  ApiClientError,
  bootstrapSameOrigin,
  checkHealth,
  compareCommunityUpdate,
  createProject,
  getCapabilities,
  getProjectDetail,
  importCommunityFile,
  importCommunitySource,
  listProjects,
  previewCommunityImportFile,
  previewRule,
  type CapabilitiesResponse,
  type CommunityImportPreviewResponse,
  type CommunityUpdateCompareResponse,
  type PreviewRuleResponse,
  type ProjectDetailResponse,
  type ProjectSummary,
} from '../api/client';
import CandidatesAndAiPanel from '../components/workbench/CandidatesAndAiPanel.vue';
import ChainTestAndExportPanel from '../components/workbench/ChainTestAndExportPanel.vue';
import CommunitySubmissionPanel from '../components/workbench/CommunitySubmissionPanel.vue';
import DebugInspectorPanel from '../components/workbench/DebugInspectorPanel.vue';
import JobsMonitorPanel from '../components/workbench/JobsMonitorPanel.vue';
import ProjectBackupPanel from '../components/workbench/ProjectBackupPanel.vue';
import SnapshotRetentionPanel from '../components/workbench/SnapshotRetentionPanel.vue';
import RepairAndReviewPanel, { type RepairTriggerInput } from '../components/workbench/RepairAndReviewPanel.vue';
import RuleEditorPanel from '../components/workbench/RuleEditorPanel.vue';
import StageSamplesPanel from '../components/workbench/StageSamplesPanel.vue';
import {
  fetchVerifiedCommunityFile,
  isServedByLocalEngine,
  loadAndValidateCommunityIndex,
  type CommunityIndexEntry,
} from '../utils/communityCatalog';

const route = useRoute();
const router = useRouter();

const localEnginePage = isServedByLocalEngine();
const statusText = ref(localEnginePage ? '正在连接同源引擎...' : '需要本机引擎');
const errorText = ref('');
const capabilities = ref<CapabilitiesResponse | null>(null);
const busy = ref(false);

const projects = ref<ProjectSummary[]>([]);
const activeDetail = ref<ProjectDetailResponse | null>(null);
const requestedProjectId = ref<string | null>(null);
const watchedJobId = ref<string | null>(null);
const repairTrigger = ref<RepairTriggerInput | null>(null);
const aiConfigVersion = ref(0);
const snapshotInventoryVersion = ref(0);
const communityUpdateState = ref<{
  entry: CommunityIndexEntry;
  spec: Record<string, unknown>;
  compare: CommunityUpdateCompareResponse;
} | null>(null);
const fileImportInputEl = ref<HTMLInputElement | null>(null);
const fileImportFilename = ref('');
const fileImportContent = ref('');
const fileImportPreview = ref<CommunityImportPreviewResponse | null>(null);
const fileImportProjectName = ref('');
const fileImportError = ref('');
let projectSwitchSeq = 0;
let repairTriggerSeq = 0;

async function handleProjectRestored(projectId: string) {
  await openProject(projectId);
  await refreshProjects();
}

function handleJobStarted(jobId: string) {
  watchedJobId.value = jobId;
}

function handleTriggerRepair(payload: Omit<RepairTriggerInput, 'seq'>) {
  repairTrigger.value = {
    ...payload,
    seq: ++repairTriggerSeq,
  };
}
const newProjectName = ref('示例小说站');
const newProjectBaseUrl = ref('https://fixture.example.test');
const newProjectBookUrl = ref('');
const activeBookUrl = computed(
  () => activeDetail.value?.project.entryBookUrl || activeDetail.value?.stageSnapshots?.detail?.pageUrl || '',
);

watch(newProjectBookUrl, (val) => {
  const trimmed = val.trim();
  if (!trimmed) return;
  try {
    const parsed = new URL(trimmed);
    if (parsed.protocol === 'https:') {
      newProjectBaseUrl.value = parsed.origin;
    }
  } catch {
    // keep current baseUrl while typing partial URL
  }
});

const sampleHtml = ref(
  '<article id="chapter"><h1 class="chapter-heading">第一章</h1><div id="chapter-content"><p>示例正文</p></div></article>',
);
const previewResult = ref<PreviewRuleResponse | null>(null);
const modelRationale = ref('');

const minimalSpec = {
  schemaVersion: 1,
  id: '11111111-2222-4333-8444-555555555555',
  kind: 'novel',
  name: '工作台预览样本',
  baseUrl: 'https://fixture.example.test',
  search: {
    method: 'GET',
    charset: 'utf-8',
    urlTemplate: 'https://fixture.example.test/search?q={keyword}',
    listSelector: '.book-card',
    title: { selector: '.book-title', extract: 'text', scope: 'item' },
    bookUrl: { selector: 'a.book-link', extract: 'attr', attr: 'href', scope: 'item' },
  },
  detail: {
    title: { selector: 'h1', extract: 'text', scope: 'document' },
  },
  toc: {
    listSelector: '#chapter-list > li > a',
    title: { extract: 'text', scope: 'self' },
    chapterUrl: { extract: 'attr', attr: 'href', scope: 'self' },
  },
  content: {
    body: { selector: '#chapter-content', extract: 'text', scope: 'document' },
    title: { selector: '#chapter .chapter-heading', extract: 'text', scope: 'document' },
  },
};

function verificationLabel(status: string): string {
  if (status === 'PASSED') return 'PASSED (四段通过)';
  if (status === 'PARTIAL_PASSED') return 'PARTIAL_PASSED (三段通过·搜索未验证)';
  if (status === 'FAILED') return 'FAILED (存在失败)';
  if (status === 'STALE') return 'STALE (旧测试结果已过期)';
  return 'UNTESTED (待验证)';
}

async function refreshProjects(expectedSeq?: number) {
  const list = await listProjects();
  if (expectedSeq !== undefined && expectedSeq !== projectSwitchSeq) return;
  projects.value = list;
}

async function openProject(projectId: string) {
  const seq = ++projectSwitchSeq;
  requestedProjectId.value = projectId;
  watchedJobId.value = null;
  busy.value = true;
  errorText.value = '';
  try {
    const detail = await getProjectDetail(projectId);
    if (seq !== projectSwitchSeq || requestedProjectId.value !== projectId) return;
    activeDetail.value = detail;
    if (route.query.projectId !== detail.project.projectId) {
      void router.replace({ query: { ...route.query, projectId: detail.project.projectId } });
    }
    await refreshProjects(seq);
  } catch (err) {
    if (seq !== projectSwitchSeq || requestedProjectId.value !== projectId) return;
    errorText.value = err instanceof ApiClientError ? `${err.code}: ${err.message}` : String(err);
  } finally {
    if (seq === projectSwitchSeq) {
      busy.value = false;
    }
  }
}

async function reloadActiveProject() {
  const currentId = activeDetail.value?.project.projectId;
  if (!currentId) return;
  const seq = projectSwitchSeq;
  if (requestedProjectId.value && requestedProjectId.value !== currentId) return;
  const detail = await getProjectDetail(currentId);
  if (seq !== projectSwitchSeq || requestedProjectId.value !== currentId) return;
  activeDetail.value = detail;
  await refreshProjects(seq);
}

async function handleCreateProject() {
  const seq = ++projectSwitchSeq;
  requestedProjectId.value = null;
  busy.value = true;
  errorText.value = '';
  try {
    const trimmedBookUrl = newProjectBookUrl.value.trim();
    const trimmedBaseUrl = newProjectBaseUrl.value.trim();
    const detail = await createProject({
      name: newProjectName.value.trim(),
      baseUrl: trimmedBaseUrl || undefined,
      bookUrl: trimmedBookUrl || undefined,
      fetchStrategy: 'http',
    });
    if (seq !== projectSwitchSeq) return;
    requestedProjectId.value = detail.project.projectId;
    activeDetail.value = detail;
    void router.replace({ query: { ...route.query, projectId: detail.project.projectId } });
    await refreshProjects(seq);
  } catch (err) {
    if (seq !== projectSwitchSeq) return;
    errorText.value = err instanceof ApiClientError ? `${err.code}: ${err.message}` : String(err);
  } finally {
    if (seq === projectSwitchSeq) {
      busy.value = false;
    }
  }
}

onMounted(async () => {
  if (!localEnginePage) return;
  try {
    await checkHealth('');
    await bootstrapSameOrigin();
    capabilities.value = await getCapabilities('');
    statusText.value = '已连接（同源工作台）';
    await refreshProjects();
    const queryPid = typeof route.query.projectId === 'string' ? route.query.projectId : null;
    if (queryPid && projects.value.some((p) => p.projectId === queryPid)) {
      await openProject(queryPid);
    } else if (projects.value.length > 0 && !activeDetail.value) {
      await openProject(projects.value[0]!.projectId);
    }
  } catch (err) {
    statusText.value = '本地引擎未连接';
    errorText.value = err instanceof ApiClientError ? `${err.code}: ${err.message}` : String(err);
  }
});

async function checkCommunityUpdateForActiveProject() {
  const origin = activeDetail.value?.project.communityOrigin;
  const projectId = activeDetail.value?.project.projectId;
  if (!origin || !projectId) return;
  busy.value = true;
  errorText.value = '';
  try {
    const catalog = await loadAndValidateCommunityIndex();
    const match = catalog.entries.find((item) => !item.corrupted && item.entry.id === origin.entryId);
    if (!match) {
      errorText.value = `社区目录中未找到有效条目 '${origin.entryId}'。`;
      return;
    }
    const verified = await fetchVerifiedCommunityFile<Record<string, unknown>>(match.entry.sourceFile);
    const compare = await compareCommunityUpdate(projectId, {
      entryId: match.entry.id,
      communityRevision: match.entry.revision,
      communitySpecSha256: match.entry.specSha256,
      communitySpec: verified.parsed,
      communityName: match.entry.name,
      communityContributor: match.entry.contributor,
      communityLicense: match.entry.license,
    });
    communityUpdateState.value = {
      entry: match.entry,
      spec: verified.parsed,
      compare,
    };
  } catch (err) {
    errorText.value = err instanceof ApiClientError ? `${err.code}: ${err.message}` : String(err);
  } finally {
    busy.value = false;
  }
}

async function saveCommunityUpdateAsNewProject() {
  if (!communityUpdateState.value) return;
  busy.value = true;
  errorText.value = '';
  try {
    const entry = communityUpdateState.value.entry;
    const created = await importCommunitySource({
      entryId: entry.id,
      revision: entry.revision,
      name: entry.name,
      contributor: entry.contributor,
      license: entry.license,
      specSha256: entry.specSha256,
      spec: communityUpdateState.value.spec,
      changeSummary: entry.changeSummary,
      projectName: `${entry.name} (r${entry.revision})`,
      userConfirmedImport: true,
    });
    communityUpdateState.value = null;
    await refreshProjects();
    await openProject(created.project.projectId);
  } catch (err) {
    errorText.value = err instanceof ApiClientError ? `${err.code}: ${err.message}` : String(err);
  } finally {
    busy.value = false;
  }
}

function clearWorkbenchFileImport() {
  fileImportFilename.value = '';
  fileImportContent.value = '';
  fileImportPreview.value = null;
  fileImportProjectName.value = '';
  fileImportError.value = '';
  if (fileImportInputEl.value) {
    fileImportInputEl.value.value = '';
  }
}

async function handleCommunityImportFileSelected(ev: Event) {
  const input = ev.target as HTMLInputElement | null;
  const file = input?.files?.[0];
  fileImportPreview.value = null;
  fileImportError.value = '';
  fileImportContent.value = '';
  if (!file) {
    fileImportFilename.value = '';
    return;
  }
  fileImportFilename.value = file.name;
  if (file.size > 256 * 1024) {
    fileImportError.value = `导入文件过大 (${file.size} 字节，上限 ${256 * 1024} 字节)`;
    return;
  }
  busy.value = true;
  try {
    const text = await file.text();
    const preview = await previewCommunityImportFile({
      filename: file.name,
      bundleContent: text,
    });
    fileImportContent.value = text;
    fileImportPreview.value = preview;
    fileImportProjectName.value = `${preview.name} (r${preview.revision})`;
  } catch (err) {
    fileImportError.value = err instanceof ApiClientError ? `${err.code}: ${err.message}` : String(err);
  } finally {
    busy.value = false;
  }
}

async function confirmWorkbenchFileImport() {
  if (!fileImportPreview.value || !fileImportContent.value) return;
  busy.value = true;
  fileImportError.value = '';
  errorText.value = '';
  try {
    const created = await importCommunityFile({
      filename: fileImportFilename.value || undefined,
      bundleContent: fileImportContent.value,
      projectName: fileImportProjectName.value.trim() || `${fileImportPreview.value.name} (r${fileImportPreview.value.revision})`,
      userConfirmedImport: true,
    });
    clearWorkbenchFileImport();
    await refreshProjects();
    await openProject(created.project.projectId);
  } catch (err) {
    fileImportError.value = err instanceof ApiClientError ? `${err.code}: ${err.message}` : String(err);
  } finally {
    busy.value = false;
  }
}

async function runSafePreview() {
  try {
    errorText.value = '';
    previewResult.value = await previewRule({
      spec: minimalSpec,
      stage: 'content',
      pageUrl: 'https://fixture.example.test/book/1001/ch-1.html',
      html: sampleHtml.value,
    });
  } catch (err) {
    errorText.value = err instanceof ApiClientError ? `${err.code}: ${err.message}` : String(err);
  }
}

// Expose helper for automated XSS boundary test on AI output text rendering
(window as unknown as Record<string, unknown>).__setMockAiRationale = (text: string) => {
  modelRationale.value = text;
};
</script>
