<script setup lang="ts">
import { ref, computed, watch } from 'vue';
import { api, type ProjectDetail, type StageName } from '../api';

const props = defineProps<{ project: ProjectDetail }>();
const emit = defineEmits<{ updated: [project: ProjectDetail]; status: [msg: string, isErr?: boolean] }>();

const keyword = ref(props.project.lastKeyword || '');
const bookUrl = ref('');
const fetchMode = ref<'auto' | 'http' | 'browser'>('auto');
const crawling = ref(false);
const openingBrowser = ref(false);
const crawlNotes = ref<string[]>([]);

// Single-stage fetch/paste drawer
const activeStage = ref<StageName | null>(null);
const stageUrl = ref('');
const stageCharset = ref<'auto' | 'utf-8' | 'gbk'>('auto');
const stagePageIndex = ref(0);
const stageHtml = ref('');
const fetchingStage = ref(false);

watch(() => props.project.id, () => {
  keyword.value = props.project.lastKeyword || '';
  bookUrl.value = '';
  crawlNotes.value = [];
  activeStage.value = null;
});

const stages: { key: StageName; label: string }[] = [
  { key: 'search', label: '搜索页' },
  { key: 'detail', label: '详情页' },
  { key: 'toc', label: '目录页' },
  { key: 'content', label: '正文页' },
  { key: 'explore', label: '发现页' },
];

const snapByStage = computed(() => {
  const m: Record<string, typeof props.project.snapshots> = {};
  for (const s of props.project.snapshots) {
    (m[s.stage] ||= []).push(s);
  }
  return m;
});

function openStageEditor(st: StageName) {
  if (activeStage.value === st) {
    activeStage.value = null;
    return;
  }
  activeStage.value = st;
  const existing = snapByStage.value[st]?.[0];
  stageUrl.value = existing?.pageUrl || (st === 'detail' && bookUrl.value ? bookUrl.value : props.project.baseUrl);
  stagePageIndex.value = 0;
  stageHtml.value = '';
}

async function runAutoCrawl() {
  crawling.value = true;
  crawlNotes.value = [];
  try {
    const res = await api.autoCrawl(props.project.id, {
      baseUrl: props.project.baseUrl,
      keyword: keyword.value.trim(),
      bookUrl: bookUrl.value.trim() || undefined,
      mode: fetchMode.value,
    });
    crawlNotes.value = res.notes || [];
    emit('updated', res.project);
    emit('status', `已自动抓取 ${res.saved.length} 个页面样本`);
  } catch (e: any) {
    emit('status', `抓取失败：${e.message}`, true);
  } finally {
    crawling.value = false;
  }
}

async function runStageFetch(pasteOnly: boolean) {
  if (!activeStage.value) return;
  if (!stageUrl.value.trim()) {
    emit('status', '请填写该阶段的页面 URL', true);
    return;
  }
  fetchingStage.value = true;
  try {
    const res = await api.fetchStage(props.project.id, {
      stage: activeStage.value,
      pageUrl: stageUrl.value.trim(),
      pageIndex: Number(stagePageIndex.value) || 0,
      mode: fetchMode.value,
      charset: stageCharset.value,
      html: pasteOnly ? stageHtml.value : undefined,
    });
    emit('updated', res.project);
    emit('status', `${activeStage.value}[p${stagePageIndex.value}] 样本已保存 (${res.snapshot.charset}, ${res.snapshot.sampleFormat})`);
    if (pasteOnly) stageHtml.value = '';
  } catch (e: any) {
    emit('status', `采集失败：${e.message}`, true);
  } finally {
    fetchingStage.value = false;
  }
}

async function openLoginBrowser() {
  openingBrowser.value = true;
  emit('status', '已打开浏览器窗口，请完成登录/验证后关闭窗口...');
  try {
    const res = await api.openBrowser(props.project.id, props.project.baseUrl);
    emit('status', `浏览器已关闭，已保存 ${res.savedCookies} 条 Cookie`);
  } catch (e: any) {
    emit('status', `打开浏览器失败：${e.message}`, true);
  } finally {
    openingBrowser.value = false;
  }
}
</script>

<template>
  <div class="card">
    <div class="card-title">
      <span>1. 页面采集（兼容本机代理 / 自动回退 Playwright）</span>
      <div class="row">
        <button :disabled="openingBrowser" @click="openLoginBrowser" title="打开独立浏览器登录或过验证，关闭后自动复用 Cookie">
          {{ openingBrowser ? '等待关窗...' : '打开浏览器登录' }}
        </button>
      </div>
    </div>

    <div class="row" style="align-items: flex-end;">
      <div class="field" style="flex: 1; min-width: 140px;">
        <label>搜索关键词</label>
        <input v-model="keyword" placeholder="例如：凡人 / 剑来" />
      </div>
      <div class="field" style="flex: 2; min-width: 220px;">
        <label>书籍详情页 URL（可选，跳过搜索或搜索失效时直达）</label>
        <input v-model="bookUrl" placeholder="https://example.com/book/123.html" />
      </div>
      <div class="field" style="width: 110px;">
        <label>抓取模式</label>
        <select v-model="fetchMode">
          <option value="auto">智能回退</option>
          <option value="http">仅 HTTP</option>
          <option value="browser">Playwright</option>
        </select>
      </div>
      <button class="primary" :disabled="crawling" @click="runAutoCrawl">
        {{ crawling ? '抓取中...' : '一键抓四段+发现' }}
      </button>
    </div>

    <div class="row" style="margin-top: 10px;">
      <button
        v-for="st in stages"
        :key="st.key"
        :style="activeStage === st.key ? 'border-color: var(--accent)' : ''"
        @click="openStageEditor(st.key)"
      >
        <span>{{ st.label }}</span>
        <span
          v-if="snapByStage[st.key]?.length"
          class="badge ok"
          style="margin-left: 6px; padding: 0 6px; font-size: 11px;"
        >
          {{ snapByStage[st.key].length }}页 · {{ snapByStage[st.key][0].charset }}
        </span>
        <span v-else class="badge" style="margin-left: 6px; padding: 0 6px; font-size: 11px;">未抓</span>
      </button>
    </div>

    <div v-if="activeStage" class="card" style="margin-top: 10px; background: var(--panel-alt);">
      <div class="row" style="align-items: flex-end;">
        <div class="field" style="flex: 1; min-width: 240px;">
          <label>{{ stages.find(s => s.key === activeStage)?.label }} URL</label>
          <input v-model="stageUrl" placeholder="https://..." />
        </div>
        <div class="field" style="width: 85px;">
          <label>页码索引</label>
          <input v-model.number="stagePageIndex" type="number" min="0" max="5" />
        </div>
        <div class="field" style="width: 95px;">
          <label>编码</label>
          <select v-model="stageCharset">
            <option value="auto">自动</option>
            <option value="utf-8">UTF-8</option>
            <option value="gbk">GBK</option>
          </select>
        </div>
        <button class="primary" :disabled="fetchingStage" @click="runStageFetch(false)">
          {{ fetchingStage ? '抓取中...' : '抓取 URL' }}
        </button>
      </div>
      <div class="field" style="margin-top: 8px;">
        <label>或直接粘贴该页 HTML / JSON 源代码（适用于需要手动复制的场景）</label>
        <textarea v-model="stageHtml" rows="4" placeholder="粘贴 <!doctype html>... 或 JSON"></textarea>
        <div class="row" style="justify-content: flex-end; margin-top: 4px;">
          <button :disabled="fetchingStage || !stageHtml.trim()" @click="runStageFetch(true)">保存粘贴内容</button>
        </div>
      </div>
    </div>

    <div v-if="crawlNotes.length" class="notice" style="margin-top: 10px;">
      <div v-for="(n, idx) in crawlNotes" :key="idx">• {{ n }}</div>
    </div>
  </div>
</template>
