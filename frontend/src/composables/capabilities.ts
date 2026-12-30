import { computed, ref } from "vue";
import { isReadonlyMode } from "../api/client";
import { localV44Api } from "../api/localV44";
import type { CapabilitiesPlatformInfo, CapabilitiesResponse, FeatureCapability } from "../types/v44";

const REASON_LABELS: Record<string, string> = {
  not_verified: "当前环境尚未验证此能力",
  platform_unsupported: "当前操作系统平台不支持此能力",
  phase_not_released: "该功能规划在后续版本开放",
  disabled: "当前环境已禁用此功能",
};

const capabilities = ref<CapabilitiesResponse | null>(null);
const loaded = ref(false);
const loading = ref(false);

export function resetCapabilitiesState(): void {
  capabilities.value = null;
  loaded.value = false;
  loading.value = false;
}

export function setCapabilitiesForTest(data: CapabilitiesResponse | null): void {
  capabilities.value = data;
  loaded.value = data !== null;
}

export function extractPlatformOs(platform?: string | CapabilitiesPlatformInfo | null): string {
  if (!platform) return "";
  if (typeof platform === "string") return platform;
  return String(platform.os ?? platform.distro ?? "");
}

export function formatCapabilityReason(cap?: FeatureCapability | null): string {
  if (!cap) return "";
  if (cap.message) return cap.message;
  if (cap.reason && REASON_LABELS[cap.reason]) return REASON_LABELS[cap.reason];
  return cap.reason || "当前环境暂不支持此功能";
}

export function useCapabilities() {
  async function load(force = false): Promise<CapabilitiesResponse | null> {
    if (isReadonlyMode()) return null;
    if (loaded.value && !force) return capabilities.value;
    if (loading.value) return capabilities.value;
    loading.value = true;
    try {
      capabilities.value = await localV44Api.getCapabilities();
      loaded.value = true;
      return capabilities.value;
    } catch {
      // Gracefully keep null in older/mock backends without /capabilities.
      return null;
    } finally {
      loading.value = false;
    }
  }

  function feature(key: string): FeatureCapability {
    const found = capabilities.value?.features?.[key];
    if (found) return found;
    // Before capabilities load or on older mock endpoints, default Phase 1 capabilities as supported.
    const phase2Only = new Set(["embedded_tabs", "isolated_session", "web_autofill", "cert_pinning", "ssh_embedded"]);
    if (phase2Only.has(key)) {
      return { supported: false, reason: "phase_not_released", message: "内置多标签/自动填密/内置终端将于后续阶段发布" };
    }
    return { supported: true };
  }

  function isSupported(key: string): boolean {
    return feature(key).supported !== false;
  }

  function degradedMessage(key: string): string {
    const cap = feature(key);
    return cap.supported ? "" : formatCapabilityReason(cap);
  }

  const limits = computed(() => ({
    session_tabs_soft: 6,
    session_tabs_max: 8,
    min_free_memory_mb: 1024,
    round_group_batch_limit: 6,
    clipboard_clear_seconds: 30,
    vault_idle_lock_seconds: 900,
    import_max_bytes: 10 * 1024 * 1024,
    import_max_rows: 5000,
    ...(capabilities.value?.limits ?? {}),
  }));

  const platform = computed(() => extractPlatformOs(capabilities.value?.platform));
  const platformInfo = computed<CapabilitiesPlatformInfo | null>(() => {
    const raw = capabilities.value?.platform;
    return raw && typeof raw === "object" ? raw : null;
  });

  return {
    capabilities,
    loaded,
    loading,
    limits,
    platform,
    platformInfo,
    load,
    feature,
    isSupported,
    degradedMessage,
  };
}
