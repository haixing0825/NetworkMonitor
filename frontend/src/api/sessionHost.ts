import { ApiError, extractApiErrorInfo, isReadonlyMode } from "./client";
import { localV44Api } from "./localV44";
import type {
  BrowserAutofillRequest,
  BrowserCertInfo,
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
  SessionBannerState,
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

const KNOWN_BANNER_STATES: ReadonlySet<SessionBannerState> = new Set([
  "IDLE",
  "LOADING",
  "DETECTING_FORM",
  "TLS_SELF_SIGNED_FIRST",
  "TLS_FINGERPRINT_CHANGED",
  "HTTP_PLAINTEXT_WARN",
  "NO_CREDENTIAL",
  "VAULT_LOCKED",
  "FILLED_WAIT_CAPTCHA",
  "FILLED_WAIT_SUBMIT",
  "LOGIN_FAILED_AUTH",
  "LOGIN_SUCCEEDED",
  "FORM_UNRECOGNIZED",
  "ADAPTER_NO_MATCH",
]);

function certStateToBanner(cert?: BrowserCertInfo | null): SessionBannerState | null {
  if (!cert) return null;
  const st = String(cert.state ?? "").trim().toUpperCase();
  if (
    cert.fingerprint_changed ||
    st === "CERT_CHANGED" ||
    st === "CERT_FINGERPRINT_CHANGED" ||
    st === "TLS_FINGERPRINT_CHANGED" ||
    st === "FINGERPRINT_CHANGED"
  ) {
    return "TLS_FINGERPRINT_CHANGED";
  }
  if (
    cert.self_signed ||
    st === "FIRST_VISIT" ||
    st === "CERT_SELF_SIGNED_FIRST" ||
    st === "TLS_SELF_SIGNED_FIRST"
  ) {
    return "TLS_SELF_SIGNED_FIRST";
  }
  return null;
}

export function normalizeBannerState(
  raw?: string | null,
  url?: string,
  cert?: BrowserCertInfo | null,
): SessionBannerState {
  const s = String(raw ?? "").trim().toUpperCase();
  if (s === "CERT_SELF_SIGNED_FIRST" || s === "FIRST_VISIT") return "TLS_SELF_SIGNED_FIRST";
  if (s === "CERT_FINGERPRINT_CHANGED" || s === "CERT_CHANGED" || s === "FINGERPRINT_CHANGED") {
    return "TLS_FINGERPRINT_CHANGED";
  }
  if (KNOWN_BANNER_STATES.has(s as SessionBannerState)) {
    if (s === "IDLE") {
      const fromCert = certStateToBanner(cert);
      if (fromCert) return fromCert;
    }
    return s as SessionBannerState;
  }
  const fromCert = certStateToBanner(cert);
  if (fromCert) return fromCert;
  if (url && url.toLowerCase().startsWith("http://")) return "HTTP_PLAINTEXT_WARN";
  return "IDLE";
}

export function normalizeBrowserCert(raw: unknown): BrowserCertInfo | null {
  if (!raw || typeof raw !== "object") return null;
  const rec = raw as Record<string, unknown>;
  const cn = (rec.cn ?? rec.subject ?? null) as string | null;
  const state = (rec.state ?? null) as string | null;
  const stUpper = String(state ?? "").trim().toUpperCase();
  const fingerprintChanged =
    Boolean(rec.fingerprint_changed) ||
    stUpper === "CERT_CHANGED" ||
    stUpper === "CERT_FINGERPRINT_CHANGED" ||
    stUpper === "TLS_FINGERPRINT_CHANGED" ||
    stUpper === "FINGERPRINT_CHANGED";
  const selfSigned =
    Boolean(rec.self_signed) ||
    stUpper === "FIRST_VISIT" ||
    stUpper === "CERT_SELF_SIGNED_FIRST" ||
    stUpper === "TLS_SELF_SIGNED_FIRST";
  return {
    ...(rec.host_port !== undefined ? { host_port: String(rec.host_port) } : {}),
    cn,
    subject: cn,
    ...(rec.issuer !== undefined ? { issuer: String(rec.issuer) } : {}),
    sha256: String(rec.sha256 ?? ""),
    expected_sha256: (rec.expected_sha256 ?? null) as string | null,
    state,
    ...(rec.valid_from !== undefined ? { valid_from: (rec.valid_from as string | null) ?? null } : {}),
    ...(rec.valid_to !== undefined ? { valid_to: (rec.valid_to as string | null) ?? null } : {}),
    self_signed: selfSigned,
    fingerprint_changed: fingerprintChanged,
  };
}

export function normalizeBrowserTab(raw: unknown): BrowserTabResponse {
  const rec = (raw && typeof raw === "object" ? raw : {}) as Record<string, unknown>;
  const rawBanner =
    rec.banner && typeof rec.banner === "object" ? (rec.banner as Record<string, unknown>) : null;
  const hasCertField = "certificate" in rec || "cert_info" in rec;
  const cert = hasCertField ? normalizeBrowserCert(rec.certificate ?? rec.cert_info) : undefined;
  const rawState = rawBanner?.state ?? rec.banner_state ?? rec.state;
  const rawMessage = rawBanner?.message ?? rec.banner_message ?? rec.message;
  const rawWarnings = Array.isArray(rawBanner?.warnings)
    ? rawBanner.warnings.map(String)
    : Array.isArray(rec.warnings)
      ? rec.warnings.map(String)
      : Array.isArray(rec.banner_warnings)
        ? rec.banner_warnings.map(String)
        : [];
  const url = typeof rec.url === "string" ? rec.url : undefined;

  let normalizedState: SessionBannerState | undefined;
  if (rawState !== undefined && rawState !== null && String(rawState).trim() !== "") {
    normalizedState = normalizeBannerState(String(rawState), url, cert ?? null);
  } else if (cert) {
    const derived = certStateToBanner(cert);
    if (derived) normalizedState = derived;
  }

  const bannerMessage = rawMessage !== undefined && rawMessage !== null ? String(rawMessage) : undefined;

  const out: BrowserTabResponse = {
    ...(rec as unknown as BrowserTabResponse),
    tab_id: String(rec.tab_id ?? ""),
  };

  if (normalizedState !== undefined) {
    out.banner_state = normalizedState;
    out.banner = {
      ...(rawBanner ?? {}),
      state: normalizedState,
      ...(bannerMessage !== undefined ? { message: bannerMessage } : {}),
      warnings: rawWarnings,
    };
  }
  if (bannerMessage !== undefined) {
    out.banner_message = bannerMessage;
  }
  if (rawBanner?.warnings !== undefined || rec.warnings !== undefined || rec.banner_warnings !== undefined) {
    out.banner_warnings = rawWarnings;
    out.warnings = rawWarnings;
  }
  if (hasCertField) {
    out.cert_info = cert ?? null;
    out.certificate = cert ?? null;
  }
  if ("auto_submit_allowed" in rec) {
    out.auto_submit_allowed = Boolean(rec.auto_submit_allowed);
  }
  if ("credential_set_id" in rec) {
    out.credential_set_id = rec.credential_set_id ? String(rec.credential_set_id) : null;
  }
  if ("login_result_recorded" in rec) {
    out.login_result_recorded = Boolean(rec.login_result_recorded);
  }
  return out;
}

export function normalizeBrowserStatus(raw: BrowserStatusResponse): BrowserStatusResponse {
  const version = raw.engine_version ?? raw.runtime_version ?? null;
  return {
    ...raw,
    engine_version: version,
    runtime_version: version,
  };
}

export function normalizeCertPin(raw: unknown): CertPinEntry {
  const rec = (raw && typeof raw === "object" ? raw : {}) as Record<string, unknown>;
  const inner = rec.pin && typeof rec.pin === "object" ? (rec.pin as Record<string, unknown>) : rec;
  const cn = (inner.cn ?? inner.subject ?? null) as string | null;
  const pinnedAt = (inner.pinned_at ?? inner.trusted_at ?? null) as string | null;
  return {
    host_port: String(inner.host_port ?? ""),
    sha256: String(inner.sha256 ?? ""),
    cn,
    subject: cn,
    pinned_at: pinnedAt,
    trusted_at: pinnedAt,
    ...(inner.note !== undefined ? { note: (inner.note as string | null) ?? null } : {}),
  };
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
  async getBrowserStatus(): Promise<BrowserStatusResponse> {
    const res = await hostRequest<BrowserStatusResponse>("GET", "/api/host/browser/status");
    return normalizeBrowserStatus(res);
  },

  async createBrowserTab(body: BrowserTabCreateRequest): Promise<BrowserTabResponse> {
    const payload: BrowserTabCreateRequest = {
      asset_id: String(body.asset_id),
      endpoint_id: String(body.endpoint_id),
    };
    if (body.url !== undefined && body.url !== "") {
      payload.url = String(body.url);
    }
    const res = await hostRequest<BrowserTabResponse>("POST", "/api/host/browser/tabs", { body: payload });
    return normalizeBrowserTab(res);
  },

  async listBrowserTabs(): Promise<BrowserTabResponse[]> {
    const res = await hostRequest<BrowserTabResponse[] | { items?: BrowserTabResponse[] }>(
      "GET",
      "/api/host/browser/tabs",
    );
    const items = Array.isArray(res) ? res : (res.items ?? []);
    return items.map(normalizeBrowserTab);
  },

  async activateBrowserTab(tabId: string): Promise<BrowserTabResponse | { ok?: boolean }> {
    const res = await hostRequest<BrowserTabResponse | { ok?: boolean }>(
      "POST",
      `/api/host/browser/tabs/${encodeURIComponent(tabId)}/activate`,
      { body: {} },
    );
    if (res && typeof res === "object" && ("tab_id" in res || "banner" in res || "banner_state" in res)) {
      return normalizeBrowserTab(res);
    }
    return res;
  },

  async navigateBrowserTab(
    tabId: string,
    action: "back" | "forward" | "reload",
  ): Promise<BrowserTabResponse | { ok?: boolean }> {
    const res = await hostRequest<BrowserTabResponse | { ok?: boolean }>(
      "POST",
      `/api/host/browser/tabs/${encodeURIComponent(tabId)}/navigate`,
      { body: { action } },
    );
    if (res && typeof res === "object" && ("tab_id" in res || "banner" in res || "banner_state" in res)) {
      return normalizeBrowserTab(res);
    }
    return res;
  },

  closeBrowserTab(tabId: string): Promise<{ closed?: boolean; ok?: boolean }> {
    return hostRequest<{ closed?: boolean; ok?: boolean }>(
      "POST",
      `/api/host/browser/tabs/${encodeURIComponent(tabId)}/close`,
      { body: {} },
    );
  },

  async autofillBrowserTab(
    tabId: string,
    body: BrowserAutofillRequest,
  ): Promise<BrowserTabResponse> {
    const payload: Record<string, unknown> = {
      submit: Boolean(body.submit),
    };
    if (body.auth_slot === "A" || body.auth_slot === "B") {
      payload.auth_slot = body.auth_slot;
    }
    if (body.username !== undefined && body.username !== "") {
      payload.username = String(body.username);
    }
    if (body.auto_triggered === true) {
      payload.auto_triggered = true;
    }
    const res = await hostRequest<BrowserTabResponse>(
      "POST",
      `/api/host/browser/tabs/${encodeURIComponent(tabId)}/autofill`,
      { body: payload },
    );
    return normalizeBrowserTab(res);
  },

  async submitTofuDecision(
    tabId: string,
    body: { decision: "trust" | "reject"; sha256: string; accept_change: boolean },
  ): Promise<BrowserTabResponse> {
    const res = await hostRequest<BrowserTabResponse>(
      "POST",
      `/api/host/browser/tabs/${encodeURIComponent(tabId)}/tofu-decision`,
      {
        body: {
          decision: body.decision === "trust" ? "trust" : "reject",
          sha256: String(body.sha256 ?? ""),
          accept_change: Boolean(body.accept_change),
        },
      },
    );
    return normalizeBrowserTab(res);
  },

  updateBrowserLayout(body: BrowserLayoutPayload): Promise<{ ok?: boolean }> {
    const payload: BrowserLayoutPayload = {
      x: Number(body.x),
      y: Number(body.y),
      width: Number(body.width),
      height: Number(body.height),
      visible: Boolean(body.visible),
      scale: Number.isFinite(body.scale) && body.scale > 0 ? Number(body.scale) : 1,
      overlay_depth: Math.max(0, Math.trunc(Number(body.overlay_depth) || 0)),
      dragging: Boolean(body.dragging),
      dock_width: Math.max(0, Number(body.dock_width) || 0),
      split:
        body.split && body.split.enabled && body.split.tab_id
          ? {
              enabled: true,
              tab_id: String(body.split.tab_id),
              ratio: Number(body.split.ratio),
            }
          : null,
    };
    return hostRequest<{ ok?: boolean }>("POST", "/api/host/browser/layout", { body: payload });
  },

  clearAllBrowserSessions(): Promise<{ cleared?: boolean; ok?: boolean }> {
    return hostRequest<{ cleared?: boolean; ok?: boolean }>("POST", "/api/host/browser/clear-all", { body: {} });
  },

  async listCertPins(): Promise<CertPinEntry[]> {
    const res = await hostRequest<CertPinEntry[] | { items?: CertPinEntry[] }>("GET", "/api/host/certs/pins");
    const items = Array.isArray(res) ? res : (res.items ?? []);
    return items.map(normalizeCertPin);
  },

  async upsertCertPin(body: {
    host_port: string;
    sha256: string;
    cn?: string;
    accept_change?: boolean;
  }): Promise<CertPinEntry> {
    const payload: Record<string, unknown> = {
      host_port: String(body.host_port),
      sha256: String(body.sha256),
      cn: String(body.cn ?? ""),
    };
    if (body.accept_change !== undefined) {
      payload.accept_change = Boolean(body.accept_change);
    }
    const res = await hostRequest<CertPinEntry | { pin?: CertPinEntry }>("POST", "/api/host/certs/pins", {
      body: payload,
    });
    return normalizeCertPin(res);
  },

  async deleteCertPin(hostPort: string): Promise<{ revoked?: boolean; deleted?: boolean }> {
    const res = await hostRequest<{ revoked?: boolean; deleted?: boolean }>(
      "DELETE",
      `/api/host/certs/pins/${encodeURIComponent(hostPort)}`,
    );
    const ok = Boolean(res?.revoked ?? res?.deleted);
    return { ...res, revoked: res?.revoked ?? ok, deleted: res?.deleted ?? ok };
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
    const items = Array.isArray(res) ? res : (res.items ?? []);
    return items.map((item) => {
      const startedAt = item.started_at ?? item.created_at;
      return {
        ...item,
        ...(startedAt !== undefined ? { started_at: startedAt, created_at: startedAt } : {}),
      };
    });
  },

  async deleteSshSession(sessionId: string): Promise<{ closed?: boolean; deleted?: boolean; ok?: boolean }> {
    const res = await hostRequest<{ closed?: boolean; deleted?: boolean; ok?: boolean }>(
      "DELETE",
      `/api/host/ssh/sessions/${encodeURIComponent(sessionId)}`,
    );
    const ok = Boolean(res?.closed ?? res?.deleted ?? res?.ok);
    return { ...res, closed: res?.closed ?? ok, deleted: res?.deleted ?? ok };
  },
};
