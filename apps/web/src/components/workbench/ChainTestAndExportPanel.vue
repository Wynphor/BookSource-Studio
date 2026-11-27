<template>
  <div class="card" data-testid="chain-test-export-panel">
    <h3>4. 四段联测、不可变正式版本与 Legado 导出</h3>

    <div style="display: grid; grid-template-columns: repeat(auto-fit, minmax(180px, 1fr)); gap: 8px;">
      <label>
        联测目标对象：
        <select v-model="selectedChainRuleSetId" style="width: 100%" data-testid="chain-target-select">
          <option value="">当前草稿 (draft)</option>
          <option v-for="v in versions" :key="v.versionId" :value="v.versionId">
            正式版本 v{{ v.version }} (绑定快照)
          </option>
        </select>
      </label>
      <label>
        搜索关键词：
        <input v-model="keyword" type="text" style="width: 100%" data-testid="chain-keyword-input" />
      </label>
      <label>
        断言书名（可选）：
        <input v-model="expectedTitle" type="text" style="width: 100%" data-testid="chain-expected-title-input" />
      </label>
      <label>
        断言正文片段（可选）：
        <input v-model="expectedSnippet" type="text" style="width: 100%" data-testid="chain-expected-snippet-input" />
      </label>
    </div>

    <div style="display: flex; gap: 8px; margin-top: 10px; flex-wrap: wrap; align-items: end;">
      <button type="button" :disabled="busy" data-testid="run-chain-test-btn" @click="runChain">
        运行四段联测
      </button>
      <button type="button" :disabled="busy" data-testid="save-version-btn" @click="saveImmutableVersion">
        保存为不可变正式版本
      </button>
      <label>
        目标导出格式：
        <select v-model="selectedAdapterKey" data-testid="export-adapter-select">
          <option v-for="opt in adapterOptions" :key="opt.key" :value="opt.key">
            {{ opt.label }}
          </option>
        </select>
      </label>
      <button type="button" :disabled="busy" data-testid="check-adapter-btn" @click="runAdapterCheck">
        检查格式兼容性
      </button>
      <button type="button" :disabled="busy" data-testid="export-legado-btn" @click="runExport">
        导出 {{ currentAdapterOption.label }}
      </button>
    </div>

    <div v-if="adapterCheckResult" class="card" style="margin-top: 10px;" data-testid="adapter-check-box">
      <div>
        兼容检查：<code>{{ adapterCheckResult.adapterId }}</code> ({{ adapterCheckResult.targetVersion }}) ·
        结果：<strong :style="{ color: adapterCheckResult.ok ? '#047857' : '#b91c1c' }">
          {{ adapterCheckResult.ok ? '通过（可导出）' : '存在阻断错误（禁止导出）' }}
        </strong>
      </div>
      <ul v-if="(adapterCheckResult.diagnostics ?? []).length > 0" data-testid="adapter-check-diagnostics">
        <li v-for="(d, idx) in (adapterCheckResult.diagnostics ?? [])" :key="idx">
          [{{ d.severity }}/{{ d.category }}] <code>{{ d.fieldPath }}</code> — {{ d.code }}: {{ d.message }}
        </li>
      </ul>
    </div>

    <p v-if="actionError" style="color: #b91c1c;" data-testid="chain-export-error">{{ actionError }}</p>
    <p v-if="actionNotice" style="color: #047857;" data-testid="chain-export-notice">{{ actionNotice }}</p>

    <div v-if="latestTestRun" class="card" style="margin-top: 10px;" data-testid="latest-test-run-box">
      <div>
        <strong>最新联测报告</strong> ·
        对象：<strong data-testid="latest-test-run-target">
          {{ latestTestRun.targetKind === 'version' ? `正式版本 v${latestTestRun.targetVersionNumber ?? '?'}` : '当前草稿 (draft)' }}
        </strong> ·
        结果：<strong data-testid="latest-test-run-ok">{{ latestTestRun.ok ? '四段通过' : '失败' }}</strong> ·
        状态：<strong data-testid="latest-test-run-stale">
          {{
            latestTestRun.targetKind === 'version'
              ? '不可变版本绑定快照测试'
              : latestTestRun.isStale
                ? `已过期 (${(latestTestRun.staleReasons ?? []).join(', ')})`
                : '与当前草稿同步'
          }}
        </strong> ·
        耗时：{{ latestTestRun.durationMs }} ms
        <span v-if="!latestTestRun.ok" style="margin-left: 8px; display: inline-flex; gap: 6px;">
          <button
            type="button"
            :disabled="busy"
            data-testid="trigger-review-from-chain-btn"
            @click="emit('trigger-repair', { task: 'rule_review', triggerKind: 'chain_test', testRunId: latestTestRun.runId })"
          >
            发起 AI 审查
          </button>
          <button
            type="button"
            :disabled="busy"
            data-testid="trigger-repair-from-chain-btn"
            @click="emit('trigger-repair', { task: 'rule_repair', triggerKind: 'chain_test', testRunId: latestTestRun.runId })"
          >
            发起 AI 修复
          </button>
        </span>
      </div>
      <div>
        检索地址：<code>{{ latestTestRun.renderedSearchUrl }}</code> ·
        搜索词：<code data-testid="latest-test-run-keyword">{{ latestTestRun.keyword }}</code>
      </div>
      <div style="font-size: 0.9em; margin-top: 2px;" data-testid="latest-test-run-assertions">
        采用断言：
        <span v-if="latestTestRun.assertions">
          {{ JSON.stringify(latestTestRun.assertions) }}
        </span>
        <span v-else>默认结构与非空字段断言（无额外内容断言）</span>
      </div>
      <div style="display: grid; grid-template-columns: repeat(auto-fit, minmax(200px, 1fr)); gap: 8px; margin-top: 8px;">
        <div
          v-for="stageKey in ['search', 'detail', 'toc', 'content']"
          :key="stageKey"
          class="card"
          style="margin-bottom: 0;"
          :data-testid="`chain-stage-result-${stageKey}`"
        >
          <template v-if="latestTestRun.stages?.[stageKey]">
            <div><strong>{{ stageKey }}</strong>: {{ latestTestRun.stages[stageKey]!.ok ? '通过' : '失败' }}</div>
            <div>匹配数：{{ latestTestRun.stages[stageKey]!.matchCount }}</div>
            <div>
              快照 ID：<code :data-testid="`chain-stage-snapshot-id-${stageKey}`">
                {{ latestTestRun.stages[stageKey]!.snapshotId ?? latestTestRun.stageSnapshotIds?.[stageKey] ?? '未知' }}
              </code>
            </div>
            <div v-if="latestTestRun.stages[stageKey]!.sampleSummary?.pageUrl" style="word-break: break-all;">
              URL：<code>{{ latestTestRun.stages[stageKey]!.sampleSummary.pageUrl }}</code>
            </div>
            <div v-if="latestTestRun.stages[stageKey]!.sampleSummary?.sha256">
              SHA-256：<code>{{ String(latestTestRun.stages[stageKey]!.sampleSummary.sha256).slice(0, 12) }}...</code>
            </div>
            <div v-if="latestTestRun.stages[stageKey]!.missingFields.length > 0">
              缺失：{{ latestTestRun.stages[stageKey]!.missingFields.join(', ') }}
            </div>
            <ul
              v-if="(latestTestRun.stages[stageKey]!.diagnostics ?? []).length > 0"
              :data-testid="`chain-stage-diagnostics-${stageKey}`"
            >
              <li v-for="(sd, sidx) in (latestTestRun.stages[stageKey]!.diagnostics ?? [])" :key="sidx">
                [{{ sd.severity }}/{{ sd.category }}] <code>{{ sd.fieldPath }}</code> — {{ sd.code }}: {{ sd.message }}
              </li>
            </ul>
          </template>
          <div v-else>{{ stageKey }}: 未执行</div>
        </div>
      </div>
      <ul v-if="(latestTestRun.diagnostics ?? []).length > 0" data-testid="chain-diagnostics-list">
        <li v-for="(d, idx) in (latestTestRun.diagnostics ?? [])" :key="idx">
          [{{ d.severity }}] <code>{{ d.fieldPath }}</code> — {{ d.code }}: {{ d.message }}
        </li>
      </ul>
      <div v-if="otherFailedRuns.length > 0" style="margin-top: 8px;" data-testid="historical-failed-test-runs">
        <strong>其他失败联测记录 ({{ otherFailedRuns.length }})：</strong>
        <ul style="margin-top: 4px;">
          <li v-for="fr in otherFailedRuns" :key="fr.runId" style="margin-bottom: 4px;">
            <code>{{ fr.runId.slice(0, 8) }}</code> ·
            {{ fr.targetKind === 'version' ? `正式版本 v${fr.targetVersionNumber ?? '?'}` : '草稿' }} ·
            关键词 <code>{{ fr.keyword }}</code> ·
            断言 <code>{{ fr.assertions ? JSON.stringify(fr.assertions) : '默认' }}</code>
            <button
              type="button"
              :disabled="busy"
              style="margin-left: 6px;"
              :data-testid="`trigger-review-from-run-${fr.runId}`"
              @click="emit('trigger-repair', { task: 'rule_review', triggerKind: 'chain_test', testRunId: fr.runId })"
            >
              审查此报告
            </button>
            <button
              type="button"
              :disabled="busy"
              style="margin-left: 4px;"
              :data-testid="`trigger-repair-from-run-${fr.runId}`"
              @click="emit('trigger-repair', { task: 'rule_repair', triggerKind: 'chain_test', testRunId: fr.runId })"
            >
              修复此报告
            </button>
          </li>
        </ul>
      </div>
    </div>

    <div class="card" style="margin-top: 10px;" data-testid="versions-history-box">
      <strong>不可变正式版本历史 ({{ versions.length }})</strong>
      <p v-if="versions.length === 0">尚未保存正式版本。</p>
      <ul v-else>
        <li v-for="v in versions" :key="v.versionId" :data-testid="`version-item-v${v.version}`" style="margin-bottom: 4px;">
          <label>
            <input type="radio" :name="`exportVersion-${projectId}`" :value="v.versionId" v-model="selectedVersionId" />
            <strong>v{{ v.version }}</strong> ({{ v.origin }}) · 不可变 ·
            快照数：{{ Object.keys(v.sampleRefs ?? {}).length }} ·
            {{ v.createdAt }}
          </label>
          <span v-if="v.restoredFromVersion" style="margin-left: 6px; color: #0369a1;">
            [回滚自 v{{ v.restoredFromVersion }}]
          </span>
          <span v-if="v.sourceRepairId" style="margin-left: 6px; color: #047857;">
            [修复来源 {{ v.sourceRepairId.slice(0, 8) }}]
          </span>
          <span v-if="v.changeSummary" style="margin-left: 6px; color: #475569;">
            — {{ v.changeSummary }}
          </span>
          <button
            type="button"
            :disabled="busy"
            style="margin-left: 8px;"
            :data-testid="`rollback-version-btn-v${v.version}`"
            @click="handleRollback(v.versionId, v.version)"
          >
            回滚到此版本
          </button>
        </li>
      </ul>
    </div>

    <div v-if="latestExport" class="card" style="margin-top: 10px;" data-testid="export-output-box">
      <div style="display: flex; justify-content: space-between; align-items: center; flex-wrap: wrap; gap: 8px;">
        <div>
          <strong>导出结果：</strong><code>{{ latestExport.filename }}</code> ·
          目标版本 <code>{{ latestExport.targetVersion }}</code> ·
          SHA-256 <code>{{ latestExport.sha256.slice(0, 12) }}...</code>
        </div>
        <a
          v-if="downloadHref"
          :href="downloadHref"
          :download="latestExport.filename"
          data-testid="download-legado-json-link"
        >
          下载 {{ latestExport.adapterId }} JSON 文件
        </a>
      </div>
      <ul v-if="(latestExport.warnings ?? []).length > 0">
        <li v-for="(w, idx) in (latestExport.warnings ?? [])" :key="idx">
          [warning] <code>{{ w.fieldPath }}</code>: {{ w.message }}
        </li>
      </ul>
      <pre data-testid="export-json-preview" style="max-height: 220px; overflow: auto;">{{ latestExport.content }}</pre>
    </div>
  </div>
</template>

<script setup lang="ts">
import { computed, onBeforeUnmount, ref, watch } from 'vue';
import {
  ApiClientError,
  checkAdapter,
  createRuleVersion,
  exportSource,
  rollbackRuleVersion,
  runChainTest,
  type AdapterCapabilities,
  type AdapterCheckResult,
  type ExportRecordResponse,
  type RuleVersionSummary,
  type TestRunResponse,
} from '../../api/client';

const props = defineProps<{
  projectId: string;
  sourceId: string;
  expectedRevision: number;
  currentVersionId: string | null;
  versions: RuleVersionSummary[];
  latestTestRun: TestRunResponse | null;
  testRuns?: TestRunResponse[];
  exports: ExportRecordResponse[];
  adapters?: AdapterCapabilities[];
  onReload: () => Promise<void>;
}>();

const otherFailedRuns = computed(() => {
  const latestId = props.latestTestRun?.runId;
  return (props.testRuns ?? []).filter((r) => !r.ok && r.runId !== latestId);
});

const emit = defineEmits<{
  (
    e: 'trigger-repair',
    payload: { task: 'rule_review' | 'rule_repair'; triggerKind: 'chain_test'; testRunId?: string },
  ): void;
}>();

const keyword = ref('星海');
const expectedTitle = ref('');
const expectedSnippet = ref('');
const selectedChainRuleSetId = ref<string>('');
const selectedVersionId = ref<string | null>(props.currentVersionId);
const selectedAdapterKey = ref<string>('legado-3::3.26101819');
const adapterCheckResult = ref<AdapterCheckResult | null>(null);
const busy = ref(false);
const actionError = ref('');
const actionNotice = ref('');
const lastExport = ref<ExportRecordResponse | null>(null);
const downloadHref = ref('');

const adapterOptions = computed(() => {
  const list = props.adapters ?? [];
  if (list.length === 0) {
    return [
      { key: 'legado-3::3.26101819', adapterId: 'legado-3', targetVersion: '3.26101819', label: 'Legado 3.26101819 JSON' },
      { key: 'code-novel-reader::0.7.4', adapterId: 'code-novel-reader', targetVersion: '0.7.4', label: 'VS Code Code Novel Reader 0.7.4 JSON' },
    ];
  }
  return list.flatMap((a) =>
    a.targetVersions.map((ver) => ({
      key: `${a.id}::${ver}`,
      adapterId: a.id,
      targetVersion: ver,
      label: `${a.displayName} (${ver})`,
    })),
  );
});

const currentAdapterOption = computed(
  () => adapterOptions.value.find((o) => o.key === selectedAdapterKey.value) ?? adapterOptions.value[0]!,
);

let unmounted = false;

function revokeDownloadUrl() {
  if (downloadHref.value) {
    URL.revokeObjectURL(downloadHref.value);
    downloadHref.value = '';
  }
}

watch(
  () => props.currentVersionId,
  (val) => {
    selectedVersionId.value = val ?? null;
  },
  { immediate: true },
);

const latestExport = computed(() => {
  const scopedLast = lastExport.value?.projectId === props.projectId ? lastExport.value : null;
  return scopedLast ?? props.exports.find((exp) => exp.projectId === props.projectId) ?? null;
});

watch(
  latestExport,
  (exp) => {
    revokeDownloadUrl();
    if (exp?.content && !unmounted) {
      const blob = new Blob([exp.content], { type: 'application/json;charset=utf-8' });
      downloadHref.value = URL.createObjectURL(blob);
    }
  },
  { immediate: true },
);

onBeforeUnmount(() => {
  unmounted = true;
  revokeDownloadUrl();
});

async function runChain() {
  const reqProjectId = props.projectId;
  busy.value = true;
  actionError.value = '';
  actionNotice.value = '';
  try {
    const assertions: Record<string, string> = {};
    if (expectedTitle.value.trim()) assertions.expectedBookTitle = expectedTitle.value.trim();
    if (expectedSnippet.value.trim()) assertions.expectedContentSnippet = expectedSnippet.value.trim();
    const res = await runChainTest({
      projectId: reqProjectId,
      ruleSetId: selectedChainRuleSetId.value || undefined,
      keyword: keyword.value.trim() || '星海',
      assertions: Object.keys(assertions).length > 0 ? assertions : undefined,
    });
    if (unmounted || props.projectId !== reqProjectId) return;
    await props.onReload();
    if (unmounted || props.projectId !== reqProjectId) return;
    actionNotice.value = res.ok ? '四段联测全部通过！' : '四段联测存在错误，请查看各阶段诊断。';
  } catch (err) {
    if (unmounted || props.projectId !== reqProjectId) return;
    actionError.value = err instanceof ApiClientError ? `${err.code}: ${err.message}` : String(err);
  } finally {
    if (!unmounted) busy.value = false;
  }
}

async function saveImmutableVersion() {
  const reqProjectId = props.projectId;
  busy.value = true;
  actionError.value = '';
  actionNotice.value = '';
  try {
    const ver = await createRuleVersion(props.sourceId, {
      expectedRevision: props.expectedRevision,
      expectedParentVersionId: props.currentVersionId,
      origin: 'manual',
    });
    if (unmounted || props.projectId !== reqProjectId) return;
    selectedVersionId.value = ver.versionId;
    await props.onReload();
    if (unmounted || props.projectId !== reqProjectId) return;
    actionNotice.value = `已保存不可变正式版本 v${ver.version}。`;
  } catch (err) {
    if (unmounted || props.projectId !== reqProjectId) return;
    actionError.value = err instanceof ApiClientError ? `${err.code}: ${err.message}` : String(err);
  } finally {
    if (!unmounted) busy.value = false;
  }
}

async function runAdapterCheck() {
  const reqProjectId = props.projectId;
  const opt = currentAdapterOption.value;
  busy.value = true;
  actionError.value = '';
  actionNotice.value = '';
  adapterCheckResult.value = null;
  try {
    const res = await checkAdapter(opt.adapterId, {
      sourceId: props.sourceId,
      versionId: selectedVersionId.value ?? undefined,
      targetVersion: opt.targetVersion,
    });
    if (unmounted || props.projectId !== reqProjectId) return;
    adapterCheckResult.value = res;
  } catch (err) {
    if (unmounted || props.projectId !== reqProjectId) return;
    actionError.value = err instanceof ApiClientError ? `${err.code}: ${err.message}` : String(err);
  } finally {
    if (!unmounted) busy.value = false;
  }
}

async function runExport() {
  const reqProjectId = props.projectId;
  const opt = currentAdapterOption.value;
  busy.value = true;
  actionError.value = '';
  actionNotice.value = '';
  try {
    const checkRes = await checkAdapter(opt.adapterId, {
      sourceId: props.sourceId,
      versionId: selectedVersionId.value ?? undefined,
      targetVersion: opt.targetVersion,
    });
    if (unmounted || props.projectId !== reqProjectId) return;
    adapterCheckResult.value = checkRes;

    const exp = await exportSource(props.sourceId, {
      versionId: selectedVersionId.value ?? undefined,
      adapterId: opt.adapterId,
      targetVersion: opt.targetVersion,
    });
    if (unmounted || props.projectId !== reqProjectId) return;
    lastExport.value = exp;
    await props.onReload();
    if (unmounted || props.projectId !== reqProjectId) return;
    actionNotice.value = `已生成 ${opt.label} 导出：${exp.filename}`;
  } catch (err) {
    if (unmounted || props.projectId !== reqProjectId) return;
    actionError.value = err instanceof ApiClientError ? `${err.code}: ${err.message}` : String(err);
  } finally {
    if (!unmounted) busy.value = false;
  }
}

async function handleRollback(versionId: string, versionNumber: number) {
  const reqProjectId = props.projectId;
  busy.value = true;
  actionError.value = '';
  actionNotice.value = '';
  try {
    const res = await rollbackRuleVersion(props.sourceId, versionId, {
      expectedRevision: props.expectedRevision,
      expectedCurrentVersionId: props.currentVersionId ?? undefined,
      reason: `从工作台回滚至正式版本 v${versionNumber}`,
    });
    if (unmounted || props.projectId !== reqProjectId) return;
    selectedVersionId.value = res.createdVersion.versionId;
    await props.onReload();
    if (unmounted || props.projectId !== reqProjectId) return;
    actionNotice.value = `已回滚恢复 v${res.restoredFromVersion} 的规则与样本引用，生成新版本 v${res.createdVersion.version}。`;
  } catch (err) {
    if (unmounted || props.projectId !== reqProjectId) return;
    actionError.value = err instanceof ApiClientError ? `${err.code}: ${err.message}` : String(err);
  } finally {
    if (!unmounted) busy.value = false;
  }
}
</script>
