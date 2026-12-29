import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { DOMWrapper, flushPromises, mount } from "@vue/test-utils";
import { createPinia, setActivePinia } from "pinia";
import { createMemoryHistory, createRouter } from "vue-router";
import { ApiError, extractApiErrorInfo } from "../api/client";
import { localV44Api, sanitizeLedgerAssetPayload } from "../api/localV44";
import { resetHostSession } from "../api/sessionHost";
import { resetCapabilitiesState, setCapabilitiesForTest } from "../composables/capabilities";
import { resetLedgerState } from "../composables/ledger";
import { toastState } from "../composables/toast";
import { resetVaultUiState } from "../composables/vault";
import QuickSearchModal from "../components/layout/QuickSearchModal.vue";
import SidebarNav from "../components/layout/SidebarNav.vue";
import ExcelImportWizard from "../components/targets/ExcelImportWizard.vue";
import CredentialPanel from "../components/vault/CredentialPanel.vue";
import { installGuards, routes } from "../router";
import { useMonitorStore } from "../stores/monitor";
import type { TargetRow } from "../types/monitor";
import type { CapabilitiesResponse, LedgerAsset } from "../types/v44";
import {
  buildAssetSearchIndex,
  computeEndpointDisplayAddress,
  filterIndexedAssets,
  mergeTargetsAndLedger,
} from "../utils/assetIndex";
import { launchExternalClient } from "../utils/launcher";
import { targetDisplayName } from "../utils/status";
import { targetKeyOf } from "../utils/topology";
import AlertsView from "../views/AlertsView.vue";
import DataReportsView from "../views/DataReportsView.vue";
import HealthView from "../views/HealthView.vue";
import NocWallView from "../views/NocWallView.vue";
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
  resetLedgerState();
  resetVaultUiState();
  toastState.message = "";
  toastState.visible = false;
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

  it("walks Steps 1->2->3->4 with real precheck/commit contract (idempotency_key, precheck_digest, decisions[], multi-match & credential_slots)", async () => {
    const uploadHeaders: Record<string, string> = {};
    let commitPayload: Record<string, unknown> | null = null;
    vi.spyOn(globalThis, "fetch").mockImplementation(async (input, init) => {
      const url = String(input);
      if (url.includes("/api/local/capabilities")) return jsonRes(fullCapabilities());
      if (url.includes("/api/local/session-host/ticket")) {
        return jsonRes({
          ticket: "t-imp",
          expires_in: 30,
          host_url: "http://127.0.0.1:19876",
          contract_version: 1,
          reload_required: false,
        });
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
          filename: "资产表.xlsx",
          total: 3,
          precheck_digest: "sha256-real-digest-abc123",
          counts: { new: 1, conflict: 1, error: 1 },
          pending_operations: 0,
          rows: [
            {
              row_no: 2,
              name: "新交换机",
              mgmt_ip: "10.0.0.9",
              status: "new",
              level: "none",
              matches: [],
              duplicate_of_row: null,
              suggested_action: "create",
              decision_required: false,
              credential_slots: ["A"],
              errors: [],
            },
            {
              row_no: 3,
              name: "出口防火墙",
              mgmt_ip: "10.0.0.1",
              status: "conflict",
              level: "same_endpoint",
              matches: [
                { asset_id: "asset-fw-1", name: "出口防火墙-主", revision: 2 },
                { asset_id: "asset-fw-2", name: "出口防火墙-备", revision: 1 },
              ],
              duplicate_of_row: null,
              suggested_action: "update",
              decision_required: true,
              credential_slots: ["A", "B"],
              errors: [],
            },
            {
              row_no: 4,
              name: "无效行",
              mgmt_ip: "",
              status: "error",
              level: "none",
              matches: [],
              duplicate_of_row: null,
              suggested_action: "skip",
              decision_required: false,
              credential_slots: [],
              errors: ["缺少管理地址"],
            },
          ],
        });
      }
      if (url.includes("/api/local/ledger/imports/imp-42/commit")) {
        commitPayload = JSON.parse(String(init?.body ?? "{}"));
        return jsonRes({
          batch_id: "batch-99",
          created: 1,
          updated: 1,
          skipped: 0,
          errors: 1,
          monitors_created: 0,
          not_monitored_rows: [2],
          credentials: "active",
          items: [{ row_no: 4, action: "error", error: "缺少管理地址" }],
        });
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

    // Step 3: decision_required conflict row blocks commit until user chooses strategy + match target + credential overwrite ack
    await body.find("[data-test=import-next-precheck]").trigger("click");
    await flushPromises();
    expect(body.find("[data-test=import-step-3]").exists()).toBe(true);
    expect(body.find("[data-test=conflict-decision-warning]").exists()).toBe(true);
    expect(body.find("[data-test=import-commit-btn]").attributes("disabled")).toBeDefined();

    // Choose "update" for row 3 -> still blocked until multi-match target asset & credential slots ack are provided
    await body.find("[data-test=row-decision-3]").setValue("update");
    expect(body.find("[data-test=row-match-select-3]").exists()).toBe(true);
    expect(body.find("[data-test=pwd-diff-warning]").exists()).toBe(true);
    expect(body.find("[data-test=import-commit-btn]").attributes("disabled")).toBeDefined();

    await body.find("[data-test=row-match-select-3]").setValue("asset-fw-2");
    await body.find("[data-test=confirm-pwd-diff-3]").setValue(true);
    expect(body.find("[data-test=import-commit-btn]").attributes("disabled")).toBeUndefined();

    // Step 4: commit sends exact backend schema (idempotency_key + precheck_digest + decisions[] + create_monitors)
    await body.find("[data-test=import-commit-btn]").trigger("click");
    await flushPromises();
    expect(commitPayload).not.toBeNull();
    expect(typeof commitPayload!.idempotency_key).toBe("string");
    expect((commitPayload!.idempotency_key as string).length).toBeGreaterThan(8);
    expect(commitPayload!.precheck_digest).toBe("sha256-real-digest-abc123");
    expect(commitPayload!.create_monitors).toBe(false);
    expect(commitPayload!.decisions).toEqual([
      { row_no: 2, action: "create" },
      { row_no: 3, action: "update", asset_id: "asset-fw-2" },
    ]);

    expect(body.find("[data-test=import-step-4]").exists()).toBe(true);
    expect(body.find("[data-test=import-step-4]").text()).toContain("batch-99");
    expect(body.find("[data-test=import-step-4]").text()).toContain("凭据已加密写入保险箱");
    wrapper.unmount();
  });

  it("handles 423 VAULT_LOCKED and 409 PRECHECK_STALE cleanly on import commit", async () => {
    let commitMode: "locked" | "stale" = "locked";
    vi.spyOn(globalThis, "fetch").mockImplementation(async (input, init) => {
      const url = String(input);
      if (url.includes("/api/local/capabilities")) return jsonRes(fullCapabilities());
      if (url.includes("/api/local/session-host/ticket")) {
        return jsonRes({ ticket: "t-err", expires_in: 30, host_url: "http://127.0.0.1:19876", contract_version: 1, reload_required: false });
      }
      if (url.includes("/api/host/auth/exchange")) return jsonRes({ session_token: "hs-err" });
      if (url.endsWith("/api/host/imports") && init?.method === "POST") {
        return jsonRes({ import_id: "imp-77", sheets: ["S1"], headers: ["名称"], sample_rows: [], suggested_mapping: { 名称: "name" } });
      }
      if (url.includes("/mapping")) return jsonRes({ import_id: "imp-77", headers: [] });
      if (url.includes("/precheck")) {
        return jsonRes({
          import_id: "imp-77",
          filename: "a.xlsx",
          total: 1,
          precheck_digest: "digest-1",
          counts: { new: 1, conflict: 0, error: 0 },
          pending_operations: 0,
          rows: [{ row_no: 2, name: "SW-A", mgmt_ip: "10.0.0.5", status: "new", level: "none", matches: [], duplicate_of_row: null, suggested_action: "create", decision_required: false, credential_slots: ["A"], errors: [] }],
        });
      }
      if (url.includes("/commit")) {
        if (commitMode === "locked") {
          return jsonRes({ code: "VAULT_LOCKED", detail: { code: "VAULT_LOCKED", message: "请先解锁保险箱后再提交含密码的导入" } }, 423);
        }
        return jsonRes({ code: "PRECHECK_STALE", detail: { code: "PRECHECK_STALE", message: "预检结果已过期，请重新预检" } }, 409);
      }
      return jsonRes({});
    });

    const wrapper = mount(ExcelImportWizard, { props: { open: true }, attachTo: document.body });
    await flushPromises();
    const body = new DOMWrapper(document.body);
    const input = body.find("[data-test=excel-file-input]").element as HTMLInputElement;
    Object.defineProperty(input, "files", { configurable: true, value: [new File(["PK"], "a.xlsx")] });
    input.dispatchEvent(new Event("change"));
    await flushPromises();
    await body.find("[data-test=import-next-precheck]").trigger("click");
    await flushPromises();

    // 423 VAULT_LOCKED
    await body.find("[data-test=import-commit-btn]").trigger("click");
    await flushPromises();
    expect(body.find("[data-test=import-vault-locked-alert]").exists()).toBe(true);
    expect(body.find("[data-test=import-vault-locked-alert]").text()).toContain("解锁保险箱");

    // 409 PRECHECK_STALE
    commitMode = "stale";
    await body.find("[data-test=import-commit-btn]").trigger("click");
    await flushPromises();
    expect(body.find("[data-test=import-precheck-stale-alert]").exists()).toBe(true);
    expect(body.find("[data-test=import-reprecheck-btn]").exists()).toBe(true);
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
    const launched: Record<string, unknown>[] = [];
    vi.spyOn(globalThis, "fetch").mockImplementation(async (input, init) => {
      const url = String(input);
      if (url.includes("/api/local/capabilities")) return jsonRes(fullCapabilities());
      if (url.includes("/api/local/ledger/assets")) {
        return jsonRes({
          total: 1,
          items: [
            {
              asset_id: "asset-fw",
              revision: 1,
              name: "离线防火墙",
              mgmt_ip: "10.0.0.1",
              endpoints: [{ endpoint_id: "ep-fw-web", kind: "web", scheme: "https", host: "10.0.0.1", port: 443, is_primary: 1 }],
            },
          ],
        });
      }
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
    expect(launched[0]).toEqual({ endpoint_id: "ep-fw-web", asset_id: "asset-fw" });
    wrapper.unmount();
  });

  it("opens Ctrl+K quick search in local mode, filters devices, and launches on Enter", async () => {
    const launched: Record<string, unknown>[] = [];
    vi.spyOn(globalThis, "fetch").mockImplementation(async (input, init) => {
      const url = String(input);
      if (url.includes("/api/local/ledger/assets")) {
        return jsonRes({
          total: 2,
          items: [
            {
              asset_id: "a-sw1",
              revision: 1,
              name: "核心交换机",
              mgmt_ip: "10.0.0.2",
              endpoints: [{ endpoint_id: "ep-sw1", kind: "ssh", scheme: "ssh", host: "10.0.0.2", port: 22, is_primary: 1 }],
            },
            {
              asset_id: "a-fw1",
              revision: 1,
              name: "出口防火墙",
              mgmt_ip: "10.0.0.1",
              endpoints: [{ endpoint_id: "ep-fw1", kind: "web", scheme: "https", host: "10.0.0.1", port: 8443, is_primary: 1 }],
            },
          ],
        });
      }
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
    expect(launched[0]).toEqual({ endpoint_id: "ep-fw1", asset_id: "a-fw1" });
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

describe("V4.4 Phase 1 Wave 3 — Native LedgerAsset contract, reload_required, topology.key, error envelope & Q1/Q2 hardening", () => {
  it("supports native LedgerAsset fields (group_name, mgmt_ip, endpoints.kind/scheme/port/path), unwraps {asset}, and whitelists POST/PATCH payloads", async () => {
    const nativeAsset: LedgerAsset = {
      asset_id: "ast-native-1",
      revision: 3,
      name: "核心汇聚交换机",
      group_name: "核心机房",
      device_type: "switch",
      mgmt_ip: "10.10.0.1",
      asset_tag: "SW-2026-001",
      location: "A01机柜",
      owner: "张工",
      warranty_until: "2028-12-31",
      notes: "核心主干",
      frequent: 1,
      archived: 0,
      monitor_check_id: "chk-100",
      endpoints: [
        {
          endpoint_id: "ep-web",
          label: "Web管理",
          kind: "web",
          scheme: "https",
          host: "10.10.0.1",
          port: 8443,
          path: "/admin",
          username_hint: "admin",
          is_primary: 1,
          allow_http_autofill: 0,
          sort_order: 1,
        },
      ],
    };

    expect(computeEndpointDisplayAddress(nativeAsset.endpoints![0])).toBe("https://10.10.0.1:8443/admin");

    const merged = mergeTargetsAndLedger([], [nativeAsset], new Set());
    expect(merged).toHaveLength(1);
    expect(merged[0].groupName).toBe("核心机房");
    expect(merged[0].mgmtIp).toBe("10.10.0.1");
    expect(merged[0].frequent).toBe(true);
    expect(merged[0].protocol).toBe("HTTPS");
    expect(merged[0].managementAddress).toBe("10.10.0.1:8443/admin");
    expect(merged[0].endpoints[0].display_address).toBe("https://10.10.0.1:8443/admin");

    // Payload sanitizer strips unknown keys and normalizes device_type + booleans
    const sanitized = sanitizeLedgerAssetPayload(
      {
        name: "防火墙A",
        group_name: "边界区",
        device_type: "firewall",
        mgmt_ip: "10.0.0.254",
        frequent: true,
        revision: 4,
        conflict_action: "use_ledger",
        endpoints: [
          {
            endpoint_id: "ep-1",
            kind: "web",
            scheme: "https",
            host: "10.0.0.254",
            port: 443,
            path: "/",
            is_primary: true,
            allow_http_autofill: false,
            ...({ unknown_ep_field: "drop_me" } as Record<string, unknown>),
          },
        ],
        ...({ vendor: "Cisco", target_keys: ["k1"], unknown_field: 123 } as Record<string, unknown>),
      },
      true,
    );
    expect(sanitized.device_type).toBe("other");
    expect(sanitized.frequent).toBe(true);
    expect(sanitized.conflict_action).toBe("use_ledger");
    expect("vendor" in sanitized).toBe(false);
    expect("target_keys" in sanitized).toBe(false);
    expect("unknown_field" in sanitized).toBe(false);
    expect("unknown_ep_field" in (sanitized.endpoints as Record<string, unknown>[])[0]).toBe(false);

    // Single-asset API automatically unwraps {"asset": {...}}
    let capturedPatchBody: Record<string, unknown> | null = null;
    vi.spyOn(globalThis, "fetch").mockImplementation(async (input, init) => {
      const url = String(input);
      if (url.includes("/api/local/ledger/assets/ast-native-1") && init?.method === "PATCH") {
        capturedPatchBody = JSON.parse(String(init.body));
        return jsonRes({ asset: { ...nativeAsset, revision: 4, frequent: false } });
      }
      return jsonRes({ asset: nativeAsset });
    });

    const fetched = await localV44Api.getLedgerAsset("ast-native-1");
    expect(fetched.asset_id).toBe("ast-native-1");
    const patched = await localV44Api.patchLedgerAsset("ast-native-1", {
      revision: 3,
      frequent: false,
      device_type: "switch",
    });
    expect(patched.revision).toBe(4);
    expect(capturedPatchBody).toEqual({ revision: 3, frequent: false, device_type: "switch" });
  });

  it("shows clear CSP reload guidance and refresh button when session-host ticket returns reload_required: true", async () => {
    vi.spyOn(globalThis, "fetch").mockImplementation(async (input) => {
      const url = String(input);
      if (url.includes("/api/local/capabilities")) return jsonRes(fullCapabilities());
      if (url.includes("/api/local/session-host/ticket")) {
        return jsonRes({
          ticket: "t-reload",
          expires_in: 30,
          host_url: "http://127.0.0.1:29999",
          contract_version: 1,
          reload_required: true,
        });
      }
      return jsonRes({});
    });

    // CredentialPanel shows reload banner + button
    const credWrapper = mount(CredentialPanel, {
      props: { open: true, assetId: "asset-1", assetName: "核心防火墙" },
    });
    await flushPromises();
    expect(credWrapper.find("[data-test=host-reload-required]").exists()).toBe(true);
    expect(credWrapper.find("[data-test=host-reload-required]").text()).toContain("CSP");
    expect(credWrapper.find("[data-test=reload-page-btn]").exists()).toBe(true);
    expect(credWrapper.find("[data-test=host-not-running]").exists()).toBe(false);
    credWrapper.unmount();

    // ExcelImportWizard also shows reload banner + button when uploading triggers ticket with reload_required: true
    resetHostSession();
    const impWrapper = mount(ExcelImportWizard, { props: { open: true }, attachTo: document.body });
    await flushPromises();
    const body = new DOMWrapper(document.body);
    const input = body.find("[data-test=excel-file-input]").element as HTMLInputElement;
    Object.defineProperty(input, "files", { configurable: true, value: [new File(["PK"], "a.xlsx")] });
    input.dispatchEvent(new Event("change"));
    await flushPromises();
    expect(body.find("[data-test=import-reload-required]").exists()).toBe(true);
    expect(body.find("[data-test=import-reload-btn]").exists()).toBe(true);
    impWrapper.unmount();
  });

  it("prefers node.key in topology targetKeyOf and falls back to name|address|check_type when absent", () => {
    expect(
      targetKeyOf({ key: "chk-lan-42", name: "核心交换机", address: "10.0.0.1", check_type: "snmp" }),
    ).toBe("chk-lan-42");
    expect(
      targetKeyOf({ key: "custom|target|key", name: "脱敏名称", address: "10.0.0.1", check_type: "http" }),
    ).toBe("custom|target|key");
    expect(
      targetKeyOf({ name: "核心交换机", address: "10.0.0.1", check_type: "snmp" }),
    ).toBe("核心交换机|10.0.0.1|snmp");
  });

  it("parses unified {code, detail: {code, message}} error envelopes, prefers name_display, and gates HTML include_resolution to local mode", async () => {
    const parsed = extractApiErrorInfo(409, {
      code: "PRECHECK_STALE",
      detail: { code: "PRECHECK_STALE", message: "预检摘要已过期" },
    });
    expect(parsed).toEqual({ code: "PRECHECK_STALE", message: "预检摘要已过期" });
    const apiErr = new ApiError(409, parsed.message, { code: "PRECHECK_STALE", detail: { code: "PRECHECK_STALE", message: "预检摘要已过期" } });
    expect(apiErr.code).toBe("PRECHECK_STALE");

    expect(targetDisplayName({ name: "https://admin:pass@oa.local", name_display: "OA 门户" })).toBe("OA 门户");
    expect(targetDisplayName({ name: "核心交换机" })).toBe("核心交换机");

    // DataReportsView HTML export defaults to NO include_resolution, and local checkbox toggles ?include_resolution=true
    vi.spyOn(globalThis, "fetch").mockResolvedValue(jsonRes({ days: 7, total_targets: 0, overall_availability: null, total_incidents: 0, incidents: [] }));
    const localWrapper = mount(DataReportsView);
    await flushPromises();
    const htmlLink = () => localWrapper.findAll("a[download]").find((a) => a.attributes("href")?.includes("ops-report.html"))!;
    expect(htmlLink().attributes("href")).toBe("/api/local/data/ops-report.html?days=7");
    expect(localWrapper.find("[data-test=include-resolution-checkbox]").exists()).toBe(true);
    await localWrapper.find("[data-test=include-resolution-checkbox]").setValue(true);
    expect(htmlLink().attributes("href")).toBe("/api/local/data/ops-report.html?days=7&include_resolution=true");
    localWrapper.unmount();

    // Readonly mode must NEVER render include_resolution checkbox or append include_resolution=true
    setMode("readonly");
    const roWrapper = mount(DataReportsView);
    await flushPromises();
    expect(roWrapper.find("[data-test=include-resolution-checkbox]").exists()).toBe(false);
    const roHtmlHref = roWrapper.findAll("a[download]").find((a) => a.attributes("href")?.includes("ops-report.html"))!.attributes("href");
    expect(roHtmlHref).not.toContain("include_resolution");
    roWrapper.unmount();
  });

  it("Q1: requires current master_password alongside backup_password on .nmvault export and wipes local password immediately", async () => {
    let backupBody: Record<string, unknown> | null = null;
    const origCreateObjectURL = URL.createObjectURL;
    const origRevokeObjectURL = URL.revokeObjectURL;
    Object.defineProperty(URL, "createObjectURL", { configurable: true, writable: true, value: vi.fn(() => "blob:mock-vault") });
    Object.defineProperty(URL, "revokeObjectURL", { configurable: true, writable: true, value: vi.fn() });
    vi.spyOn(HTMLAnchorElement.prototype, "click").mockImplementation(() => {});

    try {
      vi.spyOn(globalThis, "fetch").mockImplementation(async (input, init) => {
        const url = String(input);
        if (url.includes("/api/local/capabilities")) return jsonRes(fullCapabilities());
        if (url.includes("/api/local/session-host/ticket")) {
          return jsonRes({ ticket: "t-q1", expires_in: 30, host_url: "http://127.0.0.1:19876", contract_version: 1, reload_required: false });
        }
        if (url.includes("/api/host/auth/exchange")) return jsonRes({ session_token: "hs-q1" });
        if (url.includes("/api/host/vault/status")) {
          return jsonRes({ state: "unlocked", idle_remaining_seconds: 600, dpapi_enabled: false, backup_exported: true });
        }
        if (url.includes("/api/host/vault/sets")) return jsonRes([]);
        if (url.includes("/api/host/vault/backup")) {
          backupBody = JSON.parse(String(init?.body ?? "{}"));
          return new Response(new Blob(["encrypted-vault-bytes"]), { status: 200 });
        }
        return jsonRes({});
      });

      const store = useMonitorStore();
      const wrapper = mount(CredentialPanel, {
        props: { open: true, assetId: "asset-1", assetName: "出口防火墙" },
      });
      await flushPromises();

      await wrapper.find("[data-test=vault-backup-tab-btn]").trigger("click");
      expect(wrapper.find("[data-test=vault-backup-panel]").exists()).toBe(true);
      expect(wrapper.find("[data-test=backup-export-submit]").attributes("disabled")).toBeDefined();

      await wrapper.find("[data-test=backup-pwd-input]").setValue("BackupPass#2026");
      await wrapper.find("[data-test=backup-pwd-confirm-input]").setValue("BackupPass#2026");
      // Still disabled without master_password
      expect(wrapper.find("[data-test=backup-export-submit]").attributes("disabled")).toBeDefined();

      await wrapper.find("[data-test=backup-master-input]").setValue("CurrentMaster#2026");
      expect(wrapper.find("[data-test=backup-export-submit]").attributes("disabled")).toBeUndefined();

      await wrapper.find("[data-test=backup-export-submit]").trigger("click");
      await flushPromises();

      expect(backupBody).toEqual({
        master_password: "CurrentMaster#2026",
        backup_password: "BackupPass#2026",
      });
      // Pinia store must NEVER contain master_password or backup_password
      expect(JSON.stringify(store.$state)).not.toContain("CurrentMaster#2026");
      expect(JSON.stringify(store.$state)).not.toContain("BackupPass#2026");

      // Re-opening backup subpanel confirms local input was wiped
      await wrapper.find("[data-test=vault-backup-tab-btn]").trigger("click");
      expect((wrapper.find("[data-test=backup-master-input]").element as HTMLInputElement).value).toBe("");
      wrapper.unmount();
    } finally {
      Object.defineProperty(URL, "createObjectURL", { configurable: true, writable: true, value: origCreateObjectURL });
      Object.defineProperty(URL, "revokeObjectURL", { configurable: true, writable: true, value: origRevokeObjectURL });
    }
  });

  it("Q2: prompts for master_password modal when enabling Windows DPAPI, sends no master_password when disabling, and wipes password after close", async () => {
    const patchBodies: Record<string, unknown>[] = [];
    let dpapiState = false;

    vi.spyOn(globalThis, "fetch").mockImplementation(async (input, init) => {
      const url = String(input);
      if (url.includes("/api/local/capabilities")) return jsonRes(fullCapabilities());
      if (url.includes("/api/local/session-host/ticket")) {
        return jsonRes({ ticket: "t-q2", expires_in: 30, host_url: "http://127.0.0.1:19876", contract_version: 1, reload_required: false });
      }
      if (url.includes("/api/host/auth/exchange")) return jsonRes({ session_token: "hs-q2" });
      if (url.includes("/api/host/vault/status")) {
        return jsonRes({ state: "unlocked", idle_remaining_seconds: 600, dpapi_enabled: dpapiState, backup_exported: true });
      }
      if (url.includes("/api/host/vault/sets")) return jsonRes([]);
      if (url.includes("/api/host/vault/settings") && init?.method === "PATCH") {
        const body = JSON.parse(String(init.body ?? "{}"));
        patchBodies.push(body);
        dpapiState = Boolean(body.dpapi_enabled);
        return jsonRes({ state: "unlocked", idle_remaining_seconds: 600, dpapi_enabled: dpapiState, backup_exported: true });
      }
      return jsonRes({});
    });

    const store = useMonitorStore();
    const wrapper = mount(CredentialPanel, {
      props: { open: true, assetId: "asset-1", assetName: "核心交换机" },
      attachTo: document.body,
    });
    await flushPromises();

    await wrapper.find("[data-test=vault-settings-tab-btn]").trigger("click");
    // Toggle DPAPI OFF -> ON: must NOT PATCH immediately; opens modal dialog requiring master_password
    await wrapper.find("[data-test=dpapi-switch]").trigger("click");
    await flushPromises();
    expect(patchBodies).toHaveLength(0);

    const body = new DOMWrapper(document.body);
    expect(body.find("[data-test=dpapi-master-input]").exists()).toBe(true);
    await body.find("[data-test=dpapi-master-input]").setValue("MasterForDpapi#2026");
    await body.find("[data-test=dpapi-confirm-form]").trigger("submit");
    await flushPromises();

    expect(patchBodies).toEqual([{ dpapi_enabled: true, master_password: "MasterForDpapi#2026" }]);
    expect(JSON.stringify(store.$state)).not.toContain("MasterForDpapi#2026");

    // Toggle DPAPI ON -> OFF: sends { dpapi_enabled: false } directly with NO master_password
    await wrapper.find("[data-test=dpapi-switch]").trigger("click");
    await flushPromises();
    expect(patchBodies).toHaveLength(2);
    expect(patchBodies[1]).toEqual({ dpapi_enabled: false });
    expect("master_password" in patchBodies[1]).toBe(false);

    // Re-open DPAPI enable dialog to verify local password ref was wiped
    await wrapper.find("[data-test=dpapi-switch]").trigger("click");
    await flushPromises();
    expect((body.find("[data-test=dpapi-master-input]").element as HTMLInputElement).value).toBe("");
    wrapper.unmount();
  });
});

describe("V4.4 Phase 1 Wave 4R — QA Defect Fixes (DEF-01 through DEF-10)", () => {
  it("DEF-01: sends strictly {endpoint_id, asset_id} to /launcher/open (never target_key/protocol), resolves endpoint_id in AlertsView, and falls back to /system/launch-client only when no endpoint exists", async () => {
    const launcherCalls: Record<string, unknown>[] = [];
    const legacyCalls: Record<string, unknown>[] = [];

    vi.spyOn(globalThis, "fetch").mockImplementation(async (input, init) => {
      const url = String(input);
      if (url.includes("/api/local/capabilities")) return jsonRes(fullCapabilities());
      if (url.includes("/api/local/ledger/assets/ast-alert-1")) {
        return jsonRes({
          asset: {
            asset_id: "ast-alert-1",
            revision: 1,
            name: "核心防火墙",
            mgmt_ip: "10.0.0.1",
            endpoints: [{ endpoint_id: "ep-alert-1", kind: "web", scheme: "https", host: "10.0.0.1", port: 8443, is_primary: 1 }],
          },
        });
      }
      if (url.includes("/api/local/ledger/assets")) {
        return jsonRes({ total: 0, items: [] });
      }
      if (url.includes("/api/local/launcher/open")) {
        launcherCalls.push(JSON.parse(String(init?.body ?? "{}")));
        return jsonRes({ mode: "external", message: "已打开" });
      }
      if (url.includes("/api/local/system/launch-client")) {
        legacyCalls.push(JSON.parse(String(init?.body ?? "{}")));
        return jsonRes({ ok: true, message: "旧接口已打开" });
      }
      if (url.includes("/data/incidents")) {
        return jsonRes({
          total_incidents: 1,
          incidents: [
            {
              incident_key: "inc-1",
              target_key: "fw|10.0.0.1|http",
              asset_id: "ast-alert-1",
              name: "核心防火墙",
              address: "10.0.0.1:8443",
              check_type: "http",
              started_at: "2026-12-29T10:25:00",
              recovered_at: null,
              duration_minutes: null,
              error_msg: "超时",
              resolution: "",
            },
          ],
        });
      }
      return jsonRes({});
    });

    // Direct call with extra caller fields must strictly whitelist { endpoint_id, asset_id }
    await launchExternalClient({
      endpoint_id: "ep-direct-1",
      asset_id: "ast-direct-1",
      target_key: "should|be|stripped",
      protocol: "HTTPS",
      deviceName: "测试设备",
    });
    expect(launcherCalls).toHaveLength(1);
    expect(launcherCalls[0]).toEqual({ endpoint_id: "ep-direct-1", asset_id: "ast-direct-1" });
    expect("target_key" in launcherCalls[0]).toBe(false);
    expect("protocol" in launcherCalls[0]).toBe(false);

    // AlertsView resolves endpoint_id via /api/local/ledger/assets/{asset_id}
    const store = useMonitorStore();
    store.targets = [makeTarget({ key: "fw|10.0.0.1|http", asset_id: "ast-alert-1", name: "核心防火墙", status: "down", error_msg: "ICMP 超时" })];
    const alertsWrapper = mount(AlertsView);
    await flushPromises();
    await alertsWrapper.find("[data-test=alert-launch-btn]").trigger("click");
    await flushPromises();
    expect(launcherCalls).toHaveLength(2);
    expect(launcherCalls[1]).toEqual({ endpoint_id: "ep-alert-1", asset_id: "ast-alert-1" });
    alertsWrapper.unmount();

    // Target with NO ledger endpoint_id must NOT hit /launcher/open; falls back to /system/launch-client
    await launchExternalClient({
      target_key: "legacy-only|10.9.9.9|snmp",
      address: "10.9.9.9",
      protocol: "SSH",
      deviceName: "无台账交换机",
    });
    expect(launcherCalls).toHaveLength(2);
    expect(legacyCalls).toHaveLength(1);
    expect(legacyCalls[0]).toEqual({ kind: "ssh", target_key: "legacy-only|10.9.9.9|snmp" });
  });

  it("DEF-02: safely extracts Windows platform when capabilities.platform is an object and enables DPAPI Q2 modal", async () => {
    vi.spyOn(globalThis, "fetch").mockImplementation(async (input) => {
      const url = String(input);
      if (url.includes("/api/local/capabilities")) {
        return jsonRes({
          ...fullCapabilities(),
          platform: { os: "windows", distro: "windows", arch: "x86_64", session: "windows", shell: "webview2" },
        });
      }
      if (url.includes("/api/local/session-host/ticket")) {
        return jsonRes({ ticket: "t-win", expires_in: 30, host_url: "http://127.0.0.1:19876", contract_version: 1, reload_required: false });
      }
      if (url.includes("/api/host/auth/exchange")) return jsonRes({ session_token: "hs-win" });
      if (url.includes("/api/host/vault/status")) {
        return jsonRes({ state: "unlocked", idle_remaining_seconds: 600, dpapi_enabled: false, backup_exported: true });
      }
      if (url.includes("/api/host/vault/sets")) return jsonRes([]);
      return jsonRes({});
    });

    const wrapper = mount(CredentialPanel, {
      props: { open: true, assetId: "ast-win-1", assetName: "核心交换机" },
      attachTo: document.body,
    });
    await flushPromises();

    await wrapper.find("[data-test=vault-settings-tab-btn]").trigger("click");
    const dpapiSwitch = wrapper.find("[data-test=dpapi-switch]");
    expect(dpapiSwitch.exists()).toBe(true);
    expect(dpapiSwitch.attributes("disabled")).toBeUndefined();

    await dpapiSwitch.trigger("click");
    await flushPromises();
    const body = new DOMWrapper(document.body);
    expect(body.find("[data-test=dpapi-master-input]").exists()).toBe(true);
    wrapper.unmount();
  });

  it("DEF-03: Ctrl+K QuickSearchModal loads pure ledger devices (not in monitor targets) and launches with endpoint_id", async () => {
    const launcherCalls: Record<string, unknown>[] = [];
    vi.spyOn(globalThis, "fetch").mockImplementation(async (input, init) => {
      const url = String(input);
      if (url.includes("/api/local/ledger/assets")) {
        return jsonRes({
          total: 2,
          items: [
            {
              asset_id: "ast-pure-500",
              revision: 1,
              name: "合成台账设备-0500",
              group_name: "核心区",
              mgmt_ip: "10.50.0.5",
              endpoints: [{ endpoint_id: "ep-pure-500", kind: "web", scheme: "https", host: "10.50.0.5", port: 8443, is_primary: 1 }],
            },
            {
              asset_id: "ast-excel-fw",
              revision: 1,
              name: "边界导入防火墙",
              group_name: "边界区",
              mgmt_ip: "10.60.0.1",
              endpoints: [{ endpoint_id: "ep-excel-fw", kind: "web", scheme: "https", host: "10.60.0.1", port: 443, is_primary: 1 }],
            },
          ],
        });
      }
      if (url.includes("/api/local/launcher/open")) {
        launcherCalls.push(JSON.parse(String(init?.body ?? "{}")));
        return jsonRes({ mode: "external" });
      }
      return jsonRes({});
    });

    // Monitor store has ZERO targets; both devices exist solely in ledger
    const store = useMonitorStore();
    store.targets = [];

    const wrapper = mount(QuickSearchModal, { props: { open: false }, attachTo: document.body });
    window.dispatchEvent(new KeyboardEvent("keydown", { key: "k", ctrlKey: true }));
    await flushPromises();

    const body = new DOMWrapper(document.body);
    await body.find("[data-test=quick-search-input]").setValue("合成台账设备-0500");
    await flushPromises();
    expect(body.find("[data-test=quick-search-modal]").text()).toContain("合成台账设备-0500");

    await body.find("[data-test=quick-search-modal]").trigger("keydown", { key: "Enter" });
    await flushPromises();
    expect(launcherCalls).toEqual([{ endpoint_id: "ep-pure-500", asset_id: "ast-pure-500" }]);
    wrapper.unmount();
  });

  it("DEF-05 & DEF-10: paginates all ledger pages via next_cursor (>1000 assets), aligns SidebarNav badge, and polishes readonly/NOC UI", async () => {
    const page1: LedgerAsset[] = Array.from({ length: 1000 }, (_, i) => ({
      asset_id: `ast-${i + 1}`,
      revision: 1,
      name: `合成台账设备-${String(i + 1).padStart(4, "0")}`,
      mgmt_ip: `10.1.${Math.floor(i / 250)}.${(i % 250) + 1}`,
      endpoints: [],
    }));
    const page2: LedgerAsset[] = Array.from({ length: 10 }, (_, i) => ({
      asset_id: `ast-${1001 + i}`,
      revision: 1,
      name: `合成台账设备-${1001 + i}`,
      mgmt_ip: `10.2.0.${i + 1}`,
      endpoints: [],
    }));

    const fetchedUrls: string[] = [];
    vi.spyOn(globalThis, "fetch").mockImplementation(async (input) => {
      const url = String(input);
      if (url.includes("/api/local/capabilities")) return jsonRes(fullCapabilities());
      if (url.includes("/api/local/ledger/assets")) {
        fetchedUrls.push(url);
        if (url.includes("cursor=page-2")) {
          return jsonRes({ items: page2, next_cursor: null, total: 1010 });
        }
        return jsonRes({ items: page1, next_cursor: "page-2", total: 1010 });
      }
      if (url.includes("/api/local/session-host/ticket")) {
        return jsonRes({ detail: { code: "HOST_NOT_RUNNING" } }, 503);
      }
      return jsonRes({});
    });

    const targetsWrapper = mount(TargetsView);
    await flushPromises();

    expect(fetchedUrls).toHaveLength(2);
    expect(targetsWrapper.text()).toContain("共 1010 条");
    await targetsWrapper.find(".targets-search-input").setValue("合成台账设备-1010");
    await flushPromises();
    expect(targetsWrapper.text()).toContain("合成台账设备-1010");
    targetsWrapper.unmount();

    // SidebarNav badge aligns with ledger total (1010) even when store.targets has fewer items
    const router = createRouter({ history: createMemoryHistory(), routes });
    await router.push("/targets");
    await router.isReady();
    const navWrapper = mount(SidebarNav, { global: { plugins: [router] } });
    const assetNavItem = navWrapper.findAll(".nav-item").find((b) => b.text().includes("设备资产"))!;
    expect(assetNavItem.text()).toContain("1010");
    navWrapper.unmount();

    // DEF-10: NocWallView renders inline radar SVG in brand-icon
    const nocWrapper = mount(NocWallView, { props: { readonlyMode: true } });
    expect(nocWrapper.find(".brand-icon svg").exists()).toBe(true);
    nocWrapper.unmount();

    // DEF-10: TargetsView readonly subtitle omits external login & dual-password wording
    setMode("readonly");
    const roTargets = mount(TargetsView);
    await flushPromises();
    const subtitle = roTargets.find(".page-subtitle").text();
    expect(subtitle).not.toContain("一键外部登录");
    expect(subtitle).not.toContain("双密码凭据");
    roTargets.unmount();
  });

  it("DEF-06 & DEF-08: saving a credential slot shows slot name in toast and immediately updates TargetsView dual-password status badge", async () => {
    const savedSets: Record<string, unknown[]> = {};
    vi.spyOn(globalThis, "fetch").mockImplementation(async (input, init) => {
      const url = String(input);
      if (url.includes("/api/local/capabilities")) return jsonRes(fullCapabilities());
      if (url.includes("/api/local/ledger/assets")) {
        return jsonRes({
          total: 1,
          items: [
            {
              asset_id: "ast-cred-1",
              revision: 1,
              name: "核心防火墙-凭据同步",
              mgmt_ip: "10.88.0.1",
              endpoints: [{ endpoint_id: "ep-cred-1", kind: "web", scheme: "https", host: "10.88.0.1", port: 443, is_primary: 1 }],
            },
          ],
        });
      }
      if (url.includes("/api/local/session-host/ticket")) {
        return jsonRes({ ticket: "t-sync", expires_in: 30, host_url: "http://127.0.0.1:19876", contract_version: 1, reload_required: false });
      }
      if (url.includes("/api/host/auth/exchange")) return jsonRes({ session_token: "hs-sync" });
      if (url.includes("/api/host/vault/status")) {
        return jsonRes({ state: "unlocked", idle_remaining_seconds: 600, dpapi_enabled: false, backup_exported: true });
      }
      if (url.includes("/api/host/vault/sets/") && url.includes("/slots/A") && init?.method === "PUT") {
        const meta = {
          set_id: "set-ast-cred-1",
          asset_id: "ast-cred-1",
          username: "netadmin",
          active_slot: "A",
          slot_a: { has_value: true, changed_at: "2026-12-29T12:00:00Z" },
          slot_b: { has_value: false },
        };
        savedSets["ast-cred-1"] = [meta];
        return jsonRes(meta);
      }
      if (url.includes("/api/host/vault/sets")) {
        return jsonRes(savedSets["ast-cred-1"] ?? []);
      }
      return jsonRes({});
    });

    const wrapper = mount(TargetsView);
    await flushPromises();

    // Initially shows "未配置"
    const pill = () => wrapper.find("[data-test=cred-pill-ast-cred-1]");
    expect(pill().text()).toContain("未配置");

    // Open credential panel for ast-cred-1 and save Slot A
    await pill().trigger("click");
    await flushPromises();
    const addABtn = wrapper.findAll("button").find((b) => b.text().includes("录入密码槽 A"))!;
    await addABtn.trigger("click");
    await flushPromises();

    const editor = wrapper.find("[data-test=slot-editor]");
    const inputs = editor.findAll("input");
    await inputs[0].setValue("netadmin");
    await inputs[1].setValue("StrongSlotA#2026");
    await editor.find("form").trigger("submit");
    await flushPromises();

    // DEF-08: Toast must contain the exact slot name "槽位 A"
    expect(toastState.message).toBe("已保存槽位 A 凭据");
    // DEF-06: Table row dual-password badge immediately updates from "未配置" to "槽位 A 有效"
    expect(pill().text()).toContain("槽位 A 有效");
    wrapper.unmount();
  });
});
