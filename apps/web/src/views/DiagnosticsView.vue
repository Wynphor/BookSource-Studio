<template>
  <section class="card" data-testid="diagnostics-view">
    <h2>Pages 到本地引擎连接诊断（P0-02）</h2>
    <p>
      当前页面来源：<code>{{ currentOrigin }}</code>
    </p>
    <div style="display: grid; gap: 8px; max-width: 480px;">
      <label>
        本地引擎地址：
        <input v-model="engineUrl" type="text" data-testid="engine-url-input" style="width: 100%" />
      </label>
      <label>
        一次性配对码：
        <input v-model="pairingCode" type="text" data-testid="pairing-code-input" style="width: 100%" />
      </label>
      <button type="button" @click="connectCrossOrigin" data-testid="pair-connect-btn">
        尝试跨源配对连接
      </button>
    </div>

    <div class="card" style="margin-top: 12px;">
      <div>连接状态：<strong data-testid="diag-status">{{ status }}</strong></div>
      <div v-if="errorCode" data-testid="diag-error-code">错误码：<code>{{ errorCode }}</code></div>
      <div v-if="errorDetail" data-testid="diag-error-detail">{{ errorDetail }}</div>
      <div v-if="capabilities" data-testid="diag-capabilities">
        已获取能力：{{ capabilities.mode }} · {{ capabilities.features.join(', ') }}
      </div>
      <div v-if="showFallback" data-testid="diag-fallback" style="margin-top: 8px;">
        直接跨源连接不可用时，请使用同源工作台：
        <a :href="sameOriginWorkbenchUrl" data-testid="same-origin-fallback-link">{{ sameOriginWorkbenchUrl }}</a>
      </div>
    </div>
  </section>
</template>

<script setup lang="ts">
import { computed, ref } from 'vue';
import {
  ApiClientError,
  checkHealth,
  getCapabilities,
  pairCrossOrigin,
  type CapabilitiesResponse,
} from '../api/client';

const currentOrigin = window.location.origin;
const engineUrl = ref('http://127.0.0.1:18420');
const pairingCode = ref('');
const status = ref('等待用户触发配对');
const errorCode = ref('');
const errorDetail = ref('');
const capabilities = ref<CapabilitiesResponse | null>(null);
const showFallback = ref(false);

const sameOriginWorkbenchUrl = computed(() => `${engineUrl.value.replace(/\/$/, '')}/#/workbench`);

async function connectCrossOrigin() {
  status.value = '正在检测并配对...';
  errorCode.value = '';
  errorDetail.value = '';
  capabilities.value = null;
  showFallback.value = false;
  try {
    await checkHealth(engineUrl.value);
    await pairCrossOrigin(engineUrl.value, pairingCode.value.trim());
    capabilities.value = await getCapabilities(engineUrl.value);
    status.value = '跨源配对成功';
  } catch (err) {
    status.value = '跨源连接受限或失败';
    showFallback.value = true;
    if (err instanceof ApiClientError) {
      errorCode.value = err.code;
      errorDetail.value = err.message;
    } else {
      errorCode.value = 'NETWORK_OR_PERMISSION_BLOCKED';
      errorDetail.value = err instanceof Error ? err.message : String(err);
    }
  }
}
</script>
