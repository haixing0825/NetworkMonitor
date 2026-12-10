import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { flushPromises, mount } from "@vue/test-utils";
import { createPinia, setActivePinia } from "pinia";
import TargetsView from "../views/TargetsView.vue";
import TargetDetailSheet from "../components/targets/TargetDetailSheet.vue";
import TargetEditSheet from "../components/targets/TargetEditSheet.vue";
import { useMonitorStore } from "../stores/monitor";
import type { TargetRow } from "../types/monitor";

const T = (over: Partial<TargetRow>): TargetRow => ({ key: over.name ?? "k", name: "n", address: "10.0.0.1", check_type: "ping", status: "up", group: "默认", ...over });

function jsonResponse(body: unknown, status = 200): Response {
  return new Response(JSON.stringify(body), { status, headers: { "content-type": "application/json" } });
}

describe("targets view", () => {
  beforeEach(() => setActivePinia(createPinia()));
  afterEach(() => { vi.restoreAllMocks(); });

  it("puts root causes before suppressed rows, colours only real faults, and filters to exceptions", async () => {
    const store = useMonitorStore();
    store.targets = [
      T({ name: "接入SW", status: "down", down_ancestor: "汇聚SW", error_msg: "超时" }),
      T({ name: "OA", status: "up", check_type: "http", warnings: ["响应缓慢：812 ms"] }),
      T({ name: "汇聚SW", status: "down", error_msg: "SNMP 超时" }),
      T({ name: "服务器", status: "up" }),
    ];
    const wrapper = mount(TargetsView);
    const names = wrapper.findAll("tbody tr").map((r) => r.find(".name").text());
    expect(names).toEqual(["汇聚SW", "接入SW", "OA", "服务器"]);
    const rows = wrapper.findAll("tbody tr");
    expect(rows[0].classes()).toContain("row-down");
    expect(rows[1].classes()).not.toContain("row-down"); // suppressed: purple text, no red row
    expect(rows[1].text()).toContain("受上游影响");
    expect(rows[2].text()).toContain("响应缓慢");
    expect(wrapper.find(".table-card").classes()).not.toContain("stale-dim");

    await wrapper.findAll(".nm-seg-btn")[1].trigger("click"); // 仅看异常
    expect(wrapper.findAll("tbody tr .name").map((n) => n.text())).toEqual(["汇聚SW", "接入SW", "OA"]);

    await wrapper.find("input[type=search]").setValue("oa");
    expect(wrapper.findAll("tbody tr .name").map((n) => n.text())).toEqual(["OA"]);
  });

  it("remembers the compact row height", async () => {
    localStorage.removeItem("nm.targets.compact");
    const store = useMonitorStore();
    store.targets = [T({ name: "a" })];
    const wrapper = mount(TargetsView);
    expect(wrapper.find("table").classes()).not.toContain("compact");
    await wrapper.findAll("button").find((b) => b.text() === "紧凑行高")!.trigger("click");
    expect(wrapper.find("table").classes()).toContain("compact");
    expect(localStorage.getItem("nm.targets.compact")).toBe("1");
  });
});

describe("detail sheet", () => {
  beforeEach(() => setActivePinia(createPinia()));
  afterEach(() => { vi.restoreAllMocks(); });

  const sw = T({ key: "sw|1|snmp", name: "SW", check_type: "snmp", snmp_critical_ports: "GE1/0/1" });

  it("shows admin actions only outside readonly mode (checked in the teleported DOM)", async () => {
    vi.spyOn(globalThis, "fetch").mockResolvedValue(jsonResponse({ summary: { total: 0, up: 0, down: 0, availability: null, avg_latency: null }, history: [], transitions: [], critical_ports: [], snmp: null }));
    const first = mount(TargetDetailSheet, { props: { open: true, readonlyMode: true, target: sw }, attachTo: document.body });
    await flushPromises();
    expect(document.body.textContent).toContain("SW");
    expect(document.body.textContent).not.toContain("SSH 终端");
    expect(document.body.textContent).not.toContain("编辑目标");
    expect(fetch).not.toHaveBeenCalled(); // the LAN API has no detail endpoint
    first.unmount();

    mount(TargetDetailSheet, { props: { open: true, readonlyMode: false, target: sw }, attachTo: document.body });
    await flushPromises();
    expect(document.body.textContent).toContain("SSH 终端");
    expect(document.body.textContent).toContain("编辑目标");
  });

  it("toggles a critical port through onSaveQuickMeta after reading the live port panel", async () => {
    const live = {
      summary: { total: 1, up: 1, down: 0, availability: 100, avg_latency: 2 }, history: [], transitions: [], critical_ports: ["GE1/0/1"],
      snmp: { ok: true, interfaces: [
        { index: 1, name: "GE1/0/1", oper_status: "up", oper_code: 1 },
        { index: 2, name: "GE1/0/2", oper_status: "down", oper_code: 2 },
      ] },
    };
    vi.spyOn(globalThis, "fetch").mockImplementation(async () => jsonResponse(live));
    const save = vi.fn().mockResolvedValue({});
    mount(TargetDetailSheet, { props: { open: true, readonlyMode: false, target: sw, onSaveQuickMeta: save }, attachTo: document.body });
    await flushPromises();
    const readBtn = [...document.querySelectorAll("button")].find((b) => b.textContent?.includes("读取端口面板"))!;
    readBtn.click();
    await flushPromises();
    const cells = [...document.querySelectorAll<HTMLButtonElement>(".port-cell")];
    expect(cells.map((c) => c.textContent?.trim())).toEqual(["1", "2"]);
    expect(cells[0].getAttribute("aria-pressed")).toBe("true");
    cells[1].click();
    await flushPromises();
    expect(save).toHaveBeenCalledWith("sw|1|snmp", { snmp_critical_ports: "GE1/0/1,GE1/0/2" });
  });
});

describe("edit sheet", () => {
  beforeEach(() => setActivePinia(createPinia()));
  afterEach(() => { vi.restoreAllMocks(); });

  it("tests the connection before saving and offers the SNMP device name", async () => {
    const fetchMock = vi.spyOn(globalThis, "fetch").mockImplementation(async (url) => {
      if (String(url).endsWith("/tools/ssh-credentials")) return jsonResponse([]);
      if (String(url).endsWith("/targets/test-connection")) return jsonResponse({ result: { status: "up", latency: 3.2, error_msg: "" }, suggested_name: "Core-S12700" });
      return jsonResponse({});
    });
    mount(TargetEditSheet, { props: { open: true, target: null }, attachTo: document.body });
    await flushPromises();
    const address = document.querySelector<HTMLInputElement>("input[required].num")!;
    address.value = "10.0.0.1";
    address.dispatchEvent(new Event("input"));
    await flushPromises();
    [...document.querySelectorAll("button")].find((b) => b.textContent?.trim() === "测试连接")!.click();
    await flushPromises();
    const call = fetchMock.mock.calls.find(([u]) => String(u).endsWith("/targets/test-connection"))!;
    expect(JSON.parse(String(call[1]!.body))).toMatchObject({ address: "10.0.0.1", check_type: "ping", source_key: "" });
    expect(document.body.textContent).toContain("连接成功");
    expect(document.body.textContent).toContain("Core-S12700");
  });
});
