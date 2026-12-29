import { api, encodeKey, isReadonlyMode } from "./client";
import type {
  CapabilitiesResponse,
  ImportCommitResponse,
  ImportPrecheckResponse,
  LauncherOpenRequest,
  LauncherOpenResponse,
  LedgerAsset,
  LedgerAssetsResponse,
  SessionHostTicket,
} from "../types/v44";

export interface LedgerListQuery {
  q?: string;
  group?: string;
  frequent?: boolean;
  cursor?: string;
  limit?: number;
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

  getLedgerAsset(assetId: string): Promise<LedgerAsset> {
    return api.get<LedgerAsset>(`/ledger/assets/${encodeKey(assetId)}`);
  },

  createLedgerAsset(body: Partial<LedgerAsset>): Promise<LedgerAsset> {
    return api.post<LedgerAsset>("/ledger/assets", body);
  },

  patchLedgerAsset(assetId: string, body: Partial<LedgerAsset> & { revision: number }): Promise<LedgerAsset> {
    return api.patch<LedgerAsset>(`/ledger/assets/${encodeKey(assetId)}`, body);
  },

  deleteLedgerAsset(assetId: string): Promise<{ deleted?: boolean }> {
    return api.delete<{ deleted?: boolean }>(`/ledger/assets/${encodeKey(assetId)}`);
  },

  exportLedgerUrl(format: "csv" | "xlsx"): string {
    if (isReadonlyMode()) return "";
    return api.url("/ledger/export", { format });
  },

  openLauncher(payload: LauncherOpenRequest): Promise<LauncherOpenResponse> {
    return api.post<LauncherOpenResponse>("/launcher/open", payload);
  },

  precheckImport(importId: string, body?: Record<string, unknown>): Promise<ImportPrecheckResponse> {
    return api.post<ImportPrecheckResponse>(`/ledger/imports/${encodeKey(importId)}/precheck`, body ?? {});
  },

  commitImport(
    importId: string,
    body: {
      row_decisions?: Record<string, "create" | "update" | "skip">;
      password_overwrite_rows?: number[];
    },
  ): Promise<ImportCommitResponse> {
    return api.post<ImportCommitResponse>(`/ledger/imports/${encodeKey(importId)}/commit`, body);
  },

  issueSessionHostTicket(): Promise<SessionHostTicket> {
    return api.post<SessionHostTicket>("/session-host/ticket");
  },
};
