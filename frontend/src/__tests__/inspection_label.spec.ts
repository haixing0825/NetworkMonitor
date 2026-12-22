import { beforeEach, describe, expect, it } from "vitest";
import { createPinia, setActivePinia } from "pinia";
import { useInspection } from "../composables/inspection";
import { useMonitorStore } from "../stores/monitor";
import type { Snapshot } from "../types/monitor";

function labelFor(today: Record<string, unknown>, live: Record<string, unknown> = {}): string {
  const store = useMonitorStore();
  store.applySnapshot({
    version: "4.2.0", monitoring_running: true, paused: false, paused_at: null, active_alerts: {}, inspection_state: live,
    storage_errors: 0, settings: {}, targets: [], topology_positions: {}, warranty_warnings: [],
    overview: { today_inspection: today, trends: [], hourly_history: { hours: [], buckets: [] } },
  } as unknown as Snapshot);
  return useInspection().label.value;
}

describe("inspection label", () => {
  beforeEach(() => setActivePinia(createPinia()));

  it("all unknown: no 正常, progress still complete", () => {
    const label = labelFor({ status: "finished", total: 2, completed: 2, up: 0, down: 0, unknown: 2 });
    expect(label).toBe("2/2 · 未知 2");
    expect(label).not.toContain("正常");
  });

  it("mixed: 正常 is the up count", () => {
    expect(labelFor({ status: "finished", total: 5, completed: 5, up: 2, down: 1, unknown: 2 })).toBe("5/5 · 正常 2 · 1 项失败 · 未知 2");
    expect(labelFor({ status: "finished", total: 4, completed: 3, up: 2, down: 0, unknown: 1 })).toBe("3/4 · 正常 2 · 未知 1");
  });

  it("all up keeps the short form", () => {
    expect(labelFor({ status: "finished", total: 3, completed: 3, up: 3, down: 0, unknown: 0 })).toBe("3/3 正常");
  });

  it("running progress is unchanged", () => {
    expect(labelFor({}, { status: "progress", total: 4, summary: { completed: 1, total: 4 } })).toBe("巡检中 1/4");
  });
});
