<template>
  <div class="card" data-testid="stage-samples-panel">
    <h3>保存网页样本</h3>
    <div class="sample-tabs" aria-label="样本页面">
      <button
        v-for="st in stages"
        :key="st.key"
        type="button"
        :data-testid="`sample-tab-${st.key}`"
        :aria-pressed="activeStage === st.key"
        @click="selectStage(st.key)"
      >
        {{ st.label }}
        <span v-if="stageSnapshots[st.key]" class="sample-saved">已保存</span>
      </button>
    </div>
    <p v-if="!fullView" class="sample-guide">{{ stageInstructions[activeStage] }}</p>

    <div style="display: grid; gap: 8px;">
      <details
        v-if="activeStage === 'search'"
        class="sample-disclosure"
        :open="fullView"
        data-testid="search-request-capture-box"
      >
        <summary>使用已保存的搜索规则采集</summary>
        <div style="display: flex; justify-content: space-between; align-items: center; flex-wrap: wrap; gap: 6px;">
          <strong>按草稿搜索配置一键采集搜索页</strong>
          <span style="font-size: 0.85em; color: #475569;">
            使用当前已保存草稿的请求方法、跨站声明、表单字段与编码配置（编辑后请先保存草稿）
          </span>
        </div>
        <div
          style="font-size: 0.88em; color: #334155; margin-top: 6px; word-break: break-all;"
          data-testid="search-capture-draft-summary"
        >
          方法：<code>{{ draftSearchSummary.method }}</code> ·
          目标：<code>{{ draftSearchSummary.urlTemplate || '未配置' }}</code> ·
          来源策略：
          <code v-if="draftSearchSummary.allowedOrigin">跨站 {{ draftSearchSummary.allowedOrigin }}</code>
          <code v-else>同源 ({{ baseOriginLabel }})</code> ·
          请求编码：<code>{{ draftSearchSummary.requestCharset }}</code> ·
          响应解码：<code>{{ draftSearchSummary.responseCharset }}</code>
          <div v-if="draftSearchSummary.method === 'POST' && draftSearchSummary.formFields.length > 0" style="margin-top: 4px;">
            POST 表单字段：
            <code v-for="(f, idx) in draftSearchSummary.formFields" :key="idx" style="margin-right: 6px;">
              {{ f.name }}={{ f.value }}
            </code>
          </div>
        </div>
        <div style="display: flex; gap: 8px; align-items: end; flex-wrap: wrap; margin-top: 8px;">
          <label style="flex: 1; min-width: 180px;">
            搜索测试关键词：
            <input
              v-model="searchKeyword"
              type="text"
              style="width: 100%"
              placeholder="例如：星海"
              data-testid="search-capture-keyword-input"
            />
          </label>
          <label>
            执行方式：
            <select v-model="searchCaptureMode" data-testid="search-capture-mode-select">
              <option value="http">HTTP 采集</option>
              <option value="playwright" :disabled="draftSearchSummary.method === 'POST'">
                Playwright（仅 GET）
              </option>
            </select>
          </label>
          <button
            type="button"
            :disabled="busy || !searchKeyword.trim()"
            data-testid="capture-search-request-btn"
            @click="submitSearchRequestCapture"
          >
            按草稿搜索配置采集
          </button>
        </div>
        <div
          v-if="lastSearchCaptureResult"
          style="margin-top: 8px; padding: 6px 8px; background: #ecfdf5; border: 1px solid #a7f3d0; border-radius: 4px; font-size: 0.88em; word-break: break-all;"
          data-testid="search-capture-result-box"
        >
          <div>
            <strong>实际执行搜索请求：</strong>
            <code>{{ lastSearchCaptureResult.searchRequest?.method ?? draftSearchSummary.method }}</code>
            <code>{{ lastSearchCaptureResult.searchRequest?.url ?? lastSearchCaptureResult.snapshot.pageUrl }}</code>
            <span v-if="lastSearchCaptureResult.searchRequest?.statusCode">
              (HTTP {{ lastSearchCaptureResult.searchRequest.statusCode }})
            </span>
          </div>
          <div v-if="lastSearchCaptureResult.searchRequest?.finalUrl && lastSearchCaptureResult.searchRequest.finalUrl !== lastSearchCaptureResult.searchRequest.url">
            重定向落点 URL：<code>{{ lastSearchCaptureResult.searchRequest.finalUrl }}</code>
            <span v-if="(lastSearchCaptureResult.searchRequest.observedRedirects ?? []).length > 0">
              （经 {{ lastSearchCaptureResult.searchRequest.observedRedirects!.length }} 跳）
            </span>
          </div>
          <div v-if="lastSearchCaptureResult.searchRequest?.bodyText">
            POST 表单体：<code>{{ lastSearchCaptureResult.searchRequest.bodyText }}</code>
          </div>
          <div>
            请求编码：<code>{{ lastSearchCaptureResult.searchRequest?.requestCharset ?? draftSearchSummary.requestCharset }}</code> ·
            响应解码：<code>{{ lastSearchCaptureResult.decodedCharset ?? lastSearchCaptureResult.searchRequest?.responseCharset ?? lastSearchCaptureResult.snapshot.encoding }}</code>
            <span v-if="lastSearchCaptureResult.searchRequest?.replacementCount">
              · 替换字符数：{{ lastSearchCaptureResult.searchRequest.replacementCount }}
            </span>
          </div>
        </div>
      </details>

      <label>
        {{ stages.find((item) => item.key === activeStage)?.label }}网址
        <input
          v-model="pageUrl"
          type="text"
          style="width: 100%"
          :data-testid="`sample-url-input-${activeStage}`"
          placeholder="https://example.com/..."
        />
      </label>

      <div style="display: flex; gap: 12px; align-items: center; flex-wrap: wrap;">
        <label>
          采集方式
          <select v-model="captureMode" data-testid="sample-mode-select">
            <option value="http">从网址采集</option>
            <option value="manual">粘贴或上传源码</option>
            <option value="playwright">通过浏览器采集</option>
          </select>
        </label>

      </div>
      <details class="sample-disclosure" :open="fullView">
        <summary>格式、编码与浏览器设置</summary>
        <div class="sample-options">
        <label v-if="captureMode === 'http'">
          HTTP 响应解码：
          <select v-model="httpResponseEncoding" data-testid="sample-response-encoding-select">
            <option value="auto">auto（沿用草稿/默认）</option>
            <option value="utf-8">utf-8</option>
            <option value="gbk">gbk</option>
          </select>
        </label>

        <label v-if="captureMode === 'manual'">
          文件读取编码：
          <select v-model="fileUploadEncoding" data-testid="sample-file-encoding-select">
            <option value="utf-8">utf-8</option>
            <option value="gbk">gbk</option>
          </select>
        </label>

        <label>
          样本格式：
          <select v-model="sampleFormat" data-testid="sample-format-select">
            <option value="auto">auto（自动识别 HTML/JSON）</option>
            <option value="html">html</option>
            <option value="json">json</option>
          </select>
        </label>

        <label v-if="captureMode === 'playwright'">
          等待选择器（可选）：
          <input v-model="waitSelector" type="text" data-testid="sample-wait-selector" placeholder="#dynamic-list" />
        </label>
        </div>
        <BrowserProfilePanel
          :website-id="websiteId"
          :base-url="baseUrl"
          :suggested-url="pageUrl"
          :refresh-trigger="profileRefreshTrigger"
        />
      </details>

        <label v-if="captureMode === 'manual'">
          上传 HTML 或 JSON 文件
          <input
            type="file"
            accept=".html,.htm,.json,text/html,application/json"
            data-testid="sample-file-upload"
            @change="handleFileUpload"
          />
        </label>

      <label v-if="captureMode === 'manual'">
        或粘贴页面源码
        <textarea
          ref="sampleHtmlTextareaEl"
          v-model="htmlContent"
          rows="6"
          style="width: 100%; font-family: monospace;"
          data-testid="sample-html-textarea"
          placeholder="在此粘贴 HTML 或 JSON，或使用上方文件上传..."
        ></textarea>
      </label>

      <div v-if="activeStage === 'search'" style="font-size: 0.9em; color: #475569;" data-testid="search-optional-hint">
        已知书籍链接时，可以先保存详情、目录和正文样本。
      </div>

      <div style="display: flex; gap: 8px; align-items: center; flex-wrap: wrap;">
        <button
          type="button" class="studio-primary"
          :disabled="busy"
          data-testid="capture-sample-btn"
          @click="submitCapture('primary')"
        >
          {{ captureMode === 'manual' ? '保存样本' : '采集并保存样本' }}
        </button>
        <button
          v-if="activeStage === 'toc' && stageSnapshots.detail"
          type="button"
          :disabled="busy"
          data-testid="reuse-detail-for-toc-btn"
          @click="reuseDetailSnapshotForToc"
        >
          目录就在详情页，使用同一份样本
        </button>
        <button
          type="button"
          :disabled="busy"
          data-testid="capture-sample-job-btn"
          @click="submitCaptureJob"
        >
          后台采集
        </button>
        <button
          v-if="currentBoundSnapshot"
          type="button"
          :disabled="busy"
          data-testid="load-bound-snapshot-btn"
          @click="loadBoundSnapshotHtml"
        >
          查看已保存样本
        </button>
        <button
          v-if="activeStage === 'toc'"
          type="button"
          :disabled="busy"
          data-testid="capture-toc-continuation-btn"
          @click="submitCapture('continuation')"
        >
          添加为目录续页样本
        </button>
        <button
          v-if="activeStage === 'toc'"
          type="button"
          :disabled="busy"
          data-testid="auto-capture-toc-pages-btn"
          @click="runAutoCaptureTocPages"
        >
          按翻页规则自动采集目录续页
        </button>
        <button
          v-if="activeStage === 'content'"
          type="button"
          :disabled="busy"
          data-testid="capture-content-continuation-btn"
          @click="submitCapture('continuation')"
        >
          添加为正文续页样本
        </button>
        <button
          v-if="activeStage === 'content'"
          type="button"
          :disabled="busy"
          data-testid="auto-capture-content-pages-btn"
          @click="runAutoCaptureContentPages"
        >
          按续页规则自动采集续页
        </button>
      </div>

      <div
        v-if="captureError"
        class="card"
        style="border-color: #dc2626; background: #fef2f2; margin-top: 6px; margin-bottom: 0;"
        data-testid="sample-capture-error-card"
      >
        <div style="display: flex; gap: 8px; align-items: center; flex-wrap: wrap;">
          <strong style="color: #991b1b;" data-testid="capture-error-category">
            {{ errorCategoryLabel(captureError) }}
          </strong>
          <span v-if="captureError.step" data-testid="capture-error-step">
            · 失败步骤：<code>{{ stepLabel(captureError.step) }} ({{ captureError.step }})</code>
          </span>
          <span v-if="captureError.fieldPath" data-testid="capture-error-field-path">
            · 字段：<code>{{ captureError.fieldPath }}</code>
          </span>
        </div>
        <p style="color: #b91c1c; margin: 6px 0;" data-testid="sample-capture-error">
          {{ captureError.code }}: {{ captureError.message }}
        </p>
        <p v-if="captureError.recoveryHint" style="color: #7f1d1d; margin: 6px 0;" data-testid="capture-error-hint">
          {{ captureError.recoveryHint }}
        </p>
        <div style="display: flex; gap: 8px; align-items: center; flex-wrap: wrap; margin-top: 6px;">
          <button
            type="button"
            :disabled="busy"
            data-testid="recover-manual-paste-btn"
            @click="switchToManualPaste"
          >
            改用人工粘贴 HTML（保留当前 URL）
          </button>
          <label style="font-size: 0.9em;">
            或直接上传 HTML / JSON 文件恢复：
            <input
              type="file"
              accept=".html,.htm,.json,text/html,application/json"
              :disabled="busy"
              data-testid="recover-file-upload-input"
              @change="handleRecoveryFileUpload"
            />
          </label>
          <button
            v-if="captureError.category === 'profile_locked' && captureError.details?.lockOwner === 'interactive'"
            type="button"
            :disabled="busy"
            data-testid="recover-close-profile-btn"
            @click="closeLockedProfileFromError"
          >
            关闭交互浏览器并刷新状态
          </button>
        </div>
      </div>
      <p v-else-if="localError" style="color: #b91c1c;" data-testid="sample-capture-error">{{ localError }}</p>
      <p v-if="localNotice" style="color: #047857;" data-testid="sample-capture-notice">{{ localNotice }}</p>

      <div
        v-if="activeStage === 'toc' && autoCaptureTocResult"
        class="card"
        style="margin-top: 6px; margin-bottom: 0;"
        data-testid="auto-capture-toc-pagination-result"
      >
        <div>
          <strong>自动目录翻页采集结果：</strong>
          新增/更新 {{ (autoCaptureTocResult.capturedSnapshots ?? []).length }} 页 ·
          校验范围：<code>{{ autoCaptureTocResult.tocPagination.verificationScope }}</code> ·
          合并章数：{{ autoCaptureTocResult.tocPagination.totalUniqueChapters }} 章（去重 {{ autoCaptureTocResult.tocPagination.duplicateChaptersRemoved }}）·
          停止原因：<code>{{ autoCaptureTocResult.tocPagination.stopReason }}</code>
        </div>
        <div v-if="autoCaptureTocResult.tocPagination.missingNextUrl">
          未命中目录续页：<code>{{ autoCaptureTocResult.tocPagination.missingNextUrl }}</code>
        </div>
      </div>

      <div
        v-if="activeStage === 'toc'"
        class="card"
        style="margin-top: 6px; margin-bottom: 0;"
        data-testid="toc-continuation-box"
      >
        <div style="display: flex; justify-content: space-between; align-items: center; gap: 8px;">
          <strong>已绑定的目录续页样本 ({{ tocContinuationList.length }} 页)</strong>
          <button
            v-if="tocContinuationList.length > 0"
            type="button"
            :disabled="busy"
            data-testid="clear-toc-continuations-btn"
            @click="clearTocContinuations"
          >
            清空目录续页
          </button>
        </div>
        <p v-if="tocContinuationList.length === 0" style="margin: 6px 0 0 0; color: #475569;">
          当前仅保存第 1 页目录样本；若配置了目录翻页规则，可在此按页序导入或自动采集第 2 页及后续目录页。
        </p>
        <ul v-else style="margin: 6px 0 0 0;" data-testid="toc-continuation-list">
          <li v-for="(snap, idx) in tocContinuationList" :key="snap.snapshotId" style="margin-bottom: 4px;">
            <strong>目录第 {{ idx + 2 }} 页</strong> ·
            <code>{{ snap.pageUrl }}</code>
            <span v-if="snap.requestedUrl && snap.requestedUrl !== snap.pageUrl" style="color: #475569;">
              （请求自 <code>{{ snap.requestedUrl }}</code>）
            </span>
            · {{ snap.byteSize }} B ·
            <code>{{ snap.sha256.slice(0, 12) }}...</code>
            <button
              type="button"
              :disabled="busy"
              style="margin-left: 6px;"
              :data-testid="`view-toc-continuation-btn-${idx}`"
              @click="loadSpecificSnapshotHtml(snap.snapshotId)"
            >
              查看内容
            </button>
            <button
              type="button"
              :disabled="busy"
              style="margin-left: 4px;"
              :data-testid="`remove-toc-continuation-btn-${idx}`"
              @click="removeTocContinuation(snap.snapshotId)"
            >
              移除
            </button>
          </li>
        </ul>
      </div>

      <div
        v-if="activeStage === 'content' && autoCaptureResult"
        class="card"
        style="margin-top: 6px; margin-bottom: 0;"
        data-testid="auto-capture-pagination-result"
      >
        <div>
          <strong>自动续页采集结果：</strong>
          新增/更新 {{ (autoCaptureResult.capturedSnapshots ?? []).length }} 页 ·
          校验范围：<code>{{ autoCaptureResult.pagination.verificationScope }}</code> ·
          停止原因：<code>{{ autoCaptureResult.pagination.stopReason }}</code>
        </div>
        <div v-if="autoCaptureResult.pagination.missingNextUrl">
          未命中续页：<code>{{ autoCaptureResult.pagination.missingNextUrl }}</code>
        </div>
      </div>

      <div
        v-if="activeStage === 'content'"
        class="card"
        style="margin-top: 6px; margin-bottom: 0;"
        data-testid="content-continuation-box"
      >
        <div style="display: flex; justify-content: space-between; align-items: center; gap: 8px;">
          <strong>已绑定的正文续页样本 ({{ continuationList.length }} 页)</strong>
          <button
            v-if="continuationList.length > 0"
            type="button"
            :disabled="busy"
            data-testid="clear-content-continuations-btn"
            @click="clearContinuations"
          >
            清空续页
          </button>
        </div>
        <p v-if="continuationList.length === 0" style="margin: 6px 0 0 0; color: #475569;">
          当前仅保存首份正文样本；若启用章节续页，可在此按页序导入或自动采集第 2 页及后续分页。
        </p>
        <ul v-else style="margin: 6px 0 0 0;" data-testid="content-continuation-list">
          <li v-for="(snap, idx) in continuationList" :key="snap.snapshotId" style="margin-bottom: 4px;">
            <strong>第 {{ idx + 2 }} 页</strong> ·
            <code>{{ snap.pageUrl }}</code>
            <span v-if="snap.requestedUrl && snap.requestedUrl !== snap.pageUrl" style="color: #475569;">
              （请求自 <code>{{ snap.requestedUrl }}</code>）
            </span>
            · {{ snap.byteSize }} B ·
            <code>{{ snap.sha256.slice(0, 12) }}...</code>
            <button
              type="button"
              :disabled="busy"
              style="margin-left: 6px;"
              :data-testid="`view-continuation-btn-${idx}`"
              @click="loadSpecificSnapshotHtml(snap.snapshotId)"
            >
              查看内容
            </button>
            <button
              type="button"
              :disabled="busy"
              style="margin-left: 4px;"
              :data-testid="`remove-continuation-btn-${idx}`"
              @click="removeContinuation(snap.snapshotId)"
            >
              移除
            </button>
          </li>
        </ul>
      </div>
    </div>

    <details class="sample-disclosure sample-inventory" :open="fullView">
      <summary>已保存的样本详情</summary>
      <div style="display: grid; grid-template-columns: repeat(auto-fit, minmax(220px, 1fr)); gap: 8px; margin-top: 6px;">
        <div
          v-for="st in stages"
          :key="st.key"
          class="card"
          style="margin-bottom: 0;"
          :data-testid="`bound-snapshot-card-${st.key}`"
        >
          <div><strong>{{ st.label }}</strong></div>
          <template v-if="stageSnapshots[st.key]">
            <div style="word-break: break-all;">URL：<code>{{ stageSnapshots[st.key]!.pageUrl }}</code></div>
            <div
              v-if="stageSnapshots[st.key]!.requestedUrl && stageSnapshots[st.key]!.requestedUrl !== stageSnapshots[st.key]!.pageUrl"
              style="font-size: 0.88em; color: #475569; word-break: break-all;"
              :data-testid="`bound-snapshot-requested-url-${st.key}`"
            >
              请求 URL：<code>{{ stageSnapshots[st.key]!.requestedUrl }}</code>
            </div>
            <div>
              来源：<code>{{ stageSnapshots[st.key]!.inputKind }}</code> ·
              格式：<code :data-testid="`bound-snapshot-format-${st.key}`">{{ stageSnapshots[st.key]!.sampleFormat ?? 'html' }}</code> ·
              编码：<code :data-testid="`bound-snapshot-encoding-${st.key}`">{{ stageSnapshots[st.key]!.encoding }}</code> ·
              {{ stageSnapshots[st.key]!.byteSize }} B
            </div>
            <div>SHA-256：<code>{{ stageSnapshots[st.key]!.sha256.slice(0, 12) }}...</code></div>
            <div
              v-if="hasSnapshotRequestEvidence(stageSnapshots[st.key]!)"
              style="font-size: 0.85em; color: #334155; margin-top: 2px; word-break: break-all;"
              :data-testid="`bound-snapshot-request-evidence-${st.key}`"
            >
              请求证据：
              <code v-if="stageSnapshots[st.key]!.requestMethod">{{ stageSnapshots[st.key]!.requestMethod }}</code>
              <span v-if="stageSnapshots[st.key]!.requestBodySha256">
                · Body SHA-256 <code>{{ stageSnapshots[st.key]!.requestBodySha256!.slice(0, 12) }}...</code>
              </span>
              <span v-if="stageSnapshots[st.key]!.observedRedirects !== undefined && stageSnapshots[st.key]!.observedRedirects !== null">
                · 重定向 <code>{{ formatObservedRedirects(stageSnapshots[st.key]!.observedRedirects!) }}</code>
              </span>
            </div>
          </template>
          <div v-else>尚未保存样本</div>
        </div>
      </div>
    </details>
  </div>
</template>

<script setup lang="ts">
import { computed, nextTick, onBeforeUnmount, ref, watch } from 'vue';
import {
  ApiClientError,
  autoCaptureContentPages,
  autoCaptureTocPages,
  captureSearchSnapshot,
  captureSnapshot,
  clearContentPages,
  clearTocPages,
  closeWebsiteProfile,
  getSnapshot,
  removeContentPage,
  removeTocPage,
  startCaptureJob,
  type AutoCaptureContentPagesResponse,
  type AutoCaptureTocPagesResponse,
  type CaptureSnapshotResponse,
  type CharsetEncoding,
  type ObservedRedirectHopDto,
  type StageSnapshotSummary,
} from '../../api/client';
import BrowserProfilePanel from './BrowserProfilePanel.vue';

type StageKey = 'search' | 'detail' | 'toc' | 'content';

interface StructuredCaptureError {
  code: string;
  message: string;
  fieldPath?: string;
  category?: string;
  step?: string;
  recoveryHint?: string;
  details?: Record<string, unknown>;
}

const props = defineProps<{
  projectId: string;
  websiteId: string;
  baseUrl: string;
  expectedRevision: number;
  draftSpec?: Record<string, unknown> | null;
  stageSnapshots: Record<string, StageSnapshotSummary>;
  contentContinuationSnapshots?: StageSnapshotSummary[];
  tocContinuationSnapshots?: StageSnapshotSummary[];
  initialBookUrl?: string;
  fullView?: boolean;
  onReload: () => Promise<void>;
}>();

const emit = defineEmits<{
  (e: 'error', message: string): void;
  (e: 'job-started', jobId: string): void;
}>();

const stages: Array<{ key: StageKey; label: string }> = [
  { key: 'search', label: '搜索页' },
  { key: 'detail', label: '详情页' },
  { key: 'toc', label: '目录页' },
  { key: 'content', label: '正文页' },
];
const stageInstructions: Record<StageKey, string> = {
  search: '在小说网站搜索一本书，把显示搜索结果的页面网址贴到下方。',
  detail: '打开搜索结果中的一本书，填写显示书名和简介的页面网址。',
  toc: '填写列出章节的页面网址。目录和书籍详情在同一页时，可以复用详情样本。',
  content: '打开目录中的一章，填写显示该章正文的页面网址。',
};

const activeStage = ref<StageKey>(
  props.initialBookUrl && !props.stageSnapshots.search ? 'detail' : 'search',
);
const captureMode = ref<'manual' | 'http' | 'playwright'>(props.fullView ? 'manual' : 'http');
const httpResponseEncoding = ref<'auto' | CharsetEncoding>('auto');
const fileUploadEncoding = ref<CharsetEncoding>('utf-8');
const sampleFormat = ref<'auto' | 'html' | 'json'>('auto');
const searchKeyword = ref('星海');
const searchCaptureMode = ref<'http' | 'playwright'>('http');
const lastSearchCaptureResult = ref<CaptureSnapshotResponse | null>(null);
const pageUrl = ref('');
const htmlContent = ref('');
const waitSelector = ref('');
const busy = ref(false);
const localError = ref('');
const captureError = ref<StructuredCaptureError | null>(null);
const localNotice = ref('');
const autoCaptureResult = ref<AutoCaptureContentPagesResponse | null>(null);
const autoCaptureTocResult = ref<AutoCaptureTocPagesResponse | null>(null);
const sampleHtmlTextareaEl = ref<HTMLTextAreaElement | null>(null);
const profileRefreshTrigger = ref(0);
let unmounted = false;

onBeforeUnmount(() => {
  unmounted = true;
});

const currentBoundSnapshot = computed(() => props.stageSnapshots[activeStage.value] ?? null);
const continuationList = computed(() => props.contentContinuationSnapshots ?? []);
const tocContinuationList = computed(() => props.tocContinuationSnapshots ?? []);

function hasSnapshotRequestEvidence(snap: StageSnapshotSummary): boolean {
  return Boolean(
    snap.requestMethod ||
      snap.requestBodySha256 ||
      (snap.observedRedirects !== undefined && snap.observedRedirects !== null),
  );
}

function formatObservedRedirects(hops: ObservedRedirectHopDto[]): string {
  if (hops.length === 0) return '0 跳 (直达)';
  const summary = hops
    .map((h) => {
      const status = h.status ?? '?';
      const methods =
        h.fromMethod && h.toMethod ? `${h.fromMethod}->${h.toMethod}` : '';
      const fromOrigin = h.fromOrigin ?? h.fromUrl ?? '';
      const toOrigin = h.toOrigin ?? h.toUrl ?? '';
      const cross = fromOrigin && toOrigin && fromOrigin !== toOrigin ? ' 跨站' : '';
      return `${status}${methods ? ` ${methods}` : ''}${cross}`;
    })
    .join(', ');
  return `${hops.length} 跳 (${summary})`;
}

const baseOriginLabel = computed(() => {
  try {
    return new URL(props.baseUrl).origin;
  } catch {
    return props.baseUrl;
  }
});

const draftSearchSummary = computed(() => {
  const spec = (props.draftSpec ?? {}) as Record<string, any>;
  const search = (spec.search ?? {}) as Record<string, any>;
  const method: 'GET' | 'POST' = search.method === 'POST' ? 'POST' : 'GET';
  const urlTemplate = typeof search.urlTemplate === 'string' ? search.urlTemplate : '';
  const allowedOrigin =
    typeof search.allowedOrigin === 'string' && search.allowedOrigin.trim()
      ? search.allowedOrigin.trim()
      : null;
  const requestCharset: CharsetEncoding = search.charset === 'gbk' ? 'gbk' : 'utf-8';
  const siteRespCharset: CharsetEncoding = spec.responseCharset === 'gbk' ? 'gbk' : 'utf-8';
  const responseCharset: CharsetEncoding =
    search.responseCharset === 'gbk' || search.responseCharset === 'utf-8'
      ? search.responseCharset
      : siteRespCharset;
  const formFields = Array.isArray(search.formFields)
    ? (search.formFields as Array<{ name?: string; value?: string }>).map((f) => ({
        name: String(f?.name ?? ''),
        value: String(f?.value ?? ''),
      }))
    : [];
  return {
    method,
    urlTemplate,
    allowedOrigin,
    requestCharset,
    responseCharset,
    formFields,
  };
});

watch(
  () => draftSearchSummary.value.method,
  (method) => {
    if (method === 'POST' && searchCaptureMode.value === 'playwright') {
      searchCaptureMode.value = 'http';
    }
  },
  { immediate: true },
);

function errorCategoryLabel(err: StructuredCaptureError): string {
  if (err.category === 'suspected_proxy_fake_ip') return '疑似代理 Fake-IP 拦截 (198.18.0.0/15)';
  if (err.category === 'address_policy_rejected') return '地址策略拒绝';
  if (err.category === 'document_navigation_conflict') return '读取 HTML 期间页面发生切换';
  if (err.category === 'timeout') return '采集超时';
  if (err.category === 'profile_locked') return '专用浏览器 Profile 被占用';
  if (err.category === 'payload_too_large') return '页面体积超出限制';
  if (err.category === 'dns_error' || err.category === 'upstream_error') return '网络/上游连接失败';
  return '采集失败';
}

function stepLabel(step: string): string {
  const map: Record<string, string> = {
    url_policy_check: '目标 URL 策略校验',
    origin_policy_check: '阶段来源 Origin 白名单校验',
    dns_resolution: 'DNS 域名解析',
    dns_policy_check: 'DNS 解析地址公网校验',
    tcp_connect: 'TCP 建立连接',
    tcp_connect_policy_check: 'TCP 固定 IP 前置校验',
    tls_handshake: 'TLS 证书校验',
    http_request: '发送 HTTP 请求',
    redirect_policy_check: '重定向目标策略校验',
    redirect_origin_check: '重定向目标 Origin 校验',
    redirect_post_check: '动态导航重定向后校验',
    search_request_build: '构造搜索请求',
    wait_selector_document_check: '等待选择器后主文档归属校验',
    document_read_check: '读取 HTML 前后主文档一致性校验',
    response_size_check: '响应体积校验',
    http_response: '读取 HTTP 响应体',
    dynamic_allowlist_check: '受控动态采集白名单校验',
    subresource_policy_check: '子资源地址策略拦截',
    profile_lock_acquire: '获取专用 Profile 独占锁',
    profile_path_isolation: 'Profile 路径隔离校验',
    profile_clear_lock_check: 'Profile 清理锁校验',
    profile_clear_site_check: 'Profile 清理站点归属校验',
    browser_navigation: '浏览器打开目标页面',
    wait_selector: '等待动态渲染选择器',
  };
  return map[step] ?? step;
}

function setStructuredCaptureError(err: unknown): string {
  if (err instanceof ApiClientError) {
    const msg = `${err.code}: ${err.message}`;
    localError.value = msg;
    const isAcquisitionError =
      err.category !== undefined ||
      err.step !== undefined ||
      err.code === 'DISALLOWED_TARGET_ADDRESS' ||
      err.code === 'DISALLOWED_TARGET_ORIGIN' ||
      err.code === 'DISALLOWED_REDIRECT_ORIGIN' ||
      err.code === 'INVALID_SEARCH_SPEC' ||
      err.code === 'SEARCH_KEYWORD_ENCODING_FAILED' ||
      err.code === 'PLAYWRIGHT_POST_UNSUPPORTED' ||
      err.code === 'FETCH_TIMEOUT' ||
      err.code === 'PROFILE_LOCKED' ||
      err.code === 'DYNAMIC_FETCH_TEST_ALLOWLIST_REQUIRED' ||
      err.code === 'DYNAMIC_REDIRECT_TARGET_DISALLOWED' ||
      err.code === 'DYNAMIC_DOCUMENT_CHANGED' ||
      err.code === 'DNS_RESOLUTION_FAILED' ||
      err.code === 'FETCH_UPSTREAM_ERROR' ||
      err.code === 'PAYLOAD_TOO_LARGE';
    captureError.value = isAcquisitionError
      ? {
          code: err.code,
          message: err.message,
          fieldPath: err.fieldPath,
          category: err.category,
          step: err.step,
          recoveryHint:
            err.recoveryHint ||
            '请核对采集目标、跨站 Origin 声明与网络状态，或直接切换为下方人工粘贴 / 上传 HTML 导入本阶段样本。',
          details: err.details,
        }
      : null;
    return msg;
  }
  const msg = String(err);
  localError.value = msg;
  captureError.value = null;
  return msg;
}

async function switchToManualPaste() {
  captureMode.value = 'manual';
  await nextTick();
  sampleHtmlTextareaEl.value?.focus();
}

function handleRecoveryFileUpload(event: Event) {
  captureMode.value = 'manual';
  handleFileUpload(event);
}

async function closeLockedProfileFromError() {
  const reqWebsiteId = props.websiteId;
  busy.value = true;
  try {
    await closeWebsiteProfile(reqWebsiteId);
    if (unmounted || props.websiteId !== reqWebsiteId) return;
    profileRefreshTrigger.value += 1;
    captureError.value = null;
    localError.value = '';
    localNotice.value = '已关闭交互浏览器并释放 Profile 独占锁，现在可重试动态采集。';
  } catch (err) {
    if (unmounted || props.websiteId !== reqWebsiteId) return;
    setStructuredCaptureError(err);
  } finally {
    if (!unmounted) {
      busy.value = false;
    }
  }
}

function defaultUrlForStage(stage: StageKey): string {
  const clean = props.baseUrl.replace(/\/$/, '');
  if (stage === 'search') return `${clean}/search?q=%E6%98%9F%E6%B5%B7`;
  if (stage === 'detail') return props.initialBookUrl || `${clean}/book/1001.html`;
  if (stage === 'toc') return props.stageSnapshots.detail?.pageUrl || props.initialBookUrl || `${clean}/book/1001/toc.html`;
  return `${clean}/book/1001/ch-1.html`;
}

async function reuseDetailSnapshotForToc() {
  const detailSnap = props.stageSnapshots.detail;
  if (!detailSnap) return;
  await loadSpecificSnapshotHtml(detailSnap.snapshotId);
}

function syncFieldsFromSnapshot() {
  const bound = props.stageSnapshots[activeStage.value];
  pageUrl.value = bound ? bound.pageUrl : defaultUrlForStage(activeStage.value);
  sampleFormat.value =
    bound?.sampleFormat === 'json' || bound?.sampleFormat === 'html' ? bound.sampleFormat : 'auto';
}

watch(
  () => [activeStage.value, props.websiteId, props.initialBookUrl],
  () => {
    localError.value = '';
    captureError.value = null;
    localNotice.value = '';
    syncFieldsFromSnapshot();
  },
  { immediate: true },
);

function selectStage(stage: StageKey) {
  if (stage !== activeStage.value) {
    htmlContent.value = '';
  }
  activeStage.value = stage;
}

function handleFileUpload(event: Event) {
  const target = event.target as HTMLInputElement;
  const file = target.files?.[0];
  if (!file) return;
  if (file.name.toLowerCase().endsWith('.json')) {
    sampleFormat.value = 'json';
  }
  const reader = new FileReader();
  const encoding = fileUploadEncoding.value;
  reader.onload = () => {
    htmlContent.value = typeof reader.result === 'string' ? reader.result : '';
    localNotice.value = `已按 ${encoding} 读取本地文件 ${file.name}（${htmlContent.value.length} 字符）`;
  };
  reader.readAsText(file, encoding);
}

async function submitSearchRequestCapture() {
  const reqWebsiteId = props.websiteId;
  const kw = searchKeyword.value.trim();
  if (!kw) return;
  busy.value = true;
  localError.value = '';
  captureError.value = null;
  localNotice.value = '';
  try {
    const res = await captureSearchSnapshot(reqWebsiteId, {
      keyword: kw,
      mode: searchCaptureMode.value,
      waitSelector:
        searchCaptureMode.value === 'playwright' && waitSelector.value.trim()
          ? waitSelector.value.trim()
          : undefined,
      expectedRevision: props.expectedRevision,
    });
    if (unmounted || props.websiteId !== reqWebsiteId) return;
    lastSearchCaptureResult.value = res;
    pageUrl.value = res.snapshot.pageUrl;
    await props.onReload();
    if (unmounted || props.websiteId !== reqWebsiteId) return;
    if (searchCaptureMode.value === 'playwright') {
      profileRefreshTrigger.value += 1;
    }
    const reqMethod = res.searchRequest?.method ?? draftSearchSummary.value.method;
    const dec = res.decodedCharset ?? res.snapshot.encoding;
    localNotice.value = `已按草稿 ${reqMethod} 搜索配置采集并保存 search 快照（解码 ${dec}，${res.snapshot.byteSize} B, status=${res.verificationStatus}）`;
  } catch (err) {
    if (unmounted || props.websiteId !== reqWebsiteId) return;
    if (searchCaptureMode.value === 'playwright') {
      profileRefreshTrigger.value += 1;
    }
    const msg = setStructuredCaptureError(err);
    emit('error', msg);
  } finally {
    if (!unmounted) {
      busy.value = false;
    }
  }
}

async function loadBoundSnapshotHtml() {
  const snap = currentBoundSnapshot.value;
  if (!snap) return;
  await loadSpecificSnapshotHtml(snap.snapshotId);
}

async function loadSpecificSnapshotHtml(snapshotId: string) {
  const reqWebsiteId = props.websiteId;
  busy.value = true;
  localError.value = '';
  try {
    const res = await getSnapshot(snapshotId);
    if (unmounted || props.websiteId !== reqWebsiteId) return;
    pageUrl.value = res.snapshot.pageUrl;
    htmlContent.value = res.html;
    sampleFormat.value =
      res.snapshot.sampleFormat === 'json' || res.snapshot.sampleFormat === 'html'
        ? res.snapshot.sampleFormat
        : 'auto';
    captureMode.value = 'manual';
    localNotice.value = `已加载快照 ${res.snapshot.snapshotId.slice(0, 8)} (${res.snapshot.byteSize} B)`;
  } catch (err) {
    if (unmounted || props.websiteId !== reqWebsiteId) return;
    localError.value = err instanceof ApiClientError ? `${err.code}: ${err.message}` : String(err);
  } finally {
    if (!unmounted) {
      busy.value = false;
    }
  }
}

async function submitCapture(role: 'primary' | 'continuation' = 'primary') {
  const reqWebsiteId = props.websiteId;
  const effectiveContentRole = activeStage.value === 'content' ? role : 'primary';
  const effectiveTocRole = activeStage.value === 'toc' ? role : 'primary';
  busy.value = true;
  localError.value = '';
  captureError.value = null;
  localNotice.value = '';
  try {
    const res = await captureSnapshot(reqWebsiteId, {
      stage: activeStage.value,
      mode: captureMode.value,
      pageUrl: pageUrl.value.trim(),
      html: captureMode.value === 'manual' ? htmlContent.value : undefined,
      waitSelector: captureMode.value === 'playwright' && waitSelector.value.trim() ? waitSelector.value.trim() : undefined,
      responseEncoding:
        captureMode.value === 'http' && httpResponseEncoding.value !== 'auto'
          ? httpResponseEncoding.value
          : undefined,
      sampleFormat: sampleFormat.value === 'auto' ? undefined : sampleFormat.value,
      expectedRevision: props.expectedRevision,
      contentPageRole: effectiveContentRole,
      tocPageRole: effectiveTocRole,
    });
    if (unmounted || props.websiteId !== reqWebsiteId) return;
    await props.onReload();
    if (unmounted || props.websiteId !== reqWebsiteId) return;
    if (captureMode.value === 'playwright') {
      profileRefreshTrigger.value += 1;
    }
    const label =
      effectiveContentRole === 'continuation'
        ? '正文续页'
        : effectiveTocRole === 'continuation'
          ? '目录续页'
          : res.snapshot.stage;
    localNotice.value = `已保存 ${label} 快照 (${res.snapshot.byteSize} B, status=${res.verificationStatus})`;
  } catch (err) {
    if (unmounted || props.websiteId !== reqWebsiteId) return;
    if (captureMode.value === 'playwright') {
      profileRefreshTrigger.value += 1;
    }
    const msg = setStructuredCaptureError(err);
    emit('error', msg);
  } finally {
    if (!unmounted) {
      busy.value = false;
    }
  }
}

async function runAutoCaptureContentPages() {
  const reqWebsiteId = props.websiteId;
  busy.value = true;
  localError.value = '';
  captureError.value = null;
  localNotice.value = '';
  autoCaptureResult.value = null;
  try {
    const mode = captureMode.value === 'playwright' ? 'playwright' : 'http';
    const res = await autoCaptureContentPages(reqWebsiteId, {
      mode,
      waitSelector: mode === 'playwright' && waitSelector.value.trim() ? waitSelector.value.trim() : undefined,
      expectedRevision: props.expectedRevision,
    });
    if (unmounted || props.websiteId !== reqWebsiteId) return;
    autoCaptureResult.value = res;
    await props.onReload();
    if (unmounted || props.websiteId !== reqWebsiteId) return;
    if (mode === 'playwright') {
      profileRefreshTrigger.value += 1;
    }
    localNotice.value = `自动续页采集完成：共采集 ${(res.capturedSnapshots ?? []).length} 页，停止原因 ${res.pagination.stopReason}`;
  } catch (err) {
    if (unmounted || props.websiteId !== reqWebsiteId) return;
    profileRefreshTrigger.value += 1;
    const msg = setStructuredCaptureError(err);
    emit('error', msg);
  } finally {
    if (!unmounted) {
      busy.value = false;
    }
  }
}

async function removeContinuation(snapshotId: string) {
  const reqProjectId = props.projectId;
  busy.value = true;
  localError.value = '';
  localNotice.value = '';
  try {
    await removeContentPage(reqProjectId, snapshotId, { expectedRevision: props.expectedRevision });
    if (unmounted || props.projectId !== reqProjectId) return;
    await props.onReload();
    if (unmounted || props.projectId !== reqProjectId) return;
    localNotice.value = '已移除指定正文续页样本。';
  } catch (err) {
    if (unmounted || props.projectId !== reqProjectId) return;
    localError.value = err instanceof ApiClientError ? `${err.code}: ${err.message}` : String(err);
  } finally {
    if (!unmounted) {
      busy.value = false;
    }
  }
}

async function clearContinuations() {
  const reqProjectId = props.projectId;
  busy.value = true;
  localError.value = '';
  localNotice.value = '';
  try {
    await clearContentPages(reqProjectId, { expectedRevision: props.expectedRevision });
    if (unmounted || props.projectId !== reqProjectId) return;
    autoCaptureResult.value = null;
    await props.onReload();
    if (unmounted || props.projectId !== reqProjectId) return;
    localNotice.value = '已清空全部正文续页样本。';
  } catch (err) {
    if (unmounted || props.projectId !== reqProjectId) return;
    localError.value = err instanceof ApiClientError ? `${err.code}: ${err.message}` : String(err);
  } finally {
    if (!unmounted) {
      busy.value = false;
    }
  }
}

async function runAutoCaptureTocPages() {
  const reqWebsiteId = props.websiteId;
  busy.value = true;
  localError.value = '';
  captureError.value = null;
  localNotice.value = '';
  autoCaptureTocResult.value = null;
  try {
    const mode = captureMode.value === 'playwright' ? 'playwright' : 'http';
    const res = await autoCaptureTocPages(reqWebsiteId, {
      mode,
      waitSelector: mode === 'playwright' && waitSelector.value.trim() ? waitSelector.value.trim() : undefined,
      expectedRevision: props.expectedRevision,
      maxPages: 10,
    });
    if (unmounted || props.websiteId !== reqWebsiteId) return;
    autoCaptureTocResult.value = res;
    await props.onReload();
    if (unmounted || props.websiteId !== reqWebsiteId) return;
    if (mode === 'playwright') {
      profileRefreshTrigger.value += 1;
    }
    localNotice.value = `自动目录翻页采集完成：共采集 ${(res.capturedSnapshots ?? []).length} 页，合并 ${res.tocPagination.totalUniqueChapters} 章（停止原因 ${res.tocPagination.stopReason}）`;
  } catch (err) {
    if (unmounted || props.websiteId !== reqWebsiteId) return;
    profileRefreshTrigger.value += 1;
    const msg = setStructuredCaptureError(err);
    emit('error', msg);
  } finally {
    if (!unmounted) {
      busy.value = false;
    }
  }
}

async function removeTocContinuation(snapshotId: string) {
  const reqProjectId = props.projectId;
  busy.value = true;
  localError.value = '';
  localNotice.value = '';
  try {
    await removeTocPage(reqProjectId, snapshotId, { expectedRevision: props.expectedRevision });
    if (unmounted || props.projectId !== reqProjectId) return;
    await props.onReload();
    if (unmounted || props.projectId !== reqProjectId) return;
    localNotice.value = '已移除指定目录续页样本。';
  } catch (err) {
    if (unmounted || props.projectId !== reqProjectId) return;
    localError.value = err instanceof ApiClientError ? `${err.code}: ${err.message}` : String(err);
  } finally {
    if (!unmounted) {
      busy.value = false;
    }
  }
}

async function clearTocContinuations() {
  const reqProjectId = props.projectId;
  busy.value = true;
  localError.value = '';
  localNotice.value = '';
  try {
    await clearTocPages(reqProjectId, { expectedRevision: props.expectedRevision });
    if (unmounted || props.projectId !== reqProjectId) return;
    autoCaptureTocResult.value = null;
    await props.onReload();
    if (unmounted || props.projectId !== reqProjectId) return;
    localNotice.value = '已清空全部目录续页样本。';
  } catch (err) {
    if (unmounted || props.projectId !== reqProjectId) return;
    localError.value = err instanceof ApiClientError ? `${err.code}: ${err.message}` : String(err);
  } finally {
    if (!unmounted) {
      busy.value = false;
    }
  }
}

async function submitCaptureJob() {
  const reqWebsiteId = props.websiteId;
  busy.value = true;
  localError.value = '';
  captureError.value = null;
  localNotice.value = '';
  try {
    const job = await startCaptureJob(reqWebsiteId, {
      stage: activeStage.value,
      mode: captureMode.value,
      pageUrl: pageUrl.value.trim(),
      html: captureMode.value === 'manual' ? htmlContent.value : undefined,
      waitSelector: captureMode.value === 'playwright' && waitSelector.value.trim() ? waitSelector.value.trim() : undefined,
      responseEncoding:
        captureMode.value === 'http' && httpResponseEncoding.value !== 'auto'
          ? httpResponseEncoding.value
          : undefined,
      sampleFormat: sampleFormat.value === 'auto' ? undefined : sampleFormat.value,
      expectedRevision: props.expectedRevision,
      contentPageRole: 'primary',
      tocPageRole: 'primary',
      idempotencyKey: `cap-${reqWebsiteId}-${activeStage.value}-${Date.now()}-${Math.random().toString(36).slice(2, 8)}`,
    });
    if (unmounted || props.websiteId !== reqWebsiteId) return;
    localNotice.value = `已提交异步采集任务 ${job.jobId} (${job.status})`;
    emit('job-started', job.jobId);
  } catch (err) {
    if (unmounted || props.websiteId !== reqProjectIdOrWebsite(reqWebsiteId)) return;
    const msg = setStructuredCaptureError(err);
    emit('error', msg);
  } finally {
    if (!unmounted) {
      busy.value = false;
    }
  }
}

function reqProjectIdOrWebsite(id: string): string {
  return id;
}
</script>

<style scoped>
.sample-tabs { display: flex; gap: 8px; flex-wrap: wrap; margin-bottom: 16px; }
.sample-guide { margin: -4px 0 14px; color: #516079; font-size: .9rem; }
.sample-tabs button[aria-pressed='true'] { color: #163b7a; background: #eaf2ff; border-color: #87abe9; font-weight: 650; }
.sample-saved { margin-inline-start: 5px; color: #0b6043; font-size: .77rem; }
.sample-disclosure { margin: 2px 0; padding: 9px 12px; border: 1px solid #dfe6f0; border-radius: 8px; background: #f7f9fd; }
.sample-disclosure[open] > summary { margin-bottom: 10px; }
.sample-inventory { margin-top: 12px; }
.sample-options { display: flex; align-items: end; flex-wrap: wrap; gap: 10px; margin-bottom: 10px; }
</style>
