<template>
  <details class="legado-import-links">
    <summary>网络导入与一键导入</summary>
    <form v-if="!publishedUrl" class="link-form" @submit.prevent="verifyHostedFile">
      <p>将下载的 JSON 放到手机可访问的 HTTPS 地址，再在这里核对文件。</p>
      <label>
        已托管的书源地址
        <input
          v-model="hostedInput"
          type="text"
          inputmode="url"
          placeholder="https://example.com/book-sources.json"
          data-testid="legado-hosted-url"
        />
      </label>
      <button type="submit" :disabled="checking || !hostedInput.trim()" data-testid="legado-verify-hosted-url">
        {{ checking ? '正在校验' : '校验链接' }}
      </button>
    </form>
    <p v-else>在阅读 App 的书源管理里选择「网络导入」，或在装有阅读 App 的手机上点击一键导入。</p>

    <div v-if="verifiedUrl" class="link-actions">
      <label>
        网络导入地址
        <input :value="verifiedUrl" readonly data-testid="legado-network-url" @focus="selectAddress" />
      </label>
      <button type="button" data-testid="legado-copy-network-url" @click="copyAddress">复制网络导入地址</button>
      <a class="import-app" :href="appUrl" data-testid="legado-one-click-import">阅读 App 一键导入</a>
    </div>
    <button
      v-else-if="publishedUrl"
      type="button"
      :disabled="checking"
      data-testid="legado-verify-published-url"
      @click="verifyHostedFile"
    >
      {{ checking ? '正在校验' : '校验并显示导入地址' }}
    </button>
    <p v-if="error" class="link-error" role="alert">{{ error }}</p>
    <p v-if="notice" class="link-notice" role="status">{{ notice }}</p>
  </details>
</template>

<script setup lang="ts">
import { computed, onBeforeUnmount, ref, watch } from 'vue';
import { verifyLegadoNetworkFile } from '../../utils/legadoImport';

const props = defineProps<{
  sha256: string;
  byteSize: number;
  publishedUrl?: string;
}>();

const hostedInput = ref('');
const verifiedUrl = ref('');
const checking = ref(false);
const error = ref('');
const notice = ref('');
const appUrl = computed(() => `legado://import/bookSource?src=${encodeURIComponent(verifiedUrl.value)}`);
let pending: AbortController | null = null;

watch(() => [hostedInput.value, props.publishedUrl, props.sha256, props.byteSize], () => {
  pending?.abort();
  pending = null;
  checking.value = false;
  verifiedUrl.value = '';
  error.value = '';
  notice.value = '';
});

onBeforeUnmount(() => pending?.abort());

async function verifyHostedFile() {
  const request = new AbortController();
  pending = request;
  checking.value = true;
  error.value = '';
  notice.value = '';
  const timeout = window.setTimeout(() => request.abort(), 10000);
  try {
    const url = await verifyLegadoNetworkFile(
      props.publishedUrl ?? hostedInput.value, props.sha256, props.byteSize, request.signal,
    );
    if (pending === request) verifiedUrl.value = url;
  } catch (err) {
    if (pending === request) {
      error.value = request.signal.aborted
        ? '校验超时，请检查网络后重试。'
        : err instanceof Error ? err.message : '文件校验失败。';
    }
  } finally {
    window.clearTimeout(timeout);
    if (pending === request) {
      pending = null;
      checking.value = false;
    }
  }
}

function selectAddress(event: FocusEvent) {
  (event.target as HTMLInputElement).select();
}

async function copyAddress() {
  const url = verifiedUrl.value;
  try {
    await navigator.clipboard.writeText(url);
    if (url === verifiedUrl.value) notice.value = '已复制网络导入地址。';
  } catch {
    if (url === verifiedUrl.value) notice.value = '可以选中上方地址并手动复制。';
  }
}
</script>

<style scoped>
.legado-import-links { margin-top: 12px; padding: 9px 12px; border: 1px solid #cad8ea; border-radius: 8px; background: #f8fafd; }
.legado-import-links summary { cursor: pointer; font-weight: 650; }
.legado-import-links p { font-size: .9rem; margin: 8px 0; }
.link-form label, .link-actions label { display: grid; gap: 4px; }
.legado-import-links input { box-sizing: border-box; width: 100%; padding: 7px 9px; border: 1px solid #c8d6e7; border-radius: 6px; }
.legado-import-links button, .import-app { display: inline-block; margin: 8px 8px 0 0; padding: 6px 10px; border: 1px solid #a9bfdf; border-radius: 7px; background: #fff; color: #173f84; font: inherit; text-decoration: none; }
.import-app { background: #2357b4; color: #fff; }
.link-error { color: #9d2630; }
.link-notice { color: #0b6043; }
</style>
