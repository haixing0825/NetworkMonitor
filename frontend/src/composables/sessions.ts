import { computed, effectScope, ref, watch } from "vue";
import { isReadonlyMode } from "../api/client";
import { normalizeBannerState, normalizeBrowserTab, sessionHostApi } from "../api/sessionHost";
import type { DeviceTypeKind } from "../components/targets/DeviceTypeIcon.vue";
import type {
  BrowserCertInfo,
  BrowserLayoutBounds,
  BrowserLayoutPayload,
  BrowserTabResponse,
  LoginAdapterConfig,
  SessionBannerState,
  SshSessionResponse,
} from "../types/v44";
import { useCapabilities } from "./capabilities";
import { useLedgerAssets } from "./ledger";
import { useOverlayBus } from "./overlayBus";
import { showToast, toastError } from "./toast";

export const CREDENTIAL_META_REFRESH_EVENT = "nm:credential-meta-refresh";

export type SessionTabKind = "web" | "ssh";
export type SessionTabStatus = "connecting" | "ready" | "suspended" | "tofu" | "auth_failed" | "error" | "closed";

export interface SessionTab {
  id: string;
  kind: SessionTabKind;
  assetId: string;
  endpointId: string;
  title: string;
  deviceType: DeviceTypeKind;
  url: string;
  host: string;
  port: number;
  username?: string;
  status: SessionTabStatus;
  profileName?: string;
  activeSlot: "A" | "B";
  bannerState: SessionBannerState;
  bannerMessage: string;
  bannerWarnings?: string[];
  bannerCollapsed: boolean;
  certInfo?: BrowserCertInfo | null;
  sshSessionId?: string;
  sshState?: SshSessionResponse | null;
  allowHttpAutofill?: boolean;
  autoSubmitRequested?: boolean;
  autoSubmitAllowed?: boolean;
  initialAutofillDone?: boolean;
  credentialSetId?: string | null;
  adapter?: LoginAdapterConfig | Record<string, unknown> | null;
}

export interface ClosedTabSnapshot {
  kind: SessionTabKind;
  assetId: string;
  endpointId: string;
  title: string;
  deviceType: DeviceTypeKind;
  url: string;
  host: string;
  port: number;
  username?: string;
  allowHttpAutofill?: boolean;
  autoSubmit?: boolean;
  adapter?: LoginAdapterConfig | Record<string, unknown> | null;
}

export interface OpenWebTabParams {
  assetId: string;
  endpointId: string;
  url: string;
  title: string;
  deviceType?: DeviceTypeKind;
  adapter?: LoginAdapterConfig | Record<string, unknown> | null;
  allowHttpAutofill?: boolean;
  autoSubmit?: boolean;
  slot?: "A" | "B";
  /** Skip switching activeTabId (e.g., background batch launch). */
  background?: boolean;
}

export interface OpenSshTabParams {
  assetId: string;
  endpointId: string;
  host: string;
  port?: number;
  username?: string;
  title: string;
  deviceType?: DeviceTypeKind;
  authSlot?: "A" | "B" | "key";
  background?: boolean;
}

export interface OpenTabResult {
  ok: boolean;
  tab?: SessionTab;
  fallbackExternal?: boolean;
  reason?: "unsupported" | "hard_limit" | "low_memory" | "host_error";
  message?: string;
}

const MIN_PANE_WIDTH = 420;
const DOCK_WIDTH = 360;
const LOGIN_SUCCESS_AUTOHIDE_MS = 4000;
const INITIAL_AUTOFILL_POLL_MS = 250;
const INITIAL_AUTOFILL_MAX_ATTEMPTS = 40;

const tabs = ref<SessionTab[]>([]);
const activeTabId = ref<string | null>(null);
const closedHistory = ref<ClosedTabSnapshot[]>([]);
const splitEnabled = ref(false);
const splitRatio = ref(0.5);
const splitLeftTabId = ref<string | null>(null);
const splitRightTabId = ref<string | null>(null);
const deviceTreeCollapsed = ref(false);
const credDockOpen = ref(false);
const draggingSplit = ref(false);
const immersiveRouteActive = ref(false);
const closeConfirmOpen = ref(false);
const pendingSshCloseTabId = ref<string | null>(null);
const lastBounds = ref<BrowserLayoutBounds>({ x: 0, y: 0, width: 0, height: 0 });
const lastReportedVisible = ref(false);
const credentialMetaRefreshTick = ref(0);

interface InitialAutofillPoller {
  timer: ReturnType<typeof setTimeout> | null;
  attempts: number;
  cancelled: boolean;
}

let localTabSeq = 0;
let rafHandle: number | null = null;
const successTimers = new Map<string, ReturnType<typeof setTimeout>>();
const initialAutofillPollers = new Map<string, InitialAutofillPoller>();
let overlayWatcherScope: ReturnType<typeof effectScope> | null = null;

function stopInitialAutofillPoll(tabId: string): void {
  const handle = initialAutofillPollers.get(tabId);
  if (!handle) return;
  handle.cancelled = true;
  if (handle.timer !== null) {
    clearTimeout(handle.timer);
    handle.timer = null;
  }
  initialAutofillPollers.delete(tabId);
}

function stopAllInitialAutofillPolls(): void {
  for (const handle of initialAutofillPollers.values()) {
    handle.cancelled = true;
    if (handle.timer !== null) {
      clearTimeout(handle.timer);
      handle.timer = null;
    }
  }
  initialAutofillPollers.clear();
}

function notifyCredentialMetaRefresh(
  assetId: string,
  detail?: { credentialSetId?: string | null; activeSlot?: "A" | "B" },
): void {
  credentialMetaRefreshTick.value += 1;
  if (typeof window !== "undefined") {
    window.dispatchEvent(
      new CustomEvent(CREDENTIAL_META_REFRESH_EVENT, {
        detail: {
          assetId,
          credentialSetId: detail?.credentialSetId ?? null,
          activeSlot: detail?.activeSlot,
        },
      }),
    );
  }
  if (assetId && !isReadonlyMode()) {
    void useLedgerAssets()
      .syncVaultSummaries([assetId], { force: true })
      .catch(() => undefined);
  }
}

function clearSuccessTimer(tabId: string): void {
  const t = successTimers.get(tabId);
  if (t) {
    clearTimeout(t);
    successTimers.delete(tabId);
  }
}

function scheduleSuccessAutoCollapse(tab: SessionTab): void {
  clearSuccessTimer(tab.id);
  if (tab.bannerState !== "LOGIN_SUCCEEDED") return;
  const timer = setTimeout(() => {
    successTimers.delete(tab.id);
    const target = tabs.value.find((item) => item.id === tab.id);
    if (target && target.bannerState === "LOGIN_SUCCEEDED") {
      target.bannerCollapsed = true;
    }
  }, LOGIN_SUCCESS_AUTOHIDE_MS);
  successTimers.set(tab.id, timer);
}

export function clampSplitRatio(ratio: number, containerWidth: number): number {
  if (!Number.isFinite(ratio)) return 0.5;
  if (!Number.isFinite(containerWidth) || containerWidth <= MIN_PANE_WIDTH * 2) {
    return 0.5;
  }
  const minR = MIN_PANE_WIDTH / containerWidth;
  const maxR = 1 - minR;
  return Math.min(Math.max(ratio, minR), maxR);
}

export function resetSessionsState(): void {
  for (const t of successTimers.values()) clearTimeout(t);
  successTimers.clear();
  stopAllInitialAutofillPolls();
  if (rafHandle !== null && typeof cancelAnimationFrame === "function") {
    cancelAnimationFrame(rafHandle);
  }
  rafHandle = null;
  tabs.value = [];
  activeTabId.value = null;
  closedHistory.value = [];
  splitEnabled.value = false;
  splitRatio.value = 0.5;
  splitLeftTabId.value = null;
  splitRightTabId.value = null;
  deviceTreeCollapsed.value = false;
  credDockOpen.value = false;
  draggingSplit.value = false;
  immersiveRouteActive.value = false;
  closeConfirmOpen.value = false;
  pendingSshCloseTabId.value = null;
  lastBounds.value = { x: 0, y: 0, width: 0, height: 0 };
  lastReportedVisible.value = false;
  credentialMetaRefreshTick.value = 0;
  localTabSeq = 0;
}

export function useSessions() {
  const caps = useCapabilities();
  const { overlayDepth } = useOverlayBus();

  const canEmbeddedWeb = computed(() => !isReadonlyMode() && caps.isSupported("embedded_tabs"));
  const canEmbeddedSsh = computed(() => !isReadonlyMode() && caps.isSupported("ssh_embedded"));
  const showTabShell = computed(() => !isReadonlyMode() && (canEmbeddedWeb.value || canEmbeddedSsh.value));
  const canSplit = computed(() => canEmbeddedWeb.value);

  const webTabs = computed(() => tabs.value.filter((t) => t.kind === "web"));
  const sshTabs = computed(() => tabs.value.filter((t) => t.kind === "ssh"));
  const activeTab = computed(() => tabs.value.find((t) => t.id === activeTabId.value) ?? null);
  const hasActiveSessions = computed(() => tabs.value.length > 0);
  const isSessionMode = computed(() => showTabShell.value && activeTab.value !== null && !immersiveRouteActive.value);
  const isWebSessionVisible = computed(
    () =>
      canEmbeddedWeb.value &&
      !immersiveRouteActive.value &&
      activeTab.value?.kind === "web" &&
      !draggingSplit.value &&
      overlayDepth.value === 0,
  );

  function buildLayoutPayload(forceVisible?: boolean): BrowserLayoutPayload {
    const visible =
      forceVisible !== undefined
        ? forceVisible
        : !immersiveRouteActive.value &&
          activeTab.value?.kind === "web" &&
          overlayDepth.value === 0 &&
          !draggingSplit.value;

    const scale =
      typeof window !== "undefined" && Number.isFinite(window.devicePixelRatio) && window.devicePixelRatio > 0
        ? window.devicePixelRatio
        : 1;

    let secondaryTabId: string | null = null;
    if (canEmbeddedWeb.value && splitEnabled.value) {
      const primaryId = activeTab.value?.kind === "web" ? activeTab.value.id : splitLeftTabId.value;
      if (splitRightTabId.value && splitRightTabId.value !== primaryId) {
        secondaryTabId = splitRightTabId.value;
      } else if (splitLeftTabId.value && splitLeftTabId.value !== primaryId) {
        secondaryTabId = splitLeftTabId.value;
      } else {
        secondaryTabId = webTabs.value.find((t) => t.id !== primaryId)?.id ?? null;
      }
    }

    return {
      x: lastBounds.value.x,
      y: lastBounds.value.y,
      width: lastBounds.value.width,
      height: lastBounds.value.height,
      visible,
      scale,
      overlay_depth: Math.max(0, Math.trunc(overlayDepth.value)),
      dragging: draggingSplit.value,
      dock_width: credDockOpen.value ? DOCK_WIDTH : 0,
      split:
        canEmbeddedWeb.value && splitEnabled.value && secondaryTabId
          ? {
              enabled: true,
              tab_id: secondaryTabId,
              ratio: Number(splitRatio.value.toFixed(4)),
            }
          : null,
    };
  }

  async function pushLayoutNow(forceVisible?: boolean): Promise<void> {
    if (!canEmbeddedWeb.value) return;
    if (webTabs.value.length === 0 && !lastReportedVisible.value && forceVisible !== false) return;
    if (webTabs.value.length === 0 && !lastReportedVisible.value && forceVisible === false) return;

    const payload = buildLayoutPayload(forceVisible);
    lastReportedVisible.value = payload.visible;
    try {
      await sessionHostApi.updateBrowserLayout(payload);
    } catch {
      // Non-fatal if session host is offline or in pure browser dev mode.
    }
  }

  function syncBrowserLayout(opts?: { immediate?: boolean; forceVisible?: boolean }): void {
    if (!canEmbeddedWeb.value) return;
    if (opts?.immediate) {
      if (rafHandle !== null && typeof cancelAnimationFrame === "function") {
        cancelAnimationFrame(rafHandle);
        rafHandle = null;
      }
      void pushLayoutNow(opts.forceVisible);
      return;
    }
    if (typeof requestAnimationFrame !== "function") {
      void pushLayoutNow(opts?.forceVisible);
      return;
    }
    if (rafHandle !== null) return;
    rafHandle = requestAnimationFrame(() => {
      rafHandle = null;
      void pushLayoutNow(opts?.forceVisible);
    });
  }

  if (!overlayWatcherScope) {
    overlayWatcherScope = effectScope(true);
    overlayWatcherScope.run(() => {
      watch(overlayDepth, () => {
        if (!canEmbeddedWeb.value) return;
        if (webTabs.value.length > 0 || lastReportedVisible.value) {
          syncBrowserLayout({ immediate: true });
        }
      });
    });
  }

  function updateViewportBounds(bounds: BrowserLayoutBounds, immediate = false): void {
    const next: BrowserLayoutBounds = {
      x: Math.max(0, Math.round(bounds.x)),
      y: Math.max(0, Math.round(bounds.y)),
      width: Math.max(0, Math.round(bounds.width)),
      height: Math.max(0, Math.round(bounds.height)),
    };
    const changed =
      next.x !== lastBounds.value.x ||
      next.y !== lastBounds.value.y ||
      next.width !== lastBounds.value.width ||
      next.height !== lastBounds.value.height;
    lastBounds.value = next;
    if (changed || immediate) {
      syncBrowserLayout({ immediate });
    }
  }

  function activateWorkbench(): void {
    activeTabId.value = null;
    syncBrowserLayout({ immediate: true, forceVisible: false });
  }

  function setImmersiveRoute(immersive: boolean): void {
    immersiveRouteActive.value = immersive;
    if (immersive) {
      syncBrowserLayout({ immediate: true, forceVisible: false });
    } else if (activeTab.value?.kind === "web") {
      syncBrowserLayout({ immediate: true });
    }
  }

  async function activateTab(tabId: string): Promise<void> {
    const target = tabs.value.find((t) => t.id === tabId);
    if (!target) return;
    activeTabId.value = target.id;
    if (target.kind === "web") {
      if (splitEnabled.value && splitLeftTabId.value !== target.id && splitRightTabId.value !== target.id) {
        splitLeftTabId.value = target.id;
      }
      try {
        await sessionHostApi.activateBrowserTab(target.id);
      } catch {
        // Non-fatal
      }
      syncBrowserLayout({ immediate: true });
    } else {
      // Switching to an SSH terminal tab must hide native WebView2 immediately.
      syncBrowserLayout({ immediate: true, forceVisible: false });
    }
  }

  function cycleTab(delta: 1 | -1 = 1): void {
    if (!showTabShell.value || tabs.value.length === 0) return;
    const order: (string | null)[] = [null, ...tabs.value.map((t) => t.id)];
    const curIdx = order.indexOf(activeTabId.value);
    const nextIdx = (curIdx + delta + order.length) % order.length;
    const nextId = order[nextIdx];
    if (nextId === null) activateWorkbench();
    else void activateTab(nextId);
  }

  function applyBrowserTabResponse(tab: SessionTab, rawRes: BrowserTabResponse): void {
    const res = normalizeBrowserTab(rawRes);
    if (res.profile_name) tab.profileName = res.profile_name;
    if (res.url) tab.url = res.url;
    if (res.title) tab.title = res.title;
    if (res.auth_slot_used === "A" || res.auth_slot_used === "B") {
      tab.activeSlot = res.auth_slot_used;
    }
    if (res.auto_submit_allowed !== undefined) {
      tab.autoSubmitAllowed = Boolean(res.auto_submit_allowed);
    }
    if (res.credential_set_id !== undefined) {
      tab.credentialSetId = res.credential_set_id;
    }
    if (res.cert_info !== undefined) tab.certInfo = res.cert_info;
    if (res.banner_warnings !== undefined) tab.bannerWarnings = res.banner_warnings;
    if (res.banner_state !== undefined) {
      tab.bannerState = normalizeBannerState(res.banner_state, tab.url, tab.certInfo);
      tab.bannerCollapsed = false;
      scheduleSuccessAutoCollapse(tab);
    }
    if (res.banner_message !== undefined) {
      tab.bannerMessage = res.banner_message;
    }
    if (res.status) {
      const st = res.status.toLowerCase();
      if (st === "ready" || st === "connected" || st === "loaded") tab.status = "ready";
      else if (st === "suspended") tab.status = "suspended";
      else if (st === "tofu" || tab.bannerState === "TLS_SELF_SIGNED_FIRST" || tab.bannerState === "TLS_FINGERPRINT_CHANGED") {
        tab.status = "tofu";
      } else if (tab.bannerState === "LOGIN_FAILED_AUTH") {
        tab.status = "auth_failed";
      } else if (st === "error") {
        tab.status = "error";
      }
    } else if (tab.bannerState === "TLS_SELF_SIGNED_FIRST" || tab.bannerState === "TLS_FINGERPRINT_CHANGED") {
      tab.status = "tofu";
    } else if (tab.bannerState === "LOGIN_FAILED_AUTH") {
      tab.status = "auth_failed";
    } else if (
      tab.bannerState === "LOGIN_SUCCEEDED" ||
      tab.bannerState === "FILLED_WAIT_CAPTCHA" ||
      tab.bannerState === "FILLED_WAIT_SUBMIT" ||
      tab.bannerState === "DETECTING_FORM" ||
      tab.bannerState === "IDLE"
    ) {
      tab.status = "ready";
    }
  }

  function setTabBanner(tabId: string, state: SessionBannerState, message?: string, certInfo?: BrowserCertInfo | null): void {
    const tab = tabs.value.find((t) => t.id === tabId);
    if (!tab) return;
    tab.bannerState = state;
    tab.bannerCollapsed = false;
    if (message !== undefined) tab.bannerMessage = message;
    if (certInfo !== undefined) tab.certInfo = certInfo;
    if (state === "TLS_SELF_SIGNED_FIRST" || state === "TLS_FINGERPRINT_CHANGED") {
      tab.status = "tofu";
    } else if (state === "LOGIN_FAILED_AUTH") {
      tab.status = "auth_failed";
    } else if (
      state === "LOGIN_SUCCEEDED" ||
      state === "FILLED_WAIT_CAPTCHA" ||
      state === "FILLED_WAIT_SUBMIT" ||
      state === "DETECTING_FORM" ||
      state === "IDLE"
    ) {
      tab.status = "ready";
    }
    scheduleSuccessAutoCollapse(tab);
  }

  function applyAutofillResponse(
    tabId: string,
    rawRes: BrowserTabResponse,
    fallbackSlot?: "A" | "B",
  ): SessionTab | null {
    const tab = tabs.value.find((t) => t.id === tabId);
    if (!tab) return null;
    const res = normalizeBrowserTab(rawRes);
    applyBrowserTabResponse(tab, res);
    if (res.auth_slot_used === "A" || res.auth_slot_used === "B") {
      tab.activeSlot = res.auth_slot_used;
    } else if (fallbackSlot) {
      tab.activeSlot = fallbackSlot;
    }
    if (res.login_result_recorded === true) {
      notifyCredentialMetaRefresh(tab.assetId, {
        credentialSetId: res.credential_set_id ?? tab.credentialSetId ?? null,
        activeSlot: tab.activeSlot,
      });
    }
    return tab;
  }

  function startInitialAutofillPoll(tabId: string): void {
    stopInitialAutofillPoll(tabId);
    const initialTab = tabs.value.find((t) => t.id === tabId);
    if (!initialTab || initialTab.kind !== "web" || initialTab.initialAutofillDone) return;
    if (
      initialTab.bannerState === "TLS_SELF_SIGNED_FIRST" ||
      initialTab.bannerState === "TLS_FINGERPRINT_CHANGED"
    ) {
      // Pause initial autofill while waiting for explicit TOFU trust decision.
      return;
    }

    const handle: InitialAutofillPoller = { timer: null, attempts: 0, cancelled: false };
    initialAutofillPollers.set(tabId, handle);

    const scheduleNext = () => {
      if (handle.cancelled || handle.attempts >= INITIAL_AUTOFILL_MAX_ATTEMPTS) {
        stopInitialAutofillPoll(tabId);
        return;
      }
      handle.timer = setTimeout(() => {
        handle.timer = null;
        void pollOnce();
      }, INITIAL_AUTOFILL_POLL_MS);
    };

    const pollOnce = async () => {
      if (handle.cancelled) return;
      const currentTab = tabs.value.find((t) => t.id === tabId);
      if (!currentTab || currentTab.kind !== "web" || currentTab.initialAutofillDone) {
        stopInitialAutofillPoll(tabId);
        return;
      }
      if (
        currentTab.bannerState === "TLS_SELF_SIGNED_FIRST" ||
        currentTab.bannerState === "TLS_FINGERPRINT_CHANGED"
      ) {
        stopInitialAutofillPoll(tabId);
        return;
      }

      handle.attempts += 1;
      let remoteTabs: BrowserTabResponse[] = [];
      try {
        remoteTabs = await sessionHostApi.listBrowserTabs();
      } catch {
        scheduleNext();
        return;
      }

      if (handle.cancelled) return;
      const tabAfterFetch = tabs.value.find((t) => t.id === tabId);
      if (!tabAfterFetch || tabAfterFetch.kind !== "web" || tabAfterFetch.initialAutofillDone) {
        stopInitialAutofillPoll(tabId);
        return;
      }

      const remote = remoteTabs.find((item) => item.tab_id === tabId);
      if (!remote) {
        scheduleNext();
        return;
      }

      applyBrowserTabResponse(tabAfterFetch, remote);

      const effectiveState = tabAfterFetch.bannerState;
      if (effectiveState === "TLS_SELF_SIGNED_FIRST" || effectiveState === "TLS_FINGERPRINT_CHANGED") {
        stopInitialAutofillPoll(tabId);
        return;
      }

      if (
        remote.loading === false &&
        effectiveState === "DETECTING_FORM" &&
        !tabAfterFetch.initialAutofillDone
      ) {
        // Latch before awaiting autofill so reload/navigation never triggers duplicate auto-submit.
        tabAfterFetch.initialAutofillDone = true;
        stopInitialAutofillPoll(tabId);

        const shouldSubmit = Boolean(tabAfterFetch.autoSubmitRequested && tabAfterFetch.autoSubmitAllowed);
        try {
          const afRes = await sessionHostApi.autofillBrowserTab(tabId, {
            submit: shouldSubmit,
            auto_triggered: true,
          });
          // Tab-isolated writeback strictly by tabId (never activeTab.value).
          applyAutofillResponse(tabId, afRes);
        } catch {
          // Non-fatal: user can manually re-trigger autofill from the workspace banner.
        }
        return;
      }

      scheduleNext();
    };

    scheduleNext();
  }

  function resumeInitialAutofillAfterTofu(tabId: string): void {
    const tab = tabs.value.find((t) => t.id === tabId);
    if (!tab || tab.kind !== "web" || tab.initialAutofillDone) return;
    startInitialAutofillPoll(tabId);
  }

  async function resolvePersistedCredentialSlot(
    assetId: string,
    endpointId: string,
  ): Promise<{ activeSlot?: "A" | "B"; setId?: string | null }> {
    if (!assetId || isReadonlyMode()) return {};
    try {
      const sets = await sessionHostApi.listCredentialSets(assetId);
      if (!Array.isArray(sets) || sets.length === 0) return {};
      const matched =
        sets.find((s) => s.endpoint_id && String(s.endpoint_id) === String(endpointId)) ??
        sets.find((s) => String(s.asset_id) === String(assetId)) ??
        sets[0];
      if (!matched) return {};
      return {
        activeSlot: matched.active_slot === "A" || matched.active_slot === "B" ? matched.active_slot : undefined,
        setId: matched.set_id ?? null,
      };
    } catch {
      return {};
    }
  }

  async function openWebTab(params: OpenWebTabParams): Promise<OpenTabResult> {
    if (!canEmbeddedWeb.value) {
      return {
        ok: false,
        fallbackExternal: true,
        reason: "unsupported",
        message: "当前环境不支持内置浏览器多标签，建议改用外部浏览器打开",
      };
    }

    const existing = tabs.value.find(
      (t) => t.kind === "web" && t.endpointId === params.endpointId && t.assetId === params.assetId,
    );
    if (existing) {
      if (!params.background) await activateTab(existing.id);
      return { ok: true, tab: existing };
    }

    const softLimit = caps.limits.value.session_tabs_soft ?? 6;
    const hardLimit = caps.limits.value.session_tabs_max ?? 8;
    const minFreeMemMb = caps.limits.value.min_free_memory_mb ?? 1024;
    let effectiveSoft = softLimit;
    let effectiveHard = hardLimit;
    let currentCount = webTabs.value.length;

    try {
      const status = await sessionHostApi.getBrowserStatus();
      if (status) {
        if (status.available === false) {
          const msg = status.reason || "内置浏览器当前不可用，请改用外部浏览器打开";
          showToast(msg, "error");
          return { ok: false, fallbackExternal: true, reason: "unsupported", message: msg };
        }
        effectiveSoft = typeof status.soft_limit === "number" && status.soft_limit > 0 ? status.soft_limit : softLimit;
        effectiveHard = typeof status.hard_limit === "number" && status.hard_limit > 0 ? status.hard_limit : hardLimit;
        currentCount = Math.max(currentCount, status.tabs_count ?? 0);
        if (typeof status.free_memory_mb === "number" && status.free_memory_mb < minFreeMemMb) {
          const msg = `当前系统可用内存不足 ${minFreeMemMb} MB（剩余 ${status.free_memory_mb} MB），已阻止新建内置标签，请改用外部打开`;
          showToast(msg, "error");
          return { ok: false, fallbackExternal: true, reason: "low_memory", message: msg };
        }
      }
    } catch {
      // Fall back to local tab count and capability limits if status probe fails.
    }

    if (currentCount >= effectiveHard) {
      const msg = `已达到内置会话标签硬上限（${effectiveHard} 个），请先关闭闲置标签或改用外部打开`;
      showToast(msg, "error");
      return { ok: false, fallbackExternal: true, reason: "hard_limit", message: msg };
    }

    if (currentCount >= effectiveSoft) {
      showToast(`当前已开启 ${currentCount + 1} 个内置标签（超过推荐软上限 ${effectiveSoft} 个），建议及时关闭闲置会话`);
    }

    try {
      const [res, persistedCred] = await Promise.all([
        sessionHostApi.createBrowserTab({
          asset_id: params.assetId,
          endpoint_id: params.endpointId,
          ...(params.url ? { url: params.url } : {}),
        }),
        resolvePersistedCredentialSlot(params.assetId, params.endpointId),
      ]);

      const tabId = res.tab_id || `web-${++localTabSeq}`;
      const resolvedUrl = res.url || params.url;
      const isHttp = resolvedUrl.toLowerCase().startsWith("http://");
      const certInfo = res.cert_info ?? res.certificate ?? null;
      const rawBannerState = res.banner?.state ?? res.banner_state ?? res.state;
      const bannerState = normalizeBannerState(
        rawBannerState || (certInfo ? undefined : isHttp ? "HTTP_PLAINTEXT_WARN" : "LOADING"),
        resolvedUrl,
        certInfo,
      );
      let host = "";
      let port = isHttp ? 80 : 443;
      try {
        const u = new URL(resolvedUrl);
        host = u.hostname;
        port = u.port ? Number(u.port) : isHttp ? 80 : 443;
      } catch {
        host = resolvedUrl;
      }

      const initialSlot: "A" | "B" =
        res.auth_slot_used === "A" || res.auth_slot_used === "B"
          ? res.auth_slot_used
          : persistedCred.activeSlot ?? params.slot ?? "A";

      const tab: SessionTab = {
        id: tabId,
        kind: "web",
        assetId: params.assetId,
        endpointId: params.endpointId,
        title: res.title || params.title,
        deviceType: params.deviceType ?? "other",
        url: resolvedUrl,
        host,
        port,
        status: bannerState === "TLS_SELF_SIGNED_FIRST" || bannerState === "TLS_FINGERPRINT_CHANGED" ? "tofu" : "ready",
        profileName: res.profile_name || `isolated-${tabId}`,
        activeSlot: initialSlot,
        bannerState,
        bannerMessage: res.banner_message || res.banner?.message || "",
        bannerWarnings: res.banner_warnings ?? res.banner?.warnings ?? res.warnings ?? [],
        bannerCollapsed: false,
        certInfo,
        allowHttpAutofill: params.allowHttpAutofill,
        autoSubmitRequested: Boolean(params.autoSubmit),
        autoSubmitAllowed: Boolean(res.auto_submit_allowed),
        initialAutofillDone: false,
        credentialSetId: res.credential_set_id ?? persistedCred.setId ?? null,
        adapter: params.adapter ?? null,
      };
      tabs.value = [...tabs.value, tab];
      const reactiveTab = tabs.value[tabs.value.length - 1];
      scheduleSuccessAutoCollapse(reactiveTab);
      startInitialAutofillPoll(reactiveTab.id);

      if (res.warning) showToast(res.warning);
      if (!params.background) {
        activeTabId.value = reactiveTab.id;
        if (splitEnabled.value && !splitRightTabId.value && splitLeftTabId.value !== reactiveTab.id) {
          splitRightTabId.value = reactiveTab.id;
        }
        syncBrowserLayout({ immediate: true });
      }
      return { ok: true, tab: reactiveTab };
    } catch (err) {
      toastError(err, `打开「${params.title}」内置会话失败`);
      return { ok: false, fallbackExternal: true, reason: "host_error", message: String(err) };
    }
  }

  function openSshTab(params: OpenSshTabParams): OpenTabResult {
    if (!canEmbeddedSsh.value) {
      return {
        ok: false,
        fallbackExternal: true,
        reason: "unsupported",
        message: "当前环境不支持内置 SSH 终端，建议改用外部终端",
      };
    }

    const existing = tabs.value.find(
      (t) => t.kind === "ssh" && t.endpointId === params.endpointId && t.assetId === params.assetId,
    );
    if (existing) {
      if (!params.background) void activateTab(existing.id);
      return { ok: true, tab: existing };
    }

    const tabId = `ssh-tab-${++localTabSeq}`;
    const port = params.port && params.port > 0 ? Math.trunc(params.port) : 22;
    const tab: SessionTab = {
      id: tabId,
      kind: "ssh",
      assetId: params.assetId,
      endpointId: params.endpointId,
      title: params.title,
      deviceType: params.deviceType ?? "switch",
      url: `ssh://${params.host}:${port}`,
      host: params.host,
      port,
      username: params.username,
      status: "connecting",
      activeSlot: params.authSlot === "B" ? "B" : "A",
      bannerState: "IDLE",
      bannerMessage: "",
      bannerCollapsed: false,
    };
    tabs.value = [...tabs.value, tab];
    const reactiveTab = tabs.value[tabs.value.length - 1];
    if (!params.background) {
      activeTabId.value = reactiveTab.id;
      syncBrowserLayout({ immediate: true, forceVisible: false });
    }
    return { ok: true, tab: reactiveTab };
  }

  function requestCloseTab(tabId: string, force = false): boolean {
    const tab = tabs.value.find((t) => t.id === tabId);
    if (!tab) return false;
    if (
      !force &&
      tab.kind === "ssh" &&
      (tab.status === "ready" || tab.status === "connecting" || tab.status === "tofu")
    ) {
      pendingSshCloseTabId.value = tab.id;
      return false;
    }
    void closeTab(tabId);
    return true;
  }

  async function closeTab(tabId: string): Promise<void> {
    const idx = tabs.value.findIndex((t) => t.id === tabId);
    if (idx < 0) return;
    const [removed] = tabs.value.splice(idx, 1);
    tabs.value = [...tabs.value];
    clearSuccessTimer(removed.id);
    stopInitialAutofillPoll(removed.id);

    if (pendingSshCloseTabId.value === removed.id) {
      pendingSshCloseTabId.value = null;
    }

    // Save snapshot for Ctrl+Shift+T reopen
    closedHistory.value = [
      {
        kind: removed.kind,
        assetId: removed.assetId,
        endpointId: removed.endpointId,
        title: removed.title,
        deviceType: removed.deviceType,
        url: removed.url,
        host: removed.host,
        port: removed.port,
        username: removed.username,
        allowHttpAutofill: removed.allowHttpAutofill,
        autoSubmit: removed.autoSubmitRequested,
        adapter: removed.adapter,
      },
      ...closedHistory.value,
    ].slice(0, 15);

    if (removed.kind === "web") {
      sessionHostApi.closeBrowserTab(removed.id).catch(() => undefined);
    } else if (removed.kind === "ssh" && removed.sshSessionId) {
      sessionHostApi.deleteSshSession(removed.sshSessionId).catch(() => undefined);
    }

    if (splitLeftTabId.value === removed.id) splitLeftTabId.value = null;
    if (splitRightTabId.value === removed.id) splitRightTabId.value = null;
    if (splitEnabled.value && webTabs.value.length < 2) {
      splitEnabled.value = false;
    }

    if (activeTabId.value === removed.id) {
      const next = tabs.value[idx] ?? tabs.value[idx - 1] ?? null;
      if (next) {
        await activateTab(next.id);
      } else {
        activateWorkbench();
      }
    } else {
      syncBrowserLayout({ immediate: true });
    }
  }

  async function reopenLastClosedTab(): Promise<OpenTabResult | null> {
    const snap = closedHistory.value.shift();
    if (!snap) return null;
    if (snap.kind === "web") {
      return openWebTab({
        assetId: snap.assetId,
        endpointId: snap.endpointId,
        url: snap.url,
        title: snap.title,
        deviceType: snap.deviceType,
        allowHttpAutofill: snap.allowHttpAutofill,
        autoSubmit: snap.autoSubmit,
        adapter: snap.adapter,
      });
    }
    return openSshTab({
      assetId: snap.assetId,
      endpointId: snap.endpointId,
      host: snap.host,
      port: snap.port,
      username: snap.username,
      title: snap.title,
      deviceType: snap.deviceType,
    });
  }

  function toggleSplit(enable?: boolean): void {
    if (!canEmbeddedWeb.value) {
      splitEnabled.value = false;
      return;
    }
    const next = enable !== undefined ? enable : !splitEnabled.value;
    splitEnabled.value = next;
    if (next) {
      // Spec: enabling split view automatically collapses the left device tree to maximize viewport width.
      deviceTreeCollapsed.value = true;
      const curWeb = activeTab.value?.kind === "web" ? activeTab.value : webTabs.value[0] ?? null;
      splitLeftTabId.value = curWeb?.id ?? null;
      const otherWeb = webTabs.value.find((t) => t.id !== splitLeftTabId.value) ?? null;
      splitRightTabId.value = otherWeb?.id ?? null;
    }
    syncBrowserLayout({ immediate: true });
  }

  function setSplitTabs(leftId: string | null, rightId: string | null): void {
    splitLeftTabId.value = leftId;
    splitRightTabId.value = rightId;
    syncBrowserLayout({ immediate: true });
  }

  function beginSplitDrag(): void {
    if (!canEmbeddedWeb.value || !splitEnabled.value) return;
    draggingSplit.value = true;
    // Immediately report dragging: true so host hides both native WebViews during resize drag.
    syncBrowserLayout({ immediate: true, forceVisible: false });
  }

  function updateSplitDrag(ratio: number, containerWidth: number): void {
    splitRatio.value = clampSplitRatio(ratio, containerWidth);
  }

  function endSplitDrag(ratio?: number, containerWidth?: number): void {
    if (ratio !== undefined && containerWidth !== undefined) {
      splitRatio.value = clampSplitRatio(ratio, containerWidth);
    }
    draggingSplit.value = false;
    // Commit final ratio + dragging: false in a single POST.
    syncBrowserLayout({ immediate: true });
  }

  function toggleDeviceTree(collapsed?: boolean): void {
    deviceTreeCollapsed.value = collapsed !== undefined ? collapsed : !deviceTreeCollapsed.value;
    syncBrowserLayout();
  }

  function toggleCredDock(open?: boolean): void {
    credDockOpen.value = open !== undefined ? open : !credDockOpen.value;
    syncBrowserLayout({ immediate: true });
  }

  async function closeAllSessions(): Promise<{ ok: boolean; failedCount: number }> {
    const currentWeb = [...webTabs.value];
    const currentSsh = [...sshTabs.value];
    const failedTabIds = new Set<string>();

    if (currentWeb.length > 0 && canEmbeddedWeb.value) {
      lastReportedVisible.value = true;
      await pushLayoutNow(false);
      try {
        await sessionHostApi.clearAllBrowserSessions();
      } catch {
        for (const t of currentWeb) failedTabIds.add(t.id);
      }
    }

    await Promise.all(
      currentSsh.map(async (t) => {
        if (!t.sshSessionId) return;
        try {
          await sessionHostApi.deleteSshSession(t.sshSessionId);
        } catch {
          failedTabIds.add(t.id);
        }
      }),
    );

    for (const [id, timer] of [...successTimers.entries()]) {
      if (!failedTabIds.has(id)) {
        clearTimeout(timer);
        successTimers.delete(id);
      }
    }
    if (failedTabIds.size === 0) {
      stopAllInitialAutofillPolls();
    } else {
      for (const id of [...initialAutofillPollers.keys()]) {
        if (!failedTabIds.has(id)) stopInitialAutofillPoll(id);
      }
    }

    tabs.value = tabs.value.filter((t) => failedTabIds.has(t.id));
    if (tabs.value.length === 0) {
      activeTabId.value = null;
      splitEnabled.value = false;
      splitLeftTabId.value = null;
      splitRightTabId.value = null;
      pendingSshCloseTabId.value = null;
      closeConfirmOpen.value = false;
    } else {
      if (!tabs.value.some((t) => t.id === activeTabId.value)) {
        activeTabId.value = tabs.value[0]?.id ?? null;
      }
      closeConfirmOpen.value = false;
    }
    return { ok: failedTabIds.size === 0, failedCount: failedTabIds.size };
  }

  function requestWindowClose(): boolean {
    if (tabs.value.length > 0) {
      closeConfirmOpen.value = true;
      return false;
    }
    return true;
  }

  return {
    tabs,
    webTabs,
    sshTabs,
    activeTabId,
    activeTab,
    closedHistory,
    splitEnabled,
    splitRatio,
    splitLeftTabId,
    splitRightTabId,
    deviceTreeCollapsed,
    credDockOpen,
    draggingSplit,
    immersiveRouteActive,
    closeConfirmOpen,
    pendingSshCloseTabId,
    lastBounds,
    credentialMetaRefreshTick,
    canEmbeddedWeb,
    canEmbeddedSsh,
    showTabShell,
    canSplit,
    hasActiveSessions,
    isSessionMode,
    isWebSessionVisible,
    activateWorkbench,
    setImmersiveRoute,
    activateTab,
    cycleTab,
    openWebTab,
    openSshTab,
    requestCloseTab,
    closeTab,
    reopenLastClosedTab,
    applyBrowserTabResponse,
    applyAutofillResponse,
    stopInitialAutofillPoll,
    resumeInitialAutofillAfterTofu,
    setTabBanner,
    toggleSplit,
    setSplitTabs,
    beginSplitDrag,
    updateSplitDrag,
    endSplitDrag,
    toggleDeviceTree,
    toggleCredDock,
    updateViewportBounds,
    syncBrowserLayout,
    closeAllSessions,
    requestWindowClose,
  };
}
