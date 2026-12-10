import { readonly, ref, shallowReadonly, shallowRef } from 'vue';
import { CloudApiError, createCloudClient, type CloudAccount, type CloudClient, type CloudSessionResponse } from './api/cloudClient';

const activeSession = shallowRef<{ client: CloudClient; account: CloudAccount } | null>(null);
const notice = ref('');
let expirationTimer: ReturnType<typeof setTimeout> | undefined;
let sessionGeneration = 0;

export const cloudSession = shallowReadonly(activeSession);
export const cloudSessionNotice = readonly(notice);
export const cloudAddress = ref(import.meta.env.VITE_CLOUD_API_URL?.trim() ?? '');

function clearSession(message: string) {
  sessionGeneration += 1;
  clearTimeout(expirationTimer);
  activeSession.value?.client.close();
  activeSession.value = null;
  notice.value = message;
}

export async function openCloudSession(baseUrl: string, credentials: CloudSessionResponse, signal: AbortSignal) {
  const expiresAt = Date.parse(credentials.expiresAt);
  if (!credentials.token || !Number.isFinite(expiresAt) || expiresAt <= Date.now()) {
    throw new CloudApiError(401, 'SESSION_EXPIRED', '云端会话已失效，请重新登录。');
  }
  const client = createCloudClient(baseUrl, {
    token: credentials.token,
    onInvalid: (error) => {
      if (activeSession.value?.client === client) {
        clearSession(error.code === 'USER_DISABLED' ? '云端账号已停用。' : '云端会话已失效，请重新登录。');
      }
    },
  });
  try {
    const account = await client.me(signal);
    signal.throwIfAborted();
    clearSession('');
    activeSession.value = { client, account };
    cloudAddress.value = client.baseUrl;
    const checkExpiry = () => {
      if (activeSession.value?.client !== client) return;
      const remaining = expiresAt - Date.now();
      if (remaining <= 0) {
        clearSession('云端会话已过期，请重新登录。');
      } else {
        expirationTimer = setTimeout(checkExpiry, Math.min(remaining, 2147483647));
      }
    };
    checkExpiry();
  } catch (error) {
    client.close();
    throw error;
  }
}

export async function signOutCloud() {
  const client = activeSession.value?.client;
  if (!client) return;
  const revoke = client.logout();
  clearSession('已退出云端工作台。');
  const generation = sessionGeneration;
  try {
    await revoke;
  } catch (error) {
    if (generation === sessionGeneration && !(error instanceof CloudApiError && error.status === 401)) {
      notice.value = '本页已退出。云端注销未获确认，请检查连接。';
    }
  }
}
