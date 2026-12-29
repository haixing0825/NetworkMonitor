import { isReadonlyMode } from "../api/client";
import { localV44Api } from "../api/localV44";
import { useCapabilities } from "../composables/capabilities";
import { showToast, toastError } from "../composables/toast";
import type { LauncherOpenRequest, LauncherOpenResponse } from "../types/v44";

export interface LaunchOptions extends LauncherOpenRequest {
  offline?: boolean;
  deviceName?: string;
}

function capabilityKeyForProtocol(protocol?: string): string {
  const p = (protocol || "").toLowerCase();
  if (p === "ssh") return "ssh_external";
  if (p === "rdp") return "rdp";
  return "external_open";
}

/** Unified Phase 1 external client launcher with capabilities check & offline soft notice. */
export async function launchExternalClient(opts: LaunchOptions): Promise<LauncherOpenResponse | null> {
  if (isReadonlyMode()) return null;

  const caps = useCapabilities();
  const capKey = capabilityKeyForProtocol(opts.protocol);
  if (!caps.isSupported(capKey)) {
    const reason = caps.degradedMessage(capKey);
    showToast(reason || "当前环境暂不支持该外部启动方式", "error");
    return null;
  }

  if (opts.offline) {
    showToast("当前设备处于离线状态，仍将尝试打开外部客户端");
  }

  const payload: LauncherOpenRequest = {};
  if (opts.endpoint_id) payload.endpoint_id = opts.endpoint_id;
  if (opts.asset_id) payload.asset_id = opts.asset_id;
  if (opts.target_key) payload.target_key = opts.target_key;
  if (opts.protocol) payload.protocol = opts.protocol;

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
