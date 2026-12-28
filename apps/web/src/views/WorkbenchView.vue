<template>
  <section class="studio-workbench" data-testid="workbench-view">
    <header class="workspace-top">
      <div>
        <h1>本地工作台</h1>
        <p v-if="!activeDetail" class="workspace-description">从小说网站生成可导入阅读器的书源。</p>
      </div>
      <div class="workspace-actions">
        <span class="connection-state" :class="{ connected: capabilities }" role="status" data-testid="same-origin-status">
          {{ statusText }}
        </span>
        <RouterLink v-if="!activeDetail" to="/cloud" data-testid="workbench-cloud-link">云端工作台</RouterLink>
        <button v-if="capabilities && activeDetail && !fullView" type="button" :aria-expanded="showProjectManager" aria-controls="project-manager"
          data-testid="toggle-project-manager" @click="manageProjects = !manageProjects">
          {{ showProjectManager ? '收起项目管理' : '新建或切换项目' }}
        </button>
        <button v-if="capabilities" type="button" :aria-pressed="fullView" data-testid="toggle-workbench-view"
          @click="toggleFullView">
          {{ fullView ? '分步视图' : '完整视图' }}
        </button>
      </div>
    </header>

    <div v-if="!localEnginePage" class="card workspace-message">
      <h2>在本机打开工作台</h2>
      <p>启动本地引擎后即可创建项目、采集网页并生成书源。</p>
      <a class="studio-button studio-primary" href="http://127.0.0.1:18420/#/workbench" data-testid="workbench-local-link">打开本地工作台</a>
      <RouterLink to="/">查看启动说明</RouterLink>
    </div>
    <div v-else-if="!capabilities && errorText" class="card workspace-message">
      <h2>暂时无法连接本地引擎</h2>
      <button type="button" class="studio-primary" @click="connectWorkbench">重新连接</button>
      <RouterLink to="/">查看启动说明</RouterLink>
    </div>
    <p v-if="errorText" class="workspace-error" role="alert" data-testid="same-origin-error">{{ errorText }}</p>
    <div v-if="capabilities && !activeDetail && !fullView" class="empty-tools">
      <button type="button" :aria-expanded="showTools" @click="selectStep(showTools ? 'samples' : 'tools')">
        {{ showTools ? '收起导入与恢复' : '导入与恢复' }}
      </button>
    </div>

    <section v-if="capabilities" v-show="showProjectManager" id="project-manager" class="card project-manager" data-testid="projects-panel">
      <form class="project-create" @submit.prevent="handleCreateProject">
        <h2>新建项目</h2>
        <div class="project-fields">
          <label>
            小说网站网址
            <input v-model="newProjectBaseUrl" type="text" inputmode="url" data-testid="new-project-baseurl-input" placeholder="https://example.com" />
          </label>
          <label>
            项目名称 <span class="field-note">可选</span>
            <input v-model="newProjectName" type="text" maxlength="120" data-testid="new-project-name-input" placeholder="默认使用网站域名" />
          </label>
        </div>
        <details class="project-entry" :open="fullView">
          <summary>从一本书开始</summary>
          <label>
            书籍详情页网址
            <input v-model="newProjectBookUrl" type="text" inputmode="url" data-testid="new-project-bookurl-input" placeholder="https://example.com/book/123/" />
          </label>
          <p class="field-note">可以先验证详情、目录和正文，之后再添加搜索样本。</p>
        </details>
        <p v-if="projectFormError" class="workspace-error" role="alert">{{ projectFormError }}</p>
        <button class="studio-primary" type="submit" :disabled="busy" data-testid="create-project-btn">创建项目</button>
      </form>

      <div v-if="projects.length || fullView" class="project-library">
        <div class="workspace-section-header">
          <h2>已有项目</h2>
          <button type="button" :disabled="busy" data-testid="refresh-projects-btn" @click="refreshProjectList">刷新</button>
        </div>
        <div class="project-list">
          <button v-for="proj in projects" :key="proj.projectId" type="button"
            :data-testid="`select-project-btn-${proj.projectId}`"
            :aria-current="activeDetail?.project.projectId === proj.projectId ? 'true' : undefined"
            :disabled="busy" @click="openProject(proj.projectId)">
            <strong>{{ proj.name }}</strong>
            <span>{{ proj.baseUrl }} · {{ verificationLabel(proj.verificationStatus) }}</span>
          </button>
        </div>
      </div>
    </section>

    <div v-if="activeDetail" data-testid="active-project-workspace">
      <div class="card project-heading" data-testid="active-project-header">
        <div class="project-heading-main">
          <div class="project-identity">
            <h2>{{ activeDetail.project.name }}</h2>
            <span data-testid="project-base-url">{{ activeDetail.project.baseUrl }}</span>
            <span v-if="activeDetail.project.entryBookUrl" data-testid="project-entry-book-url">{{ activeDetail.project.entryBookUrl }}</span>
          </div>
          <strong class="verification-badge" :data-state="activeDetail.project.verificationStatus"
            data-testid="project-verification-status">{{ verificationLabel(activeDetail.project.verificationStatus) }}</strong>
        </div>
        <div class="project-metadata">
          <span>{{ activeDetail.project.currentVersionNumber ? `正式版本 v${activeDetail.project.currentVersionNumber}` : '草稿' }}</span>
          <span v-if="fullView">编辑修订 <span data-testid="project-revision-badge">{{ activeDetail.project.revision }}</span></span>
        </div>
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

      <nav class="workflow-nav" aria-label="书源制作步骤">
        <button v-for="(item, index) in workflowSteps" :key="item.id" type="button" class="workflow-step"
          :class="{ selected: !fullView && step === item.id }" :aria-current="!fullView && step === item.id ? 'step' : undefined"
          :data-testid="`workflow-step-${item.id}`" @click="selectStep(item.id)">
          <span class="step-number" aria-hidden="true">{{ index + 1 }}</span>
          <span><strong>{{ item.label }}</strong><small>{{ item.progress }}</small></span>
        </button>
        <button type="button" class="workflow-tools" :aria-pressed="!fullView && step === 'tools'"
          data-testid="workflow-step-tools" @click="selectStep('tools')">更多工具</button>
      </nav>

      <div v-if="!fullView && step !== 'tools'" class="workflow-guide" data-testid="workflow-guide">
        <p>{{ currentGuide }}</p>
        <button v-if="nextStep" type="button" class="studio-primary" data-testid="workflow-next"
          @click="selectStep(nextStep.id, true)">{{ nextStep.label }} <span aria-hidden="true">→</span></button>
      </div>

      <div v-if="showTools && !fullView" class="tool-nav" aria-label="工具分类">
        <button v-for="item in toolTabs" :key="item.id" type="button" :aria-pressed="tool === item.id"
          :data-testid="`workspace-tool-${item.id}`" @click="tool = item.id">{{ item.label }}</button>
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

      <div v-show="showTools && (tool === 'data' || fullView)">
      <SnapshotRetentionPanel
        v-if="capabilities?.features.includes('local-snapshot-retention')"
        :key="activeDetail.project.projectId"
        :project-id="activeDetail.project.projectId"
        @cleaned="snapshotInventoryVersion += 1"
      />
      </div>

      <div v-show="showStep('samples')">
      <StageSamplesPanel
        :key="activeDetail.project.projectId"
        :project-id="activeDetail.project.projectId"
        :website-id="activeDetail.project.websiteId"
        :base-url="activeDetail.project.baseUrl"
        :expected-revision="activeDetail.project.revision"
        :draft-spec="activeDetail.draftSpec"
        :stage-snapshots="activeDetail.stageSnapshots ?? {}"
        :content-continuation-snapshots="activeDetail.contentContinuationSnapshots ?? []"
        :toc-continuation-snapshots="activeDetail.tocContinuationSnapshots ?? []"
        :initial-book-url="activeBookUrl"
        :full-view="fullView"
        :on-reload="reloadActiveProject"
        @job-started="handleJobStarted"
      />
      </div>

      <section v-show="showStep('rules')" class="workflow-rules">
      <CandidatesAndAiPanel
        :key="activeDetail.project.projectId"
        :project-id="activeDetail.project.projectId"
        :website-id="activeDetail.project.websiteId"
        :expected-revision="activeDetail.project.revision"
        :candidates="activeDetail.candidates ?? []"
        :full-view="fullView"
        :on-reload="reloadActiveProject"
        @job-started="handleJobStarted"
        @ai-config-changed="aiConfigVersion += 1"
      />
      <details class="card workspace-disclosure" :open="fullView" :key="`rules-${activeDetail.project.projectId}`">
        <summary>手动编辑规则</summary>
      <RuleEditorPanel
        :key="activeDetail.project.projectId"
        :project-id="activeDetail.project.projectId"
        :expected-revision="activeDetail.project.revision"
        :draft-spec="activeDetail.draftSpec"
        :stage-snapshots="activeDetail.stageSnapshots ?? {}"
        :content-continuation-snapshots="activeDetail.contentContinuationSnapshots ?? []"
        :on-reload="reloadActiveProject"
      />
      </details>
      </section>

      <div v-show="showStep('test') || showStep('export')">
      <ChainTestAndExportPanel
        :key="activeDetail.project.projectId"
        :project-id="activeDetail.project.projectId"
        :source-id="activeDetail.project.sourceId"
        :expected-revision="activeDetail.project.revision"
        :draft-spec="activeDetail.draftSpec"
        :current-version-id="activeDetail.project.currentVersionId ?? null"
        :versions="activeDetail.versions ?? []"
        :latest-test-run="activeDetail.latestTestRun ?? null"
        :test-runs="activeDetail.testRuns ?? []"
        :test-cases-enabled="capabilities?.features.includes('local-test-cases')"
        :exports="activeDetail.exports ?? []"
        :adapters="capabilities?.adapters ?? []"
        :stage-snapshots="activeDetail.stageSnapshots ?? {}"
        :initial-book-url="activeBookUrl"
        :section="fullView ? 'all' : step === 'export' ? 'export' : 'test'"
        :on-reload="reloadActiveProject"
        @trigger-repair="handleTriggerRepair"
      />
      </div>

      <div v-show="showTools && (tool === 'debug' || fullView)">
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
      </div>

      <div v-show="showTools && (tool === 'jobs' || fullView)">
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
      </div>

      <div v-show="showTools && (tool === 'community' || fullView)">
      <CommunitySubmissionPanel
        :key="`sub-${activeDetail.project.projectId}`"
        :source-id="activeDetail.project.sourceId"
        :project-name="activeDetail.project.name"
        :current-version-id="activeDetail.project.currentVersionId ?? null"
        :versions="activeDetail.versions ?? []"
      />
      </div>
    </div>

    <div v-if="capabilities" v-show="showTools && (!activeDetail || tool === 'data' || fullView)" class="card" data-testid="workbench-file-import-panel">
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

    <div v-show="showTools && (!activeDetail || tool === 'data' || fullView)">
    <ProjectBackupPanel
      v-if="capabilities?.features.includes('local-project-backup-restore')"
      :project-id="activeDetail?.project.projectId"
      :project-revision="activeDetail?.project.revision"
      :snapshot-inventory-version="snapshotInventoryVersion"
      @restored="handleProjectRestored"
    />
    </div>

    <details v-if="capabilities" v-show="showTools && (!activeDetail || tool === 'data' || fullView)" class="card workspace-disclosure" :open="fullView">
      <summary>引擎连接与采集说明</summary>
      <div data-testid="capabilities-box">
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
    </details>

    <details v-show="showTools && (tool === 'debug' || fullView)" class="card workspace-disclosure" :open="fullView">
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
import { computed, nextTick, onMounted, ref, watch } from 'vue';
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
const manageProjects = ref(false);
const projectFormError = ref('');

const stepIds = ['samples', 'rules', 'test', 'export', 'tools'] as const;
type WorkspaceStep = typeof stepIds[number];
const toolTabs = [
  { id: 'debug', label: '调试与修复' },
  { id: 'jobs', label: '后台任务' },
  { id: 'data', label: '导入、备份与样本清理' },
  { id: 'community', label: '社区投稿' },
] as const;
const step = ref<WorkspaceStep>('samples');
const tool = ref<typeof toolTabs[number]['id']>('debug');
const fullView = computed(() => route.query.view === 'all');
const showTools = computed(() => fullView.value || step.value === 'tools');
const showProjectManager = computed(() => !activeDetail.value || manageProjects.value || fullView.value);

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

const sampleStages = [
  { id: 'search', label: '搜索页' }, { id: 'detail', label: '详情页' },
  { id: 'toc', label: '目录页' }, { id: 'content', label: '正文页' },
] as const;
const missingSamples = computed(() =>
  sampleStages.filter((item) => !activeDetail.value?.stageSnapshots?.[item.id]),
);
const hasBookSamples = computed(() => ['detail', 'toc', 'content'].every((id) =>
  Boolean(activeDetail.value?.stageSnapshots?.[id]),
));
const hasCurrentPass = computed(() => ['PASSED', 'PARTIAL_PASSED'].includes(activeDetail.value?.project.verificationStatus ?? ''));
const hasRuleCandidate = computed(() => Boolean(activeDetail.value?.candidates?.some((candidate) => candidate.status === 'APPLIED')));
const workflowSteps = computed(() => [
  { id: 'samples', label: '采集样本', progress: `已保存 ${4 - missingSamples.value.length} / 4` },
  { id: 'rules', label: '生成规则', progress: hasRuleCandidate.value ? '候选已应用' : '根据样本识别' },
  { id: 'test', label: '运行联测', progress: verificationLabel(activeDetail.value?.project.verificationStatus ?? '') },
  { id: 'export', label: '导出书源', progress: activeDetail.value?.exports?.length ? '有可下载文件' : '选择阅读器格式' },
] as const);
const nextStep = computed(() => {
  if (step.value === 'samples' && hasBookSamples.value) return { id: 'rules', label: '去生成规则' } as const;
  if (step.value === 'rules') return { id: 'test', label: '去运行联测' } as const;
  if (step.value === 'test' && hasCurrentPass.value) return { id: 'export', label: '去导出书源' } as const;
  return null;
});
const currentGuide = computed(() => {
  switch (step.value) {
    case 'samples':
      if (!missingSamples.value.length) return '四个页面样本已保存，可以开始生成规则。';
      if (hasBookSamples.value) return '详情、目录、正文已就绪。可以从书籍链接开始，也可以补采搜索页。';
      return `依次保存各页面的样本。还缺少${missingSamples.value.map((item) => item.label).join('、')}。`;
    case 'rules': return '从已保存的样本生成规则，查看提取结果后应用到草稿。';
    case 'test': return '填写采集搜索页时用的关键词，或填写书籍链接，再检查各页面能否接上。';
    case 'export': return '选择阅读器格式。要保留一份可回放的规则，可先保存为正式版本。';
    default: return '';
  }
});

function showStep(item: WorkspaceStep) {
  return fullView.value || step.value === item;
}

function requestedStep(value: unknown): WorkspaceStep | undefined {
  return stepIds.find((id) => id === value);
}

function initialStep(detail: ProjectDetailResponse): WorkspaceStep {
  if (['PASSED', 'PARTIAL_PASSED'].includes(detail.project.verificationStatus)) return 'export';
  if (detail.latestTestRun || detail.versions?.length || detail.candidates?.some((candidate) => candidate.status === 'APPLIED')) return 'test';
  return ['detail', 'toc', 'content'].every((id) => detail.stageSnapshots?.[id]) ? 'rules' : 'samples';
}

function selectStep(next: WorkspaceStep, scroll = false) {
  step.value = next;
  void router.replace({ query: { ...route.query, view: undefined, step: next } });
  if (scroll) void nextTick(() => document.querySelector('.workflow-nav')?.scrollIntoView({ block: 'nearest' }));
}

function toggleFullView() {
  void router.replace({ query: { ...route.query, view: fullView.value ? undefined : 'all', step: step.value } });
}

watch(() => route.query.step, (value) => {
  const next = requestedStep(value);
  if (next) step.value = next;
});

async function handleProjectRestored(projectId: string) {
  await openProject(projectId);
  await refreshProjects();
}

function handleJobStarted(jobId: string) {
  watchedJobId.value = jobId;
  if (!fullView.value) {
    tool.value = 'jobs';
    selectStep('tools', true);
  }
}

function handleTriggerRepair(payload: Omit<RepairTriggerInput, 'seq'>) {
  repairTrigger.value = {
    ...payload,
    seq: ++repairTriggerSeq,
  };
  if (!fullView.value) {
    tool.value = 'debug';
    selectStep('tools', true);
  }
}
const newProjectName = ref('');
const newProjectBaseUrl = ref('');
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
  if (status === 'PASSED') return '四段通过';
  if (status === 'PARTIAL_PASSED') return '三段通过 · 搜索未验证';
  if (status === 'FAILED') return '联测有错误';
  if (status === 'STALE') return '需要重新联测';
  return '待联测';
}

async function refreshProjects(expectedSeq?: number) {
  const list = await listProjects();
  if (expectedSeq !== undefined && expectedSeq !== projectSwitchSeq) return;
  projects.value = list;
}

async function refreshProjectList() {
  try {
    await refreshProjects();
  } catch (err) {
    errorText.value = err instanceof ApiClientError ? err.message : String(err);
  }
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
    const linkedStep = route.query.projectId === projectId ? requestedStep(route.query.step) : undefined;
    activeDetail.value = detail;
    step.value = linkedStep ?? initialStep(detail);
    manageProjects.value = false;
    tool.value = 'debug';
    communityUpdateState.value = null;
    void router.replace({ query: { ...route.query, projectId, step: linkedStep } });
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
  projectFormError.value = '';
  const book = newProjectBookUrl.value.trim();
  const website = newProjectBaseUrl.value.trim();
  let origin: URL;
  try {
    const entry = book || website;
    if (!entry) throw new Error('empty');
    origin = new URL(entry.includes('://') ? entry : `https://${entry}`);
    if (origin.protocol !== 'https:' || origin.username || origin.password) throw new Error('invalid');
  } catch {
    projectFormError.value = '请输入有效的 HTTPS 网站网址或书籍详情页网址。';
    return;
  }
  const seq = ++projectSwitchSeq;
  requestedProjectId.value = null;
  busy.value = true;
  errorText.value = '';
  try {
    const detail = await createProject({
      name: newProjectName.value.trim() || origin.hostname,
      baseUrl: origin.origin,
      bookUrl: book ? origin.href : undefined,
      fetchStrategy: 'http',
    });
    if (seq !== projectSwitchSeq) return;
    requestedProjectId.value = detail.project.projectId;
    activeDetail.value = detail;
    step.value = 'samples';
    manageProjects.value = false;
    communityUpdateState.value = null;
    newProjectName.value = '';
    newProjectBaseUrl.value = '';
    newProjectBookUrl.value = '';
    void router.replace({ query: { ...route.query, projectId: detail.project.projectId, step: undefined } });
    await refreshProjects(seq);
  } catch (err) {
    if (seq !== projectSwitchSeq) return;
    projectFormError.value = err instanceof ApiClientError ? err.message : String(err);
  } finally {
    if (seq === projectSwitchSeq) {
      busy.value = false;
    }
  }
}

async function connectWorkbench() {
  if (!localEnginePage) return;
  errorText.value = '';
  statusText.value = '正在连接本地引擎…';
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
}

onMounted(connectWorkbench);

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

<style scoped>
.studio-workbench { --studio-accent: #2357b4; --studio-ink: #17253b; --studio-muted: #516079; --studio-line: #d9e2ef; color: var(--studio-ink); }
.workspace-top, .workspace-section-header, .project-heading-main { display: flex; align-items: center; justify-content: space-between; gap: 14px; flex-wrap: wrap; }
.workspace-top { margin-bottom: 20px; }
.workspace-top h1, .project-heading h2, .project-manager h2 { margin: 0; letter-spacing: -.035em; line-height: 1.28; }
.workspace-top h1 { font-size: clamp(1.65rem, 3vw, 2.15rem); }
.workspace-description { margin: 6px 0 0; color: var(--studio-muted); }
.workspace-actions, .project-metadata, .tool-nav { display: flex; align-items: center; gap: 10px; flex-wrap: wrap; }
.workspace-actions a, .workspace-message a:not(.studio-button) { color: var(--studio-accent); text-decoration-thickness: 1px; text-underline-offset: 3px; }
.connection-state, .verification-badge { display: inline-flex; align-items: center; gap: 6px; align-self: start; line-height: 1.4; padding: 6px 10px; border-radius: 20px; font-size: .82rem; background: #eef2f8; color: #475569; }
.connection-state::before { content: ''; width: 7px; height: 7px; border-radius: 50%; background: #7b899a; }
.connection-state.connected, .verification-badge[data-state='PASSED'], .verification-badge[data-state='PARTIAL_PASSED'] { color: #0b6043; background: #e7f6ed; }
.connection-state.connected::before { background: #25805a; }
.verification-badge[data-state='FAILED'] { color: #9d2630; background: #fbedef; }
.verification-badge[data-state='STALE'] { color: #79501a; background: #fcf2df; }
.workspace-message { padding: 28px; }
.workspace-message h2 { margin-top: 0; }
.workspace-message a + a, .workspace-message button + a { margin-inline-start: 12px; }
.workspace-error { padding: 10px 12px; border: 1px solid #f1c7cb; background: #fff2f3; color: #952936; border-radius: 8px; overflow-wrap: anywhere; }
.project-manager { padding: 22px; }
.project-manager h2 { font-size: 1.1rem; }
.project-create { display: grid; gap: 14px; }
.project-create > button { justify-self: start; }
.project-fields { display: grid; grid-template-columns: 1.3fr 1fr; gap: 12px; }
.project-fields label, .project-entry label { min-width: 0; display: block; font-weight: 600; font-size: .93rem; }
.project-fields input, .project-entry input { display: block; width: 100%; margin-top: 6px; }
.project-entry { color: var(--studio-muted); width: fit-content; max-width: 100%; }
.project-entry label { margin-top: 10px; }
.field-note { color: var(--studio-muted); font-weight: 400; font-size: .83rem; }
.project-library { padding-top: 18px; margin-top: 18px; border-top: 1px solid var(--studio-line); }
.project-list { display: grid; grid-template-columns: repeat(auto-fit, minmax(min(250px, 100%), 1fr)); gap: 8px; margin-top: 10px; }
.project-list button { display: grid; gap: 4px; text-align: start; padding: 9px 12px; min-width: 0; }
.project-list button span, .project-identity span { color: var(--studio-muted); font-size: .85rem; overflow-wrap: anywhere; }
.project-list button[aria-current] { background: #edf3ff; border-color: #adcaef; }
.project-heading { padding: 22px; background: linear-gradient(105deg, #f3f7ff, #fff 85%); border-color: #d6e3f4; }
.project-heading h2 { font-size: clamp(1.25rem, 2vw, 1.65rem); overflow-wrap: anywhere; }
.project-identity { display: grid; gap: 5px; min-width: 0; }
.project-metadata { margin-top: 12px; color: var(--studio-muted); font-size: .84rem; }
.project-metadata span + span { border-inline-start: 1px solid #bdcde0; padding-inline-start: 10px; }
.project-metadata span[data-testid] { border: 0; padding: 0; }
.workflow-nav { display: grid; grid-template-columns: repeat(4, minmax(0, 1fr)) auto; gap: 8px; margin: 18px 0 10px; }
.workflow-nav .workflow-step { display: flex; text-align: start; align-items: center; gap: 9px; padding: 10px; min-height: 62px; }
.workflow-step strong, .workflow-step small { display: block; }
.workflow-step small { margin-top: 4px; color: var(--studio-muted); font-size: .75rem; }
.step-number { display: grid; flex: 0 0 25px; height: 25px; place-items: center; border-radius: 50%; background: #edf1f7; color: #465674; font-weight: 700; font-size: .8rem; }
.workflow-nav .workflow-step.selected, .workflow-tools[aria-pressed='true'], .tool-nav button[aria-pressed='true'] { background: #eaf2ff; border-color: #87abe9; color: #163b7a; }
.workflow-step.selected .step-number { background: var(--studio-accent); color: #fff; }
.workflow-guide { display: flex; align-items: center; justify-content: space-between; gap: 10px; flex-wrap: wrap; padding: 8px 2px 14px; }
.workflow-guide p { margin: 0; color: var(--studio-muted); line-height: 1.6; }
.tool-nav, .empty-tools { margin: 12px 0; }
.workspace-disclosure[open] > summary { margin-bottom: 12px; }
.workflow-rules > .workspace-disclosure > :deep(.card) { box-shadow: none; border: 0; padding: 0; margin: 0; }
.studio-workbench :deep(h3) { margin-top: 0; font-size: 1.08rem; }
.studio-workbench :deep(.card) { border-radius: 12px; min-width: 0; }
.studio-workbench :deep(pre) { max-width: 100%; overflow: auto; }
.studio-workbench :deep(summary) { cursor: pointer; font-weight: 600; }
.studio-workbench :deep(button), .studio-workbench :deep(.studio-button) { box-sizing: border-box; background: #fff; border: 1px solid #c8d6e7; border-radius: 8px; padding: 7px 12px; min-height: 36px; font: inherit; font-size: .88rem; color: var(--studio-ink); cursor: pointer; }
.studio-workbench :deep(.studio-button) { display: inline-flex; align-items: center; text-decoration: none; }
.studio-workbench :deep(button:not(:disabled):hover), .studio-workbench :deep(.studio-button:hover) { background: #f0f5fd; border-color: #98b3d8; }
.studio-workbench :deep(.studio-primary) { background: var(--studio-accent); border-color: var(--studio-accent); color: #fff; font-weight: 650; }
.studio-workbench :deep(.studio-primary:not(:disabled):hover) { background: #1a4594; color: #fff; }
.studio-workbench :deep(button:disabled) { opacity: .55; cursor: not-allowed; }
.studio-workbench :deep(input:not([type='radio'],[type='checkbox'],[type='file'])), .studio-workbench :deep(select), .studio-workbench :deep(textarea) { box-sizing: border-box; max-width: 100%; min-width: 0; min-height: min(36px, 100%); border: 1px solid #c8d6e7; background: #fff; color: var(--studio-ink); border-radius: 7px; padding: 7px 9px; font: inherit; font-size: .91rem; }
.studio-workbench :deep(textarea) { resize: vertical; }
.studio-workbench :deep(:focus-visible) { outline: 3px solid #7eaaed; outline-offset: 2px; }
@media (max-width: 780px) {
  .workflow-nav { grid-template-columns: repeat(2, minmax(0, 1fr)); }
  .workflow-tools { grid-column: 1 / -1; }
  .project-fields { grid-template-columns: minmax(0, 1fr); }
  .studio-workbench :deep([style*='grid-template-columns']) { grid-template-columns: minmax(0, 1fr) !important; }
}
@media (max-width: 480px) {
  .project-heading, .project-manager { padding: 16px; }
  .workspace-top { gap: 8px; margin-bottom: 12px; }
  .workspace-actions { align-items: start; }
  .workflow-nav { margin-top: 12px; }
  .workflow-guide button { margin-left: auto; }
}
</style>
