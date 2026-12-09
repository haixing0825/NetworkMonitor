export type BackendStatus = "up" | "down" | "unknown" | "disabled";
/** UI status: backend status plus derived slow-warning and upstream-suppressed states. */
export type UiStatus = BackendStatus | "warn" | "suppressed";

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
  muted_until?: string;
  notes?: string;
  snmp_critical_ports?: string;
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
