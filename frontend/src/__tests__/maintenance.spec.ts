import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { DOMWrapper, flushPromises, mount } from "@vue/test-utils";
import { createPinia, setActivePinia } from "pinia";
import MaintenanceWindowList from "../components/maintenance/MaintenanceWindowList.vue";
import MaintenanceWindowSheet from "../components/maintenance/MaintenanceWindowSheet.vue";
import LanPlatformEvents from "../components/health/LanPlatformEvents.vue";
import NotificationList from "../components/health/NotificationList.vue";
import NocWallView from "../views/NocWallView.vue";
import TargetsView from "../views/TargetsView.vue";
import { useMonitorStore } from "../stores/monitor";
import type { MaintenanceWindow, TargetRow } from "../types/monitor";
import { formBody, formProblem, fromLocalInput, maintenanceText, muteResult, toLocalInput, windowTimes, type WindowForm } from "../utils/maintenance";

const NOW = new Date(2026, 11, 23, 20, 0);
const utc = (...at: [number, number, number, number, number]) => new Date(...at).toISOString().replace(".000Z", "Z");
const T = (over: Partial<TargetRow> = {}): TargetRow => ({ key: "SW|10.0.0.1|ping", name: "SW", address: "10.0.0.1", check_type: "ping", status: "up", group: "默认", ...over });
const W = (over: Partial<MaintenanceWindow> = {}): MaintenanceWindow => ({
  id: "w1", scope: "group", ref: "机房", ref_label: "机房", start_utc: utc(2026, 11, 23, 22, 0), end_utc: utc(2026, 11, 24, 2, 0),
  repeat: "once", days: [], until_utc: null, note: "", quick: false, active: false, next_start: utc(2026, 11, 23, 22, 0), matched: 2, ...over });
const form = (over: Partial<WindowForm> = {}): WindowForm => ({ scope: "global", ref: "", start: "2026-12-23T22:00", end: "2026-12-24T02:00", repeat: "once", days: [], until: "", note: "", ...over });
const answer = (body: unknown, status = 200) => new Response(JSON.stringify(body), { status, headers: { "content-type": "application/json" } });
const setMode = (mode?: string) => { (window as unknown as { __NM_MODE__?: string }).__NM_MODE__ = mode; };
const page = () => new DOMWrapper(document.body);

type Call = { method: string; path: string; body: Record<string, unknown> | null };
function mockApi(reply: (call: Call) => unknown): Call[] {
  const calls: Call[] = [];
  vi.spyOn(globalThis, "fetch").mockImplementation(async (input, init) => {
    const call = { method: init?.method ?? "GET", path: decodeURIComponent(String(input)), body: init?.body ? JSON.parse(String(init.body)) : null };
    calls.push(call);
    const body = reply(call);
    return body instanceof Response ? body : answer(body);
  });
  return calls;
}

beforeEach(() => setActivePinia(createPinia()));
afterEach(() => { vi.restoreAllMocks(); setMode(undefined); });

describe("maintenance times", () => {
  it("shows and reads local time, and sends UTC", () => {
    const sent = fromLocalInput("2026-12-23T22:00")!;
    expect(sent).toBe(utc(2026, 11, 23, 22, 0));
    expect(sent).toMatch(/^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ$/);
    expect(toLocalInput(sent)).toBe("2026-12-23T22:00");
    expect([fromLocalInput(""), fromLocalInput("x"), toLocalInput(null), toLocalInput("x")]).toEqual([null, null, "", ""]);
  });

  it("says until when, with the date if it is not today, and why", () => {
    const text = (until: string | null, scope: "target" | "group" = "target") => maintenanceText({ until, scope, label: "分组「机房」" }, NOW);
    expect(text(utc(2026, 11, 23, 22, 5))).toBe("维护中 · 至 22:05");
    expect(text(utc(2026, 11, 24, 2, 0))).toBe("维护中 · 至 12-24 02:00");
    expect(text(utc(2027, 0, 1, 2, 0))).toBe("维护中 · 至 2027-01-01 02:00");
    expect(text(null)).toBe("长期维护");
    expect(text(utc(2026, 11, 23, 22, 5), "group")).toBe("维护中 · 至 22:05（分组「机房」）");
    expect(maintenanceText(null)).toBe("");
  });

  it("describes repeating windows", () => {
    expect(windowTimes(W(), NOW)).toBe("22:00 至 12-24 02:00");
    expect(windowTimes(W({ repeat: "daily" }), NOW)).toBe("每天 22:00–次日 02:00");
    expect(windowTimes(W({ repeat: "weekly", days: [5, 6], until_utc: utc(2027, 0, 31, 0, 0) }), NOW))
      .toBe("每周六、周日 22:00–次日 02:00，重复到 2027-01-31 00:00");
  });

  it("checks the form before sending", () => {
    expect(formProblem(form())).toBe("");
    const cases: [Partial<WindowForm>, string][] = [
      [{ scope: "target" }, "设备"], [{ scope: "group" }, "分组"], [{ start: "" }, "开始和结束"], [{ end: "2026-12-23T22:00" }, "晚于"],
      [{ repeat: "daily", end: "2026-12-24T22:00" }, "24 小时"], [{ repeat: "weekly", days: [1], end: "2026-12-30T22:00" }, "7 天"],
      [{ repeat: "weekly" }, "日期"], [{ repeat: "daily", until: "2026-12-23T21:00" }, "重复截止"],
    ];
    for (const [over, text] of cases) expect(formProblem(form(over))).toContain(text);
    expect(formBody(form({ ref: "x", days: [3], until: "2027-01-01T00:00" }))).toMatchObject({ ref: "", days: [], until_utc: null });
    expect(formBody(form({ repeat: "weekly", days: [3, 1] })).days).toEqual([1, 3]);
  });

  it("tells when a device stays in maintenance after unmuting", () => {
    const row = T({ maintenance: { until: null, scope: "group", label: "分组「机房」" } });
    expect(muteResult(row, true, "已取消静默")).toContain("仍在长期维护（分组「机房」）");
    expect(muteResult(row, false, "已静默 30 分钟")).toBe("已静默 30 分钟");
    expect(muteResult(T(), true, "已取消静默")).toBe("已取消静默");
  });
});

describe("maintenance windows", () => {
  it("say when nothing matches", async () => {
    mockApi(() => ({ windows: [W({ active: true, matched: 0 }), W({ id: "w2", scope: "global", ref: "", active: true, matched: 0 })], problems: [] }));
    const wrapper = mount(MaintenanceWindowList);
    await flushPromises();
    for (const row of wrapper.findAll("[data-test=window]")) {
      expect(row.text()).toContain("匹配 0 台设备");
      expect(row.text()).not.toContain("维护中");
      expect(row.text()).toContain("无匹配设备");
    }
    wrapper.unmount();
  });
  it("lists, and deletes only after asking", async () => {
    const calls = mockApi(({ method }) => (method === "GET" ? { windows: [W({ active: true, note: "割接" }), W({ id: "w2", scope: "target", ref_label: "旧SW", matched: 0, next_start: null })], problems: ["第 3 个：坏"] } : { windows: [] }));
    const wrapper = mount(MaintenanceWindowList, { attachTo: document.body });
    await flushPromises();
    const rows = wrapper.findAll("[data-test=window]").map((r) => r.text());
    expect(rows[0]).toContain("分组「机房」");
    expect(rows[0]).toContain("割接");
    expect(rows[0]).toContain("维护中");
    expect(rows[1]).toContain("旧SW（设备已不存在）");
    expect(rows[1]).toContain("已结束");
    expect(wrapper.text()).toContain("第 3 个：坏");
    await wrapper.findAll("button").find((b) => b.text() === "删除")!.trigger("click");
    await flushPromises();
    expect(calls.some((c) => c.method === "DELETE")).toBe(false);
    expect(page().text()).toContain("正在进行的维护会立即结束");
    await page().findAll(".nm-dialog button").find((b) => b.text() === "删除")!.trigger("click");
    await flushPromises();
    expect(calls.find((c) => c.method === "DELETE")!.path).toContain("/maintenance-windows/w1");
    expect(wrapper.text()).toContain("暂无维护窗口");
  });

  it("adds a window for a device, and keeps the form open with the reason when it is refused", async () => {
    useMonitorStore().targets = [T()];
    let refuse = true;
    const calls = mockApi(({ method }) => (method !== "POST" ? {} : refuse ? answer({ detail: "维护窗口过多" }, 400) : { windows: [W()] }));
    const wrapper = mount(MaintenanceWindowSheet, { props: { open: true, targetKey: T().key }, attachTo: document.body });
    await flushPromises();
    expect((page().find("[data-test=window-target]").element as HTMLSelectElement).value).toBe(T().key);
    await page().find("[data-test=window-end]").setValue("2000-01-01T00:00");
    await page().find("#maintenance-form").trigger("submit");
    expect(page().find("[role=alert]").text()).toContain("晚于");
    expect(calls.filter((c) => c.method === "POST")).toHaveLength(0);
    await page().find("[data-test=window-start]").setValue("2030-01-01T22:00");
    await page().find("[data-test=window-end]").setValue("2030-01-02T02:00");
    await page().find("#maintenance-form").trigger("submit");
    await flushPromises();
    expect(page().find("[role=alert]").text()).toContain("维护窗口过多");
    refuse = false;
    await page().find("#maintenance-form").trigger("submit");
    await flushPromises();
    expect(calls.filter((c) => c.method === "POST").at(-1)!.body).toMatchObject({ scope: "target", ref: T().key, repeat: "once", start_utc: utc(2030, 0, 1, 22, 0), end_utc: utc(2030, 0, 2, 2, 0) });
    expect(wrapper.emitted("saved")![0]).toEqual([[W()]]);
    expect(wrapper.emitted("update:open")!.at(-1)).toEqual([false]);
  });

  it("edits a window with its own values", async () => {
    const calls = mockApi(() => ({ windows: [] }));
    mount(MaintenanceWindowSheet, { props: { open: true, edit: W({ repeat: "weekly", days: [2] }) }, attachTo: document.body });
    await flushPromises();
    await page().findAll(".day")[6].trigger("click");
    await page().find("#maintenance-form").trigger("submit");
    await flushPromises();
    const put = calls.find((c) => c.method === "PUT")!;
    expect(put.path).toContain("/maintenance-windows/w1");
    expect(put.body).toMatchObject({ scope: "group", ref: "机房", days: [2, 6], start_utc: W().start_utc });
  });

  it("marks devices in the list and on the wall; the read-only page cannot change anything", () => {
    setMode("readonly");
    useMonitorStore().targets = [T({ muted: true, maintenance: { until: null, scope: "global", label: "全局" } })];
    const list = mount(TargetsView);
    expect(list.find(".mute-mark").text()).toBe("维护中");
    expect(list.find(".mute-mark").attributes("title")).toBe("长期维护（全局）");
    expect(list.find(".row-more-btn").exists()).toBe(false);
    expect(mount(NocWallView, { props: { readonlyMode: true } }).find(".maint").text()).toBe("长期维护（全局）");
  });
});

describe("records", () => {
  it("shows failed notifications only on request", async () => {
    const row = { id: 1, sent_at: "2026-12-23T10:00:00", kind: "alert", kind_label: "故障告警", subject: "SW 故障", channel: "企业微信", ok: false, error: "timeout" };
    const calls = mockApi(({ path }) => ({ notifications: path.includes("failed_only=true") ? [row] : [row, { ...row, id: 2, ok: true, error: "" }] }));
    const wrapper = mount(NotificationList, { props: { refresh: 1 } });
    await flushPromises();
    expect(wrapper.findAll("[data-test=notification]")).toHaveLength(2);
    expect(wrapper.text()).toContain("timeout");
    await wrapper.findAll(".nm-seg-btn")[1].trigger("click");
    await flushPromises();
    expect(wrapper.findAll("[data-test=notification]")).toHaveLength(1);
    await wrapper.setProps({ refresh: 2 });
    await flushPromises();
    expect(calls).toHaveLength(3);
  });

  it("shows open platform events on the LAN page", async () => {
    setMode("readonly");
    const calls = mockApi(() => ({ open: [{ title: "网关 持续无法采集", affected: ["网关", "核心"], opened_at: "2026-12-23T10:00:00", closed_at: null }], recent: [] }));
    const wrapper = mount(LanPlatformEvents);
    await flushPromises();
    expect(calls[0].path).toBe("/api/platform-events");
    expect(wrapper.text()).toContain("网关、核心");
    wrapper.unmount();
  });
});
