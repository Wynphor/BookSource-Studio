<template>
  <section class="card package-import" :data-testid="projectId ? 'cloud-package-sync' : 'cloud-package-import'">
    <details>
      <summary>{{ projectId ? '从项目包更新此项目' : '导入云端项目包' }}</summary>
      <label>
        选择项目包（JSON）
        <input type="file" accept=".json,application/json" data-testid="cloud-package-file"
          :disabled="operation === 'confirm'" @change="chooseFile" />
      </label>
      <p v-if="reading" role="status">正在本机读取文件…</p>
      <div v-if="selection" data-testid="cloud-package-file-scope">
        <p>{{ selection.format }} · {{ selection.summary.projectName }}</p>
        <p>发起云端预览时将发送项目元数据{{ selection.summary.draftSpec ? '、草稿规则' : '' }}、
          {{ selection.summary.versions?.length ?? 0 }} 个正式规则版本{{ versionNumbers }}和
          {{ selection.summary.samples?.length ?? 0 }} 份样本。</p>
        <details v-if="selection.summary.samples?.length">
          <summary>查看将发送的样本</summary>
          <ul class="sample-list">
            <li v-for="(sample, index) in selection.summary.samples" :key="index">{{ sample.stage }} · {{ sample.pageUrl }}</li>
          </ul>
        </details>
        <p v-if="selection.format === 'LocalProjectBackupV1'" data-testid="cloud-package-local-only">
          仅发送内嵌的 projectPackage。本地入口书籍链接（entryBookUrl）与草稿绑定（draftBindings，包括阶段样本、
          续页及省略信息）留在本地。内嵌包里的样本文件和正式版本绑定照常迁移。
        </p>
        <button v-if="!resultId" type="button" :disabled="Boolean(operation)" data-testid="cloud-package-preview"
          @click="previewPackage">{{ operation === 'preview' ? '正在上传及校验…' : preview || syncPreview ? '重新预览' : '发送到云端并预览' }}</button>
      </div>
      <p v-if="error" role="alert" data-testid="cloud-package-import-error">{{ error }}</p>
      <section v-if="syncPreview && !preview && !resultId" data-testid="cloud-package-sync-preview">
        <h4>{{ syncLabels[syncPreview.status] }}</h4>
        <p v-if="syncPreview.baselineStatus === 'DIFFERENT_SOURCE'">此包的来源与项目同步基线不同。</p>
        <p v-if="syncPreview.baselineStatus === 'MISSING'">该项目没有可用于核对的同步记录。</p>
        <p v-if="syncPreview.baselineStatus === 'MATCHED' && syncPreview.baselineAt">
          上次同步 {{ new Date(syncPreview.baselineAt).toLocaleString() }} · 云端修订 {{ syncPreview.targetRevision }}
        </p>
        <CloudPackageSyncChanges :title="syncPreview.cloudChanges ? '项目包相对基线' : '项目包相对当前云端'"
          :changes="syncPreview.packageChanges" />
        <CloudPackageSyncChanges v-if="syncPreview.cloudChanges" title="云端相对基线" :changes="syncPreview.cloudChanges" />
        <ul v-if="syncPreview.conflicts.length" data-testid="cloud-package-sync-conflicts">
          <li v-for="conflict in syncPreview.conflicts" :key="conflict.code">
            {{ conflictLabels[conflict.code] }}（{{ conflict.versions.map((version) => `v${version}`).join('、') }}）
          </li>
        </ul>
        <button v-if="syncPreview.previewToken" type="button" :disabled="Boolean(operation)" data-testid="cloud-package-sync-confirm"
          @click="confirmSync">{{ operation === 'confirm' ? '正在更新…' : '确认更新此项目' }}</button>
        <div v-else-if="syncPreview.status !== 'UNCHANGED'" class="sync-actions">
          <button type="button" :disabled="Boolean(operation)" data-testid="cloud-package-keep-cloud" @click="keepCloud">
            保留云端项目
          </button>
          <button type="button" :disabled="Boolean(operation)" data-testid="cloud-package-save-as" @click="previewFork">
            另存为新项目
          </button>
        </div>
      </section>
      <section v-if="preview && selection" data-testid="cloud-package-import-preview">
        <h4>{{ projectId ? '另存为新项目预览' : '云端预览' }}</h4>
        <CloudPackageScope :project-package="selection.summary" :replay-scopes="preview.versionReplayScopes ?? {}"
          :diagnostics="preview.diagnostics ?? []" />
        <button v-if="!resultId" type="button" :disabled="Boolean(operation)" data-testid="cloud-package-confirm"
          @click="confirmImport">{{ operation === 'confirm' ? '正在导入…' : '确认导入为新云端项目' }}</button>
      </section>
      <p v-if="resultId" role="status" data-testid="cloud-package-import-result">
        {{ resultMessage }}
        <RouterLink :to="{ name: 'cloud-workbench', query: { projectId: resultId } }" data-testid="cloud-package-open-imported">
          打开已导入项目
        </RouterLink>
      </p>
      <p v-if="syncMessage" role="status" data-testid="cloud-package-sync-result">{{ syncMessage }}</p>
    </details>
  </section>
</template>

<script setup lang="ts">
import { computed, onBeforeUnmount, ref, shallowRef } from 'vue';
import { RouterLink } from 'vue-router';
import {
  CloudApiError, type CloudClient, type CloudPackageImportPreview, type CloudPackageSyncPreview, type CloudProjectPackage,
} from '../../api/cloudClient';
import CloudPackageScope from './CloudPackageScope.vue';
import CloudPackageSyncChanges from './CloudPackageSyncChanges.vue';

type Selection = {
  format: 'LocalProjectBackupV1' | 'ProjectPackageV1';
  payload: Record<string, unknown>;
  summary: CloudProjectPackage;
};

const { client, projectId } = defineProps<{ client: CloudClient; projectId?: string }>();
const emit = defineEmits<{ imported: []; updated: [] }>();
const selection = shallowRef<Selection>();
const preview = shallowRef<CloudPackageImportPreview>();
const syncPreview = shallowRef<CloudPackageSyncPreview>();
const operation = ref<'preview' | 'confirm'>();
const reading = ref(false);
const error = ref('');
const resultId = ref('');
const resultMessage = ref('');
const syncMessage = ref('');
const syncLabels = {
  UNCHANGED: '项目包与基线一致，无需更新',
  PACKAGE_CHANGED: '仅项目包有变化',
  CLOUD_CHANGED: '仅云端有变化',
  BOTH_CHANGED: '项目包与云端均有变化',
  NO_BASELINE: '缺少匹配的同步基线',
};
const conflictLabels = {
  VERSION_CONTENT_CONFLICT: '同一版本号的正式规则或版本关系不同',
  VERSION_SAMPLE_CONFLICT: '同一版本号的样本绑定不同',
  MISSING_EXISTING_VERSION: '包中缺少云端已有的正式版本',
  NON_APPEND_VERSION: '包中的新版本号无法顺序追加',
};
const versionNumbers = computed(() => {
  const versions = selection.value?.summary.versions ?? [];
  return versions.length ? `（${versions.map((version) => `v${version.version}`).join('、')}）` : '';
});
let selectedFile = new AbortController();
let source: { uploadId: string; importKey: string } | undefined;
let importSource: typeof source;
onBeforeUnmount(() => selectedFile.abort());

function isObject(value: unknown): value is Record<string, unknown> {
  return value !== null && typeof value === 'object' && !Array.isArray(value);
}

async function chooseFile(event: Event) {
  selectedFile.abort();
  selectedFile = new AbortController();
  const { signal } = selectedFile;
  const file = (event.target as HTMLInputElement).files?.[0];
  selection.value = undefined;
  preview.value = undefined;
  syncPreview.value = undefined;
  source = undefined;
  importSource = undefined;
  operation.value = undefined;
  resultId.value = '';
  resultMessage.value = '';
  syncMessage.value = '';
  error.value = '';
  reading.value = Boolean(file);
  if (!file) return;
  try {
    const parsed: unknown = JSON.parse(await file.text());
    if (signal.aborted) return;
    if (!isObject(parsed) || ('backupVersion' in parsed && parsed.backupVersion !== 1)) {
      throw new Error('请选择 ProjectPackageV1 或 LocalProjectBackupV1 文件。');
    }
    const wrapped = parsed.backupVersion === 1;
    const payload = wrapped ? parsed.projectPackage : parsed;
    if (!isObject(payload) || payload.packageVersion !== 1 || typeof payload.projectName !== 'string'
      || (payload.versions !== undefined && (!Array.isArray(payload.versions)
        || !payload.versions.every((v) => isObject(v) && Number.isInteger(v.version))))
      || (payload.samples !== undefined && (!Array.isArray(payload.samples)
        || !payload.samples.every((s) => isObject(s) && typeof s.stage === 'string' && typeof s.pageUrl === 'string')))) {
      throw new Error('未找到结构可识别的 ProjectPackageV1。请重新选择备份文件。');
    }
    selection.value = {
      format: wrapped ? 'LocalProjectBackupV1' : 'ProjectPackageV1',
      payload, summary: payload as unknown as CloudProjectPackage,
    };
  } catch (failure) {
    if (!signal.aborted) error.value = failure instanceof SyntaxError
      ? '无法读取文件中的 JSON。' : message(failure);
  } finally {
    if (!signal.aborted) reading.value = false;
  }
}

function message(failure: unknown) {
  return failure instanceof Error ? failure.message : '云端项目包操作失败，请重试。';
}

function showPreview(result: CloudPackageImportPreview) {
  preview.value = result;
  if (result.alreadyImported && result.existingProjectId) {
    resultId.value = result.existingProjectId;
    resultMessage.value = '此包已导入。';
    emit('imported');
  }
}

async function previewPackage() {
  const current = selection.value;
  if (!current || operation.value) return;
  const { signal } = selectedFile;
  operation.value = 'preview';
  error.value = '';
  preview.value = undefined;
  syncPreview.value = undefined;
  syncMessage.value = '';
  try {
    if (!source) {
      const upload = await client.uploadPackage(current.payload, signal);
      if (signal.aborted) return;
      // The canonical upload SHA uses the server's default content fingerprint.
      source = { uploadId: upload.uploadId, importKey: upload.sha256.slice(0, 48) };
    }
    if (projectId) {
      const result = await client.previewPackageSync(projectId, source.uploadId, signal);
      if (!signal.aborted) syncPreview.value = result;
    } else {
      importSource = source;
      const result = await client.previewPackageImport(importSource, signal);
      if (!signal.aborted) showPreview(result);
    }
  } catch (failure) {
    if (!signal.aborted) error.value = message(failure);
  } finally {
    if (!signal.aborted) operation.value = undefined;
  }
}

async function previewFork() {
  if (!source || !projectId || operation.value) return;
  const { signal } = selectedFile;
  operation.value = 'preview';
  error.value = '';
  try {
    importSource = { uploadId: source.uploadId, importKey: `fork:${projectId}:${source.importKey}` };
    const result = await client.previewPackageImport(importSource, signal);
    if (!signal.aborted) showPreview(result);
  } catch (failure) {
    if (!signal.aborted) error.value = message(failure);
  } finally {
    if (!signal.aborted) operation.value = undefined;
  }
}

function keepCloud() {
  syncPreview.value = undefined;
  error.value = '';
  syncMessage.value = '已保留当前云端项目。';
}

async function confirmSync() {
  const current = syncPreview.value;
  if (!source || !projectId || !current?.previewToken || operation.value) return;
  const { signal } = selectedFile;
  operation.value = 'confirm';
  error.value = '';
  try {
    const result = await client.confirmPackageSync(projectId, {
      uploadId: source.uploadId, previewToken: current.previewToken, targetStateSha256: current.targetStateSha256,
    }, signal);
    if (signal.aborted) return;
    syncPreview.value = undefined;
    syncMessage.value = result.alreadyApplied
      ? '此更新已生效。'
      : `项目已更新，追加 ${result.appendedVersionCount} 个正式版本，写入 ${result.addedSnapshotCount} 份新样本。`;
    emit('updated');
  } catch (failure) {
    if (signal.aborted) return;
    if (failure instanceof CloudApiError && (failure.code.startsWith('PREVIEW_') || failure.code === 'INVALID_PREVIEW_TOKEN'
      || failure.code === 'SYNC_TARGET_CHANGED' || failure.code === 'SYNC_CONFLICT')) {
      syncPreview.value = undefined;
      error.value = '此更新需要重新预览，请读取最新云端差异。';
    } else {
      error.value = message(failure);
    }
  } finally {
    if (!signal.aborted) operation.value = undefined;
  }
}

async function confirmImport() {
  if (!importSource || !preview.value || operation.value || resultId.value) return;
  const input = { ...importSource, previewToken: preview.value.previewToken };
  const { signal } = selectedFile;
  operation.value = 'confirm';
  error.value = '';
  try {
    const result = await client.confirmPackageImport(input, signal);
    if (signal.aborted) return;
    resultId.value = result.project.project.projectId;
    resultMessage.value = `已导入 ${result.importedVersionCount} 个版本与 ${result.importedSnapshotCount} 份样本。`;
    emit('imported');
  } catch (failure) {
    if (signal.aborted) return;
    if (failure instanceof CloudApiError && failure.code === 'DUPLICATE_IMPORT') {
      try {
        const result = await client.previewPackageImport({ uploadId: input.uploadId, importKey: input.importKey }, signal);
        if (!signal.aborted) showPreview(result);
        if (!signal.aborted && !resultId.value) error.value = message(failure);
      } catch (lookupFailure) {
        if (!signal.aborted) error.value = message(lookupFailure);
      }
    } else if (failure instanceof CloudApiError
      && (failure.code.startsWith('PREVIEW_') || failure.code === 'INVALID_PREVIEW_TOKEN')) {
      preview.value = undefined;
      error.value = '云端预览已失效。请重新预览，再确认导入。';
    } else {
      error.value = message(failure);
    }
  } finally {
    if (!signal.aborted) operation.value = undefined;
  }
}
</script>

<style scoped>
summary { cursor: pointer; font-weight: 600; }
label, input { display: block; margin-top: 0.45rem; max-width: 100%; }
button { margin-top: 0.6rem; }
.sample-list { max-height: 12rem; overflow: auto; overflow-wrap: anywhere; }
.sync-actions { display: flex; flex-wrap: wrap; gap: 0.55rem; }
[role="alert"] { color: #b91c1c; }
</style>
