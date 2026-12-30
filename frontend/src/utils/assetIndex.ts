import type { TargetRow } from "../types/monitor";
import type { AssetCredentialSummary, AssetEndpoint, LedgerAsset } from "../types/v44";
import type { DeviceTypeKind } from "../components/targets/DeviceTypeIcon.vue";
import { extractHost } from "./host";
import { categoryOf, compareRows, targetDisplayName, uiStatus } from "./status";

export interface UnifiedAssetRow {
  /** Stable identifier: TargetRow.key when backed by a target, else asset_id. */
  rowKey: string;
  target: TargetRow;
  assetId: string;
  revision: number;
  frequent: boolean;
  archived: boolean;
  syncConflict: Record<string, unknown> | boolean | null;
  mgmtIp: string;
  groupName: string;
  deviceType: DeviceTypeKind;
  deviceTypeLabel: string;
  managementAddress: string;
  protocol: string;
  endpointId: string;
  endpoints: AssetEndpoint[];
  credentialSummary: AssetCredentialSummary | null;
  vendor: string;
  model: string;
}

export interface IndexedAssetRow {
  item: UnifiedAssetRow;
  /** Pre-built lowercase flat search string for <50ms filtering on 1000+ assets. */
  searchText: string;
  isBad: boolean;
  category: "network" | "server" | "web";
  group: string;
  hasUnclaimed: boolean;
}

export const DEVICE_TYPE_LABELS: Record<DeviceTypeKind, string> = {
  firewall: "防火墙",
  switch: "交换机",
  router: "路由器",
  server: "服务器",
  audit: "安全审计",
  wireless: "无线控制器",
  web: "业务系统",
  other: "通用设备",
};

/** Remove any embedded user:pass@ before displaying an address in UI. */
export function stripUrlCredentials(raw: string): string {
  const s = String(raw || "").trim();
  if (!s) return "";
  if (s.includes("://")) {
    try {
      const u = new URL(s);
      const portPart = u.port ? `:${u.port}` : "";
      const pathPart = u.pathname && u.pathname !== "/" ? u.pathname : "";
      return `${u.hostname}${portPart}${pathPart}`;
    } catch {
      return s.replace(/^([a-zA-Z][a-zA-Z0-9+.-]*:\/\/)[^/@]+@/, "$1");
    }
  }
  return s;
}

/** Derive uppercase display protocol from native `scheme` / `kind` or legacy `protocol`. */
export function endpointProtocol(ep: AssetEndpoint): string {
  const raw = String(ep.scheme || ep.protocol || (ep.kind === "web" ? "https" : ep.kind) || "https").trim();
  return raw ? raw.toUpperCase() : "HTTPS";
}

/** Compute `scheme://host:port/path` display address (with credentials stripped) from native endpoint fields. */
export function computeEndpointDisplayAddress(ep: AssetEndpoint): string {
  if (ep.display_address && String(ep.display_address).trim()) {
    return String(ep.display_address).trim();
  }
  if (ep.url && String(ep.url).trim()) {
    return String(ep.url).trim().replace(/^([a-zA-Z][a-zA-Z0-9+.-]*:\/\/)[^/@]+@/, "$1");
  }
  const scheme = String(ep.scheme || ep.protocol || (ep.kind === "web" ? "https" : ep.kind) || "https")
    .trim()
    .toLowerCase();
  const host = stripUrlCredentials(ep.host || "");
  if (!host) return "";
  const portNum = ep.port !== undefined && ep.port !== null && ep.port !== ("" as unknown) ? Number(ep.port) : NaN;
  const portPart = Number.isFinite(portNum) && portNum > 0 ? `:${Math.trunc(portNum)}` : "";
  const rawPath = String(ep.path || "").trim();
  const pathPart = rawPath && rawPath !== "/" ? (rawPath.startsWith("/") ? rawPath : `/${rawPath}`) : "";
  return `${scheme}://${host}${portPart}${pathPart}`;
}

export function inferDeviceType(target: TargetRow, ledger?: LedgerAsset | null): DeviceTypeKind {
  const explicit = String(ledger?.device_type || "").toLowerCase();
  if (explicit && explicit !== "other" && explicit in DEVICE_TYPE_LABELS) return explicit as DeviceTypeKind;

  const text = `${targetDisplayName(target)} ${target.name} ${ledger?.name ?? ""} ${ledger?.vendor ?? ""} ${ledger?.model ?? ""}`.toLowerCase();
  if (/防火墙|firewall|fw|ngfw|山石|hillstone|天融信|深信服/.test(text)) return "firewall";
  if (/审计|堡垒|行为管理|waf|ids|ips|漏扫|态势|安全/.test(text)) return "audit";
  if (/无线|ac|ap|wlan|wifi/.test(text)) return "wireless";
  if (/路由|router|网关|gateway/.test(text)) return "router";
  if (/交换|switch|sw|核心|汇聚|接入/.test(text) || target.device_role === "switch") return "switch";
  if (/服务器|server|esxi|vmware|linux|windows|数据库|db|主机/.test(text) || target.device_role === "server") return "server";
  if (target.check_type === "http") return "web";
  return "other";
}

export function normalizeManagementEntry(
  target: TargetRow,
  ledger?: LedgerAsset | null,
): { managementAddress: string; protocol: string; endpointId: string; endpoints: AssetEndpoint[] } {
  const rawEndpoints = ledger?.endpoints ?? [];
  const endpoints: AssetEndpoint[] = [...rawEndpoints]
    .sort((a, b) => (a.sort_order ?? 0) - (b.sort_order ?? 0))
    .map((ep) => ({
      ...ep,
      is_primary: Boolean(ep.is_primary),
      allow_http_autofill: ep.allow_http_autofill === undefined ? undefined : Boolean(ep.allow_http_autofill),
      auto_submit: ep.auto_submit === undefined ? undefined : Boolean(ep.auto_submit),
      adapter_id: ep.adapter_id === undefined ? undefined : (ep.adapter_id ? String(ep.adapter_id) : null),
      auto_submit_eligible: ep.auto_submit_eligible === undefined ? undefined : Boolean(ep.auto_submit_eligible),
      display_address: computeEndpointDisplayAddress(ep),
    }));
  const primary = endpoints.find((e) => Boolean(e.is_primary)) ?? endpoints[0];
  if (primary) {
    const proto = endpointProtocol(primary);
    const fullDisplay = primary.display_address || computeEndpointDisplayAddress(primary);
    const display = fullDisplay
      ? stripUrlCredentials(fullDisplay)
      : `${primary.host}${primary.port ? `:${primary.port}` : ""}${primary.path && primary.path !== "/" ? primary.path : ""}`;
    return {
      managementAddress: display || stripUrlCredentials(ledger?.mgmt_ip || target.address),
      protocol: proto,
      endpointId: String(primary.endpoint_id ?? ""),
      endpoints,
    };
  }

  if (ledger?.management_url) {
    const raw = ledger.management_url;
    const protoMatch = raw.match(/^([a-zA-Z][a-zA-Z0-9+.-]*):\/\//);
    return {
      managementAddress: stripUrlCredentials(raw),
      protocol: protoMatch ? protoMatch[1].toUpperCase() : "HTTPS",
      endpointId: "",
      endpoints: [],
    };
  }

  const rawAddr = String(ledger?.mgmt_ip || target.address || "");
  if (rawAddr.includes("://")) {
    try {
      const u = new URL(rawAddr);
      const proto = u.protocol.replace(/:$/, "").toUpperCase();
      const portPart = u.port ? `:${u.port}` : "";
      const pathPart = u.pathname && u.pathname !== "/" ? u.pathname : "";
      return {
        managementAddress: `${u.hostname}${portPart}${pathPart}`,
        protocol: proto || "HTTPS",
        endpointId: "",
        endpoints: [],
      };
    } catch {
      return { managementAddress: stripUrlCredentials(rawAddr), protocol: "HTTP", endpointId: "", endpoints: [] };
    }
  }

  // TCP host:port heuristic
  const portMatch = rawAddr.match(/:(\d+)$/);
  if (portMatch) {
    const port = Number(portMatch[1]);
    const proto = port === 22 ? "SSH" : port === 3389 ? "RDP" : port === 443 || port === 8443 || port === 9443 ? "HTTPS" : port === 80 || port === 8080 ? "HTTP" : "TCP";
    return { managementAddress: rawAddr, protocol: proto, endpointId: "", endpoints: [] };
  }

  const host = extractHost(rawAddr) || rawAddr;
  if (target.check_type === "snmp" || target.device_role === "switch") {
    return { managementAddress: `${host}:22`, protocol: "SSH", endpointId: "", endpoints: [] };
  }
  if (target.device_role === "server") {
    return { managementAddress: `${host}:22`, protocol: "SSH", endpointId: "", endpoints: [] };
  }
  return { managementAddress: host, protocol: "HTTPS", endpointId: "", endpoints: [] };
}

export function loginActionLabel(protocol: string): string {
  const p = String(protocol || "").toUpperCase();
  if (p === "SSH" || p === "TELNET") return "打开终端";
  if (p === "RDP") return "远程桌面";
  return "一键登录";
}

export function mergeTargetsAndLedger(
  targets: TargetRow[],
  ledgerAssets: LedgerAsset[],
  localFrequentIds: ReadonlySet<string>,
): UnifiedAssetRow[] {
  const byAssetId = new Map<string, LedgerAsset>();
  const byMonitorCheckId = new Map<string, LedgerAsset>();
  const byTargetKey = new Map<string, LedgerAsset>();
  for (const a of ledgerAssets) {
    if (a.asset_id) byAssetId.set(a.asset_id, a);
    if (a.monitor_check_id) byMonitorCheckId.set(a.monitor_check_id, a);
    for (const k of a.target_keys ?? []) byTargetKey.set(k, a);
  }

  const unified: UnifiedAssetRow[] = [];
  const matchedAssetIds = new Set<string>();

  for (const t of targets) {
    const ledger =
      (t.asset_id ? byAssetId.get(t.asset_id) : undefined) ??
      (t.check_id ? byMonitorCheckId.get(t.check_id) : undefined) ??
      byTargetKey.get(t.key) ??
      null;
    if (ledger?.asset_id) matchedAssetIds.add(ledger.asset_id);
    const assetId = ledger?.asset_id || t.asset_id || t.key;
    const deviceType = inferDeviceType(t, ledger);
    const entry = normalizeManagementEntry(t, ledger);
    const groupName = String(ledger?.group_name ?? ledger?.group ?? t.group ?? "");
    unified.push({
      rowKey: t.key,
      target: t,
      assetId,
      revision: ledger?.revision ?? 0,
      frequent: Boolean(ledger?.frequent) || localFrequentIds.has(assetId) || localFrequentIds.has(t.key),
      archived: Boolean(ledger?.archived),
      syncConflict: ledger?.conflict ?? ledger?.sync_conflict ?? null,
      mgmtIp: String(ledger?.mgmt_ip ?? ""),
      groupName,
      deviceType,
      deviceTypeLabel: DEVICE_TYPE_LABELS[deviceType],
      managementAddress: entry.managementAddress,
      protocol: entry.protocol,
      endpointId: entry.endpointId,
      endpoints: entry.endpoints,
      credentialSummary: ledger?.credential_summary ?? null,
      vendor: String(ledger?.vendor ?? ""),
      model: String(ledger?.model ?? ""),
    });
  }

  // Also include pure ledger assets not yet mapped to a monitoring target.
  for (const a of ledgerAssets) {
    if (!a.asset_id || matchedAssetIds.has(a.asset_id) || Boolean(a.archived)) continue;
    const primaryEp = a.endpoints?.find((e) => Boolean(e.is_primary)) ?? a.endpoints?.[0];
    const groupName = String(a.group_name ?? a.group ?? "默认");
    const syntheticTarget: TargetRow = {
      key: `ledger|${a.asset_id}`,
      name: a.name,
      address: a.mgmt_ip || a.primary_address || a.management_url || (primaryEp ? computeEndpointDisplayAddress(primaryEp) : ""),
      check_type: primaryEp?.kind === "web" ? "http" : "ping",
      group: groupName,
      location: a.location || "",
      owner: a.owner || "",
      asset_tag: a.asset_tag || "",
      warranty_until: a.warranty_until || "",
      asset_id: a.asset_id,
      check_id: a.monitor_check_id || undefined,
      status: "unknown",
      notes: a.notes || "",
    };
    const deviceType = inferDeviceType(syntheticTarget, a);
    const entry = normalizeManagementEntry(syntheticTarget, a);
    unified.push({
      rowKey: syntheticTarget.key,
      target: syntheticTarget,
      assetId: a.asset_id,
      revision: a.revision ?? 0,
      frequent: Boolean(a.frequent) || localFrequentIds.has(a.asset_id),
      archived: Boolean(a.archived),
      syncConflict: a.conflict ?? a.sync_conflict ?? null,
      mgmtIp: String(a.mgmt_ip ?? ""),
      groupName,
      deviceType,
      deviceTypeLabel: DEVICE_TYPE_LABELS[deviceType],
      managementAddress: entry.managementAddress,
      protocol: entry.protocol,
      endpointId: entry.endpointId,
      endpoints: entry.endpoints,
      credentialSummary: a.credential_summary ?? null,
      vendor: String(a.vendor ?? ""),
      model: String(a.model ?? ""),
    });
  }

  return unified.sort((a, b) => compareRows(a.target, b.target));
}

/** Pre-build flat lowercase index once when asset list changes so search stays <50ms for 1000+ rows. */
export function buildAssetSearchIndex(rows: UnifiedAssetRow[]): IndexedAssetRow[] {
  const out: IndexedAssetRow[] = new Array(rows.length);
  for (let i = 0; i < rows.length; i++) {
    const item = rows[i];
    const t = item.target;
    const s = uiStatus(t);
    const searchText = [
      targetDisplayName(t),
      t.name,
      t.address,
      item.mgmtIp,
      item.managementAddress,
      item.protocol,
      item.deviceTypeLabel,
      item.deviceType,
      item.vendor,
      item.model,
      item.groupName,
      t.group,
      t.location,
      t.asset_tag,
      t.owner,
      t.notes,
      t.error_msg,
      t.detail,
    ]
      .filter(Boolean)
      .join("\0")
      .toLowerCase();

    out[i] = {
      item,
      searchText,
      isBad: s === "down" || s === "suppressed" || s === "warn",
      category: categoryOf(t),
      group: String(item.groupName || t.group || ""),
      hasUnclaimed: Boolean(t.unclaimed?.length),
    };
  }
  return out;
}

export interface AssetFilterCriteria {
  segment?: string;
  group?: string;
  deviceType?: string;
  keyword?: string;
}

/** O(N) flat index filter without per-row allocations or regex compilation. */
export function filterIndexedAssets(index: IndexedAssetRow[], criteria: AssetFilterCriteria): UnifiedAssetRow[] {
  const seg = criteria.segment || "all";
  const grp = criteria.group || "all";
  const dtype = criteria.deviceType || "all";
  const kw = (criteria.keyword || "").trim().toLowerCase();
  const terms = kw ? kw.split(/\s+/).filter(Boolean) : [];

  const result: UnifiedAssetRow[] = [];
  for (let i = 0; i < index.length; i++) {
    const entry = index[i];
    if (seg === "bad" && !entry.isBad) continue;
    if (seg === "unclaimed" && !entry.hasUnclaimed) continue;
    if ((seg === "network" || seg === "server" || seg === "web") && entry.category !== seg) continue;
    if (grp !== "all" && entry.group !== grp) continue;
    if (dtype !== "all" && entry.item.deviceType !== dtype) continue;
    if (terms.length) {
      let matched = true;
      for (let j = 0; j < terms.length; j++) {
        if (!entry.searchText.includes(terms[j])) {
          matched = false;
          break;
        }
      }
      if (!matched) continue;
    }
    result.push(entry.item);
  }
  return result;
}
