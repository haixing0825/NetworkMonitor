<script setup lang="ts">
import { computed, onBeforeUnmount, onMounted, ref, watch } from "vue";
import { RouterView, useRoute, useRouter } from "vue-router";
import SidebarNav from "./components/layout/SidebarNav.vue";
import SentinelTopbar from "./components/layout/SentinelTopbar.vue";
import StateBanner from "./components/layout/StateBanner.vue";
import QuickSearchModal from "./components/layout/QuickSearchModal.vue";
import SessionTabBar from "./components/session/SessionTabBar.vue";
import SessionDeviceTree from "./components/session/SessionDeviceTree.vue";
import WebSessionWorkspace from "./components/session/WebSessionWorkspace.vue";
import SshTerminalTab from "./components/session/SshTerminalTab.vue";
import NmButton from "./components/ui/NmButton.vue";
import NmDialog from "./components/ui/NmDialog.vue";
import NmToast from "./components/ui/NmToast.vue";
import { useCapabilities } from "./composables/capabilities";
import { useLedgerAssets } from "./composables/ledger";
import { useOverlayRegistration } from "./composables/overlayBus";
import { useSessions } from "./composables/sessions";
import { showToast } from "./composables/toast";
import { useMonitorStore } from "./stores/monitor";
import { isReadonlyMode } from "./api/client";

const store = useMonitorStore();
const ledger = useLedgerAssets();
const caps = useCapabilities();
const sessions = useSessions();
const route = useRoute();
const router = useRouter();
const readonly = isReadonlyMode();
const quickSearchOpen = ref(false);
const immersive = computed(() => Boolean(route.meta.immersive));

const sshCloseOpen = computed({
  get: () => sessions.pendingSshCloseTabId.value !== null,
  set: (v: boolean) => {
    if (!v) sessions.pendingSshCloseTabId.value = null;
  },
});

const pendingSshTab = computed(() =>
  sessions.pendingSshCloseTabId.value
    ? sessions.tabs.value.find((t) => t.id === sessions.pendingSshCloseTabId.value) ?? null
    : null,
);

const closingAll = ref(false);
useOverlayRegistration(sessions.closeConfirmOpen, "window-close-confirm");

interface DesktopBridgeResult {
  ok?: boolean;
  active_sessions?: number;
  action?: string;
  error?: string;
}

interface DesktopWindowBridgeApi {
  set_active_sessions?: (count: number) => Promise<DesktopBridgeResult> | DesktopBridgeResult;
  minimize_to_tray?: () => Promise<DesktopBridgeResult> | DesktopBridgeResult;
  force_close?: () => Promise<DesktopBridgeResult> | DesktopBridgeResult;
}

function getDesktopWindowBridge(): DesktopWindowBridgeApi | undefined {
  return (window as unknown as { pywebview?: { api?: DesktopWindowBridgeApi } }).pywebview?.api;
}

function syncActiveSessionsToShell(): void {
  if (readonly) return;
  const bridge = getDesktopWindowBridge();
  if (typeof bridge?.set_active_sessions === "function") {
    void Promise.resolve(bridge.set_active_sessions(sessions.tabs.value.length)).catch(() => undefined);
  }
}

watch(
  () => sessions.tabs.value.length,
  () => {
    syncActiveSessionsToShell();
  },
  { immediate: true },
);

// Sync immersive /noc route to session manager so native WebView2 hides immediately.
watch(
  immersive,
  (isImmersive) => {
    sessions.setImmersiveRoute(isImmersive);
  },
  { immediate: true },
);

// Shell-level keyboard shortcuts ONLY.
// Strictly NEVER intercepts device page shortcuts: Ctrl+C/V/X/A/Z/R/D/F5/Esc.
function onKey(event: KeyboardEvent): void {
  const mod = event.ctrlKey || event.metaKey;
  const key = event.key;

  if (key === "F11") {
    event.preventDefault();
    if (sessions.isSessionMode.value || immersive.value) {
      if (document.fullscreenElement) void document.exitFullscreen?.().catch(() => undefined);
      else void document.documentElement.requestFullscreen?.().catch(() => undefined);
    } else {
      void router.push("/noc");
    }
    return;
  }

  if (key === "Escape" && immersive.value && !isReadonlyMode() && !document.fullscreenElement) {
    void router.push("/overview");
    return;
  }

  if (readonly || !sessions.showTabShell.value || immersive.value) return;

  // Ctrl+\ -> toggle SessionDeviceTree collapse
  if (mod && !event.shiftKey && !event.altKey && (key === "\\" || event.code === "Backslash")) {
    if (sessions.isSessionMode.value) {
      event.preventDefault();
      sessions.toggleDeviceTree();
    }
    return;
  }

  // Ctrl+W -> close active device session tab (never closes pinned Workbench)
  if (mod && !event.shiftKey && !event.altKey && key.toLowerCase() === "w") {
    if (sessions.isSessionMode.value && sessions.activeTabId.value) {
      event.preventDefault();
      sessions.requestCloseTab(sessions.activeTabId.value);
    }
    return;
  }

  // Ctrl+Shift+T -> reopen last closed session tab
  if (mod && event.shiftKey && !event.altKey && key.toLowerCase() === "t") {
    if (sessions.closedHistory.value.length > 0) {
      event.preventDefault();
      void sessions.reopenLastClosedTab();
    }
    return;
  }

  // Ctrl+Tab / Ctrl+Shift+Tab -> switch across Workbench and open device tabs
  if (event.ctrlKey && !event.altKey && key === "Tab") {
    if (sessions.tabs.value.length > 0) {
      event.preventDefault();
      sessions.cycleTab(event.shiftKey ? -1 : 1);
    }
  }
}

function onBeforeUnload(event: BeforeUnloadEvent): void {
  if (readonly || !sessions.hasActiveSessions.value) return;
  event.preventDefault();
  event.returnValue = "";
  sessions.closeConfirmOpen.value = true;
}

function onHostCloseRequest(): void {
  if (readonly) return;
  sessions.requestWindowClose();
}

function confirmCloseSshTab(): void {
  const id = sessions.pendingSshCloseTabId.value;
  if (id) void sessions.closeTab(id);
}

async function minimizeToTrayKeepSessions(): Promise<void> {
  sessions.closeConfirmOpen.value = false;
  const bridge = getDesktopWindowBridge();
  if (typeof bridge?.minimize_to_tray !== "function") {
    showToast("当前环境未接入桌面托盘桥接，无法最小化到系统托盘（请使用桌面客户端窗口）", "error");
    return;
  }
  try {
    const res = await bridge.minimize_to_tray();
    if (res?.ok === true) {
      showToast("已最小化到系统托盘，活跃设备会话继续保留");
    } else {
      showToast(res?.error || "最小化到系统托盘失败（桌面托盘桥接不可用）", "error");
    }
  } catch (err) {
    const msg = err instanceof Error ? err.message : String(err || "");
    showToast(msg || "最小化到系统托盘失败（桌面托盘桥接调用异常）", "error");
  }
}

async function closeWindowAndEndSessions(): Promise<void> {
  closingAll.value = true;
  try {
    await sessions.closeAllSessions();
    if (sessions.tabs.value.length > 0) {
      showToast("仍有活跃设备会话未能关闭，已取消关闭窗口", "error");
      return;
    }
    syncActiveSessionsToShell();
    const bridge = getDesktopWindowBridge();
    if (typeof bridge?.force_close === "function") {
      try {
        const res = await bridge.force_close();
        if (res && res.ok === false) {
          showToast(res.error || "桌面窗口关闭失败，请手动关闭窗口", "error");
        }
      } catch (err) {
        const msg = err instanceof Error ? err.message : String(err || "");
        showToast(msg || "桌面窗口关闭失败，请手动关闭窗口", "error");
      }
    } else {
      showToast("全部设备会话已安全结束，请手动关闭浏览器标签页");
    }
  } finally {
    closingAll.value = false;
  }
}

onMounted(() => {
  store.start();
  if (!readonly) {
    void caps.load();
    void ledger.loadAll();
    syncActiveSessionsToShell();
  }
  window.addEventListener("keydown", onKey);
  window.addEventListener("beforeunload", onBeforeUnload);
  window.addEventListener("nm:request-window-close", onHostCloseRequest);
  window.addEventListener("pywebviewready", syncActiveSessionsToShell);
});

onBeforeUnmount(() => {
  store.stop();
  window.removeEventListener("keydown", onKey);
  window.removeEventListener("beforeunload", onBeforeUnload);
  window.removeEventListener("nm:request-window-close", onHostCloseRequest);
  window.removeEventListener("pywebviewready", syncActiveSessionsToShell);
});
</script>

<template>
  <div v-if="immersive" class="immersive-root"><RouterView /></div>
  <div v-else class="app-root">
    <!-- Seamless switch between regular Workbench Sidebar and Session Device Tree -->
    <SessionDeviceTree
      v-if="sessions.isSessionMode.value"
      @open-quick-search="quickSearchOpen = true"
    />
    <SidebarNav v-else />

    <div class="main-stage">
      <!-- Top 38px Multi-Tab Shell (only in local mode when embedded_tabs or ssh_embedded is supported) -->
      <SessionTabBar
        v-if="!readonly && sessions.showTabShell.value"
        @open-quick-search="quickSearchOpen = true"
      />

      <!-- Workbench Mode (v-show keeps live SSH tabs & workbench filter state intact) -->
      <div v-show="!sessions.isSessionMode.value" class="workbench-stage" data-test="workbench-stage">
        <SentinelTopbar @open-quick-search="quickSearchOpen = true" />
        <StateBanner />
        <RouterView />
      </div>

      <!-- Active Device Session Mode (Topbar hidden) -->
      <div v-if="sessions.isSessionMode.value || sessions.sshTabs.value.length > 0" v-show="sessions.isSessionMode.value" class="session-stage" data-test="session-stage">
        <WebSessionWorkspace v-if="sessions.activeTab.value?.kind === 'web'" />
        <SshTerminalTab
          v-for="tab in sessions.sshTabs.value"
          :key="tab.id"
          v-show="sessions.activeTabId.value === tab.id"
          :tab="tab"
        />
      </div>
    </div>
  </div>

  <QuickSearchModal v-if="!readonly" v-model:open="quickSearchOpen" />

  <!-- Active SSH Tab Close Confirmation -->
  <NmDialog
    v-if="!readonly"
    v-model:open="sshCloseOpen"
    title="关闭活跃 SSH 会话"
    :description="`确定关闭「${pendingSshTab?.title || 'SSH 终端'}」？活跃运维终端连接将立即断开。`"
    confirm-text="断开并关闭"
    danger
    data-test="ssh-close-confirm"
    @confirm="confirmCloseSshTab"
  />

  <!-- Main Window Close 3-Option Confirmation (when active sessions exist) -->
  <Teleport to="body">
    <div
      v-if="!readonly && sessions.closeConfirmOpen.value"
      class="wc-mask"
      role="dialog"
      aria-modal="true"
      aria-label="关闭窗口确认"
      data-test="window-close-confirm"
      @click.self="sessions.closeConfirmOpen.value = false"
    >
      <div class="wc-dialog">
        <h3 class="wc-title">当前有 {{ sessions.tabs.value.length }} 个活跃设备会话</h3>
        <p class="wc-desc">直接关闭窗口会中断所有已打开的 Web 与 SSH 运维会话，请选择处理方式：</p>
        <div class="wc-actions">
          <NmButton variant="primary" data-test="close-minimize-tray" @click="minimizeToTrayKeepSessions">
            最小化到托盘保留会话
          </NmButton>
          <NmButton variant="danger" :loading="closingAll" data-test="close-terminate-all" @click="closeWindowAndEndSessions">
            关闭窗口并结束全部会话
          </NmButton>
          <NmButton data-test="close-cancel" @click="sessions.closeConfirmOpen.value = false">
            取消
          </NmButton>
        </div>
      </div>
    </div>
  </Teleport>

  <NmToast />
</template>

<style scoped>
.immersive-root { height: 100vh; overflow: hidden; }
.workbench-stage {
  flex: 1;
  min-width: 0;
  min-height: 0;
  display: flex;
  flex-direction: column;
  overflow: hidden;
}
.session-stage {
  flex: 1;
  min-width: 0;
  min-height: 0;
  display: flex;
  flex-direction: column;
  overflow: hidden;
}
.wc-mask {
  position: fixed;
  inset: 0;
  z-index: 95;
  background: rgba(0, 0, 0, 0.3);
  display: flex;
  align-items: center;
  justify-content: center;
  padding: 16px;
}
.wc-dialog {
  width: min(460px, calc(100vw - 32px));
  background: var(--surface);
  color: var(--ink);
  border-radius: var(--r-sheet);
  border: 1px solid var(--line-strong);
  padding: 20px;
  box-shadow: 0 20px 52px rgba(0, 0, 0, 0.22);
}
.wc-title { margin: 0; font-size: 16px; font-weight: 700; }
.wc-desc { margin: 8px 0 18px; font-size: 13px; color: var(--ink-secondary); }
.wc-actions {
  display: flex;
  flex-direction: column;
  gap: 8px;
}
</style>
