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
  /** Sanitized display name for legacy targets whose name carries credentials; edit/API still uses `key`. */
  name_display?: string;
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
  /** P1-1: existing targets whose monitoring URL still carries inline user:pass@ credentials. */
  credential_url_warnings?: { count: number; names: string[] };
}

export type SnmpReadonlyState = "confirmed" | "unconfirmed" | "invalidated";

export interface SnmpReadonlyStatus {
  target_ref: string;
  target_key: string;
  name: string;
  group: string;
  device_role: string;
  snmp_version: string;
  status: SnmpReadonlyState;
  reason: string;
  custom_profiles_changed?: boolean;
  confirmed_at: string | null;
  confirmed_by: string;
  note: string;
}

export type SnmpInspectionMetricKey =
  | "identity"
  | "uptime"
  | "resources"
  | "temperature"
  | "critical_ports"
  | "hardware"
  | "bandwidth"
  | "port_quality"
  | "optical_ddm";

export type SnmpChannelKey = "wechat" | "dingtalk" | "feishu" | "custom";
export type SnmpReportMode = "summary" | "detailed";
export type SnmpScopeType = "all" | "groups" | "targets";

/** Exact 15 whitelisted fields accepted by POST/PUT /api/local/snmp-inspections/plans. */
export interface SnmpInspectionPlanDraft {
  name: string;
  enabled: boolean;
  schedule_times: string[];
  scope_type: SnmpScopeType;
  scope_refs: string[];
  metrics: SnmpInspectionMetricKey[];
  report_mode: SnmpReportMode;
  max_segments_per_batch: number;
  channels: SnmpChannelKey[];
  hide_address: boolean;
  send_when_all_normal: boolean;
  cutoff_minutes: number;
  catchup_enabled: boolean;
  catchup_window_minutes: number;
  retention_days: number;
}

export interface SnmpInspectionPlan extends SnmpInspectionPlanDraft {
  plan_id: string;
  effective_from: string;
  created_at: string;
  updated_at: string;
  next_run_at: string | null;
  latest_cutoff_at: string | null;
  eligible_target_count: number;
  unconfirmed_target_count: number;
}

export interface SnmpPlansListResponse {
  plans: SnmpInspectionPlan[];
  channel_readiness: Record<SnmpChannelKey, boolean>;
  daily_report_enabled: boolean;
  daily_report_time: string;
}

export interface SnmpPlanConflictResult {
  conflict: boolean;
  conflict_message: string;
  capacity_warning: boolean;
  capacity_message: string;
  eligible_target_count: number;
  unconfirmed_target_count: number;
  estimated_seconds: number;
}

export interface SnmpReportSegment {
  report_mode: string;
  channel: string;
  segment_index: number;
  segment_total: number;
  title: string;
  content_markdown: string;
}

export interface SnmpSummaryCounts {
  planned: number;
  valid: number;
  failed: number;
  cutoff_incomplete: number;
  skipped: number;
  abnormal: number;
  warning: number;
  data_incomplete: number;
  normal: number;
}

export interface SnmpPreviewResult {
  mode: string;
  simulated: boolean;
  run_id: string | null;
  summary_counts: SnmpSummaryCounts;
  segments: SnmpReportSegment[];
}

export interface SnmpTestPushChannelResult {
  channel: SnmpChannelKey | string;
  label: string;
  state: "sent" | "failed" | "unknown";
  error: string;
}

export interface SnmpResendResult {
  run_id: string;
  send_batch_id: string;
  queued: number;
  webhook_changed_channels?: string[];
  requires_confirm?: boolean;
}

export interface SnmpChannelDeliverySummary {
  channel: SnmpChannelKey | string;
  label: string;
  sent: number;
  failed: number;
  unknown: number;
  pending: number;
  total: number;
}

export interface SnmpInspectionRunSummary {
  run_id: string;
  plan_id: string;
  plan_name: string;
  trigger_kind: "scheduled" | "catchup" | "manual" | string;
  plan_date: string;
  slot_time: string;
  scheduled_at: string | null;
  started_at: string;
  cutoff_at: string;
  finished_at: string | null;
  collection_status: string;
  delivery_status: string;
  skip_reason: string;
  report_mode: SnmpReportMode | string;
  hide_address: boolean;
  send_on_complete: boolean;
  summary_counts: SnmpSummaryCounts;
  delivery_summary?: { channels: SnmpChannelDeliverySummary[] };
}

export interface SnmpInspectionItem {
  run_id: string;
  target_ref: string;
  asset_id: string;
  target_key: string;
  target_name: string;
  display_name: string;
  target_group: string;
  target_addr: string;
  device_role: string;
  collection_status: "valid" | "failed" | "cutoff_incomplete" | "skipped" | string;
  conclusion: "abnormal" | "warning" | "data_incomplete" | "normal" | "" | string;
  tags: string[];
  in_maintenance: boolean;
  started_at: string | null;
  finished_at: string | null;
  latency_ms: number | null;
  error_kind: string;
  error_msg: string;
  metrics: Record<string, unknown>;
  diff: Record<string, unknown>;
}

export interface SnmpInspectionDelivery {
  delivery_id: string;
  send_batch_id: string;
  run_id: string;
  is_resend: boolean;
  channel: SnmpChannelKey | string;
  webhook_hash: string;
  report_mode: string;
  segment_index: number;
  segment_total: number;
  status: "pending" | "sending" | "sent" | "failed" | "unknown" | string;
  retryable: boolean;
  attempts: number;
  max_attempts: number;
  last_error: string;
  expires_at: string;
  next_retry_at: string | null;
  sent_at: string | null;
  updated_at: string;
}

export interface SnmpInspectionRunDetail extends SnmpInspectionRunSummary {
  items: SnmpInspectionItem[];
  reports: SnmpReportSegment[];
  deliveries: SnmpInspectionDelivery[];
}

export interface SnmpInspectionSseEvent {
  type: "snmp_inspection_run_updated" | "snmp_inspection_delivery_updated";
  run_id: string;
  plan_id: string;
  collection_status?: string;
  delivery_status?: string;
  summary_counts?: SnmpSummaryCounts;
}
