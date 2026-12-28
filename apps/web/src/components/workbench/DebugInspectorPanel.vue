<template>
  <div class="card" data-testid="debug-inspector-panel">
    <h3>5. P2 调试工作台：HTML 结构树、字段命中预览与规则版本比较</h3>

    <div style="display: flex; gap: 8px; flex-wrap: wrap; align-items: end;">
      <label>
        调试对象：
        <select v-model="selectedTarget" data-testid="debug-target-select">
          <option value="draft">当前草稿 (draft)</option>
          <option v-for="v in versions" :key="v.versionId" :value="v.versionId">
            正式版本 v{{ v.version }} (绑定快照)
          </option>
        </select>
      </label>
      <label>
        页面阶段：
        <select v-model="selectedStage" data-testid="debug-stage-select">
          <option value="search">search</option>
          <option value="detail">detail</option>
          <option value="toc">toc</option>
          <option value="content">content</option>
        </select>
      </label>
      <button type="button" :disabled="busy" data-testid="run-stage-debug-btn" @click="runStageDebug">
        加载结构树与字段命中诊断
      </button>
    </div>

    <p v-if="debugError" style="color: #b91c1c;" data-testid="debug-inspector-error">{{ debugError }}</p>

    <div v-if="debugResult" style="margin-top: 10px;" data-testid="stage-debug-result-box">
      <div class="card" style="margin-bottom: 8px;">
        <div>
          测试对象：<strong data-testid="debug-target-info">
            {{ debugResult.targetKind === 'version' ? `正式版本 v${debugResult.targetVersionNumber ?? '?'}` : '当前草稿 (draft)' }}
          </strong> ·
          阶段：<code>{{ debugResult.stage }}</code> ·
          结果：<strong>{{ debugResult.ok ? '通过' : '失败' }}</strong> ·
          耗时：{{ debugResult.durationMs }} ms
          <span v-if="!debugResult.ok" style="margin-left: 8px; display: inline-flex; gap: 6px;">
            <button
              type="button"
              :disabled="busy"
              data-testid="trigger-review-from-debug-btn"
              @click="emitRepairTrigger('rule_review')"
            >
              对此失败阶段发起 AI 审查
            </button>
            <button
              type="button"
              :disabled="busy"
              data-testid="trigger-repair-from-debug-btn"
              @click="emitRepairTrigger('rule_repair')"
            >
              对此失败阶段发起 AI 修复
            </button>
          </span>
        </div>
        <div style="word-break: break-all;">
          快照 ID：<code data-testid="debug-snapshot-id">{{ debugResult.snapshot.snapshotId }}</code> ·
          URL：<code>{{ debugResult.snapshot.pageUrl }}</code>
          <span
            v-if="debugResult.snapshot.requestedUrl && debugResult.snapshot.requestedUrl !== debugResult.snapshot.pageUrl"
            data-testid="debug-snapshot-requested-url"
          >
            · 请求 URL：<code>{{ debugResult.snapshot.requestedUrl }}</code>
          </span>
          · 格式：<code data-testid="debug-snapshot-format">{{ debugResult.snapshot.sampleFormat ?? 'html' }}</code>
          · 编码：<code data-testid="debug-snapshot-encoding">{{ debugResult.snapshot.encoding }}</code> ·
          SHA-256：<code>{{ debugResult.snapshot.sha256.slice(0, 12) }}...</code>
        </div>
      </div>

      <div v-if="(debugResult.failureSummary ?? []).length > 0" class="card" style="border-color: #dc2626;" data-testid="stage-debug-failure-summary">
        <strong>失败摘要：</strong>
        <ul>
          <li v-for="(item, idx) in (debugResult.failureSummary ?? [])" :key="idx">{{ item }}</li>
        </ul>
      </div>

      <div class="card" data-testid="field-hits-box">
        <strong>字段命中预览 ({{ (debugResult.fieldHits ?? []).length }} 项)：</strong>
        <table style="width: 100%; border-collapse: collapse; margin-top: 6px; font-size: 0.9em;" data-testid="field-hits-table">
          <thead>
            <tr style="text-align: left; border-bottom: 1px solid #cbd5e1;">
              <th>字段路径</th>
              <th>规则</th>
              <th>状态</th>
              <th>命中数</th>
              <th>节点位置 (cssPath)</th>
              <th>提取预览（安全文本）</th>
              <th>失败原因</th>
            </tr>
          </thead>
          <tbody>
            <tr v-for="hit in (debugResult.fieldHits ?? [])" :key="hit.fieldPath" style="border-bottom: 1px solid #e2e8f0;">
              <td><code>{{ hit.fieldPath }}</code></td>
              <td>
                <code>{{ hit.ruleType ?? 'css_v1' }} / {{ hit.scope }} / {{ hit.extract }}{{ hit.attr ? `(${hit.attr})` : '' }} / {{ hit.selector ?? '-' }}</code>
                <div v-if="hit.regex" style="font-size: 0.85em; color: #475569; margin-top: 2px;">
                  regex: <code>/{{ hit.regex.pattern }}/{{ hit.regex.flags || '' }} (g{{ hit.regex.group ?? 0 }})</code>
                </div>
              </td>
              <td><strong>{{ hit.status }}</strong></td>
              <td>{{ hit.matchedCount }}</td>
              <td><code>{{ (hit.matchedPaths ?? []).join(' | ') || '-' }}</code></td>
              <td>{{ (hit.sampleValues ?? []).join(' | ') || '-' }}</td>
              <td style="color: #b91c1c;">{{ hit.failureReason || '-' }}</td>
            </tr>
          </tbody>
        </table>
      </div>

      <ul v-if="(debugResult.diagnostics ?? []).length > 0" data-testid="stage-debug-diagnostics">
        <li v-for="(d, idx) in (debugResult.diagnostics ?? [])" :key="idx">
          [{{ d.severity }}/{{ d.category }}] <code>{{ d.fieldPath }}</code> — {{ d.code }}: {{ d.message }}
        </li>
      </ul>

      <div v-if="debugResult.pagination" class="card" style="margin-bottom: 8px;" data-testid="stage-debug-pagination">
        <div>
          <strong>正文分页调试轨迹：</strong>
          范围 <code>{{ debugResult.pagination.verificationScope }}</code> ·
          已合并 {{ debugResult.pagination.pagesMerged }} 页 ·
          停止原因 <code>{{ debugResult.pagination.stopReason }}</code>
        </div>
        <ol v-if="(debugResult.pagination.pages ?? []).length > 0" style="margin: 4px 0 0 18px;">
          <li v-for="p in debugResult.pagination.pages" :key="`${p.pageIndex}-${p.pageUrl}`">
            第 {{ p.pageIndex }} 页 [{{ p.status }}] <code>{{ p.pageUrl }}</code>
            <span v-if="p.bodyCharacters > 0"> ({{ p.bodyCharacters }} 字符)</span>
            <span v-if="p.stopReason"> · <code>{{ p.stopReason }}</code></span>
          </li>
        </ol>
      </div>

      <div v-if="domTree" class="card" data-testid="html-dom-tree">
        <div style="margin-bottom: 6px;">
          <strong>HTML 结构树（安全纯文本视图）</strong> ·
          总元素：{{ domTree.totalElements }} ·
          {{ domTree.truncated ? '已截断展示' : '完整结构' }}
        </div>
        <div style="max-height: 260px; overflow: auto; border: 1px solid #e2e8f0; padding: 6px;">
          <DomTreeNodeView
            v-if="domTree.root"
            :node="domTree.root"
            :depth="0"
            :highlighted-paths="highlightedPaths"
          />
          <div v-else-if="debugResult.snapshot.sampleFormat === 'json'">
            JSON 样本无 HTML DOM 树（请参考上方字段命中路径与提取预览）。
          </div>
          <div v-else>无可展示的 DOM 根节点。</div>
        </div>
      </div>
    </div>

    <div class="card" style="margin-top: 12px;" data-testid="version-compare-box">
      <strong>规则版本比较（规则差异 + 绑定快照差异）</strong>
      <div style="display: flex; gap: 8px; align-items: end; flex-wrap: wrap; margin-top: 6px;">
        <label>
          左侧基准：
          <select v-model="compareLeft" data-testid="compare-left-select">
            <option value="draft">当前草稿 (draft)</option>
            <option v-for="v in versions" :key="v.versionId" :value="v.versionId">
              正式版本 v{{ v.version }}
            </option>
          </select>
        </label>
        <label>
          右侧对比：
          <select v-model="compareRight" data-testid="compare-right-select">
            <option value="draft">当前草稿 (draft)</option>
            <option v-for="v in versions" :key="v.versionId" :value="v.versionId">
              正式版本 v{{ v.version }}
            </option>
          </select>
        </label>
        <button type="button" :disabled="busy" data-testid="compare-versions-btn" @click="runVersionCompare">
          对比两个版本
        </button>
      </div>
      <p v-if="compareError" style="color: #b91c1c;">{{ compareError }}</p>
      <div v-if="compareResult" style="margin-top: 8px;" data-testid="version-compare-result">
        <div>
          对比：<strong>{{ compareResult.leftLabel }}</strong> (<code>{{ compareResult.leftSpecSha256.slice(0, 10) }}</code>)
          ↔ <strong>{{ compareResult.rightLabel }}</strong> (<code>{{ compareResult.rightSpecSha256.slice(0, 10) }}</code>)
        </div>
        <div style="margin-top: 6px;">
          <strong>规则字段差异 ({{ (compareResult.specDiff ?? []).length }} 项)：</strong>
          <ul data-testid="version-spec-diff-list">
            <li v-if="(compareResult.specDiff ?? []).length === 0">规则字段完全一致。</li>
            <li v-for="(d, idx) in (compareResult.specDiff ?? [])" :key="idx">
              [{{ d.changeType }}] <code>{{ d.fieldPath }}</code>:
              <code>{{ JSON.stringify(d.before) }}</code> → <code>{{ JSON.stringify(d.after) }}</code>
            </li>
          </ul>
        </div>
        <div style="margin-top: 6px;">
          <strong>绑定样本差异：</strong>
          <ul data-testid="version-sample-diff-list">
            <li v-for="sd in (compareResult.sampleDiff ?? [])" :key="sd.stage">
              <code>{{ sd.stage }}</code>: <strong>{{ sd.changeType }}</strong>
              <span v-if="sd.left"> · 左 {{ sd.left.snapshotId.slice(0, 8) }} ({{ sd.left.sha256.slice(0, 8) }})</span>
              <span v-if="sd.right"> · 右 {{ sd.right.snapshotId.slice(0, 8) }} ({{ sd.right.sha256.slice(0, 8) }})</span>
            </li>
          </ul>
        </div>
      </div>
    </div>
  </div>
</template>

<script setup lang="ts">
import { computed, onBeforeUnmount, ref, watch } from 'vue';
import {
  ApiClientError,
  compareVersions,
  debugStage,
  getSnapshotDomTree,
  type RuleVersionSummary,
  type SnapshotDomTreeResponse,
  type StageDebugResponse,
  type VersionCompareResponse,
} from '../../api/client';
import DomTreeNodeView from './DomTreeNodeView.vue';

const props = defineProps<{
  projectId: string;
  sourceId: string;
  versions: RuleVersionSummary[];
}>();

const emit = defineEmits<{
  (
    e: 'trigger-repair',
    payload: {
      task: 'rule_review' | 'rule_repair';
      triggerKind: 'stage_debug';
      stage: 'search' | 'detail' | 'toc' | 'content';
      baseVersionId?: string;
      baseVersionNumber?: number;
      snapshotId?: string;
      debugSnapshotId?: string;
    },
  ): void;
}>();

function emitRepairTrigger(task: 'rule_review' | 'rule_repair') {
  const res = debugResult.value;
  if (!res) return;
  const isVersion = res.targetKind === 'version' && Boolean(res.ruleSetId);
  emit('trigger-repair', {
    task,
    triggerKind: 'stage_debug',
    stage: res.stage,
    baseVersionId: isVersion ? (res.ruleSetId ?? undefined) : undefined,
    baseVersionNumber: isVersion ? (res.targetVersionNumber ?? undefined) : undefined,
    snapshotId: isVersion ? undefined : res.snapshot.snapshotId,
    debugSnapshotId: res.snapshot.snapshotId,
  });
}

const selectedTarget = ref<string>('draft');
const selectedStage = ref<'search' | 'detail' | 'toc' | 'content'>('search');
const busy = ref(false);
const debugError = ref('');
const debugResult = ref<StageDebugResponse | null>(null);
const domTree = ref<SnapshotDomTreeResponse | null>(null);

const compareLeft = ref<string>('draft');
const compareRight = ref<string>('draft');
const compareError = ref('');
const compareResult = ref<VersionCompareResponse | null>(null);

let unmounted = false;
onBeforeUnmount(() => {
  unmounted = true;
});

watch(
  () => props.versions.map((v) => v.versionId).join(','),
  () => {
    if (props.versions.length >= 2) {
      compareLeft.value = props.versions[1]!.versionId;
      compareRight.value = props.versions[0]!.versionId;
    } else if (props.versions.length === 1) {
      compareLeft.value = props.versions[0]!.versionId;
      compareRight.value = 'draft';
    }
  },
  { immediate: true },
);

const highlightedPaths = computed(() => {
  const paths = new Set<string>();
  for (const hit of debugResult.value?.fieldHits ?? []) {
    for (const p of hit.matchedPaths ?? []) {
      paths.add(p);
    }
  }
  return paths;
});

async function runStageDebug() {
  const reqProjectId = props.projectId;
  busy.value = true;
  debugError.value = '';
  try {
    const res = await debugStage(reqProjectId, {
      stage: selectedStage.value,
      ruleSetId: selectedTarget.value === 'draft' ? undefined : selectedTarget.value,
    });
    if (unmounted || props.projectId !== reqProjectId) return;
    debugResult.value = res;
    const tree = await getSnapshotDomTree(res.snapshot.snapshotId);
    if (unmounted || props.projectId !== reqProjectId) return;
    domTree.value = tree;
  } catch (err) {
    if (unmounted || props.projectId !== reqProjectId) return;
    debugError.value = err instanceof ApiClientError ? `${err.code}: ${err.message}` : String(err);
  } finally {
    if (!unmounted) busy.value = false;
  }
}

async function runVersionCompare() {
  const reqProjectId = props.projectId;
  busy.value = true;
  compareError.value = '';
  try {
    const res = await compareVersions(props.sourceId, compareLeft.value, compareRight.value);
    if (unmounted || props.projectId !== reqProjectId) return;
    compareResult.value = res;
  } catch (err) {
    if (unmounted || props.projectId !== reqProjectId) return;
    compareError.value = err instanceof ApiClientError ? `${err.code}: ${err.message}` : String(err);
  } finally {
    if (!unmounted) busy.value = false;
  }
}
</script>
