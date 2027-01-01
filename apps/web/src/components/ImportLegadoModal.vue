<script setup lang="ts">
import { ref } from 'vue';
import { api, type ProjectDetail } from '../api';

const emit = defineEmits<{ close: []; imported: [project: ProjectDetail] }>();

const rawJson = ref('');
const projectName = ref('');
const loading = ref(false);
const error = ref('');
const diagnostics = ref<any[]>([]);

async function doImport() {
  if (!rawJson.value.trim()) {
    error.value = '请粘贴 Legado 书源 JSON';
    return;
  }
  loading.value = true;
  error.value = '';
  diagnostics.value = [];
  try {
    const res = await api.importLegado({
      rawJson: rawJson.value,
      index: 0,
      projectName: projectName.value.trim() || undefined,
      createProject: true,
    });
    diagnostics.value = res.importResult?.diagnostics || [];
    if (res.project) {
      emit('imported', res.project);
      if (diagnostics.value.length === 0) {
        emit('close');
      }
    } else {
      error.value = '未能识别书源 baseUrl，请检查 JSON 格式';
    }
  } catch (e: any) {
    error.value = e.message;
  } finally {
    loading.value = false;
  }
}
</script>

<template>
  <div class="modal-mask" @click.self="emit('close')">
    <div class="modal">
      <div class="card-title" style="font-size: 15px;">
        <span>导入现有 Legado 书源（修复或改造）</span>
        <button class="ghost" @click="emit('close')">✕</button>
      </div>
      <div style="display: flex; flex-direction: column; gap: 10px;">
        <div class="field">
          <label>项目名称（可选，默认使用书源名）</label>
          <input v-model="projectName" placeholder="留空自动读取 bookSourceName" />
        </div>
        <div class="field">
          <label>粘贴 Legado 书源 JSON（支持单个对象或数组第一项，绝不执行 JS）</label>
          <textarea v-model="rawJson" rows="10" placeholder='{"bookSourceName": "...", "bookSourceUrl": "https://..."}'></textarea>
        </div>
        <div v-if="error" class="notice err">{{ error }}</div>
        <div v-if="diagnostics.length" class="notice">
          <strong>导入诊断（已创建项目，以下项需关注或交给 AI 修复）：</strong>
          <ul style="margin: 6px 0 0; padding-left: 18px; font-size: 12px;">
            <li v-for="(d, idx) in diagnostics" :key="idx">
              <span :class="d.severity === 'error' ? 'muted' : ''">[{{ d.code }}] {{ d.fieldPath }}: {{ d.message }}</span>
            </li>
          </ul>
        </div>
        <div class="row" style="justify-content: flex-end;">
          <button @click="emit('close')">关闭</button>
          <button class="primary" :disabled="loading" @click="doImport">{{ loading ? '导入中...' : '导入并创建项目' }}</button>
        </div>
      </div>
    </div>
  </div>
</template>
