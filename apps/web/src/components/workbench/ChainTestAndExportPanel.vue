<template>
  <div class="card" data-testid="chain-test-export-panel">
    <h3>4. 链条联测、不可变正式版本与阅读器导出</h3>

    <fieldset :disabled="busy" class="chain-inputs">
      <div class="chain-fields">
        <label>
          联测入口模式：
          <select v-model="chainMode" style="width: 100%" data-testid="chain-mode-select">
            <option value="full_chain">四段联测 (search → detail → toc → content)</option>
            <option value="book_url">从书籍链接开始三段联测 (detail → toc → content)</option>
          </select>
        </label>
        <label>
          联测目标对象：
          <select v-model="selectedChainRuleSetId" style="width: 100%" data-testid="chain-target-select">
            <option value="">当前草稿 (draft)</option>
            <option v-for="v in versions" :key="v.versionId" :value="v.versionId">
              正式版本 v{{ v.version }} (绑定快照)
            </option>
          </select>
        </label>
        <label v-if="chainMode === 'full_chain'">
          搜索关键词：
          <input v-model="keyword" type="text" style="width: 100%" data-testid="chain-keyword-input" />
        </label>
        <label v-else>
          书籍详情 URL（同源）：
          <input
            v-model="bookUrlInput"
            type="text"
            style="width: 100%"
            placeholder="https://example.com/book/123/"
            data-testid="chain-book-url-input"
          />
        </label>
        <label>
          断言书名（可选）：
          <input v-model="expectedTitle" type="text" style="width: 100%" data-testid="chain-expected-title-input" />
        </label>
        <label>
          断言正文片段（可选）：
          <input v-model="expectedSnippet" type="text" style="width: 100%" data-testid="chain-expected-snippet-input" />
        </label>
        <label>
          断言续页片段（可选）：
          <input
            v-model="expectedContinuationSnippet"
            type="text"
            style="width: 100%"
            placeholder="验证正文含续页内容"
            data-testid="chain-expected-continuation-snippet-input"
          />
        </label>
        <label>
          排除下一章片段（可选）：
          <input
            v-model="forbiddenNextChapterSnippet"
            type="text"
            style="width: 100%"
            placeholder="排除误抓下一章内容"
            data-testid="chain-forbidden-next-chapter-snippet-input"
          />
        </label>
      </div>

      <details style="margin-top: 8px;">
        <summary>更多联测断言</summary>
        <div class="chain-fields">
          <label v-for="field in additionalAssertions" :key="field.key">
            {{ field.label }}
            <input v-model="extraAssertionValues[field.key]" type="text" style="width: 100%" :data-testid="field.key" />
          </label>
          <label>
            最少正文页数
            <input v-model.number="expectedMinPages" type="number" min="1" step="1" style="width: 100%" data-testid="chain-min-pages-input" />
          </label>
        </div>
      </details>

      <div v-if="testCasesEnabled" class="card" style="margin-top: 10px;" data-testid="chain-test-cases">
        <div class="case-controls">
          <label>
            已保存的用例
            <select v-model="selectedCaseId" data-testid="chain-case-select" @change="selectTestCase">
              <option value="">当前表单</option>
              <option v-for="testCase in testCases" :key="testCase.caseId" :value="testCase.caseId">
                {{ testCase.name }}（{{ testCase.chainMode === 'book_url' ? '三段' : '四段' }}）
              </option>
            </select>
          </label>
          <button type="button" data-testid="chain-case-refresh-btn" @click="refreshTestCases">重新加载用例</button>
        </div>
        <div class="case-controls">
          <label>
            用例名称
            <input v-model="caseName" type="text" maxlength="120" data-testid="chain-case-name" />
          </label>
          <button type="button" :disabled="!caseName.trim()" data-testid="chain-case-create-btn" @click="saveTestCase()">保存为新用例</button>
          <button v-if="selectedCase" type="button" :disabled="!caseName.trim()" data-testid="chain-case-update-btn" @click="saveTestCase(selectedCase)">
            更新用例
          </button>
          <button v-if="selectedCase" type="button" data-testid="chain-case-delete-btn" @click="removeTestCase(selectedCase)">删除用例</button>
        </div>
        <p v-if="selectedCase && !matchesSavedInputs" data-testid="chain-case-unsaved">联测输入有未保存的修改。运行将使用当前表单。</p>
      </div>
    </fieldset>

    <div style="display: flex; gap: 8px; margin-top: 10px; flex-wrap: wrap; align-items: end;">
      <button type="button" :disabled="busy" data-testid="run-chain-test-btn" @click="runChain">
        {{ chainMode === 'book_url' ? '运行三段联测（搜索未验证）' : '运行四段联测' }}{{ matchesSavedInputs ? ' · 已保存用例' : '' }}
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
      <div
        v-if="adapterCheckResult.verificationScope"
        style="margin-top: 4px; font-size: 0.9em;"
        data-testid="adapter-check-verification-scope"
      >
        校验范围：<code>{{ adapterCheckResult.verificationScope }}</code>
        <span style="color: #475569;">（{{ formatAdapterVerificationScope(adapterCheckResult.verificationScope) }}）</span>
      </div>
      <ul v-if="(adapterCheckResult.diagnostics ?? []).length > 0" data-testid="adapter-check-diagnostics">
        <li v-for="(d, idx) in (adapterCheckResult.diagnostics ?? [])" :key="idx">
          [{{ d.severity }}/{{ d.category }}] <code>{{ d.fieldPath }}</code> — {{ d.code }}: {{ d.message }}
        </li>
      </ul>
    </div>

    <p v-if="actionError" style="color: #b91c1c;" data-testid="chain-export-error">{{ actionError }}</p>
    <p v-if="actionNotice" style="color: #047857;" data-testid="chain-export-notice">{{ actionNotice }}</p>

    <label v-if="(testRuns?.length ?? 0) > 1" class="chain-history-select">
      联测历史
      <select v-model="viewedRunId" data-testid="chain-history-select">
        <option value="">最新联测</option>
        <option v-for="run in olderRuns" :key="run.runId" :value="run.runId">
          {{ run.createdAt }} · {{ run.testCase?.name ?? (run.entryBookUrl || run.keyword) }} ·
          {{ run.targetKind === 'version' ? `v${run.targetVersionNumber ?? '?'}` : '草稿' }} · {{ run.ok ? '通过' : '失败' }}
        </option>
      </select>
    </label>

    <div v-if="displayedRun" class="card" style="margin-top: 10px;" data-testid="latest-test-run-box">
      <div>
        <strong>{{ viewedRunId ? '历史联测报告' : '最新联测报告' }}</strong> ·
        <span v-if="displayedRun.testCase" data-testid="test-run-case-name">用例 {{ displayedRun.testCase.name }} · </span>
        入口：<strong data-testid="latest-test-run-mode">
          {{ displayedRun.chainMode === 'book_url' ? '书籍链接三段 (detail → toc → content)' : '四段联测 (search → detail → toc → content)' }}
        </strong> ·
        对象：<strong data-testid="latest-test-run-target">
          {{ displayedRun.targetKind === 'version' ? `正式版本 v${displayedRun.targetVersionNumber ?? '?'}` : '当前草稿 (draft)' }}
        </strong> ·
        结果：<strong data-testid="latest-test-run-ok">
          {{
            displayedRun.chainMode === 'book_url'
              ? (displayedRun.ok ? '三段通过（搜索未验证）' : '三段失败（搜索未验证）')
              : (displayedRun.ok ? '四段通过' : '失败')
          }}
        </strong> ·
        正文覆盖：<strong data-testid="latest-test-run-content-scope">{{ formatContentScope(displayedRun) }}</strong> ·
        状态：<strong data-testid="latest-test-run-stale">
          {{
            displayedRun.targetKind === 'version'
              ? '不可变版本绑定快照测试'
              : displayedRun.isStale
                ? `已过期 (${(displayedRun.staleReasons ?? []).join(', ')})`
                : '与当前草稿同步'
          }}
        </strong> ·
        耗时：{{ displayedRun.durationMs }} ms
        <span v-if="!displayedRun.ok" style="margin-left: 8px; display: inline-flex; gap: 6px;">
          <button
            type="button"
            :disabled="busy"
            data-testid="trigger-review-from-chain-btn"
            @click="emit('trigger-repair', { task: 'rule_review', triggerKind: 'chain_test', testRunId: displayedRun.runId })"
          >
            发起 AI 审查
          </button>
          <button
            type="button"
            :disabled="busy"
            data-testid="trigger-repair-from-chain-btn"
            @click="emit('trigger-repair', { task: 'rule_repair', triggerKind: 'chain_test', testRunId: displayedRun.runId })"
          >
            发起 AI 修复
          </button>
        </span>
      </div>
      <div v-if="displayedRun.chainMode === 'book_url'" data-testid="latest-test-run-book-url">
        入口书籍链接：<code>{{ displayedRun.entryBookUrl || '未知' }}</code> ·
        <span data-testid="latest-test-run-stage-summary">
          已验证：<code>{{ (displayedRun.verifiedStages ?? []).join(', ') || '无' }}</code> ·
          未验证：<code>{{ (displayedRun.unverifiedStages ?? ['search']).join(', ') }}</code>
        </span>
      </div>
      <div v-else>
        检索地址：<code>{{ displayedRun.renderedSearchUrl }}</code> ·
        搜索词：<code data-testid="latest-test-run-keyword">{{ displayedRun.keyword }}</code>
        <div
          v-if="displayedRun.renderedSearchRequest"
          style="margin-top: 4px; font-size: 0.9em; word-break: break-all;"
          data-testid="latest-test-run-search-request"
        >
          搜索请求详情：
          <code>{{ displayedRun.renderedSearchRequest.method ?? 'GET' }}</code>
          <code style="margin-left: 4px;">{{ displayedRun.renderedSearchRequest.url ?? displayedRun.renderedSearchUrl }}</code>
          <span v-if="displayedRun.renderedSearchRequest.bodyText">
            · 表单体：<code>{{ displayedRun.renderedSearchRequest.bodyText }}</code>
          </span>
          <span v-if="displayedRun.renderedSearchRequest.requestCharset || displayedRun.renderedSearchRequest.responseCharset">
            · 请求编码：<code>{{ displayedRun.renderedSearchRequest.requestCharset ?? 'utf-8' }}</code>
            · 响应解码：<code>{{ displayedRun.renderedSearchRequest.responseCharset ?? 'utf-8' }}</code>
          </span>
          <span v-if="formatKeywordTarget(displayedRun.renderedSearchRequest.keywordTarget)">
            · 关键词位置：<code>{{ formatKeywordTarget(displayedRun.renderedSearchRequest.keywordTarget) }}</code>
          </span>
        </div>
      </div>
      <div style="font-size: 0.9em; margin-top: 2px;" data-testid="latest-test-run-assertions">
        采用断言：
        <span v-if="displayedRun.assertions">
          {{ JSON.stringify(displayedRun.assertions) }}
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
          <template v-if="displayedRun.stages?.[stageKey]">
            <div><strong>{{ stageKey }}</strong>: {{ displayedRun.stages[stageKey]!.ok ? '通过' : '失败' }}</div>
            <div>匹配数：{{ displayedRun.stages[stageKey]!.matchCount }}</div>
            <div>
              快照 ID：<code :data-testid="`chain-stage-snapshot-id-${stageKey}`">
                {{ displayedRun.stages[stageKey]!.snapshotId ?? displayedRun.stageSnapshotIds?.[stageKey] ?? '未知' }}
              </code>
            </div>
            <div v-if="displayedRun.stages[stageKey]!.sampleSummary?.pageUrl" style="word-break: break-all;">
              URL：<code>{{ displayedRun.stages[stageKey]!.sampleSummary.pageUrl }}</code>
            </div>
            <div
              v-if="
                displayedRun.stages[stageKey]!.sampleSummary?.requestedUrl &&
                displayedRun.stages[stageKey]!.sampleSummary.requestedUrl !==
                  displayedRun.stages[stageKey]!.sampleSummary.pageUrl
              "
              style="word-break: break-all; font-size: 0.88em; color: #475569;"
              :data-testid="`chain-stage-requested-url-${stageKey}`"
            >
              请求 URL：<code>{{ displayedRun.stages[stageKey]!.sampleSummary.requestedUrl }}</code>
            </div>
            <div
              v-if="displayedRun.stages[stageKey]!.sampleSummary?.encoding"
              :data-testid="`chain-stage-encoding-${stageKey}`"
            >
              编码：<code>{{ displayedRun.stages[stageKey]!.sampleSummary.encoding }}</code>
            </div>
            <div v-if="displayedRun.stages[stageKey]!.sampleSummary?.sha256">
              SHA-256：<code>{{ String(displayedRun.stages[stageKey]!.sampleSummary.sha256).slice(0, 12) }}...</code>
            </div>
            <div v-if="displayedRun.stages[stageKey]!.missingFields.length > 0">
              缺失：{{ displayedRun.stages[stageKey]!.missingFields.join(', ') }}
            </div>
            <div
              v-if="stageKey === 'content' && displayedRun.stages[stageKey]!.pagination"
              style="margin-top: 4px; font-size: 0.9em;"
              data-testid="content-pagination-summary"
            >
              <div>
                分页：<code>{{ displayedRun.stages[stageKey]!.pagination!.verificationScope }}</code> ·
                已合并 {{ displayedRun.stages[stageKey]!.pagination!.pagesMerged }} 页 ·
                停止：<code>{{ displayedRun.stages[stageKey]!.pagination!.stopReason }}</code>
              </div>
              <div v-if="displayedRun.stages[stageKey]!.pagination!.stoppedAtUrl">
                终止边界：<code>{{ displayedRun.stages[stageKey]!.pagination!.stoppedAtUrl }}</code>
              </div>
              <div v-if="displayedRun.stages[stageKey]!.pagination!.missingNextUrl">
                缺失续页：<code>{{ displayedRun.stages[stageKey]!.pagination!.missingNextUrl }}</code>
              </div>
              <div v-if="(displayedRun.stages[stageKey]!.pagination!.unconsumedUrls ?? []).length > 0">
                未消费续页：<code>{{ displayedRun.stages[stageKey]!.pagination!.unconsumedUrls!.join(', ') }}</code>
              </div>
              <ol
                v-if="(displayedRun.stages[stageKey]!.pagination!.pages ?? []).length > 0"
                style="margin: 4px 0 0 18px; padding: 0;"
                data-testid="content-pagination-trace-list"
              >
                <li
                  v-for="p in displayedRun.stages[stageKey]!.pagination!.pages"
                  :key="`${p.pageIndex}-${p.pageUrl}`"
                >
                  第 {{ p.pageIndex }} 页 [{{ p.status }}] <code>{{ p.pageUrl }}</code>
                  <span v-if="p.requestedUrl && p.requestedUrl !== p.pageUrl">
                    （请求：<code>{{ p.requestedUrl }}</code>）
                  </span>
                  <span v-if="p.bodyCharacters > 0"> ({{ p.bodyCharacters }} 字符)</span>
                  <span v-if="p.stopReason"> · <code>{{ p.stopReason }}</code></span>
                </li>
              </ol>
            </div>
            <ul
              v-if="(displayedRun.stages[stageKey]!.diagnostics ?? []).length > 0"
              :data-testid="`chain-stage-diagnostics-${stageKey}`"
            >
              <li v-for="(sd, sidx) in (displayedRun.stages[stageKey]!.diagnostics ?? [])" :key="sidx">
                [{{ sd.severity }}/{{ sd.category }}] <code>{{ sd.fieldPath }}</code> — {{ sd.code }}: {{ sd.message }}
              </li>
            </ul>
          </template>
          <div v-else-if="displayedRun.stageStatuses?.[stageKey] === 'UNVERIFIED'" :data-testid="`chain-stage-status-${stageKey}`">
            <strong>{{ stageKey }}</strong>: 未验证（从书籍链接开始）
          </div>
          <div v-else>{{ stageKey }}: 未执行</div>
        </div>
      </div>
      <ul v-if="(displayedRun.diagnostics ?? []).length > 0" data-testid="chain-diagnostics-list">
        <li v-for="(d, idx) in (displayedRun.diagnostics ?? [])" :key="idx">
          [{{ d.severity }}] <code>{{ d.fieldPath }}</code> — {{ d.code }}: {{ d.message }}
        </li>
      </ul>
      <div v-if="otherFailedRuns.length > 0" style="margin-top: 8px;" data-testid="historical-failed-test-runs">
        <strong>其他失败联测记录 ({{ otherFailedRuns.length }})：</strong>
        <ul style="margin-top: 4px;">
          <li v-for="fr in otherFailedRuns" :key="fr.runId" style="margin-bottom: 4px;">
            <code>{{ fr.runId.slice(0, 8) }}</code> ·
            {{ fr.targetKind === 'version' ? `正式版本 v${fr.targetVersionNumber ?? '?'}` : '草稿' }} ·
            <template v-if="fr.chainMode === 'book_url'">
              书籍链接 <code>{{ fr.entryBookUrl || '默认' }}</code>（三段·搜索未验证） ·
            </template>
            <template v-else>
              关键词 <code>{{ fr.keyword }}</code> ·
            </template>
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
            <span v-if="(v.contentPageRefs ?? []).length > 0">续页：{{ (v.contentPageRefs ?? []).length }} 页 · </span>
            {{ v.createdAt }}
          </label>
          <span v-if="!Object.keys(v.sampleRefs ?? {}).length && !v.contentPageRefs?.length">
            · 无绑定样本，无法离线回放
          </span>
          <span v-else-if="missingReplayStages(v).length">
            · 缺少{{ missingReplayStages(v).join('、') }}样本
          </span>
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
          <details>
            <summary>查看版本规则</summary>
            <pre style="max-height: 220px; overflow: auto;">{{ JSON.stringify(v.spec, null, 2) }}</pre>
          </details>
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
import { computed, onBeforeUnmount, onMounted, ref, watch } from 'vue';
import {
  ApiClientError,
  checkAdapter,
  createRuleVersion,
  createTestCase,
  deleteTestCase,
  exportSource,
  listTestCases,
  rollbackRuleVersion,
  runChainTest,
  runTestCase,
  updateTestCase,
  type AdapterCapabilities,
  type AdapterCheckResult,
  type ChainAssertions,
  type ExportRecordResponse,
  type RuleVersionSummary,
  type RunChainTestRequest,
  type StageSnapshotSummary,
  type TestRunResponse,
  type TestCaseResponse,
} from '../../api/client';

const props = defineProps<{
  projectId: string;
  sourceId: string;
  expectedRevision: number;
  currentVersionId: string | null;
  versions: RuleVersionSummary[];
  latestTestRun: TestRunResponse | null;
  testRuns?: TestRunResponse[];
  testCasesEnabled?: boolean;
  exports: ExportRecordResponse[];
  adapters?: AdapterCapabilities[];
  stageSnapshots?: Record<string, StageSnapshotSummary>;
  initialBookUrl?: string;
  onReload: () => Promise<void>;
}>();

const viewedRunId = ref('');
const olderRuns = computed(() => (props.testRuns ?? []).filter((run) => run.runId !== props.latestTestRun?.runId));
const displayedRun = computed(() => olderRuns.value.find((run) => run.runId === viewedRunId.value) ?? props.latestTestRun);
const otherFailedRuns = computed(() => (props.testRuns ?? []).filter((run) => !run.ok && run.runId !== displayedRun.value?.runId));

function missingReplayStages(version: RuleVersionSummary) {
  const stages = { search: '搜索', detail: '详情', toc: '目录', content: '正文' };
  return Object.entries(stages).filter(([stage]) => !version.sampleRefs?.[stage]).map(([, label]) => label);
}

const emit = defineEmits<{
  (
    e: 'trigger-repair',
    payload: { task: 'rule_review' | 'rule_repair'; triggerKind: 'chain_test'; testRunId?: string },
  ): void;
}>();

const chainMode = ref<'full_chain' | 'book_url'>(
  props.initialBookUrl && !props.stageSnapshots?.search ? 'book_url' : 'full_chain',
);
const keyword = ref('星海');
const bookUrlInput = ref(props.stageSnapshots?.detail?.pageUrl || props.initialBookUrl || '');
const expectedTitle = ref('');
const expectedSnippet = ref('');
const expectedContinuationSnippet = ref('');
const forbiddenNextChapterSnippet = ref('');
const expectedMinPages = ref<number | ''>('');
const additionalAssertions = [
  { key: 'expectedDetailUrl', label: '预期详情链接' },
  { key: 'expectedTocUrl', label: '预期目录链接' },
  { key: 'expectedFirstChapterTitle', label: '预期首章标题' },
  { key: 'expectedFirstChapterUrl', label: '预期首章链接' },
] as const;
const extraAssertionValues = ref({ expectedDetailUrl: '', expectedTocUrl: '', expectedFirstChapterTitle: '', expectedFirstChapterUrl: '' });
const testCases = ref<TestCaseResponse[]>([]);
const selectedCaseId = ref('');
const caseName = ref('');
const loadedInputs = ref('');
const selectedCase = computed(() => testCases.value.find((item) => item.caseId === selectedCaseId.value));
const matchesSavedInputs = computed(() => Boolean(selectedCase.value && loadedInputs.value === JSON.stringify(readChainInputs())));
const selectedChainRuleSetId = ref<string>('');
const selectedVersionId = ref<string | null>(props.currentVersionId);
const selectedAdapterKey = ref<string>('legado-3::3.26101819');
const adapterCheckResult = ref<AdapterCheckResult | null>(null);
const busy = ref(false);
const actionError = ref('');
const actionNotice = ref('');
const lastExport = ref<ExportRecordResponse | null>(null);
const downloadHref = ref('');

watch(
  () => [props.stageSnapshots?.detail?.pageUrl, props.stageSnapshots?.search?.pageUrl, props.initialBookUrl] as const,
  ([detailUrl, searchUrl, initBook]) => {
    if (selectedCase.value) return;
    const resolvedBook = detailUrl || initBook || '';
    if (resolvedBook && !bookUrlInput.value) {
      bookUrlInput.value = resolvedBook;
    }
    if ((initBook || detailUrl) && !searchUrl && !props.latestTestRun) {
      chainMode.value = 'book_url';
    }
  },
  { immediate: true },
);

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

onMounted(() => {
  if (props.testCasesEnabled) void refreshTestCases();
});

function formatAdapterVerificationScope(scope: string): string {
  if (scope === 'OBSERVED_REDIRECTS_VERIFIED') return '已结合实测重定向证据校验';
  if (scope === 'STATIC_RULE_ONLY_REDIRECT_UNVERIFIED') return '仅静态规则校验，尚未验证实测重定向';
  return scope;
}

function formatKeywordTarget(target: Record<string, string> | undefined | null): string {
  if (!target || typeof target !== 'object') return '';
  const loc = target.location || target.kind || '';
  const name = target.name || target.field || target.param || '';
  if (loc && name) return `${loc}:${name}`;
  return loc || name || JSON.stringify(target);
}

function formatContentScope(run: TestRunResponse): string {
  const scope = run.contentVerificationScope ?? run.stages?.content?.pagination?.verificationScope;
  const pagesMerged = run.stages?.content?.pagination?.pagesMerged ?? 1;
  if (scope === 'FULL_CHAPTER_VERIFIED') return `已验证整章通过（共 ${pagesMerged} 页）`;
  if (scope === 'FULL_CHAPTER_PENDING') return '整章待验证（仅首份正文样本通过）';
  if (scope === 'FIRST_PAGE_SAMPLE') return '首份正文样本通过（单页规则）';
  if (scope === 'FAILED') return '正文验证失败';
  return run.ok ? '已验证' : '未通过';
}

function readChainInputs(): Pick<RunChainTestRequest, 'chainMode' | 'keyword' | 'bookUrl' | 'assertions'> {
  const assertions: ChainAssertions = {};
  if (expectedTitle.value.trim()) assertions.expectedBookTitle = expectedTitle.value.trim();
  if (expectedSnippet.value.trim()) assertions.expectedContentSnippet = expectedSnippet.value.trim();
  if (expectedContinuationSnippet.value.trim()) assertions.expectedContinuationSnippet = expectedContinuationSnippet.value.trim();
  if (forbiddenNextChapterSnippet.value.trim()) assertions.forbiddenNextChapterSnippet = forbiddenNextChapterSnippet.value.trim();
  if (typeof expectedMinPages.value === 'number') assertions.expectedMinContentPages = expectedMinPages.value;
  for (const { key } of additionalAssertions) {
    const value = extraAssertionValues.value[key].trim();
    if (value) assertions[key] = value;
  }
  return {
    chainMode: chainMode.value,
    keyword: chainMode.value === 'full_chain' ? keyword.value.trim() : undefined,
    bookUrl: chainMode.value === 'book_url' ? bookUrlInput.value.trim() : undefined,
    assertions: Object.keys(assertions).length ? assertions : undefined,
  };
}

function loadSelectedCase() {
  const chosen = selectedCase.value;
  if (!chosen) {
    caseName.value = '';
    loadedInputs.value = '';
    return;
  }
  caseName.value = chosen.name;
  chainMode.value = chosen.chainMode ?? 'full_chain';
  keyword.value = chosen.keyword ?? '';
  bookUrlInput.value = chosen.bookUrl ?? '';
  expectedTitle.value = chosen.assertions?.expectedBookTitle ?? '';
  expectedSnippet.value = chosen.assertions?.expectedContentSnippet ?? '';
  expectedContinuationSnippet.value = chosen.assertions?.expectedContinuationSnippet ?? '';
  forbiddenNextChapterSnippet.value = chosen.assertions?.forbiddenNextChapterSnippet ?? '';
  expectedMinPages.value = chosen.assertions?.expectedMinContentPages ?? '';
  for (const { key } of additionalAssertions) extraAssertionValues.value[key] = chosen.assertions?.[key] ?? '';
  loadedInputs.value = JSON.stringify(readChainInputs());
}

function selectTestCase() {
  loadSelectedCase();
  selectedChainRuleSetId.value = '';
}

async function refreshTestCases() {
  busy.value = true;
  actionError.value = '';
  try {
    const cases = await listTestCases(props.projectId);
    if (unmounted) return;
    testCases.value = cases;
    if (selectedCaseId.value) {
      if (!selectedCase.value) selectedCaseId.value = '';
      loadSelectedCase();
    }
  } catch (err) {
    if (!unmounted) actionError.value = err instanceof ApiClientError ? `${err.code}: ${err.message}` : String(err);
  } finally {
    if (!unmounted) busy.value = false;
  }
}

async function saveTestCase(existing?: TestCaseResponse) {
  busy.value = true;
  actionError.value = '';
  actionNotice.value = '';
  try {
    const payload = { ...readChainInputs(), name: caseName.value.trim() };
    const saved = existing
      ? await updateTestCase(props.projectId, existing.caseId, { ...payload, expectedRevision: existing.revision })
      : await createTestCase(props.projectId, payload);
    if (unmounted) return;
    testCases.value = [saved, ...testCases.value.filter((item) => item.caseId !== saved.caseId)];
    selectedCaseId.value = saved.caseId;
    loadSelectedCase();
    actionNotice.value = `已保存用例「${saved.name}」。`;
  } catch (err) {
    if (!unmounted) actionError.value = err instanceof ApiClientError ? `${err.code}: ${err.message}` : String(err);
  } finally {
    if (!unmounted) busy.value = false;
  }
}

async function removeTestCase(chosen: TestCaseResponse) {
  if (!window.confirm(`删除用例「${chosen.name}」？已有联测报告会保留。`)) return;
  busy.value = true;
  actionError.value = '';
  actionNotice.value = '';
  try {
    await deleteTestCase(props.projectId, chosen.caseId);
    if (unmounted) return;
    testCases.value = testCases.value.filter((item) => item.caseId !== chosen.caseId);
    selectedCaseId.value = '';
    loadSelectedCase();
    actionNotice.value = `已删除用例「${chosen.name}」。`;
  } catch (err) {
    if (!unmounted) actionError.value = err instanceof ApiClientError ? `${err.code}: ${err.message}` : String(err);
  } finally {
    if (!unmounted) busy.value = false;
  }
}

async function runChain() {
  const reqProjectId = props.projectId;
  busy.value = true;
  actionError.value = '';
  actionNotice.value = '';
  try {
    const ruleSetId = selectedChainRuleSetId.value || undefined;
    const inputs = readChainInputs();
    const saved = matchesSavedInputs.value ? selectedCase.value : undefined;
    const res = saved
      ? await runTestCase(reqProjectId, saved.caseId, { ruleSetId, expectedRevision: saved.revision })
      : await runChainTest({
        ...inputs, projectId: reqProjectId, ruleSetId,
        keyword: inputs.chainMode === 'full_chain' ? inputs.keyword || '星海' : undefined,
        bookUrl: inputs.chainMode === 'book_url' ? inputs.bookUrl || props.stageSnapshots?.detail?.pageUrl || props.initialBookUrl : undefined,
      });
    if (unmounted || props.projectId !== reqProjectId) return;
    await props.onReload();
    if (unmounted || props.projectId !== reqProjectId) return;
    viewedRunId.value = '';
    if (res.chainMode === 'book_url') {
      actionNotice.value = res.ok
        ? '书籍链接三段联测通过！（搜索未验证）'
        : '书籍链接三段联测存在错误，请查看各阶段诊断。';
    } else {
      actionNotice.value = res.ok ? '四段联测全部通过！' : '四段联测存在错误，请查看各阶段诊断。';
    }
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

<style scoped>
.chain-inputs { border: 0; padding: 0; margin: 0; min-width: 0; }
.chain-fields { display: grid; grid-template-columns: repeat(auto-fit, minmax(180px, 1fr)); gap: 8px; }
.case-controls { display: flex; flex-wrap: wrap; align-items: end; gap: 8px; margin: 6px 0; }
.case-controls label, .chain-history-select { display: grid; gap: 4px; min-width: 0; }
.chain-history-select { margin-top: 10px; }
.case-controls select, .chain-history-select select { max-width: 100%; }
</style>
