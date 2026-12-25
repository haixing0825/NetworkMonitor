import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { flushPromises, mount } from "@vue/test-utils";
import { createPinia, setActivePinia } from "pinia";
import { createMemoryHistory, createRouter } from "vue-router";
import HealthView from "../views/HealthView.vue";
import SidebarNav from "../components/layout/SidebarNav.vue";
import TargetsView from "../views/TargetsView.vue";
import TargetDetailSheet from "../components/targets/TargetDetailSheet.vue";
import NocWallView from "../views/NocWallView.vue";
import TargetEditSheet from "../components/targets/TargetEditSheet.vue";
import { installGuards, routes } from "../router";
import { useMonitorStore } from "../stores/monitor";
import type { PlatformHealth, TargetRow } from "../types/monitor";

const setMode = (mode?: string) => { (window as { __NM_MODE__?: string }).__NM_MODE__ = mode; };

function jsonResponse(body: unknown, status = 200): Response {
  return new Response(JSON.stringify(body), { status, headers: { "content-type": "application/json" } });
}

function health(over: Partial<PlatformHealth> = {}): PlatformHealth {
  return {
    scheduler: { heartbeat_at: "2026-12-21 10:00:00", heartbeat_age_s: 3.2, in_flight: 1, due_backlog: 0 },
    last_success_at: "2026-12-21 09:59:50",
    storage_errors: { count: 0, last: null },
    disk: { path: "/data", free_bytes: 5 * 1024 ** 3, total_bytes: 20 * 1024 ** 3 },
    latest_backup: { path: "/b/1.zip", created_at: "2026-12-20 03:00:00", app_version: "4.2.0" },
    notifications: { count_24h: 0, last: null },
    collection: {
      by_kind: { ok: 3, timeout: 1, refused: 0, dns_fail: 2, tool_missing: 0, permission: 0, internal: 0 },
      stale: 0,
      unknown_checks: [{ name: "oa", check_type: "ping", error_kind: "dns_fail", label: "域名解析失败", hint: "本机无法解析该域名" }],
    },
    platform_events: { open: [{ rule_key: "dns", title: "本机 DNS 异常", affected: ["oa"], open_notified: true }], recent: [] },
    ...over,
  };
}

const T = (over: Partial<TargetRow>): TargetRow => ({ key: over.name ?? "k", name: "n", address: "10.0.0.1", check_type: "ping", status: "up", group: "默认", ...over });

beforeEach(() => { setActivePinia(createPinia()); setMode(undefined); });
afterEach(() => { vi.restoreAllMocks(); vi.useRealTimers(); vi.unstubAllGlobals(); setMode(undefined); });

describe("health view", () => {
  it("renders every health section from the API payload", async () => {
    vi.spyOn(globalThis, "fetch").mockResolvedValue(jsonResponse(health()));
    const wrapper = mount(HealthView);
    await flushPromises();
    const text = wrapper.text();
    for (const title of ["调度心跳", "积压", "最后成功采集", "存储错误", "磁盘余量", "最近可用备份", "通知失败"]) expect(text).toContain(title);
    expect(text).toContain("5.0 GB / 20.0 GB");
    expect(text).toContain("3 秒前");
    expect(text).not.toContain("调度可能已停滞");
    for (const label of ["正常", "无响应", "拒绝或不可达", "域名解析失败", "缺少系统命令", "权限不足", "采集异常"]) expect(text).toContain(label);
  });

  it("shows a full disk, lost results and how the cleanup went", async () => {
    const disk = { path: "/data", free_bytes: 0.3 * 1024 ** 3, total_bytes: 20 * 1024 ** 3, level: "protect" as const, warn_below: 2 * 1024 ** 3, protect_below: 1,
      lost: { since: "2026-12-25T10:00:00", count: 180 },
      cleanup: { started: "2026-12-25T09:00:00", finished: "2026-12-25T09:01:00", cutoff: "x", removed: 5000, complete: false, error: "" } };
    const fetch = vi.spyOn(globalThis, "fetch").mockResolvedValue(jsonResponse(health({ disk })));
    let wrapper = mount(HealthView);
    await flushPromises();
    expect(wrapper.find("[data-test=disk]").classes()).toContain("bad");
    expect(wrapper.text()).toContain("已进入保护");
    expect(wrapper.text()).toContain("低于 2.0 GB 时预警");
    expect(wrapper.find("[data-test=lost]").text()).toBe("180");
    expect(wrapper.find("[data-test=cleanup]").text()).toBe("2026-12-25 09:01:00 · 删除 5000 条 · 未完成");
    expect(wrapper.text()).toContain("下次启动后继续");
    fetch.mockResolvedValue(jsonResponse(health({ disk: { ...disk, level: "ok", lost: null, cleanup: { ...disk.cleanup, finished: "" } } })));
    wrapper = mount(HealthView);
    await flushPromises();
    expect(wrapper.find("[data-test=disk]").classes()).not.toContain("bad");
    expect(wrapper.find("[data-test=lost]").exists()).toBe(false);
    expect(wrapper.find("[data-test=cleanup]").text()).toBe("清理中");
  });

  it("flags a stalled heartbeat and a due backlog", async () => {
    vi.spyOn(globalThis, "fetch").mockResolvedValue(jsonResponse(health({
      scheduler: { heartbeat_at: "x", heartbeat_age_s: 75, in_flight: 0, due_backlog: 4 },
      last_success_at: null,
    })));
    const wrapper = mount(HealthView);
    await flushPromises();
    expect(wrapper.text()).toContain("调度可能已停滞");
    expect(wrapper.find("[data-test=backlog]").classes()).toContain("bad");
    expect(wrapper.text()).toContain("7 天内无成功采集");
  });

  it("shows '暂无可用备份' when latest_backup is null", async () => {
    vi.spyOn(globalThis, "fetch").mockResolvedValue(jsonResponse(health({ latest_backup: null })));
    const wrapper = mount(HealthView);
    await flushPromises();
    expect(wrapper.text()).toContain("暂无可用备份");
  });

  it("marks a config-only backup, which restores the config files only", async () => {
    const backup = { path: "/b/2", created_at: "2026-12-21 03:00:00", app_version: "4.2.0" };
    vi.spyOn(globalThis, "fetch").mockResolvedValue(jsonResponse(health({ latest_backup: { ...backup, config_only: true } })));
    const wrapper = mount(HealthView);
    await flushPromises();
    expect(wrapper.text()).toContain("2026-12-21 03:00:00 · 仅配置");
    vi.restoreAllMocks();
    vi.spyOn(globalThis, "fetch").mockResolvedValue(jsonResponse(health({ latest_backup: { ...backup, config_only: false } })));
    const full = mount(HealthView);
    await flushPromises();
    expect(full.text()).toContain("2026-12-21 03:00:00");
    expect(full.text()).not.toContain("仅配置");
  });

  it("does not offer a backup the default restore would refuse", async () => {
    const latest = { path: "/b/2", created_at: "2026-12-21 03:00:00", app_version: "4.2.0", restorable: false, problem: "上次升级使用的备份不存在" };
    vi.spyOn(globalThis, "fetch").mockResolvedValue(jsonResponse(health({ latest_backup: latest })));
    const wrapper = mount(HealthView);
    await flushPromises();
    expect(wrapper.text()).toContain("默认恢复不可用");
    expect(wrapper.text()).toContain("上次升级使用的备份不存在");
    expect(wrapper.text()).not.toContain("2026-12-21 03:00:00");
  });

  it("lists unknown checks with label and hint", async () => {
    vi.spyOn(globalThis, "fetch").mockResolvedValue(jsonResponse(health()));
    const wrapper = mount(HealthView);
    await flushPromises();
    const text = wrapper.find(".unknown-check").element.closest(".nm-group")!.textContent!;
    expect(text).toContain("oa");
    expect(text).toContain("域名解析失败");
    expect(text).toContain("本机无法解析该域名");
  });

  it("polls every 10 s and stops when unmounted", async () => {
    vi.useFakeTimers();
    const spy = vi.spyOn(globalThis, "fetch").mockImplementation(async (input) =>
      jsonResponse(String(input).includes("/notifications") ? { notifications: [] } : health()));
    const polls = () => spy.mock.calls.filter(([url]) => String(url).endsWith("/platform-health")).length;
    const wrapper = mount(HealthView);
    await vi.advanceTimersByTimeAsync(0);
    expect(polls()).toBe(1);
    await vi.advanceTimersByTimeAsync(10_000);
    expect(polls()).toBe(2);
    wrapper.unmount();
    const all = spy.mock.calls.length;
    await vi.advanceTimersByTimeAsync(30_000);
    expect(spy).toHaveBeenCalledTimes(all);
  });

  it("does not stack polls while a request is pending", async () => {
    vi.useFakeTimers();
    const spy = vi.spyOn(globalThis, "fetch").mockImplementation(() => new Promise<Response>(() => {}));
    mount(HealthView);
    await vi.advanceTimersByTimeAsync(30_000);
    expect(spy).toHaveBeenCalledTimes(1);
  });

  it("does not fetch in readonly mode", async () => {
    setMode("readonly");
    const spy = vi.spyOn(globalThis, "fetch").mockResolvedValue(jsonResponse(health()));
    mount(HealthView);
    await flushPromises();
    expect(spy).not.toHaveBeenCalled();
  });

  it("health route is hidden in readonly mode", async () => {
    setMode("readonly");
    const router = installGuards(createRouter({ history: createMemoryHistory(), routes }));
    await router.push("/health");
    expect(router.currentRoute.value.path).toBe("/noc");
    setMode(undefined);
    await router.push("/health");
    expect(router.currentRoute.value.path).toBe("/health");
  });
});

describe("platform event badge", () => {
  it("counts open platform events from the API and refetches on platform_event SSE", async () => {
    const listeners: Record<string, () => void> = {};
    vi.stubGlobal("EventSource", class {
      addEventListener(name: string, fn: () => void) { listeners[name] = fn; }
      close() {}
    });
    let open = 2;
    vi.spyOn(globalThis, "fetch").mockImplementation(async (input) => {
      if (String(input).includes("/platform-health")) {
        return jsonResponse(health({ platform_events: { open: Array.from({ length: open }, (_, i) => ({ rule_key: `r${i}`, title: "t", affected: [], open_notified: false })), recent: [] } }));
      }
      return jsonResponse({ targets: [] });
    });
    const store = useMonitorStore();
    store.start();
    await flushPromises();
    expect(store.openPlatformEventCount).toBe(2);

    const router = createRouter({ history: createMemoryHistory(), routes });
    const wrapper = mount(SidebarNav, { global: { plugins: [router] } });
    const item = () => wrapper.findAll(".nav-item").find((b) => b.text().includes("平台健康"))!;
    expect(item().find(".nav-count").text()).toBe("2");

    open = 1;
    listeners.platform_event();
    await flushPromises();
    expect(item().find(".nav-count").text()).toBe("1");

    open = 0;
    listeners.platform_event();
    await flushPromises();
    expect(item().find(".nav-count").exists()).toBe(false);
    store.stop();
  });
});

describe("error kind hints and baseline", () => {
  it("shows the kind label instead of 未知 for unknown targets, with the hint as tooltip", () => {
    const store = useMonitorStore();
    store.targets = [
      T({ name: "oa", status: "unknown", error_kind: "dns_fail", error_kind_label: "域名解析失败", error_kind_hint: "请检查本机 DNS" }),
      T({ name: "lan", status: "unknown", error_kind: "dns_fail", error_kind_label: "域名解析失败" }), // readonly row: no hint
      T({ name: "blank", status: "unknown", error_kind: "", error_kind_label: "" }),
    ];
    const rows = mount(TargetsView).findAll("tbody tr");
    const byName = (n: string) => rows.find((r) => r.find(".name").text() === n)!;
    expect(byName("oa").text()).toContain("域名解析失败");
    expect(byName("oa").text()).not.toContain("等待结果");
    expect(byName("oa").find("td span[title]").attributes("title")).toBe("请检查本机 DNS");
    expect(byName("lan").text()).toContain("域名解析失败");
    expect(byName("blank").text()).toContain("未知");
  });

  it("baseline checkbox round-trips in the target editor", async () => {
    const calls: { method: string; body: Record<string, unknown> }[] = [];
    vi.spyOn(globalThis, "fetch").mockImplementation(async (input, init) => {
      const method = String(init?.method ?? "GET");
      if (method !== "GET") calls.push({ method, body: JSON.parse(String(init?.body)) });
      if (String(input).includes("/targets/")) return jsonResponse({ target: T({ name: "sw" }) });
      return jsonResponse([]);
    });
    const target = T({ name: "sw", baseline: true });
    mount(TargetEditSheet, { props: { open: true, target }, attachTo: document.body });
    await flushPromises();
    const box = document.body.querySelector<HTMLInputElement>(".baseline input[type=checkbox]")!;
    expect(document.body.textContent).toContain("作为内网基准点");
    expect(document.body.textContent).toContain("至少配置 2 个基准点；全部无响应时暂缓其他设备告警");
    expect(box.checked).toBe(true);
    box.click();
    await flushPromises();
    document.body.querySelector<HTMLFormElement>("#target-edit-form")!.dispatchEvent(new Event("submit"));
    await flushPromises();
    expect(calls.at(-1)).toMatchObject({ method: "PUT", body: { baseline: false } });
  });

  it("shows unknown test-connection results with label and hint", async () => {
    vi.spyOn(globalThis, "fetch").mockImplementation(async (input) => {
      if (String(input).includes("test-connection")) {
        return jsonResponse({ result: { status: "unknown", latency: null, error_msg: "", error_kind: "dns_fail" }, suggested_name: "" });
      }
      return jsonResponse([]);
    });
    mount(TargetEditSheet, { props: { open: true, target: T({ name: "sw", address: "a.example" }) }, attachTo: document.body });
    await flushPromises();
    [...document.body.querySelectorAll("button")].find((b) => b.textContent?.includes("测试连接"))!.click();
    await flushPromises();
    const result = document.body.querySelector(".test-result")!;
    expect(result.textContent).toContain("域名解析失败");
    expect(result.textContent).toContain("这不代表设备故障");
    expect(result.textContent).not.toContain("连接失败");
    expect(result.textContent).not.toContain("连接成功");
  });

  it("falls back to the local hint for readonly rows without one (tooltip)", () => {
    const store = useMonitorStore();
    store.targets = [T({ name: "lan", status: "unknown", error_kind: "dns_fail", error_kind_label: "域名解析失败" })];
    const row = mount(TargetsView).find("tbody tr");
    expect(row.find("td span[title]").attributes("title")).toContain("本机无法解析该域名");
  });

  it("shows 数据过期 for stale rows", () => {
    const store = useMonitorStore();
    store.targets = [T({ name: "old", status: "unknown", error_kind: "", error_kind_label: "数据过期" })];
    expect(mount(TargetsView).find("tbody tr").text()).toContain("数据过期");
  });

  it("detail sheet shows label and hint for an unknown dns_fail row", async () => {
    vi.spyOn(globalThis, "fetch").mockResolvedValue(jsonResponse({ summary: { total: 0, up: 0, down: 0, availability: null, avg_latency: null }, history: [], transitions: [], critical_ports: [], snmp: null }));
    const target = T({ name: "oa", status: "unknown", error_kind: "dns_fail", error_kind_label: "域名解析失败", error_kind_hint: "请检查本机 DNS" });
    mount(TargetDetailSheet, { props: { open: true, readonlyMode: false, target }, attachTo: document.body });
    await flushPromises();
    const facts = document.body.querySelector(".facts")!.textContent!;
    expect(facts).toContain("域名解析失败");
    expect(facts).toContain("请检查本机 DNS");
    expect(facts).not.toContain("等待结果");
  });

  it("NOC wall card shows the kind label with a local-hint tooltip for unknown rows", () => {
    const store = useMonitorStore();
    store.targets = [T({ name: "lan", status: "unknown", error_kind: "dns_fail", error_kind_label: "域名解析失败" })];
    const why = mount(NocWallView, { props: { readonlyMode: true } }).find(".why-unknown");
    expect(why.text()).toBe("域名解析失败");
    expect(why.attributes("title")).toContain("本机无法解析该域名");
  });
});
