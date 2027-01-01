<script setup lang="ts">
import { ref, computed } from 'vue';
import { api, type PreflightBatchResult, type PreflightSiteResult, type ProjectDetail } from '../api';

const emit = defineEmits<{ close: []; created: [project: ProjectDetail] }>();

const rawUrls = ref('');
const deepSample = ref(true);
const running = ref(false);
const error = ref('');
const report = ref<PreflightBatchResult | null>(null);
const createdUrls = ref<Record<string, boolean>>({});
const creatingAll = ref(false);

const parsedUrls = computed(() =>
  rawUrls.value
    .split(/[\r\n,;]+/)
    .map((s) => s.trim())
    .filter(Boolean)
    .slice(0, 20),
);

const recommendedPending = computed(() =>
  (report.value?.results || []).filter(
    (r) => r.verdict === 'recommended' && !createdUrls.value[r.normalizedUrl],
  ),
);

function searchLabel(mode: PreflightSiteResult['searchMode']) {
  if (mode === 'form') return '搜索: 表单';
  if (mode === 'js_inline') return '搜索: 内联JS';
  if (mode === 'js_external') return '搜索: 外链JS';
  return '搜索: 未发现';
}

function verdictClass(v: PreflightSiteResult['verdict']) {
  if (v === 'recommended') return 'ok';
  if (v === 'caution') return 'warn';
  return 'err';
}

function pickSiteName(item: PreflightSiteResult): string {
  const cleanTitle = (item.title || '').split(/[-_|]/)[0]?.trim();
  if (cleanTitle && cleanTitle.length <= 24) return cleanTitle;
  try {
    return new URL(item.finalUrl || item.normalizedUrl).hostname;
  } catch {
    return item.normalizedUrl;
  }
}

async function runPreflight() {
  if (!parsedUrls.value.length) {
    error.value = '请至少输入 1 个网址（每行一个，最多 20 个）';
    return;
  }
  running.value = true;
  error.value = '';
  report.value = null;
  try {
    report.value = await api.preflightSites({
      urls: parsedUrls.value,
      deepSample: deepSample.value,
      timeoutSeconds: 10,
    });
  } catch (e: any) {
    error.value = e.message || String(e);
  } finally {
    running.value = false;
  }
}

async function createOne(item: PreflightSiteResult) {
  if (createdUrls.value[item.normalizedUrl]) return;
  try {
    const proj = await api.createProject({
      name: pickSiteName(item),
      baseUrl: item.finalUrl.replace(/#.*$/, ''),
    });
    createdUrls.value = { ...createdUrls.value, [item.normalizedUrl]: true };
    emit('created', proj);
  } catch (e: any) {
    error.value = `创建项目失败 (${item.url})：${e.message}`;
  }
}

async function createAllRecommended() {
  creatingAll.value = true;
  try {
    for (const item of recommendedPending.value) {
      await createOne(item);
    }
  } finally {
    creatingAll.value = false;
  }
}
</script>

<template>
  <div class="modal-mask" @click.self="emit('close')">
    <div class="modal" style="width: min(860px, 94vw); max-height: 88vh;">
      <div class="card-title" style="font-size: 15px;">
        <span>批量体检选站（防踩坑预筛）</span>
        <button class="ghost" @click="emit('close')">✕</button>
      </div>

      <div style="display: flex; flex-direction: column; gap: 10px;">
        <div class="field">
          <label>粘贴候选小说站网址（每行一个，最多 20 个；纯 HTTP 快速预筛，绝不绕过反爬/付费墙）</label>
          <textarea
            v-model="rawUrls"
            rows="5"
            placeholder="https://www.baishuwu.org/&#10;https://chunsebooks.net/&#10;https://tongquet.com/&#10;https://www.bqgicq.cc/"
          ></textarea>
        </div>

        <div class="row" style="justify-content: space-between;">
          <label class="row" style="gap: 6px; font-size: 12.5px; color: var(--muted); cursor: pointer;">
            <input v-model="deepSample" type="checkbox" style="padding: 0;" />
            <span>深度抽检第一章正文（自动识破字体混淆、跨域跳转 SPA 壳）</span>
          </label>
          <div class="row">
            <span class="muted" style="font-size: 12px;">已识别 {{ parsedUrls.length }} 个网址</span>
            <button class="primary" :disabled="running || !parsedUrls.length" @click="runPreflight">
              {{ running ? '体检中...' : '开始批量体检' }}
            </button>
          </div>
        </div>

        <div v-if="error" class="notice err">{{ error }}</div>

        <template v-if="report">
          <div class="notice row" style="justify-content: space-between;">
            <div class="row">
              <strong>体检结果（共 {{ report.total }} 站）</strong>
              <span class="badge ok">推荐生成 {{ report.recommended }}</span>
              <span class="badge warn">谨慎尝试 {{ report.caution }}</span>
              <span class="badge err">建议放弃 {{ report.reject }}</span>
            </div>
            <button
              v-if="recommendedPending.length"
              class="success"
              :disabled="creatingAll"
              @click="createAllRecommended"
            >
              {{ creatingAll ? '创建中...' : `一键为全部推荐站建项目 (${recommendedPending.length})` }}
            </button>
          </div>

          <div style="display: flex; flex-direction: column; gap: 8px; max-height: 46vh; overflow-y: auto; padding-right: 2px;">
            <div
              v-for="item in report.results"
              :key="item.normalizedUrl"
              class="card"
              style="padding: 10px 12px; background: var(--panel-alt);"
            >
              <div class="row" style="justify-content: space-between; align-items: flex-start; gap: 10px;">
                <div style="min-width: 0; flex: 1;">
                  <div class="row" style="gap: 6px;">
                    <span :class="['badge', verdictClass(item.verdict)]">{{ item.verdictLabel }}</span>
                    <strong>{{ item.title || item.normalizedUrl }}</strong>
                    <span v-if="item.statusCode" class="muted" style="font-size: 11.5px;">
                      HTTP {{ item.statusCode }} · {{ item.charset || '?' }} · {{ item.latencyMs }}ms
                    </span>
                  </div>
                  <div class="muted" style="font-size: 11.5px; margin-top: 2px; word-break: break-all;">
                    {{ item.url }}
                    <span v-if="item.finalUrl && item.finalUrl !== item.normalizedUrl"> → {{ item.finalUrl }}</span>
                  </div>
                </div>
                <button
                  :disabled="Boolean(createdUrls[item.normalizedUrl]) || item.verdict === 'reject'"
                  :class="item.verdict === 'recommended' ? 'primary' : ''"
                  @click="createOne(item)"
                >
                  {{ createdUrls[item.normalizedUrl] ? '已建项目' : '创建项目' }}
                </button>
              </div>

              <div class="row" style="margin-top: 6px; gap: 6px;">
                <span :class="['badge', item.searchMode !== 'none' ? 'ok' : '']">
                  {{ searchLabel(item.searchMode) }}
                </span>
                <span :class="['badge', item.exploreCount >= 2 ? 'ok' : '']">
                  发现: {{ item.exploreCount }} 分类
                </span>
                <span v-if="item.obfuscationRatio !== null" class="badge err">
                  正文: 疑似字体混淆 ({{ (item.obfuscationRatio * 100).toFixed(1) }}%)
                </span>
                <span v-else-if="item.proseChars !== null" class="badge ok">
                  正文: {{ item.proseChars }} 字正常
                </span>
                <span v-else class="badge">正文: 未抽检</span>
              </div>

              <div style="font-size: 12px; margin-top: 6px;" :style="{ color: item.verdict === 'reject' ? '#ffb3ba' : 'var(--text)' }">
                {{ item.reason }}
              </div>
              <ul v-if="item.issues.length > 1" style="margin: 4px 0 0; padding-left: 18px; font-size: 11.5px;" class="muted">
                <li v-for="(iss, idx) in item.issues" :key="idx">[{{ iss.code }}] {{ iss.message }}</li>
              </ul>
            </div>
          </div>
        </template>

        <div class="row" style="justify-content: flex-end; margin-top: 4px;">
          <button @click="emit('close')">关闭</button>
        </div>
      </div>
    </div>
  </div>
</template>
