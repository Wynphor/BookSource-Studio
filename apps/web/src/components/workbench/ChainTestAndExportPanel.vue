<template>
  <div class="card" data-testid="chain-test-export-panel">
    <h3>{{ section === 'export' ? '导出书源' : section === 'all' ? '联测与导出' : '检查书源能否正常读取' }}</h3>

    <fieldset v-show="showTest" :disabled="busy" class="chain-inputs">
      <div class="chain-fields">
        <label>
          从哪里开始
          <select v-model="chainMode" style="width: 100%" data-testid="chain-mode-select">
            <option value="full_chain">从搜索开始（四段）</option>
            <option value="book_url">从书籍链接开始（三段）</option>
          </select>
        </label>
        <label>
          要测试的规则
          <select v-model="selectedChainRuleSetId" style="width: 100%" data-testid="chain-target-select">
            <option value="">当前草稿</option>
            <option v-for="v in versions" :key="v.versionId" :value="v.versionId">
              正式版本 v{{ v.version }} (绑定快照)
            </option>
          </select>
        </label>
        <label v-if="chainMode === 'full_chain'">
          搜索关键词
          <input v-model="keyword" type="text" style="width: 100%" placeholder="填写采集搜索页时用的关键词" data-testid="chain-keyword-input" />
        </label>
        <label v-else>
          书籍详情页网址
          <input
            v-model="bookUrlInput"
            type="text"
            style="width: 100%"
            placeholder="https://example.com/book/123/"
            data-testid="chain-book-url-input"
          />
        </label>
      </div>

      <details class="chain-disclosure" :open="section === 'all'">
        <summary>可选验收条件</summary>
        <div class="chain-fields">
        <label>
          预期书名
          <input v-model="expectedTitle" type="text" style="width: 100%" data-testid="chain-expected-title-input" />
        </label>
        <label>
          预期正文片段
          <input v-model="expectedSnippet" type="text" style="width: 100%" data-testid="chain-expected-snippet-input" />
        </label>
        <label>
          预期续页片段
          <input
            v-model="expectedContinuationSnippet"
            type="text"
            style="width: 100%"
            placeholder="验证正文含续页内容"
            data-testid="chain-expected-continuation-snippet-input"
          />
        </label>
        <label>
          排除下一章片段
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
          <label>
            最少目录页数
            <input v-model.number="expectedMinTocPages" type="number" min="1" step="1" style="width: 100%" data-testid="chain-min-toc-pages-input" />
          </label>
        </div>
      </details>
      </details>

      <details v-if="testCasesEnabled" class="chain-disclosure" :open="section === 'all'" data-testid="chain-test-cases">
        <summary>保存与复用联测用例</summary>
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
      </details>
    </fieldset>

    <div v-show="showTest" class="chain-actions">
      <button type="button" class="studio-primary" :disabled="busy" data-testid="run-chain-test-btn" @click="runChain">
        {{ chainMode === 'book_url' ? '运行三段联测（搜索未验证）' : '运行四段联测' }}{{ matchesSavedInputs ? ' · 已保存用例' : '' }}
      </button>
    </div>
    <fieldset v-show="showExport" class="chain-inputs" :disabled="busy">
      <div class="chain-fields export-fields">
        <label>
          阅读器
          <select v-model="selectedAdapterKey" data-testid="export-adapter-select">
            <option v-for="opt in adapterOptions" :key="opt.key" :value="opt.key">{{ opt.label }}</option>
          </select>
        </label>
        <label v-if="versions.length">
          要导出的规则
          <select v-model="selectedVersionId" data-testid="export-version-select">
            <option :value="null">当前草稿</option>
            <option v-for="version in versions" :key="version.versionId" :value="version.versionId">正式版本 v{{ version.version }}</option>
          </select>
        </label>
      </div>
      <p v-if="!versions.length" class="chain-muted">将使用当前草稿生成文件。</p>
      <div class="chain-actions">
        <button type="button" class="studio-primary" data-testid="export-legado-btn" @click="runExport">
          生成书源文件
        </button>
        <button type="button" data-testid="check-adapter-btn" @click="runAdapterCheck">检查格式兼容性</button>
        <button type="button" data-testid="save-version-btn" @click="saveImmutableVersion">保存为正式版本</button>
      </div>
    </fieldset>

    <div v-if="adapterCheckResult" v-show="showExport" class="card" style="margin-top: 10px;" data-testid="adapter-check-box">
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

    <p v-if="actionError" role="alert" style="color: #b91c1c;" data-testid="chain-export-error">{{ actionError }}</p>
    <p v-if="actionNotice" role="status" style="color: #047857;" data-testid="chain-export-notice">{{ actionNotice }}</p>

    <div v-show="showTest">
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

      <div v-if="displayedRun" ref="reportPanel" tabindex="-1" class="card chain-report"
        :data-result="displayedRun.ok ? 'passed' : 'failed'" data-testid="latest-test-run-box">
        <div class="report-header">
          <div>
            <h4>{{ viewedRunId ? '历史联测报告' : '最新联测报告' }}</h4>
            <p class="chain-muted">
              <span data-testid="latest-test-run-target">{{ displayedRun.targetKind === 'version' ? `正式版本 v${displayedRun.targetVersionNumber ?? '?'}` : '当前草稿' }}</span>
              <span v-if="displayedRun.testCase" data-testid="test-run-case-name"> · 用例 {{ displayedRun.testCase.name }}</span>
              <span v-if="displayedRun.chainMode === 'full_chain' && displayedRun.keyword"> · 搜索「<span data-testid="latest-test-run-keyword">{{ displayedRun.keyword }}</span>」</span>
            </p>
          </div>
          <strong class="run-outcome" data-testid="latest-test-run-ok">
            {{
              displayedRun.chainMode === 'book_url'
                ? (displayedRun.ok ? '三段通过（搜索未验证）' : '三段失败（搜索未验证）')
                : (displayedRun.ok ? '四段通过' : '失败')
            }}
          </strong>
        </div>
        <p class="report-coverage" data-testid="latest-test-run-content-scope">{{ formatContentScope(displayedRun) }}</p>
        <p v-if="tocScopeSummary" class="report-coverage" data-testid="latest-test-run-toc-scope">{{ tocScopeSummary }}</p>
        <p v-if="displayedRun.isStale" class="report-stale">样本或规则已变动，请重新联测。</p>
        <ul class="report-stages" aria-label="各页面联测结果">
          <li v-for="stage in reportStages" :key="stage.key" :data-outcome="stageOutcome(displayedRun, stage.key)">
            <strong>{{ stage.label }}</strong>
            <span :data-testid="`chain-stage-overview-${stage.key}`">{{ outcomeLabels[stageOutcome(displayedRun, stage.key)] }}</span>
          </li>
        </ul>
        <p v-if="reportError" class="report-error" data-testid="chain-primary-diagnostic">{{ reportError }}</p>
        <ul v-if="readerRetestNotes.length" class="report-stale" data-testid="chain-reader-retest-notes">
          <li v-for="message in readerRetestNotes" :key="message">{{ message }}</li>
        </ul>
        <div v-if="unmatchedOptionalFields.length" class="report-stale" data-testid="chain-unmatched-optional-fields">
          样本未提取到已配置的字段：{{ unmatchedOptionalFields.join('、') }}。这些字段可能在阅读器里显示为空。
        </div>
        <div v-if="!displayedRun.ok" class="report-actions">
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
        </div>
        <details class="chain-disclosure" :open="section === 'all' || !displayedRun.ok" :key="displayedRun.runId" data-testid="chain-report-details">
          <summary>查看联测明细</summary>
          <div class="report-context">
            <span data-testid="latest-test-run-mode">{{ displayedRun.chainMode === 'book_url' ? '书籍链接三段（详情 → 目录 → 正文）' : '搜索四段（搜索 → 详情 → 目录 → 正文）' }}</span>
            <span data-testid="latest-test-run-stale">{{ displayedRun.targetKind === 'version' ? '不可变版本绑定快照测试' : displayedRun.isStale ? `已过期 (${(displayedRun.staleReasons ?? []).join(', ')})` : '与当前草稿同步' }}</span>
            <span>耗时 {{ displayedRun.durationMs }} ms</span>
          </div>
          <div v-if="displayedRun.chainMode === 'book_url'" data-testid="latest-test-run-book-url">
            入口书籍链接：<code>{{ displayedRun.entryBookUrl || '未知' }}</code> ·
            <span data-testid="latest-test-run-stage-summary">
              已验证：<code>{{ (displayedRun.verifiedStages ?? []).join(', ') || '无' }}</code> ·
              未验证：<code>{{ (displayedRun.unverifiedStages ?? ['search']).join(', ') }}</code>
            </span>
          </div>
          <div v-else>
            检索地址：<code>{{ displayedRun.renderedSearchUrl }}</code>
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
              v-for="{ key: stageKey, label } in reportStages"
              :key="stageKey"
              class="card"
              style="margin-bottom: 0;"
              :data-testid="`chain-stage-result-${stageKey}`"
            >
              <template v-if="displayedRun.stages?.[stageKey]">
                <div><strong>{{ label }}</strong>: {{ displayedRun.stages[stageKey]!.ok ? '通过' : '失败' }}</div>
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
                  v-if="stageKey === 'toc' && displayedRun.stages[stageKey]!.tocPagination"
                  style="margin-top: 4px; font-size: 0.9em;"
                  data-testid="toc-pagination-summary"
                >
                  <div>
                    目录分页：<code>{{ displayedRun.stages[stageKey]!.tocPagination!.verificationScope }}</code> ·
                    已合并 {{ displayedRun.stages[stageKey]!.tocPagination!.pagesMerged }} 页 ·
                    去重后 {{ displayedRun.stages[stageKey]!.tocPagination!.totalUniqueChapters }} 章（去重 {{ displayedRun.stages[stageKey]!.tocPagination!.duplicateChaptersRemoved }}）·
                    停止：<code>{{ displayedRun.stages[stageKey]!.tocPagination!.stopReason }}</code>
                  </div>
                  <div v-if="displayedRun.stages[stageKey]!.tocPagination!.verifiedChapterUrl" data-testid="toc-verified-chapter">
                    联测正文章节：第 {{ displayedRun.stages[stageKey]!.tocPagination!.verifiedChapterPageIndex ?? 1 }} 页 ·
                    {{ displayedRun.stages[stageKey]!.tocPagination!.verifiedChapterTitle || '未命名章节' }}
                    (<code>{{ displayedRun.stages[stageKey]!.tocPagination!.verifiedChapterUrl }}</code>)
                  </div>
                  <div v-if="displayedRun.stages[stageKey]!.tocPagination!.missingNextUrl">
                    缺失目录续页：<code>{{ displayedRun.stages[stageKey]!.tocPagination!.missingNextUrl }}</code>
                  </div>
                  <ol
                    v-if="(displayedRun.stages[stageKey]!.tocPagination!.pages ?? []).length > 0"
                    style="margin: 4px 0 0 18px; padding: 0;"
                    data-testid="toc-pagination-trace-list"
                  >
                    <li
                      v-for="tp in displayedRun.stages[stageKey]!.tocPagination!.pages"
                      :key="`${tp.pageIndex}-${tp.pageUrl}`"
                    >
                      第 {{ tp.pageIndex }} 页 [{{ tp.status }}] <code>{{ tp.pageUrl }}</code>
                      <span v-if="tp.rawChapterCount > 0">
                        （抓取 {{ tp.rawChapterCount }} / 新增 {{ tp.addedChapterCount }} / 去重 {{ tp.duplicateChapterCount }}）
                      </span>
                      <span v-if="tp.stopReason"> · <code>{{ tp.stopReason }}</code></span>
                    </li>
                  </ol>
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
                <strong>{{ label }}</strong>: 未验证（从书籍链接开始）
              </div>
              <div v-else>{{ label }}：未执行</div>
            </div>
          </div>
          <ul v-if="(displayedRun.diagnostics ?? []).length > 0" data-testid="chain-diagnostics-list">
            <li v-for="(d, idx) in (displayedRun.diagnostics ?? [])" :key="idx">
              [{{ d.severity }}] <code>{{ d.fieldPath }}</code> — {{ d.code }}: {{ d.message }}
            </li>
          </ul>
        </details>
        <details v-if="otherFailedRuns.length > 0" class="chain-disclosure" :open="section === 'all'" data-testid="historical-failed-test-runs">
          <summary>其他失败记录（{{ otherFailedRuns.length }}）</summary>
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
        </details>
      </div>

    </div>
    <section v-if="latestExport" v-show="showExport" ref="downloadPanel" tabindex="-1"
      class="export-download" data-testid="export-output-box">
      <div class="report-header">
        <div>
          <h4>最近生成的书源</h4>
          <p>{{ exportedReaderLabel }} · {{ exportedRuleLabel }}</p>
          <p class="chain-muted export-filename">{{ latestExport.filename }}</p>
        </div>
        <a
          v-if="downloadHref" class="studio-button studio-primary"
          :href="downloadHref"
          :download="latestExport.filename"
          data-testid="download-legado-json-link"
        >
          下载书源 JSON
        </a>
      </div>
      <details v-if="latestExport.warnings?.length" :open="section === 'all'" class="export-warnings">
        <summary>兼容性提醒（{{ latestExport.warnings.length }}）</summary>
        <ul>
          <li v-for="(warning, idx) in latestExport.warnings" :key="idx">{{ warning.message }}</li>
        </ul>
      </details>
      <details :open="section === 'all'">
        <summary>查看文件详情</summary>
        <p class="chain-muted">SHA-256 <code>{{ latestExport.sha256 }}</code></p>
        <pre data-testid="export-json-preview" style="max-height: 220px; overflow: auto;">{{ latestExport.content }}</pre>
      </details>
      <LegadoImportLinks
        v-if="latestExport.adapterId === 'legado-3'"
        :key="latestExport.exportId"
        :sha256="latestExport.sha256"
        :byte-size="exportByteSize"
      />
    </section>

    <details v-show="showExport" class="chain-disclosure" :open="section === 'all'" data-testid="versions-history-box">
      <summary>正式版本历史（{{ versions.length }}）</summary>
      <p v-if="versions.length === 0">尚未保存正式版本。</p>
      <ul v-else>
        <li v-for="v in versions" :key="v.versionId" :data-testid="`version-item-v${v.version}`" style="margin-bottom: 4px;">
          <label>
            <input type="radio" :name="`exportVersion-${projectId}`" :value="v.versionId" v-model="selectedVersionId" />
            <strong>v{{ v.version }}</strong> ({{ v.origin }}) · 不可变 ·
            快照数：{{ Object.keys(v.sampleRefs ?? {}).length }} ·
            <span v-if="(v.contentPageRefs ?? []).length > 0">续页：{{ (v.contentPageRefs ?? []).length }} 页 · </span>
            <span v-if="(v.tocPageRefs ?? []).length > 0">目录续页：{{ (v.tocPageRefs ?? []).length }} 页 · </span>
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
    </details>

  </div>
</template>

<script setup lang="ts">
import { computed, nextTick, onBeforeUnmount, onMounted, ref, watch } from 'vue';
import LegadoImportLinks from './LegadoImportLinks.vue';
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
  draftSpec: Record<string, unknown>;
  currentVersionId: string | null;
  versions: RuleVersionSummary[];
  latestTestRun: TestRunResponse | null;
  testRuns?: TestRunResponse[];
  testCasesEnabled?: boolean;
  exports: ExportRecordResponse[];
  adapters?: AdapterCapabilities[];
  stageSnapshots?: Record<string, StageSnapshotSummary>;
  initialBookUrl?: string;
  section: 'all' | 'test' | 'export';
  onReload: () => Promise<void>;
}>();
const showTest = computed(() => props.section !== 'export');
const showExport = computed(() => props.section !== 'test');
watch(() => props.section, () => {
  actionError.value = '';
  actionNotice.value = '';
});

const viewedRunId = ref('');
const olderRuns = computed(() => (props.testRuns ?? []).filter((run) => run.runId !== props.latestTestRun?.runId));
const displayedRun = computed(() => olderRuns.value.find((run) => run.runId === viewedRunId.value) ?? props.latestTestRun);
const otherFailedRuns = computed(() => (props.testRuns ?? []).filter((run) => !run.ok && run.runId !== displayedRun.value?.runId));

const reportStages = [
  { key: 'search', label: '搜索页' },
  { key: 'detail', label: '详情页' },
  { key: 'toc', label: '目录页' },
  { key: 'content', label: '正文页' },
] as const;
const outcomeLabels = {
  PASSED: '通过',
  FAILED: '失败',
  UNVERIFIED: '未验证',
  NOT_EXECUTED: '未执行',
} as const;

function stageOutcome(run: TestRunResponse, key: typeof reportStages[number]['key']): keyof typeof outcomeLabels {
  const result = run.stages?.[key];
  return run.stageStatuses?.[key] ?? (result ? (result.ok ? 'PASSED' : 'FAILED') : 'NOT_EXECUTED');
}

const reportError = computed(() => {
  const run = displayedRun.value;
  if (!run || run.ok) return '';
  const direct = run.diagnostics?.find((item) => item.severity === 'error');
  if (direct) return direct.message;
  return reportStages
    .flatMap(({ key }) => run.stages?.[key]?.diagnostics ?? [])
    .find((item) => item.severity === 'error')?.message ?? '';
});

const fieldLabels: Record<string, string> = {
  'search.author': '搜索结果作者',
  'detail.author': '详情作者',
  'detail.description': '详情简介',
  'detail.coverUrl': '封面',
  'detail.tocUrl': '目录链接',
};
const unmatchedOptionalFields = computed(() =>
  [...new Set(reportStages.flatMap(({ key }) => displayedRun.value?.stages?.[key]?.diagnostics ?? [])
    .filter((item) => item.code === 'OPTIONAL_FIELD_UNMATCHED')
    .map((item) => fieldLabels[item.fieldPath] ?? item.fieldPath))],
);
const readerRetestNotes = computed(() =>
  [...new Set(reportStages.flatMap(({ key }) => displayedRun.value?.stages?.[key]?.diagnostics ?? [])
    .filter((item) => ['DYNAMIC_SAMPLE_REPLAY_ONLY', 'READER_LOGIN_REPLAY_ONLY', 'TOC_NEXT_PAGE_NOT_REPLAYED'].includes(item.code))
    .map((item) => item.message))],
);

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
const keyword = ref(props.latestTestRun?.keyword ?? '');
const bookUrlInput = ref(props.stageSnapshots?.detail?.pageUrl || props.initialBookUrl || '');
const expectedTitle = ref('');
const expectedSnippet = ref('');
const expectedContinuationSnippet = ref('');
const forbiddenNextChapterSnippet = ref('');
const expectedMinPages = ref<number | ''>('');
const expectedMinTocPages = ref<number | ''>('');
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
const exportRuleSelection = computed(() => selectedVersionId.value
  ? { versionId: selectedVersionId.value }
  : { spec: props.draftSpec });
const selectedAdapterKey = ref<string>('legado-3::3.26101819');
const adapterCheckResult = ref<AdapterCheckResult | null>(null);
const busy = ref(false);
const actionError = ref('');
const actionNotice = ref('');
const lastExport = ref<ExportRecordResponse | null>(null);
const downloadHref = ref('');
const reportPanel = ref<HTMLElement | null>(null);
const downloadPanel = ref<HTMLElement | null>(null);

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
const exportByteSize = computed(() => new TextEncoder().encode(latestExport.value?.content ?? '').byteLength);

const exportedReaderLabel = computed(() => {
  const record = latestExport.value;
  if (!record) return '';
  return adapterOptions.value.find((item) =>
    item.adapterId === record.adapterId && item.targetVersion === record.targetVersion,
  )?.label ?? `${record.adapterId} (${record.targetVersion})`;
});

const exportedRuleLabel = computed(() => {
  const versionId = latestExport.value?.ruleSetId;
  if (!versionId) return '生成时的草稿';
  const version = props.versions.find((item) => item.versionId === versionId);
  return version ? `正式版本 v${version.version}` : '正式版本';
});

watch([selectedVersionId, selectedAdapterKey], () => {
  adapterCheckResult.value = null;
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

const tocScopeSummary = computed(() => {
  const run = displayedRun.value;
  const tp = run?.stages?.toc?.tocPagination;
  if (!tp) return '';
  if (tp.verificationScope === 'MULTI_PAGE_VERIFIED') {
    const chPage = tp.verifiedChapterPageIndex ? `，已验证第 ${tp.verifiedChapterPageIndex} 页章节` : '';
    return `多页目录已合并验证（共 ${tp.pagesMerged} 页，${tp.totalUniqueChapters} 章，去重 ${tp.duplicateChaptersRemoved}${chPage}）`;
  }
  if (tp.verificationScope === 'MULTI_PAGE_PENDING') {
    return `目录仅验证当前 ${tp.pagesMerged} 页（${tp.totalUniqueChapters} 章），存在未采集的下一页`;
  }
  if (tp.verificationScope === 'SINGLE_PAGE_SAMPLE') {
    return `目录单页验证通过（${tp.totalUniqueChapters} 章，无下一页）`;
  }
  return `目录翻页验证失败（${tp.stopReason}）`;
});

function readChainInputs(): Pick<RunChainTestRequest, 'chainMode' | 'keyword' | 'bookUrl' | 'assertions'> {
  const assertions: ChainAssertions = {};
  if (expectedTitle.value.trim()) assertions.expectedBookTitle = expectedTitle.value.trim();
  if (expectedSnippet.value.trim()) assertions.expectedContentSnippet = expectedSnippet.value.trim();
  if (expectedContinuationSnippet.value.trim()) assertions.expectedContinuationSnippet = expectedContinuationSnippet.value.trim();
  if (forbiddenNextChapterSnippet.value.trim()) assertions.forbiddenNextChapterSnippet = forbiddenNextChapterSnippet.value.trim();
  if (typeof expectedMinPages.value === 'number') assertions.expectedMinContentPages = expectedMinPages.value;
  if (typeof expectedMinTocPages.value === 'number') assertions.expectedMinTocPages = expectedMinTocPages.value;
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
  expectedMinTocPages.value = chosen.assertions?.expectedMinTocPages ?? '';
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
    if (inputs.chainMode === 'full_chain' && !inputs.keyword) {
      actionError.value = '请填写采集搜索页时使用的关键词。';
      return;
    }
    const saved = matchesSavedInputs.value ? selectedCase.value : undefined;
    const res = saved
      ? await runTestCase(reqProjectId, saved.caseId, { ruleSetId, expectedRevision: saved.revision })
      : await runChainTest({
        ...inputs, projectId: reqProjectId, ruleSetId,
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
    await nextTick();
    if (props.section === 'test') reportPanel.value?.focus();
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
      ...exportRuleSelection.value,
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
  const selection = exportRuleSelection.value;
  busy.value = true;
  actionError.value = '';
  actionNotice.value = '';
  try {
    const checkRes = await checkAdapter(opt.adapterId, {
      sourceId: props.sourceId,
      ...selection,
      targetVersion: opt.targetVersion,
    });
    if (unmounted || props.projectId !== reqProjectId) return;
    adapterCheckResult.value = checkRes;

    const exp = await exportSource(props.sourceId, {
      ...selection,
      adapterId: opt.adapterId,
      targetVersion: opt.targetVersion,
    });
    if (unmounted || props.projectId !== reqProjectId) return;
    lastExport.value = exp;
    await props.onReload();
    if (unmounted || props.projectId !== reqProjectId) return;
    actionNotice.value = `已生成 ${opt.label} 导出：${exp.filename}`;
    await nextTick();
    if (props.section === 'export') downloadPanel.value?.focus();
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
.chain-report { margin-top: 10px; overflow-wrap: anywhere; }
.chain-fields { display: grid; grid-template-columns: repeat(auto-fit, minmax(180px, 1fr)); gap: 8px; }
.export-fields { grid-template-columns: repeat(auto-fit, minmax(min(230px, 100%), 1fr)); max-width: 680px; gap: 12px; }
.chain-actions { display: flex; flex-wrap: wrap; gap: 10px; margin-top: 16px; align-items: end; }
.chain-actions label, .chain-fields label { display: grid; gap: 6px; }
.chain-disclosure { margin-top: 14px; padding: 12px; background: #f6f8fc; border: 1px solid #dfe6f0; border-radius: 10px; }
.chain-disclosure[open] > summary { margin-bottom: 12px; }
.chain-muted { color: #516079; font-size: .88rem; margin: 4px 0 0; }
.report-header { display: flex; justify-content: space-between; align-items: start; gap: 12px; flex-wrap: wrap; }
.report-header h4 { font-size: 1.08rem; margin: 0; }
.run-outcome { border-radius: 20px; background: #edf2f8; color: #334155; padding: 4px 11px; }
.chain-report[data-result='passed'] .run-outcome { background: #e8f5ee; color: #0b6043; }
.chain-report[data-result='failed'] .run-outcome { background: #fbecee; color: #9d2630; }
.report-coverage { margin: 10px 0; font-size: .9rem; }
.report-stale { color: #784a0f; background: #fffaed; padding: 8px 12px; border-radius: 7px; }
.report-error { color: #9d2630; background: #fbecee; padding: 8px 12px; border-radius: 7px; }
.report-stages { display: grid; grid-template-columns: repeat(4, minmax(0, 1fr)); gap: 8px; list-style: none; padding: 0; margin: 12px 0; }
.report-stages li { display: flex; justify-content: space-between; flex-wrap: wrap; gap: 4px 10px; padding: 8px 10px; border: 1px solid #dce4ee; border-radius: 8px; background: #f8fafd; font-size: .88rem; }
.report-stages li span { color: #516079; }
.report-stages [data-outcome='PASSED'] span { color: #0b6043; }
.report-stages [data-outcome='FAILED'] span { color: #9d2630; font-weight: 650; }
.report-context, .report-actions { display: flex; flex-wrap: wrap; gap: 6px 12px; }
.report-context { color: #516079; font-size: .85rem; margin-bottom: 8px; }
.export-download { margin-top: 14px; padding: 16px; border: 1px solid #b9d3f3; border-radius: 10px; background: #f0f6ff; overflow-wrap: anywhere; }
.export-download p { margin: 4px 0; }
.export-download details { margin-top: 10px; }
.export-warnings { color: #784a0f; }
.export-warnings ul { padding-left: 20px; }
.case-controls { display: flex; flex-wrap: wrap; align-items: end; gap: 8px; margin: 6px 0; }
.case-controls label, .chain-history-select { display: grid; gap: 4px; min-width: 0; }
.chain-history-select { margin-top: 10px; }
.case-controls select, .chain-history-select select { max-width: 100%; }
@media (max-width: 560px) {
  .report-stages { grid-template-columns: repeat(2, minmax(0, 1fr)); }
}
</style>
