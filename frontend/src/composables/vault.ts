import { ref } from "vue";
import { isReadonlyMode } from "../api/client";
import { HostNotRunningError, sessionHostApi } from "../api/sessionHost";
import type { VaultState } from "../types/v44";

/**
 * Ephemeral vault status & clipboard countdown composable.
 * Security invariant: NEVER stores any plaintext password.
 */
export type VaultUiState = VaultState | "unavailable" | "unknown";

const state = ref<VaultUiState>("unknown");
const idleRemainingSeconds = ref<number | null>(null);
const dpapiEnabled = ref(false);
const backupExported = ref(true);
const hostError = ref("");
const refreshing = ref(false);

const clipboardSecondsLeft = ref(0);
const clipboardWarning = ref("");
let clipboardTimer: ReturnType<typeof setInterval> | null = null;
let idleTimer: ReturnType<typeof setInterval> | null = null;

function stopIdleTimer(): void {
  if (idleTimer) clearInterval(idleTimer);
  idleTimer = null;
}

function startIdleTimer(): void {
  stopIdleTimer();
  if (state.value !== "unlocked" || !idleRemainingSeconds.value || idleRemainingSeconds.value <= 0) return;
  idleTimer = setInterval(() => {
    if (idleRemainingSeconds.value === null) return;
    if (idleRemainingSeconds.value <= 1) {
      idleRemainingSeconds.value = 0;
      state.value = "locked";
      stopIdleTimer();
    } else {
      idleRemainingSeconds.value -= 1;
    }
  }, 1000);
}

function stopClipboardTimer(): void {
  if (clipboardTimer) clearInterval(clipboardTimer);
  clipboardTimer = null;
}

export function resetVaultUiState(): void {
  stopClipboardTimer();
  stopIdleTimer();
  state.value = "unknown";
  idleRemainingSeconds.value = null;
  dpapiEnabled.value = false;
  backupExported.value = true;
  hostError.value = "";
  refreshing.value = false;
  clipboardSecondsLeft.value = 0;
  clipboardWarning.value = "";
}

export function useVault() {
  async function refreshStatus(): Promise<VaultUiState> {
    if (isReadonlyMode()) {
      state.value = "unavailable";
      return state.value;
    }
    refreshing.value = true;
    try {
      const res = await sessionHostApi.getVaultStatus();
      state.value = res.state;
      idleRemainingSeconds.value = res.idle_remaining_seconds ?? null;
      dpapiEnabled.value = Boolean(res.dpapi_enabled);
      backupExported.value = res.backup_exported !== false;
      hostError.value = "";
      startIdleTimer();
      return state.value;
    } catch (err) {
      if (err instanceof HostNotRunningError) {
        state.value = "unavailable";
        hostError.value = err.message;
      } else {
        state.value = "unavailable";
        hostError.value = err instanceof Error ? err.message : String(err);
      }
      stopIdleTimer();
      return state.value;
    } finally {
      refreshing.value = false;
    }
  }

  function applyStatus(res: { state: VaultState; idle_remaining_seconds?: number | null; dpapi_enabled?: boolean; backup_exported?: boolean }): void {
    state.value = res.state;
    idleRemainingSeconds.value = res.idle_remaining_seconds ?? null;
    if (res.dpapi_enabled !== undefined) dpapiEnabled.value = Boolean(res.dpapi_enabled);
    if (res.backup_exported !== undefined) backupExported.value = Boolean(res.backup_exported);
    hostError.value = "";
    startIdleTimer();
  }

  async function lockNow(): Promise<void> {
    const res = await sessionHostApi.lockVault();
    applyStatus(res);
  }

  function startClipboardCountdown(seconds: number, warning?: string | null): void {
    stopClipboardTimer();
    clipboardSecondsLeft.value = Math.max(1, Math.round(seconds || 30));
    clipboardWarning.value = warning || "";
    clipboardTimer = setInterval(() => {
      if (clipboardSecondsLeft.value <= 1) {
        clipboardSecondsLeft.value = 0;
        clipboardWarning.value = "";
        stopClipboardTimer();
      } else {
        clipboardSecondsLeft.value -= 1;
      }
    }, 1000);
  }

  async function clearClipboardNow(): Promise<void> {
    try {
      await sessionHostApi.clearClipboard();
    } finally {
      stopClipboardTimer();
      clipboardSecondsLeft.value = 0;
      clipboardWarning.value = "";
    }
  }

  return {
    state,
    idleRemainingSeconds,
    dpapiEnabled,
    backupExported,
    hostError,
    refreshing,
    clipboardSecondsLeft,
    clipboardWarning,
    refreshStatus,
    applyStatus,
    lockNow,
    startClipboardCountdown,
    clearClipboardNow,
  };
}
