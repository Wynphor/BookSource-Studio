<template>
  <section>
    <h5>{{ title }}</h5>
    <ul v-if="changed">
      <li v-if="changes.projectFields?.length">项目字段 {{ changes.projectFields.map((key) => labels[key] ?? key).join('、') }}</li>
      <li v-if="changes.draftFields?.length">草稿规则字段 {{ changes.draftFields.join('、') }}</li>
      <li v-if="changes.addedVersions?.length">新增正式版本 {{ versions(changes.addedVersions) }}</li>
      <li v-if="changes.changedVersions?.length">正式版本内容不同 {{ versions(changes.changedVersions) }}</li>
      <li v-if="changes.missingVersions?.length">缺少正式版本 {{ versions(changes.missingVersions) }}</li>
      <li v-for="sample in changes.sampleChanges" :key="sample.version">
        v{{ sample.version }} 样本引用变化
        {{ [...sample.stages.map((stage) => labels[stage] ?? stage), ...(sample.continuationPages ? ['正文续页'] : [])].join('、') }}
      </li>
    </ul>
    <p v-else>无变化。</p>
  </section>
</template>

<script setup lang="ts">
import { computed } from 'vue';
import type { CloudPackageSyncChanges } from '../../api/cloudClient';

const props = defineProps<{ title: string; changes: CloudPackageSyncChanges }>();
const changed = computed(() => Object.values(props.changes).some((entries) => entries.length));
const labels: Record<string, string> = {
  name: '项目名称', baseUrl: '站点地址', fetchStrategy: '采集策略', currentVersionNumber: '当前版本',
  search: '搜索', detail: '详情', toc: '目录', content: '正文首页',
};
function versions(numbers: number[]) {
  return numbers.map((number) => `v${number}`).join('、');
}
</script>
