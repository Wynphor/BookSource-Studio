<template>
  <div class="card" data-testid="stage-samples-panel">
    <h3>1. 四段 HTML 样本与网址采集</h3>
    <div style="display: flex; gap: 8px; flex-wrap: wrap; margin-bottom: 12px;">
      <button
        v-for="st in stages"
        :key="st.key"
        type="button"
        :data-testid="`sample-tab-${st.key}`"
        :style="{ fontWeight: activeStage === st.key ? 'bold' : 'normal' }"
        @click="selectStage(st.key)"
      >
        {{ st.label }}
        <span v-if="stageSnapshots[st.key]">（已绑定）</span>
        <span v-else>（未绑定）</span>
      </button>
    </div>

    <div style="display: grid; gap: 8px;">
      <label>
        样本 URL（{{ activeStage }}）：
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
          采集模式：
          <select v-model="captureMode" data-testid="sample-mode-select">
            <option value="manual">人工粘贴 / 上传 HTML</option>
            <option value="http">实时 HTTP 采集（公网策略校验）</option>
            <option value="playwright">受控 Playwright 动态采集</option>
          </select>
        </label>

        <label v-if="captureMode === 'manual'">
          上传本地 HTML 文件：
          <input
            type="file"
            accept=".html,.htm,text/html"
            data-testid="sample-file-upload"
            @change="handleFileUpload"
          />
        </label>

        <label v-if="captureMode === 'playwright'">
          等待选择器（可选）：
          <input v-model="waitSelector" type="text" data-testid="sample-wait-selector" placeholder="#dynamic-list" />
        </label>
      </div>

      <label v-if="captureMode === 'manual'">
        样本 HTML 内容（纯文本编辑，不执行脚本）：
        <textarea
          v-model="htmlContent"
          rows="6"
          style="width: 100%; font-family: monospace;"
          data-testid="sample-html-textarea"
          placeholder="在此粘贴 HTML 或使用上方文件上传..."
        ></textarea>
      </label>

      <div style="display: flex; gap: 8px; align-items: center; flex-wrap: wrap;">
        <button
          type="button"
          :disabled="busy"
          data-testid="capture-sample-btn"
          @click="submitCapture"
        >
          {{ captureMode === 'manual' ? '保存当前阶段样本快照' : '执行采集并保存快照' }}
        </button>
        <button
          type="button"
          :disabled="busy"
          data-testid="capture-sample-job-btn"
          @click="submitCaptureJob"
        >
          异步任务采集 (SSE)
        </button>
        <button
          v-if="currentBoundSnapshot"
          type="button"
          :disabled="busy"
          data-testid="load-bound-snapshot-btn"
          @click="loadBoundSnapshotHtml"
        >
          读取已绑定快照内容
        </button>
      </div>

      <p v-if="localError" style="color: #b91c1c;" data-testid="sample-capture-error">{{ localError }}</p>
      <p v-if="localNotice" style="color: #047857;" data-testid="sample-capture-notice">{{ localNotice }}</p>
    </div>

    <div style="margin-top: 12px;">
      <strong>当前四段已持久化快照摘要：</strong>
      <div style="display: grid; grid-template-columns: repeat(auto-fit, minmax(220px, 1fr)); gap: 8px; margin-top: 6px;">
        <div
          v-for="st in stages"
          :key="st.key"
          class="card"
          style="margin-bottom: 0;"
          :data-testid="`bound-snapshot-card-${st.key}`"
        >
          <div><strong>{{ st.label }}</strong> ({{ st.key }})</div>
          <template v-if="stageSnapshots[st.key]">
            <div>URL：<code>{{ stageSnapshots[st.key]!.pageUrl }}</code></div>
            <div>来源：<code>{{ stageSnapshots[st.key]!.inputKind }}</code> · {{ stageSnapshots[st.key]!.byteSize }} B</div>
            <div>SHA-256：<code>{{ stageSnapshots[st.key]!.sha256.slice(0, 12) }}...</code></div>
          </template>
          <div v-else>尚未保存快照</div>
        </div>
      </div>
    </div>
  </div>
</template>

<script setup lang="ts">
import { computed, onBeforeUnmount, ref, watch } from 'vue';
import {
  ApiClientError,
  captureSnapshot,
  getSnapshot,
  startCaptureJob,
  type StageSnapshotSummary,
} from '../../api/client';

type StageKey = 'search' | 'detail' | 'toc' | 'content';

const props = defineProps<{
  websiteId: string;
  baseUrl: string;
  expectedRevision: number;
  stageSnapshots: Record<string, StageSnapshotSummary>;
  onReload: () => Promise<void>;
}>();

const emit = defineEmits<{
  (e: 'error', message: string): void;
  (e: 'job-started', jobId: string): void;
}>();

const stages: Array<{ key: StageKey; label: string }> = [
  { key: 'search', label: '搜索页 (search)' },
  { key: 'detail', label: '详情页 (detail)' },
  { key: 'toc', label: '目录页 (toc)' },
  { key: 'content', label: '正文页 (content)' },
];

const activeStage = ref<StageKey>('search');
const captureMode = ref<'manual' | 'http' | 'playwright'>('manual');
const pageUrl = ref('');
const htmlContent = ref('');
const waitSelector = ref('');
const busy = ref(false);
const localError = ref('');
const localNotice = ref('');
let unmounted = false;

onBeforeUnmount(() => {
  unmounted = true;
});

const currentBoundSnapshot = computed(() => props.stageSnapshots[activeStage.value] ?? null);

function defaultUrlForStage(stage: StageKey): string {
  const clean = props.baseUrl.replace(/\/$/, '');
  if (stage === 'search') return `${clean}/search?q=%E6%98%9F%E6%B5%B7`;
  if (stage === 'detail') return `${clean}/book/1001.html`;
  if (stage === 'toc') return `${clean}/book/1001/toc.html`;
  return `${clean}/book/1001/ch-1.html`;
}

function syncFieldsFromSnapshot() {
  const bound = props.stageSnapshots[activeStage.value];
  pageUrl.value = bound ? bound.pageUrl : defaultUrlForStage(activeStage.value);
}

watch(
  () => [activeStage.value, props.websiteId],
  () => {
    localError.value = '';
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
  const reader = new FileReader();
  reader.onload = () => {
    htmlContent.value = typeof reader.result === 'string' ? reader.result : '';
    localNotice.value = `已读取本地文件 ${file.name}（${htmlContent.value.length} 字符）`;
  };
  reader.readAsText(file, 'utf-8');
}

async function loadBoundSnapshotHtml() {
  const snap = currentBoundSnapshot.value;
  if (!snap) return;
  const reqWebsiteId = props.websiteId;
  busy.value = true;
  localError.value = '';
  try {
    const res = await getSnapshot(snap.snapshotId);
    if (unmounted || props.websiteId !== reqWebsiteId) return;
    pageUrl.value = res.snapshot.pageUrl;
    htmlContent.value = res.html;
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

async function submitCapture() {
  const reqWebsiteId = props.websiteId;
  busy.value = true;
  localError.value = '';
  localNotice.value = '';
  try {
    const res = await captureSnapshot(reqWebsiteId, {
      stage: activeStage.value,
      mode: captureMode.value,
      pageUrl: pageUrl.value.trim(),
      html: captureMode.value === 'manual' ? htmlContent.value : undefined,
      waitSelector: captureMode.value === 'playwright' && waitSelector.value.trim() ? waitSelector.value.trim() : undefined,
      expectedRevision: props.expectedRevision,
    });
    if (unmounted || props.websiteId !== reqWebsiteId) return;
    await props.onReload();
    if (unmounted || props.websiteId !== reqWebsiteId) return;
    localNotice.value = `已保存 ${res.snapshot.stage} 快照 (${res.snapshot.byteSize} B, status=${res.verificationStatus})`;
  } catch (err) {
    if (unmounted || props.websiteId !== reqWebsiteId) return;
    const msg = err instanceof ApiClientError ? `${err.code}: ${err.message}` : String(err);
    localError.value = msg;
    emit('error', msg);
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
  localNotice.value = '';
  try {
    const job = await startCaptureJob(reqWebsiteId, {
      stage: activeStage.value,
      mode: captureMode.value,
      pageUrl: pageUrl.value.trim(),
      html: captureMode.value === 'manual' ? htmlContent.value : undefined,
      waitSelector: captureMode.value === 'playwright' && waitSelector.value.trim() ? waitSelector.value.trim() : undefined,
      expectedRevision: props.expectedRevision,
      idempotencyKey: `cap-${reqWebsiteId}-${activeStage.value}-${Date.now()}-${Math.random().toString(36).slice(2, 8)}`,
    });
    if (unmounted || props.websiteId !== reqWebsiteId) return;
    localNotice.value = `已提交异步采集任务 ${job.jobId} (${job.status})`;
    emit('job-started', job.jobId);
  } catch (err) {
    if (unmounted || props.websiteId !== reqProjectIdOrWebsite(reqWebsiteId)) return;
    const msg = err instanceof ApiClientError ? `${err.code}: ${err.message}` : String(err);
    localError.value = msg;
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
