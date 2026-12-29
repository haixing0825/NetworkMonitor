import { defineStore } from "pinia";
import { api, isReadonlyMode, withSession } from "../api/client";
import type { PlatformHealth, Snapshot, SnmpInspectionSseEvent, TargetRow } from "../types/monitor";

export const POLL_INTERVAL_MS = 5000;
const REFRESH_DEBOUNCE_MS = 300;
const BASE_TITLE = "网哨 NetworkMonitor";

interface MonitorState {
  snapshot: Snapshot | null;
  /** Rows and pause flag are state (not getters) so views and tests can set them directly. */
  targets: TargetRow[];
  paused: boolean;
  loading: boolean;
  loadError: string;
  connectionLost: boolean;
  /** The daemon announced it is exiting; stop reconnecting. */
  daemonExited: boolean;
  /** A newer browser window took over (browser mode); this one no longer updates. */
  superseded: boolean;
  /** Open platform events (local mode only), from /platform-health. */
  openPlatformEventCount: number;
  /** P1-1: count/names of targets with inline credentials in URLs (never contains addresses or passwords). */
  credentialUrlWarningCount: number;
  credentialUrlWarningNames: string[];
  /** Monotonic tick bumped when backend emits SNMP inspection run/delivery SSE events. */
  snmpInspectionTick: number;
  lastSnmpInspectionEvent: SnmpInspectionSseEvent | null;
  lastUpdatedAt: number | null;
  now: number;
}

// Timers and the EventSource live outside reactive state.
let eventSource: EventSource | null = null;
let pollTimer: ReturnType<typeof setInterval> | null = null;
let refreshTimer: ReturnType<typeof setTimeout> | null = null;
let titleTimer: ReturnType<typeof setInterval> | null = null;
let clockTimer: ReturnType<typeof setInterval> | null = null;

export const useMonitorStore = defineStore("monitor", {
  state: (): MonitorState => ({
    snapshot: null,
    targets: [],
    paused: false,
    loading: false,
    loadError: "",
    connectionLost: false,
    daemonExited: false,
    superseded: false,
    openPlatformEventCount: 0,
    credentialUrlWarningCount: 0,
    credentialUrlWarningNames: [],
    snmpInspectionTick: 0,
    lastSnmpInspectionEvent: null,
    lastUpdatedAt: null,
    now: Date.now(),
  }),

  getters: {
    settings: (s): Record<string, unknown> => s.snapshot?.settings ?? {},
    activeAlertCount: (s): number => Object.keys(s.snapshot?.active_alerts ?? {}).length,
    healthWarningCount: (s): number => s.openPlatformEventCount + s.credentialUrlWarningCount,
    downCount(): number {
      return this.targets.filter((t) => t.status === "down").length;
    },
    checkIntervalMs(): number {
      const seconds = Number(this.settings.interval) || 60;
      return Math.max(5, seconds) * 1000;
    },
    /** No fresh data for more than 3 check cycles (spec §7.6). */
    dataExpired(): boolean {
      if (this.lastUpdatedAt === null) return false;
      return this.now - this.lastUpdatedAt > 3 * this.checkIntervalMs;
    },
    /** Desaturate lists and NOC cards: paused, disconnected or stale. */
    isStaleView(): boolean {
      return this.connectionLost || this.paused || this.dataExpired || this.daemonExited || this.superseded;
    },
  },

  actions: {
    async fetchSnapshotOnce(): Promise<void> {
      this.loading = this.snapshot === null;
      try {
        let snap: Snapshot;
        if (isReadonlyMode()) {
          const [overview, targets] = await Promise.all([
            api.get<Record<string, unknown>>("/overview"),
            api.get<TargetRow[]>("/targets"),
          ]);
          snap = {
            ...(this.snapshot ?? ({} as Snapshot)),
            overview,
            targets,
            version: String(overview.version ?? ""),
            paused: Boolean(overview.paused),
            paused_at: (overview.paused_at as string | null) ?? null,
            warranty_warnings: (overview.warranty_warnings as unknown[]) ?? [],
            inspection_state: {},
            active_alerts: this.snapshot?.active_alerts ?? {},
            settings: this.snapshot?.settings ?? {},
          } as Snapshot;
        } else {
          snap = await api.get<Snapshot>("/bootstrap-state");
        }
        this.applySnapshot(snap);
        this.lastUpdatedAt = Date.now();
        this.loadError = "";
        this.syncTitleFlash();
      } catch (error) {
        this.loadError = error instanceof Error ? error.message : String(error);
      } finally {
        this.loading = false;
      }
    },

    /** Authoritative count: refetched, never incremented (open/close of one rule_key must not double count). */
    applyPlatformHealth(health: PlatformHealth): void {
      this.openPlatformEventCount = health.platform_events?.open?.length ?? 0;
      this.credentialUrlWarningCount = health.credential_url_warnings?.count ?? 0;
      this.credentialUrlWarningNames = health.credential_url_warnings?.names ?? [];
    },

    async refreshPlatformEventCount(): Promise<void> {
      if (isReadonlyMode()) return;
      try {
        this.applyPlatformHealth(await api.get<PlatformHealth>("/platform-health"));
      } catch {
        // keep the last known count
      }
    },

    applySnapshot(snap: Snapshot): void {
      this.snapshot = snap;
      this.targets = snap.targets ?? [];
      this.paused = Boolean(snap.paused);
    },

    /** Coalesce bursts of state_changed events into one refetch. */
    scheduleRefresh(): void {
      if (refreshTimer) return;
      refreshTimer = setTimeout(() => {
        refreshTimer = null;
        void this.fetchSnapshotOnce();
      }, REFRESH_DEBOUNCE_MS);
    },

    start(): void {
      if (!clockTimer) clockTimer = setInterval(() => { this.now = Date.now(); }, 1000);
      void this.fetchSnapshotOnce();
      void this.refreshPlatformEventCount();
      if (isReadonlyMode() || typeof EventSource === "undefined") {
        this.startPolling();
        return;
      }
      this.connectSse();
    },

    stop(): void {
      eventSource?.close();
      eventSource = null;
      this.stopPolling();
      if (refreshTimer) clearTimeout(refreshTimer);
      refreshTimer = null;
      if (clockTimer) clearInterval(clockTimer);
      clockTimer = null;
      this.stopTitleFlash();
    },

    connectSse(): void {
      eventSource?.close();
      const source = new EventSource(withSession("/api/local/events"), { withCredentials: true });
      eventSource = source;
      source.onopen = () => this.handleSseConnected();
      source.onerror = () => {
        if (this.daemonExited) source.close();
        this.handleSseDisconnected();
      };
      source.addEventListener("state_changed", () => this.scheduleRefresh());
      source.addEventListener("inspection_progress", (event) => {
        if (!this.snapshot) return;
        try {
          const data = JSON.parse((event as MessageEvent).data);
          this.snapshot.inspection_state = { ...this.snapshot.inspection_state, ...data };
          // Finished / error: today's run summary in the overview changed too.
          if (data.status === "finished" || data.status === "error") this.scheduleRefresh();
        } catch {
          this.scheduleRefresh();
        }
      });
      source.addEventListener("platform_event", () => { void this.refreshPlatformEventCount(); });
      for (const name of ["snmp_inspection_run_updated", "snmp_inspection_delivery_updated"] as const) {
        source.addEventListener(name, (event) => {
          try {
            this.lastSnmpInspectionEvent = JSON.parse((event as MessageEvent).data) as SnmpInspectionSseEvent;
          } catch {
            this.lastSnmpInspectionEvent = null;
          }
          this.snmpInspectionTick += 1;
        });
      }
      source.addEventListener("heartbeat", () => {
        if (this.connectionLost) this.handleSseConnected();
      });
      source.addEventListener("shutdown", () => {
        this.daemonExited = true;
        source.close();
        this.stopPolling();
      });
      // Browser mode: a page cannot raise its own window, so 显示窗口 opens a new one
      // and the older windows step aside. A browser may refuse window.close(); the
      // window then stays, inert, with a banner saying it can be closed.
      source.addEventListener("window_superseded", () => {
        this.superseded = true;
        source.close();
        this.stopPolling();
        window.close();
      });
    },

    handleSseConnected(): void {
      const wasLost = this.connectionLost;
      this.connectionLost = false;
      this.stopPolling();
      if (wasLost) void this.fetchSnapshotOnce();
    },

    /** EventSource keeps reconnecting by itself; meanwhile poll every 5 s. */
    handleSseDisconnected(): void {
      this.connectionLost = true;
      this.startPolling();
    },

    startPolling(): void {
      if (pollTimer) return;
      pollTimer = setInterval(() => { void this.fetchSnapshotOnce(); }, POLL_INTERVAL_MS);
    },

    stopPolling(): void {
      if (pollTimer) clearInterval(pollTimer);
      pollTimer = null;
    },

    /** Blink the window title while alerts are active so a background window still draws the eye. */
    syncTitleFlash(): void {
      if (typeof document === "undefined") return;
      const count = this.activeAlertCount;
      if (count === 0) {
        this.stopTitleFlash();
        return;
      }
      if (titleTimer) return;
      let on = false;
      titleTimer = setInterval(() => {
        on = !on;
        const n = this.activeAlertCount;
        document.title = on && n ? `【${n} 项故障】${BASE_TITLE}` : BASE_TITLE;
        if (!n) this.stopTitleFlash();
      }, 1000);
    },

    stopTitleFlash(): void {
      if (titleTimer) clearInterval(titleTimer);
      titleTimer = null;
      if (typeof document !== "undefined") document.title = BASE_TITLE;
    },

    async pauseMonitoring(): Promise<void> {
      await api.post("/monitor/pause");
      await this.fetchSnapshotOnce();
    },
    async resumeMonitoring(): Promise<void> {
      await api.post("/monitor/resume");
      await this.fetchSnapshotOnce();
    },
    async checkNow(): Promise<unknown> {
      return api.post("/monitor/check-now");
    },
  },
});
