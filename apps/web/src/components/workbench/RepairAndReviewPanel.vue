<template>
  <div class="card" data-testid="repair-review-panel">
    <h3>7. P3 模型审查与规则修复（失败诊断预览、独立候选复测、事务应用与用量审计）</h3>

    <div style="display: grid; grid-template-columns: repeat(auto-fit, minmax(180px, 1fr)); gap: 8px; align-items: end;">
      <label>
        任务类型：
        <select v-model="task" data-testid="repair-task-select" style="width: 100%">
          <option value="rule_review">rule_review (模型审查与故障定位)</option>
          <option value="rule_repair">rule_repair (结构化补丁修复与复测)</option>
        </select>
      </label>
      <label>
        失败触发来源：
        <select v-model="triggerKind" data-testid="repair-trigger-kind-select" style="width: 100%" @change="onManualTriggerKindChange">
          <option value="chain_test">失败的联测（四段 / 三段）</option>
          <option value="stage_debug">失败的单段调试</option>
        </select>
      </label>
      <label v-if="triggerKind === 'stage_debug'">
        失败单段：
        <select v-model="stage" data-testid="repair-stage-select" style="width: 100%" @change="onManualStageChange">
          <option value="search">search</option>
          <option value="detail">detail</option>
          <option value="toc">toc</option>
          <option value="content">content</option>
        </select>
      </label>
      <label v-if="task === 'rule_repair' && completedReviews.length > 0">
        引用审查结果（可选）：
        <select v-model="selectedReviewId" data-testid="repair-review-ref-select" style="width: 100%">
          <option value="">不引用</option>
          <option v-for="rev in completedReviews" :key="rev.repairId" :value="rev.repairId">
            {{ rev.repairId.slice(0, 8) }} · {{ rev.model }} ({{ (rev.affectedStages ?? []).join(',') }})
          </option>
        </select>
      </label>
    </div>

    <div class="card" style="margin-top: 8px; padding: 6px 10px; background: #f8fafc;" data-testid="repair-target-context-banner">
      <template v-if="triggerKind === 'chain_test'">
        当前锁定失败联测上下文：
        <code v-if="selectedTestRunId">{{ selectedTestRunId }}</code>
        <code v-else-if="latestTestRun">{{ latestTestRun.runId }} (最新)</code>
        <span v-else>（尚未选择，将自动读取最新失败联测）</span>
        · 沿用原联测搜索词、完整断言与绑定快照（如需更改断言，请先在上方重新运行联测）
      </template>
      <template v-else>
        当前锁定单段调试上下文：
        <strong v-if="selectedBaseVersionId">正式版本 v{{ selectedBaseVersionNumber ?? '?' }}</strong>
        <strong v-else>当前草稿 (draft)</strong> ·
        阶段 <code>{{ stage }}</code> ·
        <span v-if="selectedDebugSnapshotId || selectedSnapshotId">
          快照 <code>{{ selectedDebugSnapshotId || selectedSnapshotId }}</code>
        </span>
        <span v-else>当前绑定快照</span>
      </template>
      <button
        v-if="selectedTestRunId || selectedBaseVersionId || selectedSnapshotId"
        type="button"
        :disabled="busy"
        style="margin-left: 8px;"
        data-testid="repair-reset-context-btn"
        @click="resetTargetContext"
      >
        重置为当前草稿 / 最新联测
      </button>
    </div>

    <div style="display: flex; gap: 12px; flex-wrap: wrap; align-items: center; margin-top: 8px;">
      <span>目标适配器能力校验：</span>
      <label>
        <input type="checkbox" v-model="checkLegado" data-testid="repair-adapter-legado-3" />
        legado-3 (3.26101819)
      </label>
      <label>
        <input type="checkbox" v-model="checkCodeNovel" data-testid="repair-adapter-code-novel-reader" />
        code-novel-reader (0.7.4)
      </label>
      <label style="flex: 1; min-width: 220px;">
        补充说明（可选）：
        <input v-model="userNote" type="text" style="width: 100%" data-testid="repair-user-note-input" placeholder="例如：目录 DOM 结构已改版" />
      </label>
      <button type="button" :disabled="busy" data-testid="preview-repair-payload-btn" @click="loadRepairPreview">
        1. 预览待发送失败上下文
      </button>
    </div>

    <p v-if="previewStaleNotice" style="color: #b45309; margin-top: 6px;" data-testid="repair-preview-stale-notice">
      {{ previewStaleNotice }}
    </p>

    <div v-if="payloadPreview" class="card" style="margin-top: 8px;" data-testid="repair-payload-preview-box">
      <div>
        配置状态：<strong>{{ payloadPreview.configured ? '已就绪' : '未配置该任务绑定、缺少凭据或 Provider 未启用' }}</strong>
        <span v-if="payloadPreview.configIssueCode" style="color: #b91c1c;" data-testid="repair-preview-config-issue">
          [{{ payloadPreview.configIssueCode }}]
        </span> ·
        任务：<code>{{ payloadPreview.task }}</code> ·
        Provider：<code>{{ payloadPreview.providerId || '无' }}</code>
        <span v-if="payloadPreview.providerKind">(<code data-testid="repair-payload-provider-kind">{{ payloadPreview.providerKind }}</code>)</span> ·
        端点：<code data-testid="repair-payload-endpoint">{{ payloadPreview.providerEndpoint || '无' }}</code> ·
        目标模型：<code data-testid="repair-payload-model">{{ payloadPreview.model || '无' }}</code>
      </div>
      <div>
        基准 revision：<code>{{ payloadPreview.projectRevision }}</code> ·
        联测模式：<code data-testid="repair-preview-chain-mode">{{ payloadPreview.chainMode === 'book_url' ? 'book_url (三段·搜索未验证)' : 'full_chain (四段)' }}</code>
        <template v-if="payloadPreview.entryBookUrl">
          · 入口书籍：<code>{{ payloadPreview.entryBookUrl }}</code>
        </template> ·
        基准目标：<code data-testid="repair-payload-base-target">{{ payloadPreview.baseVersionNumber ? `正式版本 v${payloadPreview.baseVersionNumber}` : payloadPreview.baseVersionId ? payloadPreview.baseVersionId.slice(0, 8) : '当前草稿 (draft)' }}</code> ·
        受影响阶段：<code>{{ (payloadPreview.affectedStages ?? []).join(', ') }}</code> ·
        估算 Prompt Tokens：<code>{{ payloadPreview.estimatedPromptTokens }}</code> ·
        预览摘要：<code>{{ payloadPreview.previewDigest.slice(0, 12) }}...</code>
      </div>

      <div style="margin-top: 4px;" data-testid="repair-preview-assertions">
        <template v-if="payloadPreview.chainMode === 'book_url'">
          搜索状态：<code>UNVERIFIED</code>（按详情 → 目录 → 正文三段范围审查与复测） ·
        </template>
        <template v-else>
          实际采用检索词：<code>{{ payloadPreview.keyword }}</code> ·
        </template>
        实际采用断言：
        <code v-if="payloadPreview.assertions">{{ JSON.stringify(payloadPreview.assertions) }}</code>
        <span v-else>默认结构与非空字段断言（无额外内容断言）</span>
      </div>

      <div
        v-if="payloadPreview.task === 'rule_repair' && payloadPreview.canApply === false && payloadPreview.applyRestrictionReason"
        class="card"
        style="margin-top: 6px; border-color: #d97706; background: #fffbeb; color: #92400e;"
        data-testid="repair-apply-restriction-notice"
      >
        <strong>应用限制提示 ({{ payloadPreview.applyRestrictionCode }})：</strong>
        <span>{{ payloadPreview.applyRestrictionReason }}</span>
      </div>

      <div
        v-if="payloadPreview.task === 'rule_repair' && (payloadPreview.sourceReviewId || (payloadPreview.reviewFindings ?? []).length > 0)"
        style="margin-top: 6px;"
        data-testid="repair-preview-review-findings"
      >
        <strong>将发送给修复模型的审查结论（引用 {{ payloadPreview.sourceReviewId?.slice(0, 8) }}）：</strong>
        <div v-if="payloadPreview.reviewSummary">摘要：{{ payloadPreview.reviewSummary }}</div>
        <ul v-if="(payloadPreview.reviewFindings ?? []).length > 0">
          <li v-for="(rf, ridx) in (payloadPreview.reviewFindings ?? [])" :key="ridx">
            [{{ rf.severity }}/{{ rf.stage }}] <code>{{ rf.fieldPath }}</code>：{{ rf.issue }}
            <span v-if="rf.suggestedAction">（建议：{{ rf.suggestedAction }}）</span>
          </li>
        </ul>
      </div>

      <div style="margin-top: 6px;">
        <strong>待发送失败诊断 ({{ (payloadPreview.failureDiagnostics ?? []).length }} 项)：</strong>
        <ul data-testid="repair-preview-diagnostics">
          <li v-for="(d, idx) in (payloadPreview.failureDiagnostics ?? [])" :key="idx">
            [{{ d.severity }}/{{ d.category }}] <code>{{ d.fieldPath }}</code> — {{ d.code }}: {{ d.message }}
          </li>
        </ul>
      </div>

      <div style="margin-top: 6px;">
        <strong>待发送规则字段：</strong>
        <pre data-testid="repair-preview-rule-fields" style="max-height: 120px; overflow: auto;">{{ JSON.stringify(payloadPreview.ruleFields, null, 2) }}</pre>
      </div>

      <div style="margin-top: 6px;" data-testid="repair-preview-snippets">
        <strong>待发送样本片段：</strong>
        <div v-for="sn in (payloadPreview.sampleSnippets ?? [])" :key="sn.stage" class="card" style="margin-top: 4px; margin-bottom: 4px;">
          <div>
            阶段：<code>{{ sn.stage }}</code> · 快照 ID：<code>{{ sn.snapshotId }}</code> ·
            SHA-256：<code>{{ sn.snapshotSha256.slice(0, 12) }}...</code> ·
            长度：{{ sn.snippetChars }} 字符 ({{ sn.snippetBytes }} B)
          </div>
          <pre style="max-height: 120px; overflow: auto;">{{ sn.htmlSnippet }}</pre>
        </div>
      </div>

      <details style="margin-top: 6px;">
        <summary style="cursor: pointer; font-weight: 600;">查看与实际发送完全一致的结构化载荷 (requestPayload)</summary>
        <pre data-testid="repair-preview-request-payload" style="max-height: 180px; overflow: auto;">{{ JSON.stringify(payloadPreview.requestPayload, null, 2) }}</pre>
      </details>

      <div style="display: flex; gap: 8px; margin-top: 8px; flex-wrap: wrap;">
        <button
          type="button"
          :disabled="busy || !payloadPreview.configured || !payloadPreview.previewToken"
          data-testid="confirm-send-repair-job-btn"
          @click="confirmSubmitRepairJob"
        >
          2. 确认按此预览提交异步 {{ payloadPreview.task === 'rule_review' ? '审查' : '修复' }} 任务
        </button>
      </div>
    </div>

    <p v-if="panelError" style="color: #b91c1c;" data-testid="repair-panel-error">{{ panelError }}</p>
    <p v-if="panelNotice" style="color: #047857;" data-testid="repair-panel-notice">{{ panelNotice }}</p>

    <div v-if="repairs.length > 0" style="margin-top: 10px;" data-testid="repairs-list">
      <div
        v-for="rep in repairs"
        :key="rep.repairId"
        class="card"
        :data-testid="`repair-card-${rep.repairId}`"
      >
        <div style="display: flex; justify-content: space-between; gap: 8px; flex-wrap: wrap;">
          <div>
            <strong>{{ rep.task === 'rule_review' ? '模型审查' : '规则修复候选' }}</strong>
            (<code>{{ rep.model || '未记录' }}</code>) ·
            阶段：<code>{{ (rep.affectedStages ?? []).join(', ') }}</code> ·
            基准 <code>{{ rep.baseVersionNumber ? `正式版本 v${rep.baseVersionNumber} (rev ${rep.baseRevision})` : `rev ${rep.baseRevision}` }}</code> ·
            状态：<strong :data-testid="`repair-status-${rep.repairId}`">{{ rep.status }}</strong>
            <span
              v-if="rep.task === 'rule_repair' && rep.status === 'REVIEW_REQUIRED' && rep.baseRevision !== expectedRevision"
              style="color: #b91c1c; margin-left: 6px;"
              :data-testid="`repair-stale-badge-${rep.repairId}`"
            >
              [基准已过期：当前 rev {{ expectedRevision }}，禁止应用]
            </span>
          </div>
          <div
            v-if="rep.task === 'rule_repair' && (rep.status === 'REVIEW_REQUIRED' || rep.status === 'RETEST_FAILED')"
            style="display: flex; gap: 8px;"
          >
            <button
              v-if="rep.status === 'REVIEW_REQUIRED'"
              type="button"
              :disabled="busy || rep.canApply === false"
              :data-testid="`apply-repair-btn-${rep.repairId}`"
              @click="handleApplyRepair(rep.repairId)"
            >
              确认应用并保存新版本
            </button>
            <button
              type="button"
              :disabled="busy"
              :data-testid="`discard-repair-btn-${rep.repairId}`"
              @click="handleDiscardRepair(rep.repairId)"
            >
              拒绝候选
            </button>
          </div>
        </div>

        <div
          v-if="rep.task === 'rule_repair' && rep.status === 'REVIEW_REQUIRED' && rep.canApply === false && rep.applyRestrictionReason"
          style="margin-top: 4px; color: #92400e; background: #fffbeb; padding: 4px 8px; border: 1px solid #f59e0b;"
          :data-testid="`repair-card-apply-restriction-${rep.repairId}`"
        >
          <span data-testid="repair-card-apply-restriction">{{ rep.applyRestrictionCode }}：{{ rep.applyRestrictionReason }}</span>
        </div>

        <div style="margin-top: 4px; font-size: 0.9em;" :data-testid="`repair-snapshots-${rep.repairId}`">
          绑定快照 ID：
          <span v-for="(snap, st) in (rep.boundSampleRefs ?? {})" :key="st" style="margin-right: 8px;">
            <code>{{ st }}={{ snap.snapshotId }}</code>
          </span>
        </div>

        <div v-if="rep.errorCode" style="color: #b91c1c; margin-top: 4px;">
          错误：<code>{{ rep.errorCode }}</code> — {{ rep.errorMessage }}
        </div>

        <div v-if="rep.task === 'rule_review'" style="margin-top: 6px;" :data-testid="`repair-review-findings-${rep.repairId}`">
          <div><strong>审查摘要：</strong><span>{{ rep.reviewSummary }}</span></div>
          <div v-if="(rep.suspectedFields ?? []).length > 0">
            疑似字段：<code>{{ (rep.suspectedFields ?? []).join(', ') }}</code>
          </div>
          <ul v-if="(rep.reviewFindings ?? []).length > 0">
            <li v-for="(f, idx) in (rep.reviewFindings ?? [])" :key="idx">
              [{{ f.severity }}/{{ f.stage }}] <code>{{ f.fieldPath }}</code>：{{ f.issue }}
              <span v-if="f.suggestedAction">（建议：{{ f.suggestedAction }}）</span>
            </li>
          </ul>
        </div>

        <p v-if="rep.rationale" style="margin: 6px 0;" :data-testid="`repair-rationale-${rep.repairId}`">
          理由（纯文本）：{{ rep.rationale }}
        </p>

        <div v-if="(rep.uncertainties ?? []).length > 0" :data-testid="`repair-uncertainties-${rep.repairId}`">
          不确定项：
          <ul>
            <li v-for="(u, idx) in (rep.uncertainties ?? [])" :key="idx">{{ u }}</li>
          </ul>
        </div>

        <div v-if="(rep.diff ?? []).length > 0" :data-testid="`repair-diff-${rep.repairId}`">
          <strong>修改前后规则差异 ({{ (rep.diff ?? []).length }} 项)：</strong>
          <ul>
            <li v-for="(d, idx) in (rep.diff ?? [])" :key="idx">
              [{{ d.changeType }}] <code>{{ d.fieldPath }}</code>:
              <code>{{ JSON.stringify(d.before) }}</code> → <code>{{ JSON.stringify(d.after) }}</code>
            </li>
          </ul>
        </div>

        <div v-if="rep.task === 'rule_repair'" style="margin-top: 6px;" :data-testid="`repair-validation-${rep.repairId}`">
          校验结果：
          补丁白名单={{ rep.patchValid ? '通过' : '失败' }} ·
          SourceSpec={{ rep.schemaValid ? '通过' : '失败' }} ·
          目标适配器={{ rep.adapterValid ? '通过' : '失败' }} ·
          绑定快照复测={{ rep.retestOk ? '通过' : '失败' }}
          <ul v-if="(rep.validationDiagnostics ?? []).length > 0">
            <li v-for="(vd, idx) in (rep.validationDiagnostics ?? [])" :key="idx">
              [{{ vd.severity }}/{{ vd.category }}] <code>{{ vd.fieldPath }}</code> — {{ vd.code }}: {{ vd.message }}
            </li>
          </ul>
          <ul v-if="(rep.adapterChecks ?? []).length > 0">
            <li v-for="ac in (rep.adapterChecks ?? [])" :key="ac.adapterId">
              适配器 <code>{{ ac.adapterId }}</code> ({{ ac.targetVersion }})：{{ ac.ok ? '兼容' : '不兼容' }}
              <span v-for="(ad, aidx) in (ac.diagnostics ?? []).filter((x) => x.severity === 'error')" :key="aidx">
                [{{ ad.code }} @ {{ ad.fieldPath }}: {{ ad.message }}]
              </span>
            </li>
          </ul>
        </div>

        <div v-if="rep.retestReport" class="card" style="margin-top: 6px; margin-bottom: 0;" :data-testid="`repair-retest-${rep.repairId}`">
          <strong>复测结果（同组绑定快照）：</strong>
          <div v-for="sr in (rep.retestReport.affectedStages ?? [])" :key="sr.stage">
            受影响阶段 <code>{{ sr.stage }}</code> (快照 <code>{{ sr.snapshotId }}</code>)：
            <strong>{{ sr.ok ? '通过' : '失败' }}</strong> · 命中 {{ sr.matchCount }} 项
          </div>
          <div v-if="rep.retestReport.chainRegression">
            <template v-if="rep.retestReport.chainRegression.chainMode === 'book_url'">
              三段回归（书籍链接）：<strong>{{ rep.retestReport.chainRegression.ok ? '三段通过（搜索未验证）' : '失败' }}</strong> ·
              入口书籍：<code>{{ rep.retestReport.chainRegression.entryBookUrl || rep.entryBookUrl || '未知' }}</code> ·
              搜索状态：<code>UNVERIFIED</code> ·
            </template>
            <template v-else>
              四段回归：<strong>{{ rep.retestReport.chainRegression.ok ? '四段通过' : '失败' }}</strong> ·
              搜索词：<code>{{ rep.retestReport.chainRegression.keyword }}</code> ·
            </template>
            耗时 {{ rep.retestReport.chainRegression.durationMs }} ms
            <div style="font-size: 0.9em;" data-testid="repair-retest-assertions">
              复测断言：
              <code v-if="rep.retestReport.chainRegression.assertions">{{ JSON.stringify(rep.retestReport.chainRegression.assertions) }}</code>
              <span v-else>默认结构与非空字段断言</span>
            </div>
          </div>
        </div>
      </div>
    </div>

    <div class="card" style="margin-top: 10px;" data-testid="model-calls-box">
      <div style="display: flex; justify-content: space-between; align-items: center; flex-wrap: wrap; gap: 8px;">
        <strong>模型调用状态与用量审计（已脱敏，不含密钥）</strong>
        <button type="button" :disabled="busy" data-testid="refresh-model-calls-btn" @click="refreshModelCalls">
          刷新用量记录
        </button>
      </div>
      <div v-if="callHistory" style="margin-top: 6px;">
        总调用：<code>{{ callHistory.summary.totalCalls }}</code> ·
        成功：<code>{{ callHistory.summary.succeededCalls }}</code> ·
        失败：<code>{{ callHistory.summary.failedCalls }}</code> ·
        取消：<code>{{ callHistory.summary.cancelledCalls }}</code> ·
        Tokens：<code>{{ callHistory.summary.totalTokens }}</code>
        (prompt={{ callHistory.summary.promptTokens }}, completion={{ callHistory.summary.completionTokens }})
      </div>
      <table v-if="callHistory && (callHistory.calls ?? []).length > 0" style="width: 100%; border-collapse: collapse; margin-top: 6px; font-size: 0.88em;" data-testid="model-calls-table">
        <thead>
          <tr style="text-align: left; border-bottom: 1px solid #cbd5e1;">
            <th>任务</th>
            <th>Provider / 模型</th>
            <th>阶段</th>
            <th>状态</th>
            <th>Tokens</th>
            <th>耗时</th>
            <th>诊断</th>
          </tr>
        </thead>
        <tbody>
          <tr v-for="c in (callHistory.calls ?? [])" :key="c.callId" style="border-bottom: 1px solid #e2e8f0;">
            <td><code>{{ c.task }}</code></td>
            <td><code>{{ c.providerId }} / {{ c.model }}</code></td>
            <td><code>{{ c.stage }}</code></td>
            <td><strong>{{ c.status }}</strong></td>
            <td>{{ c.totalTokens }}</td>
            <td>{{ c.latencyMs }} ms</td>
            <td>{{ c.errorCode ? `${c.errorCode}: ${c.errorMessage || ''}` : '-' }}</td>
          </tr>
        </tbody>
      </table>
    </div>
  </div>
</template>

<script setup lang="ts">
import { computed, onBeforeUnmount, onMounted, ref, watch } from 'vue';
import {
  ApiClientError,
  applyRepair,
  discardRepair,
  listModelCalls,
  previewRepairPayload,
  startRepairJob,
  type AdapterCapabilities,
  type ModelCallHistoryResponse,
  type ModelUsageSummaryDto,
  type PreviewRepairPayloadResponse,
  type RepairRunResponse,
  type RuleVersionSummary,
  type TargetAdapterRef,
  type TestRunResponse,
} from '../../api/client';

export interface RepairTriggerInput {
  seq: number;
  task: 'rule_review' | 'rule_repair';
  triggerKind: 'chain_test' | 'stage_debug';
  testRunId?: string;
  stage?: 'search' | 'detail' | 'toc' | 'content';
  baseVersionId?: string;
  baseVersionNumber?: number;
  snapshotId?: string;
  debugSnapshotId?: string;
  reviewRunId?: string;
}

const props = defineProps<{
  projectId: string;
  sourceId: string;
  expectedRevision: number;
  currentVersionId: string | null;
  versions: RuleVersionSummary[];
  latestTestRun: TestRunResponse | null;
  repairs: RepairRunResponse[];
  adapters?: AdapterCapabilities[];
  modelUsage?: ModelUsageSummaryDto | null;
  repairTrigger?: RepairTriggerInput | null;
  aiConfigVersion?: number;
  onReload: () => Promise<void>;
}>();

const emit = defineEmits<{
  (e: 'job-started', jobId: string): void;
}>();

const task = ref<'rule_review' | 'rule_repair'>('rule_review');
const triggerKind = ref<'chain_test' | 'stage_debug'>('chain_test');
const stage = ref<'search' | 'detail' | 'toc' | 'content'>('toc');
const selectedTestRunId = ref<string | undefined>(undefined);
const selectedBaseVersionId = ref<string | undefined>(undefined);
const selectedBaseVersionNumber = ref<number | undefined>(undefined);
const selectedSnapshotId = ref<string | undefined>(undefined);
const selectedDebugSnapshotId = ref<string | undefined>(undefined);
const selectedReviewId = ref('');
const checkLegado = ref(true);
const checkCodeNovel = ref(false);
const userNote = ref('');
const busy = ref(false);
const panelError = ref('');
const panelNotice = ref('');
const previewStaleNotice = ref('');
const payloadPreview = ref<PreviewRepairPayloadResponse | null>(null);
const callHistory = ref<ModelCallHistoryResponse | null>(null);

let unmounted = false;
onBeforeUnmount(() => {
  unmounted = true;
});

const completedReviews = computed(() =>
  (props.repairs ?? []).filter((r) => r.task === 'rule_review' && r.status === 'REVIEW_REQUIRED'),
);

function selectedAdapters(): TargetAdapterRef[] {
  const list: TargetAdapterRef[] = [];
  if (checkLegado.value) list.push({ adapterId: 'legado-3', targetVersion: '3.26101819' });
  if (checkCodeNovel.value) list.push({ adapterId: 'code-novel-reader', targetVersion: '0.7.4' });
  if (list.length === 0) list.push({ adapterId: 'legado-3', targetVersion: '3.26101819' });
  return list;
}

function invalidatePreview(reason: string) {
  if (payloadPreview.value !== null) {
    payloadPreview.value = null;
    previewStaleNotice.value = reason;
  }
}

function onManualTriggerKindChange() {
  selectedTestRunId.value = undefined;
  selectedBaseVersionId.value = undefined;
  selectedBaseVersionNumber.value = undefined;
  selectedSnapshotId.value = undefined;
  selectedDebugSnapshotId.value = undefined;
}

function onManualStageChange() {
  selectedBaseVersionId.value = undefined;
  selectedBaseVersionNumber.value = undefined;
  selectedSnapshotId.value = undefined;
  selectedDebugSnapshotId.value = undefined;
}

function resetTargetContext() {
  selectedTestRunId.value = undefined;
  selectedBaseVersionId.value = undefined;
  selectedBaseVersionNumber.value = undefined;
  selectedSnapshotId.value = undefined;
  selectedDebugSnapshotId.value = undefined;
  invalidatePreview('已重置目标上下文，请重新预览待发送内容。');
}

watch(
  [task, triggerKind, stage, selectedTestRunId, selectedBaseVersionId, selectedSnapshotId, selectedReviewId, checkLegado, checkCodeNovel, userNote],
  () => {
    invalidatePreview('修复参数、目标上下文、适配器或附注已变更，请重新预览待发送内容。');
  },
);

watch(
  () => props.aiConfigVersion,
  () => {
    invalidatePreview('Provider、目标端点或模型绑定已变更，请重新预览待发送内容。');
  },
);

watch(
  () => props.expectedRevision,
  () => {
    invalidatePreview('项目 revision 已变化，请重新预览待发送内容。');
    void refreshModelCalls();
  },
);

watch(
  () => props.repairs.length,
  () => {
    void refreshModelCalls();
  },
);

watch(
  () => props.repairTrigger?.seq,
  () => {
    const trig = props.repairTrigger;
    if (!trig) return;
    task.value = trig.task;
    triggerKind.value = trig.triggerKind;
    selectedTestRunId.value = trig.triggerKind === 'chain_test' ? trig.testRunId : undefined;
    if (trig.stage) stage.value = trig.stage;
    selectedBaseVersionId.value = trig.triggerKind === 'stage_debug' ? trig.baseVersionId : undefined;
    selectedBaseVersionNumber.value = trig.triggerKind === 'stage_debug' ? trig.baseVersionNumber : undefined;
    selectedSnapshotId.value = trig.triggerKind === 'stage_debug' && !trig.baseVersionId ? trig.snapshotId : undefined;
    selectedDebugSnapshotId.value = trig.triggerKind === 'stage_debug' ? trig.debugSnapshotId : undefined;
    if (trig.reviewRunId) selectedReviewId.value = trig.reviewRunId;
    payloadPreview.value = null;
    previewStaleNotice.value = '';
    panelError.value = '';
    panelNotice.value = '';
  },
);

async function refreshModelCalls() {
  const reqProjectId = props.projectId;
  try {
    const res = await listModelCalls(reqProjectId);
    if (unmounted || props.projectId !== reqProjectId) return;
    callHistory.value = res;
  } catch {
    // ignore before session ready
  }
}

onMounted(refreshModelCalls);

async function loadRepairPreview() {
  const reqProjectId = props.projectId;
  busy.value = true;
  panelError.value = '';
  panelNotice.value = '';
  previewStaleNotice.value = '';
  try {
    const res = await previewRepairPayload({
      projectId: reqProjectId,
      task: task.value,
      triggerKind: triggerKind.value,
      testRunId: triggerKind.value === 'chain_test' ? (selectedTestRunId.value ?? props.latestTestRun?.runId) : undefined,
      stage: triggerKind.value === 'stage_debug' ? stage.value : undefined,
      baseVersionId: triggerKind.value === 'stage_debug' ? selectedBaseVersionId.value : undefined,
      snapshotId:
        triggerKind.value === 'stage_debug' && !selectedBaseVersionId.value
          ? selectedSnapshotId.value
          : undefined,
      reviewRunId: task.value === 'rule_repair' && selectedReviewId.value ? selectedReviewId.value : undefined,
      targetAdapters: selectedAdapters(),
      maxSnippetChars: 4000,
      userNote: userNote.value.trim() || undefined,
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

async function confirmSubmitRepairJob() {
  const reqProjectId = props.projectId;
  const preview = payloadPreview.value;
  if (!preview?.previewToken) {
    panelError.value = 'AI_PREVIEW_REQUIRED: 请先预览待发送内容。';
    return;
  }
  busy.value = true;
  panelError.value = '';
  panelNotice.value = '';
  try {
    const tokenPart = preview.previewToken.slice(0, 24);
    const job = await startRepairJob({
      projectId: reqProjectId,
      task: preview.task,
      triggerKind: preview.triggerKind,
      testRunId: preview.sourceTestRunId ?? undefined,
      stage: preview.triggerKind === 'stage_debug' ? stage.value : undefined,
      baseVersionId: preview.baseVersionId ?? undefined,
      snapshotId:
        preview.triggerKind === 'stage_debug' && !preview.baseVersionId
          ? selectedSnapshotId.value
          : undefined,
      reviewRunId: preview.sourceReviewId ?? undefined,
      targetAdapters: preview.targetAdapters ?? selectedAdapters(),
      maxSnippetChars: 4000,
      userNote: preview.userNote ?? undefined,
      userConfirmedSend: true,
      previewToken: preview.previewToken,
      idempotencyKey: `repair-${reqProjectId}-${tokenPart}`,
    });
    if (unmounted || props.projectId !== reqProjectId) return;
    panelNotice.value = `已提交异步${preview.task === 'rule_review' ? '审查' : '修复'}任务 ${job.jobId} (${job.status})。`;
    emit('job-started', job.jobId);
  } catch (err) {
    if (unmounted || props.projectId !== reqProjectId) return;
    if (err instanceof ApiClientError && (err.code === 'AI_PREVIEW_STALE' || err.code === 'AI_PREVIEW_ALREADY_CONSUMED')) {
      payloadPreview.value = null;
      previewStaleNotice.value = `${err.code}: ${err.message}`;
    } else {
      panelError.value = err instanceof ApiClientError ? `${err.code}: ${err.message}` : String(err);
    }
  } finally {
    if (!unmounted) busy.value = false;
  }
}

async function handleApplyRepair(repairId: string) {
  const reqProjectId = props.projectId;
  busy.value = true;
  panelError.value = '';
  panelNotice.value = '';
  try {
    const res = await applyRepair(repairId, {
      expectedRevision: props.expectedRevision,
    });
    if (unmounted || props.projectId !== reqProjectId) return;
    await props.onReload();
    if (unmounted || props.projectId !== reqProjectId) return;
    panelNotice.value = `已确认应用修复并生成不可变版本 v${res.appliedVersion.version}。`;
  } catch (err) {
    if (unmounted || props.projectId !== reqProjectId) return;
    panelError.value = err instanceof ApiClientError ? `${err.code}: ${err.message}` : String(err);
  } finally {
    if (!unmounted) busy.value = false;
  }
}

async function handleDiscardRepair(repairId: string) {
  const reqProjectId = props.projectId;
  busy.value = true;
  panelError.value = '';
  panelNotice.value = '';
  try {
    await discardRepair(repairId);
    if (unmounted || props.projectId !== reqProjectId) return;
    await props.onReload();
    if (unmounted || props.projectId !== reqProjectId) return;
    panelNotice.value = '已拒绝修复候选，原草稿与正式版本保持不变。';
  } catch (err) {
    if (unmounted || props.projectId !== reqProjectId) return;
    panelError.value = err instanceof ApiClientError ? `${err.code}: ${err.message}` : String(err);
  } finally {
    if (!unmounted) busy.value = false;
  }
}
</script>
