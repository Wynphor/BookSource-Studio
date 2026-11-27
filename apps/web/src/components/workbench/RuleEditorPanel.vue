<template>
  <div class="card" data-testid="rule-editor-panel">
    <div style="display: flex; justify-content: space-between; align-items: center; flex-wrap: wrap; gap: 8px;">
      <h3 style="margin: 0;">2. 规则草稿编辑与逐段预览</h3>
      <div style="display: flex; gap: 8px;">
        <button type="button" data-testid="toggle-json-mode-btn" @click="toggleMode">
          {{ jsonMode ? '切换到表单编辑' : '切换到 JSON 编辑' }}
        </button>
        <button type="button" :disabled="busy" data-testid="validate-draft-btn" @click="runValidate">
          校验规则
        </button>
        <button type="button" :disabled="busy" data-testid="save-draft-btn" @click="saveDraft">
          保存草稿 (rev {{ expectedRevision }})
        </button>
      </div>
    </div>

    <div v-if="conflictBanner" class="card" style="border-color: #dc2626; margin-top: 10px;" data-testid="revision-conflict-banner">
      <strong>保存冲突 (409 REVISION_CONFLICT)：</strong>{{ conflictBanner }}
      <button type="button" data-testid="reload-after-conflict-btn" @click="onReload()" style="margin-left: 8px;">
        重新加载最新项目状态
      </button>
    </div>

    <p v-if="saveNotice" style="color: #047857;" data-testid="draft-save-notice">{{ saveNotice }}</p>
    <p v-if="saveError" style="color: #b91c1c;" data-testid="draft-save-error">{{ saveError }}</p>

    <div v-if="jsonMode" style="margin-top: 10px;">
      <textarea
        v-model="rawJsonText"
        rows="16"
        style="width: 100%; font-family: monospace;"
        data-testid="rule-json-textarea"
      ></textarea>
    </div>

    <div v-else style="display: grid; gap: 10px; margin-top: 10px;">
      <div style="display: grid; grid-template-columns: 1fr 1fr; gap: 8px;">
        <label>
          书源名称：
          <input v-model="editableSpec.name" type="text" style="width: 100%" data-testid="spec-name-input" />
        </label>
        <label>
          基准 HTTPS URL：
          <input v-model="editableSpec.baseUrl" type="text" style="width: 100%" data-testid="spec-baseurl-input" />
        </label>
      </div>

      <fieldset style="border: 1px solid #cbd5e1; padding: 8px;">
        <legend>搜索阶段 (search)</legend>
        <div style="display: grid; grid-template-columns: 1fr 1fr; gap: 8px;">
          <label>
            urlTemplate：
            <input v-model="editableSpec.search.urlTemplate" type="text" style="width: 100%" data-testid="spec-search-url-template" />
          </label>
          <label>
            listSelector：
            <input v-model="editableSpec.search.listSelector" type="text" style="width: 100%" data-testid="spec-search-list-selector" />
          </label>
          <label>
            title.selector：
            <input v-model="editableSpec.search.title.selector" type="text" style="width: 100%" data-testid="spec-search-title-selector" />
          </label>
          <label>
            bookUrl.selector：
            <input v-model="editableSpec.search.bookUrl.selector" type="text" style="width: 100%" data-testid="spec-search-bookurl-selector" />
          </label>
        </div>
      </fieldset>

      <fieldset style="border: 1px solid #cbd5e1; padding: 8px;">
        <legend>详情阶段 (detail)</legend>
        <div style="display: grid; grid-template-columns: 1fr 1fr; gap: 8px;">
          <label>
            title.selector：
            <input v-model="editableSpec.detail.title.selector" type="text" style="width: 100%" data-testid="spec-detail-title-selector" />
          </label>
          <label>
            tocUrl.selector（可选）：
            <input v-model="detailTocSelector" type="text" style="width: 100%" data-testid="spec-detail-tocurl-selector" />
          </label>
        </div>
      </fieldset>

      <fieldset style="border: 1px solid #cbd5e1; padding: 8px;">
        <legend>目录阶段 (toc)</legend>
        <div style="display: grid; grid-template-columns: 1fr 1fr 1fr; gap: 8px;">
          <label>
            listSelector：
            <input v-model="editableSpec.toc.listSelector" type="text" style="width: 100%" data-testid="spec-toc-list-selector" />
          </label>
          <label>
            title.scope：
            <select v-model="editableSpec.toc.title.scope" data-testid="spec-toc-title-scope">
              <option value="self">self</option>
              <option value="item">item</option>
            </select>
          </label>
          <label v-if="editableSpec.toc.title.scope === 'item'">
            title.selector：
            <input v-model="editableSpec.toc.title.selector" type="text" style="width: 100%" data-testid="spec-toc-title-selector" />
          </label>
        </div>
      </fieldset>

      <fieldset style="border: 1px solid #cbd5e1; padding: 8px;">
        <legend>正文阶段 (content)</legend>
        <div style="display: grid; grid-template-columns: 1fr 1fr; gap: 8px;">
          <label>
            body.selector：
            <input v-model="editableSpec.content.body.selector" type="text" style="width: 100%" data-testid="spec-content-body-selector" />
          </label>
          <label>
            title.selector（可选）：
            <input v-model="contentTitleSelector" type="text" style="width: 100%" data-testid="spec-content-title-selector" />
          </label>
        </div>
      </fieldset>
    </div>

    <div v-if="validationResult" class="card" style="margin-top: 10px;" data-testid="rule-validation-box">
      <div>校验状态：<strong>{{ validationResult.valid ? '通过' : '存在错误' }}</strong></div>
      <ul v-if="(validationResult.diagnostics ?? []).length > 0">
        <li v-for="(d, idx) in (validationResult.diagnostics ?? [])" :key="idx" data-testid="validation-diagnostic-item">
          [{{ d.severity }}/{{ d.category }}] <code>{{ d.fieldPath }}</code> — {{ d.code }}: {{ d.message }}
        </li>
      </ul>
    </div>

    <div class="card" style="margin-top: 10px;" data-testid="stage-preview-box">
      <strong>逐段预览与诊断（基于已保存快照）：</strong>
      <div style="display: flex; gap: 8px; align-items: center; margin: 8px 0; flex-wrap: wrap;">
        <label>
          预览阶段：
          <select v-model="previewStage" data-testid="preview-stage-select">
            <option value="search">search</option>
            <option value="detail">detail</option>
            <option value="toc">toc</option>
            <option value="content">content</option>
          </select>
        </label>
        <button type="button" :disabled="busy" data-testid="run-stage-preview-btn" @click="runStagePreview">
          运行逐段预览
        </button>
      </div>
      <p v-if="stagePreviewError" style="color: #b91c1c;" data-testid="stage-preview-error">{{ stagePreviewError }}</p>
      <div v-if="stagePreviewResult" data-testid="stage-preview-result">
        <div>
          结果：<strong>{{ stagePreviewResult.ok ? '通过' : '失败' }}</strong> ·
          匹配数：{{ stagePreviewResult.matchCount }} ·
          缺失字段：{{ stagePreviewResult.missingFields.join(', ') || '无' }}
        </div>
        <ul v-if="stagePreviewResult.diagnostics.length > 0">
          <li v-for="(d, idx) in stagePreviewResult.diagnostics" :key="idx">
            [{{ d.severity }}] <code>{{ d.fieldPath }}</code> — {{ d.code }}: {{ d.message }}
          </li>
        </ul>
        <pre data-testid="stage-preview-extracted">{{ JSON.stringify(stagePreviewResult.extracted, null, 2) }}</pre>
      </div>
    </div>
  </div>
</template>

<script setup lang="ts">
import { computed, onBeforeUnmount, ref, watch } from 'vue';
import {
  ApiClientError,
  getSnapshot,
  previewRule,
  updateProject,
  validateRule,
  type PreviewRuleResponse,
  type StageSnapshotSummary,
  type ValidationResult,
} from '../../api/client';

const props = defineProps<{
  projectId: string;
  expectedRevision: number;
  draftSpec: Record<string, unknown>;
  stageSnapshots: Record<string, StageSnapshotSummary>;
  onReload: () => Promise<void>;
}>();

const jsonMode = ref(false);
const rawJsonText = ref('');
const editableSpec = ref<any>(JSON.parse(JSON.stringify(props.draftSpec)));
const busy = ref(false);
const saveNotice = ref('');
const saveError = ref('');
const conflictBanner = ref('');
const validationResult = ref<ValidationResult | null>(null);
const previewStage = ref<'search' | 'detail' | 'toc' | 'content'>('search');
const stagePreviewResult = ref<PreviewRuleResponse | null>(null);
const stagePreviewError = ref('');
let unmounted = false;

onBeforeUnmount(() => {
  unmounted = true;
});

watch(
  () => JSON.stringify(props.draftSpec),
  (serialized) => {
    editableSpec.value = JSON.parse(serialized);
    rawJsonText.value = JSON.stringify(editableSpec.value, null, 2);
    conflictBanner.value = '';
  },
  { immediate: true },
);

const detailTocSelector = computed({
  get: () => editableSpec.value?.detail?.tocUrl?.selector ?? '',
  set: (val: string) => {
    if (!val.trim()) {
      delete editableSpec.value.detail.tocUrl;
    } else {
      editableSpec.value.detail.tocUrl = {
        selector: val.trim(),
        extract: 'attr',
        attr: 'href',
        scope: 'document',
      };
    }
  },
});

const contentTitleSelector = computed({
  get: () => editableSpec.value?.content?.title?.selector ?? '',
  set: (val: string) => {
    if (!val.trim()) {
      delete editableSpec.value.content.title;
    } else {
      editableSpec.value.content.title = {
        selector: val.trim(),
        extract: 'text',
        scope: 'document',
      };
    }
  },
});

function currentSpecPayload(): Record<string, unknown> {
  if (jsonMode.value) {
    return JSON.parse(rawJsonText.value) as Record<string, unknown>;
  }
  return JSON.parse(JSON.stringify(editableSpec.value)) as Record<string, unknown>;
}

function toggleMode() {
  saveError.value = '';
  if (!jsonMode.value) {
    rawJsonText.value = JSON.stringify(editableSpec.value, null, 2);
    jsonMode.value = true;
  } else {
    try {
      editableSpec.value = JSON.parse(rawJsonText.value);
      jsonMode.value = false;
    } catch (err) {
      saveError.value = `JSON 格式错误: ${err instanceof Error ? err.message : String(err)}`;
    }
  }
}

async function runValidate() {
  const reqProjectId = props.projectId;
  busy.value = true;
  saveError.value = '';
  try {
    const res = await validateRule(currentSpecPayload());
    if (unmounted || props.projectId !== reqProjectId) return;
    validationResult.value = res;
  } catch (err) {
    if (unmounted || props.projectId !== reqProjectId) return;
    saveError.value = err instanceof ApiClientError ? `${err.code}: ${err.message}` : String(err);
  } finally {
    if (!unmounted) {
      busy.value = false;
    }
  }
}

async function saveDraft() {
  const reqProjectId = props.projectId;
  busy.value = true;
  saveError.value = '';
  saveNotice.value = '';
  conflictBanner.value = '';
  try {
    const spec = currentSpecPayload();
    await updateProject(reqProjectId, {
      expectedRevision: props.expectedRevision,
      name: typeof spec.name === 'string' ? spec.name : undefined,
      baseUrl: typeof spec.baseUrl === 'string' ? spec.baseUrl : undefined,
      draftSpec: spec,
    });
    if (unmounted || props.projectId !== reqProjectId) return;
    await props.onReload();
    if (unmounted || props.projectId !== reqProjectId) return;
    saveNotice.value = '草稿已保存到 SQLite，旧测试结果（若有）已自动标记为待验证/过期。';
  } catch (err) {
    if (unmounted || props.projectId !== reqProjectId) return;
    if (err instanceof ApiClientError && err.code === 'REVISION_CONFLICT') {
      conflictBanner.value = err.message;
    } else {
      saveError.value = err instanceof ApiClientError ? `${err.code}: ${err.message}` : String(err);
    }
  } finally {
    if (!unmounted) {
      busy.value = false;
    }
  }
}

async function runStagePreview() {
  const reqProjectId = props.projectId;
  busy.value = true;
  stagePreviewError.value = '';
  stagePreviewResult.value = null;
  try {
    const snapSummary = props.stageSnapshots[previewStage.value];
    if (!snapSummary) {
      stagePreviewError.value = `请先在上方导入或采集 ${previewStage.value} 阶段 HTML 样本。`;
      return;
    }
    const snap = await getSnapshot(snapSummary.snapshotId);
    if (unmounted || props.projectId !== reqProjectId) return;
    const res = await previewRule({
      spec: currentSpecPayload(),
      stage: previewStage.value,
      pageUrl: snap.snapshot.pageUrl,
      html: snap.html,
      sha256: snap.snapshot.sha256,
      byteSize: snap.snapshot.byteSize,
    });
    if (unmounted || props.projectId !== reqProjectId) return;
    stagePreviewResult.value = res;
  } catch (err) {
    if (unmounted || props.projectId !== reqProjectId) return;
    stagePreviewError.value = err instanceof ApiClientError ? `${err.code}: ${err.message}` : String(err);
  } finally {
    if (!unmounted) {
      busy.value = false;
    }
  }
}
</script>
