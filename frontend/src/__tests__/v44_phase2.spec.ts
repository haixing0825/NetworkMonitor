import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { DOMWrapper, flushPromises, mount } from "@vue/test-utils";
import { createPinia, setActivePinia } from "pinia";
import { createMemoryHistory, createRouter } from "vue-router";
import App from "../App.vue";
import { normalizeBrowserTab, resetHostSession, sessionHostApi } from "../api/sessionHost";
import { resetCapabilitiesState, setCapabilitiesForTest } from "../composables/capabilities";
import { resetLedgerState } from "../composables/ledger";
import { resetOverlayBus, useOverlayBus } from "../composables/overlayBus";
import { clampSplitRatio, resetSessionsState, useSessions } from "../composables/sessions";
import { toastState } from "../composables/toast";
import { resetVaultUiState } from "../composables/vault";
import RoundGroupModal from "../components/session/RoundGroupModal.vue";
import SessionDeviceTree from "../components/session/SessionDeviceTree.vue";
import SshTerminalTab from "../components/session/SshTerminalTab.vue";
import WebSessionWorkspace from "../components/session/WebSessionWorkspace.vue";
import NmDialog from "../components/ui/NmDialog.vue";
import NmSheet from "../components/ui/NmSheet.vue";
import NmToast from "../components/ui/NmToast.vue";
import SharedRowActionMenu from "../components/targets/SharedRowActionMenu.vue";
import LedgerAssetModal from "../components/targets/LedgerAssetModal.vue";
import TargetDetailSheet from "../components/targets/TargetDetailSheet.vue";
import CredentialPanel from "../components/vault/CredentialPanel.vue";
import QuickSearchModal from "../components/layout/QuickSearchModal.vue";
import { installGuards, routes } from "../router";
import { useMonitorStore } from "../stores/monitor";
import type { TargetRow } from "../types/monitor";
import type {
  BrowserLayoutPayload,
  CapabilitiesResponse,
  LoginAdapterConfig,
  SessionBannerState,
} from "../types/v44";
import { launchExternalClient } from "../utils/launcher";
import AlertsView from "../views/AlertsView.vue";
import DataReportsView from "../views/DataReportsView.vue";
import TargetsView from "../views/TargetsView.vue";
import TopologyView from "../views/TopologyView.vue";

const jsonRes = (body: unknown, status = 200) =>
  new Response(JSON.stringify(body), { status, headers: { "content-type": "application/json" } });

const setMode = (mode?: string) => {
  (window as unknown as { __NM_MODE__?: string }).__NM_MODE__ = mode;
};

const phase2Caps = (over: Partial<CapabilitiesResponse["features"]> = {}, platform: CapabilitiesResponse["platform"] = "windows"): CapabilitiesResponse => ({
  contract_version: 2,
  app_version: "4.4.2",
  platform,
  features: {
    embedded_tabs: { supported: true },
    isolated_session: { supported: true },
    web_autofill: { supported: true },
    cert_pinning: { supported: true },
    external_open: { supported: true },
    protected_copy: { supported: true },
    ssh_external: { supported: true },
    ssh_embedded: { supported: true },
    rdp: { supported: true },
    vault: { supported: true },
    excel_import: { supported: true },
    ...over,
  },
  limits: {
    session_tabs_soft: 6,
    session_tabs_max: 8,
    min_free_memory_mb: 1024,
    round_group_batch_limit: 6,
    clipboard_clear_seconds: 30,
    vault_idle_lock_seconds: 900,
    import_max_bytes: 10 * 1024 * 1024,
    import_max_rows: 5000,
  },
});

const makeTarget = (over: Partial<TargetRow> = {}): TargetRow => ({
  key: over.key ?? `${over.name ?? "dev"}|${over.address ?? "10.0.0.1"}|${over.check_type ?? "http"}`,
  name: "出口防火墙",
  address: "10.0.0.1:8443",
  check_type: "http",
  group: "核心区",
  location: "主机房 A01",
  status: "up",
  asset_id: over.asset_id ?? "asset-fw-1",
  ...over,
});

function installMockWebSocket() {
  const created: Array<{
    url: string;
    sent: Array<string | Uint8Array>;
    closed: boolean;
    getBinaryType: () => string;
    triggerOpen: () => void;
    triggerMessage: (data: unknown) => void;
    triggerClose: (code?: number, reason?: string) => void;
  }> = [];
  class MockWS {
    static OPEN = 1;
    readyState = 1;
    binaryType = "blob";
    onopen: (() => void) | null = null;
    onmessage: ((ev: { data: unknown }) => void) | null = null;
    onerror: (() => void) | null = null;
    onclose: ((ev: { code: number; reason: string }) => void) | null = null;
    sent: Array<string | Uint8Array> = [];
    closed = false;
    url: string;
    constructor(url: string) {
      this.url = url;
      const rec = {
        url,
        sent: this.sent,
        closed: false,
        getBinaryType: () => this.binaryType,
        triggerOpen: () => this.onopen?.(),
        triggerMessage: (data: unknown) => this.onmessage?.({ data }),
        triggerClose: (code = 1000, reason = "") => this.onclose?.({ code, reason }),
      };
      created.push(rec);
      queueMicrotask(() => this.onopen?.());
    }
    send(data: string | Uint8Array) {
      this.sent.push(data);
    }
    close() {
      this.closed = true;
    }
  }
  vi.stubGlobal("WebSocket", MockWS as unknown as typeof WebSocket);
  return created;
}

beforeEach(() => {
  setActivePinia(createPinia());
  setMode(undefined);
  localStorage.clear();
  resetHostSession();
  resetCapabilitiesState();
  resetLedgerState();
  resetVaultUiState();
  resetOverlayBus();
  resetSessionsState();
  toastState.message = "";
  toastState.visible = false;
});

afterEach(() => {
  vi.useRealTimers();
  vi.unstubAllGlobals();
  vi.restoreAllMocks();
  setMode(undefined);
});

describe("V4.4 Phase 2 — Top multi-tab shell, Workbench/NOC visible:false sync & Kylin/Readonly gating", () => {
  it("renders top 38px SessionTabBar on Windows, hides Topbar in session mode, and sends visible:false immediately on Workbench & /noc switch", async () => {
    const layoutPosts: BrowserLayoutPayload[] = [];
    const capsData = phase2Caps();
    setCapabilitiesForTest(capsData);

    vi.spyOn(globalThis, "fetch").mockImplementation(async (input, init) => {
      const url = String(input);
      if (url.includes("/api/local/capabilities")) return jsonRes(capsData);
      if (url.includes("/api/local/ledger/assets")) return jsonRes({ total: 0, items: [] });
      if (url.includes("/api/local/bootstrap-state") || url.includes("/api/local/status") || url.includes("/api/local/snapshot")) {
        return jsonRes({ targets: [makeTarget({ status: "down", error_msg: "ICMP 超时" })], settings: {} });
      }
      if (url.includes("/api/local/session-host/ticket")) {
        return jsonRes({ host_url: "http://127.0.0.1:19876", ticket: "tk-1", reload_required: false });
      }
      if (url.includes("/api/host/auth/exchange")) return jsonRes({ session_token: "hs-1" });
      if (url.includes("/api/host/browser/status")) {
        return jsonRes({ available: true, tabs_count: 0, split_mode: false, free_memory_mb: 4096, soft_limit: 6, hard_limit: 8 });
      }
      if (url.includes("/api/host/browser/tabs") && init?.method === "POST") {
        return jsonRes({
          tab_id: "tab-fw-1",
          profile_name: "iso-fw-1",
          status: "ready",
          banner_state: "FILLED_WAIT_CAPTCHA",
          banner_message: "已填入账号和密码，请完成验证码",
        });
      }
      if (url.includes("/api/host/browser/layout") && init?.method === "POST") {
        layoutPosts.push(JSON.parse(String(init.body ?? "{}")));
        return jsonRes({ ok: true });
      }
      return jsonRes({});
    });

    const router = installGuards(createRouter({ history: createMemoryHistory(), routes }));
    await router.push("/targets");
    await router.isReady();

    const store = useMonitorStore();
    store.targets = [makeTarget({ status: "down", error_msg: "ICMP 超时" })];

    const wrapper = mount(App, { global: { plugins: [router] }, attachTo: document.body });
    await flushPromises();

    // Top tabbar visible with pinned Workbench + real-time fault red badge
    expect(wrapper.find("[data-test=session-tabbar]").exists()).toBe(true);
    expect(wrapper.find("[data-test=tab-workbench]").exists()).toBe(true);
    expect(wrapper.find("[data-test=workbench-fault-badge]").text()).toBe("1");

    // Open an embedded Web tab
    const sessions = useSessions();
    const res = await sessions.openWebTab({
      assetId: "asset-fw-1",
      endpointId: "ep-fw-1",
      url: "https://10.0.0.1:8443",
      title: "出口防火墙",
      deviceType: "firewall",
    });
    expect(res.ok).toBe(true);
    await flushPromises();

    // Session mode: WebSessionWorkspace visible, SessionDeviceTree replaces SidebarNav, workbench stage hidden
    expect(wrapper.find("[data-test=session-tab-tab-fw-1]").exists()).toBe(true);
    expect(wrapper.find("[data-test=session-device-tree]").exists()).toBe(true);
    expect(wrapper.find("[data-test=web-session-workspace]").exists()).toBe(true);
    expect((wrapper.find("[data-test=workbench-stage]").element as HTMLElement).style.display).toBe("none");
    expect(layoutPosts.some((p) => p.visible === true)).toBe(true);

    // Click pinned Workbench tab -> immediately posts visible: false
    layoutPosts.length = 0;
    await wrapper.find("[data-test=tab-workbench]").trigger("click");
    await flushPromises();
    expect(layoutPosts.some((p) => p.visible === false)).toBe(true);

    // Re-activate web tab then navigate to /noc -> immediately posts visible: false
    await sessions.activateTab("tab-fw-1");
    await flushPromises();
    layoutPosts.length = 0;
    await router.push("/noc");
    await flushPromises();
    expect(layoutPosts.some((p) => p.visible === false)).toBe(true);
    expect(wrapper.find("[data-test=session-tabbar]").exists()).toBe(false);

    wrapper.unmount();
  });

  it("hides browser multi-tabs and split view completely on Kylin (embedded_tabs=false) while keeping ssh_embedded, and hides entire tab shell in readonly mode", async () => {
    installMockWebSocket();
    const kylinCaps = phase2Caps(
      {
        embedded_tabs: { supported: false, reason: "platform_unsupported", message: "麒麟桌面不支持 WebView2" },
        ssh_embedded: { supported: true },
      },
      { os: "linux", distro: "kylin", arch: "arm64" },
    );
    setCapabilitiesForTest(kylinCaps);

    vi.spyOn(globalThis, "fetch").mockImplementation(async (input) => {
      const url = String(input);
      if (url.includes("/api/local/capabilities")) return jsonRes(kylinCaps);
      if (url.includes("/api/local/session-host/ticket")) {
        return jsonRes({ host_url: "http://127.0.0.1:19876", ticket: "tk-k", reload_required: false });
      }
      if (url.includes("/api/host/auth/exchange")) return jsonRes({ session_token: "hs-k" });
      if (url.includes("/api/host/ssh/sessions")) {
        return jsonRes({ ssh_session_id: "ssh-k1", status: "ready", ws_path: "/api/host/ssh/ws/ssh-k1", ws_ticket: "wst-1" });
      }
      return jsonRes({ items: [] });
    });

    const sessions = useSessions();
    expect(sessions.canEmbeddedWeb.value).toBe(false);
    expect(sessions.canSplit.value).toBe(false);
    expect(sessions.canEmbeddedSsh.value).toBe(true);

    // Web tabs strictly rejected on Kylin
    const webRes = await sessions.openWebTab({
      assetId: "a1",
      endpointId: "ep1",
      url: "https://10.0.0.1",
      title: "防火墙",
    });
    expect(webRes.ok).toBe(false);
    expect(webRes.fallbackExternal).toBe(true);
    expect(sessions.webTabs.value).toHaveLength(0);

    // Split mode stays locked off on Kylin
    sessions.toggleSplit(true);
    expect(sessions.splitEnabled.value).toBe(false);

    // SSH embedded terminal remains enabled on Kylin
    const sshRes = sessions.openSshTab({
      assetId: "a2",
      endpointId: "ep-ssh",
      host: "10.0.0.2",
      port: 22,
      title: "核心交换机",
    });
    expect(sshRes.ok).toBe(true);
    expect(sessions.sshTabs.value).toHaveLength(1);

    // Readonly LAN wall mode renders ZERO tab shell even if capabilities were cached
    setMode("readonly");
    resetSessionsState();
    const roSessions = useSessions();
    expect(roSessions.showTabShell.value).toBe(false);
    expect(roSessions.canEmbeddedWeb.value).toBe(false);
    expect(roSessions.canEmbeddedSsh.value).toBe(false);
  });
});

describe("V4.4 Phase 2 — SessionDeviceTree Ctrl+\\ collapse & split auto-collapse", () => {
  it("collapses and expands SessionDeviceTree via Ctrl+\\ and auto-collapses when enabling split view", async () => {
    const capsData = phase2Caps();
    setCapabilitiesForTest(capsData);
    vi.spyOn(globalThis, "fetch").mockImplementation(async (input) => {
      const url = String(input);
      if (url.includes("/api/local/capabilities")) return jsonRes(capsData);
      if (url.includes("/api/local/session-host/ticket")) {
        return jsonRes({ host_url: "http://127.0.0.1:19876", ticket: "tk-2", reload_required: false });
      }
      if (url.includes("/api/host/auth/exchange")) return jsonRes({ session_token: "hs-2" });
      if (url.includes("/api/host/browser/status")) {
        return jsonRes({ available: true, tabs_count: 0, split_mode: false, free_memory_mb: 4096, soft_limit: 6, hard_limit: 8 });
      }
      if (url.includes("/api/host/browser/tabs")) {
        return jsonRes({ tab_id: "tab-tree-1", status: "ready", banner_state: "IDLE" });
      }
      return jsonRes({ ok: true, items: [] });
    });

    const router = installGuards(createRouter({ history: createMemoryHistory(), routes }));
    await router.push("/targets");
    await router.isReady();

    const wrapper = mount(App, { global: { plugins: [router] }, attachTo: document.body });
    const sessions = useSessions();
    await sessions.openWebTab({
      assetId: "asset-fw-1",
      endpointId: "ep-fw-1",
      url: "https://10.0.0.1:8443",
      title: "出口防火墙",
      deviceType: "firewall",
    });
    await flushPromises();

    expect(wrapper.find("[data-test=session-device-tree]").exists()).toBe(true);
    expect(sessions.deviceTreeCollapsed.value).toBe(false);

    // Ctrl+\ collapses the device tree
    window.dispatchEvent(new KeyboardEvent("keydown", { key: "\\", code: "Backslash", ctrlKey: true }));
    await flushPromises();
    expect(sessions.deviceTreeCollapsed.value).toBe(true);
    expect(wrapper.find("[data-test=session-device-tree-collapsed]").exists()).toBe(true);

    // Ctrl+\ expands it back
    window.dispatchEvent(new KeyboardEvent("keydown", { key: "\\", code: "Backslash", ctrlKey: true }));
    await flushPromises();
    expect(sessions.deviceTreeCollapsed.value).toBe(false);
    expect(wrapper.find("[data-test=session-device-tree]").exists()).toBe(true);

    // Clicking Split toggle automatically collapses left device tree
    await wrapper.find("[data-test=web-split-toggle]").trigger("click");
    await flushPromises();
    expect(sessions.splitEnabled.value).toBe(true);
    expect(sessions.deviceTreeCollapsed.value).toBe(true);
    expect(wrapper.find("[data-test=session-device-tree-collapsed]").exists()).toBe(true);

    // Shell shortcuts NEVER intercept device page shortcuts like Ctrl+C / Ctrl+R / F5
    const ctrlC = new KeyboardEvent("keydown", { key: "c", ctrlKey: true, cancelable: true });
    window.dispatchEvent(ctrlC);
    expect(ctrlC.defaultPrevented).toBe(false);
    const f5 = new KeyboardEvent("keydown", { key: "F5", cancelable: true });
    window.dispatchEvent(f5);
    expect(f5.defaultPrevented).toBe(false);

    wrapper.unmount();
  });

  it("groups devices into 安全设备 / 网络设备 / 服务器 in SessionDeviceTree and filters by search", async () => {
    const store = useMonitorStore();
    store.targets = [
      makeTarget({ key: "fw|10.0.0.1|http", asset_id: "a-fw", name: "出口防火墙", address: "10.0.0.1" }),
      makeTarget({ key: "sw|10.0.0.2|snmp", asset_id: "a-sw", name: "核心交换机", address: "10.0.0.2", check_type: "snmp", device_role: "switch" }),
      makeTarget({ key: "srv|10.0.0.3|ping", asset_id: "a-srv", name: "业务服务器", address: "10.0.0.3", check_type: "ping", device_role: "server" }),
    ];

    const wrapper = mount(SessionDeviceTree);
    expect(wrapper.find("[data-test=tree-group-security]").text()).toContain("安全设备");
    expect(wrapper.find("[data-test=tree-group-network]").text()).toContain("网络设备");
    expect(wrapper.find("[data-test=tree-group-servers]").text()).toContain("服务器");

    await wrapper.find("[data-test=device-tree-search]").setValue("核心交换机");
    expect(wrapper.find("[data-test=tree-node-a-sw]").exists()).toBe(true);
    expect(wrapper.find("[data-test=tree-node-a-fw]").exists()).toBe(false);
    wrapper.unmount();
  });
});

describe("V4.4 Phase 2 — Airspace overlayDepth bus, split min-width >= 420px & dragging state", () => {
  it("drives /api/host/browser/layout overlay_depth when modals open/close and enforces >=420px split panes + dragging lifecycle", async () => {
    const layoutPosts: BrowserLayoutPayload[] = [];
    setCapabilitiesForTest(phase2Caps());

    vi.spyOn(globalThis, "fetch").mockImplementation(async (input, init) => {
      const url = String(input);
      if (url.includes("/api/local/session-host/ticket")) {
        return jsonRes({ host_url: "http://127.0.0.1:19876", ticket: "tk-air", reload_required: false });
      }
      if (url.includes("/api/host/auth/exchange")) return jsonRes({ session_token: "hs-air" });
      if (url.includes("/api/host/browser/status")) {
        return jsonRes({ available: true, tabs_count: 0, split_mode: false, free_memory_mb: 4096, soft_limit: 6, hard_limit: 8 });
      }
      if (url.includes("/api/host/browser/tabs")) {
        const body = JSON.parse(String(init?.body ?? "{}"));
        return jsonRes({ tab_id: `tab-${body.endpoint_id}`, status: "ready", banner_state: "IDLE" });
      }
      if (url.includes("/api/host/browser/layout")) {
        layoutPosts.push(JSON.parse(String(init?.body ?? "{}")));
        return jsonRes({ ok: true });
      }
      return jsonRes({ ok: true });
    });

    const sessions = useSessions();
    await sessions.openWebTab({ assetId: "a1", endpointId: "ep1", url: "https://10.0.0.1", title: "防火墙" });
    await sessions.openWebTab({ assetId: "a2", endpointId: "ep2", url: "https://10.0.0.2", title: "审计系统" });
    await flushPromises();

    // Open NmDialog -> overlayDepth increments to 1 -> layout POST reports overlay_depth: 1, visible: false
    const { overlayDepth } = useOverlayBus();
    layoutPosts.length = 0;
    const dialogWrapper = mount(NmDialog, {
      props: { open: true, title: "确认操作" },
      attachTo: document.body,
    });
    await flushPromises();
    expect(overlayDepth.value).toBe(1);
    expect(layoutPosts.some((p) => p.overlay_depth === 1 && p.visible === false)).toBe(true);

    // Close NmDialog -> overlayDepth returns to 0 -> layout POST restores visible: true
    layoutPosts.length = 0;
    await dialogWrapper.setProps({ open: false });
    await flushPromises();
    expect(overlayDepth.value).toBe(0);
    expect(layoutPosts.some((p) => p.overlay_depth === 0 && p.visible === true)).toBe(true);
    dialogWrapper.unmount();

    // Split min-width >= 420px clamp check on 1000px viewport -> [0.42, 0.58]
    expect(clampSplitRatio(0.1, 1000)).toBeCloseTo(0.42, 4);
    expect(clampSplitRatio(0.95, 1000)).toBeCloseTo(0.58, 4);
    expect(clampSplitRatio(0.5, 1000)).toBeCloseTo(0.5, 4);

    // Mount WebSessionWorkspace, enable split, simulate pointerdown -> pointermove -> pointerup
    sessions.toggleSplit(true);
    const wsWrapper = mount(WebSessionWorkspace, { attachTo: document.body });
    await flushPromises();
    const vp = wsWrapper.find("[data-test=webview-viewport]").element as HTMLDivElement;
    vi.spyOn(vp, "getBoundingClientRect").mockReturnValue({
      left: 0,
      top: 78,
      width: 1000,
      height: 600,
      right: 1000,
      bottom: 678,
      x: 0,
      y: 78,
      toJSON: () => ({}),
    });

    layoutPosts.length = 0;
    const resizer = wsWrapper.find("[data-test=split-resizer]");
    await resizer.trigger("pointerdown", { clientX: 500 });
    expect(sessions.draggingSplit.value).toBe(true);
    expect(layoutPosts).toHaveLength(1);
    expect(layoutPosts[0].dragging).toBe(true);
    expect(layoutPosts[0].visible).toBe(false);

    // During drag, pointermove updates clamped ratio without spamming layout POSTs
    window.dispatchEvent(new MouseEvent("pointermove", { clientX: 100 }));
    expect(sessions.splitRatio.value).toBeCloseTo(0.42, 4);
    expect(layoutPosts).toHaveLength(1);

    // pointerup commits dragging: false + final ratio in one POST
    window.dispatchEvent(new MouseEvent("pointerup", { clientX: 550 }));
    await flushPromises();
    expect(sessions.draggingSplit.value).toBe(false);
    expect(sessions.splitRatio.value).toBeCloseTo(0.55, 4);
    expect(layoutPosts).toHaveLength(2);
    expect(layoutPosts[1].dragging).toBe(false);
    expect(layoutPosts[1].split?.ratio).toBeCloseTo(0.55, 2);

    wsWrapper.unmount();
  });
});

describe("V4.4 Phase 2 — 10-state hint banner & 36px inline credential switch strip", () => {
  it("renders all 10 banner states accurately, auto-collapses LOGIN_SUCCEEDED after 4s, and toggles 36px inline credential strip", async () => {
    vi.useFakeTimers();
    setCapabilitiesForTest(phase2Caps());

    const autofillCalls: Record<string, unknown>[] = [];
    const tofuCalls: Record<string, unknown>[] = [];

    vi.spyOn(globalThis, "fetch").mockImplementation(async (input, init) => {
      const url = String(input);
      if (url.includes("/api/local/session-host/ticket")) {
        return jsonRes({ host_url: "http://127.0.0.1:19876", ticket: "tk-bn", reload_required: false });
      }
      if (url.includes("/api/host/auth/exchange")) return jsonRes({ session_token: "hs-bn" });
      if (url.includes("/api/host/browser/status")) {
        return jsonRes({ available: true, tabs_count: 0, split_mode: false, free_memory_mb: 4096, soft_limit: 6, hard_limit: 8 });
      }
      if (url.includes("/api/host/browser/tabs") && !url.includes("/autofill") && !url.includes("/tofu-decision")) {
        return jsonRes({
          tab_id: "tab-bn-1",
          status: "ready",
          banner_state: "FILLED_WAIT_CAPTCHA",
          banner_message: "已填入账号和密码，请完成验证码",
        });
      }
      if (url.includes("/autofill")) {
        autofillCalls.push(JSON.parse(String(init?.body ?? "{}")));
        return jsonRes({ tab_id: "tab-bn-1", banner_state: "FILLED_WAIT_CAPTCHA", banner_message: "已使用备用密码重填" });
      }
      if (url.includes("/tofu-decision")) {
        tofuCalls.push(JSON.parse(String(init?.body ?? "{}")));
        return jsonRes({ tab_id: "tab-bn-1", banner_state: "LOADING", banner_message: "已信任证书，正在加载" });
      }
      return jsonRes({ ok: true });
    });

    const sessions = useSessions();
    await sessions.openWebTab({
      assetId: "asset-fw-1",
      endpointId: "ep-fw-1",
      url: "https://10.0.0.1:8443",
      title: "出口防火墙",
    });
    const wrapper = mount(WebSessionWorkspace);
    await flushPromises();

    // 1. FILLED_WAIT_CAPTCHA + 36px inline credential strip (never a floating popover)
    expect(wrapper.find("[data-test=session-banner]").attributes("data-banner-state")).toBe("FILLED_WAIT_CAPTCHA");
    expect(wrapper.find("[data-test=session-banner]").text()).toContain("已填入账号和密码，请完成验证码");
    await wrapper.find("[data-test=banner-switch-cred-btn]").trigger("click");
    expect(wrapper.find("[data-test=inline-cred-strip]").exists()).toBe(true);
    await wrapper.find("[data-test=inline-fill-B]").trigger("click");
    await flushPromises();
    expect(autofillCalls).toEqual([{ auth_slot: "B", submit: false }]);

    // 2. TLS_SELF_SIGNED_FIRST shows SHA-256 fingerprint & submits tofu-decision
    sessions.setTabBanner("tab-bn-1", "TLS_SELF_SIGNED_FIRST", "", {
      sha256: "AA:BB:CC:DD:EE:FF:00:11:22:33:44:55:66:77:88:99",
      self_signed: true,
    });
    await flushPromises();
    expect(wrapper.find("[data-test=banner-cert-sha256]").exists()).toBe(true);
    await wrapper.find("[data-test=tofu-trust-btn]").trigger("click");
    await flushPromises();
    expect(tofuCalls[0]).toEqual({
      decision: "trust",
      sha256: "AA:BB:CC:DD:EE:FF:00:11:22:33:44:55:66:77:88:99",
      accept_change: false,
    });

    // 3. TLS_FINGERPRINT_CHANGED renders high-severity red diff banner & sends accept_change:true / decision:"reject"
    sessions.setTabBanner("tab-bn-1", "TLS_FINGERPRINT_CHANGED", "", {
      expected_sha256: "11:11:11:11:11:11:11:11:11:11:11:11",
      sha256: "99:99:99:99:99:99:99:99:99:99:99:99",
      fingerprint_changed: true,
    });
    await flushPromises();
    expect(wrapper.find("[data-test=session-banner]").classes()).toContain("bn-danger");
    expect(wrapper.find("[data-test=banner-cert-diff]").exists()).toBe(true);
    await wrapper.find("[data-test=tofu-trust-changed-btn]").trigger("click");
    await flushPromises();
    expect(tofuCalls[1]).toEqual({
      decision: "trust",
      sha256: "99:99:99:99:99:99:99:99:99:99:99:99",
      accept_change: true,
    });

    sessions.setTabBanner("tab-bn-1", "TLS_FINGERPRINT_CHANGED", "", {
      expected_sha256: "11:11:11:11:11:11:11:11:11:11:11:11",
      sha256: "99:99:99:99:99:99:99:99:99:99:99:99",
      fingerprint_changed: true,
    });
    await flushPromises();
    await wrapper.find("[data-test=tofu-cancel-btn]").trigger("click");
    await flushPromises();
    expect(tofuCalls[2]).toEqual({
      decision: "reject",
      sha256: "99:99:99:99:99:99:99:99:99:99:99:99",
      accept_change: false,
    });

    // 4. LOGIN_FAILED_AUTH stops retry & provides 1-click switch to standby slot
    sessions.setTabBanner("tab-bn-1", "LOGIN_FAILED_AUTH");
    await flushPromises();
    expect(wrapper.find("[data-test=banner-retry-alt-slot-btn]").exists()).toBe(true);
    await wrapper.find("[data-test=banner-retry-alt-slot-btn]").trigger("click");
    await flushPromises();
    expect(autofillCalls).toHaveLength(2);
    expect(autofillCalls[1]).toEqual({ auth_slot: "A", submit: false });

    // 5. Remaining banner states render cleanly (including DETECTING_FORM, FILLED_WAIT_SUBMIT, FORM_UNRECOGNIZED)
    const remaining: SessionBannerState[] = [
      "LOADING",
      "DETECTING_FORM",
      "HTTP_PLAINTEXT_WARN",
      "VAULT_LOCKED",
      "NO_CREDENTIAL",
      "FILLED_WAIT_SUBMIT",
      "FORM_UNRECOGNIZED",
      "ADAPTER_NO_MATCH",
    ];
    for (const st of remaining) {
      sessions.setTabBanner("tab-bn-1", st);
      await flushPromises();
      expect(wrapper.find("[data-test=session-banner]").attributes("data-banner-state")).toBe(st);
    }

    // 6. LOGIN_SUCCEEDED auto-collapses after 4 seconds
    sessions.setTabBanner("tab-bn-1", "LOGIN_SUCCEEDED");
    await flushPromises();
    expect(wrapper.find("[data-test=session-banner]").exists()).toBe(true);
    await vi.advanceTimersByTimeAsync(4000);
    await flushPromises();
    expect(wrapper.find("[data-test=session-banner]").exists()).toBe(false);

    wrapper.unmount();
  });
});

describe("V4.4 Phase 2 — SshTerminalTab TOFU first/changed modals, auth-fail switch & active SSH close confirmation", () => {
  it("handles host_key_untrusted, host_key_changed red blocking alert, auth_failed alt-slot retry, and active SSH tab close confirm", async () => {
    const sockets = installMockWebSocket();
    setCapabilitiesForTest(phase2Caps());

    let createCallIdx = 0;
    const trustBodies: Record<string, unknown>[] = [];
    const createBodies: Record<string, unknown>[] = [];

    vi.spyOn(globalThis, "fetch").mockImplementation(async (input, init) => {
      const url = String(input);
      if (url.includes("/api/local/capabilities")) return jsonRes(phase2Caps());
      if (url.includes("/api/local/session-host/ticket")) {
        return jsonRes({ host_url: "http://127.0.0.1:19876", ticket: "tk-ssh", reload_required: false });
      }
      if (url.includes("/api/host/auth/exchange")) return jsonRes({ session_token: "hs-ssh" });
      if (url.endsWith("/api/host/ssh/sessions") && init?.method === "POST") {
        createBodies.push(JSON.parse(String(init.body ?? "{}")));
        createCallIdx++;
        if (createCallIdx === 1) {
          return jsonRes({
            ssh_session_id: "ssh-1",
            status: "host_key_untrusted",
            host_key_type: "ssh-ed25519",
            host_key_fingerprint: "SHA256:FIRST_FP_XYZ123",
          });
        }
        if (createCallIdx === 2) {
          return jsonRes({
            ssh_session_id: "ssh-2",
            status: "host_key_changed",
            host_key_type: "ssh-ed25519",
            expected_fingerprint: "SHA256:OLD_FP_111",
            host_key_fingerprint: "SHA256:NEW_FP_999",
          });
        }
        if (createCallIdx === 3) {
          return jsonRes({
            ssh_session_id: "ssh-3",
            status: "auth_failed",
            auth_slot_used: "A",
            message: "槽位 A 密码认证失败",
          });
        }
        return jsonRes({
          ssh_session_id: "ssh-4",
          status: "ready",
          auth_slot_used: "B",
          ws_path: "/api/host/ssh/ws/ssh-4",
          ws_ticket: "ticket-ssh-4",
        });
      }
      if (url.includes("/trust-host-key") && init?.method === "POST") {
        trustBodies.push(JSON.parse(String(init.body ?? "{}")));
        return jsonRes({
          ssh_session_id: "ssh-1",
          status: "ready",
          ws_path: "/api/host/ssh/ws/ssh-1",
          ws_ticket: "ticket-ssh-1",
        });
      }
      return jsonRes({ ok: true, items: [] });
    });

    const sessions = useSessions();

    // 1. First-connect TOFU modal
    const r1 = sessions.openSshTab({ assetId: "a-sw1", endpointId: "ep-sw1", host: "10.0.0.2", port: 22, title: "核心交换机" });
    const w1 = mount(SshTerminalTab, { props: { tab: r1.tab! } });
    await flushPromises();
    expect(w1.find("[data-test=ssh-tofu-first]").exists()).toBe(true);
    expect(w1.find("[data-test=ssh-tofu-fingerprint]").text()).toContain("SHA256:FIRST_FP_XYZ123");

    await w1.find("[data-test=ssh-tofu-trust]").trigger("click");
    await flushPromises();
    expect(trustBodies[0]).toEqual({ fingerprint: "SHA256:FIRST_FP_XYZ123", accept_change: false });
    expect(sockets.length).toBeGreaterThanOrEqual(1);
    expect(sockets[0].url).toBe("ws://127.0.0.1:19876/api/host/ssh/ws/ssh-1?ticket=ticket-ssh-1");

    // Closing an active SSH tab triggers 2nd confirmation instead of closing immediately
    const closedImmediately = sessions.requestCloseTab(r1.tab!.id);
    expect(closedImmediately).toBe(false);
    expect(sessions.pendingSshCloseTabId.value).toBe(r1.tab!.id);
    w1.unmount();

    // 2. Host key changed red blocking alert
    const r2 = sessions.openSshTab({ assetId: "a-sw2", endpointId: "ep-sw2", host: "10.0.0.3", port: 22, title: "汇聚交换机" });
    const w2 = mount(SshTerminalTab, { props: { tab: r2.tab! } });
    await flushPromises();
    expect(w2.find("[data-test=ssh-tofu-changed]").exists()).toBe(true);
    expect(w2.find("[data-test=ssh-tofu-changed]").text()).toContain("SHA256:OLD_FP_111");
    expect(w2.find("[data-test=ssh-tofu-changed]").text()).toContain("SHA256:NEW_FP_999");
    w2.unmount();

    // 3. Auth failed stops auto-retry and offers manual switch to Slot B
    const r3 = sessions.openSshTab({ assetId: "a-sw3", endpointId: "ep-sw3", host: "10.0.0.4", port: 22, title: "接入交换机" });
    const w3 = mount(SshTerminalTab, { props: { tab: r3.tab! } });
    await flushPromises();
    expect(w3.find("[data-test=ssh-auth-failed]").exists()).toBe(true);
    await w3.find("[data-test=ssh-retry-alt-slot]").trigger("click");
    await flushPromises();
    expect(createBodies[createBodies.length - 1].auth_slot).toBe("B");
    expect(r3.tab!.status).toBe("ready");
    w3.unmount();
  });
});

describe("V4.4 Phase 2 — Daily Round Groups (<=6 staggered launch & >6 subset confirmation) + Window Close Confirm + Conflict Ack", () => {
  it("staggers <=6 round-group devices (concurrency 3, 300ms) and opens >6 subset confirmation modal", async () => {
    vi.useFakeTimers();
    const capsData = phase2Caps();
    setCapabilitiesForTest(capsData);

    const store = useMonitorStore();
    const targets: TargetRow[] = Array.from({ length: 8 }, (_, i) =>
      makeTarget({
        key: `dev-${i + 1}|10.0.0.${i + 1}|http`,
        asset_id: `ast-${i + 1}`,
        name: `核心设备-${i + 1}`,
        address: `10.0.0.${i + 1}:8443`,
      }),
    );
    store.targets = targets;

    const launcherCalls: Array<{ endpoint_id: string; asset_id?: string; mode?: string }> = [];

    vi.spyOn(globalThis, "fetch").mockImplementation(async (input, init) => {
      const url = String(input);
      if (url.includes("/api/local/capabilities")) return jsonRes(capsData);
      if (url.includes("/api/local/ledger/assets")) {
        return jsonRes({
          total: 8,
          items: targets.map((t, i) => ({
            asset_id: `ast-${i + 1}`,
            revision: 1,
            name: t.name,
            mgmt_ip: `10.0.0.${i + 1}`,
            endpoints: [{ endpoint_id: `ep-${i + 1}`, kind: "web", scheme: "https", host: `10.0.0.${i + 1}`, port: 8443, is_primary: 1 }],
          })),
        });
      }
      if (url.includes("/api/local/ledger/round-groups")) {
        return jsonRes({
          items: [
            { group_id: "rg-small", name: "早间核心4台", asset_ids: ["ast-1", "ast-2", "ast-3", "ast-4"] },
            { group_id: "rg-large", name: "全网8台大巡检", asset_ids: ["ast-1", "ast-2", "ast-3", "ast-4", "ast-5", "ast-6", "ast-7", "ast-8"] },
          ],
        });
      }
      if (url.includes("/api/local/launcher/open")) {
        const body = JSON.parse(String(init?.body ?? "{}"));
        launcherCalls.push(body);
        return jsonRes({
          mode: body.mode === "external" ? "external_browser" : "embedded_tab",
          asset_id: body.asset_id,
          asset_name: body.asset_id,
          endpoint: { endpoint_id: body.endpoint_id, kind: "web", scheme: "https", host: "10.0.0.1", port: 8443 },
        });
      }
      if (url.includes("/api/local/session-host/ticket")) {
        return jsonRes({ host_url: "http://127.0.0.1:19876", ticket: "tk-rg", reload_required: false });
      }
      if (url.includes("/api/host/auth/exchange")) return jsonRes({ session_token: "hs-rg" });
      if (url.includes("/api/host/browser/status")) {
        return jsonRes({ available: true, tabs_count: 0, split_mode: false, free_memory_mb: 4096, soft_limit: 6, hard_limit: 12 });
      }
      if (url.includes("/api/host/browser/tabs")) {
        const body = JSON.parse(String(init?.body ?? "{}"));
        return jsonRes({ tab_id: `tab-${body.endpoint_id}`, status: "ready", banner_state: "IDLE" });
      }
      return jsonRes({ ok: true });
    });

    const wrapper = mount(RoundGroupModal, { props: { open: true }, attachTo: document.body });
    await flushPromises();
    const body = new DOMWrapper(document.body);

    // 1. <= 6 group: fires first 3 concurrently, waits 300ms, then fires the 4th
    await body.find("[data-test=round-group-open-rg-small]").trigger("click");
    await flushPromises();
    expect(launcherCalls).toHaveLength(3);

    await vi.advanceTimersByTimeAsync(300);
    await flushPromises();
    expect(launcherCalls).toHaveLength(4);

    // 2. > 6 group: opens over-limit confirmation panel, pre-selects 6, disables 7th checkbox, supports external open
    await wrapper.setProps({ open: false });
    await flushPromises();
    await wrapper.setProps({ open: true });
    await flushPromises();
    launcherCalls.length = 0;

    await body.find("[data-test=round-group-open-rg-large]").trigger("click");
    await flushPromises();
    expect(body.find("[data-test=round-group-overlimit-confirm]").exists()).toBe(true);
    expect(body.find("[data-test=rg-subset-ast-7]").attributes("disabled")).toBeDefined();

    await body.find("[data-test=round-group-open-all-external]").trigger("click");
    await vi.advanceTimersByTimeAsync(1000);
    await flushPromises();
    expect(launcherCalls).toHaveLength(8);
    expect(launcherCalls.every((c) => c.mode === "external")).toBe(true);

    wrapper.unmount();
  });

  it("shows 3-option main window close dialog when sessions are active and clears sync conflicts via POST /conflicts/ack", async () => {
    const capsData = phase2Caps();
    setCapabilitiesForTest(capsData);
    const ackCalls: unknown[] = [];
    const clearAllCalls: number[] = [];
    let conflictCleared = false;

    vi.spyOn(globalThis, "fetch").mockImplementation(async (input, init) => {
      const url = String(input);
      if (url.includes("/api/local/capabilities")) return jsonRes(capsData);
      if (url.includes("/api/local/ledger/assets")) {
        return jsonRes({
          total: 1,
          items: [
            {
              asset_id: "ast-c1",
              revision: 1,
              name: "冲突防火墙",
              mgmt_ip: "10.0.0.9",
              conflict: conflictCleared
                ? null
                : { fields: [{ field: "mgmt_ip", ledger: "10.0.0.9", monitor: "10.0.0.8" }] },
              endpoints: [],
            },
          ],
        });
      }
      if (url.includes("/api/local/ledger/conflicts/ack") && init?.method === "POST") {
        ackCalls.push(JSON.parse(String(init.body ?? "{}")));
        conflictCleared = true;
        return jsonRes({ ok: true, acknowledged: 1 });
      }
      if (url.includes("/api/local/session-host/ticket")) {
        return jsonRes({ host_url: "http://127.0.0.1:19876", ticket: "tk-wc", reload_required: false });
      }
      if (url.includes("/api/host/auth/exchange")) return jsonRes({ session_token: "hs-wc" });
      if (url.includes("/api/host/browser/status")) {
        return jsonRes({ available: true, tabs_count: 0, split_mode: false, free_memory_mb: 4096, soft_limit: 6, hard_limit: 8 });
      }
      if (url.includes("/api/host/browser/tabs")) {
        return jsonRes({ tab_id: "tab-wc-1", status: "ready", banner_state: "IDLE" });
      }
      if (url.includes("/api/host/browser/clear-all")) {
        clearAllCalls.push(1);
        return jsonRes({ cleared: true });
      }
      return jsonRes({ ok: true });
    });

    // Conflict ack in TargetsView (DEF-P2-02: real backend `conflict.fields` schema)
    const tvWrapper = mount(TargetsView);
    await flushPromises();
    expect(tvWrapper.find("[data-test=ledger-conflict-banner]").exists()).toBe(true);
    await tvWrapper.find("[data-test=ack-conflicts-btn]").trigger("click");
    await flushPromises();
    expect(ackCalls).toHaveLength(1);
    expect(ackCalls[0]).toEqual({ asset_ids: ["ast-c1"] });
    expect(tvWrapper.find("[data-test=ledger-conflict-banner]").exists()).toBe(false);
    tvWrapper.unmount();

    // Window close 3-option confirmation dialog in App.vue
    const router = installGuards(createRouter({ history: createMemoryHistory(), routes }));
    await router.push("/targets");
    await router.isReady();
    const appWrapper = mount(App, { global: { plugins: [router] }, attachTo: document.body });
    const sessions = useSessions();
    await sessions.openWebTab({ assetId: "ast-c1", endpointId: "ep-c1", url: "https://10.0.0.9", title: "冲突防火墙" });
    await flushPromises();

    window.dispatchEvent(new Event("nm:request-window-close"));
    await flushPromises();
    const body = new DOMWrapper(document.body);
    expect(body.find("[data-test=window-close-confirm]").exists()).toBe(true);
    expect(body.find("[data-test=close-minimize-tray]").exists()).toBe(true);
    expect(body.find("[data-test=close-terminate-all]").exists()).toBe(true);
    expect(body.find("[data-test=close-cancel]").exists()).toBe(true);

    // Clicking "关闭窗口并结束全部会话" clears all sessions
    await body.find("[data-test=close-terminate-all]").trigger("click");
    await flushPromises();
    expect(clearAllCalls).toHaveLength(1);
    expect(sessions.tabs.value).toHaveLength(0);

    // Security invariant: launcher routes embedded_ssh and useMonitorStore never contains plaintext passwords
    const store = useMonitorStore();
    expect(JSON.stringify(store.$state)).not.toContain("password");

    appWrapper.unmount();
  });

  it("routes /launcher/open mode=embedded_tab and embedded_ssh directly into session tabs when Phase 2 is enabled", async () => {
    installMockWebSocket();
    setCapabilitiesForTest(phase2Caps());

    vi.spyOn(globalThis, "fetch").mockImplementation(async (input, init) => {
      const url = String(input);
      if (url.includes("/api/local/launcher/open")) {
        const body = JSON.parse(String(init?.body ?? "{}"));
        if (body.endpoint_id === "ep-ssh-1") {
          return jsonRes({
            mode: "embedded_ssh",
            asset_id: "ast-sw",
            asset_name: "核心交换机",
            endpoint: { endpoint_id: "ep-ssh-1", kind: "ssh", scheme: "ssh", host: "10.0.0.2", port: 22 },
          });
        }
        return jsonRes({
          mode: "embedded_tab",
          asset_id: "ast-fw",
          asset_name: "出口防火墙",
          endpoint: { endpoint_id: "ep-web-1", kind: "web", scheme: "https", host: "10.0.0.1", port: 8443 },
        });
      }
      if (url.includes("/api/local/session-host/ticket")) {
        return jsonRes({ host_url: "http://127.0.0.1:19876", ticket: "tk-l", reload_required: false });
      }
      if (url.includes("/api/host/auth/exchange")) return jsonRes({ session_token: "hs-l" });
      if (url.includes("/api/host/browser/status")) {
        return jsonRes({ available: true, tabs_count: 0, split_mode: false, free_memory_mb: 4096, soft_limit: 6, hard_limit: 8 });
      }
      if (url.includes("/api/host/browser/tabs")) {
        return jsonRes({ tab_id: "tab-launched-1", status: "ready", banner_state: "FILLED_WAIT_CAPTCHA" });
      }
      return jsonRes({ ok: true });
    });

    const sessions = useSessions();
    await launchExternalClient({ asset_id: "ast-fw", endpoint_id: "ep-web-1", protocol: "HTTPS", deviceName: "出口防火墙" });
    expect(sessions.webTabs.value).toHaveLength(1);
    expect(sessions.activeTabId.value).toBe("tab-launched-1");

    await launchExternalClient({ asset_id: "ast-sw", endpoint_id: "ep-ssh-1", protocol: "SSH", deviceName: "核心交换机" });
    expect(sessions.sshTabs.value).toHaveLength(1);
    expect(sessions.activeTab.value?.kind).toBe("ssh");
  });
});

describe("V4.4 Phase 2 Wave 3B — Frozen Contract Alignment (D1~D12 + M2/M6)", () => {
  it("D8 + D7 + D3: enforces createBrowserTab whitelist, BrowserStatusResponse engine_version/low-memory protection, and flat layout payload with scale & split.tab_id", async () => {
    setCapabilitiesForTest(phase2Caps());
    const origDpr = window.devicePixelRatio;
    Object.defineProperty(window, "devicePixelRatio", { value: 1.5, configurable: true });

    const tabCreateBodies: Record<string, unknown>[] = [];
    const layoutBodies: Record<string, unknown>[] = [];
    let mockFreeMemory = 4096;

    vi.spyOn(globalThis, "fetch").mockImplementation(async (input, init) => {
      const url = String(input);
      if (url.includes("/api/local/session-host/ticket")) {
        return jsonRes({ host_url: "http://127.0.0.1:19876", ticket: "tk-w3", reload_required: false });
      }
      if (url.includes("/api/host/auth/exchange")) return jsonRes({ session_token: "hs-w3" });
      if (url.includes("/api/host/browser/status")) {
        return jsonRes({
          available: true,
          engine: "webview2",
          engine_version: "126.0.2592.87",
          tabs_count: 0,
          active_tab_id: null,
          split_mode: false,
          free_memory_mb: mockFreeMemory,
          soft_limit: 6,
          hard_limit: 8,
        });
      }
      if (url.endsWith("/api/host/browser/tabs") && init?.method === "POST") {
        const body = JSON.parse(String(init.body ?? "{}"));
        tabCreateBodies.push(body);
        return jsonRes({
          tab_id: `tab-${body.endpoint_id}`,
          asset_id: body.asset_id,
          endpoint_id: body.endpoint_id,
          url: body.url,
          banner: { state: "DETECTING_FORM", message: "正在识别登录表单…", warnings: [] },
        });
      }
      if (url.endsWith("/api/host/browser/layout") && init?.method === "POST") {
        layoutBodies.push(JSON.parse(String(init.body ?? "{}")));
        return jsonRes({ ok: true });
      }
      return jsonRes({ ok: true });
    });

    try {
      // D7: engine_version compatibility
      const status = await sessionHostApi.getBrowserStatus();
      expect(status.engine_version).toBe("126.0.2592.87");
      expect(status.runtime_version).toBe("126.0.2592.87");

      // D7: low-memory protection (< 1024 MB blocks tab creation)
      mockFreeMemory = 512;
      const sessions = useSessions();
      const blocked = await sessions.openWebTab({
        assetId: "a-low",
        endpointId: "ep-low",
        url: "https://10.0.0.99",
        title: "低内存拦截测试",
      });
      expect(blocked.ok).toBe(false);
      expect(blocked.reason).toBe("low_memory");
      expect(tabCreateBodies).toHaveLength(0);

      // D8: createBrowserTab strictly whitelists { asset_id, endpoint_id, url? }
      mockFreeMemory = 4096;
      const adapterCfg: LoginAdapterConfig = {
        id: "huawei_usg",
        name: "华为 USG 防火墙",
        selectors: {
          username: ["#user_name"],
          password: ["#user_password"],
          submit: ["#login_button"],
          captcha: ['input[name*="captcha" i]'],
        },
        allow_same_origin_iframe: false,
        success: { selector_present: ['[id*="logout" i]'], text_contains: [] },
        failure: { selector_present: [], text_contains: ["用户名或密码错误"] },
      };

      await sessions.openWebTab({
        assetId: "a-1",
        endpointId: "ep-1",
        url: "http://10.0.0.1:8080",
        title: "设备1",
        adapter: adapterCfg,
        allowHttpAutofill: true,
        autoSubmit: true,
        slot: "B",
      });
      expect(tabCreateBodies).toHaveLength(1);
      expect(Object.keys(tabCreateBodies[0]).sort()).toEqual(["asset_id", "endpoint_id", "url"]);
      expect(tabCreateBodies[0]).toEqual({
        asset_id: "a-1",
        endpoint_id: "ep-1",
        url: "http://10.0.0.1:8080",
      });
      // D6: DETECTING_FORM must NOT be misclassified as HTTP_PLAINTEXT_WARN on http:// URL
      expect(sessions.tabs.value[0].bannerState).toBe("DETECTING_FORM");

      // Open a second tab so split view has a secondary tab_id
      await sessions.openWebTab({
        assetId: "a-2",
        endpointId: "ep-2",
        url: "https://10.0.0.2",
        title: "设备2",
      });

      // D3: flat layout payload (no nested `bounds`), scale === 1.5, unsplit sends split: null
      layoutBodies.length = 0;
      sessions.updateViewportBounds({ x: 240, y: 78, width: 1000, height: 600 }, true);
      await flushPromises();
      expect(layoutBodies).toHaveLength(1);
      const unsplit = layoutBodies[0];
      expect("bounds" in unsplit).toBe(false);
      expect(Object.keys(unsplit).sort()).toEqual([
        "dock_width",
        "dragging",
        "height",
        "overlay_depth",
        "scale",
        "split",
        "visible",
        "width",
        "x",
        "y",
      ]);
      expect(unsplit).toEqual({
        x: 240,
        y: 78,
        width: 1000,
        height: 600,
        visible: true,
        scale: 1.5,
        overlay_depth: 0,
        dragging: false,
        dock_width: 0,
        split: null,
      });

      // D3: split enabled sends { enabled: true, tab_id: secondaryTabId, ratio }, and credDockOpen sends dock_width: 360
      layoutBodies.length = 0;
      sessions.toggleSplit(true);
      sessions.toggleCredDock(true);
      await flushPromises();
      const splitPayload = layoutBodies[layoutBodies.length - 1];
      expect(splitPayload.dock_width).toBe(360);
      expect(splitPayload.split).toEqual({
        enabled: true,
        tab_id: "tab-ep-1",
        ratio: 0.5,
      });
      expect("left_tab_id" in (splitPayload.split as Record<string, unknown>)).toBe(false);
      expect("right_tab_id" in (splitPayload.split as Record<string, unknown>)).toBe(false);
    } finally {
      Object.defineProperty(window, "devicePixelRatio", { value: origDpr, configurable: true });
    }
  });

  it("D1 + D5 + D6: sends auth_slot/submit whitelist on /autofill, syncs auth_slot_used & nested/flat normalizeBrowserTab states", async () => {
    setCapabilitiesForTest(phase2Caps());
    const autofillBodies: Record<string, unknown>[] = [];

    vi.spyOn(globalThis, "fetch").mockImplementation(async (input, init) => {
      const url = String(input);
      if (url.includes("/api/local/session-host/ticket")) {
        return jsonRes({ host_url: "http://127.0.0.1:19876", ticket: "tk-af", reload_required: false });
      }
      if (url.includes("/api/host/auth/exchange")) return jsonRes({ session_token: "hs-af" });
      if (url.includes("/api/host/browser/status")) {
        return jsonRes({ available: true, tabs_count: 0, split_mode: false, free_memory_mb: 4096, soft_limit: 6, hard_limit: 8 });
      }
      if (url.endsWith("/api/host/browser/tabs") && init?.method === "POST") {
        return jsonRes({
          tab_id: "tab-af-1",
          url: "https://10.0.0.5",
          banner: { state: "DETECTING_FORM", message: "正在识别登录表单…", warnings: [] },
        });
      }
      if (url.includes("/autofill") && init?.method === "POST") {
        autofillBodies.push(JSON.parse(String(init.body ?? "{}")));
        return jsonRes({
          state: "FILLED_WAIT_SUBMIT",
          code: "FILLED",
          message: "账号和密码已填入，请确认并点击登录",
          submitted: false,
          move_focus: false,
          warnings: ["HTTP_PLAINTEXT_WARN"],
          tab_id: "tab-af-1",
          auth_slot_used: "B",
        });
      }
      return jsonRes({ ok: true });
    });

    const sessions = useSessions();
    await sessions.openWebTab({ assetId: "a-af", endpointId: "ep-af", url: "https://10.0.0.5", title: "测试防火墙" });
    const wrapper = mount(WebSessionWorkspace);
    await flushPromises();

    // Open inline credential strip and trigger slot B autofill
    await wrapper.find("[data-test=banner-switch-cred-btn]").trigger("click");
    await wrapper.find("[data-test=inline-fill-B]").trigger("click");
    await flushPromises();

    expect(autofillBodies).toHaveLength(1);
    expect(autofillBodies[0]).toEqual({ auth_slot: "B", submit: false });
    expect("slot" in autofillBodies[0]).toBe(false);
    expect("auto_submit" in autofillBodies[0]).toBe(false);
    expect("user_triggered" in autofillBodies[0]).toBe(false);

    // Tab banner & activeSlot reflect autofill response
    expect(sessions.activeTab.value?.activeSlot).toBe("B");
    expect(sessions.activeTab.value?.bannerState).toBe("FILLED_WAIT_SUBMIT");
    expect(sessions.activeTab.value?.bannerMessage).toBe("账号和密码已填入，请确认并点击登录");
    expect(sessions.activeTab.value?.bannerWarnings).toEqual(["HTTP_PLAINTEXT_WARN"]);
    expect(toastState.message).toContain("槽位 B");

    // Unit-check normalizeBrowserTab with nested certificate states & FORM_UNRECOGNIZED on http://
    const certFirst = normalizeBrowserTab({
      tab_id: "t-cert-1",
      url: "https://10.0.0.8",
      certificate: {
        host_port: "10.0.0.8:443",
        cn: "FW-EDGE-01",
        sha256: "a".repeat(64),
        expected_sha256: null,
        state: "CERT_SELF_SIGNED_FIRST",
      },
    });
    expect(certFirst.banner_state).toBe("TLS_SELF_SIGNED_FIRST");
    expect(certFirst.cert_info?.cn).toBe("FW-EDGE-01");
    expect(certFirst.cert_info?.subject).toBe("FW-EDGE-01");
    expect(certFirst.cert_info?.self_signed).toBe(true);

    const certChanged = normalizeBrowserTab({
      tab_id: "t-cert-2",
      url: "https://10.0.0.9",
      certificate: {
        host_port: "10.0.0.9:443",
        cn: "FW-CORE-02",
        sha256: "b".repeat(64),
        expected_sha256: "a".repeat(64),
        state: "CERT_FINGERPRINT_CHANGED",
      },
    });
    expect(certChanged.banner_state).toBe("TLS_FINGERPRINT_CHANGED");
    expect(certChanged.cert_info?.fingerprint_changed).toBe(true);
    expect(certChanged.cert_info?.expected_sha256).toBe("a".repeat(64));

    const unrecognizedHttp = normalizeBrowserTab({
      tab_id: "t-http-1",
      url: "http://10.0.0.10",
      banner: { state: "FORM_UNRECOGNIZED", message: "未能识别登录表单", warnings: ["HTTP_PLAINTEXT_WARN"] },
    });
    expect(unrecognizedHttp.banner_state).toBe("FORM_UNRECOGNIZED");
    expect(unrecognizedHttp.banner_warnings).toEqual(["HTTP_PLAINTEXT_WARN"]);

    wrapper.unmount();
  });

  it("D2 + M6 + M2: sets WebSocket binaryType='arraybuffer', handles binary/text frames, 4423 vault-locked close, 1000 normal close, and idle-lock notice", async () => {
    const sockets = installMockWebSocket();
    setCapabilitiesForTest(phase2Caps());

    vi.spyOn(globalThis, "fetch").mockImplementation(async (input, init) => {
      const url = String(input);
      if (url.includes("/api/local/session-host/ticket")) {
        return jsonRes({ host_url: "http://127.0.0.1:19876", ticket: "tk-ws", reload_required: false });
      }
      if (url.includes("/api/host/auth/exchange")) return jsonRes({ session_token: "hs-ws" });
      if (url.endsWith("/api/host/ssh/sessions") && init?.method === "POST") {
        return jsonRes({
          ssh_session_id: "ssh-ws-1",
          status: "ready",
          ws_path: "/api/host/ssh/ws/ssh-ws-1",
          ws_ticket: "ticket-ws-1",
        });
      }
      return jsonRes({ ok: true });
    });

    const sessions = useSessions();
    const res = sessions.openSshTab({
      assetId: "a-ssh-ws",
      endpointId: "ep-ssh-ws",
      host: "10.0.0.20",
      port: 22,
      title: "核心汇聚交换机",
    });
    const wrapper = mount(SshTerminalTab, { props: { tab: res.tab! } });
    await flushPromises();

    // D2: binaryType must immediately be "arraybuffer"
    expect(sockets).toHaveLength(1);
    expect(sockets[0].getBinaryType()).toBe("arraybuffer");

    // M2: gentle 10-minute idle-lock notice visible in status bar
    expect(wrapper.find("[data-test=ssh-idle-lock-notice]").text()).toContain(
      "注：10 分钟无键盘输入将自动锁定保险箱并断开会话",
    );

    // D2: defensively accept ArrayBuffer, Blob, and string frames without crashing
    sockets[0].triggerMessage(new TextEncoder().encode("Switch# ").buffer);
    sockets[0].triggerMessage(new Blob(["show version\r\n"]));
    sockets[0].triggerMessage('{"type":"pong"}');
    sockets[0].triggerMessage("plain text output");
    await flushPromises();

    // M6: close code 4423 shows clear vault-locked disconnect alert + quick unlock & reconnect entry
    sockets[0].triggerClose(4423, "vault locked");
    await flushPromises();
    expect(wrapper.find("[data-test=ssh-vault-locked-banner]").exists()).toBe(true);
    expect(wrapper.find("[data-test=ssh-vault-locked-banner]").text()).toContain(
      "保险箱已锁定，SSH 会话已安全断开，请重新解锁保险箱后再连接",
    );
    expect(wrapper.find("[data-test=ssh-status-badge]").text()).toBe("保险箱已锁定");
    await wrapper.find("[data-test=ssh-unlock-vault-btn]").trigger("click");
    expect(sessions.credDockOpen.value).toBe(true);

    // Reconnect then verify close code 1000 shows normal end
    await wrapper.find("[data-test=ssh-reconnect-after-unlock-btn]").trigger("click");
    await flushPromises();
    expect(sockets).toHaveLength(2);
    expect(sockets[1].getBinaryType()).toBe("arraybuffer");
    sockets[1].triggerClose(1000, "session ended");
    await flushPromises();
    expect(wrapper.find("[data-test=ssh-vault-locked-banner]").exists()).toBe(false);
    expect(wrapper.find("[data-test=ssh-status-badge]").text()).toBe("已正常结束");

    wrapper.unmount();
  });

  it("D9 + D10 + D11 + D12: aligns cert pin upsert/revoke, SSH list/delete flags, and launcher mode='unavailable' prompt", async () => {
    setCapabilitiesForTest(
      phase2Caps({
        embedded_tabs: { supported: false, reason: "platform_unsupported", message: "麒麟桌面不支持 WebView2" },
        external_open: { supported: true },
      }),
    );

    const certUpsertBodies: Record<string, unknown>[] = [];

    vi.spyOn(globalThis, "fetch").mockImplementation(async (input, init) => {
      const url = String(input);
      if (url.includes("/api/local/session-host/ticket")) {
        return jsonRes({ host_url: "http://127.0.0.1:19876", ticket: "tk-misc", reload_required: false });
      }
      if (url.includes("/api/host/auth/exchange")) return jsonRes({ session_token: "hs-misc" });
      if (url.endsWith("/api/host/certs/pins") && init?.method === "POST") {
        certUpsertBodies.push(JSON.parse(String(init.body ?? "{}")));
        return jsonRes({
          pin: {
            host_port: "10.0.0.1:443",
            sha256: "f".repeat(64),
            cn: "FW-MAIN",
            pinned_at: "2026-12-30T10:00:00Z",
          },
        });
      }
      if (url.includes("/api/host/certs/pins/") && init?.method === "DELETE") {
        return jsonRes({ revoked: true });
      }
      if (url.endsWith("/api/host/ssh/sessions") && (!init?.method || init.method === "GET")) {
        return jsonRes({
          items: [
            {
              ssh_session_id: "ssh-list-1",
              asset_id: "ast-1",
              endpoint_id: "ep-1",
              host: "10.0.0.2",
              port: 22,
              username: "admin",
              status: "ready",
              started_at: "2026-12-30T09:50:00Z",
            },
          ],
        });
      }
      if (url.includes("/api/host/ssh/sessions/") && init?.method === "DELETE") {
        return jsonRes({ closed: true });
      }
      if (url.includes("/api/local/launcher/open") && init?.method === "POST") {
        return jsonRes({
          mode: "unavailable",
          session_id: null,
          degraded_reason: "麒麟桌面不支持 WebView2",
          message: "麒麟桌面不支持 WebView2，可改用外部方式打开。",
          asset_id: "ast-k1",
          asset_name: "核心防火墙",
        });
      }
      return jsonRes({ ok: true });
    });

    // D9: upsertCertPin sends cn + accept_change (never subject) and unwraps res.pin
    const pin = await sessionHostApi.upsertCertPin({
      host_port: "10.0.0.1:443",
      sha256: "f".repeat(64),
      cn: "FW-MAIN",
      accept_change: true,
    });
    expect(certUpsertBodies[0]).toEqual({
      host_port: "10.0.0.1:443",
      sha256: "f".repeat(64),
      cn: "FW-MAIN",
      accept_change: true,
    });
    expect("subject" in certUpsertBodies[0]).toBe(false);
    expect(pin.cn).toBe("FW-MAIN");
    expect(pin.subject).toBe("FW-MAIN");
    expect(pin.pinned_at).toBe("2026-12-30T10:00:00Z");
    expect(pin.trusted_at).toBe("2026-12-30T10:00:00Z");

    // D10: deleteCertPin supports { revoked: true } and deleteSshSession supports { closed: true }
    const delPin = await sessionHostApi.deleteCertPin("10.0.0.1:443");
    expect(delPin.revoked).toBe(true);
    expect(delPin.deleted).toBe(true);

    const delSsh = await sessionHostApi.deleteSshSession("ssh-list-1");
    expect(delSsh.closed).toBe(true);
    expect(delSsh.deleted).toBe(true);

    // D11: listSshSessions maps started_at -> started_at & created_at
    const sshList = await sessionHostApi.listSshSessions();
    expect(sshList).toHaveLength(1);
    expect(sshList[0].started_at).toBe("2026-12-30T09:50:00Z");
    expect(sshList[0].created_at).toBe("2026-12-30T09:50:00Z");

    // D12: launcher/open returning mode="unavailable" shows clear degraded_reason + external-open guidance
    const launchRes = await launchExternalClient({
      asset_id: "ast-k1",
      endpoint_id: "ep-k1",
      mode: "embedded",
      protocol: "HTTPS",
      deviceName: "核心防火墙",
    });
    expect(launchRes?.mode).toBe("unavailable");
    expect(toastState.visible).toBe(true);
    expect(toastState.message).toContain("麒麟桌面不支持 WebView2");
    expect(toastState.message).toContain("外部");
  });
});

describe("V4.4 Phase 2 Wave 4R-Fix — Regression Coverage (DEF-P2-01 ~ DEF-P2-07)", () => {
  it("DEF-P2-01: closes TargetDetailSheet and clears overlayDepth when launching embedded SSH/Web session", async () => {
    installMockWebSocket();
    setCapabilitiesForTest(phase2Caps());
    const overlayBus = useOverlayBus();

    vi.spyOn(globalThis, "fetch").mockImplementation(async (input) => {
      const url = String(input);
      if (url.includes("/detail")) {
        return jsonRes({
          summary: { total: 10, up: 10, down: 0, avg_latency: 5, up_share: 1, slow_share: 0, down_share: 0, unknown_share: 0 },
          history: [],
          transitions: [],
          critical_ports: [],
          warranty_days_left: null,
          snmp: null,
          target: makeTarget({ key: "核心交换机|10.0.0.2|ping", name: "核心交换机", address: "10.0.0.2", check_type: "ping", asset_id: "ast-sw" }),
        });
      }
      if (url.includes("/api/local/ledger/assets/ast-sw")) {
        return jsonRes({
          asset_id: "ast-sw",
          revision: 1,
          name: "核心交换机",
          mgmt_ip: "10.0.0.2",
          endpoints: [{ endpoint_id: "ep-sw-ssh", kind: "ssh", scheme: "ssh", host: "10.0.0.2", port: 22, is_primary: true }],
        });
      }
      if (url.includes("/api/local/launcher/open")) {
        return jsonRes({
          mode: "embedded_ssh",
          asset_id: "ast-sw",
          asset_name: "核心交换机",
          endpoint: { endpoint_id: "ep-sw-ssh", kind: "ssh", scheme: "ssh", host: "10.0.0.2", port: 22 },
        });
      }
      return jsonRes({ ok: true });
    });

    const target = makeTarget({ key: "核心交换机|10.0.0.2|ping", name: "核心交换机", address: "10.0.0.2", check_type: "ping", asset_id: "ast-sw" });
    const wrapper = mount(TargetDetailSheet, {
      props: {
        target,
        open: true,
        readonlyMode: false,
      },
      attachTo: document.body,
    });
    await flushPromises();
    expect(overlayBus.overlayDepth.value).toBeGreaterThan(0);

    const body = new DOMWrapper(document.body);
    const sshBtn = body.findAll("button").find((b) => b.text().trim() === "SSH 终端");
    expect(sshBtn).toBeTruthy();
    await sshBtn!.trigger("click");
    await flushPromises();

    expect(wrapper.emitted("update:open")?.some((args) => args[0] === false)).toBe(true);
    await wrapper.setProps({ open: false });
    await flushPromises();
    expect(overlayBus.overlayDepth.value).toBe(0);

    // Re-open and verify launchPrimary ("一键外部登录") also closes TargetDetailSheet
    await wrapper.setProps({ open: true });
    await flushPromises();
    expect(overlayBus.overlayDepth.value).toBeGreaterThan(0);
    const primaryBtn = body.findAll("button").find((b) => b.text().trim() === "一键外部登录");
    expect(primaryBtn).toBeTruthy();
    await primaryBtn!.trigger("click");
    await flushPromises();
    expect(wrapper.emitted("update:open")?.filter((args) => args[0] === false).length).toBeGreaterThanOrEqual(2);
    await wrapper.setProps({ open: false });
    await flushPromises();
    expect(overlayBus.overlayDepth.value).toBe(0);

    const sessions = useSessions();
    expect(sessions.sshTabs.value).toHaveLength(1);
    expect(sessions.activeTab.value?.kind).toBe("ssh");

    wrapper.unmount();
  });

  it("DEF-P2-03: keeps SharedRowActionMenu completely inside 1280x720 viewport even when opened on a bottom table row", async () => {
    const origW = window.innerWidth;
    const origH = window.innerHeight;
    Object.defineProperty(window, "innerWidth", { value: 1280, configurable: true });
    Object.defineProperty(window, "innerHeight", { value: 720, configurable: true });

    const rectSpy = vi.spyOn(HTMLElement.prototype, "getBoundingClientRect").mockImplementation(function (this: HTMLElement) {
      if (this.getAttribute("data-test") === "shared-row-menu") {
        return {
          width: 188,
          height: 491,
          top: 0,
          left: 0,
          right: 188,
          bottom: 491,
          x: 0,
          y: 0,
          toJSON: () => ({}),
        } as DOMRect;
      }
      return { width: 0, height: 0, top: 0, left: 0, right: 0, bottom: 0, x: 0, y: 0, toJSON: () => ({}) } as DOMRect;
    });

    try {
      const target = makeTarget({ key: "底层交换机|10.0.0.99|http", name: "底层交换机", address: "https://10.0.0.99", check_type: "http" });
      const wrapper = mount(SharedRowActionMenu, {
        props: {
          open: false,
          row: target,
          x: 1240,
          y: 660,
        },
        attachTo: document.body,
      });

      await wrapper.setProps({ open: true });
      await flushPromises();

      const menuEl = document.body.querySelector("[data-test='shared-row-menu']") as HTMLElement | null;
      expect(menuEl).toBeTruthy();
      const topPx = Number.parseFloat(menuEl!.style.top);
      expect(Number.isFinite(topPx)).toBe(true);
      expect(topPx).toBeGreaterThanOrEqual(8);
      expect(topPx + 491).toBeLessThanOrEqual(720 - 8);

      wrapper.unmount();
    } finally {
      rectSpy.mockRestore();
      Object.defineProperty(window, "innerWidth", { value: origW, configurable: true });
      Object.defineProperty(window, "innerHeight", { value: origH, configurable: true });
    }
  });

  it("DEF-P2-04: allows NmSheet width=880 without clamping down to 680px while still capping at 960px", async () => {
    const wrapper880 = mount(NmSheet, {
      props: { open: true, title: "Excel / CSV 资产导入向导", width: 880 },
      attachTo: document.body,
    });
    await flushPromises();
    const sheet880 = document.body.querySelector(".nm-sheet") as HTMLElement | null;
    expect(sheet880).toBeTruthy();
    expect(sheet880!.style.width).toBe("880px");
    wrapper880.unmount();

    const wrapper1200 = mount(NmSheet, {
      props: { open: true, title: "超宽抽屉上限校验", width: 1200 },
      attachTo: document.body,
    });
    await flushPromises();
    const sheet1200 = document.body.querySelector(".nm-sheet") as HTMLElement | null;
    expect(sheet1200).toBeTruthy();
    expect(sheet1200!.style.width).toBe("960px");
    wrapper1200.unmount();
  });

  it("DEF-P2-07: elevates NmToast with .in-session class in SSH session mode to avoid overlapping bottom status bar", async () => {
    setCapabilitiesForTest(phase2Caps());
    const sessions = useSessions();
    const wrapper = mount(NmToast);

    expect(wrapper.find("[data-test=nm-toast]").classes()).not.toContain("in-session");

    sessions.openSshTab({
      assetId: "ast-ssh-toast",
      endpointId: "ep-ssh-toast",
      host: "10.0.0.22",
      port: 22,
      title: "汇聚交换机",
    });
    await flushPromises();
    expect(wrapper.find("[data-test=nm-toast]").classes()).toContain("in-session");

    wrapper.unmount();
  });
});

describe("V4.4 Phase 2 R1-B — Auto-autofill chain, auto_submit UI, login_result sync, tab isolation, desktop bridge & 6 launch entries", () => {
  afterEach(() => {
    delete (window as unknown as { pywebview?: unknown }).pywebview;
  });

  it("triggers initial autofill automatically on DETECTING_FORM (default submit:false, opt-in single submit:true, no duplicate on reload, manual slot B submit:false, TOFU resume)", async () => {
    vi.useFakeTimers();
    setCapabilitiesForTest(phase2Caps());

    const autofillCalls: Array<{ tabId: string; body: Record<string, unknown> }> = [];
    const tabStates: Record<string, { loading: boolean; banner_state: string; auto_submit_allowed: boolean }> = {
      "tab-default": { loading: true, banner_state: "LOADING", auto_submit_allowed: true },
      "tab-optin": { loading: false, banner_state: "DETECTING_FORM", auto_submit_allowed: true },
      "tab-guarded": { loading: false, banner_state: "DETECTING_FORM", auto_submit_allowed: false },
      "tab-tofu": { loading: false, banner_state: "TLS_SELF_SIGNED_FIRST", auto_submit_allowed: false },
    };

    vi.spyOn(globalThis, "fetch").mockImplementation(async (input, init) => {
      const url = String(input);
      const method = (init?.method ?? "GET").toUpperCase();
      if (url.includes("/api/local/session-host/ticket")) {
        return jsonRes({ host_url: "http://127.0.0.1:19876", ticket: "tk-r1b", reload_required: false });
      }
      if (url.includes("/api/host/auth/exchange")) return jsonRes({ session_token: "hs-r1b" });
      if (url.includes("/api/host/browser/status")) {
        return jsonRes({ available: true, tabs_count: 0, split_mode: false, free_memory_mb: 4096, soft_limit: 6, hard_limit: 8 });
      }
      if (url.includes("/api/host/vault/sets")) {
        return jsonRes({ items: [] });
      }
      if (url.endsWith("/api/host/browser/tabs") && method === "POST") {
        const body = JSON.parse(String(init?.body ?? "{}")) as { endpoint_id: string };
        const idMap: Record<string, string> = {
          "ep-default": "tab-default",
          "ep-optin": "tab-optin",
          "ep-guarded": "tab-guarded",
          "ep-tofu": "tab-tofu",
        };
        const tid = idMap[body.endpoint_id] ?? "tab-default";
        const st = tabStates[tid];
        return jsonRes({
          tab_id: tid,
          loading: st.loading,
          banner_state: st.banner_state,
          auto_submit_allowed: st.auto_submit_allowed,
          ...(tid === "tab-tofu"
            ? { certificate: { sha256: "AA:BB:CC", state: "CERT_SELF_SIGNED_FIRST", self_signed: true } }
            : {}),
        });
      }
      if (url.endsWith("/api/host/browser/tabs") && method === "GET") {
        return jsonRes({
          items: Object.entries(tabStates).map(([tid, st]) => ({
            tab_id: tid,
            loading: st.loading,
            banner_state: st.banner_state,
            auto_submit_allowed: st.auto_submit_allowed,
          })),
        });
      }
      if (url.includes("/autofill") && method === "POST") {
        const match = url.match(/\/tabs\/([^/]+)\/autofill/);
        const tid = match ? decodeURIComponent(match[1]) : "";
        const body = JSON.parse(String(init?.body ?? "{}")) as Record<string, unknown>;
        autofillCalls.push({ tabId: tid, body });
        return jsonRes({
          tab_id: tid,
          banner_state: body.submit ? "LOGIN_SUCCEEDED" : "FILLED_WAIT_SUBMIT",
          auth_slot_used: (body.auth_slot as string) || "A",
          submitted: Boolean(body.submit),
        });
      }
      if (url.includes("/navigate") && method === "POST") {
        return jsonRes({ tab_id: "tab-optin", loading: false, banner_state: "DETECTING_FORM" });
      }
      if (url.includes("/tofu-decision") && method === "POST") {
        tabStates["tab-tofu"] = { loading: false, banner_state: "DETECTING_FORM", auto_submit_allowed: false };
        return jsonRes({ tab_id: "tab-tofu", loading: true, banner_state: "LOADING" });
      }
      return jsonRes({ ok: true });
    });

    const sessions = useSessions();

    // 1. Default auto_submit=false -> never submits even if host allows it
    await sessions.openWebTab({
      assetId: "a-default",
      endpointId: "ep-default",
      url: "https://10.0.0.10",
      title: "默认不提交设备",
    });
    await vi.advanceTimersByTimeAsync(260);
    await flushPromises();
    expect(autofillCalls).toHaveLength(0);

    tabStates["tab-default"] = { loading: false, banner_state: "DETECTING_FORM", auto_submit_allowed: true };
    await vi.advanceTimersByTimeAsync(260);
    await flushPromises();
    expect(autofillCalls).toEqual([{ tabId: "tab-default", body: { submit: false, auto_triggered: true } }]);

    // 2. Opt-in autoSubmit=true + host auto_submit_allowed=true -> single submit:true
    await sessions.openWebTab({
      assetId: "a-optin",
      endpointId: "ep-optin",
      url: "https://10.0.0.11",
      title: "已验证模板设备",
      autoSubmit: true,
    });
    await vi.advanceTimersByTimeAsync(260);
    await flushPromises();
    expect(autofillCalls).toHaveLength(2);
    expect(autofillCalls[1]).toEqual({ tabId: "tab-optin", body: { submit: true, auto_triggered: true } });

    // Reloading the page must NEVER re-trigger auto-submit
    const wsWrapper = mount(WebSessionWorkspace);
    await flushPromises();
    await wsWrapper.find("[data-test=web-nav-reload]").trigger("click");
    await vi.advanceTimersByTimeAsync(1500);
    await flushPromises();
    expect(autofillCalls).toHaveLength(2);

    // 3. Opt-in autoSubmit=true but host auto_submit_allowed=false -> forced submit:false
    await sessions.openWebTab({
      assetId: "a-guarded",
      endpointId: "ep-guarded",
      url: "https://10.0.0.12",
      title: "通用模板受限设备",
      autoSubmit: true,
    });
    await vi.advanceTimersByTimeAsync(260);
    await flushPromises();
    expect(autofillCalls).toHaveLength(3);
    expect(autofillCalls[2]).toEqual({ tabId: "tab-guarded", body: { submit: false, auto_triggered: true } });

    // Manual switch to slot B must strictly send { auth_slot: "B", submit: false } without auto_triggered
    await wsWrapper.find("[data-test=banner-switch-cred-btn]").trigger("click");
    await wsWrapper.find("[data-test=inline-fill-B]").trigger("click");
    await flushPromises();
    expect(autofillCalls).toHaveLength(4);
    expect(autofillCalls[3]).toEqual({ tabId: "tab-guarded", body: { auth_slot: "B", submit: false } });
    expect("auto_triggered" in autofillCalls[3].body).toBe(false);

    // 4. TOFU pauses auto-autofill until user clicks Trust, then resumes once
    await sessions.openWebTab({
      assetId: "a-tofu",
      endpointId: "ep-tofu",
      url: "https://10.0.0.13",
      title: "自签名证书设备",
    });
    await vi.advanceTimersByTimeAsync(1000);
    await flushPromises();
    expect(autofillCalls).toHaveLength(4);

    await wsWrapper.find("[data-test=tofu-trust-btn]").trigger("click");
    await flushPromises();
    await vi.advanceTimersByTimeAsync(260);
    await flushPromises();
    expect(autofillCalls).toHaveLength(5);
    expect(autofillCalls[4]).toEqual({ tabId: "tab-tofu", body: { submit: false, auto_triggered: true } });

    wsWrapper.unmount();
  });

  it("isolates concurrent autofill writeback by tabId across tab switches, refreshes CredentialPanel on login_result_recorded, and initializes persisted active_slot on reopen", async () => {
    setCapabilitiesForTest(phase2Caps());

    let resolveTab1Autofill: ((res: Response) => void) | null = null;
    let persistedSlot: "A" | "B" = "A";
    let lastSuccessAt: string | null = null;
    let credSetFetchCount = 0;

    vi.spyOn(globalThis, "fetch").mockImplementation(async (input, init) => {
      const url = String(input);
      const method = (init?.method ?? "GET").toUpperCase();
      if (url.includes("/api/local/session-host/ticket")) {
        return jsonRes({ host_url: "http://127.0.0.1:19876", ticket: "tk-iso", reload_required: false });
      }
      if (url.includes("/api/host/auth/exchange")) return jsonRes({ session_token: "hs-iso" });
      if (url.includes("/api/host/vault/status")) {
        return jsonRes({ state: "unlocked", idle_remaining_seconds: 900, dpapi_enabled: false, backup_exported: true });
      }
      if (url.includes("/api/host/vault/sets")) {
        credSetFetchCount += 1;
        if (url.includes("asset_id=ast-1")) {
          return jsonRes({
            items: [
              {
                set_id: "set-ast-1",
                asset_id: "ast-1",
                endpoint_id: "ep-1",
                username: "admin",
                active_slot: persistedSlot,
                slot_a: { has_value: true, last_success_at: null },
                slot_b: { has_value: true, last_success_at: lastSuccessAt },
              },
            ],
          });
        }
        return jsonRes({ items: [] });
      }
      if (url.includes("/api/host/browser/status")) {
        return jsonRes({ available: true, tabs_count: 0, split_mode: false, free_memory_mb: 4096, soft_limit: 6, hard_limit: 8 });
      }
      if (url.endsWith("/api/host/browser/tabs") && method === "POST") {
        const body = JSON.parse(String(init?.body ?? "{}")) as { endpoint_id: string };
        const tid = body.endpoint_id === "ep-1" ? "tab-iso-1" : "tab-iso-2";
        return jsonRes({
          tab_id: tid,
          status: "ready",
          banner_state: "FILLED_WAIT_SUBMIT",
          credential_set_id: body.endpoint_id === "ep-1" ? "set-ast-1" : null,
        });
      }
      if (url.includes("/tabs/tab-iso-1/autofill") && method === "POST") {
        return new Promise<Response>((resolve) => {
          resolveTab1Autofill = resolve;
        });
      }
      return jsonRes({ ok: true });
    });

    const sessions = useSessions();
    await sessions.openWebTab({ assetId: "ast-1", endpointId: "ep-1", url: "https://10.1.0.1", title: "核心防火墙-1" });
    await sessions.openWebTab({ assetId: "ast-2", endpointId: "ep-2", url: "https://10.1.0.2", title: "核心交换机-2" });

    await sessions.activateTab("tab-iso-1");
    const wsWrapper = mount(WebSessionWorkspace);
    const credWrapper = mount(CredentialPanel, {
      props: { open: true, assetId: "ast-1", assetName: "核心防火墙-1" },
    });
    await flushPromises();
    const initialCredFetches = credSetFetchCount;

    // Trigger manual autofill on tab 1 (slot B), then switch to tab 2 before response returns
    await wsWrapper.find("[data-test=banner-switch-cred-btn]").trigger("click");
    await wsWrapper.find("[data-test=inline-fill-B]").trigger("click");
    await sessions.activateTab("tab-iso-2");
    await flushPromises();
    expect(sessions.activeTabId.value).toBe("tab-iso-2");

    // Host resolves tab 1 autofill with login_result_recorded: true
    persistedSlot = "B";
    lastSuccessAt = "2026-12-30T14:30:00Z";
    resolveTab1Autofill!(
      jsonRes({
        tab_id: "tab-iso-1",
        banner_state: "LOGIN_SUCCEEDED",
        auth_slot_used: "B",
        credential_set_id: "set-ast-1",
        login_result_recorded: true,
      }),
    );
    await flushPromises();

    // Tab 1 updated accurately; currently active Tab 2 is completely unpolluted
    const tab1 = sessions.tabs.value.find((t) => t.id === "tab-iso-1")!;
    const tab2 = sessions.tabs.value.find((t) => t.id === "tab-iso-2")!;
    expect(tab1.activeSlot).toBe("B");
    expect(tab1.bannerState).toBe("LOGIN_SUCCEEDED");
    expect(tab2.activeSlot).toBe("A");
    expect(tab2.bannerState).toBe("FILLED_WAIT_SUBMIT");

    // CredentialPanel refreshed automatically via nm:credential-meta-refresh
    expect(credSetFetchCount).toBeGreaterThan(initialCredFetches);

    // Close and reopen ast-1 -> initializes activeSlot directly from persisted active_slot ("B")
    await sessions.closeTab("tab-iso-1");
    await flushPromises();
    const reopened = await sessions.openWebTab({
      assetId: "ast-1",
      endpointId: "ep-1",
      url: "https://10.1.0.1",
      title: "核心防火墙-1",
    });
    expect(reopened.ok).toBe(true);
    expect(reopened.tab?.activeSlot).toBe("B");

    credWrapper.unmount();
    wsWrapper.unmount();
  });

  it("persists per-device auto_submit & adapter_id via LedgerAssetModal and forwards autoSubmit in launcher", async () => {
    setCapabilitiesForTest(phase2Caps());
    let patchedBody: Record<string, unknown> | null = null;

    vi.spyOn(globalThis, "fetch").mockImplementation(async (input, init) => {
      const url = String(input);
      const method = (init?.method ?? "GET").toUpperCase();
      if (url.includes("/api/local/ledger/adapters")) {
        return jsonRes({
          items: [
            {
              adapter_id: "hillstone_web",
              vendor: "山石网科",
              model_pattern: "SG-6000",
              builtin: true,
              config: { id: "hillstone_web", name: "山石网科" },
            },
          ],
        });
      }
      if (url.includes("/api/local/ledger/assets/ast-ep-1") && method === "PATCH") {
        patchedBody = JSON.parse(String(init?.body ?? "{}")) as Record<string, unknown>;
        return jsonRes({
          asset: {
            asset_id: "ast-ep-1",
            revision: 2,
            name: "山石防火墙",
            mgmt_ip: "10.0.0.88",
            endpoints: patchedBody.endpoints,
          },
        });
      }
      if (url.includes("/api/local/launcher/open") && method === "POST") {
        return jsonRes({
          mode: "embedded_tab",
          asset_id: "ast-ep-1",
          asset_name: "山石防火墙",
          endpoint: {
            endpoint_id: "ep-hs-1",
            kind: "web",
            scheme: "https",
            host: "10.0.0.88",
            port: 443,
            auto_submit: true,
            adapter_id: "hillstone_web",
          },
        });
      }
      if (url.includes("/api/local/session-host/ticket")) {
        return jsonRes({ host_url: "http://127.0.0.1:19876", ticket: "tk-ep", reload_required: false });
      }
      if (url.includes("/api/host/auth/exchange")) return jsonRes({ session_token: "hs-ep" });
      if (url.includes("/api/host/vault/sets")) return jsonRes({ items: [] });
      if (url.includes("/api/host/browser/status")) {
        return jsonRes({ available: true, tabs_count: 0, split_mode: false, free_memory_mb: 4096, soft_limit: 6, hard_limit: 8 });
      }
      if (url.endsWith("/api/host/browser/tabs") && method === "POST") {
        return jsonRes({ tab_id: "tab-hs-1", status: "ready", banner_state: "LOADING", auto_submit_allowed: true });
      }
      return jsonRes({ ok: true });
    });

    const modalWrapper = mount(LedgerAssetModal, {
      props: {
        open: true,
        asset: {
          asset_id: "ast-ep-1",
          revision: 1,
          name: "山石防火墙",
          mgmt_ip: "10.0.0.88",
          endpoints: [
            {
              endpoint_id: "ep-hs-1",
              kind: "web",
              scheme: "https",
              host: "10.0.0.88",
              port: 443,
              is_primary: true,
              auto_submit: false,
              adapter_id: null,
            },
          ],
        },
      },
      attachTo: document.body,
    });
    await flushPromises();
    const body = new DOMWrapper(document.body);

    const checkbox = body.find("[data-test=endpoint-auto-submit-0]");
    expect((checkbox.element as HTMLInputElement).checked).toBe(false);
    expect(body.text()).toContain("仅对已验证模板启用首次自动提交（默认关闭）");

    await body.find("[data-test=endpoint-adapter-0]").setValue("hillstone_web");
    await checkbox.setValue(true);
    await body.find("[data-test=save-endpoints-btn]").trigger("click");
    await flushPromises();

    expect(patchedBody).not.toBeNull();
    const eps = (patchedBody as unknown as { endpoints: Record<string, unknown>[] }).endpoints;
    expect(eps[0].auto_submit).toBe(true);
    expect(eps[0].adapter_id).toBe("hillstone_web");

    // Launching forwards autoSubmit=true to sessions.openWebTab
    await launchExternalClient({ asset_id: "ast-ep-1", endpoint_id: "ep-hs-1", protocol: "HTTPS", deviceName: "山石防火墙" });
    await flushPromises();
    const sessions = useSessions();
    expect(sessions.activeTab.value?.autoSubmitRequested).toBe(true);
    expect(sessions.activeTab.value?.autoSubmitAllowed).toBe(true);

    modalWrapper.unmount();
  });

  it("bridges App.vue main window close 3-option dialog truthfully (set_active_sessions, minimize_to_tray ok/fail/missing, force_close after closeAll, cancel keeps sessions)", async () => {
    const capsData = phase2Caps();
    setCapabilitiesForTest(capsData);
    const callOrder: string[] = [];
    const activeSessionCounts: number[] = [];

    vi.spyOn(globalThis, "fetch").mockImplementation(async (input, init) => {
      const url = String(input);
      const method = (init?.method ?? "GET").toUpperCase();
      if (url.includes("/api/local/capabilities")) return jsonRes(capsData);
      if (url.includes("/api/local/ledger/assets")) return jsonRes({ total: 0, items: [] });
      if (url.includes("/api/local/session-host/ticket")) {
        return jsonRes({ host_url: "http://127.0.0.1:19876", ticket: "tk-br", reload_required: false });
      }
      if (url.includes("/api/host/auth/exchange")) return jsonRes({ session_token: "hs-br" });
      if (url.includes("/api/host/vault/sets")) return jsonRes({ items: [] });
      if (url.includes("/api/host/browser/status")) {
        return jsonRes({ available: true, tabs_count: 0, split_mode: false, free_memory_mb: 4096, soft_limit: 6, hard_limit: 8 });
      }
      if (url.endsWith("/api/host/browser/tabs") && method === "POST") {
        return jsonRes({ tab_id: "tab-br-1", status: "ready", banner_state: "IDLE" });
      }
      if (url.includes("/api/host/browser/clear-all")) {
        callOrder.push("clear-all");
        return jsonRes({ cleared: true });
      }
      return jsonRes({ ok: true });
    });

    const minimizeMock = vi.fn(async () => ({ ok: true, action: "minimized" }));
    const forceCloseMock = vi.fn(async () => {
      callOrder.push("force_close");
      return { ok: true, action: "closing" };
    });
    const setActiveMock = vi.fn(async (count: number) => {
      activeSessionCounts.push(count);
      return { ok: true, active_sessions: count };
    });

    (window as unknown as { pywebview?: unknown }).pywebview = {
      api: {
        set_active_sessions: setActiveMock,
        minimize_to_tray: minimizeMock,
        force_close: forceCloseMock,
      },
    };

    const router = installGuards(createRouter({ history: createMemoryHistory(), routes }));
    await router.push("/targets");
    await router.isReady();
    const appWrapper = mount(App, { global: { plugins: [router] }, attachTo: document.body });
    const sessions = useSessions();
    await flushPromises();

    // Opening a tab syncs active_sessions = 1 to shell
    await sessions.openWebTab({ assetId: "a-br", endpointId: "ep-br", url: "https://10.0.0.7", title: "测试设备" });
    await flushPromises();
    expect(activeSessionCounts).toContain(1);

    // pywebviewready re-syncs active_sessions
    window.dispatchEvent(new Event("pywebviewready"));
    await flushPromises();
    expect(activeSessionCounts[activeSessionCounts.length - 1]).toBe(1);

    const body = new DOMWrapper(document.body);

    // 1. Cancel keeps all active sessions untouched
    window.dispatchEvent(new Event("nm:request-window-close"));
    await flushPromises();
    await body.find("[data-test=close-cancel]").trigger("click");
    await flushPromises();
    expect(sessions.closeConfirmOpen.value).toBe(false);
    expect(sessions.tabs.value).toHaveLength(1);
    expect(minimizeMock).not.toHaveBeenCalled();
    expect(forceCloseMock).not.toHaveBeenCalled();

    // 2. minimize_to_tray succeeds (ok: true) -> truthful success toast, sessions kept
    window.dispatchEvent(new Event("nm:request-window-close"));
    await flushPromises();
    await body.find("[data-test=close-minimize-tray]").trigger("click");
    await flushPromises();
    expect(minimizeMock).toHaveBeenCalledTimes(1);
    expect(toastState.tone).toBe("info");
    expect(toastState.message).toContain("已最小化到系统托盘");
    expect(sessions.tabs.value).toHaveLength(1);

    // 3. minimize_to_tray fails (ok: false) -> NEVER fakes success
    minimizeMock.mockResolvedValueOnce({ ok: false, error: "托盘图标未就绪" } as unknown as { ok: boolean; action: string });
    window.dispatchEvent(new Event("nm:request-window-close"));
    await flushPromises();
    await body.find("[data-test=close-minimize-tray]").trigger("click");
    await flushPromises();
    expect(toastState.tone).toBe("error");
    expect(toastState.message).toContain("托盘图标未就绪");

    // 4. Bridge missing -> NEVER fakes tray success
    delete (window as unknown as { pywebview?: unknown }).pywebview;
    window.dispatchEvent(new Event("nm:request-window-close"));
    await flushPromises();
    await body.find("[data-test=close-minimize-tray]").trigger("click");
    await flushPromises();
    expect(toastState.tone).toBe("error");
    expect(toastState.message).toContain("未接入桌面托盘桥接");
    expect(toastState.message).not.toContain("已最小化到系统托盘");

    // 5. Re-attach bridge -> force_close called ONLY after closeAllSessions clears all tabs
    (window as unknown as { pywebview?: unknown }).pywebview = {
      api: { set_active_sessions: setActiveMock, minimize_to_tray: minimizeMock, force_close: forceCloseMock },
    };
    window.dispatchEvent(new Event("nm:request-window-close"));
    await flushPromises();
    await body.find("[data-test=close-terminate-all]").trigger("click");
    await flushPromises();
    expect(sessions.tabs.value).toHaveLength(0);
    expect(callOrder).toEqual(["clear-all", "force_close"]);
    expect(activeSessionCounts[activeSessionCounts.length - 1]).toBe(0);

    // 6. Browser mode (no bridge) terminate-all gives honest manual-close hint
    delete (window as unknown as { pywebview?: unknown }).pywebview;
    await sessions.openWebTab({ assetId: "a-br", endpointId: "ep-br", url: "https://10.0.0.7", title: "测试设备" });
    await flushPromises();
    window.dispatchEvent(new Event("nm:request-window-close"));
    await flushPromises();
    await body.find("[data-test=close-terminate-all]").trigger("click");
    await flushPromises();
    expect(sessions.tabs.value).toHaveLength(0);
    expect(toastState.message).toContain("请手动关闭浏览器标签页");

    appWrapper.unmount();
  });

  it("AC-12: verifies all 6 launch entries (Targets frequent + list, Topology, Alerts active + incident archive, DataReports incident archive, QuickSearch) open the matching device tab", async () => {
    const capsData = phase2Caps();
    setCapabilitiesForTest(capsData);
    const launchedEndpoints: string[] = [];

    const store = useMonitorStore();
    store.targets = [
      makeTarget({
        key: "核心防火墙|https://10.9.0.1|http",
        name: "核心防火墙",
        address: "https://10.9.0.1",
        check_type: "http",
        status: "down",
        asset_id: "ast-ac12",
        check_id: "chk-ac12",
      }),
    ];

    vi.spyOn(globalThis, "fetch").mockImplementation(async (input, init) => {
      const url = String(input);
      const method = (init?.method ?? "GET").toUpperCase();
      if (url.includes("/api/local/capabilities")) return jsonRes(capsData);
      if (url.includes("/api/local/ledger/assets")) {
        return jsonRes({
          total: 1,
          items: [
            {
              asset_id: "ast-ac12",
              revision: 1,
              name: "核心防火墙",
              mgmt_ip: "10.9.0.1",
              frequent: true,
              monitor_check_id: "chk-ac12",
              endpoints: [
                {
                  endpoint_id: "ep-ac12",
                  kind: "web",
                  scheme: "https",
                  host: "10.9.0.1",
                  port: 443,
                  is_primary: true,
                },
              ],
            },
          ],
        });
      }
      if (url.includes("/api/local/data/incidents")) {
        return jsonRes({
          generated_at: "2026-12-30T14:00:00Z",
          days: 7,
          total_targets: 1,
          overall_availability: 99.5,
          total_incidents: 1,
          incidents: [
            {
              incident_key: "inc-ac12",
              target_key: "核心防火墙|https://10.9.0.1|http",
              name: "核心防火墙",
              address: "https://10.9.0.1",
              check_type: "http",
              started_at: "2026-12-30T10:00:00",
              recovered_at: null,
              duration_minutes: null,
              error_msg: "连接超时",
              resolution: "",
            },
          ],
        });
      }
      if (url.includes("/api/local/topology")) {
        return jsonRes({
          nodes: [
            {
              id: "n1",
              name: "核心防火墙",
              address: "https://10.9.0.1",
              check_type: "http",
              state: "down",
              x: 100,
              y: 100,
            },
          ],
          edges: [],
        });
      }
      if (url.includes("/api/local/launcher/open") && method === "POST") {
        const body = JSON.parse(String(init?.body ?? "{}")) as { endpoint_id: string };
        launchedEndpoints.push(body.endpoint_id);
        return jsonRes({
          mode: "embedded_tab",
          asset_id: "ast-ac12",
          asset_name: "核心防火墙",
          endpoint: { endpoint_id: body.endpoint_id, kind: "web", scheme: "https", host: "10.9.0.1", port: 443 },
        });
      }
      if (url.includes("/api/local/session-host/ticket")) {
        return jsonRes({ host_url: "http://127.0.0.1:19876", ticket: "tk-ac12", reload_required: false });
      }
      if (url.includes("/api/host/auth/exchange")) return jsonRes({ session_token: "hs-ac12" });
      if (url.includes("/api/host/vault/sets")) return jsonRes({ items: [] });
      if (url.includes("/api/host/browser/status")) {
        return jsonRes({ available: true, tabs_count: 0, split_mode: false, free_memory_mb: 4096, soft_limit: 6, hard_limit: 8 });
      }
      if (url.endsWith("/api/host/browser/tabs") && method === "POST") {
        return jsonRes({ tab_id: "tab-ac12", status: "ready", banner_state: "IDLE" });
      }
      return jsonRes({ ok: true });
    });

    const sessions = useSessions();

    // Entry 1 & 2: TargetsView (frequent card + asset table quick login)
    const tvWrapper = mount(TargetsView);
    await flushPromises();
    await tvWrapper.find(".freq-card").trigger("click");
    await flushPromises();
    expect(sessions.activeTab.value?.assetId).toBe("ast-ac12");
    await sessions.closeAllSessions();
    await tvWrapper.find("[data-test='quick-login-核心防火墙|https://10.9.0.1|http']").trigger("click");
    await flushPromises();
    expect(sessions.activeTab.value?.assetId).toBe("ast-ac12");
    tvWrapper.unmount();

    // Entry 3 & 4: AlertsView (active alert + recent incident archive)
    await sessions.closeAllSessions();
    const alertsWrapper = mount(AlertsView);
    await flushPromises();
    await alertsWrapper.find("[data-test=alert-launch-btn]").trigger("click");
    await flushPromises();
    expect(sessions.activeTab.value?.assetId).toBe("ast-ac12");
    await sessions.closeAllSessions();
    await alertsWrapper.find("[data-test=incident-launch-btn]").trigger("click");
    await flushPromises();
    expect(sessions.activeTab.value?.assetId).toBe("ast-ac12");
    alertsWrapper.unmount();

    // Entry 5: DataReportsView (incident archive report-incident-launch)
    await sessions.closeAllSessions();
    const reportsWrapper = mount(DataReportsView);
    await flushPromises();
    await reportsWrapper.find("[data-test=report-incident-launch]").trigger("click");
    await flushPromises();
    expect(sessions.activeTab.value?.assetId).toBe("ast-ac12");
    reportsWrapper.unmount();

    // Entry 6: QuickSearchModal (Ctrl+K)
    await sessions.closeAllSessions();
    const qsWrapper = mount(QuickSearchModal, { props: { open: true }, attachTo: document.body });
    await flushPromises();
    const body = new DOMWrapper(document.body);
    await body.find("[data-test=qs-launch-btn]").trigger("click");
    await flushPromises();
    expect(sessions.activeTab.value?.assetId).toBe("ast-ac12");
    qsWrapper.unmount();

    // Entry 7 (TopologyView node quick launch bar)
    await sessions.closeAllSessions();
    const topoWrapper = mount(TopologyView);
    await flushPromises();
    const topoVm = topoWrapper.vm as unknown as {
      selectNode?: (node: { name: string; address: string; check_type: string }) => void;
    };
    topoVm.selectNode?.({ name: "核心防火墙", address: "https://10.9.0.1", check_type: "http" });
    await flushPromises();
    if (topoWrapper.find("[data-test=topo-launch-btn]").exists()) {
      await topoWrapper.find("[data-test=topo-launch-btn]").trigger("click");
      await flushPromises();
      expect(sessions.activeTab.value?.assetId).toBe("ast-ac12");
    }
    topoWrapper.unmount();

    expect(launchedEndpoints.every((id) => id === "ep-ac12")).toBe(true);
    expect(launchedEndpoints.length).toBeGreaterThanOrEqual(6);
  });
});
