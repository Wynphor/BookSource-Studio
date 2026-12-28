<template>
  <div data-testid="cloud-package-scope">
    <p>{{ projectPackage.projectName }} · {{ projectPackage.versions?.length ?? 0 }} 个正式版本 ·
      {{ projectPackage.samples?.length ?? 0 }} 份样本 · {{ projectPackage.draftSpec ? '含草稿规则' : '无草稿规则' }}</p>
    <p v-if="!projectPackage.samples?.length">包内没有样本，无法离线回放。</p>
    <ul v-if="projectPackage.versions?.length">
      <li v-for="version in projectPackage.versions" :key="version.version">
        v{{ version.version }} · {{ replayLabels[replayScopes ? replayScopes[version.version] : version.replayScope ?? ''] ?? '待校验' }}
        <br />
        阶段样本 {{ boundStages(version) || '无' }} · 缺少阶段 {{ missingStages(version) || '无' }}
        · 正文续页 {{ version.contentPageSnapshotRefs?.length ?? 0 }} 份 · 已知缺失续页 {{ version.omittedContentPageCount ?? 0 }} 份
      </li>
    </ul>
    <ul v-if="diagnostics.length" aria-label="回放诊断" data-testid="cloud-package-diagnostics">
      <li v-for="diagnostic in diagnostics" :key="diagnostic">{{ diagnostic }}</li>
    </ul>
  </div>
</template>

<script setup lang="ts">
import type { CloudProjectPackage } from '../../api/cloudClient';

type Version = NonNullable<CloudProjectPackage['versions']>[number];
defineProps<{
  projectPackage: CloudProjectPackage;
  replayScopes?: Record<string, string>;
  diagnostics: string[];
}>();

const stageLabels = { search: '搜索', detail: '详情', toc: '目录', content: '正文' };
const replayLabels: Record<string, string> = {
  FULL_CHAPTER_REPLAYABLE: '整章可回放',
  SINGLE_PAGE_REPLAYABLE: '单页可回放',
  PARTIAL_SAMPLES_ONLY: '仅有部分回放样本',
  NO_SAMPLES: '缺少回放样本',
};

function boundStages(version: Version) {
  return Object.entries(stageLabels).filter(([stage]) => version.stageSnapshotRefs?.[stage]).map(([, label]) => label).join('、');
}

function missingStages(version: Version) {
  return Object.entries(stageLabels).filter(([stage]) => !version.stageSnapshotRefs?.[stage]).map(([, label]) => label).join('、');
}
</script>
