<template>
  <section v-if="cloudSession" data-testid="cloud-workbench-view">
    <header class="card cloud-heading">
      <div>
        <h2>云端工作台</h2>
        <div data-testid="cloud-current-account">
          {{ cloudSession.account.displayName }} · <span>{{ cloudSession.account.username }}</span>
        </div>
      </div>
      <button type="button" data-testid="cloud-logout" @click="signOutCloud">退出登录</button>
    </header>
    <CloudPackageImportPanel :client="cloudSession.client" @imported="loadProjects" />

    <div class="cloud-projects">
      <aside class="card" aria-label="云端项目">
        <div class="cloud-heading">
          <h3>我的项目</h3>
          <button type="button" :disabled="loadingList" data-testid="cloud-projects-refresh" @click="loadProjects">刷新</button>
        </div>
        <p v-if="loadingList" role="status">正在读取项目…</p>
        <p v-if="listError" role="alert" data-testid="cloud-list-error">{{ listError }}</p>
        <p v-else-if="!loadingList && !projects.length" data-testid="cloud-empty-projects">还没有云端项目。</p>
        <ul v-if="projects.length" class="project-list" data-testid="cloud-project-list">
          <li v-for="project in projects" :key="project.projectId">
            <RouterLink
              :to="{ name: 'cloud-workbench', query: { projectId: project.projectId } }"
              :aria-current="project.projectId === selectedId ? 'page' : undefined"
              :data-testid="`cloud-project-${project.projectId}`"
            >{{ project.name }}</RouterLink>
          </li>
        </ul>
        <RouterLink v-if="selectedId" :to="{ name: 'cloud-workbench' }" data-testid="cloud-new-project">新建云端项目</RouterLink>
      </aside>

      <div class="cloud-project-main">
        <section class="card project-form">
          <h3>{{ selectedId ? '项目详情' : '新建云端项目' }}</h3>
          <p v-if="loadingDetail" role="status">正在读取项目详情…</p>
          <p v-if="detailError" role="alert" data-testid="cloud-detail-error">{{ detailError }}</p>
          <button v-if="detailError && !detail" type="button" data-testid="cloud-detail-retry"
            :disabled="loadingDetail" @click="loadDetail">重试读取</button>
          <template v-if="detail">
            <p data-testid="cloud-project-summary">
              <strong>{{ detail.project.name }}</strong> · 修订号 {{ detail.project.revision }}
              <template v-if="detail.project.currentVersionNumber != null"> · 规则版本 v{{ detail.project.currentVersionNumber }}</template>
            </p>
            <p v-if="detail.draftValidation.valid === false" role="status">当前草稿尚未通过规则校验。</p>
          </template>
          <form v-if="!selectedId || detail" @submit.prevent="saveProject">
            <label>
              项目名称
              <input v-model="name" type="text" maxlength="120" required :disabled="saving || loadingDetail"
                data-testid="cloud-project-name" />
            </label>
            <label>
              站点基准地址
              <input v-model="baseUrl" type="url" maxlength="512" required :disabled="saving || loadingDetail"
                data-testid="cloud-project-base-url" />
            </label>
            <label>
              采集策略
              <select v-model="strategy" :disabled="saving || loadingDetail" data-testid="cloud-project-strategy">
                <option value="http">HTTP</option>
                <option value="dynamic">动态</option>
              </select>
            </label>
            <details>
              <summary>{{ detail ? '编辑草稿规则 JSON' : '初始规则 JSON（可选）' }}</summary>
              <label>
                规则 JSON
                <textarea v-model="draftJson" spellcheck="false" rows="10" :disabled="saving || loadingDetail"
                  data-testid="cloud-project-draft"></textarea>
              </label>
            </details>
            <div class="cloud-actions">
              <button type="submit" :disabled="saving || loadingDetail || conflict" data-testid="cloud-project-save">
                {{ saving ? '正在提交…' : detail ? '保存修改' : '创建项目' }}
              </button>
              <button v-if="conflict" type="button" :disabled="loadingDetail"
                data-testid="cloud-conflict-reload" @click="loadDetail">载入服务器版本</button>
            </div>
          </form>
          <p v-if="saveError" role="alert" data-testid="cloud-save-error">{{ saveError }}</p>
          <p v-if="status" role="status" data-testid="cloud-project-status">{{ status }}</p>
        </section>
        <CloudPackageImportPanel
          v-if="detail && detail.project.projectId === selectedId"
          :key="'sync-' + detail.project.projectId"
          :client="cloudSession.client"
          :project-id="detail.project.projectId"
          @imported="loadProjects"
          @updated="reloadSyncedProject"
        />
        <CloudChainJobsPanel
          v-if="detail && detail.project.projectId === selectedId"
          :key="'jobs-' + detail.project.projectId"
          :project="detail"
          :client="cloudSession.client"
        />
        <CloudPackageExportPanel
          v-if="detail && detail.project.projectId === selectedId"
          :key="'export-' + detail.project.projectId"
          :project="detail"
          :client="cloudSession.client"
        />
      </div>
    </div>
  </section>
</template>

<script setup lang="ts">
import { computed, onBeforeUnmount, onMounted, ref, shallowRef, watch } from 'vue';
import { RouterLink, useRoute, useRouter } from 'vue-router';
import { CloudApiError, type CloudProjectDetail, type CloudProjectSummary } from '../api/cloudClient';
import { cloudSession, signOutCloud } from '../cloudSession';
import CloudChainJobsPanel from '../components/workbench/CloudChainJobsPanel.vue';
import CloudPackageExportPanel from '../components/workbench/CloudPackageExportPanel.vue';
import CloudPackageImportPanel from '../components/workbench/CloudPackageImportPanel.vue';

const router = useRouter();
const route = useRoute();
const selectedId = computed(() => typeof route.query.projectId === 'string' ? route.query.projectId : '');
const projects = shallowRef<CloudProjectSummary[]>([]);
const detail = shallowRef<CloudProjectDetail | null>(null);
const name = ref('');
const baseUrl = ref('');
const strategy = ref<'http' | 'dynamic'>('http');
const draftJson = ref('');
const loadingList = ref(false);
const loadingDetail = ref(false);
const saving = ref(false);
const conflict = ref(false);
const listError = ref('');
const detailError = ref('');
const saveError = ref('');
const status = ref('');
let viewActive = true;
let listSequence = 0;
let detailSequence = 0;

watch(cloudSession, (session) => {
  if (session) return;
  projects.value = [];
  fillForm(null);
  if (route.name === 'cloud-workbench') void router.replace({ name: 'cloud-login' });
}, { flush: 'sync' });

watch(selectedId, () => {
  fillForm(null);
  conflict.value = false;
  saveError.value = '';
  status.value = '';
  void loadDetail();
}, { immediate: true });

onMounted(loadProjects);
onBeforeUnmount(() => { viewActive = false; });

function fillForm(project: CloudProjectDetail | null) {
  detail.value = project;
  name.value = project?.project.name ?? '';
  baseUrl.value = project?.project.baseUrl ?? '';
  strategy.value = project?.project.fetchStrategy === 'dynamic' ? 'dynamic' : 'http';
  draftJson.value = project ? JSON.stringify(project.draftSpec, null, 2) : '';
}

function message(error: unknown) {
  if (error instanceof CloudApiError) {
    if (error.status === 403) return '当前账号无权访问此项目或执行该操作。';
    if (error.status === 404) return '云端项目不存在。';
  }
  return error instanceof Error ? error.message : String(error);
}

async function loadProjects() {
  const session = cloudSession.value;
  if (!session) return;
  const sequence = ++listSequence;
  const current = () => viewActive && session === cloudSession.value && sequence === listSequence;
  loadingList.value = true;
  listError.value = '';
  try {
    const items = await session.client.listProjects();
    if (current()) projects.value = items;
  } catch (error) {
    if (current()) listError.value = message(error);
  } finally {
    if (current()) loadingList.value = false;
  }
}

async function loadDetail() {
  const session = cloudSession.value;
  const id = selectedId.value;
  const sequence = ++detailSequence;
  const current = () => viewActive && session === cloudSession.value && sequence === detailSequence;
  detailError.value = '';
  loadingDetail.value = Boolean(session && id);
  if (!session || !id) return;
  try {
    const item = await session.client.getProject(id);
    if (current()) {
      fillForm(item);
      conflict.value = false;
      saveError.value = '';
    }
  } catch (error) {
    if (current()) {
      if (error instanceof CloudApiError && (error.status === 403 || error.status === 404)) fillForm(null);
      detailError.value = message(error);
    }
  } finally {
    if (current()) loadingDetail.value = false;
  }
}

function reloadSyncedProject() {
  void loadProjects();
  void loadDetail();
}

function parseDraft(): Record<string, unknown> {
  let value: unknown;
  try {
    value = JSON.parse(draftJson.value);
  } catch {
    throw new Error('请输入有效的规则 JSON。');
  }
  if (typeof value !== 'object' || value === null || Array.isArray(value)) throw new Error('规则 JSON 必须是对象。');
  return value as Record<string, unknown>;
}

async function saveProject() {
  const session = cloudSession.value;
  const id = selectedId.value;
  const existing = detail.value;
  const sequence = detailSequence;
  if (!session || saving.value || conflict.value || (id && !existing)) return;
  const currentSession = () => viewActive && session === cloudSession.value;
  const currentForm = () => currentSession() && sequence === detailSequence;

  saving.value = true;
  saveError.value = '';
  status.value = '';
  try {
    const fields = { name: name.value.trim(), baseUrl: baseUrl.value.trim(), fetchStrategy: strategy.value };
    if (!fields.name) throw new Error('请输入项目名称。');
    const project = existing
      ? await session.client.updateProject(id, {
        name: fields.name === existing.project.name ? undefined : fields.name,
        baseUrl: fields.baseUrl === existing.project.baseUrl ? undefined : fields.baseUrl,
        fetchStrategy: fields.fetchStrategy === existing.project.fetchStrategy ? undefined : fields.fetchStrategy,
        expectedRevision: existing.project.revision,
        draftSpec: draftJson.value === JSON.stringify(existing.draftSpec, null, 2) ? undefined : parseDraft(),
      })
      : await session.client.createProject({ ...fields, initialSpec: draftJson.value.trim() ? parseDraft() : undefined });
    if (!currentSession()) return;
    projects.value = [project.project, ...projects.value.filter((item) => item.projectId !== project.project.projectId)];
    void loadProjects();
    if (!currentForm()) return;
    if (existing) {
      fillForm(project);
      status.value = '项目修改已保存。';
    } else {
      await router.replace({ name: 'cloud-workbench', query: { projectId: project.project.projectId } });
    }
  } catch (error) {
    if (!currentForm()) return;
    if (error instanceof CloudApiError && error.code === 'REVISION_CONFLICT') {
      conflict.value = true;
      saveError.value = '项目已在其他会话更新。当前输入已保留，可载入服务器版本后重新编辑。';
    } else {
      if (error instanceof CloudApiError && (error.status === 403 || error.status === 404)) fillForm(null);
      saveError.value = message(error);
    }
  } finally {
    if (currentSession()) saving.value = false;
  }
}
</script>

<style scoped>
.cloud-heading, .cloud-actions { display: flex; flex-wrap: wrap; align-items: center; justify-content: space-between; gap: 0.6rem; }
.cloud-heading h2, .cloud-heading h3 { margin: 0; }
.cloud-projects { display: grid; grid-template-columns: minmax(12rem, 1fr) minmax(0, 2fr); gap: 1rem; align-items: start; }
.cloud-project-main { min-width: 0; }
.project-list { padding: 0; list-style: none; }
.project-list a { display: block; padding: 0.45rem; overflow-wrap: anywhere; }
.project-list a[aria-current="page"] { background: #eff6ff; font-weight: 600; }
label, form { display: grid; gap: 0.5rem; }
input, select, textarea { box-sizing: border-box; width: 100%; min-width: 0; padding: 0.4rem; }
details label { margin-top: 0.4rem; }
.cloud-actions { justify-content: start; }
[role="alert"] { color: #b91c1c; }
@media (max-width: 650px) { .cloud-projects { grid-template-columns: 1fr; } }
</style>
