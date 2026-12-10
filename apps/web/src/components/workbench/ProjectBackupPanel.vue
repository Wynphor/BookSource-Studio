<template>
  <section class="card" aria-label="本地项目备份与恢复" data-testid="local-project-backup-panel">
    <h3>本地项目备份与恢复</h3>
    <details v-if="projectId" :key="projectId">
      <summary>备份当前项目</summary>
      <p>默认备份项目元数据、已保存的草稿和正式版本。样本由你选择。浏览器 Profile、系统凭据、AI 密钥、日志和本机存储路径不纳入备份。</p>
      <button type="button" :disabled="exportBusy" data-testid="load-backup-samples-btn" @click="loadSamples">
        {{ samples ? '刷新可选样本' : '选择要备份的样本' }}
      </button>
      <p v-if="samples?.length === 0">当前项目还没有样本。</p>
      <ul v-else-if="samples" class="sample-options">
        <li v-for="sample in samples" :key="sample.snapshotId">
          <label>
            <input
              v-model="selectedSnapshots"
              :value="sample.snapshotId"
              :disabled="exportBusy"
              :data-testid="`backup-sample-${sample.snapshotId}`"
              type="checkbox"
            />
            <strong>{{ stageLabels[sample.stage] }}</strong>
            <code>{{ sample.pageUrl }}</code>
            <small>{{ sample.usage.join('、') || '未绑定样本' }} · {{ sample.capturedAt }} · {{ sample.byteSize }} B</small>
          </label>
        </li>
      </ul>
      <p v-if="exportError" role="alert">{{ exportError }}</p>
      <div class="backup-actions">
        <button type="button" :disabled="exportBusy" data-testid="preview-backup-btn" @click="prepareBackup">预览备份</button>
        <button v-if="prepared" type="button" data-testid="download-project-backup-btn" @click="downloadBackup">下载已预览的备份</button>
      </div>
      <ProjectBackupScope v-if="prepared" :scope="prepared.scope" test-id="project-backup-preview" />
    </details>

    <details>
      <summary>从文件恢复为新项目</summary>
      <p>选择备份 JSON 文件，查看实际可恢复的内容，再确认创建新项目。</p>
      <div class="backup-actions">
        <label>
          备份文件
          <input type="file" accept=".json,application/json" :disabled="restoreBusy" data-testid="project-restore-file" @change="chooseFile" />
        </label>
        <button type="button" :disabled="!selectedFile || restoreBusy" data-testid="preview-restore-btn" @click="previewRestore">预览恢复</button>
        <button v-if="restorePreview" type="button" :disabled="restoreBusy" data-testid="confirm-restore-btn" @click="restoreProject">
          确认恢复为新项目
        </button>
      </div>
      <p v-if="restoreError" role="alert">{{ restoreError }}</p>
      <p v-if="restored" role="status" data-testid="project-restore-success">新项目已恢复。</p>
      <ProjectBackupScope v-if="restorePreview" :scope="restorePreview.scope" test-id="project-restore-preview" />
    </details>
  </section>
</template>

<script setup lang="ts">
import { ref, shallowRef, watch } from 'vue';
import {
  ApiClientError,
  confirmProjectRestore,
  listBackupSamples,
  prepareProjectBackup,
  previewProjectRestore,
  type BackupSampleOption,
  type ProjectBackupResponse,
  type ProjectRestorePreviewResponse,
} from '../../api/client';
import ProjectBackupScope from './ProjectBackupScope.vue';

const props = defineProps<{ projectId?: string; projectRevision?: number; snapshotInventoryVersion?: number }>();
const emit = defineEmits<{ restored: [projectId: string] }>();

const stageLabels = { search: '搜索', detail: '详情', toc: '目录', content: '正文' };
const samples = shallowRef<BackupSampleOption[]>();
const selectedSnapshots = ref<string[]>([]);
const prepared = shallowRef<ProjectBackupResponse>();
const exportBusy = ref(false);
const exportError = ref('');
const selectedFile = shallowRef<File>();
const restorePreview = shallowRef<ProjectRestorePreviewResponse>();
const previewedFile = shallowRef<Record<string, unknown>>();
const restoreBusy = ref(false);
const restoreError = ref('');
const restored = ref(false);
let backupState = 0;

watch(() => [props.projectId, props.projectRevision, props.snapshotInventoryVersion], () => {
  backupState += 1;
  samples.value = undefined;
  selectedSnapshots.value = [];
  prepared.value = undefined;
  exportError.value = '';
  exportBusy.value = false;
}, { flush: 'sync' });

watch(selectedSnapshots, () => { prepared.value = undefined; });

function message(error: unknown) {
  return error instanceof Error ? error.message : String(error);
}

async function loadSamples() {
  if (!props.projectId) return;
  const state = backupState;
  exportBusy.value = true;
  exportError.value = '';
  try {
    const result = await listBackupSamples(props.projectId);
    if (state !== backupState) return;
    samples.value = result;
    const available = new Set(result.map((sample) => sample.snapshotId));
    selectedSnapshots.value = selectedSnapshots.value.filter((id) => available.has(id));
  } catch (error) {
    if (state === backupState) exportError.value = message(error);
  } finally {
    if (state === backupState) exportBusy.value = false;
  }
}

async function prepareBackup() {
  if (!props.projectId) return;
  const state = backupState;
  exportBusy.value = true;
  exportError.value = '';
  prepared.value = undefined;
  try {
    const result = await prepareProjectBackup(props.projectId, selectedSnapshots.value);
    if (state === backupState) prepared.value = result;
  } catch (error) {
    if (state === backupState) exportError.value = message(error);
  } finally {
    if (state === backupState) exportBusy.value = false;
  }
}

function downloadBackup() {
  if (!prepared.value) return;
  const href = URL.createObjectURL(new Blob([JSON.stringify(prepared.value.backup)], { type: 'application/json' }));
  const link = document.createElement('a');
  link.href = href;
  link.download = `booksource-backup-${props.projectId}.json`;
  link.click();
  window.setTimeout(() => URL.revokeObjectURL(href), 1000);
}

function chooseFile(event: Event) {
  selectedFile.value = (event.target as HTMLInputElement).files?.[0];
  restorePreview.value = undefined;
  previewedFile.value = undefined;
  restoreError.value = '';
  restored.value = false;
}

async function previewRestore() {
  const file = selectedFile.value;
  if (!file) return;
  restoreBusy.value = true;
  restoreError.value = '';
  restorePreview.value = undefined;
  previewedFile.value = undefined;
  restored.value = false;
  try {
    if (file.size > 16 * 1024 * 1024) throw new Error('备份文件超过 16 MiB。');
    let payload: unknown;
    try {
      payload = JSON.parse(await file.text());
    } catch {
      throw new Error('无法读取备份 JSON。');
    }
    if (!payload || typeof payload !== 'object' || Array.isArray(payload)) throw new Error('备份必须是 JSON 对象。');
    const parsed = payload as Record<string, unknown>;
    restorePreview.value = await previewProjectRestore(parsed);
    previewedFile.value = parsed;
  } catch (error) {
    restoreError.value = message(error);
  } finally {
    restoreBusy.value = false;
  }
}

async function restoreProject() {
  if (!restorePreview.value || !previewedFile.value) return;
  restoreBusy.value = true;
  restoreError.value = '';
  try {
    const result = await confirmProjectRestore(previewedFile.value, restorePreview.value);
    restored.value = true;
    restorePreview.value = undefined;
    previewedFile.value = undefined;
    emit('restored', result.projectId);
  } catch (error) {
    restoreError.value = message(error);
    if (error instanceof ApiClientError && error.code.startsWith('PREVIEW_')) {
      restorePreview.value = undefined;
      previewedFile.value = undefined;
    }
  } finally {
    restoreBusy.value = false;
  }
}
</script>

<style scoped>
details + details { margin-top: 0.75rem; }
summary { cursor: pointer; }
.backup-actions { display: flex; flex-wrap: wrap; align-items: center; gap: 0.5rem; margin-top: 0.75rem; }
.sample-options { max-height: 16rem; overflow-y: auto; list-style: none; padding: 0; }
.sample-options li { padding: 0.35rem 0; overflow-wrap: anywhere; }
.sample-options small { display: block; margin-left: 1.5rem; }
.sample-options code { margin-left: 0.35rem; }
[role="alert"] { color: #b91c1c; }
</style>
