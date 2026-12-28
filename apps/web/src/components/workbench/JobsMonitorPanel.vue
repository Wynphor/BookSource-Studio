<template>
  <div class="card" data-testid="jobs-monitor-panel">
    <div style="display: flex; justify-content: space-between; align-items: center; flex-wrap: wrap; gap: 8px;">
      <h3 style="margin: 0;">6. 可查询后台任务与 SSE 断线续订</h3>
      <div style="display: flex; gap: 8px;">
        <button type="button" data-testid="refresh-jobs-btn" @click="refreshJobs">刷新任务列表</button>
        <button
          v-if="activeJob && isStreaming"
          type="button"
          data-testid="disconnect-sse-btn"
          @click="disconnectStream"
        >
          断开 SSE
        </button>
        <button
          v-if="activeJob && !isStreaming"
          type="button"
          data-testid="reconnect-sse-btn"
          @click="connectStream(activeJob.jobId)"
        >
          断线续订 SSE (lastSeq={{ lastSeq }})
        </button>
      </div>
    </div>

    <p v-if="panelError" style="color: #b91c1c;" data-testid="jobs-panel-error">{{ panelError }}</p>

    <div v-if="jobs.length === 0" style="margin-top: 8px; color: #64748b;">
      当前项目暂无后台任务。可在“四段 HTML 样本”使用异步任务采集，或在“AI 预览”使用异步任务生成候选。
    </div>

    <div v-else style="margin-top: 8px; display: grid; gap: 8px;">
      <div
        v-for="job in jobs"
        :key="job.jobId"
        class="card"
        style="margin-bottom: 0;"
        :data-testid="`job-card-${job.jobId}`"
      >
        <div style="display: flex; justify-content: space-between; align-items: center; flex-wrap: wrap; gap: 8px;">
          <div>
            <strong>{{ operationLabel(job.operation) }}</strong> ·
            ID：<code :data-testid="`job-id-${job.jobId}`">{{ job.jobId }}</code> ·
            状态：<strong :data-testid="`job-status-${job.jobId}`">{{ job.status }}</strong> ·
            进度：<code>{{ job.progress }}%</code>
            <span v-if="job.stage"> · 阶段：<code>{{ job.stage }}</code></span>
          </div>
          <div style="display: flex; gap: 8px;">
            <button type="button" :data-testid="`watch-job-btn-${job.jobId}`" @click="selectAndWatchJob(job.jobId)">
              查看 / 订阅
            </button>
            <button
              v-if="job.status === 'QUEUED' || job.status === 'RUNNING'"
              type="button"
              :data-testid="`cancel-job-btn-${job.jobId}`"
              @click="handleCancelJob(job.jobId)"
            >
              取消任务
            </button>
          </div>
        </div>
        <div style="margin-top: 4px;">{{ job.message }}</div>
        <div v-if="job.errorCode" style="color: #b91c1c;">
          错误：<code>{{ job.errorCode }}</code>
          <span v-if="job.result?.category"> · 分类：<code>{{ job.result.category }}</code></span>
          <span v-if="job.result?.step"> · 步骤：<code>{{ job.result.step }}</code></span>
          — {{ job.errorMessage }}
          <div v-if="job.result?.recoveryHint" style="color: #7f1d1d;">
            建议：{{ job.result.recoveryHint }}
          </div>
        </div>
      </div>
    </div>

    <div v-if="activeJob" class="card" style="margin-top: 10px;" data-testid="active-job-detail">
      <div>
        当前订阅任务：<strong data-testid="active-job-title">{{ jobTitle(activeJob) }}</strong> ·
        ID：<code data-testid="active-job-id">{{ activeJob.jobId }}</code> ·
        状态：<strong data-testid="active-job-status">{{ activeJob.status }}</strong> ·
        进度：<code data-testid="active-job-progress">{{ activeJob.progress }}%</code> ·
        SSE 连接：<strong data-testid="active-job-sse-status">{{ isStreaming ? '已连接' : '已断开' }}</strong> ·
        已收事件序号：<code>{{ lastSeq }}</code>
      </div>
      <ul data-testid="job-events-list" style="max-height: 160px; overflow: auto;">
        <li v-for="ev in activeEvents" :key="ev.seq" :data-testid="`job-event-seq-${ev.seq}`">
          #{{ ev.seq }} [{{ ev.eventType }} / {{ ev.status }} · {{ ev.progress }}%] {{ ev.message }}
        </li>
      </ul>
    </div>
  </div>
</template>

<script setup lang="ts">
import { computed, onBeforeUnmount, onMounted, ref, watch } from 'vue';
import {
  ApiClientError,
  cancelJob,
  getJob,
  listJobs,
  subscribeJobEvents,
  type JobEventDto,
  type JobResponse,
  type StageSnapshotSummary,
} from '../../api/client';

const props = defineProps<{
  projectId: string;
  projectRevision?: number;
  stageSnapshots?: Record<string, StageSnapshotSummary>;
  candidateIds?: string[];
  repairIds?: string[];
  watchJobId: string | null;
  onReload: () => Promise<void>;
}>();

const jobs = ref<JobResponse[]>([]);
const selectedJobId = ref<string | null>(null);
const activeEvents = ref<JobEventDto[]>([]);
const lastSeq = ref(0);
const isStreaming = ref(false);
const panelError = ref('');

let streamAbort: AbortController | null = null;
let unmounted = false;
let selectionSeq = 0;
let streamSeq = 0;
const jobCursors = new Map<string, number>();
const jobEventsByJob = new Map<string, JobEventDto[]>();
const reloadedJobIds = new Set<string>();

const activeJob = computed(() => jobs.value.find((j) => j.jobId === selectedJobId.value) ?? null);

function operationLabel(op: JobResponse['operation']): string {
  if (op === 'capture_snapshot') return '异步网页采集';
  if (op === 'rule_review') return '异步模型规则审查';
  if (op === 'rule_repair') return '异步模型规则修复';
  return '异步模型候选生成';
}

function jobTitle(job: JobResponse): string {
  const base = operationLabel(job.operation);
  return job.stage ? `${base} (${job.stage})` : base;
}

function upsertJob(detail: JobResponse): void {
  const idx = jobs.value.findIndex((j) => j.jobId === detail.jobId);
  if (idx >= 0) {
    jobs.value[idx] = detail;
  } else {
    jobs.value.unshift(detail);
  }
}

function mergeJobEvents(jobId: string, incoming: JobEventDto[], explicitLastSeq?: number): void {
  const current = jobEventsByJob.get(jobId) ?? [];
  const bySeq = new Map<number, JobEventDto>();
  for (const ev of current) bySeq.set(ev.seq, ev);
  for (const ev of incoming) bySeq.set(ev.seq, ev);
  const merged = Array.from(bySeq.values()).sort((a, b) => a.seq - b.seq);
  jobEventsByJob.set(jobId, merged);

  const prevCursor = jobCursors.get(jobId) ?? 0;
  const maxEventSeq = merged.length > 0 ? merged[merged.length - 1].seq : 0;
  const nextCursor = Math.max(prevCursor, maxEventSeq, explicitLastSeq ?? 0);
  jobCursors.set(jobId, nextCursor);

  if (selectedJobId.value === jobId) {
    activeEvents.value = merged;
    lastSeq.value = nextCursor;
  }
}

function disconnectStream() {
  streamSeq += 1;
  if (streamAbort) {
    streamAbort.abort();
    streamAbort = null;
  }
  isStreaming.value = false;
}

onBeforeUnmount(() => {
  unmounted = true;
  selectionSeq += 1;
  disconnectStream();
});

function isJobResultSynced(job: JobResponse): boolean {
  if (job.status !== 'SUCCEEDED') return true;
  const result = (job.result ?? null) as Record<string, unknown> | null;
  if (!result) return true;
  if (
    typeof result.projectRevision === 'number' &&
    typeof props.projectRevision === 'number' &&
    result.projectRevision > props.projectRevision
  ) {
    return false;
  }
  if (job.operation === 'capture_snapshot') {
    const stage = typeof result.stage === 'string' ? result.stage : '';
    const snapId = typeof result.snapshotId === 'string' ? result.snapshotId : '';
    const bound = stage ? props.stageSnapshots?.[stage] : undefined;
    if (typeof result.projectRevision === 'number' && typeof props.projectRevision === 'number') {
      if (result.projectRevision > props.projectRevision) return false;
      if (result.projectRevision < props.projectRevision) return true;
    }
    if (!bound) return false;
    if (snapId && bound.snapshotId !== snapId) return false;
    return true;
  }
  if (job.operation === 'ai_generate') {
    const candId = typeof result.candidateId === 'string' ? result.candidateId : '';
    if (candId && props.candidateIds && !props.candidateIds.includes(candId)) {
      return false;
    }
    return true;
  }
  if (job.operation === 'rule_review' || job.operation === 'rule_repair') {
    const repairId = typeof result.repairId === 'string' ? result.repairId : '';
    if (repairId && props.repairIds && !props.repairIds.includes(repairId)) {
      return false;
    }
    return true;
  }
  return true;
}

async function refreshJobs() {
  const reqProjectId = props.projectId;
  try {
    const list = await listJobs(reqProjectId);
    if (unmounted || props.projectId !== reqProjectId) return;
    jobs.value = list;
    const unsyncedIds: string[] = [];
    for (const j of list) {
      if (j.status === 'SUCCEEDED') {
        if (isJobResultSynced(j)) {
          reloadedJobIds.add(j.jobId);
        } else if (!reloadedJobIds.has(j.jobId)) {
          unsyncedIds.push(j.jobId);
        }
      }
    }
    if (unsyncedIds.length > 0) {
      for (const id of unsyncedIds) {
        reloadedJobIds.add(id);
      }
      await props.onReload();
      if (unmounted || props.projectId !== reqProjectId) return;
    }
    if (!selectedJobId.value) {
      const running = list.find((j) => j.status === 'QUEUED' || j.status === 'RUNNING') ?? list[0];
      if (running) {
        await selectAndWatchJob(running.jobId);
      }
    }
  } catch (err) {
    if (unmounted || props.projectId !== reqProjectId) return;
    panelError.value = err instanceof ApiClientError ? `${err.code}: ${err.message}` : String(err);
  }
}

async function notifySucceededIfNeeded(jobId: string, reqProjectId: string): Promise<void> {
  if (reloadedJobIds.has(jobId)) return;
  reloadedJobIds.add(jobId);
  await props.onReload();
  if (unmounted || props.projectId !== reqProjectId) return;
}

async function selectAndWatchJob(jobId: string) {
  const reqProjectId = props.projectId;
  const mySelectionSeq = ++selectionSeq;
  selectedJobId.value = jobId;
  disconnectStream();
  panelError.value = '';
  activeEvents.value = [...(jobEventsByJob.get(jobId) ?? [])];
  lastSeq.value = jobCursors.get(jobId) ?? 0;

  try {
    const detail = await getJob(jobId);
    if (unmounted || props.projectId !== reqProjectId) return;
    upsertJob(detail);
    mergeJobEvents(jobId, detail.events ?? [], detail.lastSeq);

    if (mySelectionSeq !== selectionSeq || selectedJobId.value !== jobId) {
      return;
    }

    if (detail.status === 'QUEUED' || detail.status === 'RUNNING') {
      await connectStream(jobId, mySelectionSeq);
    } else if (detail.status === 'SUCCEEDED') {
      await notifySucceededIfNeeded(jobId, reqProjectId);
    }
  } catch (err) {
    if (unmounted || props.projectId !== reqProjectId) return;
    if (mySelectionSeq !== selectionSeq || selectedJobId.value !== jobId) return;
    panelError.value = err instanceof ApiClientError ? `${err.code}: ${err.message}` : String(err);
  }
}

async function connectStream(jobId: string, expectedSelectionSeq?: number) {
  const reqProjectId = props.projectId;
  const mySelectionSeq = expectedSelectionSeq ?? selectionSeq;
  if (unmounted || selectedJobId.value !== jobId || mySelectionSeq !== selectionSeq) return;

  disconnectStream();
  const myStreamSeq = ++streamSeq;
  const controller = new AbortController();
  streamAbort = controller;
  isStreaming.value = true;
  panelError.value = '';

  const startAfterSeq = jobCursors.get(jobId) ?? 0;
  await subscribeJobEvents(jobId, {
    lastEventId: startAfterSeq,
    signal: controller.signal,
    onEvent: (ev) => {
      if (
        unmounted ||
        props.projectId !== reqProjectId ||
        myStreamSeq !== streamSeq ||
        mySelectionSeq !== selectionSeq ||
        selectedJobId.value !== jobId
      ) {
        return;
      }
      mergeJobEvents(jobId, [ev]);
      const target = jobs.value.find((j) => j.jobId === jobId);
      if (target) {
        target.status = ev.status;
        target.progress = ev.progress;
        target.message = ev.message;
      }
    },
    onComplete: async () => {
      if (
        unmounted ||
        props.projectId !== reqProjectId ||
        myStreamSeq !== streamSeq ||
        mySelectionSeq !== selectionSeq ||
        selectedJobId.value !== jobId
      ) {
        return;
      }
      isStreaming.value = false;
      const latest = await getJob(jobId);
      if (unmounted || props.projectId !== reqProjectId) return;
      upsertJob(latest);
      mergeJobEvents(jobId, latest.events ?? [], latest.lastSeq);
      if (myStreamSeq !== streamSeq || mySelectionSeq !== selectionSeq || selectedJobId.value !== jobId) {
        return;
      }
      if (latest.status === 'SUCCEEDED') {
        await notifySucceededIfNeeded(jobId, reqProjectId);
      }
    },
    onError: (err) => {
      if (
        unmounted ||
        props.projectId !== reqProjectId ||
        myStreamSeq !== streamSeq ||
        mySelectionSeq !== selectionSeq ||
        selectedJobId.value !== jobId
      ) {
        return;
      }
      isStreaming.value = false;
      panelError.value = err instanceof ApiClientError ? `${err.code}: ${err.message}` : String(err);
    },
  });
}

async function handleCancelJob(jobId: string) {
  const reqProjectId = props.projectId;
  panelError.value = '';
  try {
    const cancelled = await cancelJob(jobId);
    if (unmounted || props.projectId !== reqProjectId) return;
    upsertJob(cancelled);
    mergeJobEvents(jobId, cancelled.events ?? [], cancelled.lastSeq);
    if (selectedJobId.value === jobId) {
      disconnectStream();
    }
  } catch (err) {
    if (unmounted || props.projectId !== reqProjectId) return;
    panelError.value = err instanceof ApiClientError ? `${err.code}: ${err.message}` : String(err);
  }
}

watch(
  () => props.projectId,
  () => {
    selectionSeq += 1;
    disconnectStream();
    selectedJobId.value = null;
    activeEvents.value = [];
    lastSeq.value = 0;
    jobCursors.clear();
    jobEventsByJob.clear();
    reloadedJobIds.clear();
    panelError.value = '';
    void refreshJobs();
  },
);

watch(
  () => props.watchJobId,
  (newId) => {
    if (newId) {
      void selectAndWatchJob(newId);
    }
  },
);

onMounted(() => {
  void refreshJobs();
});
</script>
