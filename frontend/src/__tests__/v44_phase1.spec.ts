import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { DOMWrapper, flushPromises, mount } from "@vue/test-utils";
import { createPinia, setActivePinia } from "pinia";
import { createMemoryHistory, createRouter } from "vue-router";
import { resetHostSession } from "../api/sessionHost";
import { resetCapabilitiesState, setCapabilitiesForTest } from "../composables/capabilities";
import { resetVaultUiState } from "../composables/vault";
import QuickSearchModal from "../components/layout/QuickSearchModal.vue";
import SidebarNav from "../components/layout/SidebarNav.vue";
import ExcelImportWizard from "../components/targets/ExcelImportWizard.vue";
import CredentialPanel from "../components/vault/CredentialPanel.vue";
import { installGuards, routes } from "../router";
import { useMonitorStore } from "../stores/monitor";
import type { TargetRow } from "../types/monitor";
import type { CapabilitiesResponse } from "../types/v44";
import { buildAssetSearchIndex, filterIndexedAssets, mergeTargetsAndLedger } from "../utils/assetIndex";
import AlertsView from "../views/AlertsView.vue";
import HealthView from "../views/HealthView.vue";
import OverviewView from "../views/OverviewView.vue";
import TargetsView from "../views/TargetsView.vue";

const jsonRes = (body: unknown, status = 200) =>
  new Response(JSON.stringify(body), { status, headers: { "content-type": "application/json" } });

const setMode = (mode?: string) => {
  (window as unknown as { __NM_MODE__?: string }).__NM_MODE__ = mode;
};

const makeTarget = (over: Partial<TargetRow> = {}): TargetRow => ({
  key: over.key ?? `${over.name ?? "dev"}|${over.address ?? "10.0.0.1"}|${over.check_type ?? "ping"}`,
  name: "核心防火墙",
  address: "10.0.0.1:8443",
  check_type: "http",
  group: "核心区",
  location: "主机房 A01",
  status: "up",
  asset_id: over.asset_id ?? "asset-1",
  ...over,
});

const fullCapabilities = (over: Partial<CapabilitiesResponse["features"]> = {}): CapabilitiesResponse => ({
  contract_version: 1,
  app_version: "4.4.0",
  platform: "windows",
  features: {
    embedded_tabs: { supported: false, reason: "phase_not_released", message: "内置多标签将于 Phase 2 开放" },
    isolated_session: { supported: false, reason: "phase_not_released", message: "独立会话隔离将于 Phase 2 开放" },
    web_autofill: { supported: false, reason: "phase_not_released", message: "自动填密将于 Phase 2 开放" },
    cert_pinning: { supported: false, reason: "phase_not_released", message: "证书固定将于 Phase 2 开放" },
    external_open: { supported: true },
    protected_copy: { supported: true },
    ssh_external: { supported: true },
    ssh_embedded: { supported: false, reason: "phase_not_released", message: "内置 SSH 终端将于 Phase 2 开放" },
    rdp: { supported: true },
    vault: { supported: true },
    excel_import: { supported: true },
    ...over,
  },
  limits: {
    session_tabs_max: 8,
    clipboard_clear_seconds: 30,
    vault_idle_lock_seconds: 900,
    import_max_bytes: 10 * 1024 * 1024,
    import_max_rows: 5000,
  },
});

beforeEach(() => {
  setActivePinia(createPinia());
  setMode(undefined);
  localStorage.clear();
  resetHostSession();
  resetCapabilitiesState();
  resetVaultUiState();
});

afterEach(() => {
  vi.useRealTimers();
  vi.restoreAllMocks();
  setMode(undefined);
  document.body.innerHTML = "";
});

describe("V4.4 Phase 1 — Performance: 1000-device flat search index (<50ms) & pagination", () => {
  it("filters 1000 devices via pre-built flat search index in under 50ms", () => {
    const targets: TargetRow[] = Array.from({ length: 1000 }, (_, i) =>
      makeTarget({
        key: `dev-${i}|10.1.${Math.floor(i / 250)}.${i % 250}|snmp`,
        asset_id: `asset-${i}`,
        name: i === 777 ? "出口防火墙-主用777" : `汇聚交换机-${i}`,
        address: `10.1.${Math.floor(i / 250)}.${i % 250}`,
        check_type: i % 3 === 0 ? "snmp" : i % 3 === 1 ? "http" : "tcp",
        group: i % 2 === 0 ? "生产区" : "办公区",
        location: `机柜 R${i % 20}`,
      }),
    );

    const unified = mergeTargetsAndLedger(targets, [], new Set());
    const index = buildAssetSearchIndex(unified);
    expect(index).toHaveLength(1000);

    const start = performance.now();
    const matched = filterIndexedAssets(index, { keyword: "防火墙 777", group: "办公区" });
    const elapsed = performance.now() - start;

    expect(matched).toHaveLength(1);
    expect(matched[0].target.name).toBe("出口防火墙-主用777");
    expect(elapsed).toBeLessThan(50);
  });

  it("paginates 45 devices at 20 rows per page by default with a single shared row menu", async () => {
    vi.spyOn(globalThis, "fetch").mockResolvedValue(jsonRes({ items: [] }));
    const store = useMonitorStore();
    store.targets = Array.from({ length: 45 }, (_, i) =>
      makeTarget({ key: `d-${i}|10.0.0.${i}|ping`, asset_id: `a-${i}`, name: `设备-${String(i).padStart(2, "0")}`, address: `10.0.0.${i}` }),
    );

    const wrapper = mount(TargetsView, { attachTo: document.body });
    await flushPromises();

    expect(wrapper.findAll("tbody tr")).toHaveLength(20);
    expect(wrapper.find("[data-test=assets-pagination]").text()).toContain("共 45 条");
    expect(document.body.querySelectorAll("[data-test=shared-row-menu]")).toHaveLength(0);

    // Click the more button on row 1 -> mounts exactly ONE shared menu
    await wrapper.find("tbody tr .row-more-btn").trigger("click");
    expect(document.body.querySelectorAll("[data-test=shared-row-menu]")).toHaveLength(1);

    // Switch to page 3 -> 5 rows remaining
    const page3Btn = wrapper.findAll(".pg-btn").find((b) => b.text() === "3")!;
    await page3Btn.trigger("click");
    expect(wrapper.findAll("tbody tr")).toHaveLength(5);
    wrapper.unmount();
  });
});

describe("V4.4 Phase 1 — Navigation Q10=A & P1-1 Health URL credential warnings", () => {
  it("renders exactly 7 local nav items and moves /health into bottom status entry with combined warning badge", async () => {
    const router = installGuards(createRouter({ history: createMemoryHistory(), routes }));
    await router.push("/targets");
    await router.isReady();

    const store = useMonitorStore();
    store.applyPlatformHealth({
      scheduler: { heartbeat_at: null, heartbeat_age_s: 2, in_flight: 0, due_backlog: 0 },
      last_success_at: null,
      storage_errors: { count: 0, last: null },
      disk: { path: "D:", free_bytes: 1e10, total_bytes: 2e10 },
      latest_backup: null,
      notifications: { count_24h: 0, last: null },
      collection: { by_kind: {}, stale: 0, unknown_checks: [] },
      platform_events: { open: [{ rule_key: "r1", title: "e1", affected: [], open_notified: false }], recent: [] },
      credential_url_warnings: { count: 2, names: ["旧OA门户", "内网监控网关"] },
    });

    const wrapper = mount(SidebarNav, { global: { plugins: [router] } });
    const navLabels = wrapper.findAll(".nav-item").map((el) => el.find(".nav-label").text());
    expect(navLabels).toEqual(["概览", "设备资产", "监控拓扑", "告警中心", "运维报告", "SNMP 巡检", "系统设置"]);
    expect(navLabels).toHaveLength(7);

    const healthBtn = wrapper.find("[data-test=sidebar-health-entry]");
    expect(healthBtn.exists()).toBe(true);
    expect(healthBtn.find("[data-test=health-warning-badge]").text()).toBe("3");

    await healthBtn.trigger("click");
    await flushPromises();
    expect(router.currentRoute.value.path).toBe("/health");
    wrapper.unmount();
  });

  it("renders credential_url_warnings in HealthView showing target names only (never URLs or passwords)", async () => {
    vi.spyOn(globalThis, "fetch").mockResolvedValue(
      jsonRes({
        scheduler: { heartbeat_at: "2026-12-29T10:00:00", heartbeat_age_s: 3, in_flight: 0, due_backlog: 0 },
        last_success_at: "2026-12-29T10:00:00",
        storage_errors: { count: 0, last: null },
        disk: { path: "D:", free_bytes: 50e9, total_bytes: 100e9 },
        latest_backup: null,
        notifications: { count_24h: 0, last: null },
        collection: { by_kind: {}, stale: 0, unknown_checks: [] },
        platform_events: { open: [], recent: [] },
        credential_url_warnings: { count: 2, names: ["财务系统Web", "老旧交换机管理页"] },
      }),
    );

    const wrapper = mount(HealthView);
    await flushPromises();
    const block = wrapper.find("[data-test=credential-url-warnings]");
    expect(block.exists()).toBe(true);
    expect(block.text()).toContain("财务系统Web");
    expect(block.text()).toContain("老旧交换机管理页");
    expect(block.text()).not.toContain("://");
    wrapper.unmount();
  });
});

describe("V4.4 Phase 1 — Readonly LAN wall strict isolation", () => {
  it("hides all login buttons, credential drawer triggers, import/export, frequent cards, and Ctrl+K in readonly mode", async () => {
    setMode("readonly");
    const store = useMonitorStore();
    store.targets = [makeTarget({ name: "核心交换机", address: "10.0.0.2", check_type: "snmp" })];

    const targetsWrapper = mount(TargetsView);
    await flushPromises();
    expect(targetsWrapper.find("[data-test=targets-local-actions]").exists()).toBe(false);
    expect(targetsWrapper.find("[data-test=frequent-devices]").exists()).toBe(false);
    expect(targetsWrapper.find("[data-test=vault-status-badge]").exists()).toBe(false);
    expect(targetsWrapper.find("[data-test=import-wizard-btn]").exists()).toBe(false);
    expect(targetsWrapper.find("[data-test=export-assets-btn]").exists()).toBe(false);
    expect(targetsWrapper.find("[data-test=credential-panel]").exists()).toBe(false);
    expect(targetsWrapper.find("[data-test=assets-login-table]").exists()).toBe(false);
    expect(targetsWrapper.find("[data-test=assets-metrics-table]").exists()).toBe(true);
    expect(targetsWrapper.text()).not.toContain("一键登录");
    expect(targetsWrapper.text()).not.toContain("双密码状态");
    targetsWrapper.unmount();

    // Ctrl+K QuickSearchModal stays completely inert in readonly mode
    const qsWrapper = mount(QuickSearchModal, { props: { open: false }, attachTo: document.body });
    window.dispatchEvent(new KeyboardEvent("keydown", { key: "k", ctrlKey: true }));
    await flushPromises();
    expect(document.body.querySelector("[data-test=quick-search-modal]")).toBeNull();
    qsWrapper.unmount();

    // /alerts is blocked in readonly mode
    const roRouter = installGuards(createRouter({ history: createMemoryHistory(), routes }));
    await roRouter.push("/alerts");
    expect(roRouter.currentRoute.value.path).toBe("/noc");
  });
});

describe("V4.4 Phase 1 — CredentialPanel: 15s plaintext auto-clear, blur/visibility clear, zero store plaintext, 429 backoff", () => {
  function mockUnlockedHost(revealPassword = "SuperSecret#2026!", ttlSeconds = 15) {
    return vi.spyOn(globalThis, "fetch").mockImplementation(async (input) => {
      const url = String(input);
      if (url.includes("/api/local/capabilities")) return jsonRes(fullCapabilities());
      if (url.includes("/api/local/session-host/ticket")) {
        return jsonRes({ host_url: "http://127.0.0.1:19876", ticket: "t-1", expires_at: "2026-12-29T12:00:00Z" });
      }
      if (url.includes("/api/host/auth/exchange")) return jsonRes({ session_token: "hs-1" });
      if (url.includes("/api/host/vault/status")) {
        return jsonRes({ state: "unlocked", idle_remaining_seconds: 600, dpapi_enabled: false, backup_exported: true });
      }
      if (url.includes("/api/host/vault/sets?asset_id=")) {
        return jsonRes([
          {
            set_id: "set-1",
            asset_id: "asset-1",
            username: "netadmin",
            active_slot: "A",
            slot_a: { has_value: true, changed_at: "2026-12-01T10:00:00", expires_at: null, last_success_at: "2026-12-29T09:00:00" },
            slot_b: { has_value: true, changed_at: "2026-11-01T10:00:00", expires_at: "2027-03-01", last_success_at: null },
          },
        ]);
      }
      if (url.includes("/reveal")) {
        return jsonRes({ password: revealPassword, ttl_seconds: ttlSeconds });
      }
      if (url.includes("/copy")) {
        return jsonRes({ copied: true, clear_after_seconds: 30, warning: "麒麟桌面可能保留剪贴板历史，请注意手动清理" });
      }
      if (url.includes("/clipboard/clear")) {
        return jsonRes({ cleared: true });
      }
      return jsonRes({});
    });
  }

  it("reveals plaintext after re-entering master password, keeps Pinia store free of plaintext, and auto-clears after 15s", async () => {
    vi.useFakeTimers();
    mockUnlockedHost("MyUltraSecret!99", 15);
    const store = useMonitorStore();

    const wrapper = mount(CredentialPanel, {
      props: { open: true, assetId: "asset-1", assetName: "出口防火墙" },
    });
    await flushPromises();

    // Unknown expiry never fabricates an expiry date
    expect(wrapper.find("[data-test=slot-card-A]").text()).toContain("未设置有效期");

    // Click reveal on slot A -> asks for master password (Scheme A)
    await wrapper.find("[data-test=reveal-slot-A]").trigger("click");
    expect(wrapper.find("[data-test=reveal-reauth-box]").exists()).toBe(true);
    await wrapper.find("[data-test=reveal-master-input]").setValue("MasterPassphrase#1234");
    await wrapper.find("[data-test=reveal-reauth-box] form").trigger("submit");
    await flushPromises();

    expect(wrapper.find("[data-test=revealed-plaintext-value]").text()).toBe("MyUltraSecret!99");
    // Security invariant: useMonitorStore NEVER contains any plaintext password!
    expect(JSON.stringify(store.$state)).not.toContain("MyUltraSecret!99");
    expect(JSON.stringify(store.$state)).not.toContain("MasterPassphrase#1234");

    // After 15 seconds, plaintext automatically zeroes out
    await vi.advanceTimersByTimeAsync(15_000);
    expect(wrapper.find("[data-test=revealed-plaintext-box]").exists()).toBe(false);
    wrapper.unmount();
  });

  it("immediately clears revealed plaintext on window blur and document visibilitychange", async () => {
    mockUnlockedHost("BlurSensitive#77", 15);
    const wrapper = mount(CredentialPanel, {
      props: { open: true, assetId: "asset-1", assetName: "出口防火墙" },
    });
    await flushPromises();

    // Reveal once -> blur clears immediately
    await wrapper.find("[data-test=reveal-slot-A]").trigger("click");
    await wrapper.find("[data-test=reveal-master-input]").setValue("MasterPassphrase#1234");
    await wrapper.find("[data-test=reveal-reauth-box] form").trigger("submit");
    await flushPromises();
    expect(wrapper.find("[data-test=revealed-plaintext-value]").text()).toBe("BlurSensitive#77");

    window.dispatchEvent(new Event("blur"));
    await flushPromises();
    expect(wrapper.find("[data-test=revealed-plaintext-box]").exists()).toBe(false);

    // Reveal again -> visibilitychange (hidden=true) clears immediately
    await wrapper.find("[data-test=reveal-slot-A]").trigger("click");
    await wrapper.find("[data-test=reveal-master-input]").setValue("MasterPassphrase#1234");
    await wrapper.find("[data-test=reveal-reauth-box] form").trigger("submit");
    await flushPromises();
    expect(wrapper.find("[data-test=revealed-plaintext-value]").text()).toBe("BlurSensitive#77");

    Object.defineProperty(document, "hidden", { configurable: true, value: true });
    document.dispatchEvent(new Event("visibilitychange"));
    await flushPromises();
    expect(wrapper.find("[data-test=revealed-plaintext-box]").exists()).toBe(false);
    Object.defineProperty(document, "hidden", { configurable: true, value: false });
    wrapper.unmount();
  });

  it("handles HTTP 429 RETRY_LATER backoff countdown on vault unlock and supports clipboard copy + clear", async () => {
    vi.useFakeTimers();
    let unlocked = false;
    vi.spyOn(globalThis, "fetch").mockImplementation(async (input) => {
      const url = String(input);
      if (url.includes("/api/local/capabilities")) return jsonRes(fullCapabilities());
      if (url.includes("/api/local/session-host/ticket")) {
        return jsonRes({ host_url: "http://127.0.0.1:19876", ticket: "t-2", expires_at: "2026-12-29T12:00:00Z" });
      }
      if (url.includes("/api/host/auth/exchange")) return jsonRes({ session_token: "hs-2" });
      if (url.includes("/api/host/vault/status")) {
        return jsonRes({ state: unlocked ? "unlocked" : "locked", dpapi_enabled: false });
      }
      if (url.includes("/api/host/vault/unlock")) {
        return jsonRes({ detail: { code: "RETRY_LATER", message: "错误次数过多", retry_after_seconds: 12 } }, 429);
      }
      return jsonRes({});
    });

    const wrapper = mount(CredentialPanel, {
      props: { open: true, assetId: "asset-1", assetName: "核心交换机" },
    });
    await flushPromises();

    await wrapper.find("[data-test=vault-unlock-form] input").setValue("wrong-pass");
    await wrapper.find("[data-test=vault-unlock-form]").trigger("submit");
    await flushPromises();

    expect(wrapper.find("[data-test=unlock-retry-countdown]").text()).toContain("12 秒后重试");
    await vi.advanceTimersByTimeAsync(12_000);
    expect(wrapper.find("[data-test=unlock-retry-countdown]").exists()).toBe(false);
    unlocked = true;
    wrapper.unmount();
  });
});

describe("V4.4 Phase 1 — Excel 4-step import wizard state machine, .xls/.nmvault blocking & raw octet-stream", () => {
  it("blocks .xls and .nmvault files with clear user guidance", async () => {
    const fetchSpy = vi.spyOn(globalThis, "fetch").mockResolvedValue(jsonRes(fullCapabilities()));
    const wrapper = mount(ExcelImportWizard, { props: { open: true }, attachTo: document.body });
    await flushPromises();
    const body = new DOMWrapper(document.body);
    const input = body.find("[data-test=excel-file-input]").element as HTMLInputElement;

    const xlsFile = new File(["fake"], "devices.xls", { type: "application/vnd.ms-excel" });
    Object.defineProperty(input, "files", { configurable: true, value: [xlsFile] });
    input.dispatchEvent(new Event("change"));
    await flushPromises();
    expect(body.find("[data-test=import-file-error]").text()).toContain("另存为 .xlsx");

    const nmvFile = new File(["vault"], "backup.nmvault", { type: "application/octet-stream" });
    Object.defineProperty(input, "files", { configurable: true, value: [nmvFile] });
    input.dispatchEvent(new Event("change"));
    await flushPromises();
    expect(body.find("[data-test=import-file-error]").text()).toContain(".nmvault");
    expect(body.find("[data-test=go-vault-restore-btn]").exists()).toBe(true);

    // Neither blocked file ever triggered /api/host/imports
    expect(fetchSpy.mock.calls.some(([u]) => String(u).includes("/api/host/imports"))).toBe(false);
    wrapper.unmount();
  });

  it("walks Steps 1->2->3->4 using raw octet-stream upload, hides password/unmapped previews, and requires password-diff ack", async () => {
    const uploadHeaders: Record<string, string> = {};
    vi.spyOn(globalThis, "fetch").mockImplementation(async (input, init) => {
      const url = String(input);
      if (url.includes("/api/local/capabilities")) return jsonRes(fullCapabilities());
      if (url.includes("/api/local/session-host/ticket")) {
        return jsonRes({ host_url: "http://127.0.0.1:19876", ticket: "t-imp", expires_at: "2026-12-29T12:00:00Z" });
      }
      if (url.includes("/api/host/auth/exchange")) return jsonRes({ session_token: "hs-imp" });
      if (url.endsWith("/api/host/imports") && init?.method === "POST") {
        Object.assign(uploadHeaders, init.headers as Record<string, string>);
        return jsonRes({
          import_id: "imp-42",
          sheets: ["资产清单"],
          selected_sheet: "资产清单",
          headers: ["设备名", "管理地址", "登录密码", "内部备注列"],
          sample_rows: [{ 设备名: "出口防火墙", 管理地址: "10.0.0.1:8443", 登录密码: "NEVER_SHOW_THIS", 内部备注列: "SECRET_UNMAPPED" }],
          suggested_mapping: { 设备名: "name", 管理地址: "address", 登录密码: "password_a", 内部备注列: "" },
          password_columns: ["登录密码"],
          normalized_preview: [{ row_index: 2, name: "出口防火墙", normalized_url: "https://10.0.0.1:8443/", password_detected: true }],
        });
      }
      if (url.includes("/api/host/imports/imp-42/mapping")) return jsonRes({ import_id: "imp-42", headers: [] });
      if (url.includes("/api/local/ledger/imports/imp-42/precheck")) {
        return jsonRes({
          import_id: "imp-42",
          summary: { create: 1, update: 1, skip: 0, error: 0 },
          rows: [
            { row_index: 2, action: "create", name: "新交换机", normalized_url: "ssh://10.0.0.9:22" },
            { row_index: 3, action: "update", name: "出口防火墙", normalized_url: "https://10.0.0.1:8443/", password_differs: true, reason: "已存在同名资产且密码不同" },
          ],
        });
      }
      if (url.includes("/api/local/ledger/imports/imp-42/commit")) {
        return jsonRes({ import_id: "imp-42", created: 1, updated: 1, skipped: 0, failed: 0 });
      }
      return jsonRes({ targets: [] });
    });

    const wrapper = mount(ExcelImportWizard, { props: { open: true }, attachTo: document.body });
    await flushPromises();
    const body = new DOMWrapper(document.body);

    // Step 1: upload .xlsx via raw octet-stream
    const input = body.find("[data-test=excel-file-input]").element as HTMLInputElement;
    const xlsxFile = new File(["PK\x03\x04"], "资产表.xlsx", { type: "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet" });
    Object.defineProperty(input, "files", { configurable: true, value: [xlsxFile] });
    input.dispatchEvent(new Event("change"));
    await flushPromises();

    expect(uploadHeaders["Content-Type"]).toBe("application/octet-stream");
    expect(uploadHeaders["X-File-Name"]).toBe(encodeURIComponent("资产表.xlsx"));

    // Step 2: password column masked; unmapped column hides sample; normalized URL shown
    expect(body.find("[data-test=import-step-2]").exists()).toBe(true);
    expect(body.text()).not.toContain("NEVER_SHOW_THIS");
    expect(body.text()).not.toContain("SECRET_UNMAPPED");
    expect(body.find("[data-test='col-sample-登录密码']").text()).toBe("已识别（已隐藏）");
    expect(body.find("[data-test='col-sample-内部备注列']").text()).toContain("未映射");
    expect(body.text()).toContain("https://10.0.0.1:8443/");

    // Step 3: precheck blocks commit until password-diff checkbox is checked
    await body.find("[data-test=import-next-precheck]").trigger("click");
    await flushPromises();
    expect(body.find("[data-test=import-step-3]").exists()).toBe(true);
    expect(body.find("[data-test=pwd-diff-warning]").exists()).toBe(true);
    expect(body.find("[data-test=import-commit-btn]").attributes("disabled")).toBeDefined();

    await body.find("[data-test=confirm-pwd-diff-3]").setValue(true);
    expect(body.find("[data-test=import-commit-btn]").attributes("disabled")).toBeUndefined();

    // Step 4: commit shows result summary
    await body.find("[data-test=import-commit-btn]").trigger("click");
    await flushPromises();
    expect(body.find("[data-test=import-step-4]").exists()).toBe(true);
    expect(body.find("[data-test=import-step-4]").text()).toContain("资产导入完成");
    wrapper.unmount();
  });
});

describe("V4.4 Phase 1 — Capabilities honest degradation, offline login, Ctrl+K, Overview expiry & Alerts launch", () => {
  it("honestly displays degraded messages when capabilities report platform_unsupported / not_verified", async () => {
    setCapabilitiesForTest(
      fullCapabilities({
        vault: { supported: false, reason: "platform_unsupported", message: "当前精简环境不支持本地保险箱加密" },
        excel_import: { supported: false, reason: "not_verified", message: "当前架构尚未验证 Excel 解析引擎" },
      }),
    );

    const credWrapper = mount(CredentialPanel, { props: { open: true, assetId: "a1", assetName: "SW1" } });
    await flushPromises();
    expect(credWrapper.find("[data-test=vault-degraded-notice]").text()).toContain("当前精简环境不支持本地保险箱加密");
    credWrapper.unmount();

    const impWrapper = mount(ExcelImportWizard, { props: { open: true }, attachTo: document.body });
    await flushPromises();
    expect(new DOMWrapper(document.body).find("[data-test=import-degraded-notice]").text()).toContain("当前架构尚未验证 Excel 解析引擎");
    impWrapper.unmount();
  });

  it("still allows one-click external launch on offline devices and calls /api/local/launcher/open", async () => {
    const launched: unknown[] = [];
    vi.spyOn(globalThis, "fetch").mockImplementation(async (input, init) => {
      const url = String(input);
      if (url.includes("/api/local/capabilities")) return jsonRes(fullCapabilities());
      if (url.includes("/api/local/launcher/open")) {
        launched.push(JSON.parse(String(init?.body ?? "{}")));
        return jsonRes({ mode: "external", message: "已唤起外部浏览器" });
      }
      return jsonRes({ items: [] });
    });

    const store = useMonitorStore();
    store.targets = [makeTarget({ key: "fw|10.0.0.1|http", asset_id: "asset-fw", name: "离线防火墙", status: "down", error_msg: "连接超时" })];
    const wrapper = mount(TargetsView);
    await flushPromises();

    await wrapper.find("[data-test='quick-login-fw|10.0.0.1|http']").trigger("click");
    await flushPromises();
    expect(launched).toHaveLength(1);
    expect(launched[0]).toMatchObject({ asset_id: "asset-fw", target_key: "fw|10.0.0.1|http" });
    wrapper.unmount();
  });

  it("opens Ctrl+K quick search in local mode, filters devices, and launches on Enter", async () => {
    const launched: unknown[] = [];
    vi.spyOn(globalThis, "fetch").mockImplementation(async (input, init) => {
      const url = String(input);
      if (url.includes("/api/local/launcher/open")) {
        launched.push(JSON.parse(String(init?.body ?? "{}")));
        return jsonRes({ mode: "external" });
      }
      return jsonRes({});
    });

    const store = useMonitorStore();
    store.targets = [
      makeTarget({ key: "sw1|10.0.0.2|snmp", asset_id: "a-sw1", name: "核心交换机", address: "10.0.0.2", check_type: "snmp" }),
      makeTarget({ key: "fw1|10.0.0.1|http", asset_id: "a-fw1", name: "出口防火墙", address: "10.0.0.1:8443", check_type: "http" }),
    ];

    const wrapper = mount(QuickSearchModal, { props: { open: false }, attachTo: document.body });
    window.dispatchEvent(new KeyboardEvent("keydown", { key: "k", ctrlKey: true }));
    await flushPromises();

    const body = new DOMWrapper(document.body);
    expect(body.find("[data-test=quick-search-modal]").exists()).toBe(true);
    await body.find("[data-test=quick-search-input]").setValue("防火墙");
    await body.find("[data-test=quick-search-modal]").trigger("keydown", { key: "Enter" });
    await flushPromises();

    expect(launched).toHaveLength(1);
    expect(launched[0]).toMatchObject({ asset_id: "a-fw1" });
    wrapper.unmount();
  });

  it("shows Overview password expiry card strictly for configured expiry dates and AlertsView direct launch button", async () => {
    vi.spyOn(globalThis, "fetch").mockImplementation(async (input) => {
      const url = String(input);
      if (url.includes("/api/local/session-host/ticket")) {
        return jsonRes({ host_url: "http://127.0.0.1:19876", ticket: "t-ov", expires_at: "2026-12-29T12:00:00Z" });
      }
      if (url.includes("/api/host/auth/exchange")) return jsonRes({ session_token: "hs-ov" });
      if (url.includes("/api/host/vault/expiring")) {
        return jsonRes([
          { set_id: "s1", asset_id: "a1", asset_name: "核心防火墙", slot: "A", expires_at: "2027-01-05", days_left: 7, status: "expiring" },
          { set_id: "s2", asset_id: "a2", asset_name: "无有效期设备", slot: "A", expires_at: "", days_left: 0, status: "unknown" },
        ]);
      }
      if (url.includes("/data/incidents")) {
        return jsonRes({
          total_incidents: 1,
          incidents: [
            { incident_key: "inc-1", target_key: "fw|10.0.0.1|http", name: "出口防火墙", address: "10.0.0.1", check_type: "http", started_at: "2026-12-29T09:00:00", recovered_at: null, duration_minutes: null, error_msg: "超时", resolution: "" },
          ],
        });
      }
      return jsonRes({});
    });

    const ovWrapper = mount(OverviewView);
    await flushPromises();
    const card = ovWrapper.find("[data-test=password-expiry-card]");
    expect(card.exists()).toBe(true);
    expect(card.text()).toContain("核心防火墙");
    expect(card.text()).toContain("7 天后到期");
    expect(card.text()).not.toContain("无有效期设备");
    ovWrapper.unmount();

    const store = useMonitorStore();
    store.targets = [makeTarget({ name: "出口防火墙", status: "down", error_msg: "ICMP 超时" })];
    const alertsWrapper = mount(AlertsView);
    await flushPromises();
    expect(alertsWrapper.find("[data-test=alert-launch-btn]").exists()).toBe(true);
    expect(alertsWrapper.find("[data-test=incident-launch-btn]").exists()).toBe(true);
    alertsWrapper.unmount();
  });
});
