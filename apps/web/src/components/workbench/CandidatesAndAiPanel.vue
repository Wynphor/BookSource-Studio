<template>
  <div class="card" data-testid="candidates-ai-panel">
    <h3>3. 启发式候选与手动 OpenAI-compatible Provider</h3>

    <div style="display: flex; gap: 8px; flex-wrap: wrap; align-items: center; margin-bottom: 12px;">
      <button type="button" :disabled="busy" data-testid="run-heuristic-btn" @click="runHeuristic">
        运行启发式规则分析
      </button>
      <span style="color: #475569; font-size: 0.9em;">
        提示：模型未配置、超时或返回无效内容时，仍可纯人工编辑、测试并导出。
      </span>
    </div>

    <details style="margin-bottom: 12px;" data-testid="ai-provider-section">
      <summary style="cursor: pointer; font-weight: 600;">手动配置 OpenAI-compatible Provider 与任务绑定</summary>
      <div class="card" style="margin-top: 8px;">
        <div style="display: grid; grid-template-columns: 1fr 1fr; gap: 8px;">
          <label>
            Provider ID：
            <input v-model="providerForm.providerId" type="text" style="width: 100%" data-testid="ai-provider-id-input" />
          </label>
          <label>
            显示名称：
            <input v-model="providerForm.name" type="text" style="width: 100%" data-testid="ai-provider-name-input" />
          </label>
          <label>
            Endpoint URL：
            <input v-model="providerForm.endpoint" type="text" style="width: 100%" data-testid="ai-provider-endpoint-input" placeholder="http://127.0.0.1:18499" />
          </label>
          <label>
            默认模型名：
            <input v-model="providerForm.defaultModel" type="text" style="width: 100%" data-testid="ai-provider-model-input" placeholder="mock-novel-v1" />
          </label>
          <label>
            API Key（仅存本地会话内存，不写入 SQLite）：
            <input v-model="providerForm.apiKey" type="password" style="width: 100%" data-testid="ai-provider-apikey-input" />
          </label>
          <label>
            超时秒数：
            <input v-model.number="providerForm.timeoutSeconds" type="number" step="0.5" style="width: 100%" data-testid="ai-provider-timeout-input" />
          </label>
        </div>
        <div style="display: flex; gap: 8px; margin-top: 8px; flex-wrap: wrap;">
          <button type="button" :disabled="busy" data-testid="save-ai-provider-btn" @click="saveProvider">
            保存 Provider 并绑定 rule_candidate
          </button>
          <button type="button" :disabled="busy" data-testid="validate-ai-provider-btn" @click="checkProvider">
            校验连接与模型列表
          </button>
        </div>

        <div v-if="providers.length > 0" style="margin-top: 8px;" data-testid="ai-providers-list">
          <div v-for="p in providers" :key="p.providerId">
            <code>{{ p.providerId }}</code> ({{ p.name }}) · {{ p.endpoint }} · 模型 <code>{{ p.defaultModel }}</code> ·
            凭据状态：{{ p.hasCredential ? '已就绪（session_memory）' : '未提供' }}
          </div>
        </div>
        <p v-if="providerMsg" data-testid="ai-provider-msg">{{ providerMsg }}</p>

        <div class="card" style="margin-top: 8px;" data-testid="ai-task-bindings-box">
          <strong>分任务模型绑定（生成 / 审查 / 修复各自独立配置）：</strong>
          <div
            v-for="taskKey in taskKeys"
            :key="taskKey"
            style="display: grid; grid-template-columns: 190px 1fr 1fr auto; gap: 8px; align-items: end; margin-top: 6px;"
          >
            <div>
              <code>{{ taskKey }}</code>
              <div style="font-size: 0.85em; color: #475569;">{{ taskLabel(taskKey) }}</div>
            </div>
            <label>
              Provider：
              <select v-model="bindingForms[taskKey].providerId" :data-testid="`binding-provider-${taskKey}`" style="width: 100%">
                <option value="">请选择 Provider</option>
                <option v-for="p in providers" :key="p.providerId" :value="p.providerId">
                  {{ p.providerId }} ({{ p.name }})
                </option>
              </select>
            </label>
            <label>
              模型名：
              <input v-model="bindingForms[taskKey].model" type="text" :data-testid="`binding-model-${taskKey}`" style="width: 100%" />
            </label>
            <button
              type="button"
              :disabled="busy || !bindingForms[taskKey].providerId || !bindingForms[taskKey].model.trim()"
              :data-testid="`save-binding-btn-${taskKey}`"
              @click="saveTaskBinding(taskKey)"
            >
              保存绑定
            </button>
          </div>
          <div v-if="bindings.length > 0" style="margin-top: 6px; font-size: 0.9em;" data-testid="ai-bindings-list">
            当前绑定：
            <span v-for="b in bindings" :key="b.task" style="margin-right: 10px;">
              <code>{{ b.task }}</code> → <code>{{ b.providerId }}/{{ b.model }}</code>
            </span>
          </div>
        </div>
      </div>

      <div class="card" style="margin-top: 8px;">
        <strong>主动触发模型生成（发送前必须先预览待发送内容，且确认绑定到当前预览）：</strong>
        <div style="display: flex; gap: 8px; align-items: center; margin-top: 8px; flex-wrap: wrap;">
          <label>
            目标阶段：
            <select v-model="aiStage" data-testid="ai-stage-select">
              <option value="search">search</option>
              <option value="detail">detail</option>
              <option value="toc">toc</option>
              <option value="content">content</option>
            </select>
          </label>
          <label style="flex: 1; min-width: 200px;">
            附加上下文（可选）：
            <input v-model="failureContext" type="text" style="width: 100%" data-testid="ai-failure-context-input" placeholder="例如：说明缺失字段或目标列表特征" />
          </label>
          <button type="button" :disabled="busy" data-testid="preview-ai-payload-btn" @click="loadPayloadPreview">
            1. 预览待发送内容
          </button>
        </div>

        <p v-if="previewInvalidatedMsg" style="color: #b45309; margin-top: 6px;" data-testid="ai-preview-stale-notice">
          {{ previewInvalidatedMsg }}
        </p>

        <div v-if="payloadPreview" class="card" style="margin-top: 8px;" data-testid="ai-payload-preview-box">
          <div>
            配置状态：<strong>{{ payloadPreview.configured ? '已就绪' : '未配置或未启用' }}</strong> ·
            Provider：<code>{{ payloadPreview.providerId || '无' }}</code> ·
            目标端点：<code data-testid="ai-payload-endpoint-text">{{ payloadPreview.providerEndpoint || '无' }}</code> ·
            模型：<code data-testid="ai-payload-model-text">{{ payloadPreview.model || '无' }}</code>
          </div>
          <div>
            项目 revision：<code>{{ payloadPreview.projectRevision }}</code> ·
            阶段：<code>{{ payloadPreview.stage }}</code> ·
            快照 ID：<code>{{ payloadPreview.snapshotId.slice(0, 12) }}...</code> ·
            样本 URL：<code>{{ payloadPreview.pageUrl }}</code>
          </div>
          <div>
            片段长度：{{ payloadPreview.snippetChars }} 字符 ({{ payloadPreview.snippetBytes }} B) ·
            估算 Prompt Tokens：{{ payloadPreview.estimatedPromptTokens }} ·
            预览摘要：<code>{{ payloadPreview.previewDigest.slice(0, 12) }}...</code>
          </div>
          <div style="margin-top: 6px;">
            <strong>待发送 HTML 片段：</strong>
            <pre data-testid="ai-payload-snippet-text" style="max-height: 140px; overflow: auto;">{{ payloadPreview.htmlSnippet }}</pre>
          </div>
          <div style="margin-top: 6px;">
            <strong>待发送当前规则草稿：</strong>
            <pre data-testid="ai-payload-spec-text" style="max-height: 140px; overflow: auto;">{{ JSON.stringify(payloadPreview.currentSpec, null, 2) }}</pre>
          </div>
          <div style="margin-top: 6px;">
            <strong>其他上下文：</strong>
            <span data-testid="ai-payload-context-text">{{ payloadPreview.failureContext || '（无附加上下文）' }}</span>
          </div>
          <div style="display: flex; gap: 8px; margin-top: 8px; flex-wrap: wrap;">
            <button
              type="button"
              :disabled="busy || !payloadPreview.configured || !payloadPreview.previewToken"
              data-testid="confirm-send-ai-btn"
              @click="confirmGenerateAi"
            >
              2. 确认按此预览发送并生成候选
            </button>
            <button
              type="button"
              :disabled="busy || !payloadPreview.configured || !payloadPreview.previewToken"
              data-testid="confirm-send-ai-job-btn"
              @click="confirmGenerateAiJob"
            >
              2b. 确认按此预览提交异步任务
            </button>
          </div>
        </div>
      </div>
    </details>

    <p v-if="candidateStaleError" style="color: #b91c1c; font-weight: 600;" data-testid="candidate-stale-error">
      {{ candidateStaleError }}
    </p>
    <p v-if="panelError" style="color: #b91c1c;" data-testid="candidate-panel-error">{{ panelError }}</p>
    <p v-if="panelNotice" style="color: #047857;" data-testid="candidate-panel-notice">{{ panelNotice }}</p>

    <div v-if="candidates.length > 0" data-testid="candidates-list">
      <div
        v-for="cand in candidates"
        :key="cand.candidateId"
        class="card"
        :data-testid="`candidate-card-${cand.candidateId}`"
      >
        <div style="display: flex; justify-content: space-between; gap: 8px; flex-wrap: wrap;">
          <div>
            <strong>{{ cand.origin === 'heuristic' ? '启发式候选' : `AI 候选 (${cand.model})` }}</strong> ·
            阶段：<code>{{ cand.stage }}</code> ·
            基准 <code>rev {{ cand.baseRevision }}</code> ·
            状态：<strong :data-testid="`candidate-status-${cand.candidateId}`">{{ cand.status }}</strong> ·
            Schema：{{ cand.schemaValid ? '有效' : '无效' }}
            <span
              v-if="cand.status === 'REVIEW_REQUIRED' && cand.baseRevision !== expectedRevision"
              style="color: #b91c1c; margin-left: 6px;"
              :data-testid="`candidate-stale-badge-${cand.candidateId}`"
            >
              [已过期：当前项目为 rev {{ expectedRevision }}，请重新生成]
            </span>
          </div>
          <div v-if="cand.status === 'REVIEW_REQUIRED'" style="display: flex; gap: 8px;">
            <button
              type="button"
              :disabled="busy || !cand.schemaValid"
              :data-testid="`apply-candidate-btn-${cand.candidateId}`"
              @click="applyCand(cand.candidateId)"
            >
              确认应用到草稿
            </button>
            <button
              type="button"
              :disabled="busy"
              :data-testid="`discard-candidate-btn-${cand.candidateId}`"
              @click="discardCand(cand.candidateId)"
            >
              丢弃
            </button>
          </div>
        </div>

        <p style="margin: 6px 0;" data-testid="candidate-rationale-text">理由（纯文本）：{{ cand.rationale }}</p>
        <div v-if="(cand.uncertainties ?? []).length > 0">
          不确定项：
          <ul>
            <li v-for="(u, i) in (cand.uncertainties ?? [])" :key="i">{{ u }}</li>
          </ul>
        </div>
        <div v-if="(cand.diff ?? []).length > 0" data-testid="candidate-diff-box">
          <strong>字段差异 ({{ (cand.diff ?? []).length }} 项)：</strong>
          <ul style="max-height: 150px; overflow: auto;">
            <li v-for="(d, idx) in (cand.diff ?? [])" :key="idx">
              [{{ d.changeType }}] <code>{{ d.fieldPath }}</code>:
              <code>{{ JSON.stringify(d.before) }}</code> → <code>{{ JSON.stringify(d.after) }}</code>
            </li>
          </ul>
        </div>
      </div>
    </div>
  </div>
</template>

<script setup lang="ts">
import { onBeforeUnmount, onMounted, ref, watch } from 'vue';
import {
  analyzeWebsite,
  ApiClientError,
  applyCandidate,
  discardCandidate,
  generateAiCandidate,
  listAiBindings,
  listAiProviders,
  previewGeneratePayload,
  startAiGenerateJob,
  upsertAiBinding,
  upsertAiProvider,
  validateAiProvider,
  type AiTaskName,
  type PreviewGeneratePayloadResponse,
  type ProviderSummaryResponse,
  type RuleCandidateResponse,
  type TaskBindingResponse,
} from '../../api/client';

const props = defineProps<{
  projectId: string;
  websiteId: string;
  expectedRevision: number;
  candidates: RuleCandidateResponse[];
  onReload: () => Promise<void>;
}>();

const emit = defineEmits<{
  (e: 'job-started', jobId: string): void;
  (e: 'ai-config-changed'): void;
}>();

const busy = ref(false);
const panelError = ref('');
const panelNotice = ref('');
const candidateStaleError = ref('');
const previewInvalidatedMsg = ref('');
const providerMsg = ref('');
const providers = ref<ProviderSummaryResponse[]>([]);
const bindings = ref<TaskBindingResponse[]>([]);
const taskKeys: AiTaskName[] = ['rule_candidate', 'rule_review', 'rule_repair'];
const bindingForms = ref<Record<AiTaskName, { providerId: string; model: string }>>({
  rule_candidate: { providerId: '', model: 'mock-novel-v1' },
  rule_review: { providerId: '', model: 'mock-review-v1' },
  rule_repair: { providerId: '', model: 'mock-repair-v1' },
});
const aiStage = ref<'search' | 'detail' | 'toc' | 'content'>('search');
const failureContext = ref('');
const payloadPreview = ref<PreviewGeneratePayloadResponse | null>(null);

let unmounted = false;
onBeforeUnmount(() => {
  unmounted = true;
});

const providerForm = ref({
  providerId: 'openai-manual',
  name: 'OpenAI Compatible Provider',
  endpoint: '',
  defaultModel: 'mock-novel-v1',
  apiKey: '',
  timeoutSeconds: 10,
});

function invalidatePreview(reason: string) {
  if (payloadPreview.value !== null) {
    payloadPreview.value = null;
    previewInvalidatedMsg.value = reason;
  }
}

watch([aiStage, failureContext], () => {
  invalidatePreview('阶段或上下文已变更，请重新预览后再发送。');
});

watch(
  () => props.expectedRevision,
  () => {
    invalidatePreview('项目草稿或样本已更新，请重新预览后再发送。');
  },
);

function taskLabel(t: AiTaskName): string {
  if (t === 'rule_candidate') return '规则生成';
  if (t === 'rule_review') return '模型审查';
  return '规则修复';
}

async function refreshProviders() {
  try {
    const [res, bList] = await Promise.all([listAiProviders(), listAiBindings()]);
    if (unmounted) return;
    providers.value = res;
    bindings.value = bList;
    for (const b of bList) {
      bindingForms.value[b.task] = { providerId: b.providerId, model: b.model };
    }
    if (res.length > 0) {
      for (const tk of taskKeys) {
        if (!bindingForms.value[tk].providerId) {
          bindingForms.value[tk].providerId = res[0]!.providerId;
        }
      }
    }
  } catch {
    // ignore before session ready
  }
}

async function saveTaskBinding(taskKey: AiTaskName) {
  const form = bindingForms.value[taskKey];
  busy.value = true;
  providerMsg.value = '';
  try {
    const saved = await upsertAiBinding(taskKey, {
      providerId: form.providerId.trim(),
      model: form.model.trim(),
    });
    if (unmounted) return;
    invalidatePreview('任务绑定已更新，请重新预览后再发送。');
    emit('ai-config-changed');
    providerMsg.value = `已保存任务绑定：${saved.task} -> ${saved.providerId} (${saved.model})。`;
    await refreshProviders();
  } catch (err) {
    if (unmounted) return;
    providerMsg.value = err instanceof ApiClientError ? `${err.code}: ${err.message}` : String(err);
  } finally {
    if (!unmounted) busy.value = false;
  }
}

onMounted(refreshProviders);

async function runHeuristic() {
  const reqProjectId = props.projectId;
  busy.value = true;
  panelError.value = '';
  panelNotice.value = '';
  candidateStaleError.value = '';
  try {
    const cand = await analyzeWebsite(props.websiteId, { stage: 'all' });
    if (unmounted || props.projectId !== reqProjectId) return;
    await props.onReload();
    if (unmounted || props.projectId !== reqProjectId) return;
    panelNotice.value = `已生成启发式候选 (${(cand.diff ?? []).length} 处差异)，请审核差异后确认应用。`;
  } catch (err) {
    if (unmounted || props.projectId !== reqProjectId) return;
    panelError.value = err instanceof ApiClientError ? `${err.code}: ${err.message}` : String(err);
  } finally {
    if (!unmounted) busy.value = false;
  }
}

async function saveProvider() {
  busy.value = true;
  providerMsg.value = '';
  try {
    const saved = await upsertAiProvider({
      providerId: providerForm.value.providerId.trim(),
      name: providerForm.value.name.trim(),
      kind: 'openai_compatible',
      endpoint: providerForm.value.endpoint.trim(),
      defaultModel: providerForm.value.defaultModel.trim(),
      apiKey: providerForm.value.apiKey || undefined,
      timeoutSeconds: providerForm.value.timeoutSeconds,
      enabled: true,
    });
    if (unmounted) return;
    await upsertAiBinding('rule_candidate', {
      providerId: saved.providerId,
      model: saved.defaultModel,
    });
    if (unmounted) return;
    invalidatePreview('Provider 配置或绑定模型已更新，请重新预览后再发送。');
    emit('ai-config-changed');
    providerMsg.value = `已保存 Provider '${saved.providerId}' 并绑定至 rule_candidate (${saved.defaultModel})。`;
    await refreshProviders();
  } catch (err) {
    if (unmounted) return;
    providerMsg.value = err instanceof ApiClientError ? `${err.code}: ${err.message}` : String(err);
  } finally {
    if (!unmounted) busy.value = false;
  }
}

async function checkProvider() {
  busy.value = true;
  providerMsg.value = '';
  try {
    const res = await validateAiProvider(providerForm.value.providerId.trim());
    if (unmounted) return;
    providerMsg.value = res.ok
      ? `连接成功，可用模型：${(res.availableModels ?? []).join(', ') || '（无返回列表）'}`
      : `连接失败 [${res.errorCode}]: ${res.message}`;
  } catch (err) {
    if (unmounted) return;
    providerMsg.value = err instanceof ApiClientError ? `${err.code}: ${err.message}` : String(err);
  } finally {
    if (!unmounted) busy.value = false;
  }
}

async function loadPayloadPreview() {
  const reqProjectId = props.projectId;
  busy.value = true;
  panelError.value = '';
  previewInvalidatedMsg.value = '';
  try {
    const res = await previewGeneratePayload({
      projectId: reqProjectId,
      stage: aiStage.value,
      task: 'rule_candidate',
      maxSnippetChars: 6000,
      failureContext: failureContext.value.trim() || undefined,
    });
    if (unmounted || props.projectId !== reqProjectId) return;
    payloadPreview.value = res;
  } catch (err) {
    if (unmounted || props.projectId !== reqProjectId) return;
    panelError.value = err instanceof ApiClientError ? `${err.code}: ${err.message}` : String(err);
  } finally {
    if (!unmounted) busy.value = false;
  }
}

async function confirmGenerateAi() {
  const reqProjectId = props.projectId;
  if (!payloadPreview.value?.previewToken) {
    panelError.value = 'AI_PREVIEW_REQUIRED: 请先点击“预览待发送内容”后再确认发送。';
    return;
  }
  busy.value = true;
  panelError.value = '';
  panelNotice.value = '';
  candidateStaleError.value = '';
  try {
    const res = await generateAiCandidate({
      projectId: reqProjectId,
      stage: aiStage.value,
      task: 'rule_candidate',
      maxSnippetChars: 6000,
      userConfirmedSend: true,
      previewToken: payloadPreview.value.previewToken,
      failureContext: failureContext.value.trim() || undefined,
    });
    if (unmounted || props.projectId !== reqProjectId) return;
    if (!res.ok) {
      panelError.value = `模型调用未产出有效候选 [${res.errorCode}]: ${res.errorMessage}（人工编辑与导出不受影响）`;
    } else {
      await props.onReload();
      if (unmounted || props.projectId !== reqProjectId) return;
      panelNotice.value = `模型 ${res.model} 已返回候选（总 tokens=${res.usage?.totalTokens ?? 0}），请审核差异后确认应用。`;
    }
  } catch (err) {
    if (unmounted || props.projectId !== reqProjectId) return;
    if (err instanceof ApiClientError && err.code === 'AI_PREVIEW_STALE') {
      payloadPreview.value = null;
      previewInvalidatedMsg.value = `${err.code}: ${err.message}`;
    } else {
      panelError.value = err instanceof ApiClientError ? `${err.code}: ${err.message}` : String(err);
    }
  } finally {
    if (!unmounted) busy.value = false;
  }
}

async function confirmGenerateAiJob() {
  const reqProjectId = props.projectId;
  if (!payloadPreview.value?.previewToken) {
    panelError.value = 'AI_PREVIEW_REQUIRED: 请先点击“预览待发送内容”后再确认发送。';
    return;
  }
  busy.value = true;
  panelError.value = '';
  panelNotice.value = '';
  candidateStaleError.value = '';
  try {
    const tokenPart = payloadPreview.value.previewToken.slice(0, 24);
    const job = await startAiGenerateJob({
      projectId: reqProjectId,
      stage: aiStage.value,
      task: 'rule_candidate',
      maxSnippetChars: 6000,
      userConfirmedSend: true,
      previewToken: payloadPreview.value.previewToken,
      failureContext: failureContext.value.trim() || undefined,
      idempotencyKey: `ai-${reqProjectId}-${tokenPart}`,
    });
    if (unmounted || props.projectId !== reqProjectId) return;
    panelNotice.value = `已提交异步模型任务 ${job.jobId} (${job.status})，请在下方任务面板查看进度。`;
    emit('job-started', job.jobId);
  } catch (err) {
    if (unmounted || props.projectId !== reqProjectId) return;
    if (err instanceof ApiClientError && (err.code === 'AI_PREVIEW_STALE' || err.code === 'AI_PREVIEW_ALREADY_CONSUMED')) {
      payloadPreview.value = null;
      previewInvalidatedMsg.value = `${err.code}: ${err.message}`;
    } else {
      panelError.value = err instanceof ApiClientError ? `${err.code}: ${err.message}` : String(err);
    }
  } finally {
    if (!unmounted) busy.value = false;
  }
}

async function applyCand(candidateId: string) {
  const reqProjectId = props.projectId;
  busy.value = true;
  panelError.value = '';
  panelNotice.value = '';
  candidateStaleError.value = '';
  try {
    await applyCandidate(candidateId, { expectedRevision: props.expectedRevision });
    if (unmounted || props.projectId !== reqProjectId) return;
    await props.onReload();
    if (unmounted || props.projectId !== reqProjectId) return;
    panelNotice.value = '候选已应用到当前草稿（旧测试结果已自动标为过期）。';
  } catch (err) {
    if (unmounted || props.projectId !== reqProjectId) return;
    if (err instanceof ApiClientError && err.code === 'CANDIDATE_STALE_BASE_REVISION') {
      candidateStaleError.value = `候选已过期 (${err.code})：${err.message} 请重新生成候选后再应用。`;
    } else {
      panelError.value = err instanceof ApiClientError ? `${err.code}: ${err.message}` : String(err);
    }
  } finally {
    if (!unmounted) busy.value = false;
  }
}

async function discardCand(candidateId: string) {
  const reqProjectId = props.projectId;
  busy.value = true;
  panelError.value = '';
  candidateStaleError.value = '';
  try {
    await discardCandidate(candidateId);
    if (unmounted || props.projectId !== reqProjectId) return;
    await props.onReload();
  } catch (err) {
    if (unmounted || props.projectId !== reqProjectId) return;
    panelError.value = err instanceof ApiClientError ? `${err.code}: ${err.message}` : String(err);
  } finally {
    if (!unmounted) busy.value = false;
  }
}
</script>
