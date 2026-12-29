import { ApiError, isReadonlyMode } from "./client";
import { localV44Api } from "./localV44";
import type {
  ClipboardCopyResponse,
  CredentialHistoryEntry,
  CredentialSetMeta,
  ExpiringCredentialItem,
  HostImportUploadResponse,
  RevealPasswordResponse,
  VaultRestoreInspectResponse,
  VaultStatusResponse,
} from "../types/v44";

export const HOST_SESSION_HEADER = "X-NM-Host-Session";

export class HostNotRunningError extends Error {
  readonly code = "HOST_NOT_RUNNING";
  constructor(message = "保险箱与会话宿主服务未启动（监控与资产台账浏览不受影响）") {
    super(message);
    this.name = "HostNotRunningError";
  }
}

export class VaultRateLimitError extends Error {
  readonly code = "RETRY_LATER";
  constructor(public retryAfterSeconds: number, message?: string) {
    super(message || `尝试次数过多，请 ${retryAfterSeconds} 秒后重试`);
    this.name = "VaultRateLimitError";
  }
}

interface HostSessionState {
  hostUrl: string;
  token: string;
}

// Session credentials stay strictly in ephemeral module memory (never Pinia, never localStorage).
let activeSession: HostSessionState | null = null;
let inflightExchange: Promise<HostSessionState> | null = null;

export function resetHostSession(): void {
  activeSession = null;
  inflightExchange = null;
}

function isHostNotRunningPayload(err: unknown): boolean {
  if (err instanceof HostNotRunningError) return true;
  if (err instanceof ApiError) {
    if (err.status === 503 || err.status === 502) return true;
    const raw = JSON.stringify(err.body ?? "") + " " + err.message;
    if (raw.includes("HOST_NOT_RUNNING")) return true;
  }
  return false;
}

function parseErrorMessage(status: number, body: unknown): string {
  if (body && typeof body === "object") {
    const rec = body as Record<string, unknown>;
    if (typeof rec.message === "string" && rec.message) return rec.message;
    if (typeof rec.detail === "string" && rec.detail) return rec.detail;
    if (rec.detail && typeof rec.detail === "object" && "message" in (rec.detail as Record<string, unknown>)) {
      return String((rec.detail as Record<string, unknown>).message);
    }
  }
  if (status === 401) return "会话宿主令牌已失效，请重试";
  if (status === 403) return "操作被安全策略拒绝";
  if (status === 423) return "保险箱已锁定，请先解锁";
  return `会话宿主请求失败（HTTP ${status}）`;
}

function parseRetryAfter(response: Response, body: unknown): number {
  const hdr = response.headers.get("retry-after");
  if (hdr && /^\d+$/.test(hdr.trim())) return Math.max(1, Number(hdr.trim()));
  if (body && typeof body === "object") {
    const rec = body as Record<string, unknown>;
    const detail = (rec.detail && typeof rec.detail === "object" ? (rec.detail as Record<string, unknown>) : rec);
    const secs = Number(detail.retry_after_seconds ?? detail.retry_after ?? rec.retry_after_seconds);
    if (Number.isFinite(secs) && secs > 0) return Math.ceil(secs);
  }
  return 30;
}

async function ensureHostSession(forceRefresh = false): Promise<HostSessionState> {
  if (isReadonlyMode()) {
    throw new ApiError(403, "只读模式不支持访问本地会话宿主");
  }
  if (!forceRefresh && activeSession) return activeSession;
  if (inflightExchange) return inflightExchange;

  inflightExchange = (async () => {
    try {
      const ticketRes = await localV44Api.issueSessionHostTicket();
      const base = ticketRes.host_url.replace(/\/+$/, "");
      let exchangeRes: Response;
      try {
        exchangeRes = await fetch(`${base}/api/host/auth/exchange`, {
          method: "POST",
          headers: {
            Accept: "application/json",
            "Content-Type": "application/json",
          },
          body: JSON.stringify({ ticket: ticketRes.ticket }),
        });
      } catch {
        throw new HostNotRunningError();
      }

      const type = exchangeRes.headers.get("content-type") || "";
      const payload: unknown = type.includes("application/json")
        ? await exchangeRes.json().catch(() => null)
        : await exchangeRes.text();
      if (!exchangeRes.ok) {
        if (exchangeRes.status === 503) throw new HostNotRunningError();
        throw new ApiError(exchangeRes.status, parseErrorMessage(exchangeRes.status, payload), payload);
      }

      const rec = (payload && typeof payload === "object" ? payload : {}) as Record<string, unknown>;
      const token = String(rec.session_token ?? rec.host_session ?? rec.token ?? "");
      if (!token) throw new ApiError(500, "会话宿主未返回有效会话令牌");
      activeSession = { hostUrl: base, token };
      return activeSession;
    } catch (err) {
      if (isHostNotRunningPayload(err)) throw new HostNotRunningError();
      throw err;
    } finally {
      inflightExchange = null;
    }
  })();

  return inflightExchange;
}

interface HostRequestOptions {
  body?: unknown;
  raw?: BodyInit;
  headers?: Record<string, string>;
  responseType?: "json" | "blob";
  retryOnUnauthorized?: boolean;
}

async function hostRequest<T>(method: string, path: string, options: HostRequestOptions = {}): Promise<T> {
  const session = await ensureHostSession(false);
  const headers: Record<string, string> = {
    Accept: options.responseType === "blob" ? "*/*" : "application/json",
    [HOST_SESSION_HEADER]: session.token,
    ...(options.headers ?? {}),
  };
  const hasJson = options.body !== undefined && options.raw === undefined;
  if (hasJson && !headers["Content-Type"]) {
    headers["Content-Type"] = "application/json";
  }

  let response: Response;
  try {
    response = await fetch(`${session.hostUrl}${path}`, {
      method,
      headers,
      body: options.raw ?? (hasJson ? JSON.stringify(options.body) : undefined),
    });
  } catch {
    activeSession = null;
    throw new HostNotRunningError();
  }

  if (response.status === 401 && options.retryOnUnauthorized !== false) {
    activeSession = null;
    await ensureHostSession(true);
    return hostRequest<T>(method, path, { ...options, retryOnUnauthorized: false });
  }

  if (options.responseType === "blob" && response.ok) {
    return (await response.blob()) as unknown as T;
  }

  const contentType = response.headers.get("content-type") || "";
  const payload: unknown = contentType.includes("application/json")
    ? await response.json().catch(() => null)
    : await response.text();

  if (response.status === 429) {
    const secs = parseRetryAfter(response, payload);
    throw new VaultRateLimitError(secs, parseErrorMessage(429, payload));
  }

  if (!response.ok) {
    throw new ApiError(response.status, parseErrorMessage(response.status, payload), payload);
  }

  return payload as T;
}

export const sessionHostApi = {
  getVaultStatus(): Promise<VaultStatusResponse> {
    return hostRequest<VaultStatusResponse>("GET", "/api/host/vault/status");
  },

  initVault(masterPassword: string): Promise<VaultStatusResponse> {
    return hostRequest<VaultStatusResponse>("POST", "/api/host/vault/init", {
      body: { master_password: masterPassword },
    });
  },

  unlockVault(masterPassword: string): Promise<VaultStatusResponse> {
    return hostRequest<VaultStatusResponse>("POST", "/api/host/vault/unlock", {
      body: { master_password: masterPassword },
    });
  },

  lockVault(): Promise<VaultStatusResponse> {
    return hostRequest<VaultStatusResponse>("POST", "/api/host/vault/lock", { body: {} });
  },

  changeMasterPassword(currentPassword: string, newPassword: string): Promise<{ ok?: boolean }> {
    return hostRequest<{ ok?: boolean }>("POST", "/api/host/vault/master-password", {
      body: { current_password: currentPassword, new_password: newPassword },
    });
  },

  patchVaultSettings(settings: { dpapi_enabled?: boolean }): Promise<VaultStatusResponse> {
    return hostRequest<VaultStatusResponse>("PATCH", "/api/host/vault/settings", {
      body: settings,
    });
  },

  async listCredentialSets(assetId: string): Promise<CredentialSetMeta[]> {
    const q = new URLSearchParams({ asset_id: assetId }).toString();
    const res = await hostRequest<CredentialSetMeta[] | { items?: CredentialSetMeta[]; sets?: CredentialSetMeta[] }>(
      "GET",
      `/api/host/vault/sets?${q}`,
    );
    if (Array.isArray(res)) return res;
    return res.items ?? res.sets ?? [];
  },

  putCredentialSlot(
    setId: string,
    slot: "A" | "B",
    body: {
      asset_id?: string;
      username?: string;
      password: string;
      expiry_policy?: string | null;
      expires_at?: string | null;
      label?: string;
    },
  ): Promise<CredentialSetMeta> {
    return hostRequest<CredentialSetMeta>(
      "PUT",
      `/api/host/vault/sets/${encodeURIComponent(setId)}/slots/${slot}`,
      { body },
    );
  },

  copyCredentialSlot(setId: string, slot: "A" | "B"): Promise<ClipboardCopyResponse> {
    return hostRequest<ClipboardCopyResponse>(
      "POST",
      `/api/host/vault/sets/${encodeURIComponent(setId)}/slots/${slot}/copy`,
      { body: {} },
    );
  },

  clearClipboard(): Promise<{ cleared?: boolean }> {
    return hostRequest<{ cleared?: boolean }>("POST", "/api/host/vault/clipboard/clear", { body: {} });
  },

  /** Scheme A: requires re-entering master_password; returns ephemeral password with <=15s TTL. */
  revealCredentialSlot(setId: string, slot: "A" | "B", masterPassword: string): Promise<RevealPasswordResponse> {
    return hostRequest<RevealPasswordResponse>(
      "POST",
      `/api/host/vault/sets/${encodeURIComponent(setId)}/slots/${slot}/reveal`,
      { body: { master_password: masterPassword } },
    );
  },

  reportLoginResult(setId: string, slot: "A" | "B", success = true): Promise<CredentialSetMeta> {
    return hostRequest<CredentialSetMeta>(
      "POST",
      `/api/host/vault/sets/${encodeURIComponent(setId)}/login-result`,
      { body: { slot, success } },
    );
  },

  registerRotation(
    setId: string,
    body: {
      target_slot: "A" | "B";
      new_password?: string;
      confirm_switch?: boolean;
      expiry_policy?: string | null;
      expires_at?: string | null;
      note?: string;
    },
  ): Promise<CredentialSetMeta> {
    return hostRequest<CredentialSetMeta>(
      "POST",
      `/api/host/vault/sets/${encodeURIComponent(setId)}/rotation`,
      { body },
    );
  },

  async getCredentialHistory(setId: string): Promise<CredentialHistoryEntry[]> {
    const res = await hostRequest<CredentialHistoryEntry[] | { items?: CredentialHistoryEntry[] }>(
      "GET",
      `/api/host/vault/sets/${encodeURIComponent(setId)}/history`,
    );
    return Array.isArray(res) ? res : (res.items ?? []);
  },

  async getExpiringCredentials(): Promise<ExpiringCredentialItem[]> {
    const res = await hostRequest<ExpiringCredentialItem[] | { items?: ExpiringCredentialItem[] }>(
      "GET",
      "/api/host/vault/expiring",
    );
    return Array.isArray(res) ? res : (res.items ?? []);
  },

  exportVaultBackup(backupPassword: string): Promise<Blob> {
    return hostRequest<Blob>("POST", "/api/host/vault/backup", {
      body: { backup_password: backupPassword },
      responseType: "blob",
    });
  },

  inspectVaultRestore(fileBytes: ArrayBuffer, backupPassword: string): Promise<VaultRestoreInspectResponse> {
    return hostRequest<VaultRestoreInspectResponse>("POST", "/api/host/vault/restore/inspect", {
      raw: fileBytes,
      headers: {
        "Content-Type": "application/octet-stream",
        "X-NM-Backup-Password": backupPassword,
      },
    });
  },

  commitVaultRestore(body: { restore_token?: string; backup_password?: string; mode?: "merge" | "replace" }): Promise<{ ok?: boolean; restored_sets?: number }> {
    return hostRequest<{ ok?: boolean; restored_sets?: number }>("POST", "/api/host/vault/restore/commit", {
      body,
    });
  },

  /** Strict raw octet-stream upload (never multipart/FormData) to prevent disk spill on host. */
  async uploadImportRaw(file: File): Promise<HostImportUploadResponse> {
    const buf = typeof file.arrayBuffer === "function" ? await file.arrayBuffer() : file;
    return hostRequest<HostImportUploadResponse>("POST", "/api/host/imports", {
      raw: buf,
      headers: {
        "Content-Type": "application/octet-stream",
        "X-File-Name": encodeURIComponent(file.name),
      },
    });
  },

  updateImportMapping(
    importId: string,
    body: { sheet?: string; mapping: Record<string, string> },
  ): Promise<HostImportUploadResponse> {
    return hostRequest<HostImportUploadResponse>(
      "PUT",
      `/api/host/imports/${encodeURIComponent(importId)}/mapping`,
      { body },
    );
  },

  deleteImport(importId: string): Promise<{ deleted?: boolean }> {
    return hostRequest<{ deleted?: boolean }>(
      "DELETE",
      `/api/host/imports/${encodeURIComponent(importId)}`,
    );
  },
};
