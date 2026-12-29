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

export interface CapabilitiesResponse {
  contract_version: number;
  app_version: string;
  platform: string;
  features: CapabilitiesFeatures;
  limits: CapabilitiesLimits;
}

export interface AssetEndpoint {
  endpoint_id: string;
  protocol: string;
  host: string;
  port?: number | null;
  path?: string | null;
  url?: string | null;
  display_address?: string | null;
  label?: string | null;
  is_primary?: boolean;
  credential_set_id?: string | null;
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
  device_type?: string | null;
  device_role?: string | null;
  group?: string | null;
  location?: string | null;
  owner?: string | null;
  vendor?: string | null;
  model?: string | null;
  asset_tag?: string | null;
  notes?: string | null;
  frequent?: boolean;
  primary_address?: string | null;
  management_url?: string | null;
  endpoints?: AssetEndpoint[];
  target_keys?: string[];
  credential_summary?: AssetCredentialSummary | null;
}

export interface LedgerAssetsResponse {
  items: LedgerAsset[];
  next_cursor?: string | null;
  total?: number;
}

export interface LauncherOpenRequest {
  asset_id?: string;
  endpoint_id?: string;
  target_key?: string;
  protocol?: string;
}

export interface LauncherOpenResponse {
  mode: string;
  session_id?: string | null;
  degraded_reason?: string | null;
  message?: string | null;
}

export interface SessionHostTicket {
  host_url: string;
  ticket: string;
  expires_at: string;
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

export interface ImportPrecheckRow {
  row_index: number;
  action: "create" | "update" | "skip" | "error";
  name?: string;
  address?: string;
  normalized_url?: string;
  reason?: string;
  password_differs?: boolean;
  existing_asset_id?: string | null;
  conflict_fields?: string[];
}

export interface ImportPrecheckResponse {
  import_id: string;
  summary: {
    create: number;
    update: number;
    skip: number;
    error: number;
  };
  rows: ImportPrecheckRow[];
  errors?: string[];
}

export interface ImportCommitResponse {
  import_id: string;
  created: number;
  updated: number;
  skipped: number;
  failed: number;
  errors?: string[];
}
