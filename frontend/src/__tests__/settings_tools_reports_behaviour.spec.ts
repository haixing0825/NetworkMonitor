import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { flushPromises, mount } from "@vue/test-utils";
import { createPinia, setActivePinia } from "pinia";
import { createMemoryHistory, createRouter } from "vue-router";
import SettingsView from "../views/SettingsView.vue";
import ToolsView from "../views/ToolsView.vue";
import DataReportsView from "../views/DataReportsView.vue";
import { routes } from "../router";
import { toastState } from "../composables/toast";

interface Call { method: string; url: string; body: unknown }
let calls: Call[] = [];

function mockApi(handler: (method: string, url: string) => unknown): void {
  calls = [];
  vi.spyOn(globalThis, "fetch").mockImplementation(async (url, init) => {
    const method = init?.method ?? "GET";
    let body: unknown = null;
    if (init?.body instanceof FormData) body = init.body;
    else if (init?.body) body = JSON.parse(String(init.body));
    calls.push({ method, url: String(url), body });
    return new Response(JSON.stringify(handler(method, String(url)) ?? {}), { status: 200, headers: { "content-type": "application/json" } });
  });
}
const byText = (text: string) => [...document.querySelectorAll("button")].find((b) => b.textContent?.includes(text))!;

beforeEach(() => setActivePinia(createPinia()));
afterEach(() => {
  vi.restoreAllMocks();
  delete (window as { __NM_MODE__?: string }).__NM_MODE__;
});

describe("SettingsView", () => {
  const exposed = { web_dashboard_enabled: true, web_dashboard_host: "0.0.0.0", web_dashboard_password: "", wechat_enabled: true };

  it("refuses to save a passwordless 0.0.0.0 LAN wall and sends nothing", async () => {
    mockApi(() => ({}));
    const wrapper = mount(SettingsView, { props: { initialSettings: exposed } });
    await wrapper.find('[data-testid="save-settings"]').trigger("click");
    await flushPromises();
    expect(wrapper.find('[data-testid="settings-error"]').text()).toContain("必须设置访问密码");
    expect(wrapper.find('[data-stab="lan"]').classes()).toContain("active");
    expect(calls.filter((c) => c.method === "PUT")).toHaveLength(0);
  });

  it("saves once a password is set, sending the whole draft", async () => {
    mockApi((method) => (method === "PUT" ? { settings: { ...exposed, web_dashboard_password: "******" }, warnings: [] } : {}));
    const wrapper = mount(SettingsView, { props: { initialSettings: exposed } });
    await wrapper.find('[data-stab="lan"]').trigger("click");
    await wrapper.find('input[type="password"][autocomplete="new-password"]').setValue("2468");
    await wrapper.find('[data-testid="save-settings"]').trigger("click");
    await flushPromises();
    const put = calls.find((c) => c.method === "PUT")!;
    expect(put.url).toBe("/api/local/settings");
    expect(put.body).toMatchObject({ web_dashboard_host: "0.0.0.0", web_dashboard_password: "2468", wechat_enabled: true });
    expect(wrapper.find('[data-testid="settings-error"]').exists()).toBe(false);
  });

  it("shows each section's settings only in that section", async () => {
    const wrapper = mount(SettingsView, { props: { initialSettings: { failure_threshold: 3, ping_count: 1 } } });
    const sections: Record<string, { has: string; not: string[] }> = {
      notify: { has: "企业微信", not: ["连续失败告警阈值", "Ping 包数量", "开机自动静默启动"] },
      policy: { has: "连续失败告警阈值", not: ["企业微信", "Ping 包数量"] },
      probe: { has: "Ping 包数量", not: ["连续失败告警阈值", "局域网只读大屏"] },
      lan: { has: "局域网只读大屏", not: ["企业微信", "Ping 包数量"] },
      about: { has: "Apache-2.0", not: ["企业微信", "开机自动静默启动"] },
    };
    for (const [tab, rule] of Object.entries(sections)) {
      await wrapper.find(`[data-stab="${tab}"]`).trigger("click");
      expect(wrapper.text()).toContain(rule.has);
      for (const absent of rule.not) expect(wrapper.text(), `${tab} should not show ${absent}`).not.toContain(absent);
    }
  });

  it("quits the background program only after confirmation (works without a tray)", async () => {
    mockApi(() => ({ ok: true, message: "网哨正在退出" }));
    const wrapper = mount(SettingsView, { props: { initialSettings: {} }, attachTo: document.body });
    await wrapper.find('[data-stab="about"]').trigger("click");
    const posts = () => calls.filter((c) => c.method === "POST");
    byText("退出网哨").click();
    await flushPromises();
    expect(posts()).toHaveLength(0);
    expect(document.body.textContent).toContain("后台监控");
    byText("确认退出").click();
    await flushPromises();
    expect(posts()).toMatchObject([{ method: "POST", url: "/api/local/system/quit" }]);
    wrapper.unmount();
  });

  it("sends the unsaved draft with a channel test", async () => {
    mockApi(() => ({ ok: true, message: "测试消息已发送" }));
    const wrapper = mount(SettingsView, { props: { initialSettings: { wechat_enabled: true, wechat_webhook: "" } } });
    await wrapper.find('input[placeholder^="https://qyapi"]').setValue("https://qyapi.weixin.qq.com/x");
    await wrapper.findAll("button").find((b) => b.text() === "测试发送")!.trigger("click");
    await flushPromises();
    expect(calls[0]).toMatchObject({ method: "POST", url: "/api/local/settings/test-channel", body: { channel: "wechat", settings: { wechat_webhook: "https://qyapi.weixin.qq.com/x" } } });
  });
});

describe("ToolsView", () => {
  it("opens the config-backup sheet with credential management when its card is clicked", async () => {
    mockApi(() => []);
    const wrapper = mount(ToolsView, { attachTo: document.body });
    expect(document.querySelector('[role="dialog"]')).toBeNull();
    await wrapper.find('[data-testid="tool-card-backup"]').trigger("click");
    await flushPromises();
    const dialog = document.querySelector('[role="dialog"]')!;
    expect(dialog.textContent).toContain("交换机配置备份与 Diff");
    expect(dialog.textContent).toContain("SSH 凭据模板");
    expect(calls.some((c) => c.url === "/api/local/tools/ssh-credentials")).toBe(true);
  });
});

describe("DataReportsView", () => {
  it("says why an export is refused, and downloads only if it is not", async () => {
    let refused = "磁盘剩余空间不足（400 MB）";
    mockApi((_method, url) => (url.includes("/data/room") ? { refused }
      : { days: 7, total_targets: 0, overall_availability: null, total_incidents: 0, incidents: [] }));
    const started: string[] = [];
    vi.spyOn(HTMLAnchorElement.prototype, "click").mockImplementation(function (this: HTMLAnchorElement) { started.push(this.href); });
    const wrapper = mount(DataReportsView, { attachTo: document.body });
    await flushPromises();
    const link = wrapper.findAll("a[download]").find((a) => a.attributes("href")!.includes("export-history"))!;
    await link.trigger("click");
    await flushPromises();
    expect(calls.at(-1)!.url).toBe("/api/local/data/room?file=history");
    expect(toastState.message).toContain("400 MB");
    expect(started).toEqual([]);
    refused = "";
    await link.trigger("click");
    await flushPromises();
    expect(started).toHaveLength(1);
    expect(started[0]).toContain("/api/local/data/export-history.csv");
    wrapper.unmount();
  });

  const incident = { incident_key: "核心|10.0.0.1|ping|2026-12-08T10:00:00", target_key: "核心|10.0.0.1|ping", name: "核心交换机", address: "10.0.0.1", check_type: "PING", started_at: "2026-12-08T10:00:00", recovered_at: "2026-12-08T10:42:00", duration_minutes: 42, error_msg: "超时", resolution: "" };

  it("lists incidents for the chosen period and saves a review conclusion", async () => {
    mockApi((method) => (method === "PUT" ? { conclusion: "更换光模块" } : { days: 7, total_targets: 3, overall_availability: 99.5, total_incidents: 1, incidents: [incident] }));
    const wrapper = mount(DataReportsView, { attachTo: document.body });
    await flushPromises();
    expect(calls[0].url).toBe("/api/local/data/incidents?days=7");
    expect(wrapper.find('[data-testid="incident-table"]').text()).toContain("42 分钟");
    await wrapper.findAll("button").find((b) => b.text() === "填写复盘")!.trigger("click");
    await flushPromises();
    const textarea = document.querySelector<HTMLTextAreaElement>('textarea[aria-label="复盘结论"]')!;
    textarea.value = "更换光模块";
    textarea.dispatchEvent(new Event("input"));
    byText("保存").click();
    await flushPromises();
    const put = calls.find((c) => c.method === "PUT")!;
    expect(put.url).toBe(`/api/local/data/incidents/${encodeURIComponent(incident.incident_key)}/review`);
    expect(put.body).toEqual({ conclusion: "更换光模块" });
    expect(wrapper.text()).toContain("更换光模块");
  });

  it("previews a config bundle with dry_run before restoring it", async () => {
    mockApi((method, url) => (url.includes("config-bundle/import") ? { targets: 12, applied: !url.includes("dry_run=true"), warnings: [] } : { incidents: [] }));
    const wrapper = mount(DataReportsView, { attachTo: document.body });
    await flushPromises();
    const input = wrapper.find<HTMLInputElement>('[data-testid="bundle-input"]');
    Object.defineProperty(input.element, "files", { value: [new File(["zip"], "backup.zip", { type: "application/zip" })], configurable: true });
    await input.trigger("change");
    await flushPromises();
    const imports = () => calls.filter((c) => c.url.includes("config-bundle/import"));
    expect(imports().map((c) => c.url)).toEqual(["/api/local/data/config-bundle/import?dry_run=true"]);
    expect(document.body.textContent).toContain("12 个监控目标");
    byText("确认恢复").click();
    await flushPromises();
    expect(imports().map((c) => c.url)).toEqual(["/api/local/data/config-bundle/import?dry_run=true", "/api/local/data/config-bundle/import?dry_run=false"]);
  });

  it("links every export to a same-origin download", async () => {
    mockApi(() => ({ incidents: [] }));
    const wrapper = mount(DataReportsView);
    await flushPromises();
    const hrefs = wrapper.findAll("a[download]").map((a) => a.attributes("href"));
    expect(hrefs).toEqual([
      "/api/local/data/ops-report.html?days=7",
      "/api/local/data/export-history.csv",
      "/api/local/data/export-availability.csv?days=7",
      "/api/local/data/export-today-inspection.csv",
      "/api/local/data/export-assets.csv",
      "/api/local/data/config-bundle.zip",
      "/api/local/data/config-bundle.zip?redacted=true",
    ]);
  });
});

describe("router", () => {
  it("keeps the LAN read-only page away from local-only management routes", async () => {
    (window as { __NM_MODE__?: string }).__NM_MODE__ = "readonly";
    const { installGuards } = await import("../router");
    const router = createRouter({ history: createMemoryHistory(), routes });
    installGuards(router);
    for (const path of ["/settings", "/tools", "/data"]) {
      await router.push(path);
      expect(router.currentRoute.value.path, path).toBe("/noc");
    }
  });
});

describe("NetworkDiagSheet", () => {
  it("accepts its own default port-test timeout (browser validation would block submit)", async () => {
    const { default: NetworkDiagSheet } = await import("../components/tools/NetworkDiagSheet.vue");
    mockApi(() => ({ host: "10.0.0.1", results: [{ port: 22, status: "open", latency: 1.2, error_msg: "" }] }));
    mount(NetworkDiagSheet, { props: { open: true }, attachTo: document.body });
    await flushPromises();
    const form = document.querySelector<HTMLFormElement>("form.row-ports")!;
    expect([...form.querySelectorAll("input")].filter((i) => !i.checkValidity()).map((i) => i.value)).toEqual([]);
  });
});

describe("startup view", () => {
  it("opens the wall or the workbench at / according to the daemon's startup_view", async () => {
    for (const [startup, expected] of [["noc", "/noc"], ["targets", "/targets"], [undefined, "/targets"]] as const) {
      (window as { __NM_STARTUP__?: string }).__NM_STARTUP__ = startup;
      const router = createRouter({ history: createMemoryHistory(), routes });
      await router.push("/");
      expect(router.currentRoute.value.path, String(startup)).toBe(expected);
    }
    delete (window as { __NM_STARTUP__?: string }).__NM_STARTUP__;
  });
});
