import { api, isReadonlyMode } from "../api/client";
import { localV44Api } from "../api/localV44";
import { useCapabilities } from "../composables/capabilities";
import {
  findCachedLedgerAsset,
  pickAssetEndpoint,
  upsertCachedLedgerAsset,
  useLedgerAssets,
} from "../composables/ledger";
import { showToast, toastError } from "../composables/toast";
import type { LauncherOpenRequest, LauncherOpenResponse } from "../types/v44";
import { endpointProtocol } from "./assetIndex";

export interface LaunchOptions {
  endpoint_id?: string;
  asset_id?: string;
  target_key?: string;
  check_id?: string;
  address?: string;
  protocol?: string;
  /** Explicit legacy kind when user picks a specific tool (SSH / RDP / Browser). */
  legacyKind?: "ssh" | "rdp" | "browser";
  offline?: boolean;
  deviceName?: string;
}

function capabilityKeyForProtocol(protocol?: string, legacyKind?: "ssh" | "rdp" | "browser"): string {
  if (legacyKind === "ssh") return "ssh_external";
  if (legacyKind === "rdp") return "rdp";
  if (legacyKind === "browser") return "external_open";
  const p = (protocol || "").toLowerCase();
  if (p === "ssh") return "ssh_external";
  if (p === "rdp") return "rdp";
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
): Promise<{ endpointId: string; assetId?: string; protocol?: string } | null> {
  const directEndpointId = String(opts.endpoint_id ?? "").trim();
  if (directEndpointId) {
    return {
      endpointId: directEndpointId,
      assetId: opts.asset_id ? String(opts.asset_id).trim() || undefined : undefined,
      protocol: opts.protocol,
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
      };
    }
  }

  return null;
}

/** Unified Phase 1 external client launcher with strict /launcher/open whitelist & legacy fallback. */
export async function launchExternalClient(opts: LaunchOptions): Promise<LauncherOpenResponse | null> {
  if (isReadonlyMode()) return null;

  const resolved = await resolveEndpoint(opts);
  const effectiveProtocol = resolved?.protocol || opts.protocol;

  const caps = useCapabilities();
  const capKey = capabilityKeyForProtocol(effectiveProtocol, opts.legacyKind);
  if (!caps.isSupported(capKey)) {
    const reason = caps.degradedMessage(capKey);
    showToast(reason || "当前环境暂不支持该外部启动方式", "error");
    return null;
  }

  if (opts.offline) {
    showToast("当前设备处于离线状态，仍将尝试打开外部客户端");
  }

  if (resolved?.endpointId) {
    const payload: LauncherOpenRequest = { endpoint_id: resolved.endpointId };
    if (resolved.assetId) payload.asset_id = resolved.assetId;

    try {
      const res = await localV44Api.openLauncher(payload);
      if (res.degraded_reason) {
        showToast(res.message || `已降级外部打开：${res.degraded_reason}`);
      } else if (!opts.offline) {
        showToast(res.message || (opts.deviceName ? `已唤起「${opts.deviceName}」外部客户端` : "已唤起外部客户端"));
      }
      return res;
    } catch (error) {
      toastError(error, "打开外部客户端失败");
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
