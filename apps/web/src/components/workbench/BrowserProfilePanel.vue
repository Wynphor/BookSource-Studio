<template>
  <div
    class="card"
    style="background: #f8fafc; margin-bottom: 12px;"
    data-testid="browser-profile-panel"
  >
    <div style="display: flex; justify-content: space-between; align-items: center; flex-wrap: wrap; gap: 8px;">
      <div>
        <strong>站点专用浏览器 Profile</strong> ·
        ID：<code data-testid="profile-id-text">{{ status?.profileId ?? `site-${websiteId}` }}</code> ·
        状态：<strong data-testid="profile-status-badge">{{ stateLabel }}</strong>
        <span v-if="status?.lockOwner" data-testid="profile-lock-owner">
          · 独占锁持有者：<code>{{ lockOwnerLabel(status.lockOwner) }}</code>
        </span>
      </div>
      <button
        type="button"
        :disabled="busy"
        data-testid="profile-refresh-btn"
        @click="refreshStatus"
      >
        刷新状态
      </button>
    </div>

    <div style="font-size: 0.9em; color: #475569; margin-top: 6px; display: flex; gap: 12px; flex-wrap: wrap;">
      <span data-testid="profile-disk-info">
        本地目录：<code>{{ status?.profilePathHint ?? `profiles/site-${websiteId}` }}</code>
        ({{ status?.exists ? `已创建 · ${status.diskSizeBytes} B` : '未创建' }})
      </span>
      <span v-if="status?.session.lastCloseReason" data-testid="profile-last-close-reason">
        最近结束原因：<code>{{ status.session.lastCloseReason }}</code>
      </span>
      <span v-if="status?.session.active && status.session.currentUrl">
        当前页面：<code>{{ status.session.currentUrl }}</code>
      </span>
    </div>

    <div
      v-if="status?.boundary"
      style="font-size: 0.88em; color: #334155; margin-top: 6px; padding: 6px 8px; background: #eef2ff; border-radius: 4px;"
      data-testid="profile-boundary-box"
    >
      <div>
        <strong>运行模式：</strong><code>{{ status.boundary.runtimeMode }}</code> ·
        {{ status.boundary.scopeSummary }}
      </div>
      <div v-if="(status.boundary.allowedHosts ?? []).length > 0">
        受控测试放行主机：<code>{{ (status.boundary.allowedHosts ?? []).join(', ') }}</code>
      </div>
      <div>
        数据隔离说明：Cookie、LocalStorage、IndexedDB 与站点登录凭据仅保存在当前站点专用 Profile 目录内，不会写入 SQLite、快照或社区导出包。
      </div>
    </div>

    <div style="display: grid; grid-template-columns: 1fr auto auto auto; gap: 8px; align-items: end; margin-top: 8px;">
      <label>
        专用浏览器打开 URL（用于手动登录或受控调试）：
        <input
          v-model="launchUrl"
          type="text"
          style="width: 100%"
          data-testid="profile-launch-url-input"
          placeholder="https://..."
        />
      </label>
      <button
        type="button"
        :disabled="busy || (status?.boundary && !status.boundary.interactiveAllowed)"
        data-testid="profile-launch-btn"
        @click="handleLaunch"
      >
        启动可见专用浏览器
      </button>
      <button
        type="button"
        :disabled="busy"
        data-testid="profile-close-btn"
        @click="handleClose"
      >
        关闭浏览器
      </button>
      <button
        type="button"
        :disabled="busy"
        data-testid="profile-clear-open-btn"
        @click="openClearConfirm"
      >
        清理 Profile
      </button>
    </div>

    <div
      v-if="showClearConfirm"
      class="card"
      style="border-color: #dc2626; margin-top: 8px; margin-bottom: 0; background: #fff;"
      data-testid="profile-clear-confirm-box"
    >
      <div>
        <strong>确认清理目标站点专用 Profile？</strong>
      </div>
      <div style="font-size: 0.9em; margin-top: 4px;">
        站点 ID：<code>{{ websiteId }}</code> ·
        基准站：<code>{{ baseUrl }}</code> ·
        目标 Profile ID：<code>{{ status?.profileId ?? `site-${websiteId}` }}</code>
      </div>
      <p style="font-size: 0.88em; color: #991b1b; margin: 6px 0;">
        清理将永久删除该站点专用的 Cookie、本地存储与登录状态，不会影响其他站点 Profile 或项目规则快照。
      </p>
      <label style="display: flex; align-items: center; gap: 6px; margin-bottom: 8px;">
        <input
          v-model="clearConfirmed"
          type="checkbox"
          data-testid="profile-clear-confirm-checkbox"
        />
        我已确认清理当前站点的专用 Profile（<code>{{ status?.profileId ?? `site-${websiteId}` }}</code>）
      </label>
      <div style="display: flex; gap: 8px;">
        <button
          type="button"
          :disabled="busy || !clearConfirmed"
          data-testid="profile-clear-confirm-btn"
          @click="handleClear"
        >
          确认清理此站点 Profile
        </button>
        <button
          type="button"
          :disabled="busy"
          data-testid="profile-clear-cancel-btn"
          @click="cancelClearConfirm"
        >
          取消
        </button>
      </div>
    </div>

    <p v-if="localError" style="color: #b91c1c; margin-top: 8px; margin-bottom: 0;" data-testid="profile-panel-error">
      {{ localError }}
    </p>
    <p v-if="localNotice" style="color: #047857; margin-top: 8px; margin-bottom: 0;" data-testid="profile-panel-notice">
      {{ localNotice }}
    </p>
  </div>
</template>

<script setup lang="ts">
import { computed, onBeforeUnmount, ref, watch } from 'vue';
import {
  ApiClientError,
  clearWebsiteProfile,
  closeWebsiteProfile,
  getWebsiteProfile,
  launchWebsiteProfile,
  type WebsiteProfileStatusResponse,
} from '../../api/client';

const props = defineProps<{
  websiteId: string;
  baseUrl: string;
  suggestedUrl?: string;
  refreshTrigger?: number;
}>();

const emit = defineEmits<{
  (e: 'profile-changed', status: WebsiteProfileStatusResponse): void;
}>();

const status = ref<WebsiteProfileStatusResponse | null>(null);
const launchUrl = ref('');
const busy = ref(false);
const localError = ref('');
const localNotice = ref('');
const showClearConfirm = ref(false);
const clearConfirmed = ref(false);
let unmounted = false;

onBeforeUnmount(() => {
  unmounted = true;
});

const stateLabel = computed(() => {
  const s = status.value?.state;
  if (s === 'running_interactive') return 'running_interactive (交互窗口运行中)';
  if (s === 'busy_capture') return 'busy_capture (采集任务占用中)';
  if (s === 'locked_external') return 'locked_external (被外部进程锁定)';
  if (s === 'idle') return 'idle (已就绪·未运行)';
  return 'uninitialized (未创建)';
});

function lockOwnerLabel(owner: string): string {
  if (owner === 'interactive') return '交互窗口 (interactive)';
  if (owner === 'dynamic_fetch') return '动态采集 (dynamic_fetch)';
  if (owner === 'external') return '外部进程 (external)';
  return owner;
}

function formatError(err: unknown): string {
  if (err instanceof ApiClientError) {
    const parts = [`${err.code}: ${err.message}`];
    if (err.step) parts.push(`[步骤: ${err.step}]`);
    if (err.recoveryHint) parts.push(`建议：${err.recoveryHint}`);
    return parts.join(' ');
  }
  return String(err);
}

async function refreshStatus() {
  const reqWebsiteId = props.websiteId;
  try {
    const next = await getWebsiteProfile(reqWebsiteId);
    if (unmounted || props.websiteId !== reqWebsiteId) return;
    status.value = next;
    emit('profile-changed', next);
  } catch (err) {
    if (unmounted || props.websiteId !== reqWebsiteId) return;
    localError.value = formatError(err);
  }
}

async function handleLaunch() {
  const reqWebsiteId = props.websiteId;
  busy.value = true;
  localError.value = '';
  localNotice.value = '';
  try {
    const res = await launchWebsiteProfile(reqWebsiteId, {
      url: launchUrl.value.trim() || props.baseUrl,
      headless: false,
    });
    if (unmounted || props.websiteId !== reqWebsiteId) return;
    status.value = res.profile;
    emit('profile-changed', res.profile);
    localNotice.value = `已启动站点专用可见浏览器 (${res.profile.profileId})，可在窗口内完成登录后关闭窗口。`;
  } catch (err) {
    if (unmounted || props.websiteId !== reqWebsiteId) return;
    localError.value = formatError(err);
    await refreshStatus();
  } finally {
    if (!unmounted) {
      busy.value = false;
    }
  }
}

async function handleClose() {
  const reqWebsiteId = props.websiteId;
  busy.value = true;
  localError.value = '';
  localNotice.value = '';
  try {
    const res = await closeWebsiteProfile(reqWebsiteId);
    if (unmounted || props.websiteId !== reqWebsiteId) return;
    status.value = res.profile;
    emit('profile-changed', res.profile);
    localNotice.value = res.alreadyClosed
      ? '专用浏览器当前未运行（已保持关闭状态）。'
      : `已关闭专用浏览器并释放独占锁 (${res.profile.profileId})。`;
  } catch (err) {
    if (unmounted || props.websiteId !== reqWebsiteId) return;
    localError.value = formatError(err);
    await refreshStatus();
  } finally {
    if (!unmounted) {
      busy.value = false;
    }
  }
}

function openClearConfirm() {
  localError.value = '';
  localNotice.value = '';
  clearConfirmed.value = false;
  showClearConfirm.value = true;
}

function cancelClearConfirm() {
  clearConfirmed.value = false;
  showClearConfirm.value = false;
}

async function handleClear() {
  const reqWebsiteId = props.websiteId;
  const targetProfileId = status.value?.profileId ?? `site-${reqWebsiteId}`;
  busy.value = true;
  localError.value = '';
  localNotice.value = '';
  try {
    const res = await clearWebsiteProfile(reqWebsiteId, {
      confirmProfileId: targetProfileId,
      confirmWebsiteId: reqWebsiteId,
      confirmClear: clearConfirmed.value,
    });
    if (unmounted || props.websiteId !== reqWebsiteId) return;
    status.value = res.profile;
    emit('profile-changed', res.profile);
    showClearConfirm.value = false;
    clearConfirmed.value = false;
    localNotice.value = res.existed
      ? `已清理站点专用 Profile (${res.profile.profileId})，登录状态与本地存储已移除。`
      : `目标 Profile (${res.profile.profileId}) 目录原本不存在，状态已刷新。`;
  } catch (err) {
    if (unmounted || props.websiteId !== reqWebsiteId) return;
    localError.value = formatError(err);
    await refreshStatus();
  } finally {
    if (!unmounted) {
      busy.value = false;
    }
  }
}

watch(
  () => [props.websiteId, props.baseUrl],
  () => {
    localError.value = '';
    localNotice.value = '';
    showClearConfirm.value = false;
    clearConfirmed.value = false;
    launchUrl.value = props.suggestedUrl?.trim() || props.baseUrl;
    void refreshStatus();
  },
  { immediate: true },
);

watch(
  () => props.refreshTrigger,
  () => {
    void refreshStatus();
  },
);
</script>
