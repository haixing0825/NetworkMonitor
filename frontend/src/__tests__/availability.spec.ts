import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { flushPromises, mount } from "@vue/test-utils";
import { createPinia, setActivePinia } from "pinia";
import TargetDetailSheet from "../components/targets/TargetDetailSheet.vue";
import DataReportsView from "../views/DataReportsView.vue";
import OverviewView from "../views/OverviewView.vue";
import { useMonitorStore } from "../stores/monitor";
import type { Snapshot } from "../types/monitor";
import { countPercent, percentText, upShare } from "../utils/availability";

const shares = { availability: 99.5, clear_availability: null, coverage: 80, unknown_share: 20, maintenance_share: 0 };
function mockApi(body: unknown): void {
  vi.spyOn(globalThis, "fetch").mockImplementation(async () => new Response(JSON.stringify(body), { headers: { "content-type": "application/json" } }));
}
const shown = (root: ParentNode) => Object.fromEntries([...root.querySelectorAll<HTMLElement>("[data-share]")].map((e) => [e.dataset.share, e.querySelector(".num")!.textContent!.trim()]));
const EXPECTED = { availability: "99.50%", clear_availability: "数据不足", coverage: "80.00%", unknown_share: "20.00%", maintenance_share: "0.00%" };

describe("availability figures", () => {
  beforeEach(() => setActivePinia(createPinia()));
  afterEach(() => { vi.restoreAllMocks(); });

  it("never rounds an outage away", () => {
    expect([countPercent(1), countPercent(0.99999), countPercent(0.5)]).toEqual(["100.0%", "99.9%", "50.0%"]);
  });
  it("tells missing data from zero", () => {
    expect([percentText(null), percentText(undefined), percentText(0), percentText(100)]).toEqual(["数据不足", "数据不足", "0.00%", "100.00%"]);
    expect(upShare({ up: 9, down: 1, total: 20 })).toBe(0.9);
    expect(upShare({ up: 0, down: 0, total: 5 })).toBeNull();
    expect(upShare({ up: 5, total: 10 })).toBe(0.5); // a service without the "down" count
  });

  it("are all in the details of a device", async () => {
    mockApi({ summary: { total: 9, up: 8, down: 1, avg_latency: 3, ...shares }, history: [], transitions: [], critical_ports: [] });
    mount(TargetDetailSheet, { props: { open: true, readonlyMode: false, target: { key: "a", name: "a", address: "x", check_type: "ping", status: "up" } }, attachTo: document.body });
    await flushPromises();
    expect(shown(document.body)).toEqual(EXPECTED);
  });

  it("are on the reports page, with a CSV for the same period", async () => {
    mockApi({ generated_at: "", days: 7, total_targets: 1, overall_availability: 99.5, overall: shares, total_incidents: 0, incidents: [] });
    const wrapper = mount(DataReportsView);
    await flushPromises();
    expect(shown(wrapper.element)).toEqual(EXPECTED);
    expect(wrapper.findAll("a").map((a) => a.attributes("href"))).toContain("/api/local/data/export-availability.csv?days=7");
  });

  it("do not count unknown results as outages on the overview", () => {
    const trend = { address: "", check_type: "ping", avg_latency: 1, last_check_time: "" };
    useMonitorStore().applySnapshot({
      version: "", monitoring_running: true, paused: false, paused_at: null, active_alerts: {}, inspection_state: {}, storage_errors: 0,
      settings: {}, targets: [], topology_positions: {}, warranty_warnings: [],
      overview: { trends: [{ key: "a", name: "A", up: 90, down: 10, total: 200, ...trend }, { key: "b", name: "B", up: 0, down: 0, total: 50, ...trend }] },
    } as unknown as Snapshot);
    const wrapper = mount(OverviewView);
    expect(wrapper.findAll(".kpi-tile .val")[2].text()).toBe("90.0%");
    expect(wrapper.findAll(".stability tbody tr")).toHaveLength(1);
  });
});
