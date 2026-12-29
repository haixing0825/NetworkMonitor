/** Same-origin JSON client. Every mutating request carries the CSRF guard header
 *  the local app requires (spec §5.4); GETs stay simple requests. Every local
 *  request also carries the session token the bootstrap page stored in
 *  sessionStorage: unlike the session cookie, it is scoped to this port. */

export const CSRF_HEADER = "X-NM-Requested-With";
export const SESSION_HEADER = "X-NM-Session";
const SESSION_QUERY = "nm_session";
const SESSION_STORAGE_KEY = "nm_session";
const MUTATING = new Set(["POST", "PUT", "PATCH", "DELETE"]);

/** The local window's session token; empty on the LAN read-only page. */
export function sessionToken(): string {
  if (isReadonlyMode()) return "";
  try {
    return sessionStorage.getItem(SESSION_STORAGE_KEY) ?? "";
  } catch {
    return "";
  }
}

/** For URLs no request header can reach: downloads, new tabs and EventSource. */
export function withSession(url: string): string {
  const token = sessionToken();
  return token ? withQuery(url, { [SESSION_QUERY]: token }) : url;
}

export function buildRequestHeaders(method: string, hasJsonBody = false): Record<string, string> {
  const headers: Record<string, string> = { Accept: "application/json" };
  if (MUTATING.has(method.toUpperCase())) headers[CSRF_HEADER] = "1";
  const token = sessionToken();
  if (token) headers[SESSION_HEADER] = token;
  if (hasJsonBody) headers["Content-Type"] = "application/json";
  return headers;
}

export interface ParsedApiError {
  code: string;
  message: string;
}

/** Extracts stable `code` and readable `message` from `{code, detail: {code, message}}` or legacy shapes. */
export function extractApiErrorInfo(
  status: number,
  body: unknown,
  fallbackByStatus?: (code: number) => string | undefined,
): ParsedApiError {
  let code = "";
  let message = "";

  if (body && typeof body === "object") {
    const rec = body as Record<string, unknown>;
    const detail = rec.detail;
    if (detail && typeof detail === "object" && !Array.isArray(detail)) {
      const d = detail as Record<string, unknown>;
      if (typeof d.code === "string" && d.code.trim()) code = d.code.trim();
      if (typeof d.message === "string" && d.message.trim()) message = d.message.trim();
    }
    if (!code && typeof rec.code === "string" && rec.code.trim()) {
      code = rec.code.trim();
    }
    if (!message && typeof rec.message === "string" && rec.message.trim()) {
      message = rec.message.trim();
    }
    if (!message && typeof detail === "string" && detail.trim()) {
      message = detail.trim();
    }
    if (!message && detail !== undefined && detail !== null && typeof detail === "object") {
      message = JSON.stringify(detail);
    }
  }

  if (!message) {
    message = fallbackByStatus?.(status) ?? defaultStatusMessage(status);
  }
  return { code, message };
}

function defaultStatusMessage(status: number): string {
  if (status === 401) return "会话已过期，请从托盘重新打开窗口";
  if (status === 403) return "请求被安全策略拒绝";
  if (status === 423) return "保险箱已锁定，请先解锁";
  return `请求失败（HTTP ${status}）`;
}

export class ApiError extends Error {
  public code: string;
  constructor(public status: number, message: string, public body?: unknown, code?: string) {
    super(message);
    this.name = "ApiError";
    this.code = code ?? extractApiErrorInfo(status, body).code;
  }
}

export function isReadonlyMode(): boolean {
  return typeof window !== "undefined" && window.__NM_MODE__ === "readonly";
}

/** Local management API lives under /api/local; the LAN dashboard under /api. */
export function apiBase(): string {
  return isReadonlyMode() ? "/api" : "/api/local";
}

type Query = Record<string, string | number | boolean | undefined | null>;

export function withQuery(path: string, query?: Query): string {
  if (!query) return path;
  const params = new URLSearchParams();
  for (const [key, value] of Object.entries(query)) {
    if (value !== undefined && value !== null) params.set(key, String(value));
  }
  const qs = params.toString();
  return qs ? `${path}${path.includes("?") ? "&" : "?"}${qs}` : path;
}

export interface RequestOptions {
  query?: Query;
  body?: unknown;
  /** Raw body (FormData / Blob) — sent as-is without JSON encoding. */
  raw?: BodyInit;
  signal?: AbortSignal;
}

export async function request<T = unknown>(method: string, path: string, options: RequestOptions = {}): Promise<T> {
  const hasJson = options.body !== undefined && options.raw === undefined;
  const response = await fetch(withQuery(apiBase() + path, options.query), {
    method,
    credentials: "same-origin",
    headers: buildRequestHeaders(method, hasJson),
    body: options.raw ?? (hasJson ? JSON.stringify(options.body) : undefined),
    signal: options.signal,
  });
  const type = response.headers.get("content-type") || "";
  const payload: unknown = type.includes("application/json") ? await response.json().catch(() => null) : await response.text();
  if (!response.ok) {
    const info = extractApiErrorInfo(response.status, payload);
    throw new ApiError(response.status, info.message, payload, info.code);
  }
  return payload as T;
}

export const api = {
  get: <T = unknown>(path: string, query?: Query, signal?: AbortSignal) => request<T>("GET", path, { query, signal }),
  post: <T = unknown>(path: string, body?: unknown, query?: Query) => request<T>("POST", path, { body: body ?? {}, query }),
  put: <T = unknown>(path: string, body?: unknown) => request<T>("PUT", path, { body: body ?? {} }),
  patch: <T = unknown>(path: string, body?: unknown) => request<T>("PATCH", path, { body: body ?? {} }),
  delete: <T = unknown>(path: string) => request<T>("DELETE", path),
  upload: <T = unknown>(path: string, raw: BodyInit, query?: Query) => request<T>("POST", path, { raw, query }),
  /** Absolute same-origin URL for downloads (<a href> / window.open). */
  url: (path: string, query?: Query) => withSession(withQuery(apiBase() + path, query)),
};

/** One path segment for a target/incident key. "/" is encoded too, so "/./" or "/../"
 * inside an HTTP target's URL cannot be normalised away; {key:path} routes decode it. */
export function encodeKey(key: string): string {
  return encodeURIComponent(key);
}
