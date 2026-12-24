import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { flushPromises, mount } from "@vue/test-utils";
import { createPinia, setActivePinia } from "pinia";
import BatchImportSheet from "../components/targets/BatchImportSheet.vue";
import ClaimSheet from "../components/targets/ClaimSheet.vue";
import ReplaceHardwareDialog from "../components/targets/ReplaceHardwareDialog.vue";
import TargetDetailSheet from "../components/targets/TargetDetailSheet.vue";
import TargetsView from "../views/TargetsView.vue";
import { useMonitorStore } from "../stores/monitor";
import type { TargetRow } from "../types/monitor";
import { claimQuestion, claimsOf, decisionsOf, questionOf } from "../utils/identity";

const OLD = { kind: "same_name", label: "名称相同，地址不同", key: "SW1|10.0.0.1|ping", name: "SW1", address: "10.0.0.1", check_type: "ping" };
const MARK = { kind: "same_name", label: OLD.label, check_id: "c1", name: "SW1", address: "10.0.0.1", check_type: "ping" };
const T = (over: Partial<TargetRow>): TargetRow => ({ key: over.name ?? "k", name: "n", address: "10.0.0.1", check_type: "ping", status: "up", group: "默认", ...over });

let calls: { method: string; url: string; body: Record<string, unknown> }[] = [];
function answer(respond: (url: string) => unknown): void {
  calls = [];
  vi.spyOn(globalThis, "fetch").mockImplementation(async (url, init) => {
    calls.push({ method: init?.method ?? "GET", url: String(url), body: init?.body ? JSON.parse(String(init.body)) : {} });
    return new Response(JSON.stringify(respond(String(url)) ?? {}), { status: 200, headers: { "content-type": "application/json" } });
  });
}
const button = (text: string) => [...document.querySelectorAll("button")].find((b) => b.textContent?.trim() === text)!;
async function press(text: string): Promise<void> { button(text).click(); await flushPromises(); }
async function pick(select: HTMLSelectElement, value: string): Promise<void> {
  select.value = value;
  select.dispatchEvent(new Event("change"));
  await flushPromises();
}

beforeEach(() => setActivePinia(createPinia()));
afterEach(() => { vi.restoreAllMocks(); });

describe("what can be decided", () => {
  it("offers undecided first, and only what the server allows", () => {
    const item = { index: 3, name: "SW1", address: "10.0.0.9", check_type: "ping" };
    const q = questionOf({ ...item, conflicts: [{ ...OLD, actions: ["update", "same_asset", "separate", "unclaimed", "skip"] }] });
    expect(q.choices.map((c) => c.value)).toEqual(["unclaimed", `update\n${OLD.key}`, `same_asset\n${OLD.key}`, "separate", "skip"]);
    const other = questionOf({ ...item, conflicts: [{ ...OLD, kind: "other_protocol", actions: ["same_asset", "separate", "unclaimed"] }] });
    expect(other.choices.map((c) => c.value)).toEqual(["unclaimed", `same_asset\n${OLD.key}`, "separate"]);
    expect(decisionsOf({ 3: `update\n${OLD.key}`, 4: "skip" })).toEqual({ 3: { action: "update", with: OLD.key }, 4: { action: "skip" } });
  });

  it("a claim that is left alone is not sent", () => {
    const q = claimQuestion(T({ name: "X" }) as never, [{ ...MARK, kind: "other_protocol" }]);
    expect(q.choices.map((c) => c.value)).toEqual(["", "separate", "same_asset\nc1"]);
    expect(claimsOf({ a: "", b: "separate", c: "update\nc1" })).toEqual([{ key: "b", action: "separate" }, { key: "c", action: "update", check_id: "c1" }]);
  });
});

describe("batch import", () => {
  const done = { created: ["新"], updated: [], unclaimed: [], skipped: [], errors: [] };
  const item = { index: 1, name: "SW1", address: "10.0.0.9", check_type: "ping", conflicts: [{ ...OLD, actions: ["update", "same_asset", "separate", "unclaimed", "skip"] }] };
  async function start(items: unknown[]) {
    answer((url) => (url.includes("/preview") ? { items, errors: [] } : done));
    mount(BatchImportSheet, { props: { open: true }, attachTo: document.body });
    await flushPromises();
    const text = document.querySelector("textarea")!;
    text.value = "SW1,10.0.0.9";
    text.dispatchEvent(new Event("input"));
    await flushPromises();
    await press("导入");
  }
  const imports = () => calls.filter((c) => c.url.endsWith("/targets/batch-import"));

  it("goes on at once when there is nothing to decide", async () => {
    await start([{ index: 0, name: "新", address: "x", check_type: "ping", conflicts: [] }]);
    expect(imports()).toHaveLength(1);
    expect(document.body.textContent).toContain("新增 1 个");
  });

  it("stops at conflicts and sends what was chosen", async () => {
    await start([item]);
    expect(imports()).toHaveLength(0);
    expect(document.body.textContent).toContain("名称相同，地址不同：「SW1」（10.0.0.1）");
    await pick(document.querySelector<HTMLSelectElement>("[data-question] select")!, `update\n${OLD.key}`);
    await press("按所选方式导入");
    expect(imports()[0].body.decisions).toEqual({ 1: { action: "update", with: OLD.key } });
  });

  it("cannot be edited while it is looked at", async () => {
    let finish: (value: Response) => void = () => {};
    vi.spyOn(globalThis, "fetch").mockImplementation(() => new Promise((resolve) => { finish = resolve; }));
    mount(BatchImportSheet, { props: { open: true }, attachTo: document.body });
    await flushPromises();
    const text = document.querySelector("textarea")!;
    text.value = "SW1,10.0.0.9";
    text.dispatchEvent(new Event("input"));
    await flushPromises();
    await press("导入");
    expect(text.disabled).toBe(true);
    finish(new Response(JSON.stringify({ items: [item], errors: [] }), { headers: { "content-type": "application/json" } }));
    await flushPromises();
    expect(text.disabled).toBe(false);
  });

  it("looks again after the text was changed", async () => {
    await start([item]);
    const text = document.querySelector("textarea")!;
    text.value = "别的,10.0.0.8";
    text.dispatchEvent(new Event("input"));
    await flushPromises();
    expect(button("按所选方式导入")).toBeUndefined();
    expect(button("导入")).toBeDefined();
  });
});

describe("unclaimed targets", () => {
  it("are a filter of their own only while there are some", async () => {
    const store = useMonitorStore();
    store.targets = [T({ name: "a" }), T({ name: "b", unclaimed: [MARK] })];
    const wrapper = mount(TargetsView);
    expect(wrapper.findAll(".claim-tag")).toHaveLength(1);
    await wrapper.findAll("button").find((b) => b.text().startsWith("待认领"))!.trigger("click");
    expect(wrapper.findAll("tbody tr")).toHaveLength(1);
    expect(wrapper.findAll("button").some((b) => b.text() === "确认归属…")).toBe(true);
    store.targets = [T({ name: "a" })];
    wrapper.unmount();
    expect(mount(TargetsView).text()).not.toContain("待认领");
  });

  it("can be decided all at once", async () => {
    answer(() => ({ resolved: 2 }));
    mount(ClaimSheet, { props: { open: true, rows: [T({ name: "a", unclaimed: [MARK] }), T({ name: "b", unclaimed: [MARK] })] }, attachTo: document.body });
    await flushPromises();
    expect(button("确认 0 项").disabled).toBe(true);
    await press("是另一台设备");
    await press("确认 2 项");
    expect(calls[0].body).toEqual({ items: [{ key: "a", action: "separate" }, { key: "b", action: "separate" }] });
  });
});

describe("the device of a target", () => {
  const web = { key: "web", name: "SW1 网页", address: "http://10.0.0.1", check_type: "http" };

  it("shows its other checks and can be split off", async () => {
    answer(() => ({ summary: { total: 0, up: 0, down: 0, avg_latency: null }, history: [], transitions: [], critical_ports: [], replaces: [{ asset_id: "o", name: "SW1", asset_tag: "A-1", retired_at: "2026-12-20 10:00:00" }] }));
    mount(TargetDetailSheet, { props: { open: true, readonlyMode: false, target: T({ name: "SW1", asset_checks: [web] }) }, attachTo: document.body });
    await flushPromises();
    expect(document.body.textContent).toContain("「SW1 网页」");
    expect(document.body.textContent).toContain("原设备资产编号 A-1");
    await press("拆分为单独的设备");
    expect(calls.find((c) => c.method === "PUT")).toMatchObject({ url: "/api/local/targets/SW1/asset", body: { with: null } });
  });

  it("joins another one only when asked to, and again after a failure", async () => {
    let status = 500;
    calls = [];
    vi.spyOn(globalThis, "fetch").mockImplementation(async (url, init) => {
      if (init?.method === "PUT") calls.push({ method: "PUT", url: String(url), body: JSON.parse(String(init.body)) });
      return new Response(JSON.stringify({ detail: "x", summary: {}, history: [], transitions: [], critical_ports: [] }), { status: init?.method === "PUT" ? status : 200, headers: { "content-type": "application/json" } });
    });
    useMonitorStore().targets = [T({ name: "SW1" }), T({ name: "web" })];
    mount(TargetDetailSheet, { props: { open: true, readonlyMode: false, target: T({ name: "SW1" }) }, attachTo: document.body });
    await flushPromises();
    await pick(document.querySelector<HTMLSelectElement>("#same-device")!, "web");
    expect(calls).toHaveLength(0);
    await press("归为同一台");
    status = 200;
    await press("归为同一台");
    expect(calls.map((c) => c.body)).toEqual([{ with: "web" }, { with: "web" }]);
  });

  it("is not shown on the read-only page", async () => {
    mount(TargetDetailSheet, { props: { open: true, readonlyMode: true, target: T({ name: "SW1" }) }, attachTo: document.body });
    await flushPromises();
    expect(document.body.textContent).not.toContain("所属设备");
  });

  it("is replaced together with its other checks", async () => {
    answer(() => ({}));
    mount(ReplaceHardwareDialog, { props: { open: true, target: T({ name: "SW1", asset_checks: [web] }) }, attachTo: document.body });
    await flushPromises();
    expect(document.body.textContent).toContain("「SW1 网页」一起更换");
    await press("登记更换");
    expect(calls[0]).toMatchObject({ method: "POST", url: "/api/local/targets/SW1/replace-hardware", body: { asset_tag: "", warranty_until: "" } });
  });
});
