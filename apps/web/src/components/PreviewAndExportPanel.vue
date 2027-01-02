<script setup lang="ts">
import { ref, computed, watch } from 'vue';
import {
  api,
  type CrossCheckResult,
  type EvalResult,
  type LegadoSharePayload,
  type ProjectDetail,
  type PushLegadoResult,
  type ReaderVerifyResult,
  type RoundTrace,
} from '../api';

const props = defineProps<{ project: ProjectDetail; aiConfigured: boolean; legadoConfigured: boolean }>();
const emit = defineEmits<{
  updated: [project: ProjectDetail];
  status: [msg: string, isErr?: boolean];
  openSettings: [];
}>();

const activeTab = ref<'search' | 'explore' | 'detail' | 'toc' | 'content' | 'diag'>('toc');
const runningGen = ref(false);
const runningTest = ref(false);
const runningCrossCheck = ref(false);
const runningRepair = ref(false);
const runningReader = ref(false);
const pushingPhone = ref(false);
const loadingShare = ref(false);
const exporting = ref(false);

const repairInstruction = ref('');
const rounds = ref<RoundTrace[]>([]);
const evalResult = ref<EvalResult | null>(props.project.lastTest);
const crossCheckResult = ref<CrossCheckResult | null>(null);
const readerResult = ref<ReaderVerifyResult | null>(props.project.readerTest);
const pushResult = ref<PushLegadoResult | null>(null);
const exportedJson = ref('');

// Phone share QR / link state
const showShare = ref(false);
const shareTab = ref<'offline' | 'lan'>('offline');
const lanQrMode = ref<'url' | 'scheme'>('url');
const shareData = ref<LegadoSharePayload | null>(null);
const selectedLanIp = ref('');

watch(() => props.project.id, () => {
  evalResult.value = props.project.lastTest;
  crossCheckResult.value = null;
  readerResult.value = props.project.readerTest;
  pushResult.value = null;
  rounds.value = [];
  exportedJson.value = '';
  repairInstruction.value = '';
  showShare.value = false;
  shareData.value = null;
});

watch(() => props.project.lastTest, (v) => {
  evalResult.value = v;
});

watch(() => props.project.spec, () => {
  shareData.value = null;
  exportedJson.value = '';
});

const stagesData = computed(() => evalResult.value?.chainResult?.stages || {});

const qualityWarnings = computed(() => evalResult.value?.qualityWarnings || []);
const gates = computed(() => evalResult.value?.gates || []);
const gatesPassedCount = computed(() => gates.value.filter(g => g.ok).length);
const checklist = computed(() => evalResult.value?.checklist || []);

const allDiags = computed(() => {
  if (!evalResult.value) return [];
  return [
    ...(evalResult.value.schemaErrors || []),
    ...(evalResult.value.adapterErrors || []),
    ...(evalResult.value.qualityWarnings || []),
    ...(evalResult.value.chainResult?.diagnostics || []),
    ...(evalResult.value.exploreResult?.diagnostics || []),
  ];
});

const exploreSummary = computed(() => evalResult.value?.stageSummaries?.explore);
const exploreItems = computed<any[]>(() => {
  const fromRes = evalResult.value?.exploreResult?.extracted;
  if (Array.isArray(fromRes)) return fromRes;
  const fromSumm = exploreSummary.value?.preview?.sample;
  return Array.isArray(fromSumm) ? fromSumm : [];
});
const exploreCats = computed<any[]>(() => {
  const cats = exploreSummary.value?.preview?.categories;
  if (Array.isArray(cats)) return cats;
  const specCats = props.project.spec?.explore?.categories;
  return Array.isArray(specCats) ? specCats : [];
});

async function runGenerate(useAi: boolean) {
  runningGen.value = true;
  try {
    const res = await api.generate(props.project.id, {
      keyword: props.project.lastKeyword,
      useAi,
      maxRounds: 3,
    });
    rounds.value = res.rounds || [];
    evalResult.value = res.eval;
    emit('updated', res.project);
    const ok = res.eval?.ok;
    emit('status', ok ? '生成并四段验证全部通过！' : '已生成当前最优草稿，可查看诊断或继续 AI 修复', !ok);
  } catch (e: any) {
    emit('status', `生成失败：${e.message}`, true);
  } finally {
    runningGen.value = false;
  }
}

async function runTest() {
  runningTest.value = true;
  try {
    const ev = await api.testProject(props.project.id, { keyword: props.project.lastKeyword });
    evalResult.value = ev;
    emit('status', ev.ok ? '四段联测与硬门禁全部通过' : '联测发现未通过门禁，请看诊断标签', !ev.ok);
  } catch (e: any) {
    emit('status', `测试失败：${e.message}`, true);
  } finally {
    runningTest.value = false;
  }
}

async function runCrossCheck() {
  runningCrossCheck.value = true;
  crossCheckResult.value = null;
  try {
    const res = await api.crossCheck(props.project.id);
    crossCheckResult.value = res;
    emit(
      'status',
      res.ok
        ? `在线抽检通过 (${res.passedCount}/${res.executedCount}, ${res.totalLatencyMs}ms)`
        : `在线抽检发现问题 (${res.failedCount} 项失败)`,
      !res.ok,
    );
  } catch (e: any) {
    emit('status', `在线抽检失败：${e.message}`, true);
  } finally {
    runningCrossCheck.value = false;
  }
}

async function runRepair() {
  runningRepair.value = true;
  try {
    const res = await api.repair(props.project.id, {
      keyword: props.project.lastKeyword,
      instruction: repairInstruction.value.trim() || '修复所有未通过阶段与兼容报错',
      maxRounds: 2,
    });
    rounds.value = res.rounds || [];
    evalResult.value = res.eval;
    emit('updated', res.project);
    emit('status', res.eval?.ok ? 'AI 修复并通过验证！' : 'AI 已尝试修复，仍需微调', !res.eval?.ok);
  } catch (e: any) {
    emit('status', `AI 修复失败：${e.message}`, true);
  } finally {
    runningRepair.value = false;
  }
}

async function pushToPhone() {
  if (!props.legadoConfigured) {
    emit('status', '请先在设置中填入手机 Legado Web 服务地址', true);
    emit('openSettings');
    return;
  }
  pushingPhone.value = true;
  pushResult.value = null;
  try {
    const res = await api.pushToLegado(props.project.id);
    pushResult.value = res;
    if (res.ok) {
      emit('status', `已推送「${res.sourceName || props.project.name}」到手机 Legado (${res.latencyMs}ms)`);
    } else {
      emit('status', res.error || '推送失败', true);
    }
  } catch (e: any) {
    emit('status', `推送失败：${e.message}`, true);
  } finally {
    pushingPhone.value = false;
  }
}

async function loadShare(lanIp?: string) {
  loadingShare.value = true;
  try {
    const data = await api.getLegadoShare(props.project.id, lanIp);
    shareData.value = data;
    selectedLanIp.value = data.selectedLanIp;
    if (!lanIp) {
      shareTab.value = data.recommendedMode === 'offline_qr' ? 'offline' : 'lan';
    }
  } catch (e: any) {
    emit('status', `生成二维码/链接失败：${e.message}`, true);
  } finally {
    loadingShare.value = false;
  }
}

async function toggleSharePanel() {
  if (showShare.value) {
    showShare.value = false;
    return;
  }
  showShare.value = true;
  if (!shareData.value) {
    await loadShare();
  }
}

async function copyText(text: string, label: string) {
  await navigator.clipboard.writeText(text);
  emit('status', `已复制${label}`);
}

async function fetchLegadoExport(): Promise<string | null> {
  exporting.value = true;
  try {
    const res = await api.exportLegado(props.project.id);
    exportedJson.value = res.content;
    return res.content;
  } catch (e: any) {
    emit('status', `导出失败：${e.message}`, true);
    return null;
  } finally {
    exporting.value = false;
  }
}

async function copyLegado() {
  const txt = exportedJson.value || (await fetchLegadoExport());
  if (!txt) return;
  await copyText(txt, ' Legado JSON');
}

async function downloadLegado() {
  const res = await api.exportLegado(props.project.id).catch((e: any) => {
    emit('status', `导出失败：${e.message}`, true);
    return null;
  });
  if (!res) return;
  exportedJson.value = res.content;
  const blob = new Blob([res.content], { type: 'application/json;charset=utf-8' });
  const a = document.createElement('a');
  a.href = URL.createObjectURL(blob);
  a.download = res.filename || 'legado-source.json';
  a.click();
  URL.revokeObjectURL(a.href);
  emit('status', `已下载 ${a.download}`);
}

async function verifyInReader() {
  runningReader.value = true;
  try {
    const res = await api.verifyReader(props.project.id, {
      keyword: props.project.lastKeyword,
    });
    readerResult.value = res;
    emit('status', res.ok ? 'Docker Reader 实测全部通过！' : 'Docker Reader 实测未完全通过', !res.ok);
  } catch (e: any) {
    emit('status', `Reader 实测出错：${e.message}`, true);
  } finally {
    runningReader.value = false;
  }
}
</script>

<template>
  <div class="card">
    <div class="card-title">
      <span>3. 生成、AI 自修与结果预览</span>
      <span v-if="evalResult" :class="['badge', evalResult.ok ? 'ok' : 'err']">
        <template v-if="gates.length">
          硬门禁 {{ gatesPassedCount }}/{{ gates.length }} {{ evalResult.ok ? '通过' : '未通过' }}
        </template>
        <template v-else>
          {{ evalResult.ok ? '全部通过' : '未通过' }} · 排序分 {{ evalResult.score }}
        </template>
      </span>
    </div>

    <div class="row" style="margin-bottom: 10px;">
      <button :disabled="runningGen || !project.snapshots.length" @click="runGenerate(false)">
        启发式生成
      </button>
      <button
        class="primary"
        :disabled="runningGen || !project.snapshots.length || !aiConfigured"
        :title="aiConfigured ? '蒸馏DOM → AI生成 → 自动联测 → 报错回喂自修(最多3轮)' : '请先在设置中配置 AI API'"
        @click="runGenerate(true)"
      >
        {{ runningGen ? 'AI 生成自修中...' : 'AI 自动生成并自修 (3轮)' }}
      </button>
      <button :disabled="runningTest || !project.spec" @click="runTest">
        {{ runningTest ? '测试中...' : '运行四段测试' }}
      </button>
      <button :disabled="runningCrossCheck || !project.spec" @click="runCrossCheck">
        {{ runningCrossCheck ? '抽检中...' : '在线抽检 (第2本书/第2分类/第2页)' }}
      </button>
    </div>

    <div v-if="gates.length || checklist.length" class="notice" style="margin-bottom: 12px; display: flex; flex-direction: column; gap: 6px;">
      <div v-if="gates.length" class="row" style="flex-wrap: wrap; gap: 6px;">
        <span
          v-for="g in gates"
          :key="g.id"
          :class="['badge', g.ok ? 'ok' : 'err']"
          :title="g.detail"
        >
          {{ g.ok ? '✓' : '✕' }} {{ g.label }}
        </span>
      </div>
      <div v-if="checklist.length" class="row" style="flex-wrap: wrap; gap: 8px; font-size: 12px;">
        <span
          v-for="c in checklist"
          :key="c.id"
          :style="{ color: c.status === 'pass' ? 'var(--ok)' : c.status === 'warn' ? 'var(--warn)' : 'var(--muted)' }"
          :title="c.detail"
        >
          {{ c.status === 'pass' ? '●' : c.status === 'warn' ? '▲' : '○' }} {{ c.label }}：{{ c.detail }}
        </span>
      </div>
    </div>

    <div v-if="crossCheckResult" class="notice" :class="crossCheckResult.ok ? 'ok' : 'err'" style="margin-bottom: 12px; display: flex; flex-direction: column; gap: 6px;">
      <div class="row" style="justify-content: space-between;">
        <strong>
          在线抽检：{{ crossCheckResult.ok ? '通过' : '未通过' }}
          ({{ crossCheckResult.passedCount }}/{{ crossCheckResult.executedCount }} 实测，跳过 {{ crossCheckResult.skippedCount }})
        </strong>
        <span class="muted" style="font-size: 11.5px;">{{ crossCheckResult.totalLatencyMs }}ms</span>
      </div>
      <div v-for="step in crossCheckResult.steps" :key="step.id" style="font-size: 12px;">
        <span :class="['badge', step.status === 'pass' ? 'ok' : step.status === 'fail' ? 'err' : '']" style="margin-right: 6px;">
          {{ step.status === 'pass' ? '✓' : step.status === 'fail' ? '✕' : '跳过' }} {{ step.label }}
        </span>
        <span v-if="step.status === 'pass' && step.id === 'second_book'">
          《{{ step.bookTitle }}》· {{ step.chapterCount }} 章 · {{ step.bodyChars }} 字 ({{ step.latencyMs }}ms)
        </span>
        <span v-else-if="step.status === 'pass' && step.id === 'second_category'">
          「{{ step.categoryTitle }}」命中 {{ step.matchCount }} 条：{{ (step.sampleTitles || []).join(' / ') }} ({{ step.latencyMs }}ms)
        </span>
        <span v-else-if="step.status === 'pass' && step.id === 'explore_page2'">
          「{{ step.categoryTitle }}」第2页新增 {{ step.newBookCount }} 本 / 共 {{ step.matchCount }} 条 ({{ step.latencyMs }}ms)
        </span>
        <span v-else class="muted">{{ step.error }}</span>
      </div>
    </div>

    <div class="row" style="margin-bottom: 12px;">
      <input
        v-model="repairInstruction"
        style="flex: 1; min-width: 220px;"
        placeholder="AI 微调/修复指令，例如：去掉正文末尾广告 / 目录倒序 / 修复作者提取"
        @keydown.enter="runRepair"
      />
      <button :disabled="runningRepair || !project.spec || !aiConfigured" @click="runRepair">
        {{ runningRepair ? '修复中...' : 'AI 修复' }}
      </button>
    </div>

    <div v-if="rounds.length" class="notice" style="margin-bottom: 12px;">
      <div class="card-title" style="margin-bottom: 4px; font-size: 12px;">迭代记录</div>
      <div v-for="r in rounds" :key="`${r.source}-${r.round}`" style="font-size: 12px; padding: 2px 0;">
        <span :class="['badge', r.ok ? 'ok' : 'warn']" style="margin-right: 6px;">
          {{ r.source === 'heuristic' ? '启发式' : `R${r.round}` }}
        </span>
        <span>{{ r.summary || (r.ok ? '通过' : '未通过') }}</span>
      </div>
    </div>

    <div v-if="qualityWarnings.length" style="display: flex; flex-direction: column; gap: 6px; margin-bottom: 12px;">
      <div
        v-for="(w, i) in qualityWarnings"
        :key="`qw-${i}`"
        :class="['notice', w.severity === 'error' ? 'err' : '']"
        :style="w.severity === 'error' ? '' : 'border-color: rgba(241, 196, 15, 0.45); color: var(--warn);'"
      >
        <strong>[{{ w.code }}]</strong> {{ w.message }}
      </div>
    </div>

    <div class="tabs">
      <button v-for="t in (['search', 'explore', 'detail', 'toc', 'content', 'diag'] as const)" :key="t"
        :class="['tab', { active: activeTab === t }]" @click="activeTab = t">
        {{ t === 'search' ? '搜索' : t === 'explore' ? '发现' : t === 'detail' ? '详情' : t === 'toc' ? '目录' : t === 'content' ? '正文' : `诊断 (${allDiags.length})` }}
      </button>
    </div>

    <div v-if="!evalResult" class="muted" style="padding: 12px 0;">
      尚未运行测试。生成规则后会自动在此展示四段预览结果。
    </div>

    <template v-else>
      <div v-if="activeTab === 'search'">
        <div v-if="Array.isArray(stagesData.search?.extracted)" style="display: flex; flex-direction: column; gap: 6px;">
          <div v-for="(item, i) in stagesData.search.extracted.slice(0, 8)" :key="i" class="notice">
            <strong>{{ item.title }}</strong> <span class="muted">{{ item.author }}</span>
            <div class="muted" style="font-size: 11.5px;">{{ item.bookUrl }}</div>
          </div>
          <div v-if="!stagesData.search.extracted.length" class="muted">搜索提取结果为空</div>
        </div>
        <div v-else class="muted">无搜索阶段结果</div>
      </div>

      <div v-else-if="activeTab === 'explore'">
        <div v-if="exploreCats.length" class="row" style="margin-bottom: 8px; flex-wrap: wrap;">
          <span v-for="(c, i) in exploreCats" :key="i" class="badge ok">{{ c.title }}</span>
        </div>
        <div v-if="exploreItems.length" style="display: flex; flex-direction: column; gap: 6px;">
          <div v-for="(item, i) in exploreItems.slice(0, 10)" :key="i" class="notice">
            <strong>{{ item.title }}</strong> <span class="muted">{{ item.author }}</span>
            <div class="muted" style="font-size: 11.5px;">{{ item.bookUrl }}</div>
          </div>
        </div>
        <div v-else class="muted">
          {{ exploreCats.length ? '已配置发现分类，抓取发现页样本并运行测试即可预览列表命中。' : '未配置发现规则。在「一键抓四段」后让 AI 自动生成，或在左侧简表中添加分类。' }}
        </div>
      </div>

      <div v-else-if="activeTab === 'detail'">
        <div v-if="stagesData.detail?.extracted" class="mono-box">{{ JSON.stringify(stagesData.detail.extracted, null, 2) }}</div>
        <div v-else class="muted">无详情阶段结果</div>
      </div>

      <div v-else-if="activeTab === 'toc'">
        <div v-if="stagesData.toc?.tocPagination" class="row" style="margin-bottom: 6px; font-size: 12px;">
          <span class="badge ok">已合并 {{ stagesData.toc.tocPagination.pagesMerged }} 页</span>
          <span class="badge">去重 {{ stagesData.toc.tocPagination.duplicateChaptersRemoved }} 条</span>
          <span class="badge">共 {{ stagesData.toc.tocPagination.totalUniqueChapters }} 章</span>
        </div>
        <ul v-if="Array.isArray(stagesData.toc?.extracted)" class="chapter-list">
          <li v-for="(ch, i) in stagesData.toc.extracted.slice(0, 80)" :key="i">
            <span>{{ i + 1 }}. {{ ch.title }}</span>
            <span class="muted" style="font-size: 11px;">{{ ch.chapterUrl }}</span>
          </li>
        </ul>
        <div v-else class="muted">无目录阶段结果</div>
      </div>

      <div v-else-if="activeTab === 'content'">
        <div v-if="stagesData.content?.pagination" class="row" style="margin-bottom: 6px; font-size: 12px;">
          <span class="badge">已合并 {{ stagesData.content.pagination.pagesMerged }} 页</span>
          <span class="badge">{{ stagesData.content.pagination.stopReason }}</span>
        </div>
        <div v-if="stagesData.content?.extracted?.title" style="font-weight: 600; margin-bottom: 6px;">
          {{ stagesData.content.extracted.title }}
        </div>
        <div v-if="stagesData.content?.extracted?.body" class="mono-box">{{ stagesData.content.extracted.body }}</div>
        <div v-else class="muted">无正文阶段结果</div>
      </div>

      <div v-else-if="activeTab === 'diag'">
        <div v-if="!allDiags.length" class="notice ok">零错误</div>
        <div v-else style="display: flex; flex-direction: column; gap: 6px;">
          <div v-for="(d, i) in allDiags" :key="i" class="notice err">
            <strong>[{{ d.code }}]</strong> {{ d.fieldPath ? `${d.fieldPath}: ` : '' }}{{ d.message }}
          </div>
        </div>
      </div>
    </template>

    <div style="border-top: 1px solid var(--border); margin-top: 14px; padding-top: 12px;">
      <div class="card-title">4. 手机真机验证与导出</div>
      <div class="row">
        <button class="success" :disabled="pushingPhone || !project.spec" @click="pushToPhone">
          {{ pushingPhone ? '推送中...' : '一键推送到手机 Legado' }}
        </button>
        <button class="primary" :disabled="loadingShare || !project.spec" @click="toggleSharePanel">
          {{ showShare ? '收起二维码 / 链接' : '二维码 / 链接导入' }}
        </button>
        <button :disabled="exporting || !project.spec" @click="copyLegado">复制 JSON</button>
        <button :disabled="exporting || !project.spec" @click="downloadLegado">下载 .json</button>
        <button :disabled="runningReader || !project.spec" @click="verifyInReader">
          {{ runningReader ? 'Reader 实测中...' : 'Docker Reader 实测' }}
        </button>
      </div>

      <div v-if="pushResult" :class="['notice', pushResult.ok ? 'ok' : 'err']" style="margin-top: 8px;">
        <span v-if="pushResult.ok">已直推「{{ pushResult.sourceName }}」到手机 Legado（{{ pushResult.latencyMs }}ms）</span>
        <span v-else>{{ pushResult.error }}</span>
      </div>

      <!-- QR & LAN Network Link Drawer -->
      <div v-if="showShare" class="card" style="margin-top: 10px; background: var(--panel-alt);">
        <div v-if="loadingShare" class="muted">正在生成二维码与导入链接...</div>
        <template v-else-if="shareData">
          <div class="tabs">
            <button :class="['tab', { active: shareTab === 'offline' }]" @click="shareTab = 'offline'">
              离线 JSON 二维码（零网络 / 免防火墙）
            </button>
            <button :class="['tab', { active: shareTab === 'lan' }]" @click="shareTab = 'lan'">
              局域网链接 & 二维码（yckceo 样式）
            </button>
          </div>

          <div v-if="shareTab === 'offline'">
            <div v-if="shareData.offlineQrReady && shareData.offlineQrSvg" class="row" style="align-items: flex-start; gap: 16px;">
              <img
                :src="shareData.offlineQrSvg"
                alt="离线 Legado 书源二维码"
                style="width: 220px; height: 220px; background: #fff; padding: 8px; border-radius: 8px;"
              />
              <div style="flex: 1; min-width: 180px; display: flex; flex-direction: column; gap: 8px;">
                <div class="row">
                  <span class="badge ok">可离线直扫</span>
                  <span class="badge">{{ shareData.minifiedBytes }} / {{ shareData.offlineQrMaxBytes }} 字节</span>
                </div>
                <div class="muted" style="font-size: 12.5px;">
                  直接包含完整书源 JSON，<strong>不需要同 Wi-Fi，也不受 Windows 防火墙影响</strong>。
                </div>
                <div style="font-size: 12.5px;">
                  用法：手机打开 Legado → 我的 → 书源管理 → 右上角菜单 →「二维码导入」→ 扫此码。
                </div>
              </div>
            </div>
            <div v-else class="notice err">
              该书源压缩后为 {{ shareData.minifiedBytes }} 字节（超过 {{ shareData.offlineQrMaxBytes }} 字节离线二维码建议上限），请切换到「局域网链接 & 二维码」标签页扫码，或直接使用「一键推送到手机 Legado」。
            </div>
          </div>

          <div v-else style="display: flex; flex-direction: column; gap: 10px;">
            <div v-if="!shareData.lanListening" class="notice" style="border-color: rgba(241, 196, 15, 0.45); color: var(--warn);">
              当前引擎仅监听 <code>127.0.0.1</code>（本机），手机暂时无法访问局域网链接。如需启用，请加 <code>-Lan</code> 重启：
              <code>.\scripts\start_local_engine.ps1 -Lan</code>（并在防火墙放行 TCP 18420）。
            </div>

            <div class="row" style="align-items: flex-end;">
              <div class="field" style="flex: 1; min-width: 160px;">
                <label>局域网 IP（已自动过滤 198.18.x.x 代理 Fake-IP）</label>
                <select v-if="shareData.lanIpCandidates.length" v-model="selectedLanIp" @change="loadShare(selectedLanIp)">
                  <option v-for="ip in shareData.lanIpCandidates" :key="ip" :value="ip">{{ ip }}</option>
                </select>
                <input v-else v-model="selectedLanIp" placeholder="例如 192.168.1.50" />
              </div>
              <button @click="loadShare(selectedLanIp)">刷新链接</button>
            </div>

            <div class="field">
              <label>网络导入地址（Legado → 书源管理 → 网络导入）</label>
              <div class="row">
                <input :value="shareData.lanJsonUrl" readonly style="flex: 1; min-width: 180px;" />
                <button @click="copyText(shareData.lanJsonUrl, '网络导入链接')">复制</button>
              </div>
            </div>

            <div class="field">
              <label>一键唤起链接（手机浏览器点击直接打开 Legado）</label>
              <div class="row">
                <input :value="shareData.legadoImportUrl" readonly style="flex: 1; min-width: 180px;" />
                <button @click="copyText(shareData.legadoImportUrl, '一键导入链接')">复制</button>
                <a :href="shareData.legadoImportUrl" class="badge ok" style="text-decoration: none; padding: 5px 10px;">唤起 Legado</a>
              </div>
            </div>

            <div class="row" style="align-items: flex-start; gap: 16px;">
              <img
                :src="lanQrMode === 'url' ? shareData.lanUrlQrSvg : shareData.legadoImportQrSvg"
                alt="局域网书源导入二维码"
                style="width: 180px; height: 180px; background: #fff; padding: 6px; border-radius: 8px;"
              />
              <div style="display: flex; flex-direction: column; gap: 8px;">
                <div class="row">
                  <button :class="{ primary: lanQrMode === 'url' }" @click="lanQrMode = 'url'">网络地址码</button>
                  <button :class="{ primary: lanQrMode === 'scheme' }" @click="lanQrMode = 'scheme'">legado:// 唤起码</button>
                </div>
                <div class="muted" style="font-size: 12px;">
                  {{ lanQrMode === 'url' ? '推荐用 Legado「二维码导入」扫描（直接拉取 JSON 地址）。' : '推荐用手机系统相机扫描，自动唤起 Legado 导入确认框。' }}
                </div>
              </div>
            </div>
          </div>
        </template>
      </div>

      <div v-if="readerResult" style="margin-top: 10px; display: flex; flex-direction: column; gap: 6px;">
        <div class="row">
          <span :class="['badge', readerResult.ok ? 'ok' : 'err']">
            {{ readerResult.ok ? 'Reader 实测通过' : 'Reader 实测未通过' }}
          </span>
          <span v-for="st in readerResult.steps" :key="st.step" :class="['badge', st.ok ? 'ok' : 'err']">
            {{ st.step }} {{ st.ok ? '✓' : '✕' }} {{ st.latencyMs }}ms
          </span>
        </div>
        <div v-if="readerResult.steps.find(s => s.error)" class="notice err">
          {{ readerResult.steps.find(s => s.error)?.step }}: {{ readerResult.steps.find(s => s.error)?.error }}
        </div>
        <div v-if="readerResult.steps.find(s => s.step === 'content' && s.preview?.snippet)" class="mono-box" style="max-height: 140px;">
          {{ readerResult.steps.find(s => s.step === 'content')?.preview?.snippet }}
        </div>
      </div>
    </div>
  </div>
</template>
