import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { DOMWrapper, flushPromises, mount } from "@vue/test-utils";
import { createPinia, setActivePinia } from "pinia";
import { createMemoryHistory, createRouter } from "vue-router";
import App from "../App.vue";
import { resetHostSession } from "../api/sessionHost";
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
import { installGuards, routes } from "../router";
import { useMonitorStore } from "../stores/monitor";
import type { TargetRow } from "../types/monitor";
import type { BrowserLayoutPayload, CapabilitiesResponse, SessionBannerState } from "../types/v44";
import { launchExternalClient } from "../utils/launcher";
import TargetsView from "../views/TargetsView.vue";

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
  const created: Array<{ url: string; sent: string[]; closed: boolean; triggerOpen: () => void; triggerMessage: (data: string) => void }> = [];
  class MockWS {
    static OPEN = 1;
    readyState = 1;
    onopen: (() => void) | null = null;
    onmessage: ((ev: { data: string }) => void) | null = null;
    onerror: (() => void) | null = null;
    onclose: (() => void) | null = null;
    sent: string[] = [];
    closed = false;
    url: string;
    constructor(url: string) {
      this.url = url;
      const rec = {
        url,
        sent: this.sent,
        closed: false,
        triggerOpen: () => this.onopen?.(),
        triggerMessage: (data: string) => this.onmessage?.({ data }),
      };
      created.push(rec);
      queueMicrotask(() => this.onopen?.());
    }
    send(data: string) {
      this.sent.push(String(data));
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
    expect(autofillCalls).toEqual([{ slot: "B", auto_submit: false, user_triggered: true }]);

    // 2. TLS_SELF_SIGNED_FIRST shows SHA-256 fingerprint & submits tofu-decision
    sessions.setTabBanner("tab-bn-1", "TLS_SELF_SIGNED_FIRST", "", {
      sha256: "AA:BB:CC:DD:EE:FF:00:11:22:33:44:55:66:77:88:99",
      self_signed: true,
    });
    await flushPromises();
    expect(wrapper.find("[data-test=banner-cert-sha256]").exists()).toBe(true);
    await wrapper.find("[data-test=tofu-trust-btn]").trigger("click");
    await flushPromises();
    expect(tofuCalls[0]).toEqual({ decision: "trust", sha256: "AA:BB:CC:DD:EE:FF:00:11:22:33:44:55:66:77:88:99" });

    // 3. TLS_FINGERPRINT_CHANGED renders high-severity red diff banner
    sessions.setTabBanner("tab-bn-1", "TLS_FINGERPRINT_CHANGED", "", {
      expected_sha256: "11:11:11:11:11:11:11:11:11:11:11:11",
      sha256: "99:99:99:99:99:99:99:99:99:99:99:99",
      fingerprint_changed: true,
    });
    await flushPromises();
    expect(wrapper.find("[data-test=session-banner]").classes()).toContain("bn-danger");
    expect(wrapper.find("[data-test=banner-cert-diff]").exists()).toBe(true);

    // 4. LOGIN_FAILED_AUTH stops retry & provides 1-click switch to standby slot
    sessions.setTabBanner("tab-bn-1", "LOGIN_FAILED_AUTH");
    await flushPromises();
    expect(wrapper.find("[data-test=banner-retry-alt-slot-btn]").exists()).toBe(true);
    await wrapper.find("[data-test=banner-retry-alt-slot-btn]").trigger("click");
    await flushPromises();
    expect(autofillCalls).toHaveLength(2);
    expect(autofillCalls[1]).toEqual({ slot: "A", auto_submit: false, user_triggered: true });

    // 5. Remaining banner states render cleanly
    const remaining: SessionBannerState[] = [
      "LOADING",
      "HTTP_PLAINTEXT_WARN",
      "VAULT_LOCKED",
      "NO_CREDENTIAL",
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

    vi.spyOn(globalThis, "fetch").mockImplementation(async (input, init) => {
      const url = String(input);
      if (url.includes("/api/local/capabilities")) return jsonRes(capsData);
      if (url.includes("/api/local/ledger/assets")) {
        return jsonRes({
          total: 1,
          items: [{ asset_id: "ast-c1", revision: 1, name: "冲突防火墙", mgmt_ip: "10.0.0.9", sync_conflict: { field: "mgmt_ip" }, endpoints: [] }],
        });
      }
      if (url.includes("/api/local/ledger/conflicts/ack") && init?.method === "POST") {
        ackCalls.push(JSON.parse(String(init.body ?? "{}")));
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

    // Conflict ack in TargetsView
    const tvWrapper = mount(TargetsView);
    await flushPromises();
    expect(tvWrapper.find("[data-test=ledger-conflict-banner]").exists()).toBe(true);
    await tvWrapper.find("[data-test=ack-conflicts-btn]").trigger("click");
    await flushPromises();
    expect(ackCalls).toHaveLength(1);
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
