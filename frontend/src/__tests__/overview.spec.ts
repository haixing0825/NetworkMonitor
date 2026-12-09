import { beforeEach, describe, expect, it } from "vitest";
import { mount } from "@vue/test-utils";
import { createPinia, setActivePinia } from "pinia";
import OverviewView from "../views/OverviewView.vue";
import { useMonitorStore } from "../stores/monitor";
import type { Snapshot } from "../types/monitor";

describe("overview", () => {
  beforeEach(() => setActivePinia(createPinia()));

  it("counts only root-cause faults, names suppressed downstream, and ranks the least stable first", () => {
    const store = useMonitorStore();
    const targets = [
      { key: "agg", name: "汇聚SW", address: "10.0.3.1", check_type: "snmp", status: "down", error_msg: "SNMP 超时" },
      { key: "acc", name: "接入SW", address: "10.0.3.9", check_type: "ping", status: "down", down_ancestor: "汇聚SW" },
      { key: "oa", name: "OA", address: "https://oa", check_type: "http", status: "up", warnings: ["TLS 证书剩余 9 天"] },
    ];
    store.applySnapshot({
      version: "4.1.0", monitoring_running: true, paused: false, paused_at: null, active_alerts: {}, inspection_state: {},
      storage_errors: 0, settings: {}, targets, topology_positions: {}, warranty_warnings: [],
      overview: {
        today_inspection: { status: "finished", total: 4, completed: 4, up: 3, down: 1 },
        trends: [
          { key: "oa", name: "OA", address: "", check_type: "http", up: 99, total: 100, avg_latency: 40, last_check_time: "" },
          { key: "agg", name: "汇聚SW", address: "", check_type: "snmp", up: 50, total: 100, avg_latency: 3, last_check_time: "" },
        ],
        hourly_history: {
          hours: ["2026-12-09T10:00:00", "2026-12-09T11:00:00"],
          buckets: [
            { key: "agg", hour_start: "2026-12-09T10:00:00", up: 60, down: 0, other: 0, total: 60 },
            { key: "agg", hour_start: "2026-12-09T11:00:00", up: 20, down: 40, other: 0, total: 60 },
          ],
        },
      },
    } as unknown as Snapshot);
    const wrapper = mount(OverviewView);
    const kpis = wrapper.findAll(".kpi-tile .val").map((v) => v.text());
    expect(kpis[1]).toBe("1"); // 接入SW is suppressed, not counted
    expect(kpis[2]).toBe("74.5%");
    expect(kpis[3]).toContain("1 项失败");
    const faults = wrapper.findAll(".fault-card");
    expect(faults).toHaveLength(1);
    expect(faults[0].text()).toContain("已自动抑制下游 1 台");
    expect(wrapper.find(".warn-card").text()).toContain("TLS 证书");
    const ranking = wrapper.findAll(".stability tbody tr");
    expect(ranking[0].text()).toContain("汇聚SW");
    expect(ranking[0].findAll(".heat-cell").map((c) => c.classes()[1])).toEqual(["ok", "mix"]);
  });
});
