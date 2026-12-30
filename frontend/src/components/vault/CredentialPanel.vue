<script setup lang="ts">
import { computed, inject, onBeforeUnmount, onMounted, ref, watch } from "vue";
import { routeLocationKey } from "vue-router";
import {
  CheckCircle2,
  Clipboard,
  Download,
  Eye,
  EyeOff,
  History,
  KeyRound,
  Lock,
  RefreshCw,
  ShieldAlert,
  ShieldCheck,
  Unlock,
  Upload,
  X,
} from "lucide-vue-next";
import { isReadonlyMode } from "../../api/client";
import { HostNotRunningError, HostReloadRequiredError, sessionHostApi, VaultRateLimitError } from "../../api/sessionHost";
import { useCapabilities } from "../../composables/capabilities";
import { useLedgerAssets } from "../../composables/ledger";
import { CREDENTIAL_META_REFRESH_EVENT } from "../../composables/sessions";
import { showToast, toastError } from "../../composables/toast";
import { useVault } from "../../composables/vault";
import type { CredentialHistoryEntry, CredentialSetMeta, VaultRestoreInspectResponse } from "../../types/v44";
import NmButton from "../ui/NmButton.vue";
import NmDialog from "../ui/NmDialog.vue";
import NmSwitch from "../ui/NmSwitch.vue";

const props = withDefaults(
  defineProps<{
    assetId: string;
    assetName: string;
    initialPanel?: "credentials" | "restore";
  }>(),
  { initialPanel: "credentials" },
);

const open = defineModel<boolean>("open", { default: false });
const emit = defineEmits<{ updated: [] }>();

const readonly = isReadonlyMode();
const route = inject(routeLocationKey, null);
const vault = useVault();
const caps = useCapabilities();
const ledger = useLedgerAssets();

// --- Init / Unlock / Settings state ----------------------------------------
const initPwd = ref("");
const initPwdConfirm = ref("");
const initAck = ref(false);
const initBusy = ref(false);
const postInitBackupGuide = ref(false);

const unlockPwd = ref("");
const unlockBusy = ref(false);
const unlockError = ref("");
const retryCountdown = ref(0);
let retryTimer: ReturnType<typeof setInterval> | null = null;

const activeSubpanel = ref<"none" | "settings" | "backup" | "restore" | "change-pwd">("none");
// Q1: ephemeral local master password confirmation for .nmvault backup export (NEVER in Pinia).
const backupMasterPwd = ref("");
const backupPwd = ref("");
const backupPwdConfirm = ref("");
const backupBusy = ref(false);

// Q2: ephemeral local master password confirmation dialog for enabling Windows DPAPI (NEVER in Pinia).
const dpapiConfirmOpen = ref(false);
const dpapiMasterPwd = ref("");
const dpapiBusy = ref(false);
const dpapiError = ref("");

const restoreFile = ref<File | null>(null);
const restorePwd = ref("");
const restoreInspect = ref<VaultRestoreInspectResponse | null>(null);
const restoreBusy = ref(false);

const oldMasterPwd = ref("");
const newMasterPwd = ref("");
const newMasterPwdConfirm = ref("");
const changePwdBusy = ref(false);

// --- Credential sets & A/B slot state --------------------------------------
const setsLoading = ref(false);
const sets = ref<CredentialSetMeta[]>([]);
const activeSetId = ref("");
const historyOpen = ref(false);
const historyEntries = ref<CredentialHistoryEntry[]>([]);
const historyLoading = ref(false);

// --- Slot editor -----------------------------------------------------------
const editingSlot = ref<"A" | "B" | null>(null);
const editUsername = ref("");
const editPassword = ref("");
const editExpiresAt = ref("");
const editExpiryPolicy = ref("");
const editBusy = ref(false);

// --- P1-3 Scheme A: Ephemeral Plaintext Reveal (LOCAL ONLY, NEVER IN STORE) -
const revealTarget = ref<{ setId: string; slot: "A" | "B" } | null>(null);
const revealMasterPwd = ref("");
const revealBusy = ref(false);
const revealError = ref("");
const revealedPassword = ref("");
const revealedSlot = ref<"A" | "B" | null>(null);
const revealSecondsLeft = ref(0);
let revealTimer: ReturnType<typeof setInterval> | null = null;

// --- Rotation workflow (standby slot -> verify -> confirm switch) ----------
const rotationOpen = ref(false);
const rotationStep = ref<1 | 2>(1);
const rotationTargetSlot = ref<"A" | "B">("B");
const rotationNewPassword = ref("");
const rotationExpiresAt = ref("");
const rotationNote = ref("");
const rotationBusy = ref(false);

const currentSet = computed<CredentialSetMeta | null>(() => {
  if (!sets.value.length) return null;
  return sets.value.find((s) => s.set_id === activeSetId.value) ?? sets.value[0];
});

const vaultCap = computed(() => caps.feature("vault"));
const copyCap = computed(() => caps.feature("protected_copy"));
const isWindows = computed(() => {
  const raw = caps.capabilities.value?.platform ?? caps.platform.value;
  const p = (typeof raw === "string" ? raw : (raw?.os ?? raw?.distro ?? "")).toLowerCase();
  if (p) return p.includes("win");
  return typeof navigator !== "undefined" && /win/i.test(navigator.platform || navigator.userAgent || "");
});

const idleCountdownText = computed(() => {
  const s = vault.idleRemainingSeconds.value;
  if (s === null || s <= 0) return "";
  const m = Math.floor(s / 60);
  const rem = s % 60;
  return `${String(m).padStart(2, "0")}:${String(rem).padStart(2, "0")}`;
});

function clearRevealedPlaintext(): void {
  if (revealTimer) {
    clearInterval(revealTimer);
    revealTimer = null;
  }
  revealedPassword.value = "";
  revealedSlot.value = null;
  revealSecondsLeft.value = 0;
  revealMasterPwd.value = "";
  revealError.value = "";
}

function clearEphemeralPasswords(): void {
  clearRevealedPlaintext();
  backupMasterPwd.value = "";
  backupPwd.value = "";
  backupPwdConfirm.value = "";
  dpapiMasterPwd.value = "";
  dpapiError.value = "";
  oldMasterPwd.value = "";
  newMasterPwd.value = "";
  newMasterPwdConfirm.value = "";
  unlockPwd.value = "";
  initPwd.value = "";
  initPwdConfirm.value = "";
  restorePwd.value = "";
  editPassword.value = "";
  rotationNewPassword.value = "";
}

function reloadPage(): void {
  if (typeof window !== "undefined") {
    window.location.reload();
  }
}

function handleHostError(err: unknown, fallbackToast: string): boolean {
  if (err instanceof HostReloadRequiredError) {
    vault.markReloadRequired(err.message);
    return true;
  }
  if (err instanceof HostNotRunningError) {
    void vault.refreshStatus();
    return true;
  }
  toastError(err, fallbackToast);
  return false;
}

function stopRetryTimer(): void {
  if (retryTimer) {
    clearInterval(retryTimer);
    retryTimer = null;
  }
  retryCountdown.value = 0;
}

function startRetryTimer(seconds: number): void {
  stopRetryTimer();
  retryCountdown.value = Math.max(1, Math.ceil(seconds));
  retryTimer = setInterval(() => {
    if (retryCountdown.value <= 1) {
      stopRetryTimer();
    } else {
      retryCountdown.value -= 1;
    }
  }, 1000);
}

function onVisibilityChange(): void {
  if (typeof document !== "undefined" && document.hidden) {
    clearRevealedPlaintext();
  }
}

function onWindowBlur(): void {
  clearRevealedPlaintext();
}

function onCredentialMetaRefresh(event: Event): void {
  if (readonly || !open.value || vault.state.value !== "unlocked" || !props.assetId) return;
  const detail = (event as CustomEvent<{ assetId?: string }>).detail;
  if (detail?.assetId && detail.assetId !== props.assetId) return;
  void loadSets();
}

async function loadVaultAndSets(): Promise<void> {
  if (readonly || !open.value) return;
  await caps.load();
  const st = await vault.refreshStatus();
  if (st === "unlocked" && props.assetId) {
    await loadSets();
  }
}

async function loadSets(): Promise<void> {
  if (!props.assetId || vault.state.value !== "unlocked") {
    sets.value = [];
    return;
  }
  setsLoading.value = true;
  try {
    const list = await sessionHostApi.listCredentialSets(props.assetId);
    sets.value = list;
    ledger.setAssetCredentialSets(props.assetId, list);
    if (list.length && !list.some((s) => s.set_id === activeSetId.value)) {
      activeSetId.value = list[0].set_id;
    }
  } catch (err) {
    if (err instanceof HostReloadRequiredError) {
      vault.markReloadRequired(err.message);
    } else if (err instanceof HostNotRunningError) {
      await vault.refreshStatus();
    } else {
      toastError(err, "读取凭据元信息失败");
    }
  } finally {
    setsLoading.value = false;
  }
}

async function submitInit(): Promise<void> {
  if (initPwd.value.length < 12) {
    showToast("主密码长度至少为 12 位", "error");
    return;
  }
  if (initPwd.value !== initPwdConfirm.value) {
    showToast("两次输入的主密码不一致", "error");
    return;
  }
  if (!initAck.value) {
    showToast("请先勾选确认「忘记主密码不可恢复」", "error");
    return;
  }
  initBusy.value = true;
  try {
    const res = await sessionHostApi.initVault(initPwd.value);
    initPwd.value = "";
    initPwdConfirm.value = "";
    vault.applyStatus(res);
    postInitBackupGuide.value = true;
    showToast("保险箱初始化成功，请立即导出 .nmvault 加密备份");
    await loadSets();
  } catch (err) {
    toastError(err, "初始化保险箱失败");
  } finally {
    initBusy.value = false;
  }
}

async function submitUnlock(): Promise<void> {
  if (!unlockPwd.value || retryCountdown.value > 0) return;
  unlockBusy.value = true;
  unlockError.value = "";
  try {
    const res = await sessionHostApi.unlockVault(unlockPwd.value);
    unlockPwd.value = "";
    stopRetryTimer();
    vault.applyStatus(res);
    showToast("保险箱已解锁");
    await loadSets();
  } catch (err) {
    if (err instanceof HostReloadRequiredError) {
      vault.markReloadRequired(err.message);
    } else if (err instanceof VaultRateLimitError) {
      startRetryTimer(err.retryAfterSeconds);
      unlockError.value = err.message;
    } else {
      unlockError.value = err instanceof Error ? err.message : "解锁失败";
    }
  } finally {
    unlockBusy.value = false;
  }
}

async function lockVaultNow(): Promise<void> {
  clearRevealedPlaintext();
  try {
    await vault.lockNow();
    sets.value = [];
    activeSubpanel.value = "none";
    showToast("保险箱已立即锁定");
  } catch (err) {
    toastError(err, "锁定失败");
  }
}

async function toggleDpapi(enabled: boolean): Promise<void> {
  if (enabled) {
    // Q2: Enabling Windows DPAPI requires re-confirming current master_password in a modal.
    dpapiMasterPwd.value = "";
    dpapiError.value = "";
    dpapiConfirmOpen.value = true;
    return;
  }
  // Disabling DPAPI does NOT require master_password.
  try {
    const res = await sessionHostApi.patchVaultSettings({ dpapi_enabled: false });
    vault.applyStatus(res);
    showToast("已关闭 Windows DPAPI 快捷解锁");
  } catch (err) {
    handleHostError(err, "更新保险箱设置失败");
  }
}

async function confirmEnableDpapi(): Promise<void> {
  if (!dpapiMasterPwd.value) {
    dpapiError.value = "请输入当前保险箱主密码";
    return;
  }
  const masterPwd = dpapiMasterPwd.value;
  dpapiBusy.value = true;
  dpapiError.value = "";
  try {
    const res = await sessionHostApi.patchVaultSettings({
      dpapi_enabled: true,
      master_password: masterPwd,
    });
    vault.applyStatus(res);
    dpapiConfirmOpen.value = false;
    showToast("已开启 Windows DPAPI 快捷解锁");
  } catch (err) {
    if (err instanceof HostReloadRequiredError) {
      dpapiConfirmOpen.value = false;
      vault.markReloadRequired(err.message);
    } else {
      dpapiError.value = err instanceof Error ? err.message : "主密码校验失败，未能开启 DPAPI";
    }
  } finally {
    dpapiMasterPwd.value = "";
    dpapiBusy.value = false;
  }
}

async function submitChangeMasterPassword(): Promise<void> {
  if (newMasterPwd.value.length < 12) {
    showToast("新主密码至少 12 位", "error");
    return;
  }
  if (newMasterPwd.value !== newMasterPwdConfirm.value) {
    showToast("两次输入的新主密码不一致", "error");
    return;
  }
  changePwdBusy.value = true;
  try {
    await sessionHostApi.changeMasterPassword(oldMasterPwd.value, newMasterPwd.value);
    oldMasterPwd.value = "";
    newMasterPwd.value = "";
    newMasterPwdConfirm.value = "";
    activeSubpanel.value = "none";
    showToast("主密码已更新，建议重新导出 .nmvault 备份");
  } catch (err) {
    handleHostError(err, "修改主密码失败");
  } finally {
    changePwdBusy.value = false;
  }
}

async function submitExportBackup(): Promise<void> {
  if (!backupMasterPwd.value) {
    showToast("请输入当前主密码以确认导出备份", "error");
    return;
  }
  if (backupPwd.value.length < 8) {
    showToast("请设置至少 8 位的独立备份口令", "error");
    return;
  }
  if (backupPwd.value !== backupPwdConfirm.value) {
    showToast("两次输入的独立备份口令不一致", "error");
    return;
  }
  const masterPwd = backupMasterPwd.value;
  const bkpPwd = backupPwd.value;
  backupBusy.value = true;
  try {
    const blob = await sessionHostApi.exportVaultBackup(masterPwd, bkpPwd);
    const url = URL.createObjectURL(blob);
    const a = document.createElement("a");
    a.href = url;
    a.download = `netmonitor-vault-${new Date().toISOString().slice(0, 10)}.nmvault`;
    a.click();
    setTimeout(() => {
      if (typeof URL.revokeObjectURL === "function") URL.revokeObjectURL(url);
    }, 1000);
    backupPwd.value = "";
    backupPwdConfirm.value = "";
    postInitBackupGuide.value = false;
    activeSubpanel.value = "none";
    showToast("已导出 .nmvault 加密备份文件");
  } catch (err) {
    handleHostError(err, "导出备份失败");
  } finally {
    // Q1: Always wipe local master_password immediately after submission.
    backupMasterPwd.value = "";
    backupBusy.value = false;
  }
}

function onRestoreFileChange(event: Event): void {
  const input = event.target as HTMLInputElement;
  restoreFile.value = input.files?.[0] ?? null;
  restoreInspect.value = null;
}

async function inspectRestore(): Promise<void> {
  if (!restoreFile.value || !restorePwd.value) return;
  restoreBusy.value = true;
  try {
    const buf = await restoreFile.value.arrayBuffer();
    restoreInspect.value = await sessionHostApi.inspectVaultRestore(buf, restorePwd.value);
  } catch (err) {
    toastError(err, "校验备份文件失败");
  } finally {
    restoreBusy.value = false;
  }
}

async function commitRestore(): Promise<void> {
  if (!restoreInspect.value) return;
  restoreBusy.value = true;
  try {
    const res = await sessionHostApi.commitVaultRestore({
      restore_token: restoreInspect.value.restore_token,
      backup_password: restorePwd.value,
      mode: "merge",
    });
    restorePwd.value = "";
    restoreFile.value = null;
    restoreInspect.value = null;
    activeSubpanel.value = "none";
    showToast(`备份恢复完成${res.restored_sets !== undefined ? `（${res.restored_sets} 组凭据）` : ""}`);
    ledger.invalidateVaultSummaries();
    await loadVaultAndSets();
    emit("updated");
  } catch (err) {
    toastError(err, "恢复备份失败");
  } finally {
    restoreBusy.value = false;
  }
}

async function copySlot(slot: "A" | "B"): Promise<void> {
  if (!currentSet.value) return;
  try {
    const res = await sessionHostApi.copyCredentialSlot(currentSet.value.set_id, slot);
    const secs = res.clear_after_seconds || caps.limits.value.clipboard_clear_seconds || 30;
    const warn = res.warning || (!copyCap.value.supported ? copyCap.value.message : "") || "";
    vault.startClipboardCountdown(secs, warn);
    showToast(`已复制槽位 ${slot} 密码，${secs} 秒后自动清空剪贴板`);
  } catch (err) {
    toastError(err, `复制槽位 ${slot} 失败`);
  }
}

async function clearClipboardNow(): Promise<void> {
  try {
    await vault.clearClipboardNow();
    showToast("已立即清空剪贴板");
  } catch (err) {
    toastError(err, "清空剪贴板失败");
  }
}

function requestReveal(slot: "A" | "B"): void {
  if (!currentSet.value) return;
  clearRevealedPlaintext();
  revealTarget.value = { setId: currentSet.value.set_id, slot };
}

async function confirmReveal(): Promise<void> {
  if (!revealTarget.value || !revealMasterPwd.value) return;
  revealBusy.value = true;
  revealError.value = "";
  try {
    const target = revealTarget.value;
    const res = await sessionHostApi.revealCredentialSlot(target.setId, target.slot, revealMasterPwd.value);
    revealMasterPwd.value = "";
    revealTarget.value = null;
    const ttl = Math.min(15, Math.max(1, Math.round(res.ttl_seconds || 15)));
    revealedPassword.value = res.password;
    revealedSlot.value = target.slot;
    revealSecondsLeft.value = ttl;
    revealTimer = setInterval(() => {
      if (revealSecondsLeft.value <= 1) {
        clearRevealedPlaintext();
      } else {
        revealSecondsLeft.value -= 1;
      }
    }, 1000);
  } catch (err) {
    revealError.value = err instanceof Error ? err.message : "主密码校验失败";
  } finally {
    revealBusy.value = false;
  }
}

function openSlotEditor(slot: "A" | "B"): void {
  editingSlot.value = slot;
  editUsername.value = currentSet.value?.username || "";
  editPassword.value = "";
  const meta = slot === "A" ? currentSet.value?.slot_a : currentSet.value?.slot_b;
  editExpiresAt.value = meta?.expires_at ? meta.expires_at.slice(0, 10) : "";
  editExpiryPolicy.value = meta?.expiry_policy || "";
}

async function saveSlot(): Promise<void> {
  if (!editingSlot.value || !editPassword.value) return;
  const savedSlot = editingSlot.value;
  editBusy.value = true;
  try {
    const setId = currentSet.value?.set_id || `set-${props.assetId}`;
    const updated = await sessionHostApi.putCredentialSlot(setId, savedSlot, {
      asset_id: props.assetId,
      username: editUsername.value.trim() || undefined,
      password: editPassword.value,
      expires_at: editExpiresAt.value || null,
      expiry_policy: editExpiryPolicy.value.trim() || null,
    });
    editPassword.value = "";
    editingSlot.value = null;
    const idx = sets.value.findIndex((s) => s.set_id === updated.set_id);
    if (idx >= 0) sets.value[idx] = updated;
    else {
      sets.value = [...sets.value, updated];
      activeSetId.value = updated.set_id;
    }
    ledger.setAssetCredentialSets(props.assetId, sets.value);
    showToast(`已保存槽位 ${savedSlot} 凭据`);
    emit("updated");
  } catch (err) {
    toastError(err, "保存槽位失败");
  } finally {
    editBusy.value = false;
  }
}

async function confirmLoginSuccess(slot: "A" | "B"): Promise<void> {
  if (!currentSet.value) return;
  try {
    const updated = await sessionHostApi.reportLoginResult(currentSet.value.set_id, slot, true);
    const idx = sets.value.findIndex((s) => s.set_id === updated.set_id);
    if (idx >= 0) sets.value[idx] = updated;
    ledger.setAssetCredentialSets(props.assetId, sets.value);
    showToast(`已记住槽位 ${slot} 为当前有效密码`);
    emit("updated");
  } catch (err) {
    toastError(err, "记录有效槽位失败");
  }
}

function openRotationDialog(): void {
  const standby: "A" | "B" = currentSet.value?.active_slot === "B" ? "A" : "B";
  rotationTargetSlot.value = standby;
  rotationStep.value = 1;
  rotationNewPassword.value = "";
  rotationExpiresAt.value = "";
  rotationNote.value = "";
  rotationOpen.value = true;
}

async function submitRotationStep1(): Promise<void> {
  if (!currentSet.value || !rotationNewPassword.value) return;
  rotationBusy.value = true;
  try {
    const updated = await sessionHostApi.registerRotation(currentSet.value.set_id, {
      target_slot: rotationTargetSlot.value,
      new_password: rotationNewPassword.value,
      confirm_switch: false,
      expires_at: rotationExpiresAt.value || null,
      note: rotationNote.value.trim() || undefined,
    });
    rotationNewPassword.value = "";
    const idx = sets.value.findIndex((s) => s.set_id === updated.set_id);
    if (idx >= 0) sets.value[idx] = updated;
    ledger.setAssetCredentialSets(props.assetId, sets.value);
    rotationStep.value = 2;
    showToast(`已写入备用槽 ${rotationTargetSlot.value}，请验证新密码可登录后确认切换`);
    emit("updated");
  } catch (err) {
    toastError(err, "写入备用槽失败");
  } finally {
    rotationBusy.value = false;
  }
}

async function submitRotationStep2(): Promise<void> {
  if (!currentSet.value) return;
  rotationBusy.value = true;
  try {
    const updated = await sessionHostApi.registerRotation(currentSet.value.set_id, {
      target_slot: rotationTargetSlot.value,
      confirm_switch: true,
      note: rotationNote.value.trim() || undefined,
    });
    const idx = sets.value.findIndex((s) => s.set_id === updated.set_id);
    if (idx >= 0) sets.value[idx] = updated;
    ledger.setAssetCredentialSets(props.assetId, sets.value);
    rotationOpen.value = false;
    showToast(`已将有效密码切换至槽位 ${rotationTargetSlot.value}`);
    emit("updated");
  } catch (err) {
    toastError(err, "确认切换有效槽位失败");
  } finally {
    rotationBusy.value = false;
  }
}

async function toggleHistory(): Promise<void> {
  historyOpen.value = !historyOpen.value;
  if (!historyOpen.value || !currentSet.value) return;
  historyLoading.value = true;
  try {
    historyEntries.value = await sessionHostApi.getCredentialHistory(currentSet.value.set_id);
  } catch (err) {
    toastError(err, "加载凭据历史失败");
  } finally {
    historyLoading.value = false;
  }
}

function formatExpiry(expiresAt?: string | null): { text: string; tone: "ok" | "warn" | "danger" | "muted" } {
  if (!expiresAt) return { text: "未设置有效期", tone: "muted" };
  const target = new Date(expiresAt);
  if (Number.isNaN(target.getTime())) return { text: "未设置有效期", tone: "muted" };
  const days = Math.ceil((target.getTime() - Date.now()) / 86_400_000);
  if (days < 0) return { text: `已过期 ${Math.abs(days)} 天`, tone: "danger" };
  if (days <= 14) return { text: `${days} 天后到期`, tone: "warn" };
  return { text: `${expiresAt.slice(0, 10)} 到期`, tone: "ok" };
}

function formatShortTime(ts?: string | null): string {
  if (!ts) return "暂无记录";
  return ts.replace("T", " ").slice(0, 16);
}

watch(activeSubpanel, (panel) => {
  if (panel !== "backup") {
    backupMasterPwd.value = "";
    backupPwd.value = "";
    backupPwdConfirm.value = "";
  }
  if (panel !== "change-pwd") {
    oldMasterPwd.value = "";
    newMasterPwd.value = "";
    newMasterPwdConfirm.value = "";
  }
});

watch(postInitBackupGuide, (visible) => {
  if (!visible) {
    backupMasterPwd.value = "";
    backupPwd.value = "";
    backupPwdConfirm.value = "";
  }
});

watch(dpapiConfirmOpen, (isOpen) => {
  if (!isOpen) {
    dpapiMasterPwd.value = "";
    dpapiError.value = "";
  }
});

watch(open, (isOpen) => {
  if (!isOpen) {
    clearEphemeralPasswords();
    revealTarget.value = null;
    editingSlot.value = null;
    rotationOpen.value = false;
    dpapiConfirmOpen.value = false;
    return;
  }
  if (props.initialPanel === "restore") {
    activeSubpanel.value = "restore";
  }
  void loadVaultAndSets();
});

watch(() => props.assetId, () => {
  clearRevealedPlaintext();
  revealTarget.value = null;
  editingSlot.value = null;
  historyOpen.value = false;
  historyEntries.value = [];
  if (open.value && vault.state.value === "unlocked") {
    void loadSets();
  }
});

watch(() => route?.fullPath, () => {
  clearRevealedPlaintext();
});

onMounted(() => {
  if (typeof document !== "undefined") {
    document.addEventListener("visibilitychange", onVisibilityChange);
  }
  if (typeof window !== "undefined") {
    window.addEventListener("blur", onWindowBlur);
    window.addEventListener(CREDENTIAL_META_REFRESH_EVENT, onCredentialMetaRefresh);
  }
  if (open.value) {
    void loadVaultAndSets();
  }
});

onBeforeUnmount(() => {
  clearEphemeralPasswords();
  stopRetryTimer();
  if (typeof document !== "undefined") {
    document.removeEventListener("visibilitychange", onVisibilityChange);
  }
  if (typeof window !== "undefined") {
    window.removeEventListener("blur", onWindowBlur);
    window.removeEventListener(CREDENTIAL_META_REFRESH_EVENT, onCredentialMetaRefresh);
  }
});
</script>

<template>
  <aside
    v-if="!readonly && open"
    class="cred-drawer"
    aria-label="双密码凭据抽屉"
    data-test="credential-panel"
  >
    <header class="cd-header">
      <div class="cd-title-wrap">
        <KeyRound :size="16" class="cd-ico" aria-hidden="true" />
        <div class="cd-title-col">
          <h2 class="cd-title">{{ assetName || "双密码保险箱" }}</h2>
          <span class="cd-sub">独立加密会话宿主 · A/B 双槽凭据</span>
        </div>
      </div>
      <button type="button" class="cd-close" aria-label="关闭凭据抽屉" @click="open = false">
        <X :size="15" aria-hidden="true" />
      </button>
    </header>

    <!-- Clipboard active countdown banner -->
    <div v-if="vault.clipboardSecondsLeft.value > 0" class="cd-clip-banner" role="status" data-test="clipboard-banner">
      <div class="cd-clip-row">
        <span>剪贴板将于 <strong class="num">{{ vault.clipboardSecondsLeft.value }}s</strong> 后自动清空</span>
        <NmButton size="sm" variant="quiet" data-test="clear-clipboard-btn" @click="clearClipboardNow">立即清空</NmButton>
      </div>
      <p v-if="vault.clipboardWarning.value" class="cd-clip-warn">
        <ShieldAlert :size="13" aria-hidden="true" />
        <span>{{ vault.clipboardWarning.value }}</span>
      </p>
    </div>

    <!-- Capability degraded notice -->
    <div v-if="!vaultCap.supported" class="cd-body">
      <div class="cd-notice warn" data-test="vault-degraded-notice">
        <ShieldAlert :size="16" aria-hidden="true" />
        <div>
          <strong>保险箱功能受限</strong>
          <p>{{ caps.degradedMessage("vault") }}</p>
        </div>
      </div>
    </div>

    <!-- Session Host CSP reload required -->
    <div v-else-if="vault.reloadRequired.value" class="cd-body">
      <div class="cd-notice warn" data-test="host-reload-required">
        <ShieldAlert :size="16" aria-hidden="true" />
        <div>
          <strong>需要刷新页面以同步会话宿主安全策略</strong>
          <p>{{ vault.hostError.value || "会话宿主在页面加载后才就绪或切换了端口，当前页面 CSP 尚未放行新端口，请刷新页面后重试。" }}</p>
        </div>
      </div>
      <NmButton variant="primary" data-test="reload-page-btn" @click="reloadPage">
        <RefreshCw :size="14" aria-hidden="true" />
        <span>立即刷新页面</span>
      </NmButton>
    </div>

    <!-- Session Host not running -->
    <div v-else-if="vault.state.value === 'unavailable'" class="cd-body">
      <div class="cd-notice" data-test="host-not-running">
        <ShieldAlert :size="16" aria-hidden="true" />
        <div>
          <strong>保险箱服务未启动</strong>
          <p>{{ vault.hostError.value || "未检测到本地会话宿主进程。监控告警与资产台账浏览不受影响。" }}</p>
        </div>
      </div>
      <NmButton :loading="vault.refreshing.value" @click="loadVaultAndSets">
        <RefreshCw :size="14" aria-hidden="true" />
        <span>重试连接</span>
      </NmButton>
    </div>

    <!-- Uninitialized Vault onboarding -->
    <div v-else-if="vault.state.value === 'uninitialized'" class="cd-body">
      <div class="cd-alert-danger">
        <ShieldAlert :size="16" aria-hidden="true" />
        <div>
          <strong>首次使用需设置保险箱主密码</strong>
          <p>主密码仅由您本人掌握，<strong>忘记后无法通过任何方式找回</strong>。创建完成后系统将引导立即导出 <code>.nmvault</code> 离线加密备份。</p>
        </div>
      </div>

      <form class="cd-form" data-test="vault-init-form" @submit.prevent="submitInit">
        <label class="cd-field">
          <span>设置主密码（至少 12 位）</span>
          <input v-model="initPwd" type="password" autocomplete="new-password" minlength="12" required placeholder="建议包含大小写字母、数字和符号" />
          <small class="num" :class="initPwd.length >= 12 ? 'ok-text' : 'muted-text'">当前长度：{{ initPwd.length }} / 12</small>
        </label>
        <label class="cd-field">
          <span>确认主密码</span>
          <input v-model="initPwdConfirm" type="password" autocomplete="new-password" minlength="12" required placeholder="请再次输入主密码" />
        </label>
        <label class="cd-check">
          <input v-model="initAck" type="checkbox" />
          <span>我已了解忘记主密码将无法恢复，并会在创建后导出 <code>.nmvault</code> 备份</span>
        </label>
        <NmButton type="submit" variant="primary" :loading="initBusy" :disabled="initPwd.length < 12 || initPwd !== initPwdConfirm || !initAck">
          创建加密保险箱
        </NmButton>
      </form>

      <div class="cd-divider" />
      <NmButton variant="quiet" @click="activeSubpanel = activeSubpanel === 'restore' ? 'none' : 'restore'">
        <Upload :size="14" aria-hidden="true" />
        <span>已有 .nmvault 备份？点此恢复</span>
      </NmButton>
    </div>

    <!-- Locked Vault -->
    <div v-else-if="vault.state.value === 'locked'" class="cd-body">
      <div class="cd-lock-card">
        <Lock :size="20" class="cd-lock-ico" aria-hidden="true" />
        <h3>保险箱已锁定</h3>
        <p class="muted-text">请输入主密码以查看、复制或轮换设备双密码凭据。</p>
      </div>

      <form class="cd-form" data-test="vault-unlock-form" @submit.prevent="submitUnlock">
        <label class="cd-field">
          <span>主密码</span>
          <input v-model="unlockPwd" type="password" autocomplete="current-password" required placeholder="请输入保险箱主密码" :disabled="retryCountdown > 0" />
        </label>
        <p v-if="retryCountdown > 0" class="cd-err num" role="alert" data-test="unlock-retry-countdown">
          尝试次数过多，请 {{ retryCountdown }} 秒后重试
        </p>
        <p v-else-if="unlockError" class="cd-err" role="alert">{{ unlockError }}</p>
        <NmButton type="submit" variant="primary" :loading="unlockBusy" :disabled="!unlockPwd || retryCountdown > 0">
          <Unlock :size="14" aria-hidden="true" />
          <span>{{ retryCountdown > 0 ? `等待退避 (${retryCountdown}s)` : "解锁保险箱" }}</span>
        </NmButton>
      </form>

      <div class="cd-divider" />
      <NmButton variant="quiet" @click="activeSubpanel = activeSubpanel === 'restore' ? 'none' : 'restore'">
        <Upload :size="14" aria-hidden="true" />
        <span>从 .nmvault 加密备份恢复</span>
      </NmButton>
    </div>

    <!-- Unlocked Vault -->
    <div v-else-if="vault.state.value === 'unlocked'" class="cd-body">
      <!-- Post-init forced backup guidance -->
      <section v-if="postInitBackupGuide" class="cd-card cd-backup-guide" data-test="post-init-backup-guide">
        <div class="cd-guide-head">
          <ShieldCheck :size="16" aria-hidden="true" />
          <strong>最后一步：导出 .nmvault 应急备份</strong>
        </div>
        <p class="muted-text">请使用<strong>独立备份口令</strong>导出加密备份文件，妥善保存在离线 U 盘或安全位置。</p>
        <div class="cd-form">
          <label class="cd-field">
            <span>当前主密码（二次确认）</span>
            <input v-model="backupMasterPwd" type="password" autocomplete="current-password" placeholder="请输入当前保险箱主密码以确认导出" data-test="backup-master-input" />
          </label>
          <label class="cd-field">
            <span>独立备份口令（至少 8 位）</span>
            <input v-model="backupPwd" type="password" autocomplete="new-password" placeholder="与主密码独立，用于解密备份文件" data-test="backup-pwd-input" />
          </label>
          <label class="cd-field">
            <span>确认备份口令</span>
            <input v-model="backupPwdConfirm" type="password" autocomplete="new-password" placeholder="请再次输入备份口令" data-test="backup-pwd-confirm-input" />
          </label>
          <div class="cd-row-btns">
            <NmButton
              variant="primary"
              :loading="backupBusy"
              :disabled="!backupMasterPwd || backupPwd.length < 8 || backupPwd !== backupPwdConfirm"
              data-test="backup-export-submit"
              @click="submitExportBackup"
            >
              <Download :size="14" aria-hidden="true" />
              <span>立即导出 .nmvault</span>
            </NmButton>
            <NmButton variant="quiet" @click="postInitBackupGuide = false">稍后再导</NmButton>
          </div>
        </div>
      </section>

      <!-- Unlocked status toolbar -->
      <div class="cd-status-bar">
        <span class="cd-unlocked-pill">
          <ShieldCheck :size="13" aria-hidden="true" />
          <span>已解锁</span>
          <span v-if="idleCountdownText" class="num muted-text">· {{ idleCountdownText }}</span>
        </span>
        <div class="cd-status-actions">
          <button type="button" class="cd-mini-btn" data-test="vault-backup-tab-btn" @click="activeSubpanel = activeSubpanel === 'backup' ? 'none' : 'backup'">备份/恢复</button>
          <button type="button" class="cd-mini-btn" data-test="vault-settings-tab-btn" @click="activeSubpanel = activeSubpanel === 'settings' ? 'none' : 'settings'">安全</button>
          <button type="button" class="cd-mini-btn danger" data-test="vault-lock-btn" @click="lockVaultNow">立即锁定</button>
        </div>
      </div>

      <!-- Vault security settings subpanel -->
      <section v-if="activeSubpanel === 'settings'" class="cd-card">
        <h3 class="cd-card-title">保险箱安全设置</h3>
        <label class="cd-switch-row">
          <div>
            <div class="cd-switch-label">Windows DPAPI 本机免密解锁</div>
            <div class="muted-text">{{ isWindows ? "默认关闭；开启后当前 Windows 账户登录时可免输主密码" : "仅 Windows 平台可用" }}</div>
          </div>
          <NmSwitch :model-value="vault.dpapiEnabled.value" label="Windows DPAPI 开关" :disabled="!isWindows" data-test="dpapi-switch" @update:model-value="toggleDpapi" />
        </label>
        <div class="cd-divider" />
        <button type="button" class="cd-link-btn" @click="activeSubpanel = 'change-pwd'">修改保险箱主密码 →</button>
      </section>

      <!-- Change master password subpanel -->
      <section v-if="activeSubpanel === 'change-pwd'" class="cd-card">
        <h3 class="cd-card-title">修改主密码</h3>
        <form class="cd-form" @submit.prevent="submitChangeMasterPassword">
          <label class="cd-field"><span>当前主密码</span><input v-model="oldMasterPwd" type="password" required /></label>
          <label class="cd-field"><span>新主密码（≥12 位）</span><input v-model="newMasterPwd" type="password" minlength="12" required /></label>
          <label class="cd-field"><span>确认新主密码</span><input v-model="newMasterPwdConfirm" type="password" minlength="12" required /></label>
          <div class="cd-row-btns">
            <NmButton size="sm" @click="activeSubpanel = 'none'">取消</NmButton>
            <NmButton size="sm" variant="primary" type="submit" :loading="changePwdBusy">保存新主密码</NmButton>
          </div>
        </form>
      </section>

      <!-- Backup / Restore subpanel -->
      <section v-if="activeSubpanel === 'backup'" class="cd-card" data-test="vault-backup-panel">
        <h3 class="cd-card-title">导出 .nmvault 加密备份</h3>
        <p class="muted-text">需输入当前主密码二次确认，并使用独立备份口令加密；可跨机迁移或应急恢复。</p>
        <div class="cd-form">
          <label class="cd-field">
            <span>当前主密码（二次确认）</span>
            <input v-model="backupMasterPwd" type="password" autocomplete="current-password" placeholder="输入当前保险箱主密码" data-test="backup-master-input" />
          </label>
          <label class="cd-field">
            <span>独立备份口令（≥8 位）</span>
            <input v-model="backupPwd" type="password" autocomplete="new-password" placeholder="用于解密 .nmvault 文件" data-test="backup-pwd-input" />
          </label>
          <label class="cd-field">
            <span>确认备份口令</span>
            <input v-model="backupPwdConfirm" type="password" autocomplete="new-password" placeholder="请再次输入备份口令" data-test="backup-pwd-confirm-input" />
          </label>
          <div class="cd-row-btns">
            <NmButton
              size="sm"
              variant="primary"
              :loading="backupBusy"
              :disabled="!backupMasterPwd || backupPwd.length < 8 || backupPwd !== backupPwdConfirm"
              data-test="backup-export-submit"
              @click="submitExportBackup"
            >
              导出 .nmvault
            </NmButton>
            <NmButton size="sm" variant="quiet" @click="activeSubpanel = 'restore'">切换到恢复备份</NmButton>
          </div>
        </div>
      </section>

      <!-- Plaintext reveal verification prompt (Scheme A) -->
      <section v-if="revealTarget" class="cd-card cd-reveal-prompt" data-test="reveal-reauth-box">
        <h3 class="cd-card-title">重输主密码以查看槽位 {{ revealTarget.slot }} 明文</h3>
        <p class="muted-text">校验通过后将短暂展示 15 秒，切页、失焦或关闭抽屉时立即清空归零。</p>
        <form class="cd-form" @submit.prevent="confirmReveal">
          <input v-model="revealMasterPwd" type="password" autocomplete="current-password" required placeholder="请重新输入保险箱主密码" data-test="reveal-master-input" />
          <p v-if="revealError" class="cd-err" role="alert">{{ revealError }}</p>
          <div class="cd-row-btns">
            <NmButton size="sm" @click="revealTarget = null; revealMasterPwd = ''; revealError = ''">取消</NmButton>
            <NmButton size="sm" variant="primary" type="submit" :loading="revealBusy" data-test="reveal-confirm-btn">验证并查看</NmButton>
          </div>
        </form>
      </section>

      <!-- Ephemeral revealed plaintext box (15s auto-zero) -->
      <section v-if="revealedPassword" class="cd-card cd-revealed-box" role="status" data-test="revealed-plaintext-box">
        <div class="cd-revealed-head">
          <span>槽位 {{ revealedSlot }} 明文（<strong class="num">{{ revealSecondsLeft }}s</strong> 后清空）</span>
          <button type="button" class="cd-mini-btn" data-test="hide-plaintext-btn" @click="clearRevealedPlaintext">
            <EyeOff :size="13" aria-hidden="true" />
            <span>立即隐藏</span>
          </button>
        </div>
        <code class="cd-plaintext num" data-test="revealed-plaintext-value">{{ revealedPassword }}</code>
      </section>

      <!-- Selected Asset A/B Dual-Slot Credentials -->
      <template v-if="assetId">
        <div v-if="setsLoading" class="muted-text">正在加载凭据元信息…</div>
        <template v-else-if="currentSet">
          <section class="cd-meta-summary">
            <div class="cd-meta-row">
              <span class="muted-text">登录账号</span>
              <strong class="num">{{ currentSet.username || "未设置" }}</strong>
            </div>
            <div class="cd-meta-row">
              <span class="muted-text">当前有效槽</span>
              <span class="slot-active-badge" :class="`active-${currentSet.active_slot}`" data-test="active-slot-badge">
                {{ currentSet.active_slot === "A" ? "槽位 A 有效" : currentSet.active_slot === "B" ? "槽位 B 有效" : "有效槽未知" }}
              </span>
            </div>
          </section>

          <!-- Slot A & Slot B Cards -->
          <div class="cd-slots">
            <article
              v-for="slotKey in (['A', 'B'] as const)"
              :key="slotKey"
              class="cd-slot-card"
              :class="{ 'is-active': currentSet.active_slot === slotKey }"
              :data-test="`slot-card-${slotKey}`"
            >
              <div class="cd-slot-head">
                <div class="cd-slot-title">
                  <strong>{{ slotKey === "A" ? "密码槽 A" : "备用槽 B" }}</strong>
                  <span v-if="currentSet.active_slot === slotKey" class="cd-chip-ok">当前有效</span>
                  <span v-else-if="(slotKey === 'A' ? currentSet.slot_a : currentSet.slot_b).has_value" class="cd-chip-muted">备用已存</span>
                  <span v-else class="cd-chip-empty">未录入</span>
                </div>
                <button type="button" class="cd-link-btn" @click="openSlotEditor(slotKey)">
                  {{ (slotKey === "A" ? currentSet.slot_a : currentSet.slot_b).has_value ? "更新" : "录入" }}
                </button>
              </div>

              <div class="cd-slot-meta">
                <span>上次成功：{{ formatShortTime((slotKey === "A" ? currentSet.slot_a : currentSet.slot_b).last_success_at) }}</span>
                <span>修改时间：{{ formatShortTime((slotKey === "A" ? currentSet.slot_a : currentSet.slot_b).changed_at) }}</span>
                <span :class="`exp-${formatExpiry((slotKey === 'A' ? currentSet.slot_a : currentSet.slot_b).expires_at).tone}`">
                  有效期：{{ formatExpiry((slotKey === "A" ? currentSet.slot_a : currentSet.slot_b).expires_at).text }}
                </span>
              </div>

              <div v-if="(slotKey === 'A' ? currentSet.slot_a : currentSet.slot_b).has_value" class="cd-slot-actions">
                <NmButton size="sm" :variant="currentSet.active_slot === slotKey ? 'primary' : 'secondary'" :data-test="`copy-slot-${slotKey}`" @click="copySlot(slotKey)">
                  <Clipboard :size="13" aria-hidden="true" />
                  <span>{{ slotKey === "A" ? "复制密码 A" : "复制备用 B" }}</span>
                </NmButton>
                <NmButton size="sm" variant="quiet" :data-test="`reveal-slot-${slotKey}`" @click="requestReveal(slotKey)">
                  <Eye :size="13" aria-hidden="true" />
                  <span>查看明文</span>
                </NmButton>
              </div>
              <div v-if="(slotKey === 'A' ? currentSet.slot_a : currentSet.slot_b).has_value && currentSet.active_slot !== slotKey" class="cd-confirm-row">
                <button type="button" class="cd-confirm-link" :data-test="`confirm-login-${slotKey}`" @click="confirmLoginSuccess(slotKey)">
                  <CheckCircle2 :size="13" aria-hidden="true" />
                  <span>确认本次用槽位 {{ slotKey }} 登录成功（记住有效槽）</span>
                </button>
              </div>
            </article>
          </div>

          <!-- Rotation & History actions -->
          <div class="cd-footer-actions">
            <NmButton size="sm" data-test="open-rotation-btn" @click="openRotationDialog">登记改密（双槽轮换）</NmButton>
            <NmButton size="sm" variant="quiet" @click="toggleHistory">
              <History :size="13" aria-hidden="true" />
              <span>{{ historyOpen ? "收起历史" : "操作历史" }}</span>
            </NmButton>
          </div>

          <!-- Rotation 2-step card -->
          <section v-if="rotationOpen" class="cd-card cd-rotation-box" data-test="rotation-panel">
            <h3 class="cd-card-title">登记改密 · 第 {{ rotationStep }} / 2 步</h3>
            <template v-if="rotationStep === 1">
              <p class="muted-text">先将新密码写入备用槽 <strong>{{ rotationTargetSlot }}</strong>，保留原密码防锁死。</p>
              <div class="cd-form">
                <label class="cd-field"><span>新密码</span><input v-model="rotationNewPassword" type="password" autocomplete="new-password" placeholder="输入设备新密码" /></label>
                <label class="cd-field"><span>新密码到期日（可选，未知请留空）</span><input v-model="rotationExpiresAt" type="date" class="num" /></label>
                <label class="cd-field"><span>变更说明（可选）</span><input v-model="rotationNote" maxlength="120" placeholder="例如：季度定期改密" /></label>
                <div class="cd-row-btns">
                  <NmButton size="sm" @click="rotationOpen = false">取消</NmButton>
                  <NmButton size="sm" variant="primary" :loading="rotationBusy" :disabled="!rotationNewPassword" @click="submitRotationStep1">写入备用槽 {{ rotationTargetSlot }}</NmButton>
                </div>
              </div>
            </template>
            <template v-else>
              <p class="muted-text">新密码已写入备用槽 <strong>{{ rotationTargetSlot }}</strong>。请使用新密码实际登录设备验证无误后，再点击确认切换有效槽。</p>
              <div class="cd-row-btns">
                <NmButton size="sm" @click="rotationOpen = false">稍后再切</NmButton>
                <NmButton size="sm" variant="primary" :loading="rotationBusy" @click="submitRotationStep2">确认切换有效槽为 {{ rotationTargetSlot }}</NmButton>
              </div>
            </template>
          </section>

          <!-- History list -->
          <section v-if="historyOpen" class="cd-card">
            <h3 class="cd-card-title">凭据变更与使用历史</h3>
            <p v-if="historyLoading" class="muted-text">加载中…</p>
            <p v-else-if="!historyEntries.length" class="muted-text">暂无历史记录</p>
            <ul v-else class="cd-hist-list">
              <li v-for="(h, idx) in historyEntries" :key="h.id || idx">
                <span class="num muted-text">{{ formatShortTime(h.at) }}</span>
                <span>{{ h.action }}<template v-if="h.slot">（槽位 {{ h.slot }}）</template></span>
              </li>
            </ul>
          </section>
        </template>

        <!-- Empty credential set for this asset -->
        <div v-else class="cd-card cd-empty-cred">
          <p>该设备尚未录入双密码凭据。</p>
          <div class="cd-row-btns">
            <NmButton size="sm" variant="primary" @click="openSlotEditor('A')">录入密码槽 A</NmButton>
            <NmButton size="sm" @click="openSlotEditor('B')">录入备用槽 B</NmButton>
          </div>
        </div>

        <!-- Inline Slot Editor -->
        <section v-if="editingSlot" class="cd-card cd-editor" data-test="slot-editor">
          <h3 class="cd-card-title">录入 / 更新槽位 {{ editingSlot }}</h3>
          <form class="cd-form" @submit.prevent="saveSlot">
            <label class="cd-field"><span>用户名</span><input v-model.trim="editUsername" placeholder="例如：admin / root" /></label>
            <label class="cd-field"><span>密码</span><input v-model="editPassword" type="password" autocomplete="new-password" required placeholder="输入该槽位密码" /></label>
            <label class="cd-field"><span>有效期截止日（可选，未知请留空）</span><input v-model="editExpiresAt" type="date" class="num" /></label>
            <label class="cd-field"><span>改密周期说明（可选）</span><input v-model="editExpiryPolicy" placeholder="例如：90天定期轮换" /></label>
            <div class="cd-row-btns">
              <NmButton size="sm" @click="editingSlot = null; editPassword = ''">取消</NmButton>
              <NmButton size="sm" variant="primary" type="submit" :loading="editBusy" :disabled="!editPassword">保存槽位 {{ editingSlot }}</NmButton>
            </div>
          </form>
        </section>
      </template>
    </div>

    <!-- Restore subpanel (accessible in uninitialized, locked, or unlocked states) -->
    <section v-if="activeSubpanel === 'restore' && vault.state.value !== 'unavailable'" class="cd-restore-wrap">
      <div class="cd-card">
        <div class="cd-slot-head">
          <h3 class="cd-card-title">恢复 .nmvault 加密备份</h3>
          <button type="button" class="cd-link-btn" @click="activeSubpanel = 'none'">收起</button>
        </div>
        <div class="cd-form">
          <label class="cd-field">
            <span>选择 .nmvault 文件</span>
            <input type="file" accept=".nmvault" @change="onRestoreFileChange" />
          </label>
          <label class="cd-field">
            <span>独立备份口令</span>
            <input v-model="restorePwd" type="password" placeholder="导出该备份时设置的独立口令" />
          </label>
          <NmButton size="sm" :loading="restoreBusy" :disabled="!restoreFile || !restorePwd" @click="inspectRestore">校验备份内容</NmButton>
          <div v-if="restoreInspect" class="cd-inspect-ok">
            <p>校验通过：包含 <strong class="num">{{ restoreInspect.set_count ?? 0 }}</strong> 组凭据。</p>
            <NmButton size="sm" variant="primary" :loading="restoreBusy" @click="commitRestore">确认合并恢复</NmButton>
          </div>
        </div>
      </div>
    </section>

    <!-- Q2: Master password confirmation dialog when enabling Windows DPAPI -->
    <NmDialog
      v-model:open="dpapiConfirmOpen"
      title="确认开启 Windows DPAPI 快捷解锁"
      description="开启后当前 Windows 账户可在本机快捷解锁保险箱，请输入当前主密码以确认授权。"
      confirm-text="确认开启"
      :busy="dpapiBusy"
      :confirm-disabled="!dpapiMasterPwd"
      @confirm="confirmEnableDpapi"
    >
      <form class="cd-form" data-test="dpapi-confirm-form" @submit.prevent="confirmEnableDpapi">
        <label class="cd-field">
          <span>当前保险箱主密码</span>
          <input
            v-model="dpapiMasterPwd"
            type="password"
            autocomplete="current-password"
            required
            placeholder="请输入当前主密码"
            data-test="dpapi-master-input"
          />
        </label>
        <p v-if="dpapiError" class="cd-err" role="alert" data-test="dpapi-confirm-error">{{ dpapiError }}</p>
      </form>
    </NmDialog>
  </aside>
</template>

<style scoped>
.cred-drawer {
  width: 360px;
  flex-shrink: 0;
  background: var(--surface);
  border-left: 1px solid var(--line-strong);
  display: flex;
  flex-direction: column;
  height: 100%;
  overflow: hidden;
  z-index: 30;
}
@media (max-width: 1024px) {
  .cred-drawer {
    position: fixed;
    top: 56px;
    right: 8px;
    bottom: 8px;
    height: auto;
    width: min(360px, calc(100vw - 16px));
    border: 1px solid var(--line-strong);
    border-radius: var(--r-sheet);
    box-shadow: -10px 0 32px rgba(0, 0, 0, 0.18);
    z-index: 48;
  }
}
.cd-header {
  padding: 12px 14px;
  border-bottom: 1px solid var(--line);
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 8px;
  flex-shrink: 0;
}
.cd-title-wrap { display: flex; align-items: center; gap: 8px; min-width: 0; }
.cd-ico { color: var(--accent); flex-shrink: 0; }
.cd-title-col { min-width: 0; }
.cd-title { margin: 0; font-size: 14.5px; font-weight: 700; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
.cd-sub { font-size: 12px; color: var(--ink-secondary); display: block; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
.cd-close {
  width: 26px; height: 26px; border-radius: 50%; border: none; background: var(--surface-2);
  color: var(--ink-secondary); cursor: pointer; display: inline-flex; align-items: center; justify-content: center; flex-shrink: 0;
}
.cd-close:hover { color: var(--ink); background: var(--line); }

.cd-clip-banner {
  padding: 8px 14px;
  background: var(--accent-soft);
  border-bottom: 1px solid var(--line);
  font-size: 12.5px;
  flex-shrink: 0;
}
.cd-clip-row { display: flex; align-items: center; justify-content: space-between; gap: 8px; }
.cd-clip-warn { margin: 5px 0 0; font-size: 12px; color: var(--warn); display: flex; align-items: flex-start; gap: 5px; }

.cd-body {
  flex: 1;
  overflow-y: auto;
  padding: 12px 14px 20px;
  display: flex;
  flex-direction: column;
  gap: 12px;
}
.cd-restore-wrap { padding: 0 14px 14px; flex-shrink: 0; max-height: 45vh; overflow-y: auto; }

.cd-notice {
  display: flex; align-items: flex-start; gap: 8px; padding: 10px 12px; border-radius: 10px;
  background: var(--surface-2); border: 1px solid var(--line); font-size: 12.5px;
}
.cd-notice.warn { background: var(--warn-bg); color: var(--warn); }
.cd-notice p, .cd-alert-danger p { margin: 4px 0 0; line-height: 1.45; }
.cd-alert-danger {
  display: flex; align-items: flex-start; gap: 8px; padding: 10px 12px; border-radius: 10px;
  background: var(--danger-bg); border: 1px solid var(--danger-border); color: var(--danger); font-size: 12.5px;
}

.cd-lock-card { text-align: center; padding: 10px 6px 4px; }
.cd-lock-card h3 { margin: 6px 0 4px; font-size: 15px; }
.cd-lock-ico { color: var(--accent); }

.cd-form { display: flex; flex-direction: column; gap: 10px; }
.cd-field { display: flex; flex-direction: column; gap: 4px; font-size: 12.5px; color: var(--ink-secondary); }
.cd-field input {
  height: 32px; padding: 0 10px; border-radius: var(--r-control); border: 1px solid var(--line-strong);
  background: var(--surface); color: var(--ink); font: 13px var(--font-ui); width: 100%;
}
.cd-field input:focus { outline: none; border-color: var(--accent); box-shadow: 0 0 0 3px var(--accent-soft); }
.cd-check { display: flex; align-items: flex-start; gap: 7px; font-size: 12px; color: var(--ink); cursor: pointer; }
.cd-err { margin: 0; color: var(--danger); font-size: 12.5px; font-weight: 500; }
.ok-text { color: var(--ok); }
.cd-divider { height: 1px; background: var(--line); margin: 4px 0; }

.cd-status-bar { display: flex; align-items: center; justify-content: space-between; gap: 6px; flex-wrap: wrap; }
.cd-unlocked-pill { display: inline-flex; align-items: center; gap: 5px; font-size: 12px; font-weight: 600; color: var(--ok); }
.cd-status-actions { display: flex; align-items: center; gap: 6px; }
.cd-mini-btn {
  border: 1px solid var(--line-strong); background: var(--surface); color: var(--ink); border-radius: 6px;
  padding: 3px 8px; font-size: 12px; font-family: inherit; cursor: pointer; display: inline-flex; align-items: center; gap: 4px;
}
.cd-mini-btn:hover { background: var(--surface-2); }
.cd-mini-btn.danger { color: var(--danger); border-color: var(--danger-border); }

.cd-card { background: var(--surface-2); border: 1px solid var(--line); border-radius: 10px; padding: 11px 12px; display: flex; flex-direction: column; gap: 8px; }
.cd-card-title { margin: 0; font-size: 13px; font-weight: 600; }
.cd-backup-guide { background: var(--warn-bg); border-color: rgba(178, 80, 0, 0.25); }
.cd-guide-head { display: flex; align-items: center; gap: 6px; color: var(--warn); font-size: 13px; }
.cd-switch-row { display: flex; align-items: center; justify-content: space-between; gap: 10px; }
.cd-switch-label { font-size: 13px; font-weight: 500; }
.cd-row-btns { display: flex; align-items: center; gap: 8px; flex-wrap: wrap; }
.cd-link-btn { border: none; background: none; padding: 0; color: var(--accent); font-size: 12.5px; cursor: pointer; font-family: inherit; text-align: left; }
.cd-link-btn:hover { text-decoration: underline; }

.cd-reveal-prompt { border-color: var(--accent); background: var(--surface); }
.cd-revealed-box { background: var(--warn-bg); border-color: rgba(178, 80, 0, 0.3); }
.cd-revealed-head { display: flex; align-items: center; justify-content: space-between; gap: 6px; font-size: 12px; color: var(--warn); }
.cd-plaintext {
  display: block; padding: 8px 10px; border-radius: 6px; background: var(--surface); border: 1px solid var(--line-strong);
  font-size: 13.5px; word-break: break-all; user-select: text; color: var(--ink);
}

.cd-meta-summary { display: flex; flex-direction: column; gap: 6px; padding: 10px 12px; border-radius: 10px; background: var(--surface-2); border: 1px solid var(--line); font-size: 12.5px; }
.cd-meta-row { display: flex; align-items: center; justify-content: space-between; gap: 8px; }
.slot-active-badge { padding: 1px 8px; border-radius: 99px; font-size: 12px; font-weight: 600; }
.slot-active-badge.active-A, .slot-active-badge.active-B { background: rgba(36, 138, 61, 0.12); color: var(--ok); }
.slot-active-badge.active-unknown { background: var(--warn-bg); color: var(--warn); }

.cd-slots { display: flex; flex-direction: column; gap: 10px; }
.cd-slot-card {
  border: 1px solid var(--line-strong); border-radius: 10px; padding: 10px 12px; background: var(--surface);
  display: flex; flex-direction: column; gap: 8px;
}
.cd-slot-card.is-active { border-color: var(--accent); box-shadow: 0 0 0 2px var(--accent-soft); }
.cd-slot-head { display: flex; align-items: center; justify-content: space-between; gap: 8px; }
.cd-slot-title { display: inline-flex; align-items: center; gap: 6px; font-size: 13.5px; }
.cd-chip-ok { font-size: 11.5px; padding: 1px 6px; border-radius: 99px; background: rgba(36, 138, 61, 0.12); color: var(--ok); font-weight: 600; }
.cd-chip-muted { font-size: 11.5px; padding: 1px 6px; border-radius: 99px; background: var(--surface-2); color: var(--ink-secondary); }
.cd-chip-empty { font-size: 11.5px; padding: 1px 6px; border-radius: 99px; background: var(--surface-2); color: var(--ink-tertiary); }
.cd-slot-meta { display: flex; flex-direction: column; gap: 2px; font-size: 12px; color: var(--ink-secondary); }
.exp-danger { color: var(--danger); font-weight: 600; }
.exp-warn { color: var(--warn); font-weight: 600; }
.exp-ok { color: var(--ok); }
.cd-slot-actions { display: flex; align-items: center; gap: 6px; flex-wrap: wrap; }
.cd-confirm-row { padding-top: 2px; border-top: 1px dashed var(--line); }
.cd-confirm-link {
  border: none; background: none; padding: 2px 0; color: var(--accent); font-size: 12px; cursor: pointer;
  display: inline-flex; align-items: center; gap: 4px; font-family: inherit;
}
.cd-confirm-link:hover { text-decoration: underline; }

.cd-footer-actions { display: flex; align-items: center; justify-content: space-between; gap: 8px; flex-wrap: wrap; }
.cd-hist-list { list-style: none; margin: 0; padding: 0; display: flex; flex-direction: column; gap: 6px; font-size: 12px; }
.cd-hist-list li { display: flex; justify-content: space-between; gap: 8px; }
.cd-empty-cred p { margin: 0; font-size: 13px; color: var(--ink-secondary); }
.cd-inspect-ok p { margin: 0 0 8px; font-size: 12.5px; color: var(--ok); }
</style>
