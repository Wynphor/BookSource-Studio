<template>
  <section class="card cloud-login" data-testid="cloud-login-view">
    <h2>云端工作台</h2>
    <p v-if="cloudSessionNotice" role="status" data-testid="cloud-session-notice">{{ cloudSessionNotice }}</p>
    <div class="cloud-connection">
      <label>
        云端 API 地址
        <input v-model="cloudAddress" type="url" placeholder="http://127.0.0.1:18520"
          :disabled="busy" data-testid="cloud-address" @input="resetStatus" />
      </label>
      <button type="button" :disabled="busy || !cloudAddress.trim()" data-testid="cloud-check-connection"
        @click="run('check')">测试连接</button>
    </div>
    <p v-if="!cloudAddress.trim()" data-testid="cloud-address-required">
      请填写云端 API 地址。本机测试时可启动云端服务并使用回环地址。
    </p>
    <details>
      <summary>本机连接说明</summary>
      <p>运行 <code>scripts/start_cloud_api.ps1</code>。跨源连接时，将当前网页来源
        <code>{{ webOrigin }}</code> 加入服务端的 <code>BSS_CLOUD_ALLOWED_ORIGINS</code> 后重启服务。
      </p>
    </details>

    <form @submit.prevent="run(mode)">
      <h3>{{ mode === 'register' ? '注册云端账号' : '登录云端账号' }}</h3>
      <label>
        用户名
        <input v-model="username" type="text" autocomplete="username" minlength="2" maxlength="64"
          required :disabled="busy" data-testid="cloud-username" />
      </label>
      <label v-if="mode === 'register'">
        显示名称（可选）
        <input v-model="displayName" type="text" maxlength="120" autocomplete="nickname"
          :disabled="busy" data-testid="cloud-display-name" />
      </label>
      <label>
        密码
        <input v-model="password" type="password" :autocomplete="mode === 'register' ? 'new-password' : 'current-password'"
          :minlength="mode === 'register' ? 8 : 1" maxlength="256" required :disabled="busy" data-testid="cloud-password" />
      </label>
      <div class="cloud-login-actions">
        <button type="submit" :disabled="busy || !cloudAddress.trim()" data-testid="cloud-auth-submit">
          {{ busy ? '处理中…' : mode === 'register' ? '注册' : '登录' }}
        </button>
        <button type="button" :disabled="busy" @click="switchMode" data-testid="cloud-auth-switch">
          {{ mode === 'register' ? '返回登录' : '注册账号' }}
        </button>
      </div>
    </form>
    <p v-if="status" role="status" data-testid="cloud-login-status">{{ status }}</p>
    <p v-if="error" role="alert" data-testid="cloud-login-error">{{ error }}</p>
  </section>
</template>

<script setup lang="ts">
import { onBeforeUnmount, ref } from 'vue';
import { useRouter } from 'vue-router';
import { CloudApiError, createCloudClient } from '../api/cloudClient';
import { cloudAddress, cloudSessionNotice, openCloudSession } from '../cloudSession';

const router = useRouter();
const lifetime = new AbortController();
const webOrigin = window.location.origin;
const mode = ref<'login' | 'register'>('login');
const username = ref('');
const displayName = ref('');
const password = ref('');
const busy = ref(false);
const error = ref('');
const status = ref('');

onBeforeUnmount(() => lifetime.abort());

function resetStatus() {
  error.value = '';
  status.value = '';
}

function switchMode() {
  mode.value = mode.value === 'login' ? 'register' : 'login';
  password.value = '';
  resetStatus();
}

async function run(action: 'check' | 'login' | 'register') {
  if (busy.value) return;
  resetStatus();
  if (action !== 'check' && username.value.trim().length < 2) {
    error.value = '用户名至少需要 2 个字符。';
    return;
  }
  busy.value = true;
  try {
    const client = createCloudClient(cloudAddress.value);
    const signal = lifetime.signal;
    await client.checkConnection(signal);
    if (action === 'check') {
      status.value = '云端 API 连接正常。';
    } else if (action === 'register') {
      const user = await client.register({
        username: username.value.trim(), password: password.value, displayName: displayName.value.trim() || undefined,
      }, signal);
      signal.throwIfAborted();
      username.value = user.username;
      cloudAddress.value = client.baseUrl;
      password.value = '';
      mode.value = 'login';
      status.value = '注册成功，请登录。';
    } else {
      const credentials = await client.login({ username: username.value.trim(), password: password.value }, signal);
      password.value = '';
      await openCloudSession(client.baseUrl, credentials, signal);
      await router.replace({ name: 'cloud-workbench' });
    }
  } catch (err) {
    if (lifetime.signal.aborted) return;
    const messages: Record<string, string> = {
      INVALID_CREDENTIALS: '用户名或密码不正确。',
      USERNAME_TAKEN: '该用户名已注册。请登录或换一个用户名。',
      REGISTRATION_DISABLED: '该云端服务已关闭注册。请使用已有账号。',
    };
    error.value = err instanceof CloudApiError ? messages[err.code] ?? err.message : String(err);
  } finally {
    busy.value = false;
  }
}
</script>

<style scoped>
.cloud-login { max-width: 34rem; }
.cloud-connection, .cloud-login-actions { display: flex; align-items: end; gap: 0.65rem; flex-wrap: wrap; }
.cloud-connection label { flex: 1 1 16rem; }
label, form { display: grid; gap: 0.4rem; }
input { padding: 0.4rem; min-width: 0; }
form label { margin-bottom: 0.45rem; }
details { margin-top: 0.75rem; }
[role="alert"] { color: #b91c1c; }
</style>
