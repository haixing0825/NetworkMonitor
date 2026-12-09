import { describe, expect, it, vi, beforeEach } from "vitest";
import { mount } from "@vue/test-utils";
import { createPinia, setActivePinia } from "pinia";
import NmStatusBadge from "../components/ui/NmStatusBadge.vue";
import { buildRequestHeaders } from "../api/client";
import { useMonitorStore } from "../stores/monitor";

describe("Apple Design System & Monitor Store", () => {
  beforeEach(() => {
    setActivePinia(createPinia());
    vi.useFakeTimers();
  });

  it("renders distinct geometric shape classes and keeps normal status text uncolored", () => {
    const down = mount(NmStatusBadge, { props: { status: "down" } });
    expect(down.find(".shape-square").exists()).toBe(true);
    expect(down.text()).toContain("故障");

    const up = mount(NmStatusBadge, { props: { status: "up" } });
    expect(up.find(".shape-dot").exists()).toBe(true);
    expect(up.find(".status-ok-text").exists()).toBe(true);
  });

  it("attaches X-NM-Requested-With header on all mutating HTTP methods", () => {
    expect(buildRequestHeaders("GET")).not.toHaveProperty("X-NM-Requested-With");
    expect(buildRequestHeaders("POST")["X-NM-Requested-With"]).toBe("1");
    expect(buildRequestHeaders("PUT")["X-NM-Requested-With"]).toBe("1");
    expect(buildRequestHeaders("PATCH")["X-NM-Requested-With"]).toBe("1");
    expect(buildRequestHeaders("DELETE")["X-NM-Requested-With"]).toBe("1");
  });

  it("marks UI stale and falls back to 5s polling when SSE disconnects", async () => {
    const store = useMonitorStore();
    const pollSpy = vi.spyOn(store, "fetchSnapshotOnce").mockResolvedValue();
    store.handleSseDisconnected();
    expect(store.connectionLost).toBe(true);
    expect(store.isStaleView).toBe(true);
    await vi.advanceTimersByTimeAsync(5100);
    expect(pollSpy).toHaveBeenCalled();
  });
});
