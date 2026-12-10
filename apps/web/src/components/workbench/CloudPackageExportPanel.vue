<template>
  <section class="card package-export" data-testid="cloud-package-export">
    <details>
      <summary>导出云端项目包</summary>
      <p>默认导出项目元数据、草稿和正式规则版本。需要离线回放时，请选择相关阶段样本和正文续页。</p>
      <details @toggle="loadSamplesOnOpen">
        <summary>选择样本及续页（可选）</summary>
        <p v-if="loadingSamples" role="status">正在读取可选样本…</p>
        <p v-if="sampleError" role="alert">{{ sampleError }}</p>
        <button v-if="sampleError" type="button" @click="loadSamples">重试读取样本</button>
        <p v-else-if="samples?.length === 0">项目暂无可选样本。</p>
        <ul v-if="samples?.length" class="sample-list">
          <li v-for="sample in samples" :key="sample.snapshotId">
            <label>
              <input v-model="selected" type="checkbox" :value="sample.snapshotId" :disabled="preparing"
                data-testid="cloud-package-sample-choice" @change="prepared = undefined" />
              {{ stageLabels[sample.stage] }} · {{ sample.requestedUrl || sample.pageUrl }} · {{ sample.byteSize }} 字节
            </label>
            <small>{{ usage.get(sample.snapshotId)?.join('、') ?? '未绑定正式版本' }}</small>
          </li>
        </ul>
      </details>
      <button type="button" :disabled="preparing" data-testid="cloud-package-prepare" @click="prepare">
        {{ preparing ? '正在生成…' : '生成项目包' }}
      </button>
      <p v-if="error" role="alert" data-testid="cloud-package-export-error">{{ error }}</p>
      <section v-if="prepared" data-testid="cloud-package-export-preview">
        <h4>实际导出范围</h4>
        <CloudPackageScope :project-package="prepared" :diagnostics="prepared.exportDiagnostics ?? []" />
        <p v-if="!prepared.baseUrl.toLowerCase().startsWith('https://')" role="status">
          本地恢复要求 HTTPS 站点地址。如需本地恢复，请先在云端项目中将站点地址更新为 HTTPS，再生成项目包。
        </p>
        <button type="button" data-testid="cloud-package-download" @click="download">下载 ProjectPackageV1</button>
      </section>
    </details>
  </section>
</template>

<script setup lang="ts">
import { computed, onBeforeUnmount, ref, shallowRef } from 'vue';
import type { CloudClient, CloudProjectDetail, CloudProjectPackage, CloudSnapshot } from '../../api/cloudClient';
import CloudPackageScope from './CloudPackageScope.vue';

const props = defineProps<{ client: CloudClient; project: CloudProjectDetail }>();
const projectId = props.project.project.projectId;
const lifetime = new AbortController();
onBeforeUnmount(() => lifetime.abort());
const samples = shallowRef<CloudSnapshot[]>();
const selected = ref<string[]>([]);
const loadingSamples = ref(false);
const preparing = ref(false);
const sampleError = ref('');
const error = ref('');
const prepared = shallowRef<CloudProjectPackage>();
const stageLabels = { search: '搜索', detail: '详情', toc: '目录', content: '正文' };

const usage = computed(() => {
  const labels = new Map<string, string[]>();
  function add(id: string, label: string) {
    const entries = labels.get(id) ?? [];
    entries.push(label);
    labels.set(id, entries);
  }
  for (const version of props.project.versions ?? []) {
    for (const snapshot of Object.values(version.sampleRefs ?? {})) {
      add(snapshot.snapshotId, `v${version.version} ${stageLabels[snapshot.stage]}阶段`);
    }
    version.contentPageRefs?.forEach((snapshot, index) => {
      add(snapshot.snapshotId, `v${version.version} 正文续页 ${index + 2}`);
    });
  }
  return labels;
});

function loadSamplesOnOpen(event: Event) {
  if ((event.currentTarget as HTMLDetailsElement).open && !samples.value) void loadSamples();
}

function message(failure: unknown) {
  return failure instanceof Error ? failure.message : '云端导出失败，请重试。';
}

async function loadSamples() {
  if (loadingSamples.value) return;
  loadingSamples.value = true;
  sampleError.value = '';
  try {
    const result = await props.client.listPackageSamples(projectId, lifetime.signal);
    if (!lifetime.signal.aborted) samples.value = result;
  } catch (failure) {
    if (!lifetime.signal.aborted) sampleError.value = message(failure);
  } finally {
    if (!lifetime.signal.aborted) loadingSamples.value = false;
  }
}

async function prepare() {
  if (preparing.value) return;
  preparing.value = true;
  error.value = '';
  prepared.value = undefined;
  try {
    const snapshotIds = [...selected.value];
    const result = await props.client.exportPackage(projectId, {
      includeSamples: snapshotIds.length > 0, snapshotIds,
    }, lifetime.signal);
    if (lifetime.signal.aborted) return;
    const restoreBytes = new TextEncoder().encode(JSON.stringify({ package: result })).byteLength;
    // Keep space for the local confirm request's token and target ID.
    if (restoreBytes + 4096 > 16 * 1024 * 1024) {
      throw new Error('项目包超过本地恢复的 16 MiB 限制。请减少所选样本后重新生成。');
    }
    prepared.value = result;
  } catch (failure) {
    if (!lifetime.signal.aborted) error.value = message(failure);
  } finally {
    if (!lifetime.signal.aborted) preparing.value = false;
  }
}

function download() {
  if (!prepared.value) return;
  const url = URL.createObjectURL(new Blob([JSON.stringify(prepared.value)], { type: 'application/json' }));
  const link = document.createElement('a');
  link.href = url;
  link.download = `booksource-project-package-${projectId}.json`;
  link.click();
  window.setTimeout(() => URL.revokeObjectURL(url), 1000);
}
</script>

<style scoped>
summary { cursor: pointer; font-weight: 600; }
button { margin-top: 0.6rem; }
.sample-list { list-style: none; max-height: 16rem; overflow: auto; padding: 0; }
.sample-list li { margin-bottom: 0.45rem; overflow-wrap: anywhere; }
.sample-list small { display: block; margin-left: 1.45rem; }
[role="alert"] { color: #b91c1c; }
</style>
