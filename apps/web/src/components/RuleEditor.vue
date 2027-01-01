<script setup lang="ts">
import { ref, watch } from 'vue';
import { api, type ProjectDetail } from '../api';

const props = defineProps<{ project: ProjectDetail }>();
const emit = defineEmits<{ updated: [project: ProjectDetail]; status: [msg: string, isErr?: boolean] }>();

const mode = ref<'form' | 'json'>('form');
const rawJson = ref('');
const saving = ref(false);
const jsonError = ref('');

// Editable structured fields backed by local copy
const draft = ref<Record<string, any>>({});
const exploreCatsText = ref('');

function syncExploreText() {
  const cats = draft.value?.explore?.categories;
  if (Array.isArray(cats)) {
    exploreCatsText.value = cats.map((c: any) => `${c.title}::${c.url}`).join('\n');
  } else {
    exploreCatsText.value = '';
  }
}

function applyExploreText() {
  const lines = exploreCatsText.value
    .split(/\r?\n/)
    .map((l) => l.trim())
    .filter((l) => l && l.includes('::'));
  if (!lines.length) return;
  if (!draft.value.explore) {
    draft.value.explore = {
      method: 'GET',
      charset: 'utf-8',
      categories: [],
      listSelector: '',
      title: { selector: '', extract: 'text', scope: 'item' },
      bookUrl: { selector: '', extract: 'attr', attr: 'href', scope: 'item' },
    };
  }
  draft.value.explore.categories = lines.map((line) => {
    const idx = line.indexOf('::');
    return { title: line.slice(0, idx).trim(), url: line.slice(idx + 2).trim() };
  });
}

function clearExplore() {
  delete draft.value.explore;
  exploreCatsText.value = '';
}

function syncFromProject() {
  if (props.project.spec) {
    draft.value = JSON.parse(JSON.stringify(props.project.spec));
    rawJson.value = JSON.stringify(props.project.spec, null, 2);
  } else {
    draft.value = {};
    rawJson.value = '';
  }
  syncExploreText();
  jsonError.value = '';
}

watch(() => props.project.spec, syncFromProject, { immediate: true, deep: true });

function ensureStage(key: string) {
  if (!draft.value[key]) draft.value[key] = {};
  return draft.value[key];
}

function ensureField(stage: string, field: string) {
  const s = ensureStage(stage);
  if (!s[field]) s[field] = { selector: '', extract: 'text', scope: stage === 'toc' ? 'self' : 'item' };
  return s[field];
}

async function saveSpec() {
  saving.value = true;
  jsonError.value = '';
  try {
    let payload: any = null;
    if (mode.value === 'json') {
      payload = JSON.parse(rawJson.value);
    } else {
      applyExploreText();
      payload = draft.value;
    }
    const updated = await api.updateProject(props.project.id, { spec: payload });
    emit('updated', updated);
    emit('status', '规则已保存');
  } catch (e: any) {
    jsonError.value = e.message;
    emit('status', `保存失败：${e.message}`, true);
  } finally {
    saving.value = false;
  }
}

function switchMode(target: 'form' | 'json') {
  if (target === 'json' && mode.value === 'form') {
    rawJson.value = JSON.stringify(draft.value, null, 2);
  } else if (target === 'form' && mode.value === 'json' && rawJson.value.trim()) {
    try {
      draft.value = JSON.parse(rawJson.value);
      jsonError.value = '';
    } catch (e: any) {
      jsonError.value = `JSON 格式有误：${e.message}`;
      return;
    }
  }
  mode.value = target;
}
</script>

<template>
  <div class="card">
    <div class="card-title">
      <span>2. 规则编辑（SourceSpec）</span>
      <div class="row">
        <button :class="{ primary: mode === 'form' }" @click="switchMode('form')">简表</button>
        <button :class="{ primary: mode === 'json' }" @click="switchMode('json')">JSON</button>
        <button class="success" :disabled="saving || !project.spec && !rawJson.trim()" @click="saveSpec">
          {{ saving ? '保存中...' : '保存规则' }}
        </button>
      </div>
    </div>

    <div v-if="!project.spec && mode === 'form'" class="muted" style="padding: 16px 0;">
      暂无规则。请先在上方抓好页面，然后点击右侧「AI 生成并自修」或「启发式生成」。
    </div>

    <template v-else-if="mode === 'form'">
      <div style="display: flex; flex-direction: column; gap: 10px;">
        <div class="grid-2">
          <div class="field">
            <label>搜索 URL 模板（含 {keyword}）</label>
            <input v-model="ensureStage('search').urlTemplate" placeholder="https://.../search?q={keyword}" />
          </div>
          <div class="row">
            <div class="field" style="width: 85px;">
              <label>方法</label>
              <select v-model="ensureStage('search').method">
                <option value="GET">GET</option>
                <option value="POST">POST</option>
              </select>
            </div>
            <div class="field" style="width: 90px;">
              <label>请求编码</label>
              <select v-model="ensureStage('search').charset">
                <option value="utf-8">UTF-8</option>
                <option value="gbk">GBK</option>
              </select>
            </div>
            <div class="field" style="width: 95px;">
              <label>响应编码</label>
              <select v-model="draft.responseCharset">
                <option :value="undefined">默认</option>
                <option value="utf-8">UTF-8</option>
                <option value="gbk">GBK</option>
              </select>
            </div>
          </div>
        </div>

        <div class="grid-2">
          <div class="field">
            <label>搜索列表选择器</label>
            <input v-model="ensureStage('search').listSelector" />
          </div>
          <div class="field">
            <label>搜索书名 / 链接选择器</label>
            <div class="row">
              <input v-model="ensureField('search', 'title').selector" style="flex: 1;" placeholder="书名" />
              <input v-model="ensureField('search', 'bookUrl').selector" style="flex: 1;" placeholder="链接" />
            </div>
          </div>
        </div>

        <div class="grid-2">
          <div class="field">
            <label>详情页 书名 / 作者</label>
            <div class="row">
              <input v-model="ensureField('detail', 'title').selector" style="flex: 1;" placeholder="书名" />
              <input v-model="ensureField('detail', 'author').selector" style="flex: 1;" placeholder="作者" />
            </div>
          </div>
          <div class="field">
            <label>详情页 目录链接 (留空=同页目录)</label>
            <input v-model="ensureField('detail', 'tocUrl').selector" placeholder="a.toc" />
          </div>
        </div>

        <div class="grid-2">
          <div class="field">
            <label>目录列表选择器</label>
            <input v-model="ensureStage('toc').listSelector" />
          </div>
          <div class="row" style="align-items: flex-end;">
            <div class="field" style="flex: 1;">
              <label>目录下一页选择器（可选）</label>
              <input v-model="ensureField('toc', 'nextPageUrl').selector" placeholder="a.next" />
            </div>
            <label style="display: flex; align-items: center; gap: 6px; padding-bottom: 8px; cursor: pointer;">
              <input type="checkbox" v-model="ensureStage('toc').reverse" />
              <span>倒序</span>
            </label>
          </div>
        </div>

        <div class="grid-2">
          <div class="field">
            <label>正文标题选择器</label>
            <input v-model="ensureField('content', 'title').selector" />
          </div>
          <div class="field">
            <label>正文内容选择器</label>
            <input v-model="ensureField('content', 'body').selector" />
          </div>
        </div>

        <div style="border-top: 1px solid var(--border); padding-top: 10px; display: flex; flex-direction: column; gap: 8px;">
          <div class="row" style="justify-content: space-between;">
            <strong style="font-size: 12.5px;">发现页规则（Explore · 分类与榜单）</strong>
            <button v-if="draft.explore" class="ghost" style="font-size: 11.5px; padding: 2px 8px;" @click="clearExplore">清空发现</button>
          </div>
          <div class="field">
            <label>发现分类（每行一条：分类名::URL，支持 {page}）</label>
            <textarea
              v-model="exploreCatsText"
              rows="3"
              placeholder="热门::https://example.com/rank/hot&#10;完结::https://example.com/finish/{page}.html"
              @blur="applyExploreText"
            ></textarea>
          </div>
          <template v-if="draft.explore">
            <div class="grid-2">
              <div class="field">
                <label>发现列表选择器</label>
                <input v-model="draft.explore.listSelector" placeholder="article.book-card" />
              </div>
              <div class="field">
                <label>发现 书名 / 链接选择器</label>
                <div class="row">
                  <input v-model="ensureField('explore', 'title').selector" style="flex: 1;" placeholder="书名" />
                  <input v-model="ensureField('explore', 'bookUrl').selector" style="flex: 1;" placeholder="链接" />
                </div>
              </div>
            </div>
            <div class="grid-2">
              <div class="field">
                <label>发现 作者选择器（可选）</label>
                <input v-model="ensureField('explore', 'author').selector" placeholder=".author" />
              </div>
              <div class="field">
                <label>发现 封面选择器（可选）</label>
                <input v-model="ensureField('explore', 'coverUrl').selector" placeholder="img" />
              </div>
            </div>
          </template>
        </div>
      </div>
    </template>

    <template v-else>
      <textarea v-model="rawJson" rows="18" style="width: 100%;"></textarea>
    </template>

    <div v-if="jsonError" class="notice err" style="margin-top: 8px;">{{ jsonError }}</div>
  </div>
</template>
