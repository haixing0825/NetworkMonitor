<script setup lang="ts">
import { computed, nextTick, onBeforeUnmount, onMounted, ref, watch } from "vue";
import {
  AlertTriangle,
  ArrowLeft,
  ArrowRight,
  CheckCircle2,
  Columns2,
  ExternalLink,
  Info,
  KeyRound,
  Lock,
  Maximize2,
  RotateCw,
  ShieldAlert,
  ShieldCheck,
  Star,
  Unlock,
} from "lucide-vue-next";
import { localV44Api } from "../../api/localV44";
import { sessionHostApi } from "../../api/sessionHost";
import { upsertCachedLedgerAsset, useLedgerAssets } from "../../composables/ledger";
import { useOverlayBus } from "../../composables/overlayBus";
import { useSessions, type SessionTab } from "../../composables/sessions";
import { showToast, toastError, toastState } from "../../composables/toast";
import type { SessionBannerState } from "../../types/v44";
import CredentialPanel from "../vault/CredentialPanel.vue";

const sessions = useSessions();
const ledger = useLedgerAssets();
const { overlayDepth } = useOverlayBus();

const stageRowRef = ref<HTMLDivElement | null>(null);
const viewportRef = ref<HTMLDivElement | null>(null);
const inlineCredStripOpen = ref(false);
const busyNav = ref(false);
const busyAutofillTabIds = ref<Set<string>>(new Set());
const busyTofu = ref(false);

const busyAutofill = computed(() => Boolean(activeTab.value && busyAutofillTabIds.value.has(activeTab.value.id)));

let resizeObserver: ResizeObserver | null = null;
let pointerMoveCleanup: (() => void) | null = null;

const activeTab = computed<SessionTab | null>(() => {
  const t = sessions.activeTab.value;
  return t && t.kind === "web" ? t : null;
});

const splitLeftTab = computed<SessionTab | null>(() => {
  const id = sessions.splitLeftTabId.value;
  return sessions.webTabs.value.find((t) => t.id === id) ?? activeTab.value;
});

const splitRightTab = computed<SessionTab | null>(() => {
  const id = sessions.splitRightTabId.value;
  return sessions.webTabs.value.find((t) => t.id === id) ?? null;
});

const currentAsset = computed(() => {
  if (!activeTab.value) return null;
  return ledger.rawAssets.value.find((a) => a.asset_id === activeTab.value!.assetId) ?? null;
});

const isFrequent = computed(() => Boolean(currentAsset.value?.frequent));

const isHttps = computed(() => Boolean(activeTab.value?.url?.toLowerCase().startsWith("https://")));
const isTlsDanger = computed(() => activeTab.value?.bannerState === "TLS_FINGERPRINT_CHANGED");
const isTlsWarn = computed(
  () => activeTab.value?.bannerState === "TLS_SELF_SIGNED_FIRST" || activeTab.value?.bannerState === "HTTP_PLAINTEXT_WARN",
);

const bannerVisible = computed(() => {
  if (!activeTab.value) return false;
  if (activeTab.value.bannerCollapsed) return false;
  return activeTab.value.bannerState !== "IDLE";
});

interface BannerVisual {
  tone: "blue" | "warn" | "danger" | "ok" | "info";
  defaultText: string;
}

const BANNER_META: Record<SessionBannerState, BannerVisual> = {
  IDLE: { tone: "info", defaultText: "" },
  LOADING: { tone: "info", defaultText: "正在加载隔离会话并检测设备登录表单…" },
  DETECTING_FORM: { tone: "info", defaultText: "正在检测设备登录表单…" },
  TLS_SELF_SIGNED_FIRST: { tone: "warn", defaultText: "首次遇到自签名 HTTPS 证书，请核对 SHA-256 指纹后确认信任" },
  TLS_FINGERPRINT_CHANGED: { tone: "danger", defaultText: "高危警告：设备 HTTPS 证书指纹发生变更，可能存在中间人攻击或证书重签" },
  HTTP_PLAINTEXT_WARN: { tone: "warn", defaultText: "当前使用明文 HTTP 连接，默认禁用自动填密以防凭据泄露" },
  VAULT_LOCKED: { tone: "warn", defaultText: "双密码保险箱已锁定，请先在右侧解锁后执行自动填密" },
  NO_CREDENTIAL: { tone: "info", defaultText: "该设备尚未录入登录凭据，可在右侧双密码抽屉中添加" },
  FILLED_WAIT_CAPTCHA: { tone: "blue", defaultText: "已填入账号和密码，请完成验证码并登录" },
  FILLED_WAIT_SUBMIT: { tone: "blue", defaultText: "已填入账号和密码，请确认并点击页面上的登录按钮" },
  LOGIN_FAILED_AUTH: { tone: "danger", defaultText: "自动填密认证失败，已停止自动重试防止锁号" },
  LOGIN_SUCCEEDED: { tone: "ok", defaultText: "登录成功，状态提示将于 4 秒后自动收起" },
  FORM_UNRECOGNIZED: { tone: "info", defaultText: "未识别到登录表单，请手动复制凭据登录" },
  ADAPTER_NO_MATCH: { tone: "info", defaultText: "未自动匹配到登录表单，可手动触发填密或从右侧双密码复制" },
};

const bannerMeta = computed(() => {
  const st = activeTab.value?.bannerState ?? "IDLE";
  return BANNER_META[st] ?? BANNER_META.LOADING;
});

const bannerText = computed(() => {
  if (!activeTab.value) return "";
  return activeTab.value.bannerMessage || bannerMeta.value.defaultText;
});

const altSlot = computed<"A" | "B">(() => (activeTab.value?.activeSlot === "A" ? "B" : "A"));

function shortFingerprint(fp?: string | null): string {
  const s = String(fp || "").trim();
  if (!s) return "未知";
  if (s.length <= 26) return s;
  return `${s.slice(0, 14)}…${s.slice(-10)}`;
}

function measureAndReportBounds(immediate = false): void {
  const el = viewportRef.value;
  if (!el || !activeTab.value) return;
  const rect = el.getBoundingClientRect();
  const stageRect = stageRowRef.value?.getBoundingClientRect();
  // Layout coordinates are reported in CSS pixels; `scale` carries window.devicePixelRatio separately.
  const width =
    sessions.credDockOpen.value && stageRect && stageRect.width > rect.width
      ? stageRect.width
      : rect.width;
  sessions.updateViewportBounds(
    {
      x: rect.left,
      y: rect.top,
      width,
      height: rect.height,
    },
    immediate,
  );
}

async function navigate(action: "back" | "forward" | "reload"): Promise<void> {
  const current = activeTab.value;
  if (!current || busyNav.value) return;
  const targetTabId = current.id;
  busyNav.value = true;
  try {
    const res = await sessionHostApi.navigateBrowserTab(targetTabId, action);
    if (res && "tab_id" in res) {
      const targetTab = sessions.tabs.value.find((t) => t.id === targetTabId);
      if (targetTab) {
        sessions.applyBrowserTabResponse(targetTab, res);
      }
    }
  } catch (err) {
    toastError(err, "页面导航操作失败");
  } finally {
    busyNav.value = false;
  }
}

async function triggerAutofill(slot: "A" | "B"): Promise<void> {
  const current = activeTab.value;
  if (!current || busyAutofillTabIds.value.has(current.id)) return;
  const targetTabId = current.id;
  current.initialAutofillDone = true;
  sessions.stopInitialAutofillPoll(targetTabId);

  const nextBusy = new Set(busyAutofillTabIds.value);
  nextBusy.add(targetTabId);
  busyAutofillTabIds.value = nextBusy;
  try {
    // Strictly manual slot switch / refill: always submit: false and never auto_triggered.
    const res = await sessionHostApi.autofillBrowserTab(targetTabId, {
      auth_slot: slot,
      submit: false,
    });
    const updatedTab = sessions.applyAutofillResponse(targetTabId, res, slot);
    const usedSlot =
      updatedTab?.activeSlot ??
      (res.auth_slot_used === "A" || res.auth_slot_used === "B" ? res.auth_slot_used : slot);
    if (sessions.activeTab.value?.id === targetTabId) {
      inlineCredStripOpen.value = false;
    }
    showToast(`已使用槽位 ${usedSlot} 凭据重新填密`);
  } catch (err) {
    toastError(err, `切换槽位 ${slot} 填密失败`);
  } finally {
    const afterBusy = new Set(busyAutofillTabIds.value);
    afterBusy.delete(targetTabId);
    busyAutofillTabIds.value = afterBusy;
  }
}

function isFingerprintChangedCert(tab: SessionTab): boolean {
  const certState = String(tab.certInfo?.state ?? "").trim().toUpperCase();
  return (
    tab.bannerState === "TLS_FINGERPRINT_CHANGED" ||
    Boolean(tab.certInfo?.fingerprint_changed) ||
    certState === "CERT_CHANGED" ||
    certState === "CERT_FINGERPRINT_CHANGED" ||
    certState === "TLS_FINGERPRINT_CHANGED" ||
    certState === "FINGERPRINT_CHANGED"
  );
}

async function handleTofuDecision(decision: "trust" | "reject", explicitAcceptChange?: boolean): Promise<void> {
  const current = activeTab.value;
  if (!current || busyTofu.value) return;
  const targetTabId = current.id;
  const sha256 = current.certInfo?.sha256 || "";
  const isChanged = isFingerprintChangedCert(current);
  const acceptChange = decision === "trust" ? Boolean(explicitAcceptChange ?? isChanged) : false;
  busyTofu.value = true;
  try {
    const res = await sessionHostApi.submitTofuDecision(targetTabId, {
      decision,
      sha256,
      accept_change: acceptChange,
    });
    const targetTab = sessions.tabs.value.find((t) => t.id === targetTabId);
    if (targetTab) {
      sessions.applyBrowserTabResponse(targetTab, res);
    }
    if (decision === "trust") {
      sessions.resumeInitialAutofillAfterTofu(targetTabId);
      showToast(acceptChange ? "已确认覆盖并固定新设备证书指纹" : "已信任并固定当前设备证书指纹");
    } else {
      showToast("已拒绝访问当前自签名/变更证书页面");
    }
  } catch (err) {
    toastError(err, "提交证书信任决策失败");
  } finally {
    busyTofu.value = false;
  }
}

async function openInExternalBrowser(): Promise<void> {
  if (!activeTab.value) return;
  try {
    const res = await localV44Api.openLauncher({
      endpoint_id: activeTab.value.endpointId,
      asset_id: activeTab.value.assetId,
      mode: "external",
    });
    showToast(res.message || `已在外部浏览器打开「${activeTab.value.title}」`);
  } catch (err) {
    toastError(err, "外部浏览器打开失败");
  }
}

async function toggleFavorite(): Promise<void> {
  if (!currentAsset.value) return;
  const nextVal = !currentAsset.value.frequent;
  try {
    const updated = await localV44Api.patchLedgerAsset(currentAsset.value.asset_id, {
      revision: currentAsset.value.revision,
      frequent: nextVal,
    });
    upsertCachedLedgerAsset({ ...currentAsset.value, ...updated, frequent: Boolean(updated.frequent) });
    showToast(nextVal ? "已加入常用设备收藏" : "已取消收藏");
  } catch {
    showToast("更新收藏状态失败", "error");
  }
}

function toggleFullscreen(): void {
  if (typeof document === "undefined") return;
  if (document.fullscreenElement) {
    void document.exitFullscreen?.().catch(() => undefined);
  } else {
    void document.documentElement.requestFullscreen?.().catch(() => undefined);
  }
}

function toggleInlineCredStrip(): void {
  inlineCredStripOpen.value = !inlineCredStripOpen.value;
  void nextTick(() => measureAndReportBounds(true));
}

function openCredDock(): void {
  sessions.toggleCredDock(true);
  void nextTick(() => measureAndReportBounds(true));
}

function onSplitPointerDown(event: PointerEvent): void {
  if (!sessions.splitEnabled.value || !viewportRef.value) return;
  event.preventDefault();
  const rect = viewportRef.value.getBoundingClientRect();
  const totalWidth = rect.width || 1000;

  sessions.beginSplitDrag();

  const onMove = (moveEvent: PointerEvent) => {
    const rawRatio = (moveEvent.clientX - rect.left) / totalWidth;
    sessions.updateSplitDrag(rawRatio, totalWidth);
  };
  const onUp = (upEvent: PointerEvent) => {
    cleanup();
    const finalRatio = (upEvent.clientX - rect.left) / totalWidth;
    sessions.endSplitDrag(finalRatio, totalWidth);
  };
  const cleanup = () => {
    window.removeEventListener("pointermove", onMove);
    window.removeEventListener("pointerup", onUp);
    window.removeEventListener("pointercancel", onUp);
    pointerMoveCleanup = null;
  };
  pointerMoveCleanup = cleanup;
  window.addEventListener("pointermove", onMove);
  window.addEventListener("pointerup", onUp);
  window.addEventListener("pointercancel", onUp);
}

watch(
  [() => activeTab.value?.id, () => activeTab.value?.bannerState, () => activeTab.value?.bannerCollapsed, () => sessions.credDockOpen.value, () => sessions.deviceTreeCollapsed.value, () => sessions.splitEnabled.value],
  () => {
    void nextTick(() => measureAndReportBounds(true));
  },
);

watch(() => activeTab.value?.id, () => {
  inlineCredStripOpen.value = false;
});

function onWindowResize(): void {
  measureAndReportBounds(false);
}

onMounted(() => {
  if (typeof ResizeObserver !== "undefined" && viewportRef.value) {
    resizeObserver = new ResizeObserver(() => measureAndReportBounds(false));
    resizeObserver.observe(viewportRef.value);
  }
  window.addEventListener("resize", onWindowResize);
  void nextTick(() => measureAndReportBounds(true));
});

onBeforeUnmount(() => {
  resizeObserver?.disconnect();
  resizeObserver = null;
  window.removeEventListener("resize", onWindowResize);
  pointerMoveCleanup?.();
});
</script>

<template>
  <div v-if="activeTab" class="web-workspace" data-test="web-session-workspace">
    <!-- 40px Browser Toolbar (strictly fixed height, zero overlap) -->
    <div class="web-toolbar" data-test="web-toolbar">
      <div class="wt-nav">
        <button
          type="button"
          class="wt-icon-btn"
          title="后退"
          aria-label="后退"
          :disabled="busyNav"
          data-test="web-nav-back"
          @click="navigate('back')"
        >
          <ArrowLeft :size="15" aria-hidden="true" />
        </button>
        <button
          type="button"
          class="wt-icon-btn"
          title="前进"
          aria-label="前进"
          :disabled="busyNav"
          data-test="web-nav-forward"
          @click="navigate('forward')"
        >
          <ArrowRight :size="15" aria-hidden="true" />
        </button>
        <button
          type="button"
          class="wt-icon-btn"
          title="刷新当前会话"
          aria-label="刷新"
          :disabled="busyNav"
          data-test="web-nav-reload"
          @click="navigate('reload')"
        >
          <RotateCw :size="14" aria-hidden="true" />
        </button>
      </div>

      <!-- Read-only address bar with TLS indicator + favorite star -->
      <div class="wt-address" :class="{ 'tls-danger': isTlsDanger, 'tls-warn': isTlsWarn }" data-test="web-address-bar">
        <ShieldAlert v-if="isTlsDanger" :size="14" class="addr-ico danger" aria-hidden="true" />
        <Unlock v-else-if="!isHttps" :size="14" class="addr-ico warn" aria-hidden="true" />
        <Lock v-else :size="13" class="addr-ico ok" aria-hidden="true" />
        <span class="addr-text num" :title="activeTab.url">{{ activeTab.url }}</span>
        <button
          type="button"
          class="addr-star"
          :class="{ pinned: isFrequent }"
          :title="isFrequent ? '取消收藏' : '收藏到常用设备'"
          aria-label="收藏当前设备"
          @click="toggleFavorite"
        >
          <Star :size="14" :fill="isFrequent ? 'currentColor' : 'none'" aria-hidden="true" />
        </button>
      </div>

      <!-- Right toolbar actions -->
      <div class="wt-actions">
        <button
          v-if="sessions.canSplit.value"
          type="button"
          class="wt-icon-btn"
          :class="{ active: sessions.splitEnabled.value }"
          :aria-pressed="sessions.splitEnabled.value"
          title="双屏对比（自动折叠左侧设备树）"
          aria-label="分屏对比"
          data-test="web-split-toggle"
          @click="sessions.toggleSplit()"
        >
          <Columns2 :size="15" aria-hidden="true" />
        </button>

        <span v-if="sessions.canSplit.value" class="wt-sep" aria-hidden="true" />

        <button
          type="button"
          class="wt-text-btn"
          title="改用系统外部浏览器打开"
          data-test="web-external-open"
          @click="openInExternalBrowser"
        >
          <ExternalLink :size="13" aria-hidden="true" />
          <span>外部打开</span>
        </button>

        <button
          type="button"
          class="wt-icon-btn"
          :class="{ active: sessions.credDockOpen.value }"
          :aria-pressed="sessions.credDockOpen.value"
          title="切换右侧 360px 双密码挤压抽屉"
          aria-label="双密码抽屉"
          data-test="web-cred-dock-btn"
          @click="sessions.toggleCredDock()"
        >
          <KeyRound :size="14" aria-hidden="true" />
        </button>

        <button
          type="button"
          class="wt-icon-btn"
          title="全屏显示 (F11)"
          aria-label="全屏显示"
          data-test="web-fullscreen-btn"
          @click="toggleFullscreen"
        >
          <Maximize2 :size="14" aria-hidden="true" />
        </button>
      </div>
    </div>

    <!-- 34px 10-State Hint Banner -->
    <div
      v-if="bannerVisible"
      class="session-banner"
      :class="`bn-${bannerMeta.tone}`"
      role="status"
      :data-banner-state="activeTab.bannerState"
      data-test="session-banner"
    >
      <div class="bn-left">
        <ShieldCheck
          v-if="activeTab.bannerState === 'FILLED_WAIT_CAPTCHA' || activeTab.bannerState === 'FILLED_WAIT_SUBMIT'"
          :size="15"
          class="bn-ico"
          aria-hidden="true"
        />
        <CheckCircle2 v-else-if="activeTab.bannerState === 'LOGIN_SUCCEEDED'" :size="15" class="bn-ico" aria-hidden="true" />
        <ShieldAlert v-else-if="bannerMeta.tone === 'danger'" :size="15" class="bn-ico" aria-hidden="true" />
        <AlertTriangle v-else-if="bannerMeta.tone === 'warn'" :size="15" class="bn-ico" aria-hidden="true" />
        <Info v-else :size="15" class="bn-ico" aria-hidden="true" />

        <span class="bn-text">{{ bannerText }}</span>

        <!-- TLS_SELF_SIGNED_FIRST fingerprint chip -->
        <span
          v-if="activeTab.bannerState === 'TLS_SELF_SIGNED_FIRST' && activeTab.certInfo?.sha256"
          class="bn-fp num"
          :title="activeTab.certInfo.sha256"
          data-test="banner-cert-sha256"
        >
          SHA-256: {{ shortFingerprint(activeTab.certInfo.sha256) }}
        </span>

        <!-- TLS_FINGERPRINT_CHANGED comparison chip -->
        <span
          v-if="activeTab.bannerState === 'TLS_FINGERPRINT_CHANGED' && activeTab.certInfo"
          class="bn-fp bn-fp-diff num"
          :title="`原指纹: ${activeTab.certInfo.expected_sha256 || '未知'} -> 新指纹: ${activeTab.certInfo.sha256}`"
          data-test="banner-cert-diff"
        >
          原 {{ shortFingerprint(activeTab.certInfo.expected_sha256) }} → 新 {{ shortFingerprint(activeTab.certInfo.sha256) }}
        </span>
      </div>

      <div class="bn-actions">
        <!-- TOFU First Self-Signed -->
        <template v-if="activeTab.bannerState === 'TLS_SELF_SIGNED_FIRST'">
          <button type="button" class="bn-btn primary" :disabled="busyTofu" data-test="tofu-trust-btn" @click="handleTofuDecision('trust', false)">
            信任并继续
          </button>
          <button type="button" class="bn-btn" :disabled="busyTofu" data-test="tofu-cancel-btn" @click="handleTofuDecision('reject', false)">
            取消
          </button>
        </template>

        <!-- TOFU Fingerprint Changed (High Danger) -->
        <template v-else-if="activeTab.bannerState === 'TLS_FINGERPRINT_CHANGED'">
          <button type="button" class="bn-btn danger-solid" :disabled="busyTofu" data-test="tofu-cancel-btn" @click="handleTofuDecision('reject', false)">
            拒绝连接
          </button>
          <button type="button" class="bn-btn" :disabled="busyTofu" data-test="tofu-trust-changed-btn" @click="handleTofuDecision('trust', true)">
            确认覆盖并信任新指纹
          </button>
        </template>

        <!-- Auth Failed -> anti-lockout stop + 1-click switch to standby slot -->
        <template v-else-if="activeTab.bannerState === 'LOGIN_FAILED_AUTH'">
          <button
            type="button"
            class="bn-btn danger-solid"
            :disabled="busyAutofill"
            data-test="banner-retry-alt-slot-btn"
            @click="triggerAutofill(altSlot)"
          >
            一键切换备用密码（槽位 {{ altSlot }}）并重填
          </button>
          <button type="button" class="bn-link" data-test="banner-switch-cred-btn" @click="toggleInlineCredStrip">
            切换凭据
          </button>
        </template>

        <!-- Vault Locked / No Credential -> open right 360px squeeze Dock -->
        <template v-else-if="activeTab.bannerState === 'VAULT_LOCKED' || activeTab.bannerState === 'NO_CREDENTIAL'">
          <button type="button" class="bn-btn primary" data-test="banner-open-dock-btn" @click="openCredDock">
            {{ activeTab.bannerState === "VAULT_LOCKED" ? "解锁保险箱" : "录入凭据" }}
          </button>
        </template>

        <!-- Login Succeeded -> manual collapse (also auto-collapses in 4s) -->
        <template v-else-if="activeTab.bannerState === 'LOGIN_SUCCEEDED'">
          <button type="button" class="bn-link" @click="activeTab.bannerCollapsed = true">收起</button>
        </template>

        <!-- Filled Wait Captcha / Filled Wait Submit / HTTP Plaintext / Form Unrecognized / Adapter No Match / Detecting / Loading -->
        <template v-else>
          <button
            v-if="activeTab.bannerState === 'FORM_UNRECOGNIZED'"
            type="button"
            class="bn-btn"
            data-test="banner-manual-copy-btn"
            @click="openCredDock"
          >
            手动复制凭据
          </button>
          <button
            v-if="activeTab.bannerState === 'ADAPTER_NO_MATCH' || activeTab.bannerState === 'FORM_UNRECOGNIZED'"
            type="button"
            class="bn-btn"
            :disabled="busyAutofill"
            data-test="banner-manual-autofill-btn"
            @click="triggerAutofill(activeTab.activeSlot)"
          >
            手动填密
          </button>
          <button
            type="button"
            class="bn-link"
            :aria-expanded="inlineCredStripOpen"
            data-test="banner-switch-cred-btn"
            @click="toggleInlineCredStrip"
          >
            {{ inlineCredStripOpen ? "收起切换" : "切换凭据" }}
          </button>
        </template>
      </div>
    </div>

    <!-- 36px Inline Credential Switch Strip (NEVER a floating dropdown that HWND WebView2 would clip!) -->
    <div v-if="inlineCredStripOpen" class="inline-cred-strip" data-test="inline-cred-strip">
      <span class="ics-label">内联凭据槽位切换（人工触发，不自动提交）：</span>
      <div class="ics-actions">
        <button
          type="button"
          class="ics-slot-btn"
          :class="{ active: activeTab.activeSlot === 'A' }"
          :disabled="busyAutofill"
          data-test="inline-fill-A"
          @click="triggerAutofill('A')"
        >
          槽位 A 填密
        </button>
        <button
          type="button"
          class="ics-slot-btn"
          :class="{ active: activeTab.activeSlot === 'B' }"
          :disabled="busyAutofill"
          data-test="inline-fill-B"
          @click="triggerAutofill('B')"
        >
          槽位 B 填密
        </button>
        <button type="button" class="ics-dock-btn" data-test="inline-open-dock" @click="openCredDock">
          <KeyRound :size="12" aria-hidden="true" />
          <span>右侧双密码抽屉</span>
        </button>
        <button type="button" class="ics-close-btn" @click="toggleInlineCredStrip">收起</button>
      </div>
    </div>

    <!-- Main WebView2 Viewport Container + Optional Split Resizer + Optional 360px Right Squeeze CredentialPanel Dock -->
    <div ref="stageRowRef" class="web-stage-row">
      <div ref="viewportRef" class="webview-viewport" data-test="webview-viewport">
        <!-- Split Mode (Windows WebView2 only; each pane min-width >= 420px) -->
        <template v-if="sessions.canSplit.value && sessions.splitEnabled.value">
          <div
            class="split-pane"
            :style="{ flexBasis: `${(sessions.splitRatio.value * 100).toFixed(2)}%` }"
            data-test="split-pane-left"
          >
            <div class="split-pane-bar">
              <span class="sp-tag">左屏</span>
              <select
                class="sp-select"
                :value="splitLeftTab?.id ?? ''"
                aria-label="选择左屏会话"
                @change="sessions.setSplitTabs(($event.target as HTMLSelectElement).value || null, sessions.splitRightTabId.value)"
              >
                <option v-for="t in sessions.webTabs.value" :key="t.id" :value="t.id">{{ t.title }}</option>
              </select>
            </div>
            <div class="wv-host-surface">
              <span class="wv-hint">{{ sessions.draggingSplit.value ? "正在调整分屏比例…" : overlayDepth > 0 ? "弹窗显示中，原生页面已暂存快照" : splitLeftTab?.url }}</span>
            </div>
          </div>

          <div
            class="split-resizer"
            role="separator"
            aria-orientation="vertical"
            aria-label="拖拽调整左右分屏宽度（每侧最小 420px）"
            data-test="split-resizer"
            @pointerdown="onSplitPointerDown"
          />

          <div class="split-pane split-pane-right" data-test="split-pane-right">
            <div class="split-pane-bar">
              <span class="sp-tag">右屏</span>
              <select
                class="sp-select"
                :value="splitRightTab?.id ?? ''"
                aria-label="选择右屏会话"
                @change="sessions.setSplitTabs(sessions.splitLeftTabId.value, ($event.target as HTMLSelectElement).value || null)"
              >
                <option value="">请选择第二个内置 Web 标签</option>
                <option
                  v-for="t in sessions.webTabs.value"
                  :key="t.id"
                  :value="t.id"
                  :disabled="t.id === splitLeftTab?.id"
                >
                  {{ t.title }}
                </option>
              </select>
            </div>
            <div class="wv-host-surface">
              <span class="wv-hint">
                {{
                  sessions.draggingSplit.value
                    ? "松开鼠标提交最终分屏比例"
                    : splitRightTab
                      ? splitRightTab.url
                      : "再打开一个设备 Web 会话即可在右屏对比查看"
                }}
              </span>
            </div>
          </div>
        </template>

        <!-- Single-Pane Mode -->
        <div v-else class="wv-host-surface single-surface">
          <div class="wv-placeholder-card">
            <ShieldCheck :size="20" class="wv-ph-ico" aria-hidden="true" />
            <strong>{{ activeTab.title }}</strong>
            <span class="num muted-text">{{ activeTab.url }}</span>
            <span class="muted-text">
              {{
                overlayDepth > 0
                  ? "弹窗已打开，原生隔离会话暂时让位（CapturePreview 占位）"
                  : "独立 WebView2 隔离会话容器已就绪"
              }}
            </span>
          </div>
        </div>
      </div>

      <!-- 360px Right Squeeze CredentialPanel Dock (narrows WebView container with zero overlap) -->
      <CredentialPanel
        v-model:open="sessions.credDockOpen.value"
        :asset-id="activeTab.assetId"
        :asset-name="activeTab.title"
      />
    </div>

    <!-- 28px Bottom Status Bar (matches Design 02 + embedded toast area so WebView2 never covers toasts) -->
    <footer class="web-status-bar" data-test="web-status-bar">
      <div class="wsb-left" :title="`隔离配置目录: ${activeTab.profileName || 'isolated'}`">
        <ShieldCheck :size="13" class="wsb-ok-ico" aria-hidden="true" />
        <span>会话隔离</span>
      </div>

      <div class="wsb-center">
        <span
          v-if="toastState.visible && toastState.message"
          class="wsb-toast"
          :class="{ error: toastState.tone === 'error' }"
          role="status"
          data-test="session-inline-toast"
        >
          {{ toastState.message }}
        </span>
      </div>

      <div class="wsb-right num">
        <span v-if="sessions.splitEnabled.value" class="wsb-split-pill">分屏中</span>
        <span>{{ sessions.tabs.value.length + 1 }} 个标签页</span>
      </div>
    </footer>
  </div>
</template>

<style scoped>
.web-workspace {
  flex: 1;
  min-width: 0;
  min-height: 0;
  display: flex;
  flex-direction: column;
  background: var(--surface);
  overflow: hidden;
}

/* 40px Browser Toolbar */
.web-toolbar {
  height: 40px;
  min-height: 40px;
  max-height: 40px;
  flex-shrink: 0;
  display: flex;
  align-items: center;
  gap: 8px;
  padding: 0 10px;
  background: var(--surface);
  border-bottom: 1px solid var(--line);
}

.wt-nav, .wt-actions {
  display: inline-flex;
  align-items: center;
  gap: 3px;
  flex-shrink: 0;
}

.wt-icon-btn {
  width: 28px;
  height: 28px;
  border-radius: 6px;
  border: none;
  background: transparent;
  color: var(--ink-secondary);
  cursor: pointer;
  display: inline-flex;
  align-items: center;
  justify-content: center;
  padding: 0;
}
.wt-icon-btn:hover:not(:disabled) {
  background: rgba(0, 0, 0, 0.06);
  color: var(--ink);
}
.wt-icon-btn.active {
  background: var(--accent-soft);
  color: var(--accent);
}
.wt-icon-btn:disabled {
  opacity: 0.45;
  cursor: default;
}

.wt-sep {
  width: 1px;
  height: 16px;
  background: var(--line-strong);
  margin: 0 3px;
}

.wt-text-btn {
  height: 28px;
  padding: 0 8px;
  border-radius: 6px;
  border: none;
  background: transparent;
  color: var(--ink);
  font: 500 12.5px var(--font-ui);
  cursor: pointer;
  display: inline-flex;
  align-items: center;
  gap: 4px;
  white-space: nowrap;
}
.wt-text-btn:hover {
  background: rgba(0, 0, 0, 0.06);
}

.wt-address {
  flex: 1;
  min-width: 140px;
  height: 28px;
  display: flex;
  align-items: center;
  gap: 7px;
  padding: 0 8px 0 10px;
  border-radius: 7px;
  border: 1px solid var(--line);
  background: var(--surface-2);
  overflow: hidden;
}
.wt-address.tls-warn {
  border-color: rgba(178, 80, 0, 0.35);
  background: #FFFBF0;
}
.wt-address.tls-danger {
  border-color: var(--danger-border);
  background: var(--danger-bg);
}

.addr-ico { flex-shrink: 0; }
.addr-ico.ok { color: var(--ok); }
.addr-ico.warn { color: var(--warn); }
.addr-ico.danger { color: var(--danger); }

.addr-text {
  flex: 1;
  min-width: 0;
  font-size: 12.5px;
  color: var(--ink);
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
  user-select: text;
}

.addr-star {
  width: 22px;
  height: 22px;
  border-radius: 5px;
  border: none;
  background: transparent;
  color: var(--ink-tertiary);
  cursor: pointer;
  display: inline-flex;
  align-items: center;
  justify-content: center;
  flex-shrink: 0;
}
.addr-star:hover, .addr-star.pinned {
  color: #F59E0B;
}

/* 34px 10-State Hint Banner */
.session-banner {
  min-height: 34px;
  flex-shrink: 0;
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 10px;
  padding: 4px 12px;
  font-size: 12.5px;
  border-bottom: 1px solid var(--line);
}
.bn-blue {
  background: #EAF3FF;
  color: #0D3C7A;
  border-bottom-color: rgba(0, 102, 204, 0.18);
}
.bn-info {
  background: #F4F6FA;
  color: var(--ink);
}
.bn-warn {
  background: #FFF8E6;
  color: #8A4B00;
  border-bottom-color: rgba(178, 80, 0, 0.22);
}
.bn-danger {
  background: #FFF0F0;
  color: #B40014;
  border-bottom-color: rgba(215, 0, 21, 0.28);
}
.bn-ok {
  background: #EDF9F0;
  color: #186A2E;
  border-bottom-color: rgba(36, 138, 61, 0.22);
}

.bn-left {
  display: flex;
  align-items: center;
  gap: 7px;
  min-width: 0;
  flex: 1;
  overflow: hidden;
}
.bn-ico { flex-shrink: 0; }
.bn-text {
  font-weight: 500;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}
.bn-fp {
  padding: 1px 6px;
  border-radius: 5px;
  background: rgba(0, 0, 0, 0.06);
  font-size: 11.5px;
  white-space: nowrap;
  flex-shrink: 0;
}
.bn-fp-diff {
  background: rgba(215, 0, 21, 0.12);
  color: #980010;
}

.bn-actions {
  display: inline-flex;
  align-items: center;
  gap: 8px;
  flex-shrink: 0;
}

.bn-link {
  border: none;
  background: transparent;
  color: var(--accent);
  font: 600 12.5px var(--font-ui);
  cursor: pointer;
  padding: 2px 4px;
  white-space: nowrap;
}
.bn-link:hover { text-decoration: underline; }

.bn-btn {
  height: 24px;
  padding: 0 9px;
  border-radius: 5px;
  border: 1px solid rgba(0, 0, 0, 0.18);
  background: #fff;
  color: var(--ink);
  font: 500 12px var(--font-ui);
  cursor: pointer;
  white-space: nowrap;
}
.bn-btn.primary {
  border-color: var(--accent);
  background: var(--accent);
  color: #fff;
}
.bn-btn.danger-solid {
  border-color: var(--danger);
  background: var(--danger);
  color: #fff;
}
.bn-btn:disabled { opacity: 0.55; cursor: default; }

/* 36px Inline Credential Switch Strip (zero floating popover) */
.inline-cred-strip {
  height: 36px;
  min-height: 36px;
  max-height: 36px;
  flex-shrink: 0;
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 10px;
  padding: 0 12px;
  background: #F6F9FF;
  border-bottom: 1px solid rgba(0, 102, 204, 0.2);
  font-size: 12px;
  overflow: hidden;
}
.ics-label {
  color: var(--ink-secondary);
  white-space: nowrap;
  overflow: hidden;
  text-overflow: ellipsis;
}
.ics-actions {
  display: inline-flex;
  align-items: center;
  gap: 6px;
  flex-shrink: 0;
}
.ics-slot-btn, .ics-dock-btn, .ics-close-btn {
  height: 24px;
  padding: 0 9px;
  border-radius: 5px;
  border: 1px solid var(--line-strong);
  background: var(--surface);
  color: var(--ink);
  font: 500 12px var(--font-ui);
  cursor: pointer;
  display: inline-flex;
  align-items: center;
  gap: 4px;
  white-space: nowrap;
}
.ics-slot-btn.active {
  border-color: var(--accent);
  background: var(--accent);
  color: #fff;
}
.ics-dock-btn:hover, .ics-close-btn:hover {
  border-color: var(--accent);
  color: var(--accent);
}

/* Main Viewport + Right 360px Dock */
.web-stage-row {
  flex: 1;
  min-height: 0;
  min-width: 0;
  display: flex;
  overflow: hidden;
}

.webview-viewport {
  flex: 1;
  min-width: 0;
  min-height: 0;
  display: flex;
  position: relative;
  background: #0F172A;
  overflow: hidden;
}

.wv-host-surface {
  flex: 1;
  min-width: 0;
  min-height: 0;
  display: flex;
  align-items: center;
  justify-content: center;
  background: linear-gradient(180deg, #0D1628 0%, #111C33 100%);
  color: #E2E8F0;
  font-size: 12.5px;
}

.wv-hint {
  color: #CBD5E1;
}

.wv-placeholder-card {
  display: flex;
  flex-direction: column;
  align-items: center;
  gap: 6px;
  padding: 18px 24px;
  border-radius: 12px;
  background: rgba(255, 255, 255, 0.07);
  border: 1px solid rgba(255, 255, 255, 0.16);
  color: #F5F5F7;
  max-width: 440px;
  text-align: center;
}
.wv-placeholder-card .muted-text {
  color: #CBD5E1;
}
.wv-ph-ico { color: #30D158; }

.split-pane {
  min-width: 420px;
  min-height: 0;
  display: flex;
  flex-direction: column;
  flex-shrink: 0;
  overflow: hidden;
}
.split-pane-right {
  flex: 1;
  flex-shrink: 1;
}
.split-pane-bar {
  height: 28px;
  flex-shrink: 0;
  display: flex;
  align-items: center;
  gap: 6px;
  padding: 0 8px;
  background: #1B2336;
  border-bottom: 1px solid rgba(255, 255, 255, 0.1);
  color: #E2E8F0;
  font-size: 12px;
}
.sp-tag {
  padding: 1px 6px;
  border-radius: 4px;
  background: rgba(41, 151, 255, 0.22);
  color: #7CC4FF;
  font-size: 11px;
  font-weight: 600;
}
.sp-select {
  height: 22px;
  max-width: 220px;
  border-radius: 4px;
  border: 1px solid rgba(255, 255, 255, 0.18);
  background: #111827;
  color: #F8FAFC;
  font: 12px var(--font-ui);
  padding: 0 6px;
}
.split-resizer {
  width: 6px;
  flex-shrink: 0;
  background: #27324A;
  cursor: col-resize;
  transition: background 0.12s;
}
.split-resizer:hover {
  background: var(--accent);
}

/* 28px Bottom Status Bar */
.web-status-bar {
  height: 28px;
  min-height: 28px;
  max-height: 28px;
  flex-shrink: 0;
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 12px;
  padding: 0 12px;
  background: var(--surface);
  border-top: 1px solid var(--line);
  font-size: 12px;
  color: var(--ink-secondary);
}
.wsb-left, .wsb-right {
  display: inline-flex;
  align-items: center;
  gap: 5px;
  white-space: nowrap;
  flex-shrink: 0;
}
.wsb-ok-ico { color: var(--accent); }
.wsb-center {
  flex: 1;
  min-width: 0;
  display: flex;
  justify-content: center;
  overflow: hidden;
}
.wsb-toast {
  padding: 1px 10px;
  border-radius: 99px;
  background: rgba(29, 29, 31, 0.88);
  color: #fff;
  font-size: 11.5px;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}
.wsb-toast.error {
  background: var(--danger);
}
.wsb-split-pill {
  padding: 0 6px;
  border-radius: 4px;
  background: var(--accent-soft);
  color: var(--accent);
  font-size: 11px;
  font-weight: 600;
}
</style>
