<template>
  <section class="card" data-testid="snapshot-retention-panel">
    <h3>快照保留期与清理</h3>
    <div class="retention-controls">
      <label>
        当前项目保留天数
        <input v-model.number="daysInput" type="number" min="1" max="36500" step="1" placeholder="不限期"
          :disabled="busy || !loaded" data-testid="snapshot-retention-days" />
      </label>
      <button type="button" :disabled="busy || !loaded || !validDays || !isDirty"
        data-testid="save-snapshot-retention" @click="saveSettings">保存保留期</button>
    </div>
    <p>留空为不限期。快照清理由你手动确认。</p>
    <p v-if="!loaded && !busy">
      <button type="button" @click="loadSettings">重新读取设置</button>
    </p>
    <div class="retention-controls">
      <button type="button" :disabled="busy || !loaded || isDirty"
        data-testid="preview-snapshot-cleanup" @click="previewCleanup">预览清理</button>
      <button v-if="preview && (preview.eligibleCount || preview.pendingFileCount)"
        type="button" :disabled="busy || isDirty" data-testid="confirm-snapshot-cleanup" @click="confirmCleanup">
        {{ result?.pendingFileCount ? '重试清理' : '确认清理' }}
      </button>
    </div>
    <p v-if="error" role="alert">{{ error }}</p>
    <div v-if="preview && !result" data-testid="snapshot-cleanup-preview">
      <p>
        可清理 <strong>{{ preview.eligibleCount }}</strong> 份快照 · 预计释放 {{ formatBytes(preview.estimatedBytes) }}
        · 按保留期保留 {{ preview.retainedByAgeCount }} 份 · 受保护 {{ preview.protectedSnapshots.length }} 份
      </p>
      <p v-if="preview.unsafePathCount">有 {{ preview.unsafePathCount }} 份快照的文件位置无法核验，已排除。</p>
      <p v-if="preview.pendingFileCount">此前还有 {{ preview.pendingFileCount }} 个待删文件（记录大小 {{ formatBytes(preview.pendingBytes) }}）。</p>
      <details v-if="preview.protectedSnapshots.length" data-testid="snapshot-cleanup-protected">
        <summary>查看受保护快照及原因</summary>
        <ul class="protected-list">
          <li v-for="snapshot in preview.protectedSnapshots" :key="snapshot.snapshotId">
            {{ stageLabels[snapshot.stage] ?? snapshot.stage }} ·
            <code>{{ snapshot.snapshotId.slice(0, 8) }}</code> ·
            {{ new Date(snapshot.capturedAt).toLocaleString() }} ·
            {{ snapshot.reasons.map((reason) => protectionLabels[reason]).join('、') }}
          </li>
        </ul>
      </details>
    </div>
    <p v-if="result" role="status" data-testid="snapshot-cleanup-result">
      已移除 {{ result.removedSnapshotCount }} 份快照记录，释放 {{ formatBytes(result.releasedBytes) }}。
      <span v-if="result.skippedCount">跳过 {{ result.skippedCount }} 份已不符合清理条件的快照。</span>
      <span v-if="result.pendingFileCount">还有 {{ result.pendingFileCount }} 个文件待删除，可重试。</span>
    </p>
  </section>
</template>

<script setup lang="ts">
import { computed, onMounted, ref, shallowRef, watch } from 'vue';
import {
  ApiClientError,
  confirmSnapshotCleanup,
  getSnapshotRetention,
  previewSnapshotCleanup,
  saveSnapshotRetention,
  type SnapshotCleanupPreview,
  type SnapshotCleanupResult,
} from '../../api/client';

const props = defineProps<{ projectId: string }>();
const emit = defineEmits<{ cleaned: [] }>();

const daysInput = ref<number | ''>('');
const savedDays = ref<number | null>(null);
const loaded = ref(false);
const busy = ref(false);
const error = ref('');
const preview = shallowRef<SnapshotCleanupPreview>();
const result = shallowRef<SnapshotCleanupResult>();
const days = computed(() => daysInput.value === '' ? null : daysInput.value);
const isDirty = computed(() => days.value !== savedDays.value);
const validDays = computed(() => (
  days.value === null || (Number.isInteger(days.value) && days.value >= 1 && days.value <= 36500)
));

const stageLabels: Record<string, string> = { search: '搜索', detail: '详情', toc: '目录', content: '正文' };
const protectionLabels = {
  draft: '草稿绑定', versions: '正式版本绑定', testRuns: '联测历史', repairs: '修复历史', activeTasks: '任务进行中',
};

watch(daysInput, () => { preview.value = undefined; result.value = undefined; });
onMounted(loadSettings);

function formatBytes(bytes: number): string {
  if (bytes < 1024) return `${bytes} B`;
  if (bytes < 1024 * 1024) return `${(bytes / 1024).toFixed(1)} KiB`;
  return `${(bytes / (1024 * 1024)).toFixed(1)} MiB`;
}

async function request(operation: () => Promise<void>) {
  busy.value = true;
  error.value = '';
  try {
    await operation();
  } catch (err) {
    error.value = err instanceof Error ? err.message : String(err);
    if (err instanceof ApiClientError && err.code === 'SNAPSHOT_CLEANUP_PREVIEW_REQUIRED') {
      preview.value = undefined;
    }
  } finally {
    busy.value = false;
  }
}

function loadSettings() {
  return request(async () => {
    const saved = await getSnapshotRetention(props.projectId);
    savedDays.value = saved.retentionDays;
    daysInput.value = saved.retentionDays ?? '';
    loaded.value = true;
  });
}

function saveSettings() {
  return request(async () => {
    const saved = await saveSnapshotRetention(props.projectId, days.value);
    savedDays.value = saved.retentionDays;
    daysInput.value = saved.retentionDays ?? '';
  });
}

function previewCleanup() {
  preview.value = undefined;
  result.value = undefined;
  return request(async () => {
    preview.value = await previewSnapshotCleanup(props.projectId);
  });
}

function confirmCleanup() {
  const current = preview.value;
  if (!current) return;
  return request(async () => {
    const outcome = await confirmSnapshotCleanup(props.projectId, current.previewId);
    result.value = outcome;
    if (!outcome.pendingFileCount) preview.value = undefined;
    if (outcome.removedSnapshotCount) emit('cleaned');
  });
}
</script>

<style scoped>
.retention-controls { display: flex; flex-wrap: wrap; align-items: end; gap: 8px; }
.retention-controls label { display: grid; gap: 4px; }
.protected-list { max-height: 16rem; overflow-y: auto; }
[role="alert"] { color: #b91c1c; }
</style>
