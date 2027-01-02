<script setup lang="ts">
import { computed, ref } from 'vue';
import { api, type ProjectDetail } from '../api';

const emit = defineEmits<{ close: []; imported: [project: ProjectDetail] }>();

const rawJson = ref('');
const projectName = ref('');
const loading = ref(false);
const error = ref('');
const diagnostics = ref<any[]>([]);
const advisories = ref<Array<{ level: string; code: string; message: string }>>([]);

interface PreScreenInfo {
  verdict: 'ok' | 'caution' | 'discourage';
  label: string;
  items: Array<{ level: 'caution' | 'discourage'; code: string; message: string }>;
}

const preScreen = computed<PreScreenInfo | null>(() => {
  const txt = rawJson.value.trim();
  if (!txt) return null;
  let parsed: any;
  try {
    parsed = JSON.parse(txt);
  } catch {
    return null;
  }
  const src = Array.isArray(parsed) ? parsed[0] : parsed;
  if (!src || typeof src !== 'object') return null;

  const items: PreScreenInfo['items'] = [];
  const add = (level: 'caution' | 'discourage', code: string, message: string) => {
    items.push({ level, code, message });
  };

  const btype = src.bookSourceType;
  if (btype !== undefined && btype !== null && btype !== 0 && btype !== '0') {
    add('discourage', 'NON_NOVEL_SOURCE_TYPE', '非纯文本小说源（漫画/有声/文件下载），本工具仅支持小说文本书源。');
  } else if (/(?:漫画|漫读|漫畫|comic|wnacg)/i.test(String(src.bookSourceName || ''))) {
    add('caution', 'SUSPECTED_COMIC_BY_NAME', '书源名称疑似漫画源（但 bookSourceType 标为 0），本工具仅支持小说文本。');
  }
  const rawUrl = String(src.bookSourceUrl || '').split('#')[0].trim();
  if (!/^https?:\/\/[^/\s]+/i.test(rawUrl)) {
    add('discourage', 'AGGREGATOR_OR_INVALID_URL', 'bookSourceUrl 非有效 HTTP(S) 域名（常见于聚合壳或本地脚本源）。');
  }
  if (src.loginUrl || src.loginUi) {
    add('discourage', 'LOGIN_OR_VIP_REQUIRED', '包含 loginUrl/loginUi（需登录或 VIP 账号），不适合免登录声明式改造。');
  }
  const blob = JSON.stringify(src);
  if (/\b(?:privPkcs8|CryptoJS|AES|decrypt|PKCS\d*|RSA)\b/i.test(blob)) {
    add('discourage', 'CRYPTO_JS_REQUIRED', '疑似包含加密/私钥解密逻辑（PKCS8/CryptoJS/AES/RSA），声明式规则无法执行。');
  }
  if (/@webjs\b|"webView"\s*:\s*true\b|"webJs"\s*:\s*"[^"]+"/i.test(blob)) {
    add('discourage', 'WEBVIEW_JS_REQUIRED', '依赖 @webjs 或 webView 渲染，不在声明式支持范围内。');
  }
  const hasJs = /@js:|<js>|<\/js>|java\.ajax/i.test(blob);
  const urlBlob = `${rawUrl} ${src.searchUrl || ''}`;
  if (hasJs && /(?:api-www\.|app-api\.|minipapi\.|\/api\/)/i.test(urlBlob)) {
    add('discourage', 'PRIVATE_API_JS_SOURCE', '调用私有 App/JSON API 并依赖 JS，建议改找静态 HTML 镜像站。');
  } else if (hasJs) {
    add('caution', 'CONTAINS_JS_SCRIPTS', '含 @js:/<js>/java.ajax 脚本；建议直接用站点网址重新生成声明式规则。');
  }

  const verdict: PreScreenInfo['verdict'] = items.some(it => it.level === 'discourage')
    ? 'discourage'
    : items.some(it => it.level === 'caution')
      ? 'caution'
      : 'ok';

  return {
    verdict,
    label: verdict === 'discourage' ? '劝退' : verdict === 'caution' ? '谨慎' : '适合声明式改造',
    items,
  };
});

async function doImport() {
  if (!rawJson.value.trim()) {
    error.value = '请粘贴 Legado 书源 JSON';
    return;
  }
  loading.value = true;
  error.value = '';
  diagnostics.value = [];
  advisories.value = [];
  try {
    const res = await api.importLegado({
      rawJson: rawJson.value,
      index: 0,
      projectName: projectName.value.trim() || undefined,
      createProject: true,
    });
    diagnostics.value = res.importResult?.diagnostics || [];
    advisories.value = res.importResult?.advisories || [];
    if (res.project) {
      emit('imported', res.project);
      if (diagnostics.value.length === 0 && advisories.value.length === 0) {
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
        <div
          v-if="preScreen"
          :class="['notice', preScreen.verdict === 'discourage' ? 'err' : preScreen.verdict === 'ok' ? 'ok' : '']"
          :style="preScreen.verdict === 'caution' ? 'border-color: rgba(241, 196, 15, 0.45); color: var(--warn);' : ''"
        >
          <div class="row" style="gap: 6px; margin-bottom: 4px;">
            <span :class="['badge', preScreen.verdict === 'discourage' ? 'err' : preScreen.verdict === 'ok' ? 'ok' : 'warn']">
              {{ preScreen.label }}
            </span>
            <strong>导入前预筛</strong>
          </div>
          <ul v-if="preScreen.items.length" style="margin: 4px 0 0; padding-left: 18px; font-size: 12px;">
            <li v-for="(it, idx) in preScreen.items" :key="idx">[{{ it.code }}] {{ it.message }}</li>
          </ul>
          <div v-else style="font-size: 12px;">未发现加密、私有 API、登录或 JS 依赖，可直接导入并验证。</div>
        </div>
        <div v-if="error" class="notice err">{{ error }}</div>
        <div v-if="advisories.length" class="notice err">
          <strong>预筛提示：</strong>
          <ul style="margin: 6px 0 0; padding-left: 18px; font-size: 12px;">
            <li v-for="(a, idx) in advisories" :key="`adv-${idx}`">[{{ a.code }}] {{ a.message }}</li>
          </ul>
        </div>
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
