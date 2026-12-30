import { ApiError, extractApiErrorInfo, isReadonlyMode } from "./client";
import { localV44Api } from "./localV44";
import type {
  BrowserLayoutPayload,
  BrowserStatusResponse,
  BrowserTabCreateRequest,
  BrowserTabResponse,
  CertPinEntry,
  ClipboardCopyResponse,
  CredentialHistoryEntry,
  CredentialSetMeta,
  ExpiringCredentialItem,
  HostImportUploadResponse,
  RevealPasswordResponse,
  SshSessionCreateRequest,
  SshSessionInfo,
  SshSessionResponse,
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

export class HostReloadRequiredError extends Error {
  readonly code = "HOST_RELOAD_REQUIRED";
  constructor(
    message = "会话宿主刚就绪或端口已更新，当前页面安全策略（CSP）尚未放行新端口，请刷新页面后重试",
  ) {
    super(message);
    this.name = "HostReloadRequiredError";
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
    if (err.code === "HOST_NOT_RUNNING") return true;
    if (err.status === 503 || err.status === 502) return true;
    const raw = JSON.stringify(err.body ?? "") + " " + err.message;
    if (raw.includes("HOST_NOT_RUNNING")) return true;
  }
  return false;
}

function hostStatusFallback(status: number): string {
  if (status === 401) return "会话宿主令牌已失效，请重试";
  if (status === 403) return "操作被安全策略拒绝";
  if (status === 423) return "保险箱已锁定，请先解锁";
  return `会话宿主请求失败（HTTP ${status}）`;
}

function parseHostError(status: number, body: unknown): { code: string; message: string } {
  return extractApiErrorInfo(status, body, hostStatusFallback);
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
      if (ticketRes.reload_required) {
        throw new HostReloadRequiredError();
      }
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
        const errInfo = parseHostError(exchangeRes.status, payload);
        throw new ApiError(exchangeRes.status, errInfo.message, payload, errInfo.code);
      }

      const rec = (payload && typeof payload === "object" ? payload : {}) as Record<string, unknown>;
      const token = String(rec.session_token ?? rec.host_session ?? rec.token ?? "");
      if (!token) throw new ApiError(500, "会话宿主未返回有效会话令牌");
      activeSession = { hostUrl: base, token };
      return activeSession;
    } catch (err) {
      if (err instanceof HostReloadRequiredError) throw err;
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
    try {
      const ticketRes = await localV44Api.issueSessionHostTicket();
      if (ticketRes.reload_required) {
        throw new HostReloadRequiredError();
      }
    } catch (ticketErr) {
      if (ticketErr instanceof HostReloadRequiredError) throw ticketErr;
    }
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
    const errInfo = parseHostError(429, payload);
    throw new VaultRateLimitError(secs, errInfo.message);
  }

  if (!response.ok) {
    const errInfo = parseHostError(response.status, payload);
    throw new ApiError(response.status, errInfo.message, payload, errInfo.code);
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

  patchVaultSettings(settings: { dpapi_enabled?: boolean; master_password?: string }): Promise<VaultStatusResponse> {
    return hostRequest<VaultStatusResponse>("PATCH", "/api/host/vault/settings", {
      body: settings,
    });
  },

  async listAllCredentialSets(): Promise<CredentialSetMeta[]> {
    const res = await hostRequest<CredentialSetMeta[] | { items?: CredentialSetMeta[]; sets?: CredentialSetMeta[] }>(
      "GET",
      "/api/host/vault/sets",
    );
    if (Array.isArray(res)) return res;
    return res.items ?? res.sets ?? [];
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

  deleteCredentialSet(setId: string): Promise<{ deleted?: boolean }> {
    return hostRequest<{ deleted?: boolean }>(
      "DELETE",
      `/api/host/vault/sets/${encodeURIComponent(setId)}`,
    );
  },

  exportVaultBackup(masterPassword: string, backupPassword: string): Promise<Blob> {
    return hostRequest<Blob>("POST", "/api/host/vault/backup", {
      body: { master_password: masterPassword, backup_password: backupPassword },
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

  /** Returns ws:// or wss:// base URL derived from the active session host URL. */
  async getHostWsBase(): Promise<string> {
    const session = await ensureHostSession(false);
    return session.hostUrl.replace(/^http:\/\//i, "ws://").replace(/^https:\/\//i, "wss://");
  },

  // --- V4.4 Phase 2: Native multi-WebView2 browser control ------------------
  getBrowserStatus(): Promise<BrowserStatusResponse> {
    return hostRequest<BrowserStatusResponse>("GET", "/api/host/browser/status");
  },

  createBrowserTab(body: BrowserTabCreateRequest): Promise<BrowserTabResponse> {
    return hostRequest<BrowserTabResponse>("POST", "/api/host/browser/tabs", { body });
  },

  async listBrowserTabs(): Promise<BrowserTabResponse[]> {
    const res = await hostRequest<BrowserTabResponse[] | { items?: BrowserTabResponse[] }>(
      "GET",
      "/api/host/browser/tabs",
    );
    return Array.isArray(res) ? res : (res.items ?? []);
  },

  activateBrowserTab(tabId: string): Promise<BrowserTabResponse | { ok?: boolean }> {
    return hostRequest<BrowserTabResponse | { ok?: boolean }>(
      "POST",
      `/api/host/browser/tabs/${encodeURIComponent(tabId)}/activate`,
      { body: {} },
    );
  },

  navigateBrowserTab(
    tabId: string,
    action: "back" | "forward" | "reload",
  ): Promise<BrowserTabResponse | { ok?: boolean }> {
    return hostRequest<BrowserTabResponse | { ok?: boolean }>(
      "POST",
      `/api/host/browser/tabs/${encodeURIComponent(tabId)}/navigate`,
      { body: { action } },
    );
  },

  closeBrowserTab(tabId: string): Promise<{ closed?: boolean; ok?: boolean }> {
    return hostRequest<{ closed?: boolean; ok?: boolean }>(
      "POST",
      `/api/host/browser/tabs/${encodeURIComponent(tabId)}/close`,
      { body: {} },
    );
  },

  autofillBrowserTab(
    tabId: string,
    body: { slot?: "A" | "B"; auto_submit?: boolean; user_triggered: true },
  ): Promise<BrowserTabResponse> {
    return hostRequest<BrowserTabResponse>(
      "POST",
      `/api/host/browser/tabs/${encodeURIComponent(tabId)}/autofill`,
      {
        body: {
          ...(body.slot ? { slot: body.slot } : {}),
          auto_submit: Boolean(body.auto_submit),
          user_triggered: true,
        },
      },
    );
  },

  submitTofuDecision(
    tabId: string,
    body: { decision: "trust" | "cancel"; sha256: string },
  ): Promise<BrowserTabResponse> {
    return hostRequest<BrowserTabResponse>(
      "POST",
      `/api/host/browser/tabs/${encodeURIComponent(tabId)}/tofu-decision`,
      { body },
    );
  },

  updateBrowserLayout(body: BrowserLayoutPayload): Promise<{ ok?: boolean }> {
    return hostRequest<{ ok?: boolean }>("POST", "/api/host/browser/layout", { body });
  },

  clearAllBrowserSessions(): Promise<{ cleared?: boolean; ok?: boolean }> {
    return hostRequest<{ cleared?: boolean; ok?: boolean }>("POST", "/api/host/browser/clear-all", { body: {} });
  },

  async listCertPins(): Promise<CertPinEntry[]> {
    const res = await hostRequest<CertPinEntry[] | { items?: CertPinEntry[] }>("GET", "/api/host/certs/pins");
    return Array.isArray(res) ? res : (res.items ?? []);
  },

  upsertCertPin(body: { host_port: string; sha256: string; subject?: string }): Promise<CertPinEntry> {
    return hostRequest<CertPinEntry>("POST", "/api/host/certs/pins", { body });
  },

  deleteCertPin(hostPort: string): Promise<{ deleted?: boolean }> {
    return hostRequest<{ deleted?: boolean }>("DELETE", `/api/host/certs/pins/${encodeURIComponent(hostPort)}`);
  },

  // --- V4.4 Phase 2: Embedded SSH terminal (Windows & Kylin) ----------------
  createSshSession(body: SshSessionCreateRequest): Promise<SshSessionResponse> {
    return hostRequest<SshSessionResponse>("POST", "/api/host/ssh/sessions", { body });
  },

  trustSshHostKey(
    sessionId: string,
    body: { fingerprint: string; accept_change?: boolean },
  ): Promise<SshSessionResponse> {
    return hostRequest<SshSessionResponse>(
      "POST",
      `/api/host/ssh/sessions/${encodeURIComponent(sessionId)}/trust-host-key`,
      { body: { fingerprint: body.fingerprint, accept_change: Boolean(body.accept_change) } },
    );
  },

  async listSshSessions(): Promise<SshSessionInfo[]> {
    const res = await hostRequest<SshSessionInfo[] | { items?: SshSessionInfo[] }>("GET", "/api/host/ssh/sessions");
    return Array.isArray(res) ? res : (res.items ?? []);
  },

  deleteSshSession(sessionId: string): Promise<{ deleted?: boolean; ok?: boolean }> {
    return hostRequest<{ deleted?: boolean; ok?: boolean }>(
      "DELETE",
      `/api/host/ssh/sessions/${encodeURIComponent(sessionId)}`,
    );
  },
};
