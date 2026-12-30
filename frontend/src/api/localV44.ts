import { api, encodeKey, isReadonlyMode } from "./client";
import type {
  CapabilitiesResponse,
  ImportCommitRequest,
  ImportCommitResponse,
  ImportPrecheckResponse,
  LauncherOpenRequest,
  LauncherOpenResponse,
  LedgerAsset,
  LedgerAssetPatchPayload,
  LedgerAssetsResponse,
  LedgerAssetWritePayload,
  LedgerDeviceType,
  LedgerEndpointPayload,
  LoginAdapterConfig,
  LoginAdapterTemplate,
  RoundGroup,
  SessionHostTicket,
} from "../types/v44";

export interface LedgerListQuery {
  q?: string;
  group?: string;
  frequent?: boolean;
  cursor?: string;
  limit?: number;
}

/** Backend accepts strictly "switch" | "server" | "other". */
export function normalizeLedgerDeviceType(value?: string | null): LedgerDeviceType {
  const v = String(value ?? "").trim().toLowerCase();
  if (v === "switch") return "switch";
  if (v === "server") return "server";
  return "other";
}

function sanitizeEndpointPayload(ep: LedgerEndpointPayload): Record<string, unknown> {
  const out: Record<string, unknown> = {};
  if (ep.endpoint_id !== undefined && ep.endpoint_id !== "") out.endpoint_id = String(ep.endpoint_id);
  if (ep.label !== undefined) out.label = String(ep.label ?? "");
  if (ep.kind !== undefined) out.kind = String(ep.kind);
  if (ep.scheme !== undefined) out.scheme = String(ep.scheme);
  if (ep.host !== undefined) out.host = String(ep.host);
  if (ep.port !== undefined && ep.port !== null && Number.isFinite(Number(ep.port))) {
    out.port = Math.trunc(Number(ep.port));
  }
  if (ep.path !== undefined) out.path = String(ep.path ?? "");
  if (ep.username_hint !== undefined) out.username_hint = String(ep.username_hint ?? "");
  if (ep.is_primary !== undefined) out.is_primary = Boolean(ep.is_primary);
  if (ep.allow_http_autofill !== undefined) out.allow_http_autofill = Boolean(ep.allow_http_autofill);
  if (ep.auto_submit !== undefined) out.auto_submit = Boolean(ep.auto_submit);
  if (ep.adapter_id !== undefined) {
    const trimmed = ep.adapter_id === null ? "" : String(ep.adapter_id).trim();
    out.adapter_id = trimmed ? trimmed : null;
  }
  if (ep.url !== undefined && ep.url !== "") out.url = String(ep.url);
  return out;
}

/** Strictly whitelists backend-accepted asset fields so unknown keys never trigger HTTP 400. */
export function sanitizeLedgerAssetPayload(
  body: LedgerAssetWritePayload | LedgerAssetPatchPayload,
  isPatch: boolean,
): Record<string, unknown> {
  const out: Record<string, unknown> = {};
  if (body.name !== undefined) out.name = String(body.name);
  const groupName = body.group_name !== undefined ? body.group_name : body.group;
  if (groupName !== undefined) out.group_name = String(groupName ?? "");
  if (body.device_type !== undefined) out.device_type = normalizeLedgerDeviceType(body.device_type);
  if (body.mgmt_ip !== undefined) out.mgmt_ip = String(body.mgmt_ip ?? "");
  if (body.asset_tag !== undefined) out.asset_tag = String(body.asset_tag ?? "");
  if (body.location !== undefined) out.location = String(body.location ?? "");
  if (body.owner !== undefined) out.owner = String(body.owner ?? "");
  if (body.warranty_until !== undefined) out.warranty_until = String(body.warranty_until ?? "");
  if (body.notes !== undefined) out.notes = String(body.notes ?? "");
  if (body.frequent !== undefined) out.frequent = Boolean(body.frequent);
  if (Array.isArray(body.endpoints)) {
    out.endpoints = body.endpoints.map(sanitizeEndpointPayload);
  }
  if (isPatch) {
    const patchBody = body as LedgerAssetPatchPayload;
    out.revision = Number(patchBody.revision);
    if (patchBody.conflict_action === "use_ledger" || patchBody.conflict_action === "use_monitor") {
      out.conflict_action = patchBody.conflict_action;
    }
  }
  return out;
}

/** Automatically unwraps `{"asset": {...}}` responses returned by single-asset ledger routes. */
export function unwrapLedgerAsset(res: LedgerAsset | { asset?: LedgerAsset }): LedgerAsset {
  if (res && typeof res === "object" && "asset" in res && res.asset && typeof res.asset === "object") {
    return res.asset;
  }
  return res as LedgerAsset;
}

export const localV44Api = {
  getCapabilities(): Promise<CapabilitiesResponse> {
    return api.get<CapabilitiesResponse>("/capabilities");
  },

  listLedgerAssets(query?: LedgerListQuery): Promise<LedgerAssetsResponse> {
    return api.get<LedgerAssetsResponse>("/ledger/assets", {
      q: query?.q || undefined,
      group: query?.group || undefined,
      frequent: query?.frequent === undefined ? undefined : query.frequent,
      cursor: query?.cursor || undefined,
      limit: query?.limit,
    });
  },

  async getLedgerAsset(assetId: string): Promise<LedgerAsset> {
    const res = await api.get<LedgerAsset | { asset: LedgerAsset }>(`/ledger/assets/${encodeKey(assetId)}`);
    return unwrapLedgerAsset(res);
  },

  async createLedgerAsset(body: LedgerAssetWritePayload): Promise<LedgerAsset> {
    const res = await api.post<LedgerAsset | { asset: LedgerAsset }>(
      "/ledger/assets",
      sanitizeLedgerAssetPayload(body, false),
    );
    return unwrapLedgerAsset(res);
  },

  async patchLedgerAsset(assetId: string, body: LedgerAssetPatchPayload): Promise<LedgerAsset> {
    const res = await api.patch<LedgerAsset | { asset: LedgerAsset }>(
      `/ledger/assets/${encodeKey(assetId)}`,
      sanitizeLedgerAssetPayload(body, true),
    );
    return unwrapLedgerAsset(res);
  },

  /** Daemon DELETE never accepts delete_credentials=true; credential deletion goes directly to sessionHostApi. */
  deleteLedgerAsset(assetId: string): Promise<{ deleted?: boolean }> {
    return api.delete<{ deleted?: boolean }>(`/ledger/assets/${encodeKey(assetId)}`);
  },

  exportLedgerUrl(format: "csv" | "xlsx"): string {
    if (isReadonlyMode()) return "";
    return api.url("/ledger/export", { format });
  },

  openLauncher(payload: LauncherOpenRequest): Promise<LauncherOpenResponse> {
    const body: LauncherOpenRequest = { endpoint_id: String(payload.endpoint_id) };
    if (payload.asset_id) body.asset_id = String(payload.asset_id);
    if (payload.mode === "auto" || payload.mode === "embedded" || payload.mode === "external") {
      body.mode = payload.mode;
    }
    return api.post<LauncherOpenResponse>("/launcher/open", body);
  },

  async listRoundGroups(): Promise<RoundGroup[]> {
    const res = await api.get<{ items?: RoundGroup[] } | RoundGroup[]>("/ledger/round-groups");
    return Array.isArray(res) ? res : (res.items ?? []);
  },

  async createRoundGroup(body: { name: string; asset_ids: string[] }): Promise<RoundGroup> {
    const res = await api.post<{ group?: RoundGroup } | RoundGroup>("/ledger/round-groups", {
      name: String(body.name).trim(),
      asset_ids: body.asset_ids.map(String),
    });
    return "group" in res && res.group ? res.group : (res as RoundGroup);
  },

  async updateRoundGroup(
    groupId: string,
    body: { name?: string; asset_ids?: string[] },
  ): Promise<RoundGroup> {
    const payload: Record<string, unknown> = {};
    if (body.name !== undefined) payload.name = String(body.name).trim();
    if (body.asset_ids !== undefined) payload.asset_ids = body.asset_ids.map(String);
    const res = await api.patch<{ group?: RoundGroup } | RoundGroup>(
      `/ledger/round-groups/${encodeKey(groupId)}`,
      payload,
    );
    return "group" in res && res.group ? res.group : (res as RoundGroup);
  },

  deleteRoundGroup(groupId: string): Promise<{ deleted?: boolean }> {
    return api.delete<{ deleted?: boolean }>(`/ledger/round-groups/${encodeKey(groupId)}`);
  },

  async listLoginAdapters(): Promise<LoginAdapterTemplate[]> {
    const res = await api.get<{ items?: LoginAdapterTemplate[] } | LoginAdapterTemplate[]>("/ledger/adapters");
    return Array.isArray(res) ? res : (res.items ?? []);
  },

  async putLoginAdapter(
    adapterId: string,
    body: { vendor: string; model_pattern: string; config: LoginAdapterConfig },
  ): Promise<LoginAdapterTemplate> {
    const res = await api.put<{ adapter?: LoginAdapterTemplate } | LoginAdapterTemplate>(
      `/ledger/adapters/${encodeKey(adapterId)}`,
      body,
    );
    return "adapter" in res && res.adapter ? res.adapter : (res as LoginAdapterTemplate);
  },

  deleteLoginAdapter(adapterId: string): Promise<{ deleted?: boolean }> {
    return api.delete<{ deleted?: boolean }>(`/ledger/adapters/${encodeKey(adapterId)}`);
  },

  ackLedgerConflicts(body?: { asset_ids?: string[] }): Promise<{ ok?: boolean; acknowledged?: number }> {
    return api.post<{ ok?: boolean; acknowledged?: number }>("/ledger/conflicts/ack", body ?? {});
  },

  precheckImport(importId: string, body?: Record<string, unknown>): Promise<ImportPrecheckResponse> {
    return api.post<ImportPrecheckResponse>(`/ledger/imports/${encodeKey(importId)}/precheck`, body ?? {});
  },

  commitImport(importId: string, body: ImportCommitRequest): Promise<ImportCommitResponse> {
    return api.post<ImportCommitResponse>(`/ledger/imports/${encodeKey(importId)}/commit`, body);
  },

  issueSessionHostTicket(): Promise<SessionHostTicket> {
    return api.post<SessionHostTicket>("/session-host/ticket");
  },
};
