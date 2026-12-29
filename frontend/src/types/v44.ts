/** V4.4 Phase 1 unified asset ledger, session host vault, launcher, capabilities and import contracts. */

export interface FeatureCapability {
  supported: boolean;
  reason?: string | null;
  message?: string | null;
  fallback?: string | null;
}

export interface CapabilitiesFeatures {
  embedded_tabs?: FeatureCapability;
  isolated_session?: FeatureCapability;
  web_autofill?: FeatureCapability;
  cert_pinning?: FeatureCapability;
  external_open?: FeatureCapability;
  protected_copy?: FeatureCapability;
  ssh_external?: FeatureCapability;
  ssh_embedded?: FeatureCapability;
  rdp?: FeatureCapability;
  vault?: FeatureCapability;
  excel_import?: FeatureCapability;
  [key: string]: FeatureCapability | undefined;
}

export interface CapabilitiesLimits {
  session_tabs_max: number;
  clipboard_clear_seconds: number;
  vault_idle_lock_seconds: number;
  import_max_bytes: number;
  import_max_rows: number;
}

export interface CapabilitiesPlatformInfo {
  os?: string;
  distro?: string;
  arch?: string;
  session?: string;
  shell?: string;
}

export interface CapabilitiesResponse {
  contract_version: number;
  app_version: string;
  platform: string | CapabilitiesPlatformInfo;
  features: CapabilitiesFeatures;
  limits: CapabilitiesLimits;
}

export type LedgerDeviceType = "switch" | "server" | "other";
export type LedgerConflictAction = "use_ledger" | "use_monitor";
export type EndpointKind = "web" | "ssh" | "rdp";
export type EndpointScheme = "http" | "https" | "ssh" | "rdp";

export interface AssetEndpoint {
  endpoint_id?: string;
  label?: string | null;
  kind?: EndpointKind | string;
  scheme?: EndpointScheme | string;
  host: string;
  port?: number | null;
  path?: string | null;
  username_hint?: string | null;
  is_primary?: boolean | 0 | 1;
  allow_http_autofill?: boolean | 0 | 1;
  sort_order?: number;
  /** Compatibility fields (computed or legacy mocks). */
  protocol?: string;
  url?: string | null;
  display_address?: string | null;
  credential_set_id?: string | null;
}

export interface LedgerEndpointPayload {
  endpoint_id?: string;
  label?: string;
  kind?: EndpointKind | string;
  scheme?: EndpointScheme | string;
  host?: string;
  port?: number | null;
  path?: string;
  username_hint?: string;
  is_primary?: boolean;
  allow_http_autofill?: boolean;
  url?: string;
}

export interface AssetCredentialSummary {
  has_credential?: boolean;
  active_slot?: "A" | "B" | "unknown";
  slot_a_has_value?: boolean;
  slot_b_has_value?: boolean;
  expires_at?: string | null;
  expiry_policy?: string | null;
  expiry_status?: "ok" | "expiring" | "expired" | "unknown" | string | null;
}

export interface LedgerAsset {
  asset_id: string;
  revision: number;
  name: string;
  group_name?: string | null;
  device_type?: LedgerDeviceType | string | null;
  mgmt_ip?: string | null;
  asset_tag?: string | null;
  location?: string | null;
  owner?: string | null;
  warranty_until?: string | null;
  notes?: string | null;
  frequent?: boolean | 0 | 1;
  archived?: boolean | 0 | 1;
  monitor_check_id?: string | null;
  sync_conflict?: Record<string, unknown> | boolean | null;
  endpoints?: AssetEndpoint[];
  /** Compatibility optional fields. */
  group?: string | null;
  device_role?: string | null;
  vendor?: string | null;
  model?: string | null;
  primary_address?: string | null;
  management_url?: string | null;
  target_keys?: string[];
  credential_summary?: AssetCredentialSummary | null;
}

export interface LedgerAssetWritePayload {
  name?: string;
  group_name?: string;
  device_type?: LedgerDeviceType | string;
  mgmt_ip?: string;
  asset_tag?: string;
  location?: string;
  owner?: string;
  warranty_until?: string;
  notes?: string;
  frequent?: boolean;
  endpoints?: LedgerEndpointPayload[];
  /** Legacy alias mapped to `group_name` during sanitization. */
  group?: string;
}

export interface LedgerAssetPatchPayload extends LedgerAssetWritePayload {
  revision: number;
  conflict_action?: LedgerConflictAction;
}

export interface LedgerAssetsResponse {
  items: LedgerAsset[];
  next_cursor?: string | null;
  total: number;
}

export interface LauncherOpenRequest {
  endpoint_id: string;
  asset_id?: string;
}

export interface LauncherOpenResponse {
  mode: string;
  session_id?: string | null;
  degraded_reason?: string | null;
  message?: string | null;
}

export interface SessionHostTicket {
  ticket: string;
  expires_in?: number;
  host_url: string;
  contract_version?: number;
  reload_required?: boolean;
  expires_at?: string;
}

export type VaultState = "uninitialized" | "locked" | "unlocked";

export interface VaultStatusResponse {
  state: VaultState;
  idle_remaining_seconds?: number | null;
  dpapi_enabled?: boolean;
  backup_exported?: boolean;
}

export interface VaultSlotMeta {
  slot?: "A" | "B";
  has_value: boolean;
  changed_at?: string | null;
  expires_at?: string | null;
  expiry_policy?: string | null;
  last_success_at?: string | null;
}

/** Strict metadata-only credential set (never carries plaintext password). */
export interface CredentialSetMeta {
  set_id: string;
  asset_id: string;
  endpoint_id?: string | null;
  label?: string | null;
  username: string;
  active_slot: "A" | "B" | "unknown";
  slot_a: VaultSlotMeta;
  slot_b: VaultSlotMeta;
  updated_at?: string | null;
}

export interface ClipboardCopyResponse {
  copied: boolean;
  clear_after_seconds: number;
  warning?: string | null;
}

export interface RevealPasswordResponse {
  password: string;
  ttl_seconds: number;
}

export interface CredentialHistoryEntry {
  id?: string;
  action: string;
  slot?: "A" | "B" | string | null;
  at: string;
  detail?: string | null;
  note?: string | null;
}

export interface ExpiringCredentialItem {
  set_id: string;
  asset_id: string;
  asset_name: string;
  username?: string | null;
  slot: "A" | "B" | string;
  expires_at: string;
  days_left: number;
  status?: "expired" | "expiring" | string;
  expiry_policy?: string | null;
}

export interface VaultRestoreInspectResponse {
  restore_token?: string;
  asset_count?: number;
  set_count?: number;
  created_at?: string | null;
  warnings?: string[];
  summary?: string;
}

export interface ImportNormalizedSample {
  row_index: number;
  name?: string;
  normalized_url?: string;
  protocol?: string;
  port?: number | null;
  password_detected?: boolean;
}

export interface HostImportUploadResponse {
  import_id: string;
  filename?: string;
  sheets?: string[];
  selected_sheet?: string;
  headers: string[];
  sample_rows?: Record<string, string>[];
  suggested_mapping?: Record<string, string>;
  password_columns?: string[];
  normalized_preview?: ImportNormalizedSample[];
  total_rows?: number;
}

export interface ImportPrecheckMatch {
  asset_id: string;
  name: string;
  revision: number;
}

export type ImportPrecheckLevel =
  | "same_endpoint"
  | "same_asset_tag"
  | "same_mgmt_ip"
  | "same_name"
  | "none";

export interface ImportPrecheckRow {
  row_no: number;
  name: string;
  mgmt_ip?: string | null;
  status: "new" | "conflict" | "error";
  level: ImportPrecheckLevel | string;
  matches: ImportPrecheckMatch[];
  duplicate_of_row?: number | null;
  suggested_action: "create" | "update" | "skip";
  decision_required: boolean;
  credential_slots?: string[];
  errors?: string[];
  /** Optional display helpers if provided by host/backend. */
  address?: string | null;
  normalized_url?: string | null;
}

export interface ImportPrecheckResponse {
  import_id: string;
  filename?: string;
  total: number;
  precheck_digest: string;
  counts: {
    new: number;
    conflict: number;
    error: number;
  };
  pending_operations?: number;
  rows: ImportPrecheckRow[];
}

export interface ImportCommitDecision {
  row_no: number;
  action: "create" | "update" | "skip";
  asset_id?: string;
}

export interface ImportCommitRequest {
  idempotency_key: string;
  precheck_digest: string;
  decisions: ImportCommitDecision[];
  create_monitors: boolean;
}

export interface ImportCommitResultItem {
  row_no?: number;
  action?: string;
  status?: string;
  asset_id?: string;
  name?: string;
  error?: string;
  errors?: string[];
}

export interface ImportCommitResponse {
  batch_id: string;
  created: number;
  updated: number;
  skipped: number;
  errors: number | string[];
  monitors_created?: number;
  not_monitored_rows?: number[];
  credentials?: "active" | "pending" | "none" | string;
  items?: ImportCommitResultItem[];
}
