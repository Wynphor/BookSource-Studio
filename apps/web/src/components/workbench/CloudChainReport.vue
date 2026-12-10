<template>
  <div data-testid="cloud-chain-report" class="chain-report">
    <p><strong>{{ report.ok ? '联测通过' : '联测未通过' }}</strong> · 关键词 {{ report.keyword }} · {{ report.durationMs }} ms</p>
    <p v-if="verificationScope" data-testid="cloud-report-pagination">
      正文验证范围 <strong>{{ scopeLabels[verificationScope] }}</strong>
      <span v-if="pagination"> · 合并 {{ pagination.pagesMerged }} 页 · {{ pagination.stopReason }}</span>
      <span v-if="pagination?.missingNextUrl"> · 缺少续页 {{ pagination.missingNextUrl }}</span>
    </p>
    <details v-if="pagination?.pages?.length">
      <summary>查看正文页验证记录</summary>
      <ol>
        <li v-for="page in pagination.pages" :key="page.pageIndex">
          {{ page.pageUrl }} · {{ pageStatusLabels[page.status] }}<span v-if="page.errorMessage"> · {{ page.errorMessage }}</span>
        </li>
      </ol>
    </details>
    <ul v-if="generalDiagnostics.length" data-testid="cloud-report-diagnostics">
      <li v-for="diagnostic in generalDiagnostics" :key="diagnosticKey(diagnostic)">
        <code>{{ diagnostic.code }}</code> {{ diagnostic.fieldPath }} · {{ diagnostic.message }}
      </li>
    </ul>
    <div class="report-stages">
      <section v-for="(label, stage) in stages" :key="stage" :data-testid="`cloud-report-stage-${stage}`">
        <strong>{{ label }}</strong>
        <template v-if="report.stages[stage]">
          <p>{{ report.stages[stage]!.ok ? '通过' : '失败' }} · {{ report.stages[stage]!.matchCount }} 个匹配</p>
          <p v-if="report.stages[stage]!.missingFields.length">缺少字段 {{ report.stages[stage]!.missingFields.join('、') }}</p>
          <ul v-if="report.stages[stage]!.diagnostics.length">
            <li v-for="diagnostic in report.stages[stage]!.diagnostics" :key="diagnosticKey(diagnostic)">
              <code>{{ diagnostic.code }}</code> {{ diagnostic.fieldPath }} · {{ diagnostic.message }}
            </li>
          </ul>
          <details v-if="report.stages[stage]!.extracted">
            <summary>查看提取结果</summary>
            <pre>{{ JSON.stringify(report.stages[stage]!.extracted, null, 2) }}</pre>
          </details>
        </template>
        <p v-else>未执行</p>
      </section>
    </div>
  </div>
</template>

<script setup lang="ts">
import { computed } from 'vue';
import type { CloudTestRun } from '../../api/cloudClient';

const props = defineProps<{ report: CloudTestRun; stages: Record<'search' | 'detail' | 'toc' | 'content', string> }>();
type Diagnostic = CloudTestRun['diagnostics'][number];
const scopeLabels = {
  FIRST_PAGE_SAMPLE: '首份正文样本通过',
  FULL_CHAPTER_PENDING: '整章待验证',
  FULL_CHAPTER_VERIFIED: '整章已验证',
  FAILED: '正文验证失败',
};
const pageStatusLabels = { merged: '已合并', stopped: '已停止', failed: '失败', missing: '缺失' };
const pagination = computed(() => props.report.stages.content?.pagination);
const verificationScope = computed(() => props.report.contentVerificationScope ?? pagination.value?.verificationScope);

function diagnosticKey(item: Diagnostic) {
  return JSON.stringify([item.code, item.fieldPath, item.message]);
}

const generalDiagnostics = computed(() => {
  const stageKeys = new Set(Object.values(props.report.stages).flatMap((stage) => stage.diagnostics.map(diagnosticKey)));
  return props.report.diagnostics.filter((item) => !stageKeys.has(diagnosticKey(item)));
});
</script>

<style scoped>
.chain-report { overflow-wrap: anywhere; }
.report-stages { display: grid; grid-template-columns: repeat(auto-fit, minmax(12rem, 1fr)); gap: 0.75rem; margin-top: 0.75rem; }
.report-stages section { border: 1px solid #e2e8f0; border-radius: 6px; padding: 0.55rem; min-width: 0; }
pre { white-space: pre-wrap; max-height: 15rem; overflow-y: auto; }
</style>
