import type { UnclaimedMark } from "../utils/identity";
export type BackendStatus = "up" | "down" | "unknown" | "disabled";
/** UI status: backend status plus derived slow-warning and upstream-suppressed states. */
export type UiStatus = BackendStatus | "warn" | "suppressed";

/** The maintenance a target is in; until null: no end in sight. */
export interface Maintenance {
  until: string | null;
  scope: "target" | "group" | "global";
  label: string;
}

export interface MaintenanceWindow {
  id: string;
  scope: "target" | "group" | "global";
  ref: string;
  ref_label: string;
  start_utc: string;
  end_utc: string;
  repeat: "once" | "daily" | "weekly";
  days: number[];
  until_utc: string | null;
  note: string;
  quick: boolean;
  active: boolean;
  next_start: string | null;
  matched: number;
}

export interface NotificationRow {
  id: number;
  sent_at: string;
  kind: string;
  kind_label: string;
  subject: string;
  channel: string;
  ok: boolean;
  error: string;
}

export interface TargetRow {
  key: string;
  name: string;
  address: string;
  check_type: string;
  group?: string;
  location?: string;
  owner?: string;
  parent?: string;
  enabled?: boolean;
  muted?: boolean;
  status: BackendStatus | string;
  stale?: boolean;
  latency?: number | null;
  error_msg?: string | null;
  detail?: string | null;
  check_time?: string | null;
  metrics?: Record<string, unknown> | null;
  /** Highest down upstream device (root cause) when this target is down. */
  down_ancestor?: string | null;
  /** Slow / resource / certificate warnings computed by the backend for "up" rows. */
  warnings?: string[];
  maintenance?: Maintenance | null;
  notes?: string;
  snmp_critical_ports?: string;
  /** Collection-result classification (V4.2). The LAN read-only rows carry no hint. */
  error_kind?: string;
  error_kind_label?: string;
  error_kind_hint?: string;
  baseline?: boolean;
  /** The device (asset) and its check; the other checks of the same device; what it may be the same as. */
  asset_id?: string;
  check_id?: string;
  asset_checks?: { key: string; name: string; address: string; check_type: string }[];
  unclaimed?: UnclaimedMark[];
  [field: string]: unknown;
}

export interface InspectionState {
  [field: string]: unknown;
}

export interface Snapshot {
  version: string;
  monitoring_running: boolean;
  paused: boolean;
  paused_at: string | null;
  active_alerts: Record<string, string>;
  inspection_state: InspectionState;
  storage_errors: number | Record<string, unknown> | unknown[];
  settings: Record<string, unknown>;
  targets: TargetRow[];
  topology_positions: Record<string, unknown>;
  overview: Record<string, unknown>;
  warranty_warnings: unknown[];
}

export interface PlatformEventOpen {
  rule_key: string;
  title: string;
  affected: string[];
  open_notified: boolean;
}

export interface PlatformEventRecent {
  rule_key: string;
  title: string;
  opened_at: string | null;
  closed_at: string | null;
  affected?: string[];
}

export interface UnknownCheck {
  name: string;
  check_type: string;
  error_kind: string;
  label: string;
  hint: string;
}

export interface PlatformHealth {
  scheduler: { heartbeat_at: string | null; heartbeat_age_s: number | null; in_flight: number; due_backlog: number };
  last_success_at: string | null;
  storage_errors: { count: number; last: { time: string; target: string; error: string } | null };
  disk: {
    path: string; free_bytes: number | null; total_bytes: number | null;
    level?: "ok" | "low" | "protect"; warn_below?: number; protect_below?: number;
    lost?: { since: string; count: number } | null; // results that could not be stored, while it lasts
    // finished is empty while it runs; complete false: it was cut short and goes on with the next one
    cleanup?: { started: string; finished: string; cutoff: string; removed: number; complete: boolean; error: string } | null;
  };
  // config_only: the backup holds the config files only; restoring it leaves the database alone.
  // restorable false: a default restore would refuse or change nothing right now; problem says why.
  latest_backup: { path: string; created_at: string | null; app_version: string | null; config_only?: boolean; restorable?: boolean; problem?: string } | null;
  notifications: { count_24h: number; last: { time: string; channel: string; error: string } | null; channels?: { channel: string; last_ok: string | null; last_failed: string | null; failing: boolean }[] };
  collection: {
    by_kind: Record<string, number>;
    stale: number;
    unknown_checks: UnknownCheck[];
  };
  platform_events: { open: PlatformEventOpen[]; recent: PlatformEventRecent[] };
}
