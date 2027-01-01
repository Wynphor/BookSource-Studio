<script setup lang="ts">
import { ref, onMounted } from 'vue';
import { api, type ProjectDetail, type ProjectSummary } from './api';
import CaptureBar from './components/CaptureBar.vue';
import RuleEditor from './components/RuleEditor.vue';
import PreviewAndExportPanel from './components/PreviewAndExportPanel.vue';
import SettingsModal from './components/SettingsModal.vue';
import ImportLegadoModal from './components/ImportLegadoModal.vue';
import SitePreflightModal from './components/SitePreflightModal.vue';

const projects = ref<ProjectSummary[]>([]);
const active = ref<ProjectDetail | null>(null);
const aiConfigured = ref(false);
const legadoConfigured = ref(false);
const readerUrl = ref('http://127.0.0.1:18080');

const showSettings = ref(false);
const showImport = ref(false);
const showPreflight = ref(false);
const newUrl = ref('');
const newName = ref('');
const creating = ref(false);

const toast = ref<{ msg: string; isErr: boolean } | null>(null);
let toastTimer: number | undefined;

function notify(msg: string, isErr = false) {
  toast.value = { msg, isErr };
  if (toastTimer) window.clearTimeout(toastTimer);
  toastTimer = window.setTimeout(() => { toast.value = null; }, 4500);
}

async function refreshHealthAndList() {
  const [h, list] = await Promise.all([api.health(), api.listProjects()]);
  aiConfigured.value = h.aiConfigured;
  legadoConfigured.value = Boolean(h.legadoConfigured);
  readerUrl.value = h.readerUrl || readerUrl.value;
  projects.value = list;
}

async function selectProject(id: string) {
  active.value = await api.getProject(id);
}

async function createProject() {
  const url = newUrl.value.trim();
  if (!url) return;
  creating.value = true;
  try {
    const normalized = /^https?:\/\//i.test(url) ? url : `https://${url}`;
    const proj = await api.createProject({
      name: newName.value.trim() || new URL(normalized).hostname,
      baseUrl: normalized,
    });
    newUrl.value = '';
    newName.value = '';
    await refreshHealthAndList();
    active.value = proj;
    notify('已创建项目，现在可以输入关键词并点击「一键抓四段」');
  } catch (e: any) {
    notify(e.message, true);
  } finally {
    creating.value = false;
  }
}

async function deleteActive() {
  if (!active.value) return;
  const name = active.value.name;
  await api.deleteProject(active.value.id);
  active.value = null;
  await refreshHealthAndList();
  notify(`已删除项目：${name}`);
}

async function onProjectUpdated(proj: ProjectDetail) {
  active.value = proj;
  await refreshHealthAndList();
}

onMounted(async () => {
  await refreshHealthAndList();
  if (projects.value.length > 0) {
    await selectProject(projects.value[0].id);
  }
});
</script>

<template>
  <div class="layout">
    <aside class="sidebar">
      <div class="sidebar-head">
        <div class="brand">
          <span>BookSource Studio</span>
          <small>V2</small>
        </div>
        <div style="display: flex; flex-direction: column; gap: 6px;">
          <input v-model="newUrl" placeholder="输入小说站 URL (https://...)" @keydown.enter="createProject" />
          <div class="row" style="gap: 6px;">
            <input v-model="newName" style="flex: 1; min-width: 0;" placeholder="站点名(可选)" @keydown.enter="createProject" />
            <button class="primary" :disabled="creating || !newUrl.trim()" @click="createProject">新建</button>
          </div>
          <div class="row" style="gap: 6px;">
            <button style="flex: 1; padding: 6px 8px; font-size: 12.5px;" @click="showPreflight = true">批量体检选站</button>
            <button style="flex: 1; padding: 6px 8px; font-size: 12.5px;" @click="showImport = true">导入 Legado</button>
          </div>
        </div>
      </div>

      <div class="project-list">
        <div
          v-for="p in projects"
          :key="p.id"
          :class="['project-item', { active: active?.id === p.id }]"
          @click="selectProject(p.id)"
        >
          <div class="project-item-title">
            <span style="overflow: hidden; text-overflow: ellipsis; white-space: nowrap;">{{ p.name }}</span>
            <span v-if="p.readerTestOk === true" class="badge ok" style="padding: 0 5px; font-size: 10px;">R✓</span>
            <span v-else-if="p.lastTestOk === true" class="badge ok" style="padding: 0 5px; font-size: 10px;">✓</span>
            <span v-else-if="p.lastTestOk === false" class="badge err" style="padding: 0 5px; font-size: 10px;">!</span>
          </div>
          <div class="project-item-url">{{ p.baseUrl }}</div>
        </div>
        <div v-if="!projects.length" class="muted" style="padding: 12px; font-size: 12.5px;">
          输入任意小说网站 URL 新建项目，或导入一个失效的旧书源开始修复。
        </div>
      </div>

      <div class="sidebar-foot">
        <div class="row" style="justify-content: space-between;">
          <span>
            AI: <strong :style="{ color: aiConfigured ? 'var(--ok)' : 'var(--warn)' }">{{ aiConfigured ? '已配' : '未配' }}</strong>
            ·
            手机: <strong :style="{ color: legadoConfigured ? 'var(--ok)' : 'var(--warn)' }">{{ legadoConfigured ? '已配' : '未配' }}</strong>
          </span>
          <button @click="showSettings = true">设置</button>
        </div>
      </div>
    </aside>

    <main class="main">
      <div v-if="toast" :class="['notice', toast.isErr ? 'err' : 'ok']">{{ toast.msg }}</div>

      <template v-if="active">
        <div class="row" style="justify-content: space-between;">
          <div>
            <h2 style="margin: 0; font-size: 18px;">{{ active.name }}</h2>
            <div class="muted" style="font-size: 12.5px;">{{ active.baseUrl }}</div>
          </div>
          <div class="row">
            <button @click="showSettings = true">AI / Reader 设置</button>
            <button class="danger" @click="deleteActive">删除项目</button>
          </div>
        </div>

        <CaptureBar :project="active" @updated="onProjectUpdated" @status="notify" />

        <div class="grid-2" style="align-items: start;">
          <RuleEditor :project="active" @updated="onProjectUpdated" @status="notify" />
          <PreviewAndExportPanel
            :project="active"
            :ai-configured="aiConfigured"
            :legado-configured="legadoConfigured"
            @updated="onProjectUpdated"
            @status="notify"
            @open-settings="showSettings = true"
          />
        </div>
      </template>

      <div v-else class="card" style="text-align: center; padding: 60px 20px;">
        <h2 style="margin: 0 0 8px;">欢迎使用 BookSource Studio V2</h2>
        <p class="muted" style="margin: 0 0 18px;">
          输入小说站 URL → 自动抓四段（兼容本机代理 / Playwright）→ 蒸馏 DOM 交 AI 生成并自修 → Docker Reader 实测导出
        </p>
        <div class="row" style="justify-content: center;">
          <button class="primary" @click="showSettings = true">先配置 AI 与 Reader</button>
          <button @click="showImport = true">导入现有 Legado 书源</button>
        </div>
      </div>
    </main>

    <SettingsModal v-if="showSettings" @close="showSettings = false" @saved="refreshHealthAndList" />
    <ImportLegadoModal v-if="showImport" @close="showImport = false" @imported="onProjectUpdated" />
    <SitePreflightModal v-if="showPreflight" @close="showPreflight = false" @created="onProjectUpdated" />
  </div>
</template>
