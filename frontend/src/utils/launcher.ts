import { api, isReadonlyMode } from "../api/client";
import { localV44Api } from "../api/localV44";
import type { DeviceTypeKind } from "../components/targets/DeviceTypeIcon.vue";
import { useCapabilities } from "../composables/capabilities";
import {
  findCachedLedgerAsset,
  pickAssetEndpoint,
  upsertCachedLedgerAsset,
  useLedgerAssets,
} from "../composables/ledger";
import { useSessions } from "../composables/sessions";
import { showToast, toastError } from "../composables/toast";
import type { AssetEndpoint, LauncherOpenMode, LauncherOpenRequest, LauncherOpenResponse } from "../types/v44";
import { computeEndpointDisplayAddress, endpointProtocol } from "./assetIndex";

export interface LaunchOptions {
  endpoint_id?: string;
  asset_id?: string;
  target_key?: string;
  check_id?: string;
  address?: string;
  protocol?: string;
  deviceType?: DeviceTypeKind;
  /** Explicit legacy kind when user picks a specific tool (SSH / RDP / Browser). */
  legacyKind?: "ssh" | "rdp" | "browser";
  /** Phase 2 open mode: "auto" prefers embedded WebView2 / SSH when supported; "external" forces system client. */
  mode?: LauncherOpenMode;
  /** Open embedded tab in background without switching focus immediately (used by batch round groups). */
  background?: boolean;
  offline?: boolean;
  deviceName?: string;
}

function isSshProtocol(protocol?: string, legacyKind?: "ssh" | "rdp" | "browser"): boolean {
  if (legacyKind === "ssh") return true;
  if (legacyKind === "browser" || legacyKind === "rdp") return false;
  const p = (protocol || "").toLowerCase();
  return p === "ssh" || p === "telnet";
}

function isRdpProtocol(protocol?: string, legacyKind?: "ssh" | "rdp" | "browser"): boolean {
  if (legacyKind === "rdp") return true;
  if (legacyKind === "browser" || legacyKind === "ssh") return false;
  return (protocol || "").toLowerCase() === "rdp";
}

function capabilityKeyForProtocol(protocol?: string, legacyKind?: "ssh" | "rdp" | "browser"): string {
  if (isSshProtocol(protocol, legacyKind)) return "ssh_external";
  if (isRdpProtocol(protocol, legacyKind)) return "rdp";
  return "external_open";
}

function inferLegacyKind(protocol?: string, address?: string, legacyKind?: "ssh" | "rdp" | "browser"): "ssh" | "rdp" | "browser" {
  if (legacyKind) return legacyKind;
  const p = (protocol || "").toLowerCase();
  if (p === "ssh" || p === "telnet") return "ssh";
  if (p === "rdp") return "rdp";
  if (p === "http" || p === "https" || p === "web") return "browser";
  const addr = String(address || "").toLowerCase();
  if (addr.startsWith("http://") || addr.startsWith("https://")) return "browser";
  if (/:22$/.test(addr)) return "ssh";
  if (/:3389$/.test(addr)) return "rdp";
  return "browser";
}

async function resolveEndpoint(
  opts: LaunchOptions,
): Promise<{ endpointId: string; assetId?: string; protocol?: string; endpoint?: AssetEndpoint | null } | null> {
  const directEndpointId = String(opts.endpoint_id ?? "").trim();
  if (directEndpointId) {
    const ledger = useLedgerAssets();
    let matched = findCachedLedgerAsset({ asset_id: opts.asset_id, target_key: opts.target_key });
    if (!matched) {
      matched =
        ledger.rawAssets.value.find((a) =>
          (a.endpoints ?? []).some((e) => String(e.endpoint_id ?? "") === directEndpointId),
        ) ?? null;
    }
    const ep = matched?.endpoints?.find((e) => String(e.endpoint_id ?? "") === directEndpointId) ?? null;
    return {
      endpointId: directEndpointId,
      assetId: (opts.asset_id ? String(opts.asset_id).trim() : "") || matched?.asset_id || undefined,
      protocol: opts.protocol || (ep ? endpointProtocol(ep) : undefined),
      endpoint: ep,
    };
  }

  const ledger = useLedgerAssets();
  const preferredKind = opts.legacyKind;

  // 1. Check already-loaded ledger cache first.
  let matched = findCachedLedgerAsset({
    asset_id: opts.asset_id,
    check_id: opts.check_id,
    target_key: opts.target_key,
    address: opts.address,
    deviceName: opts.deviceName,
  });
  let ep = pickAssetEndpoint(matched, preferredKind);
  if (matched && ep?.endpoint_id) {
    return {
      endpointId: String(ep.endpoint_id),
      assetId: matched.asset_id || opts.asset_id,
      protocol: opts.protocol || endpointProtocol(ep),
      endpoint: ep,
    };
  }

  // 2. If asset_id is known (either passed or matched from cache), try fetching single ledger asset directly.
  const candidateAssetId = matched?.asset_id || opts.asset_id;
  if (candidateAssetId && !candidateAssetId.includes("|")) {
    try {
      const fetched = await localV44Api.getLedgerAsset(candidateAssetId);
      if (fetched?.asset_id) {
        upsertCachedLedgerAsset(fetched);
        matched = fetched;
        ep = pickAssetEndpoint(fetched, preferredKind);
        if (ep?.endpoint_id) {
          return {
            endpointId: String(ep.endpoint_id),
            assetId: fetched.asset_id,
            protocol: opts.protocol || endpointProtocol(ep),
            endpoint: ep,
          };
        }
      }
    } catch {
      // Non-fatal: continue to list lookup or legacy fallback.
    }
  }

  // 3. If ledger has not been loaded yet, load all pages once and re-match.
  if (!ledger.loaded.value) {
    await ledger.loadAll();
    matched = findCachedLedgerAsset({
      asset_id: opts.asset_id,
      check_id: opts.check_id,
      target_key: opts.target_key,
      address: opts.address,
      deviceName: opts.deviceName,
    });
    ep = pickAssetEndpoint(matched, preferredKind);
    if (matched && ep?.endpoint_id) {
      return {
        endpointId: String(ep.endpoint_id),
        assetId: matched.asset_id || opts.asset_id,
        protocol: opts.protocol || endpointProtocol(ep),
        endpoint: ep,
      };
    }
  }

  return null;
}

function buildWebUrl(res: LauncherOpenResponse, resolvedEp?: AssetEndpoint | null, fallbackAddress?: string): string {
  const ep = res.endpoint ?? resolvedEp;
  if (ep) {
    const computed = computeEndpointDisplayAddress(ep);
    if (computed && computed.includes("://")) return computed;
  }
  const addr = String(fallbackAddress || "").trim();
  if (addr.includes("://")) return addr;
  return addr ? `https://${addr}` : "https://127.0.0.1";
}

function parseSshHostPort(
  res: LauncherOpenResponse,
  resolvedEp?: AssetEndpoint | null,
  fallbackAddress?: string,
): { host: string; port: number; username?: string } {
  const ep = res.endpoint ?? resolvedEp;
  if (ep?.host) {
    return {
      host: String(ep.host),
      port: ep.port ? Number(ep.port) : 22,
      username: ep.username_hint ? String(ep.username_hint) : undefined,
    };
  }
  const raw = String(fallbackAddress || "").replace(/^ssh:\/\//i, "").trim();
  const [hostPart, portPart] = raw.split(":");
  const port = portPart && /^\d+$/.test(portPart) ? Number(portPart) : 22;
  return { host: hostPart || raw || "127.0.0.1", port };
}

/**
 * Unified Phase 1 & Phase 2 device launcher.
 * - Strictly whitelists `{ endpoint_id, asset_id?, mode? }` on `/api/local/launcher/open`.
 * - Routes `embedded_tab` -> native WebView2 multi-tab and `embedded_ssh` -> local xterm.js SSH tab.
 * - Preserves Phase 1 payload shape (no `mode` key) when Phase 2 embedded capabilities are off and no explicit mode was requested.
 */
export async function launchExternalClient(opts: LaunchOptions): Promise<LauncherOpenResponse | null> {
  if (isReadonlyMode()) return null;

  const resolved = await resolveEndpoint(opts);
  const effectiveProtocol = resolved?.protocol || opts.protocol;
  const sshProto = isSshProtocol(effectiveProtocol, opts.legacyKind);
  const rdpProto = isRdpProtocol(effectiveProtocol, opts.legacyKind);

  const caps = useCapabilities();
  const canEmbeddedForProto = sshProto
    ? caps.isSupported("ssh_embedded")
    : !rdpProto && caps.isSupported("embedded_tabs");
  const wantExternal = opts.mode === "external";

  const extCapKey = capabilityKeyForProtocol(effectiveProtocol, opts.legacyKind);
  if ((wantExternal || (!canEmbeddedForProto && opts.mode !== "embedded")) && !caps.isSupported(extCapKey)) {
    const reason = caps.degradedMessage(extCapKey);
    showToast(reason || "当前环境暂不支持该外部启动方式", "error");
    return null;
  }

  if (opts.offline) {
    showToast("当前设备处于离线状态，仍将尝试打开客户端连接");
  }

  if (resolved?.endpointId) {
    const payload: LauncherOpenRequest = { endpoint_id: resolved.endpointId };
    if (resolved.assetId) payload.asset_id = resolved.assetId;
    if (opts.mode) {
      payload.mode = opts.mode;
    } else if (canEmbeddedForProto) {
      payload.mode = "auto";
    }

    try {
      const res = await localV44Api.openLauncher(payload);
      const sessions = useSessions();

      if (res.mode === "embedded_tab") {
        const title = res.asset_name || opts.deviceName || resolved.assetId || "设备会话";
        const url = buildWebUrl(res, resolved.endpoint, opts.address);
        const tabRes = await sessions.openWebTab({
          assetId: res.asset_id || resolved.assetId || resolved.endpointId,
          endpointId: res.endpoint?.endpoint_id || resolved.endpointId,
          url,
          title,
          deviceType: opts.deviceType,
          adapter: res.adapter ?? null,
          allowHttpAutofill: Boolean(res.endpoint?.allow_http_autofill ?? resolved.endpoint?.allow_http_autofill),
          autoSubmit: Boolean(res.endpoint?.auto_submit ?? resolved.endpoint?.auto_submit),
          background: opts.background,
        });
        if (!tabRes.ok) {
          return {
            ...res,
            degraded_reason: tabRes.reason || "embedded_failed",
            message: tabRes.message || res.message,
          };
        }
        return res;
      }

      if (res.mode === "embedded_ssh") {
        const title = res.asset_name || opts.deviceName || resolved.assetId || "SSH 终端";
        const { host, port, username } = parseSshHostPort(res, resolved.endpoint, opts.address);
        const tabRes = sessions.openSshTab({
          assetId: res.asset_id || resolved.assetId || resolved.endpointId,
          endpointId: res.endpoint?.endpoint_id || resolved.endpointId,
          host,
          port,
          username,
          title,
          deviceType: opts.deviceType ?? "switch",
          background: opts.background,
        });
        if (!tabRes.ok) {
          return {
            ...res,
            degraded_reason: tabRes.reason || "embedded_failed",
            message: tabRes.message || res.message,
          };
        }
        return res;
      }

      if (res.mode === "unavailable") {
        const reason = String(res.degraded_reason || "").trim();
        let msg = String(res.message || "").trim();
        if (!msg) {
          msg = reason ? `${reason}，请改用外部方式打开` : "当前环境暂不支持内置方式打开，请改用外部方式打开";
        } else {
          if (reason && !msg.includes(reason)) {
            msg = `${reason}（${msg}）`;
          }
          if (!msg.includes("外部")) {
            msg = `${msg}，请改用外部方式打开`;
          }
        }
        showToast(msg, "info");
        return res;
      }

      if (res.degraded_reason) {
        showToast(res.message || `已降级外部打开：${res.degraded_reason}`);
      } else if (!opts.offline) {
        showToast(res.message || (opts.deviceName ? `已唤起「${opts.deviceName}」外部客户端` : "已唤起外部客户端"));
      }
      return res;
    } catch (error) {
      toastError(error, "打开设备会话失败");
      return null;
    }
  }

  // Graceful fallback to legacy /api/local/system/launch-client ONLY when no endpoint_id exists in ledger.
  const kind = inferLegacyKind(opts.protocol, opts.address, opts.legacyKind);
  const legacyBody: Record<string, string> = { kind };
  if (opts.target_key && !opts.target_key.startsWith("ledger|")) {
    legacyBody.target_key = opts.target_key;
  } else if (opts.address) {
    legacyBody.address = opts.address;
  } else {
    showToast("该设备尚未配置可用的管理入口，请先补充管理地址或端点", "error");
    return null;
  }

  try {
    const res = await api.post<{ ok?: boolean; message?: string }>("/system/launch-client", legacyBody);
    if (!opts.offline) {
      showToast(res.message || (opts.deviceName ? `已唤起「${opts.deviceName}」外部客户端` : "已唤起外部客户端"));
    }
    return { mode: "legacy", message: res.message ?? null };
  } catch (error) {
    toastError(error, "打开外部客户端失败");
    return null;
  }
}
