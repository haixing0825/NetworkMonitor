import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { mount } from "@vue/test-utils";
import { createPinia, setActivePinia } from "pinia";
import { nextTick } from "vue";
import NmSegmented from "../components/ui/NmSegmented.vue";
import NmSwitch from "../components/ui/NmSwitch.vue";
import { ApiError, api, buildRequestHeaders, encodeKey, withQuery } from "../api/client";
import { useMonitorStore } from "../stores/monitor";
import type { Snapshot } from "../types/monitor";

function snapshot(over: Partial<Snapshot> = {}): Snapshot {
  return {
    version: "4.1.0", monitoring_running: true, paused: false, paused_at: null, active_alerts: {},
    inspection_state: {}, storage_errors: 0, settings: { interval: 60 }, targets: [], topology_positions: {},
    overview: {}, warranty_warnings: [], ...over,
  };
}

describe("monitor store", () => {
  beforeEach(() => {
    setActivePinia(createPinia());
    vi.useFakeTimers();
  });
  afterEach(() => {
    useMonitorStore().stop();
    vi.useRealTimers();
    vi.restoreAllMocks();
  });

  it("goes inert and tries to close when a newer browser window supersedes it", () => {
    // Deferred minor #2: each 显示窗口 in browser mode opens a new --app= window.
    const listeners: Record<string, () => void> = {};
    const closed = vi.fn();
    vi.stubGlobal("EventSource", class {
      addEventListener(name: string, fn: () => void) { listeners[name] = fn; }
      close() { closed(); }
    });
    const closeWindow = vi.spyOn(window, "close").mockImplementation(() => undefined);
    try {
      const store = useMonitorStore();
      store.connectSse();
      listeners.window_superseded();
      expect(store.superseded).toBe(true);
      expect(store.isStaleView).toBe(true);
      expect(closed).toHaveBeenCalled();
      expect(closeWindow).toHaveBeenCalled();
    } finally {
      vi.unstubAllGlobals();
    }
  });

  it("stops polling and refetches once SSE reconnects", async () => {
    const store = useMonitorStore();
    const spy = vi.spyOn(store, "fetchSnapshotOnce").mockResolvedValue();
    store.handleSseDisconnected();
    store.handleSseConnected();
    expect(store.connectionLost).toBe(false);
    expect(spy).toHaveBeenCalledTimes(1);
    await vi.advanceTimersByTimeAsync(15000);
    expect(spy).toHaveBeenCalledTimes(1);
  });

  it("coalesces bursts of state_changed into one refetch", async () => {
    const store = useMonitorStore();
    const spy = vi.spyOn(store, "fetchSnapshotOnce").mockResolvedValue();
    for (let i = 0; i < 10; i++) store.scheduleRefresh();
    await vi.advanceTimersByTimeAsync(400);
    expect(spy).toHaveBeenCalledTimes(1);
  });

  it("dims the view when paused or when data is older than three check cycles", () => {
    const store = useMonitorStore();
    store.applySnapshot(snapshot({ paused: true }));
    expect(store.isStaleView).toBe(true);
    store.applySnapshot(snapshot());
    store.lastUpdatedAt = 0;
    store.now = 3 * 60_000;
    expect(store.isStaleView).toBe(false);
    store.now = 3 * 60_000 + 1;
    expect(store.dataExpired).toBe(true);
    expect(store.isStaleView).toBe(true);
  });

  it("flashes the document title while alerts are active and restores it after", async () => {
    const store = useMonitorStore();
    store.snapshot = snapshot({ active_alerts: { a: "核心交换机" } });
    store.syncTitleFlash();
    await vi.advanceTimersByTimeAsync(1000);
    expect(document.title).toContain("1 项故障");
    store.snapshot = snapshot();
    store.syncTitleFlash();
    expect(document.title).toBe("网哨 NetworkMonitor");
  });

  it("keeps the last snapshot and records the error when a refetch fails", async () => {
    const store = useMonitorStore();
    store.snapshot = snapshot({ version: "keep" });
    vi.spyOn(globalThis, "fetch").mockRejectedValue(new TypeError("Failed to fetch"));
    await store.fetchSnapshotOnce();
    expect(store.snapshot?.version).toBe("keep");
    expect(store.loadError).toContain("Failed to fetch");
  });
});

describe("api client", () => {
  it("sends the port-scoped session token on requests, downloads and event streams", () => {
    // Deferred minor #3: the session cookie also reaches other servers on 127.0.0.1, so
    // every local request carries the token the bootstrap page kept in sessionStorage.
    setActivePinia(createPinia());
    const opened: string[] = [];
    vi.stubGlobal("EventSource", class { constructor(url: string) { opened.push(url); } addEventListener() {} close() {} });
    sessionStorage.setItem("nm_session", "tok-1");
    try {
      expect(buildRequestHeaders("GET")["X-NM-Session"]).toBe("tok-1");
      expect(buildRequestHeaders("POST")["X-NM-Session"]).toBe("tok-1");
      expect(api.url("/data/export-history.csv", { days: 7 })).toBe("/api/local/data/export-history.csv?days=7&nm_session=tok-1");
      useMonitorStore().connectSse();
      expect(opened).toEqual(["/api/local/events?nm_session=tok-1"]);
      (window as { __NM_MODE__?: string }).__NM_MODE__ = "readonly";  // the LAN page has no such token
      expect(buildRequestHeaders("GET")).not.toHaveProperty("X-NM-Session");
      expect(api.url("/targets")).toBe("/api/targets");
    } finally {
      sessionStorage.removeItem("nm_session");
      delete (window as { __NM_MODE__?: string }).__NM_MODE__;
      vi.unstubAllGlobals();
    }
  });

  it("encodes a target key so URL normalisation cannot rewrite it", () => {
    // Deferred minor #6: "/./" and "/../" inside an HTTP target's URL were collapsed by fetch.
    for (const key of ["Web|https://intra.test/a/../b|http", "Web|https://intra.test/./x|http", "核心SW|10.0.0.1|snmp"]) {
      const path = new URL(`/api/local/targets/${encodeKey(key)}/detail`, "http://127.0.0.1:1").pathname;
      expect(path.startsWith("/api/local/targets/") && path.endsWith("/detail")).toBe(true);
      expect(decodeURIComponent(path.slice("/api/local/targets/".length, -"/detail".length))).toBe(key);
    }
  });

  afterEach(() => vi.restoreAllMocks());

  it("sends the CSRF header and JSON body on writes and surfaces FastAPI detail", async () => {
    const fetchMock = vi.spyOn(globalThis, "fetch").mockResolvedValue(
      new Response(JSON.stringify({ detail: "名称已存在" }), { status: 400, headers: { "content-type": "application/json" } }),
    );
    const error = (await api.post("/targets", { name: "x" }).catch((e: unknown) => e)) as ApiError;
    expect(error).toBeInstanceOf(ApiError);
    expect(error.message).toBe("名称已存在");
    const [url, init] = fetchMock.mock.calls[0];
    expect(url).toBe("/api/local/targets");
    expect((init!.headers as Record<string, string>)["X-NM-Requested-With"]).toBe("1");
    expect(init!.body).toBe('{"name":"x"}');
    expect(init!.credentials).toBe("same-origin");
  });

  it("builds query strings and skips empty values", () => {
    expect(withQuery("/a", { hours: 6, x: undefined, y: null })).toBe("/a?hours=6");
    expect(withQuery("/a?b=1", { c: true })).toBe("/a?b=1&c=true");
  });
});

describe("controls", () => {
  it("segmented control never ends up with no selection", async () => {
    const wrapper = mount(NmSegmented, {
      props: { label: "筛选", modelValue: "all", options: [{ value: "all", label: "全部" }, { value: "bad", label: "仅看异常", count: 2 }] },
    });
    const buttons = wrapper.findAll("button");
    await buttons[0].trigger("click"); // clicking the active item would deselect in Reka
    expect(wrapper.emitted("update:modelValue")).toBeUndefined();
    await buttons[1].trigger("click");
    expect(wrapper.emitted("update:modelValue")?.[0]).toEqual(["bad"]);
    expect(wrapper.text()).toContain("2");
  });

  it("switch toggles its v-model and exposes an accessible name", async () => {
    const wrapper = mount(NmSwitch, { props: { label: "告警声音", modelValue: false } });
    const button = wrapper.get("button");
    expect(button.attributes("aria-label")).toBe("告警声音");
    await button.trigger("click");
    await nextTick();
    expect(wrapper.emitted("update:modelValue")?.[0]).toEqual([true]);
  });
});
