<template>
  <section class="backup-scope" :data-testid="testId" aria-label="备份范围">
    <p>
      <strong>{{ scope.projectName }}</strong> · {{ scope.baseUrl }} ·
      {{ scope.versions.length }} 个正式版本 · {{ scope.sampleCount }} 个样本
    </p>
    <p v-if="scope.entryBookUrl">书籍入口 <code>{{ scope.entryBookUrl }}</code></p>
    <p v-if="scope.draftStatus === 'MISSING'">包中无草稿，恢复时使用当前正式规则或新建默认草稿。</p>
    <p v-if="scope.draftStatus === 'INVALID'">草稿将保留，修正规则后才能联测。{{ scope.draftDiagnostics.join('、') }}</p>
    <div class="scope-table">
      <table>
        <thead>
          <tr><th>规则</th><th>包含阶段</th><th>缺少阶段</th><th>正文续页</th><th>离线回放</th></tr>
        </thead>
        <tbody>
          <tr v-for="row in [scope.draft, ...scope.versions]" :key="row.version ?? 'draft'">
            <th scope="row">
              {{ row.version == null ? '草稿' : `v${row.version}` }}
              <span v-if="row.version != null && row.version === scope.currentVersionNumber">（当前）</span>
            </th>
            <td>{{ row.includedStages.map(stageLabel).join('、') || '无' }}</td>
            <td>{{ row.missingStages.map(stageLabel).join('、') || '无' }}</td>
            <td>{{ row.includedContentPages }} 页<span v-if="row.omittedContentPages">，省略 {{ row.omittedContentPages }} 页</span></td>
            <td>
              {{ replayLabels[row.replayScope] }}
              <p v-for="diagnostic in row.diagnostics" :key="diagnostic" class="scope-diagnostic">{{ diagnostic }}</p>
            </td>
          </tr>
        </tbody>
      </table>
    </div>
  </section>
</template>

<script setup lang="ts">
import type { ProjectBackupScope } from '../../api/client';

defineProps<{ scope: ProjectBackupScope; testId: string }>();

const stageLabels = { search: '搜索', detail: '详情', toc: '目录', content: '正文' };
const replayLabels = {
  NO_SAMPLES: '无样本，无法回放',
  PARTIAL_SAMPLES_ONLY: '仅可回放部分样本',
  SINGLE_PAGE_REPLAYABLE: '具备单页回放样本',
  FULL_CHAPTER_REPLAYABLE: '已验证整章可回放',
};

function stageLabel(stage: keyof typeof stageLabels) {
  return stageLabels[stage];
}
</script>

<style scoped>
.backup-scope { overflow-wrap: anywhere; }
.scope-table { overflow-x: auto; }
table { width: 100%; border-collapse: collapse; }
th, td { padding: 0.5rem; border-bottom: 1px solid #e2e8f0; text-align: left; vertical-align: top; }
.scope-diagnostic { margin: 0.15rem 0; font-size: 0.875rem; }
</style>
