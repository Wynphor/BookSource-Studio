<template>
  <div class="card" data-testid="candidates-ai-panel">
    <h3>根据样本生成候选规则</h3>

    <div style="display: flex; gap: 8px; flex-wrap: wrap; align-items: center; margin-bottom: 12px;">
      <label>
        分析范围：
        <select v-model="heuristicStage" data-testid="heuristic-stage-select">
          <option value="all">全部已保存样本</option>
          <option value="search">仅搜索页</option>
          <option value="detail">仅详情页</option>
          <option value="toc">仅目录页</option>
          <option value="content">仅正文页</option>
        </select>
      </label>
      <button type="button" class="studio-primary" :disabled="busy" data-testid="run-heuristic-btn" @click="runHeuristic">
        从样本生成规则
      </button>
      <span style="color: #475569; font-size: 0.9em;">
        根据样本提取书名、章节和正文。
      </span>
    </div>

    <details style="margin-bottom: 12px;" data-testid="ai-provider-section">
      <summary style="cursor: pointer; font-weight: 600;">使用 AI 辅助生成（可选）</summary>
      <div class="card" style="margin-top: 8px;">
        <div
          v-if="credentialStoreStatus"
          class="card"
          style="margin-bottom: 8px; padding: 8px 10px; background: #f8fafc;"
          :style="credentialStoreStatus.mode === 'unavailable' ? { borderColor: '#b91c1c', background: '#fef2f2' } : {}"
          data-testid="ai-credential-store-banner"
        >
          <div style="display: flex; justify-content: space-between; gap: 8px; flex-wrap: wrap; align-items: center;">
            <div>
              <strong>凭据存储模式：</strong>
              <code data-testid="ai-credential-mode-badge">{{ credentialStoreStatus.mode }}</code> ·
              OS 后端：<code>{{ credentialStoreStatus.osBackendName }}</code>
              ({{ credentialStoreStatus.osBackendAvailable ? '可用' : '不可用' }})
            </div>
            <div style="display: flex; gap: 8px; flex-wrap: wrap;">
              <button
                v-if="credentialStoreStatus.mode !== 'session_memory'"
                type="button"
                :disabled="busy"
                data-testid="enable-session-memory-btn"
                @click="switchCredentialMode('session_memory')"
              >
                启用会话内存模式
              </button>
              <button
                v-if="credentialStoreStatus.mode === 'session_memory' && credentialStoreStatus.osBackendAvailable"
                type="button"
                :disabled="busy"
                data-testid="enable-os-credential-btn"
                @click="switchCredentialMode('windows_credential_manager')"
              >
                切回 Windows 系统凭据
              </button>
            </div>
          </div>
          <div v-if="credentialStoreStatus.warning" style="color: #b45309; margin-top: 4px; font-size: 0.9em;" data-testid="ai-credential-store-warning">
            {{ credentialStoreStatus.warning }}
          </div>
        </div>

        <h4 class="provider-heading">配置 AI 服务</h4>
        <div class="provider-fields">
          <label>
            服务类型
            <select v-model="providerForm.kind" style="width: 100%" data-testid="ai-provider-kind-select" @change="onProviderKindChange">
              <option value="openai_compatible">OpenAI 或兼容服务</option>
              <option value="anthropic">Anthropic Claude</option>
              <option value="gemini">Google Gemini</option>
            </select>
          </label>
          <label>
            服务地址
            <input v-model="providerForm.endpoint" type="text" style="width: 100%" data-testid="ai-provider-endpoint-input" :placeholder="selectedKindInfo?.defaultEndpointHint || 'http://127.0.0.1:18499'" />
          </label>
          <label>
            模型名称
            <input v-model="providerForm.defaultModel" type="text" list="ai-discovered-models-datalist" style="width: 100%" data-testid="ai-provider-model-input" placeholder="mock-novel-v1" />
          </label>
          <label>
            API 密钥 <small>更新服务时留空可保留已存密钥</small>
            <input v-model="providerForm.apiKey" type="password" style="width: 100%" data-testid="ai-provider-apikey-input" />
          </label>
        </div>
        <details class="provider-advanced" :open="fullView" data-testid="ai-provider-advanced">
          <summary>服务名称、标识与超时</summary>
          <div class="provider-fields">
            <label>
              服务标识
              <input v-model="providerForm.providerId" type="text" data-testid="ai-provider-id-input" />
            </label>
            <label>
              显示名称
              <input v-model="providerForm.name" type="text" data-testid="ai-provider-name-input" />
            </label>
            <label>
              超时秒数
              <input v-model.number="providerForm.timeoutSeconds" type="number" step="0.5" data-testid="ai-provider-timeout-input" />
            </label>
            <div v-if="selectedKindInfo" class="provider-protocol" data-testid="ai-provider-protocol-hint">
              {{ selectedKindInfo.protocol }} · <code>{{ selectedKindInfo.authHeader }}</code>
              <div>{{ selectedKindInfo.notes }}</div>
            </div>
          </div>
        </details>
        <datalist id="ai-discovered-models-datalist">
          <option v-for="m in allDiscoveredModels" :key="m" :value="m" />
        </datalist>

        <div style="display: flex; gap: 8px; margin-top: 8px; flex-wrap: wrap;">
          <button type="button" class="studio-primary" :disabled="busy" data-testid="save-ai-provider-btn" @click="saveProvider">
            保存并用于生成规则
          </button>
          <button type="button" :disabled="busy" data-testid="validate-ai-provider-btn" @click="checkProvider()">
            校验连接与模型列表
          </button>
        </div>

        <div v-if="providers.length > 0" style="margin-top: 8px;" data-testid="ai-providers-list">
          <div
            v-for="p in providers"
            :key="p.providerId"
            class="card"
            style="margin-bottom: 6px; padding: 8px 10px;"
            :data-testid="`ai-provider-row-${p.providerId}`"
          >
            <div style="display: flex; justify-content: space-between; gap: 8px; flex-wrap: wrap; align-items: center;">
              <div>
                <code>{{ p.providerId }}</code> ({{ p.name }}) ·
                协议 <code>{{ p.kind }}</code> ·
                {{ p.endpoint }} ·
                默认模型 <code>{{ p.defaultModel }}</code> ·
                凭据引用 <code>{{ p.credentialRef }}</code> ·
                存储：<code>{{ p.credentialMode }}</code> ·
                凭据状态：<strong :data-testid="`provider-cred-status-${p.providerId}`">{{ credentialStatusLabel(p.credentialStatus) }}</strong>
              </div>
              <div style="display: flex; gap: 6px; flex-wrap: wrap;">
                <button type="button" :disabled="busy" :data-testid="`validate-provider-btn-${p.providerId}`" @click="checkProvider(p.providerId)">
                  校验/拉取模型
                </button>
                <button type="button" :disabled="busy" :data-testid="`delete-credential-btn-${p.providerId}`" @click="removeProviderCredential(p.providerId)">
                  删除密钥
                </button>
                <button type="button" :disabled="busy" :data-testid="`delete-provider-btn-${p.providerId}`" @click="removeProvider(p.providerId)">
                  删除 Provider
                </button>
              </div>
            </div>
            <div style="display: flex; gap: 6px; align-items: center; margin-top: 6px; flex-wrap: wrap;">
              <input
                v-model="rotateKeys[p.providerId]"
                type="password"
                :placeholder="p.hasCredential ? '输入新密钥以轮换 API Key' : '重新录入或补充 API Key'"
                :data-testid="`rotate-credential-input-${p.providerId}`"
                style="min-width: 240px;"
              />
              <button
                type="button"
                :disabled="busy || !(rotateKeys[p.providerId] || '').trim()"
                :data-testid="`rotate-credential-btn-${p.providerId}`"
                @click="rotateKey(p.providerId)"
              >
                {{ p.hasCredential ? '轮换密钥' : '重新录入密钥' }}
              </button>
              <span v-if="(discoveredModelsByProvider[p.providerId] ?? []).length > 0" :data-testid="`provider-models-${p.providerId}`" style="font-size: 0.88em;">
                已发现模型：
                <button
                  v-for="m in discoveredModelsByProvider[p.providerId]"
                  :key="m"
                  type="button"
                  :disabled="busy"
                  style="margin-right: 4px;"
                  @click="providerForm.defaultModel = m"
                >
                  {{ m }}
                </button>
              </span>
            </div>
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
                  {{ p.providerId }} ({{ p.kind }})
                </option>
              </select>
            </label>
            <label>
              模型名（可选或手填）：
              <input v-model="bindingForms[taskKey].model" type="text" list="ai-discovered-models-datalist" :data-testid="`binding-model-${taskKey}`" style="width: 100%" />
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
          <label>
            发送的样本片段
            <select v-model.number="snippetLimit" :disabled="busy" data-testid="ai-snippet-limit-select">
              <option :value="6000">前 6,000 字符</option>
              <option :value="10000">前 10,000 字符</option>
              <option :value="16000">前 16,000 字符</option>
              <option :value="20000">前 20,000 字符</option>
            </select>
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
            配置状态：<strong>{{ payloadPreview.configured ? '已就绪' : '未配置、未启用或缺少凭据' }}</strong>
            <span v-if="payloadPreview.configIssueCode" style="color: #b91c1c;" data-testid="ai-payload-config-issue">
              [{{ payloadPreview.configIssueCode }}]
            </span> ·
            Provider：<code>{{ payloadPreview.providerId || '无' }}</code>
            <span v-if="payloadPreview.providerKind">(<code data-testid="ai-payload-provider-kind">{{ payloadPreview.providerKind }}</code>)</span> ·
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
    <p v-if="panelError" style="color: #b91c1c;" role="alert" data-testid="candidate-panel-error">{{ panelError }}</p>
    <p v-if="panelNotice" style="color: #047857;" role="status" data-testid="candidate-panel-notice">{{ panelNotice }}</p>

    <div v-if="candidates.length > 0" data-testid="candidates-list">
      <div
        v-for="cand in candidates"
        :key="cand.candidateId"
        class="card"
        :data-testid="`candidate-card-${cand.candidateId}`"
      >
        <div style="display: flex; justify-content: space-between; gap: 8px; flex-wrap: wrap;">
          <div>
            <strong>{{ cand.origin === 'heuristic' ? '从样本生成的规则' : `AI 候选 (${cand.model})` }}</strong> ·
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
              class="studio-primary"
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

        <p style="margin: 6px 0;" data-testid="candidate-rationale-text">生成说明：{{ cand.rationale }}</p>
        <div v-if="(cand.uncertainties ?? []).length > 0">
          不确定项：
          <ul>
            <li v-for="(u, i) in (cand.uncertainties ?? [])" :key="i">{{ u }}</li>
          </ul>
        </div>
        <div v-if="(cand.diagnostics ?? []).length > 0" style="margin: 6px 0;" data-testid="candidate-diagnostics-list">
          <strong>候选诊断 ({{ (cand.diagnostics ?? []).length }} 项)：</strong>
          <ul>
            <li v-for="(diag, didx) in (cand.diagnostics ?? [])" :key="didx">
              [{{ diag.severity }}/{{ diag.category }}] <code>{{ diag.fieldPath }}</code> — {{ diag.code }}: {{ diag.message }}
            </li>
          </ul>
        </div>
        <div
          v-if="cand.stagePreviews && Object.keys(cand.stagePreviews).length > 0"
          style="margin: 8px 0;"
          data-testid="candidate-stage-previews"
        >
          <strong>各阶段候选预览（实际执行器验证）：</strong>
          <div style="display: grid; grid-template-columns: repeat(auto-fit, minmax(230px, 1fr)); gap: 8px; margin-top: 6px;">
            <div
              v-for="stKey in (['search', 'detail', 'toc', 'content'] as const)"
              :key="stKey"
              v-show="cand.stagePreviews?.[stKey]"
              class="card"
              style="margin-bottom: 0;"
              :data-testid="`candidate-stage-preview-${stKey}`"
            >
              <template v-if="cand.stagePreviews?.[stKey]">
                <div>
                  <strong>{{ stKey }}</strong>:
                  <strong :style="{ color: cand.stagePreviews[stKey]!.ok ? '#047857' : '#b91c1c' }">
                    {{ cand.stagePreviews[stKey]!.ok ? '通过' : '失败' }}
                  </strong>
                  · 匹配 {{ cand.stagePreviews[stKey]!.matchCount }}
                </div>
                <div v-if="cand.stagePreviews[stKey]!.selectedSelector" style="font-size: 0.9em;">
                  选择器：<code>{{ cand.stagePreviews[stKey]!.selectedSelector }}</code>
                </div>
                <div style="font-size: 0.9em; word-break: break-all;" :data-testid="`candidate-preview-first-hit-${stKey}`">
                  首条命中：<code>{{ formatFirstHit(cand.stagePreviews[stKey]!.firstHit) }}</code>
                </div>
                <div v-if="(cand.stagePreviews[stKey]!.missingFields ?? []).length > 0" style="color: #b91c1c; font-size: 0.9em;">
                  缺失关键字段：{{ cand.stagePreviews[stKey]!.missingFields!.join(', ') }}
                </div>
                <div v-if="(cand.stagePreviews[stKey]!.noiseSignals ?? []).length > 0" style="color: #b45309; font-size: 0.9em;">
                  混入信号：{{ cand.stagePreviews[stKey]!.noiseSignals!.join(', ') }}
                </div>
                <div
                  v-if="cand.stagePreviews[stKey]!.needsManualReview"
                  style="color: #b45309; font-size: 0.9em; margin-top: 4px;"
                  :data-testid="`candidate-manual-review-hint-${stKey}`"
                >
                  建议人工调整：{{ cand.stagePreviews[stKey]!.manualReviewReason || '请核对首条命中与选择器后应用。' }}
                </div>
                <ul v-if="(cand.stagePreviews[stKey]!.diagnostics ?? []).length > 0" style="margin: 4px 0 0 18px; padding: 0; font-size: 0.85em;">
                  <li v-for="(sd, sidx) in (cand.stagePreviews[stKey]!.diagnostics ?? []).slice(0, 4)" :key="sidx">
                    [{{ sd.severity }}] <code>{{ sd.fieldPath }}</code> — {{ sd.code }}: {{ sd.message }}
                  </li>
                </ul>
              </template>
            </div>
          </div>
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
import { computed, onBeforeUnmount, onMounted, ref, watch } from 'vue';
import {
  analyzeWebsite,
  ApiClientError,
  applyCandidate,
  deleteAiProvider,
  deleteProviderCredential,
  discardCandidate,
  generateAiCandidate,
  getCredentialStoreStatus,
  listAiBindings,
  listAiProviderKinds,
  listAiProviders,
  previewGeneratePayload,
  rotateProviderCredential,
  setCredentialStoreMode,
  startAiGenerateJob,
  upsertAiBinding,
  upsertAiProvider,
  validateAiProvider,
  type AiTaskName,
  type CredentialStoreStatus,
  type PreviewGeneratePayloadResponse,
  type ProviderKind,
  type ProviderKindInfo,
  type ProviderSummaryResponse,
  type RuleCandidateResponse,
  type TaskBindingResponse,
} from '../../api/client';

const props = defineProps<{
  projectId: string;
  websiteId: string;
  expectedRevision: number;
  candidates: RuleCandidateResponse[];
  fullView: boolean;
  onReload: () => Promise<void>;
}>();

const emit = defineEmits<{
  (e: 'job-started', jobId: string): void;
  (e: 'ai-config-changed'): void;
}>();

const busy = ref(false);
const heuristicStage = ref<'all' | 'search' | 'detail' | 'toc' | 'content'>('all');
const panelError = ref('');
const panelNotice = ref('');
const candidateStaleError = ref('');
const previewInvalidatedMsg = ref('');
const providerMsg = ref('');
const credentialStoreStatus = ref<CredentialStoreStatus | null>(null);
const providerKinds = ref<ProviderKindInfo[]>([]);
const providers = ref<ProviderSummaryResponse[]>([]);
const bindings = ref<TaskBindingResponse[]>([]);
const rotateKeys = ref<Record<string, string>>({});
const discoveredModelsByProvider = ref<Record<string, string[]>>({});
const taskKeys: AiTaskName[] = ['rule_candidate', 'rule_review', 'rule_repair'];
const bindingForms = ref<Record<AiTaskName, { providerId: string; model: string }>>({
  rule_candidate: { providerId: '', model: 'mock-novel-v1' },
  rule_review: { providerId: '', model: 'mock-review-v1' },
  rule_repair: { providerId: '', model: 'mock-repair-v1' },
});
const aiStage = ref<'search' | 'detail' | 'toc' | 'content'>('search');
const snippetLimit = ref(6000);
const failureContext = ref('');
const payloadPreview = ref<PreviewGeneratePayloadResponse | null>(null);

let unmounted = false;
onBeforeUnmount(() => {
  unmounted = true;
});

const providerForm = ref<{
  providerId: string;
  name: string;
  kind: ProviderKind;
  endpoint: string;
  defaultModel: string;
  apiKey: string;
  timeoutSeconds: number;
}>({
  providerId: 'openai-manual',
  name: 'OpenAI Compatible Provider',
  kind: 'openai_compatible',
  endpoint: '',
  defaultModel: 'mock-novel-v1',
  apiKey: '',
  timeoutSeconds: 10,
});

const selectedKindInfo = computed(() =>
  providerKinds.value.find((k) => k.kind === providerForm.value.kind) ?? null,
);

const allDiscoveredModels = computed(() => {
  const seen = new Set<string>();
  for (const models of Object.values(discoveredModelsByProvider.value)) {
    for (const m of models) {
      if (m) seen.add(m);
    }
  }
  return Array.from(seen);
});

function credentialStatusLabel(status: ProviderSummaryResponse['credentialStatus']): string {
  if (status === 'configured') return '已配置（configured）';
  if (status === 'store_unavailable') return '凭据后端不可用（store_unavailable）';
  return '缺失或已删除（missing）';
}

function onProviderKindChange() {
  if (providerForm.value.kind === 'anthropic' && providerForm.value.name === 'OpenAI Compatible Provider') {
    providerForm.value.name = 'Anthropic Messages Provider';
  } else if (providerForm.value.kind === 'gemini' && providerForm.value.name === 'OpenAI Compatible Provider') {
    providerForm.value.name = 'Google Gemini Provider';
  } else if (
    providerForm.value.kind === 'openai_compatible' &&
    (providerForm.value.name === 'Anthropic Messages Provider' || providerForm.value.name === 'Google Gemini Provider')
  ) {
    providerForm.value.name = 'OpenAI Compatible Provider';
  }
}

function invalidatePreview(reason: string) {
  if (payloadPreview.value !== null) {
    payloadPreview.value = null;
    previewInvalidatedMsg.value = reason;
  }
}

watch([aiStage, failureContext, snippetLimit], () => {
  invalidatePreview('阶段、样本片段或上下文已变更，请重新预览后再发送。');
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

function formatFirstHit(hit: unknown): string {
  if (hit === null || hit === undefined) return '（无命中）';
  if (typeof hit !== 'object') return String(hit);
  return JSON.stringify(hit);
}

async function refreshProviders() {
  try {
    const [credSt, kinds, res, bList] = await Promise.all([
      getCredentialStoreStatus(),
      listAiProviderKinds(),
      listAiProviders(),
      listAiBindings(),
    ]);
    if (unmounted) return;
    credentialStoreStatus.value = credSt;
    providerKinds.value = kinds;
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

async function switchCredentialMode(mode: 'windows_credential_manager' | 'session_memory') {
  busy.value = true;
  providerMsg.value = '';
  try {
    const st = await setCredentialStoreMode({ mode });
    if (unmounted) return;
    credentialStoreStatus.value = st;
    invalidatePreview('凭据存储模式已切换，请重新预览后再发送。');
    emit('ai-config-changed');
    providerMsg.value = `凭据存储模式已切换为 ${st.mode}。`;
    await refreshProviders();
  } catch (err) {
    if (unmounted) return;
    providerMsg.value = err instanceof ApiClientError ? `${err.code}: ${err.message}` : String(err);
  } finally {
    if (!unmounted) busy.value = false;
  }
}

async function rotateKey(providerId: string) {
  const newKey = (rotateKeys.value[providerId] || '').trim();
  if (!newKey) return;
  busy.value = true;
  providerMsg.value = '';
  try {
    const updated = await rotateProviderCredential(providerId, { apiKey: newKey });
    if (unmounted) return;
    rotateKeys.value[providerId] = '';
    invalidatePreview('Provider 凭据已更新，请重新预览后再发送。');
    emit('ai-config-changed');
    providerMsg.value = `已更新 Provider '${updated.providerId}' 的凭据（${updated.credentialMode} / ${updated.credentialStatus}）。`;
    await refreshProviders();
  } catch (err) {
    if (unmounted) return;
    providerMsg.value = err instanceof ApiClientError ? `${err.code}: ${err.message}` : String(err);
  } finally {
    if (!unmounted) busy.value = false;
  }
}

async function removeProviderCredential(providerId: string) {
  busy.value = true;
  providerMsg.value = '';
  try {
    const updated = await deleteProviderCredential(providerId);
    if (unmounted) return;
    invalidatePreview('Provider 凭据已删除，请重新录入后再预览并发送。');
    emit('ai-config-changed');
    providerMsg.value = `已从凭据存储删除 '${updated.providerId}' 的密钥，当前不可调用（${updated.credentialStatus}）。`;
    await refreshProviders();
  } catch (err) {
    if (unmounted) return;
    providerMsg.value = err instanceof ApiClientError ? `${err.code}: ${err.message}` : String(err);
  } finally {
    if (!unmounted) busy.value = false;
  }
}

async function removeProvider(providerId: string) {
  busy.value = true;
  providerMsg.value = '';
  try {
    await deleteAiProvider(providerId);
    if (unmounted) return;
    invalidatePreview('Provider 已删除，请重新配置或预览。');
    emit('ai-config-changed');
    providerMsg.value = `已删除 Provider '${providerId}' 及其绑定密钥。`;
    await refreshProviders();
  } catch (err) {
    if (unmounted) return;
    providerMsg.value = err instanceof ApiClientError ? `${err.code}: ${err.message}` : String(err);
  } finally {
    if (!unmounted) busy.value = false;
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
    const cand = await analyzeWebsite(props.websiteId, { stage: heuristicStage.value });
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
      kind: providerForm.value.kind,
      endpoint: providerForm.value.endpoint.trim(),
      defaultModel: providerForm.value.defaultModel.trim(),
      apiKey: providerForm.value.apiKey || undefined,
      timeoutSeconds: providerForm.value.timeoutSeconds,
      enabled: true,
    });
    if (unmounted) return;
    providerForm.value.apiKey = '';
    await upsertAiBinding('rule_candidate', {
      providerId: saved.providerId,
      model: saved.defaultModel,
    });
    if (unmounted) return;
    invalidatePreview('Provider 配置或绑定模型已更新，请重新预览后再发送。');
    emit('ai-config-changed');
    providerMsg.value = `已保存 ${saved.kind} Provider '${saved.providerId}'（${saved.credentialMode}）并绑定至 rule_candidate (${saved.defaultModel})。`;
    await refreshProviders();
  } catch (err) {
    if (unmounted) return;
    providerMsg.value = err instanceof ApiClientError ? `${err.code}: ${err.message}` : String(err);
  } finally {
    if (!unmounted) busy.value = false;
  }
}

async function checkProvider(targetProviderId?: string) {
  const pid = (targetProviderId || providerForm.value.providerId).trim();
  if (!pid) return;
  busy.value = true;
  providerMsg.value = '';
  try {
    const res = await validateAiProvider(pid);
    if (unmounted) return;
    if (res.ok) {
      discoveredModelsByProvider.value[pid] = res.availableModels ?? [];
      providerMsg.value = `连接成功 (${res.providerKind || ''})，可用模型：${(res.availableModels ?? []).join(', ') || '（未返回列表，请手填模型名）'}`;
    } else {
      const hint = res.listModelsSupported === false ? '（该端点不支持列出模型，可保留手填模型名直接调用）' : '';
      providerMsg.value = `连接失败 [${res.errorCode}]: ${res.message}${hint}`;
    }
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
      maxSnippetChars: snippetLimit.value,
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
      maxSnippetChars: snippetLimit.value,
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
      maxSnippetChars: snippetLimit.value,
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

<style scoped>
.provider-heading { margin: 12px 0 8px; }
.provider-fields { display: grid; grid-template-columns: repeat(2, minmax(0, 1fr)); gap: 10px; }
.provider-fields label { display: flex; flex-direction: column; min-width: 0; gap: 4px; }
.provider-fields small, .provider-protocol { color: #516079; font-size: .84rem; overflow-wrap: anywhere; }
.provider-advanced { margin: 12px 0; padding: 10px 12px; background: #f6f8fc; border: 1px solid #dfe6f0; border-radius: 8px; }
.provider-advanced[open] > summary { margin-bottom: 8px; }
@media (max-width: 560px) {
  .provider-fields { grid-template-columns: minmax(0, 1fr); }
}
</style>
