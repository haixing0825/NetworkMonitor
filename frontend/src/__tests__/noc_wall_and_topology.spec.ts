import { describe, expect, it, beforeEach } from "vitest";
import { mount } from "@vue/test-utils";
import { createPinia, setActivePinia } from "pinia";
import NocWallView from "../views/NocWallView.vue";
import { useMonitorStore } from "../stores/monitor";

describe("Immersive NOC Wall", () => {
  beforeEach(() => {
    setActivePinia(createPinia());
  });

  it("labels online ratio unambiguously, hides 0% bars on down nodes, and dims when paused", () => {
    const store = useMonitorStore();
    store.paused = true;
    store.targets = [
      { key: "sw|1|snmp", name: "失联汇聚", address: "10.0.3.1", check_type: "snmp", status: "down", cpu: 0, mem: 0, error_msg: "SNMP 超时" },
    ];
    const wrapper = mount(NocWallView, { props: { readonlyMode: false } });
    expect(wrapper.text()).toContain("当前设备在线率");
    expect(wrapper.text()).not.toContain("CPU 0%");
    expect(wrapper.text()).toContain("CPU —");
    expect(wrapper.find("#noc-kpi-row").classes()).toContain("stale-dim");
  });
});

import { vi } from "vitest";
import { flushPromises } from "@vue/test-utils";
import { buildGraphSeries, targetKeyOf } from "../utils/topology";
import LldpDiscoverySheet from "../components/topology/LldpDiscoverySheet.vue";

describe("topology graph", () => {
  const graph = {
    nodes: [
      { name: "核心", address: "10.0.0.1", check_type: "snmp", state: "up", x: 100, y: 50, parent: "" },
      { name: "汇聚", address: "10.0.3.1", check_type: "snmp", state: "down", x: 100, y: 150, parent: "核心" },
      { name: "接入", address: "10.0.3.9", check_type: "ping", state: "impacted", x: 100, y: 250, parent: "汇聚" },
      { name: "门户", address: "https://oa", check_type: "http", state: "slow", x: 200, y: 150, parent: "" },
      { name: "新设备", address: "10.0.9.9", check_type: "ping", state: "unknown", x: 300, y: 150, parent: "" },
    ],
    edges: [
      { source: "核心", target: "汇聚", state: "down", label: "GE1/0/1" },
      { source: "汇聚", target: "接入", state: "impacted", label: "" },
    ],
  };

  it("encodes state by shape and colour, keeps saved coordinates, and styles broken links", () => {
    const series = buildGraphSeries(graph, { draggable: true });
    const byName = Object.fromEntries(series.data.map((n) => [n.name, n]));
    expect(byName["核心"].symbol).toBe("circle");
    expect(byName["汇聚"].symbol).toBe("rect");
    expect(byName["接入"].symbol).toBe("roundRect");
    expect(byName["门户"].symbol).toBe("triangle");
    expect(byName["新设备"].symbol).toBe("emptyCircle");
    expect(byName["新设备"].itemStyle.color).toBe("#8E8E93"); // ECharts strokes emptyCircle with the item colour
    expect(byName["汇聚"].itemStyle.color).toBe("#D70015");
    expect([byName["汇聚"].x, byName["汇聚"].y]).toEqual([100, 150]);
    expect(series.draggable).toBe(true);
    const down = series.links.find((l) => l.target === "汇聚")!;
    expect(down.lineStyle.type).toBe("dashed");
    expect(down.label?.formatter).toBe("GE1/0/1");
  });

  it("derives the target key the rest of the UI uses", () => {
    expect(targetKeyOf(graph.nodes[0])).toBe("核心|10.0.0.1|snmp");
  });
});

describe("LLDP discovery sheet", () => {
  it("scans, preselects only unbound links, and applies the checked ones", async () => {
    setActivePinia(createPinia());
    const calls: { url: string; body: unknown }[] = [];
    vi.spyOn(globalThis, "fetch").mockImplementation(async (url, init) => {
      calls.push({ url: String(url), body: init?.body ? JSON.parse(String(init.body)) : null });
      const body = String(url).endsWith("lldp-discover")
        ? { scanned: 3, suggestions: [
          { child: "接入", suggested_parent: "汇聚", local_port: "GE0/1", remote_port: "GE1/0/9", already_bound: false, has_existing_parent: false, existing_parent: "" },
          { child: "汇聚", suggested_parent: "核心", local_port: "XGE1", remote_port: "XGE2", already_bound: true, has_existing_parent: false, existing_parent: "核心" },
        ] }
        : { applied: 1 };
      return new Response(JSON.stringify(body), { status: 200, headers: { "content-type": "application/json" } });
    });
    mount(LldpDiscoverySheet, { props: { open: true }, attachTo: document.body });
    await flushPromises();
    [...document.querySelectorAll("button")].find((b) => b.textContent?.includes("开始扫描"))!.click();
    await flushPromises();
    const boxes = [...document.querySelectorAll<HTMLInputElement>("input[type=checkbox]")];
    expect(boxes.map((b) => b.checked)).toEqual([true, false]);
    [...document.querySelectorAll("button")].find((b) => b.textContent?.includes("写入上游依赖"))!.click();
    await flushPromises();
    const apply = calls.find((c) => c.url.endsWith("lldp-apply"))!;
    expect(apply.body).toEqual({ suggestions: [expect.objectContaining({ child: "接入", suggested_parent: "汇聚" })] });
    vi.restoreAllMocks();
  });
});

describe("topology tooltip", () => {
  it("escapes user-controlled node and edge names (ECharts renders tooltip HTML)", async () => {
    const { topologyTooltip } = await import("../utils/topology");
    const evil = '<img src=x onerror=alert(1)>';
    const graph = {
      nodes: [{ name: evil, address: "10.0.0.1", state: "down", latency: null, error_msg: "<b>x</b>", down_ancestor: "" }],
      edges: [{ source: evil, target: "core", state: "down" }],
    } as never;
    const edge = topologyTooltip(graph, { dataType: "edge", data: { source: evil, target: "core" } });
    const node = topologyTooltip(graph, { dataType: "node", name: evil });
    for (const html of [edge, node]) {
      expect(html).not.toContain("<img");
      expect(html).toContain("&lt;img");
    }
    expect(node).not.toContain("<b>x</b>");
  });
});
