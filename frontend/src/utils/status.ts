import type { TargetRow, UiStatus } from "../types/monitor";

/** Backend status + upstream root cause + backend warnings → the six UI states (spec §7.2). */
export function uiStatus(row: TargetRow): UiStatus {
  if (row.enabled === false) return "disabled";
  if (row.status === "down") return row.down_ancestor ? "suppressed" : "down";
  if (row.status === "up") return row.warnings && row.warnings.length ? "warn" : "up";
  if (row.status === "disabled") return "disabled";
  return "unknown";
}

const RANK: Record<UiStatus, number> = { down: 0, suppressed: 1, warn: 2, unknown: 3, up: 4, disabled: 5 };

/** Prefer backend-sanitized `name_display` when showing legacy credentialed targets; edits still use `key`. */
export function targetDisplayName(target?: { name?: string; name_display?: string } | null): string {
  if (!target) return "";
  const display = typeof target.name_display === "string" ? target.name_display.trim() : "";
  return display || String(target.name ?? "");
}

/** Exceptions float to the top: root-cause faults, then suppressed, warnings, unknown, normal. */
export function compareRows(a: TargetRow, b: TargetRow): number {
  return RANK[uiStatus(a)] - RANK[uiStatus(b)] || targetDisplayName(a).localeCompare(targetDisplayName(b), "zh-CN");
}

export function faultReason(row: TargetRow): string {
  const status = uiStatus(row);
  if (status === "suppressed") return `受上游「${row.down_ancestor}」故障影响${row.error_msg ? `（${row.error_msg}）` : ""}`;
  if (status === "down") return String(row.error_msg || row.detail || "检测失败");
  if (status === "warn") return (row.warnings ?? []).join("；");
  return String(row.detail || row.error_msg || "");
}

export type Category = "network" | "server" | "web";

export function categoryOf(row: TargetRow): Category {
  const type = String(row.check_type).toLowerCase();
  if (type === "http") return "web";
  if (type === "tcp" || row.device_role === "server") return "server";
  return "network";
}

export const CHECK_TYPE_LABELS: Record<string, string> = { ping: "Ping", tcp: "TCP", http: "HTTP", snmp: "SNMP" };

export function formatLatency(value: unknown): string {
  if (value === null || value === undefined || value === "") return "-";
  const n = Number(value);
  if (!Number.isFinite(n)) return "-";
  return n >= 100 ? `${n.toFixed(0)} ms` : `${n.toFixed(1)} ms`;
}

/** "2026-12-09T18:22:18" → "18:22:18" today, "12-08 18:22" otherwise. */
export function formatCheckTime(value: unknown, now: Date = new Date()): string {
  if (!value) return "-";
  const text = String(value).replace(" ", "T");
  const date = new Date(text);
  if (Number.isNaN(date.getTime())) return String(value);
  const pad = (n: number) => String(n).padStart(2, "0");
  const sameDay = date.toDateString() === now.toDateString();
  return sameDay
    ? `${pad(date.getHours())}:${pad(date.getMinutes())}:${pad(date.getSeconds())}`
    : `${pad(date.getMonth() + 1)}-${pad(date.getDate())} ${pad(date.getHours())}:${pad(date.getMinutes())}`;
}

export function formatClock(ms: number | null): string {
  if (ms === null) return "-";
  const d = new Date(ms);
  const pad = (n: number) => String(n).padStart(2, "0");
  return `${pad(d.getHours())}:${pad(d.getMinutes())}:${pad(d.getSeconds())}`;
}

export function groupLabel(row: TargetRow): string {
  return [row.group, row.location].filter(Boolean).join(" · ");
}

export interface SentinelSummary {
  tone: "down" | "warn" | "paused" | "ok" | "unknown";
  text: string;
}

/** Top-bar sentinel pill. "All normal" only when every enabled target has a fresh "up". */
export function sentinelSummary(rows: TargetRow[], paused: boolean): SentinelSummary {
  if (paused) return { tone: "paused", text: "监控已暂停" };
  let down = 0, suppressed = 0, warn = 0, up = 0, unknown = 0;
  for (const r of rows) {
    const s = uiStatus(r);
    if (s === "down") down++;
    else if (s === "suppressed") suppressed++;
    else if (s === "warn") warn++;
    else if (s === "up") up++;
    else if (s === "unknown") unknown++;
  }
  if (down || suppressed) {
    const parts = [`${down + suppressed} 项故障`];
    if (suppressed) parts.push(`${suppressed} 台受上游影响`);
    return { tone: "down", text: parts.join(" · ") };
  }
  if (warn) return { tone: "warn", text: `${warn} 项预警` };
  if (unknown) return { tone: "unknown", text: up ? `${up} 个正常 · ${unknown} 个等待结果` : "等待首轮检测结果" };
  if (!up) return { tone: "unknown", text: "暂无监控目标" };
  return { tone: "ok", text: `全部 ${up} 个目标运行正常` };
}
