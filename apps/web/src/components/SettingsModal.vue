<script setup lang="ts">
import { ref, onMounted } from 'vue';
import { api } from '../api';

const emit = defineEmits<{ close: []; saved: [] }>();

const aiBaseUrl = ref('');
const aiApiKey = ref('');
const aiHasKey = ref(false);
const aiKeyPreview = ref('');
const aiModel = ref('');
const aiTimeout = ref(60);

const readerBaseUrl = ref('http://127.0.0.1:18080');
const readerTimeout = ref(20);

const legadoWebUrl = ref('');
const legadoToken = ref('');
const legadoHasToken = ref(false);
const legadoTokenPreview = ref('');
const legadoTimeout = ref(10);

const aiStatus = ref<{ ok?: boolean; msg: string } | null>(null);
const readerStatus = ref<{ ok?: boolean; msg: string } | null>(null);
const legadoStatus = ref<{ ok?: boolean; msg: string } | null>(null);
const saving = ref(false);
const testingAi = ref(false);
const testingReader = ref(false);
const testingLegado = ref(false);

onMounted(async () => {
  const s = await api.getSettings();
  aiBaseUrl.value = s.ai.baseUrl || '';
  aiModel.value = s.ai.model || '';
  aiTimeout.value = s.ai.timeoutSeconds || 60;
  aiHasKey.value = Boolean(s.ai.hasApiKey);
  aiKeyPreview.value = s.ai.apiKeyPreview || '';
  readerBaseUrl.value = s.reader.baseUrl || 'http://127.0.0.1:18080';
  readerTimeout.value = s.reader.timeoutSeconds || 20;
  legadoWebUrl.value = s.legado?.webUrl || '';
  legadoHasToken.value = Boolean(s.legado?.hasToken);
  legadoTokenPreview.value = s.legado?.tokenPreview || '';
  legadoTimeout.value = s.legado?.timeoutSeconds || 10;
});

async function testAi() {
  testingAi.value = true;
  aiStatus.value = null;
  try {
    const res = await api.testAi({
      baseUrl: aiBaseUrl.value,
      apiKey: aiApiKey.value ? aiApiKey.value : '__KEEP__',
      model: aiModel.value,
    });
    aiStatus.value = res.ok
      ? { ok: true, msg: `连接成功，发现 ${res.modelCount ?? 0} 个模型` }
      : { ok: false, msg: res.error || '连接失败' };
  } catch (e: any) {
    aiStatus.value = { ok: false, msg: e.message };
  } finally {
    testingAi.value = false;
  }
}

async function testReader() {
  testingReader.value = true;
  readerStatus.value = null;
  try {
    const res = await api.testReader(readerBaseUrl.value);
    readerStatus.value = res.ok
      ? { ok: true, msg: `Reader 在线 (${res.latencyMs}ms，现有 ${res.sourceCount ?? '?'} 个书源)` }
      : { ok: false, msg: res.error || 'Reader 不可达' };
  } catch (e: any) {
    readerStatus.value = { ok: false, msg: e.message };
  } finally {
    testingReader.value = false;
  }
}

async function testLegado() {
  testingLegado.value = true;
  legadoStatus.value = null;
  try {
    const res = await api.testLegado({
      webUrl: legadoWebUrl.value.trim(),
      token: legadoToken.value.trim() ? legadoToken.value.trim() : '__KEEP__',
    });
    legadoStatus.value = res.ok
      ? { ok: true, msg: `手机已连接 (${res.latencyMs}ms，现有 ${res.sourceCount ?? '?'} 个书源)` }
      : { ok: false, msg: res.error || '无法连接手机' };
  } catch (e: any) {
    legadoStatus.value = { ok: false, msg: e.message };
  } finally {
    testingLegado.value = false;
  }
}

async function save() {
  saving.value = true;
  try {
    await api.saveSettings({
      ai: {
        baseUrl: aiBaseUrl.value.trim(),
        apiKey: aiApiKey.value.trim() ? aiApiKey.value.trim() : '__KEEP__',
        model: aiModel.value.trim(),
        timeoutSeconds: Number(aiTimeout.value) || 60,
      },
      reader: {
        baseUrl: readerBaseUrl.value.trim(),
        timeoutSeconds: Number(readerTimeout.value) || 20,
      },
      legado: {
        webUrl: legadoWebUrl.value.trim(),
        token: legadoToken.value.trim() ? legadoToken.value.trim() : '__KEEP__',
        timeoutSeconds: Number(legadoTimeout.value) || 10,
      },
    });
    emit('saved');
    emit('close');
  } finally {
    saving.value = false;
  }
}
</script>

<template>
  <div class="modal-mask" @click.self="emit('close')">
    <div class="modal">
      <div class="card-title" style="font-size: 15px; margin-bottom: 14px;">
        <span>设置（AI、手机 Legado 直推与 Docker Reader）</span>
        <button class="ghost" @click="emit('close')">✕</button>
      </div>

      <div style="display: flex; flex-direction: column; gap: 12px;">
        <div class="card" style="background: var(--panel-alt);">
          <div class="card-title">手机 Legado Web 服务（一键直推 · 推荐高频调试）</div>
          <div style="display: flex; flex-direction: column; gap: 8px;">
            <div class="muted" style="font-size: 12px;">
              手机打开 Legado → 我的 → Web 服务 → 开启，把显示的地址填在下面（同 Wi-Fi，免扫码、免开电脑防火墙）。
            </div>
            <div class="grid-2">
              <div class="field">
                <label>手机 Web 服务地址</label>
                <input v-model="legadoWebUrl" placeholder="http://192.168.1.10:1122" />
              </div>
              <div class="field">
                <label>访问令牌 Token {{ legadoHasToken ? `(已保存: ${legadoTokenPreview})` : '(未开启可留空)' }}</label>
                <input v-model="legadoToken" type="password" placeholder="可选" />
              </div>
            </div>
            <div class="row">
              <button :disabled="testingLegado || !legadoWebUrl.trim()" @click="testLegado">
                {{ testingLegado ? '连接中...' : '测试手机连接' }}
              </button>
              <span v-if="legadoStatus" :class="['badge', legadoStatus.ok ? 'ok' : 'err']">{{ legadoStatus.msg }}</span>
            </div>
          </div>
        </div>

        <div class="card" style="background: var(--panel-alt);">
          <div class="card-title">OpenAI 兼容接口（中转 / DeepSeek / Agnes AI 等）</div>
          <div style="display: flex; flex-direction: column; gap: 8px;">
            <div class="field">
              <label>Base URL（例如 https://apihub.agnes-ai.cn/v1）</label>
              <input v-model="aiBaseUrl" placeholder="https://api.openai.com/v1" />
            </div>
            <div class="grid-2">
              <div class="field">
                <label>API Key {{ aiHasKey ? `(已保存: ${aiKeyPreview})` : '(留空保持或使用环境变量)' }}</label>
                <input v-model="aiApiKey" type="password" placeholder="sk-..." />
              </div>
              <div class="field">
                <label>模型名称</label>
                <input v-model="aiModel" placeholder="agnes-2.5-flash / deepseek-chat" />
              </div>
            </div>
            <div class="row">
              <button :disabled="testingAi" @click="testAi">{{ testingAi ? '测试中...' : '测试 AI 连接' }}</button>
              <span v-if="aiStatus" :class="['badge', aiStatus.ok ? 'ok' : 'err']">{{ aiStatus.msg }}</span>
            </div>
          </div>
        </div>

        <div class="card" style="background: var(--panel-alt);">
          <div class="card-title">Docker Reader 实测地址</div>
          <div style="display: flex; flex-direction: column; gap: 8px;">
            <div class="field">
              <label>Reader HTTP 服务地址</label>
              <input v-model="readerBaseUrl" placeholder="http://127.0.0.1:18080" />
            </div>
            <div class="row">
              <button :disabled="testingReader" @click="testReader">{{ testingReader ? '探测中...' : '测试 Reader' }}</button>
              <span v-if="readerStatus" :class="['badge', readerStatus.ok ? 'ok' : 'err']">{{ readerStatus.msg }}</span>
            </div>
          </div>
        </div>

        <div class="row" style="justify-content: flex-end;">
          <button @click="emit('close')">取消</button>
          <button class="primary" :disabled="saving" @click="save">{{ saving ? '保存中...' : '保存设置' }}</button>
        </div>
      </div>
    </div>
  </div>
</template>
