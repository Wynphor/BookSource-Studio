<template>
  <section class="card cloud-jobs" data-testid="cloud-chain-panel">
    <div class="job-actions">
      <h3>云端四段联测</h3>
      <button type="button" :disabled="loadingVersions || submitting" data-testid="cloud-versions-refresh"
        @click="refreshVersions">刷新正式版本</button>
    </div>
    <p v-if="versionError" role="alert">{{ versionError }}</p>
    <p v-if="!versions.length && !awaitingConfirmation" data-testid="cloud-chain-no-version">
      当前项目没有正式规则版本。请先通过云端接口准备正式版本及搜索、详情、目录和正文样本，再刷新。
    </p>
    <form v-else @submit.prevent="submitChain()">
      <fieldset :disabled="submitting || awaitingConfirmation">
        <label>
          正式规则版本
          <select v-model="versionId" data-testid="cloud-chain-version">
            <option v-for="version in versions" :key="version.ruleSetId" :value="version.ruleSetId">
              v{{ version.version }} · {{ missingStages(version).length ? '样本不齐' : '四段样本齐全' }}
            </option>
          </select>
        </label>
        <p v-if="missing.length" role="status" data-testid="cloud-chain-missing">
          缺少绑定样本{{ missing.map((stage) => stageLabels[stage]).join('、') }}。
        </p>
        <p v-else-if="selectedVersion" data-testid="cloud-chain-bound-pages">
          已绑定四段样本及 {{ selectedVersion.contentPageRefs?.length ?? 0 }} 份正文续页。
        </p>
        <label>
          搜索关键词
          <input v-model="keyword" required maxlength="120" data-testid="cloud-chain-keyword" />
        </label>
        <details>
          <summary>联测断言（可选）</summary>
          <div class="assertion-fields">
            <label v-for="field in textAssertions" :key="field.key">
              {{ field.label }}
              <input v-model="assertions[field.key]" :data-testid="`cloud-assert-${field.key}`" />
            </label>
            <label>
              最少正文页数
              <input v-model.number="minimumPages" type="number" min="1" max="50" step="1"
                data-testid="cloud-assert-expectedMinContentPages" />
            </label>
          </div>
        </details>
      </fieldset>
      <div class="job-actions">
        <button type="submit" :disabled="!canSubmit || alreadySubmitted" data-testid="cloud-chain-submit">
          {{ submitting ? '正在提交…' : awaitingConfirmation ? '重试提交' : alreadySubmitted ? '已提交' : '提交联测' }}
        </button>
        <button v-if="mayRunAgain" type="button" :disabled="submitting" data-testid="cloud-chain-submit-again"
          @click="submitChain(true)">用相同输入再次联测</button>
      </div>
    </form>
    <p v-if="awaitingConfirmation && !submitting" role="status">上次提交尚未确认。重试会沿用原请求。</p>
    <p v-if="submitError" role="alert" data-testid="cloud-chain-submit-error">{{ submitError }}</p>
    <p v-if="submitStatus" role="status" data-testid="cloud-chain-submit-status">{{ submitStatus }}</p>

    <div class="job-actions jobs-heading">
      <h3>项目任务</h3>
      <button type="button" :disabled="loadingJobs" data-testid="cloud-jobs-refresh" @click="loadJobs">刷新任务列表</button>
    </div>
    <p v-if="loadingJobs" role="status">正在读取任务…</p>
    <p v-if="listError" role="alert" data-testid="cloud-jobs-list-error">{{ listError }}</p>
    <p v-else-if="!loadingJobs && !jobs.length" data-testid="cloud-jobs-empty">当前项目没有联测任务。</p>
    <ul v-if="jobs.length" class="job-list">
      <li v-for="job in jobs" :key="job.jobId" :data-testid="`cloud-job-${job.jobId}`" class="job-row">
        <div class="job-actions">
          <strong data-testid="cloud-job-status">{{ statusLabels[job.status] }}</strong>
          <code>{{ job.jobId.slice(0, 8) }}</code>
          <span>{{ new Date(job.createdAt).toLocaleString() }}</span>
          <span v-if="job.status === 'SUCCEEDED' && job.result?.ok === false">联测未通过</span>
        </div>
        <div class="job-actions">
          <progress :value="job.progress" max="100" aria-label="任务进度"></progress>
          <span data-testid="cloud-job-progress">{{ job.progress }}%</span>
          <span v-if="job.stage">{{ stageLabels[job.stage as StageName] ?? job.stage }}</span>
        </div>
        <p v-if="job.message">{{ job.message }}</p>
        <p v-if="job.status === 'FAILED' && (job.errorCode || job.errorMessage)"
          class="job-error" data-testid="cloud-job-failure">
          <code v-if="job.errorCode">{{ job.errorCode }}</code> {{ job.errorMessage }}
        </p>
        <p v-if="cancelling.has(job.jobId)" role="status">正在发送取消请求…</p>
        <p v-else-if="isActive(job) && job.cancelRequested" role="status" data-testid="cloud-job-cancel-requested">
          已请求取消，等待 Worker 确认。
        </p>
        <p v-if="jobErrors.has(job.jobId)" role="alert">{{ jobErrors.get(job.jobId) }}</p>
        <div class="job-actions">
          <button v-if="isActive(job) && !job.cancelRequested" type="button"
            :disabled="cancelling.has(job.jobId)" data-testid="cloud-job-cancel" @click="cancel(job)">取消任务</button>
          <button v-if="reportId(job)" type="button" data-testid="cloud-job-open-report" @click="openReport(job)">查看联测报告</button>
        </div>
      </li>
    </ul>

    <section v-if="reportJobId" aria-label="云端联测报告" class="report">
      <div class="job-actions">
        <h3>联测报告</h3>
        <button type="button" data-testid="cloud-report-close" @click="closeReport">关闭报告</button>
      </div>
      <p v-if="loadingReport" role="status">正在读取报告…</p>
      <p v-if="reportError" role="alert">{{ reportError }}</p>
      <CloudChainReport v-if="report" :report="report" :stages="stageLabels" />
    </section>
  </section>
</template>

<script lang="ts">
import type { CloudChainJobRequest, CloudClient } from '../../api/cloudClient';

type Submission = {
  request: CloudChainJobRequest & { idempotencyKey: string };
  jobId?: string;
};

// The same logged-in client can revisit a project after an interrupted submission.
const submissions = new WeakMap<CloudClient, Map<string, Submission>>();
</script>

<script setup lang="ts">
import { computed, onBeforeUnmount, onMounted, reactive, ref, shallowRef, watch } from 'vue';
import {
  CloudApiError,
  type CloudChainAssertions,
  type CloudJob,
  type CloudProjectDetail,
  type CloudRuleVersion,
  type CloudTestRun,
} from '../../api/cloudClient';
import CloudChainReport from './CloudChainReport.vue';

const props = defineProps<{ project: CloudProjectDetail; client: CloudClient }>();
const projectId = props.project.project.projectId;
const sourceId = props.project.project.sourceId;
const client = props.client;
const lifetime = new AbortController();
const stageLabels = { search: '搜索', detail: '详情', toc: '目录', content: '正文' } as const;
type StageName = keyof typeof stageLabels;
const stages = Object.keys(stageLabels) as StageName[];
const statusLabels = { QUEUED: '排队中', RUNNING: '运行中', SUCCEEDED: '已完成', FAILED: '执行失败', CANCELLED: '已取消' };
const textAssertions = [
  { key: 'expectedBookTitle', label: '书名' },
  { key: 'expectedDetailUrl', label: '详情地址' },
  { key: 'expectedTocUrl', label: '目录地址' },
  { key: 'expectedFirstChapterTitle', label: '首章标题' },
  { key: 'expectedFirstChapterUrl', label: '首章地址' },
  { key: 'expectedContentSnippet', label: '正文片段' },
  { key: 'expectedContinuationSnippet', label: '续页片段' },
  { key: 'forbiddenNextChapterSnippet', label: '禁止出现的下一章片段' },
] as const;
type TextAssertion = (typeof textAssertions)[number]['key'];

const versions = shallowRef<CloudRuleVersion[]>([]);
const versionId = ref('');
const keyword = ref('');
const assertions = reactive<Partial<Record<TextAssertion, string>>>({});
const minimumPages = ref<number | ''>('');
const loadingVersions = ref(false);
const versionError = ref('');

let projectSubmissions = submissions.get(client);
if (!projectSubmissions) {
  projectSubmissions = new Map<string, Submission>();
  submissions.set(client, projectSubmissions);
}
const savedSubmissions = projectSubmissions;
const submission = shallowRef(savedSubmissions.get(projectId));
const submitting = ref(false);
const submitError = ref('');
const submitStatus = ref('');

const jobs = shallowRef<CloudJob[]>([]);
const loadingJobs = ref(false);
const listError = ref('');
const cancelling = reactive(new Set<string>());
const jobErrors = reactive(new Map<string, string>());
type Poll = { controller: AbortController; timer?: ReturnType<typeof setTimeout> };
const polls = new Map<string, Poll>();

const reportJobId = ref('');
const report = shallowRef<CloudTestRun>();
const loadingReport = ref(false);
const reportError = ref('');
let reportRequest: AbortController | undefined;

const selectedVersion = computed(() => versions.value.find((version) => version.ruleSetId === versionId.value));
const missing = computed(() => selectedVersion.value ? missingStages(selectedVersion.value) : []);
const awaitingConfirmation = computed(() => Boolean(submission.value && !submission.value.jobId));
const requestPayload = computed(() => {
  const values: CloudChainAssertions = {};
  for (const { key } of textAssertions) {
    const value = assertions[key]?.trim();
    if (value) values[key] = value;
  }
  if (typeof minimumPages.value === 'number') values.expectedMinContentPages = minimumPages.value;
  return {
    sourceId, ruleSetId: versionId.value, keyword: keyword.value.trim(),
    assertions: Object.keys(values).length ? values : undefined,
  };
});
const alreadySubmitted = computed(() => {
  const accepted = submission.value;
  if (!accepted?.jobId) return false;
  const { idempotencyKey: _key, ...original } = accepted.request;
  return JSON.stringify(original) === JSON.stringify(requestPayload.value);
});
const mayRunAgain = computed(() => {
  const matchingJob = jobs.value.find((job) => job.jobId === submission.value?.jobId);
  return alreadySubmitted.value && matchingJob !== undefined && !isActive(matchingJob);
});
const canSubmit = computed(() => Boolean(
  !submitting.value && (awaitingConfirmation.value || (selectedVersion.value && !missing.value.length && keyword.value.trim())),
));

function missingStages(version: CloudRuleVersion) {
  return stages.filter((stage) => !version.sampleRefs?.[stage]?.snapshotId);
}

function applyVersions(items: CloudRuleVersion[]) {
  versions.value = items.filter((version) => version.sourceId === sourceId);
  if (!versions.value.some((version) => version.ruleSetId === versionId.value)) {
    const preferred = versions.value.find((version) => version.ruleSetId === props.project.project.currentVersionId);
    versionId.value = preferred?.ruleSetId ?? versions.value[0]?.ruleSetId ?? '';
  }
}

watch(() => props.project.versions, (items) => applyVersions(items ?? []), { immediate: true });
if (submission.value) {
  const saved = submission.value.request;
  versionId.value = saved.ruleSetId;
  keyword.value = saved.keyword;
  for (const { key } of textAssertions) assertions[key] = saved.assertions?.[key] ?? '';
  minimumPages.value = saved.assertions?.expectedMinContentPages ?? '';
}

onMounted(loadJobs);
onBeforeUnmount(() => {
  lifetime.abort();
  for (const jobId of polls.keys()) stopPolling(jobId);
  reportRequest?.abort();
});

function message(error: unknown): string {
  return error instanceof Error ? error.message : String(error);
}

async function refreshVersions() {
  loadingVersions.value = true;
  versionError.value = '';
  try {
    const items = await client.listVersions(sourceId, lifetime.signal);
    if (!lifetime.signal.aborted) applyVersions(items);
  } catch (error) {
    if (!lifetime.signal.aborted) versionError.value = message(error);
  } finally {
    loadingVersions.value = false;
  }
}

function remember(value?: Submission) {
  submission.value = value;
  if (value) savedSubmissions.set(projectId, value);
  else savedSubmissions.delete(projectId);
}

async function submitChain(again = false) {
  if (!canSubmit.value || (alreadySubmitted.value && !(again && mayRunAgain.value))) return;
  let pending = awaitingConfirmation.value ? submission.value : undefined;
  if (!pending) {
    const random = crypto.getRandomValues(new Uint8Array(16));
    const key = Array.from(random, (byte) => byte.toString(16).padStart(2, '0')).join('');
    pending = { request: { ...requestPayload.value, idempotencyKey: `cloud-chain-${key}` } };
    remember(pending);
  }
  submitting.value = true;
  submitError.value = '';
  submitStatus.value = '';
  try {
    const job = await client.startChainTest(pending.request, lifetime.signal);
    if (lifetime.signal.aborted) return;
    if (job.projectId !== projectId) throw new Error('任务响应与当前项目不符。');
    remember({ request: pending.request, jobId: job.jobId });
    mergeJob(job);
    submitStatus.value = '联测任务已提交。';
  } catch (error) {
    if (lifetime.signal.aborted || submission.value?.jobId) return;
    submitError.value = message(error);
    if (error instanceof CloudApiError && error.status >= 400 && error.status < 500
      && error.status !== 408 && error.status !== 429) remember();
  } finally {
    submitting.value = false;
  }
}

function isActive(job: CloudJob) {
  return job.status === 'QUEUED' || job.status === 'RUNNING';
}

function stopPolling(jobId: string) {
  const poll = polls.get(jobId);
  if (!poll) return;
  polls.delete(jobId);
  clearTimeout(poll.timer);
  poll.controller.abort();
}

function mergeJob(incoming: CloudJob) {
  if (lifetime.signal.aborted || incoming.projectId !== projectId) return;
  const index = jobs.value.findIndex((job) => job.jobId === incoming.jobId);
  const previous = jobs.value[index];
  if (previous && (
    (incoming.lastSeq ?? 0) < (previous.lastSeq ?? 0)
    || ((incoming.lastSeq ?? 0) === (previous.lastSeq ?? 0) && Date.parse(incoming.updatedAt) < Date.parse(previous.updatedAt))
  )) return;
  jobErrors.delete(incoming.jobId);
  if (index < 0) {
    jobs.value = [...jobs.value, incoming].sort((a, b) => Date.parse(b.createdAt) - Date.parse(a.createdAt));
  } else {
    jobs.value = jobs.value.map((job, position) => position === index ? incoming : job);
  }
  const pending = submission.value;
  if (pending && !pending.jobId && incoming.idempotencyKey === pending.request.idempotencyKey) {
    remember({ request: pending.request, jobId: incoming.jobId });
    submitError.value = '';
    submitStatus.value = '已在项目任务中确认上次提交。';
  }
  if (isActive(incoming)) {
    if (!polls.has(incoming.jobId)) {
      const poll: Poll = { controller: new AbortController() };
      polls.set(incoming.jobId, poll);
      schedulePoll(incoming.jobId, poll);
    }
  } else {
    stopPolling(incoming.jobId);
  }
}

function schedulePoll(jobId: string, poll: Poll) {
  poll.timer = setTimeout(() => void pollJob(jobId, poll), 1000);
}

async function pollJob(jobId: string, poll: Poll) {
  const current = () => !lifetime.signal.aborted && polls.get(jobId) === poll;
  if (!current()) return;
  try {
    const job = await client.getJob(jobId, poll.controller.signal);
    if (!current()) return;
    mergeJob(job);
  } catch (error) {
    if (!current()) return;
    jobErrors.set(jobId, `无法更新任务状态。 ${message(error)}`);
    if (error instanceof CloudApiError && [401, 403, 404].includes(error.status)) stopPolling(jobId);
  }
  if (current()) schedulePoll(jobId, poll);
}

async function loadJobs() {
  if (loadingJobs.value) return;
  loadingJobs.value = true;
  listError.value = '';
  try {
    const items = await client.listJobs(projectId, lifetime.signal);
    if (!lifetime.signal.aborted) items.forEach(mergeJob);
  } catch (error) {
    if (!lifetime.signal.aborted) listError.value = message(error);
  } finally {
    loadingJobs.value = false;
  }
}

async function cancel(job: CloudJob) {
  if (cancelling.has(job.jobId) || job.cancelRequested || !isActive(job)) return;
  cancelling.add(job.jobId);
  jobErrors.delete(job.jobId);
  try {
    let updated: CloudJob;
    try {
      updated = await client.cancelJob(job.jobId, lifetime.signal);
    } catch (error) {
      if (!(error instanceof CloudApiError) || error.code !== 'JOB_ALREADY_TERMINAL') throw error;
      updated = await client.getJob(job.jobId, lifetime.signal);
    }
    mergeJob(updated);
  } catch (error) {
    if (!lifetime.signal.aborted) jobErrors.set(job.jobId, message(error));
  } finally {
    cancelling.delete(job.jobId);
  }
}

function reportId(job: CloudJob) {
  const id = job.result?.testRunId;
  return job.status === 'SUCCEEDED' && typeof id === 'string' ? id : '';
}

function closeReport() {
  reportRequest?.abort();
  reportJobId.value = '';
  report.value = undefined;
  loadingReport.value = false;
  reportError.value = '';
}

async function openReport(job: CloudJob) {
  const id = reportId(job);
  if (!id) return;
  closeReport();
  const request = new AbortController();
  reportRequest = request;
  reportJobId.value = job.jobId;
  loadingReport.value = true;
  try {
    const run = await client.getTestRun(id, request.signal);
    if (request.signal.aborted) return;
    if (run.testRunId !== id || run.projectId !== projectId || run.jobId !== job.jobId) {
      throw new Error('联测报告与当前任务不符。');
    }
    report.value = run;
  } catch (error) {
    if (!request.signal.aborted) reportError.value = message(error);
  } finally {
    if (!request.signal.aborted) loadingReport.value = false;
  }
}
</script>

<style scoped>
.job-actions { display: flex; flex-wrap: wrap; gap: 0.65rem; align-items: center; }
.job-actions h3, .job-row p { margin: 0.4rem 0; }
fieldset { border: 0; padding: 0; margin: 0.6rem 0; min-width: 0; }
label { display: grid; gap: 0.35rem; margin-bottom: 0.5rem; }
input, select { padding: 0.35rem; min-width: 0; }
.assertion-fields { display: grid; gap: 0.5rem; grid-template-columns: repeat(auto-fit, minmax(12rem, 1fr)); margin-top: 0.5rem; }
.jobs-heading, .report { margin-top: 1rem; border-top: 1px solid #e2e8f0; padding-top: 0.55rem; }
.job-list { list-style: none; padding: 0; }
.job-row { border-bottom: 1px solid #e2e8f0; padding: 0.55rem 0; overflow-wrap: anywhere; }
.job-error, [role="alert"] { color: #b91c1c; }
</style>
