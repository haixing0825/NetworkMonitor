<script setup lang="ts">
import { computed, inject, nextTick, onMounted, ref, watch } from "vue";
import { routeLocationKey, routerKey } from "vue-router";
import { ArrowUpRight, Download, FolderKanban, KeyRound, Lock, Plus, Search, ShieldAlert, Star, Unlock, Upload } from "lucide-vue-next";
import { api, encodeKey, isReadonlyMode } from "../api/client";
import { localV44Api } from "../api/localV44";
import { snmpInspectionsApi } from "../api/snmpInspections";
import { useCapabilities } from "../composables/capabilities";
import { useInspection } from "../composables/inspection";
import { upsertCachedLedgerAsset, useLedgerAssets } from "../composables/ledger";
import { showToast, toastError } from "../composables/toast";
import { useVault } from "../composables/vault";
import { useMonitorStore } from "../stores/monitor";
import type { SnmpReadonlyStatus, TargetRow } from "../types/monitor";
import type { LedgerAsset } from "../types/v44";
import {
  buildAssetSearchIndex,
  DEVICE_TYPE_LABELS,
  filterIndexedAssets,
  loginActionLabel,
  mergeTargetsAndLedger,
  type UnifiedAssetRow,
} from "../utils/assetIndex";
import { unknownHint, unknownText } from "../utils/kinds";
import { launchExternalClient } from "../utils/launcher";
import { maintenanceText, muteResult } from "../utils/maintenance";
import { CHECK_TYPE_LABELS, faultReason, formatCheckTime, formatLatency, groupLabel, targetDisplayName, uiStatus } from "../utils/status";
import BatchImportSheet from "../components/targets/BatchImportSheet.vue";
import ClaimSheet from "../components/targets/ClaimSheet.vue";
import DeviceTypeIcon from "../components/targets/DeviceTypeIcon.vue";
import ExcelImportWizard from "../components/targets/ExcelImportWizard.vue";
import LedgerAssetModal from "../components/targets/LedgerAssetModal.vue";
import ReplaceHardwareDialog from "../components/targets/ReplaceHardwareDialog.vue";
import SharedRowActionMenu, { type SharedRowAction } from "../components/targets/SharedRowActionMenu.vue";
import TargetDetailSheet from "../components/targets/TargetDetailSheet.vue";
import TargetEditSheet from "../components/targets/TargetEditSheet.vue";
import CredentialPanel from "../components/vault/CredentialPanel.vue";
import RoundGroupModal from "../components/session/RoundGroupModal.vue";
import ReadonlyConfirmDialog from "../components/inspections/ReadonlyConfirmDialog.vue";
import MaintenanceWindowSheet from "../components/maintenance/MaintenanceWindowSheet.vue";
import NmButton from "../components/ui/NmButton.vue";
import NmDialog from "../components/ui/NmDialog.vue";
import NmSegmented from "../components/ui/NmSegmented.vue";
import NmStatusBadge from "../components/ui/NmStatusBadge.vue";

const store = useMonitorStore();
const readonly = isReadonlyMode();
const vault = useVault();
const caps = useCapabilities();
const ledger = useLedgerAssets();
const route = inject(routeLocationKey, null);
const router = inject(routerKey, null);
const inspection = useInspection();

const COMPACT_KEY = "nm.targets.compact";
const FREQUENT_KEY = "nm.assets.frequent";
const VIEW_MODE_KEY = "nm.assets.view_mode";

const filter = ref(String(route?.query.filter ?? "all"));
const search = ref(String(route?.query.search ?? ""));
const group = ref("all");
const deviceTypeFilter = ref("all");
const compact = ref(localStorage.getItem(COMPACT_KEY) === "1");
const viewMode = ref<"login" | "metrics">(
  readonly ? "metrics" : (localStorage.getItem(VIEW_MODE_KEY) === "metrics" ? "metrics" : "login"),
);
const page = ref(1);
const pageSize = ref(20);

watch(compact, (v) => localStorage.setItem(COMPACT_KEY, v ? "1" : "0"));
watch(viewMode, (v) => { if (!readonly) localStorage.setItem(VIEW_MODE_KEY, v); });
watch(() => route?.query.filter, (v) => { if (v) filter.value = String(v); });
watch(() => route?.query.search, (v) => { if (v) search.value = String(v); });

// --- Ledger assets (shared paginated store) + local frequent fallback -------
const ledgerAssets = ledger.assets;
const localFrequentIds = ref<Set<string>>(loadLocalFrequent());

function loadLocalFrequent(): Set<string> {
  try {
    const raw = localStorage.getItem(FREQUENT_KEY);
    if (!raw) return new Set();
    const parsed = JSON.parse(raw);
    return Array.isArray(parsed) ? new Set(parsed.map(String)) : new Set();
  } catch {
    return new Set();
  }
}

function saveLocalFrequent(next: Set<string>): void {
  localFrequentIds.value = new Set(next);
  try {
    localStorage.setItem(FREQUENT_KEY, JSON.stringify([...next]));
  } catch {
    // ignore storage quota errors
  }
}

async function loadLedgerAssets(force = true): Promise<void> {
  if (readonly) return;
  await ledger.loadAll({ force });
  if (vault.state.value === "unlocked") {
    void ledger.syncVaultSummaries(pagedRows.value.map((r) => r.assetId));
  }
}

async function onImported(): Promise<void> {
  ledger.invalidateVaultSummaries();
  await ledger.loadAll({ force: true });
  if (vault.state.value === "unlocked") {
    await ledger.syncVaultSummaries(pagedRows.value.map((r) => r.assetId), { force: true });
  }
}

async function onCredentialsUpdated(): Promise<void> {
  await ledger.loadAll({ force: true });
  if (vault.state.value === "unlocked") {
    void ledger.syncVaultSummaries(pagedRows.value.map((r) => r.assetId));
  }
}

// --- Pre-built flat search index (O(N), <50ms for 1000+ devices) ------------
const unifiedRows = computed<UnifiedAssetRow[]>(() =>
  mergeTargetsAndLedger(store.targets, readonly ? [] : ledgerAssets.value, readonly ? new Set() : localFrequentIds.value),
);

const indexedRows = computed(() => buildAssetSearchIndex(unifiedRows.value));

const unclaimed = computed(() => (readonly ? [] : store.targets.filter((t) => t.unclaimed?.length)));
const segments = computed(() => {
  const idx = indexedRows.value;
  let bad = 0;
  let net = 0;
  let srv = 0;
  let web = 0;
  for (let i = 0; i < idx.length; i++) {
    if (idx[i].isBad) bad++;
    if (idx[i].category === "network") net++;
    else if (idx[i].category === "server") srv++;
    else web++;
  }
  return [
    { value: "all", label: "全部", count: idx.length },
    { value: "bad", label: "仅看异常", count: bad },
    { value: "network", label: "网络与安全", count: net },
    { value: "server", label: "服务器", count: srv },
    { value: "web", label: "网页与业务", count: web },
    ...(unclaimed.value.length || filter.value === "unclaimed" ? [{ value: "unclaimed", label: "待认领", count: unclaimed.value.length }] : []),
  ];
});

const groups = computed(() => [...new Set(unifiedRows.value.map((r) => String(r.target.group || "")).filter(Boolean))].sort());

const filteredRows = computed(() =>
  filterIndexedAssets(indexedRows.value, {
    segment: filter.value,
    group: group.value,
    deviceType: deviceTypeFilter.value,
    keyword: search.value,
  }),
);

watch([filter, group, deviceTypeFilter, search, pageSize], () => {
  page.value = 1;
});

const totalPages = computed(() => Math.max(1, Math.ceil(filteredRows.value.length / pageSize.value)));
const safePage = computed(() => Math.min(page.value, totalPages.value));
const pagedRows = computed(() => {
  const start = (safePage.value - 1) * pageSize.value;
  return filteredRows.value.slice(start, start + pageSize.value);
});

const visiblePageNumbers = computed<(number | "...")[]>(() => {
  const total = totalPages.value;
  const cur = safePage.value;
  if (total <= 7) return Array.from({ length: total }, (_, i) => i + 1);
  const out: (number | "...")[] = [1];
  if (cur > 3) out.push("...");
  for (let p = Math.max(2, cur - 1); p <= Math.min(total - 1, cur + 1); p++) out.push(p);
  if (cur < total - 2) out.push("...");
  out.push(total);
  return out;
});

const frequentRows = computed(() => {
  if (readonly) return [];
  return unifiedRows.value.filter((r) => r.frequent).slice(0, 6);
});

function hasSyncConflict(val: UnifiedAssetRow["syncConflict"]): boolean {
  if (!val) return false;
  if (typeof val === "boolean") return val;
  if (typeof val === "object") {
    const keys = Object.keys(val);
    if (!keys.length) return false;
    if (keys.length === 1 && keys[0] === "fields" && Array.isArray(val.fields)) {
      return val.fields.length > 0;
    }
    return true;
  }
  return false;
}

const syncConflictAssets = computed(() =>
  readonly ? [] : unifiedRows.value.filter((r) => hasSyncConflict(r.syncConflict)),
);

async function ackSyncConflicts(): Promise<void> {
  if (readonly || !syncConflictAssets.value.length) return;
  try {
    await localV44Api.ackLedgerConflicts({ asset_ids: syncConflictAssets.value.map((a) => a.assetId) });
    await loadLedgerAssets(true);
    showToast("已清除台账人工核对提醒");
  } catch (err) {
    toastError(err, "清除冲突提醒失败");
  }
}

// --- Export dropdown --------------------------------------------------------
const exportMenuOpen = ref(false);
function exportLedger(format: "csv" | "xlsx"): void {
  exportMenuOpen.value = false;
  const url = localV44Api.exportLedgerUrl(format);
  if (!url) return;
  const a = document.createElement("a");
  a.href = url;
  a.download = "";
  a.click();
  showToast(`已触发脱敏资产清单导出（.${format}，不含密码）`);
}

// --- Vault badge & 360px squeeze CredentialPanel ----------------------------
const credOpen = ref(false);
const credAssetId = ref("");
const credAssetName = ref("");
const credInitialPanel = ref<"credentials" | "restore">("credentials");

function openCredentialsFor(row?: UnifiedAssetRow | null, panel: "credentials" | "restore" = "credentials"): void {
  if (readonly) return;
  credInitialPanel.value = panel;
  if (row) {
    credAssetId.value = row.assetId;
    credAssetName.value = targetDisplayName(row.target);
  } else if (!credAssetId.value && unifiedRows.value.length) {
    credAssetId.value = unifiedRows.value[0].assetId;
    credAssetName.value = targetDisplayName(unifiedRows.value[0].target);
  }
  credOpen.value = true;
}

const vaultBadgeInfo = computed(() => {
  switch (vault.state.value) {
    case "unlocked":
      return { text: "保险箱已解锁", tone: "ok" };
    case "locked":
      return { text: "保险箱已锁定", tone: "warn" };
    case "uninitialized":
      return { text: "初始化保险箱", tone: "muted" };
    case "unavailable":
      return { text: "保险箱未启动", tone: "danger" };
    default:
      return { text: "双密码保险箱", tone: "muted" };
  }
});

// --- Single-instance shared row action menu ---------------------------------
const menuOpen = ref(false);
const menuRow = ref<TargetRow | null>(null);
const menuAsset = ref<UnifiedAssetRow | null>(null);
const menuX = ref(0);
const menuY = ref(0);

function openRowMenu(asset: UnifiedAssetRow, event: MouseEvent): void {
  if (readonly) return;
  event.stopPropagation();
  const rect = (event.currentTarget as HTMLElement | null)?.getBoundingClientRect();
  menuRow.value = asset.target;
  menuAsset.value = asset;
  menuX.value = rect ? rect.right : event.clientX;
  menuY.value = rect ? rect.bottom + 4 : event.clientY;
  menuOpen.value = true;
}

function onContextMenu(asset: UnifiedAssetRow, event: MouseEvent): void {
  if (readonly) return;
  event.preventDefault();
  menuRow.value = asset.target;
  menuAsset.value = asset;
  menuX.value = event.clientX + 180;
  menuY.value = event.clientY;
  menuOpen.value = true;
}

// --- Sheets & Dialogs -------------------------------------------------------
const detailOpen = ref(false);
const detailTarget = ref<TargetRow | null>(null);
const detailSheet = ref<InstanceType<typeof TargetDetailSheet> | null>(null);
const editOpen = ref(false);
const editTarget = ref<TargetRow | null>(null);
const endpointModalOpen = ref(false);
const endpointModalAsset = ref<LedgerAsset | null>(null);
const endpointModalFallbackName = ref("");
const endpointModalFallbackAddr = ref("");
const excelImportOpen = ref(false);
const roundGroupOpen = ref(false);
const textImportOpen = ref(false);
const deleteTarget = ref<TargetRow | null>(null);
const deleteOpen = ref(false);
const windowTarget = ref("");
const windowOpen = ref(false);
const busy = ref(false);
const replaceTarget = ref<TargetRow | null>(null);
const replaceOpen = ref(false);
const claimKeys = ref<string[] | null>(null);
const claimOpen = ref(false);
const claimRows = computed(() => unclaimed.value.filter((t) => !claimKeys.value || claimKeys.value.includes(t.key)));
const roMap = ref<Record<string, SnmpReadonlyStatus>>({});
const roDialogOpen = ref(false);
const roDialogTargets = ref<SnmpReadonlyStatus[]>([]);

async function loadReadonlyStatuses(): Promise<void> {
  if (readonly) return;
  const hasSnmp = store.targets.some((t) => t.check_type === "snmp");
  if (!hasSnmp) {
    roMap.value = {};
    return;
  }
  try {
    const res = await snmpInspectionsApi.getReadonlyStatus();
    const next: Record<string, SnmpReadonlyStatus> = {};
    for (const item of res.items ?? []) {
      next[item.target_key] = item;
      next[item.target_ref] = item;
    }
    roMap.value = next;
  } catch {
    // non-fatal
  }
}

watch(
  () => store.targets.filter((t) => t.check_type === "snmp").map((t) => t.key).join(","),
  () => { void loadReadonlyStatuses(); },
  { immediate: true },
);

function roStatusFor(row: TargetRow): SnmpReadonlyStatus | null {
  if (readonly || row.check_type !== "snmp") return null;
  return roMap.value[row.check_id ?? ""] ?? roMap.value[row.key] ?? null;
}

function openRoConfirm(row: TargetRow): void {
  const found = roStatusFor(row);
  if (!found) return;
  roDialogTargets.value = [found];
  roDialogOpen.value = true;
}

function onRoUpdated(items: SnmpReadonlyStatus[]): void {
  const next: Record<string, SnmpReadonlyStatus> = {};
  for (const item of items) {
    next[item.target_key] = item;
    next[item.target_ref] = item;
  }
  roMap.value = next;
}

function openReplace(row: TargetRow): void {
  replaceTarget.value = row;
  replaceOpen.value = true;
}
function openClaim(row: TargetRow | null): void {
  claimKeys.value = row ? [row.key] : null;
  detailOpen.value = false;
  claimOpen.value = true;
}
function openDetail(row: TargetRow): void {
  detailTarget.value = row;
  detailOpen.value = true;
}
function openEdit(row: TargetRow | null): void {
  editTarget.value = row;
  detailOpen.value = false;
  editOpen.value = true;
}

async function openEndpointEditor(asset: UnifiedAssetRow | null, fallbackRow?: TargetRow | null): Promise<void> {
  if (readonly) return;
  detailOpen.value = false;
  const targetRow = asset?.target ?? fallbackRow ?? null;
  const candidateId = asset?.assetId || targetRow?.asset_id || "";
  let matched = candidateId
    ? ledger.rawAssets.value.find((a) => a.asset_id === candidateId) ?? null
    : null;
  if (!matched && candidateId && !candidateId.includes("|")) {
    try {
      const fetched = await localV44Api.getLedgerAsset(candidateId);
      if (fetched?.asset_id) {
        upsertCachedLedgerAsset(fetched);
        matched = fetched;
      }
    } catch {
      // Fall back to creating/editing via fallback name & address.
    }
  }
  endpointModalAsset.value = matched;
  endpointModalFallbackName.value = targetRow ? targetDisplayName(targetRow) : "";
  endpointModalFallbackAddr.value = asset?.managementAddress || targetRow?.address || "";
  endpointModalOpen.value = true;
}

watch(() => route?.query.focus, (key) => {
  const row = key ? store.targets.find((t) => t.key === key) : null;
  if (row) openDetail(row);
}, { immediate: true });

watch(() => route?.query.credential, (assetId) => {
  if (readonly || !assetId) return;
  const id = String(assetId);
  const matched = unifiedRows.value.find((r) => r.assetId === id || r.rowKey === id);
  if (matched) {
    openCredentialsFor(matched);
  } else {
    credAssetId.value = id;
    credAssetName.value = "";
    credOpen.value = true;
  }
}, { immediate: true });

async function toggleFrequent(asset: UnifiedAssetRow): Promise<void> {
  if (readonly) return;
  const nextVal = !asset.frequent;
  const nextSet = new Set(localFrequentIds.value);
  if (nextVal) nextSet.add(asset.assetId);
  else nextSet.delete(asset.assetId);
  saveLocalFrequent(nextSet);

  const ledgerMatch = ledger.rawAssets.value.find((a) => a.asset_id === asset.assetId);
  if (ledgerMatch) {
    try {
      const updated = await localV44Api.patchLedgerAsset(asset.assetId, {
        revision: ledgerMatch.revision,
        frequent: nextVal,
      });
      upsertCachedLedgerAsset({ ...ledgerMatch, ...updated, frequent: Boolean(updated.frequent) });
    } catch {
      // Keep local pin active if ledger PATCH is unavailable.
    }
  }
}

async function quickLaunch(asset: UnifiedAssetRow, mode?: "auto" | "external"): Promise<void> {
  if (readonly) return;
  const st = uiStatus(asset.target);
  const offline = st === "down" || st === "unknown" || st === "suppressed";
  await launchExternalClient({
    asset_id: asset.assetId,
    endpoint_id: asset.endpointId || undefined,
    check_id: asset.target.check_id || undefined,
    target_key: asset.rowKey.startsWith("ledger|") ? undefined : asset.target.key,
    address: asset.managementAddress || asset.target.address,
    protocol: asset.protocol,
    deviceType: asset.deviceType,
    offline,
    deviceName: targetDisplayName(asset.target),
    ...(mode ? { mode } : {}),
  });
}

async function mute(row: TargetRow, body: Record<string, unknown>, done: string): Promise<void> {
  try {
    const res = await api.post<{ target: TargetRow }>(`/targets/${encodeKey(row.key)}/mute`, body);
    await store.fetchSnapshotOnce();
    showToast(muteResult(res.target, body.minutes === 0, done));
  } catch (error) {
    toastError(error, "设置静默失败");
  }
}

async function launchLegacy(row: TargetRow, kind: "ssh" | "rdp" | "browser"): Promise<void> {
  const s = uiStatus(row);
  await launchExternalClient({
    asset_id: row.asset_id || undefined,
    check_id: row.check_id || undefined,
    target_key: row.key,
    address: row.address,
    protocol: kind === "browser" ? "HTTPS" : kind.toUpperCase(),
    legacyKind: kind,
    offline: s === "down" || s === "unknown" || s === "suppressed",
    deviceName: targetDisplayName(row),
  });
}

async function onSharedAction(row: TargetRow, action: SharedRowAction): Promise<void> {
  const matchedAsset = menuAsset.value ?? unifiedRows.value.find((r) => r.rowKey === row.key) ?? null;
  switch (action) {
    case "launch":
      if (matchedAsset) await quickLaunch(matchedAsset);
      return;
    case "launch-external":
      if (matchedAsset) await quickLaunch(matchedAsset, "external");
      return;
    case "credentials":
      openCredentialsFor(matchedAsset);
      return;
    case "endpoints":
      await openEndpointEditor(matchedAsset, row);
      return;
    case "detail":
      return openDetail(row);
    case "edit":
      return openEdit(row);
    case "replace":
      return openReplace(row);
    case "duplicate":
      try {
        const res = await api.post<{ target: TargetRow }>(`/targets/${encodeKey(row.key)}/duplicate`);
        await store.fetchSnapshotOnce();
        showToast(`已复制为「${res.target.name}」`);
        openEdit(store.targets.find((t) => t.key === res.target.key) ?? res.target);
      } catch (error) {
        toastError(error, "复制设备失败");
      }
      return;
    case "mute30": return mute(row, { minutes: 30 }, "已静默 30 分钟");
    case "mute120": return mute(row, { minutes: 120 }, "已静默 2 小时");
    case "unmute": return mute(row, { minutes: 0 }, "已取消静默");
    case "maintenance":
      windowTarget.value = row.key;
      windowOpen.value = true;
      return;
    case "ping":
    case "traceroute":
      openDetail(row);
      await nextTick();
      await nextTick();
      void detailSheet.value?.startDiag(action);
      return;
    case "ssh":
    case "rdp":
    case "browser":
      return launchLegacy(row, action);
    case "delete":
      deleteTarget.value = row;
      deleteOpen.value = true;
  }
}

async function confirmDelete(): Promise<void> {
  const row = deleteTarget.value;
  if (!row) return;
  busy.value = true;
  try {
    await api.delete(`/targets/${encodeKey(row.key)}`);
    await store.fetchSnapshotOnce();
    await loadLedgerAssets();
    if (detailTarget.value?.key === row.key) detailOpen.value = false;
    showToast(`已删除「${targetDisplayName(row)}」`);
    deleteOpen.value = false;
  } catch (error) {
    toastError(error, "删除失败");
  } finally {
    busy.value = false;
  }
}

function goDiscovery(): void {
  void router?.push({ path: "/tools", query: { tool: "snmp-discovery" } });
}

function unknownLabel(row: TargetRow): string {
  return uiStatus(row) === "unknown" ? unknownText(row) : "";
}

function rowClass(asset: UnifiedAssetRow): Record<string, boolean> {
  const s = uiStatus(asset.target);
  return {
    "row-down": s === "down",
    "row-offline": s === "down" || s === "unknown" || s === "disabled",
    selected: (detailOpen.value && detailTarget.value?.key === asset.rowKey) || (credOpen.value && credAssetId.value === asset.assetId),
    muted: Boolean(asset.target.muted),
  };
}

function credentialBadge(asset: UnifiedAssetRow): { text: string; cls: string; title: string } {
  const c = asset.credentialSummary;
  if (!c || (!c.has_credential && !c.slot_a_has_value && !c.slot_b_has_value)) {
    return { text: "未配置", cls: "cred-empty", title: "点击打开右侧双密码保险箱录入凭据" };
  }
  if (c.expiry_status === "expired") return { text: "密码已过期", cls: "cred-danger", title: "存在已过期的凭据槽位，点击查看" };
  if (c.expiry_status === "expiring") return { text: "密码临期", cls: "cred-warn", title: "存在即将到期的凭据槽位，点击查看" };
  const both = Boolean(c.slot_a_has_value && c.slot_b_has_value);
  if (both) {
    const suffix = c.active_slot === "A" ? "（槽位 A 有效）" : c.active_slot === "B" ? "（槽位 B 有效）" : "";
    return { text: "已配置双槽", cls: "cred-ok", title: `已配置双槽凭据${suffix}` };
  }
  if (c.active_slot === "A") return { text: "槽位 A 有效", cls: "cred-ok", title: "当前有效密码：槽位 A" };
  if (c.active_slot === "B") return { text: "槽位 B 有效", cls: "cred-ok", title: "当前有效密码：槽位 B" };
  if (c.slot_a_has_value) return { text: "槽位 A 有效", cls: "cred-ok", title: "已录入槽位 A 凭据" };
  if (c.slot_b_has_value) return { text: "槽位 B 有效", cls: "cred-ok", title: "已录入槽位 B 凭据" };
  return { text: "已配置", cls: "cred-muted", title: "已配置凭据，槽位待确认" };
}

watch(
  [() => vault.state.value, () => pagedRows.value.map((r) => r.assetId).join(",")],
  ([st], [prevSt]) => {
    if (!readonly && st === "unlocked") {
      const justUnlocked = prevSt !== "unlocked";
      void ledger.syncVaultSummaries(pagedRows.value.map((r) => r.assetId), { force: justUnlocked });
    }
  },
);

onMounted(() => {
  if (!readonly) {
    void caps.load();
    void loadLedgerAssets(true);
    void vault.refreshStatus();
  }
});
</script>

<template>
  <div class="targets-shell" :class="{ 'drawer-open': !readonly && credOpen }" @click="exportMenuOpen = false">
    <main class="page-body">
      <div class="page-header">
        <div class="header-left">
          <h1 class="page-title">设备资产</h1>
          <p class="page-subtitle">
            {{
              readonly
                ? "只读查看纳管设备实时运行状态、响应延迟与异常摘要；异常设备自动置顶。"
                : "统一纳管设备台账、一键外部登录与双密码凭据；异常设备自动置顶。"
            }}
          </p>
        </div>

        <div v-if="!readonly" class="page-actions" data-test="targets-local-actions">
          <button
            type="button"
            class="vault-badge-btn"
            :class="`vb-${vaultBadgeInfo.tone}`"
            title="打开右侧 360px 双密码保险箱抽屉"
            data-test="vault-status-badge"
            @click="openCredentialsFor(null)"
          >
            <Unlock v-if="vault.state.value === 'unlocked'" :size="14" aria-hidden="true" />
            <ShieldAlert v-else-if="vault.state.value === 'unavailable'" :size="14" aria-hidden="true" />
            <Lock v-else :size="14" aria-hidden="true" />
            <span>{{ vaultBadgeInfo.text }}</span>
          </button>

          <NmButton data-test="round-groups-btn" @click="roundGroupOpen = true">
            <FolderKanban :size="14" aria-hidden="true" />
            <span>巡检组</span>
          </NmButton>

          <NmButton data-test="import-wizard-btn" @click="excelImportOpen = true">
            <Download :size="14" aria-hidden="true" />
            <span>导入</span>
          </NmButton>

          <div class="export-wrap" @click.stop>
            <NmButton data-test="export-assets-btn" @click="exportMenuOpen = !exportMenuOpen">
              <Upload :size="14" aria-hidden="true" />
              <span>导出</span>
            </NmButton>
            <div v-if="exportMenuOpen" class="export-pop" role="menu" data-test="export-assets-menu">
              <div class="export-note">脱敏资产台账导出（不含密码）</div>
              <button type="button" class="exp-item" role="menuitem" @click="exportLedger('xlsx')">导出 Excel (.xlsx)</button>
              <button type="button" class="exp-item" role="menuitem" @click="exportLedger('csv')">导出 CSV (.csv)</button>
            </div>
          </div>

          <NmButton variant="primary" data-test="add-device-btn" @click="openEdit(null)">
            <Plus :size="14" aria-hidden="true" />
            <span>添加设备</span>
          </NmButton>
        </div>
      </div>

      <!-- Ledger manual conflict review banner (local mode only) -->
      <div v-if="!readonly && syncConflictAssets.length" class="conflict-ack-banner" role="status" data-test="ledger-conflict-banner">
        <span>检测到 <strong class="num">{{ syncConflictAssets.length }}</strong> 台设备存在台账/监控同步差异待人工核对</span>
        <NmButton size="sm" data-test="ack-conflicts-btn" @click="ackSyncConflicts">已人工核对，清除提醒</NmButton>
      </div>

      <!-- Frequent devices quick-launch cards (local mode only) -->
      <section v-if="!readonly && frequentRows.length" class="frequent-section" data-test="frequent-devices">
        <div class="freq-head">
          <div class="freq-head-left">
            <h2>常用设备</h2>
            <span class="muted-text">点击卡片一键打开设备会话；在下方列表点亮星标即可收藏</span>
          </div>
          <NmButton size="sm" data-test="open-round-group-btn" @click="roundGroupOpen = true">
            <FolderKanban :size="13" aria-hidden="true" />
            <span>打开巡检组</span>
          </NmButton>
        </div>
        <div class="freq-grid">
          <button
            v-for="asset in frequentRows"
            :key="asset.rowKey"
            type="button"
            class="freq-card"
            :class="{ 'is-offline': uiStatus(asset.target) === 'down' || uiStatus(asset.target) === 'unknown' }"
            @click="quickLaunch(asset)"
          >
            <DeviceTypeIcon :kind="asset.deviceType" variant="card" />
            <div class="freq-info">
              <div class="freq-name-row">
                <i class="freq-dot" :class="`dot-${uiStatus(asset.target)}`" aria-hidden="true" />
                <strong class="cell-ellipsis" :title="targetDisplayName(asset.target)">{{ targetDisplayName(asset.target) }}</strong>
              </div>
              <span class="num muted-text cell-ellipsis">{{ asset.managementAddress }}</span>
            </div>
            <ArrowUpRight :size="16" class="freq-arrow" aria-hidden="true" />
          </button>
        </div>
      </section>

      <!-- Filter & toolbar -->
      <div v-if="unifiedRows.length" class="filter-bar targets-filter-bar">
        <NmSegmented v-model="filter" label="设备分类" :options="segments" />
        <div class="toolbar-right">
          <div class="search-box targets-search-box">
            <Search aria-hidden="true" />
            <input
              v-model="search"
              type="search"
              class="search-input targets-search-input"
              placeholder="搜索名称 / IP / 型号 / 位置"
              aria-label="搜索设备资产"
            />
          </div>
          <select v-model="deviceTypeFilter" class="apple-select" aria-label="设备类型">
            <option value="all">全部类型</option>
            <option v-for="(label, key) in DEVICE_TYPE_LABELS" :key="key" :value="key">{{ label }}</option>
          </select>
          <select v-model="group" class="apple-select" aria-label="分组">
            <option value="all">全部分组</option>
            <option v-for="g in groups" :key="g" :value="g">{{ g }}</option>
          </select>
          <NmButton v-if="filter === 'unclaimed' && unclaimed.length" variant="primary" @click="openClaim(null)">确认归属…</NmButton>
          <NmButton
            v-if="!readonly"
            :aria-pressed="viewMode === 'metrics'"
            title="一键切换登录管理列与监控指标列"
            data-test="toggle-view-mode-btn"
            @click="viewMode = viewMode === 'login' ? 'metrics' : 'login'"
          >
            {{ viewMode === "login" ? "监控指标列" : "登录管理列" }}
          </NmButton>
          <NmButton :aria-pressed="compact" title="切换标准 40px / 紧凑 31px 行高" @click="compact = !compact">
            {{ compact ? "标准行高" : "紧凑行高" }}
          </NmButton>
        </div>
      </div>

      <!-- Unified Device Asset Table -->
      <div class="table-card" :class="{ 'stale-dim': store.isStaleView }">
        <div v-if="!unifiedRows.length" class="empty-box">
          <h3>还没有设备资产</h3>
          <p>添加防火墙、交换机、服务器或业务网页后，网哨会持续监控并在异常时第一时间提醒，同时支持一键外部登录与双密码托管。</p>
          <div v-if="!readonly" class="empty-actions">
            <NmButton variant="primary" @click="openEdit(null)">+ 添加设备</NmButton>
            <NmButton @click="goDiscovery">网段 SNMP 自动发现</NmButton>
            <NmButton @click="excelImportOpen = true">批量导入</NmButton>
          </div>
          <p v-else class="muted-text">请在本机网哨工作台中添加设备资产（添加、SNMP 自动发现或批量导入）。</p>
        </div>

        <template v-else>
          <div class="table-card-head">
            <div class="tch-left">
              <span class="tch-title">全部设备</span>
              <span class="tch-count num">{{ filteredRows.length }}</span>
            </div>
            <div v-if="!readonly" class="tch-right">
              <button type="button" class="link-inline" :disabled="inspection.running.value" @click="inspection.start(false)">网页巡检</button>
              <button type="button" class="link-inline" @click="goDiscovery">SNMP 发现</button>
            </div>
          </div>

          <div class="table-scroll targets-table-scroll">
            <!-- Mode A: Design 01 Unified Login Columns (local mode default) -->
            <table v-if="!readonly && viewMode === 'login'" class="nm-table targets-table assets-login-table" :class="{ compact }" data-test="assets-login-table">
              <thead>
                <tr>
                  <th style="width: 36px"><span class="sr-only">常用</span></th>
                  <th class="col-name" style="width: 196px">设备名称</th>
                  <th style="width: 108px">状态</th>
                  <th class="col-entry" style="width: 214px">管理入口</th>
                  <th class="col-group" style="width: 140px">位置 / 分组</th>
                  <th style="width: 126px">双密码状态</th>
                  <th class="col-sticky-action" style="width: 148px">操作</th>
                </tr>
              </thead>
              <tbody>
                <tr
                  v-for="asset in pagedRows"
                  :key="asset.rowKey"
                  :class="rowClass(asset)"
                  tabindex="0"
                  @click="openDetail(asset.target)"
                  @keydown.enter="openDetail(asset.target)"
                  @contextmenu="onContextMenu(asset, $event)"
                >
                  <td class="col-star" @click.stop>
                    <button
                      type="button"
                      class="star-btn"
                      :class="{ pinned: asset.frequent }"
                      :aria-label="asset.frequent ? `取消收藏 ${targetDisplayName(asset.target)}` : `收藏 ${targetDisplayName(asset.target)} 到常用设备`"
                      :aria-pressed="asset.frequent"
                      @click="toggleFrequent(asset)"
                    >
                      <Star :size="15" :fill="asset.frequent ? 'currentColor' : 'none'" aria-hidden="true" />
                    </button>
                  </td>
                  <td>
                    <div class="name-cell">
                      <DeviceTypeIcon :kind="asset.deviceType" variant="icon" />
                      <div class="name-stack">
                        <div class="name-line">
                          <div class="cell-ellipsis name" :title="targetDisplayName(asset.target)">{{ targetDisplayName(asset.target) }}</div>
                          <span v-if="asset.target.unclaimed?.length" class="claim-tag" title="可能与已有设备重复，等待确认">待认领</span>
                        </div>
                        <div
                          v-if="uiStatus(asset.target) === 'warn' || uiStatus(asset.target) === 'down' || uiStatus(asset.target) === 'suppressed'"
                          class="cell-ellipsis row-sub-reason"
                          :class="`reason-${uiStatus(asset.target)}`"
                          :title="faultReason(asset.target)"
                        >
                          {{ faultReason(asset.target) }}
                        </div>
                      </div>
                    </div>
                  </td>
                  <td>
                    <span :title="unknownLabel(asset.target) ? unknownHint(asset.target) || undefined : undefined">
                      <NmStatusBadge :status="uiStatus(asset.target)" :label="unknownLabel(asset.target)" />
                    </span>
                    <span v-if="asset.target.muted" class="mute-mark" :title="maintenanceText(asset.target.maintenance) || undefined">维护中</span>
                  </td>
                  <td>
                    <div class="entry-cell">
                      <span class="cell-ellipsis num" :title="asset.managementAddress">{{ asset.managementAddress }}</span>
                      <span class="proto-chip">{{ asset.protocol }}</span>
                      <button
                        v-if="roStatusFor(asset.target)"
                        type="button"
                        class="ro-badge"
                        :class="`ro-${roStatusFor(asset.target)!.status}`"
                        :title="roStatusFor(asset.target)!.reason || '点击核对或撤销 SNMP 只读授权'"
                        data-test="snmp-ro-badge"
                        @click.stop="openRoConfirm(asset.target)"
                      >
                        {{ roStatusFor(asset.target)!.status === "confirmed" ? "只读已确认" : roStatusFor(asset.target)!.status === "invalidated" ? "需重确认" : "待确认只读" }}
                      </button>
                    </div>
                  </td>
                  <td class="col-group">
                    <span class="cell-ellipsis secondary" :title="groupLabel(asset.target)">{{ groupLabel(asset.target) || "-" }}</span>
                  </td>
                  <td @click.stop>
                    <button
                      type="button"
                      class="cred-pill"
                      :class="credentialBadge(asset).cls"
                      :title="credentialBadge(asset).title"
                      :data-test="`cred-pill-${asset.assetId}`"
                      @click="openCredentialsFor(asset)"
                    >
                      <KeyRound :size="12" aria-hidden="true" />
                      <span>{{ credentialBadge(asset).text }}</span>
                    </button>
                  </td>
                  <td class="col-actions-wide col-sticky-action" @click.stop>
                    <div class="row-action-group">
                      <NmButton
                        size="sm"
                        :variant="uiStatus(asset.target) === 'down' || uiStatus(asset.target) === 'unknown' ? 'secondary' : 'primary'"
                        :data-test="`quick-login-${asset.rowKey}`"
                        @click="quickLaunch(asset)"
                      >
                        {{ loginActionLabel(asset.protocol) }}
                      </NmButton>
                      <button
                        type="button"
                        class="row-more-btn"
                        :aria-label="`${targetDisplayName(asset.target)} 的更多操作`"
                        @click="openRowMenu(asset, $event)"
                      >
                        ⋯
                      </button>
                    </div>
                  </td>
                </tr>
                <tr v-if="!pagedRows.length" class="no-match"><td colspan="7">没有符合条件的设备</td></tr>
              </tbody>
            </table>

            <!-- Mode B: Monitoring Metrics Columns (also ALWAYS used in readonly mode!) -->
            <table v-else class="nm-table targets-table assets-metrics-table" :class="{ compact }" data-test="assets-metrics-table">
              <thead>
                <tr>
                  <th style="width: 118px">状态</th>
                  <th style="width: 176px">设备名称</th>
                  <th style="width: 184px">地址 / 端点</th>
                  <th class="col-proto" :style="{ width: readonly ? '100px' : '152px', minWidth: '100px' }">协议</th>
                  <th class="col-group" style="width: 150px">分组与位置</th>
                  <th style="width: 96px; text-align: right">响应延迟</th>
                  <th>关键指标 / 故障原因</th>
                  <th class="col-time" style="width: 96px">最近检测</th>
                  <th v-if="!readonly" class="col-actions col-sticky-action" style="width: 52px"><span class="sr-only">操作</span></th>
                </tr>
              </thead>
              <tbody>
                <tr
                  v-for="asset in pagedRows"
                  :key="asset.rowKey"
                  :class="rowClass(asset)"
                  tabindex="0"
                  @click="openDetail(asset.target)"
                  @keydown.enter="openDetail(asset.target)"
                  @contextmenu="onContextMenu(asset, $event)"
                >
                  <td>
                    <span :title="unknownLabel(asset.target) ? unknownHint(asset.target) || undefined : undefined">
                      <NmStatusBadge :status="uiStatus(asset.target)" :label="unknownLabel(asset.target)" />
                    </span>
                    <span v-if="asset.target.muted" class="mute-mark" :title="maintenanceText(asset.target.maintenance) || undefined">维护中</span>
                  </td>
                  <td>
                    <div class="name-cell">
                      <span class="cell-ellipsis name" :title="targetDisplayName(asset.target)">{{ targetDisplayName(asset.target) }}</span>
                      <span v-if="!readonly && asset.target.unclaimed?.length" class="claim-tag" title="可能与已有设备重复，等待确认">待认领</span>
                    </div>
                  </td>
                  <td><span class="cell-ellipsis num" :title="asset.target.address">{{ asset.target.address }}</span></td>
                  <td class="col-proto">
                    <div class="proto-cell">
                      <span class="proto-chip">{{ CHECK_TYPE_LABELS[asset.target.check_type] ?? asset.target.check_type }}</span>
                      <button
                        v-if="roStatusFor(asset.target)"
                        type="button"
                        class="ro-badge"
                        :class="`ro-${roStatusFor(asset.target)!.status}`"
                        :title="roStatusFor(asset.target)!.reason || '点击核对或撤销 SNMP 只读授权'"
                        data-test="snmp-ro-badge"
                        @click.stop="openRoConfirm(asset.target)"
                      >
                        {{ roStatusFor(asset.target)!.status === "confirmed" ? "只读已确认" : roStatusFor(asset.target)!.status === "invalidated" ? "需重确认" : "待确认只读" }}
                      </button>
                    </div>
                  </td>
                  <td class="col-group"><span class="cell-ellipsis secondary" :title="groupLabel(asset.target)">{{ groupLabel(asset.target) || "-" }}</span></td>
                  <td class="num" style="text-align: right">{{ formatLatency(asset.target.latency) }}</td>
                  <td><span class="cell-ellipsis" :class="`reason-${uiStatus(asset.target)}`" :title="faultReason(asset.target)">{{ faultReason(asset.target) || "-" }}</span></td>
                  <td class="col-time num secondary">{{ formatCheckTime(asset.target.check_time) }}</td>
                  <td v-if="!readonly" class="col-actions col-sticky-action" @click.stop>
                    <button
                      type="button"
                      class="row-more-btn"
                      :aria-label="`${asset.target.name} 的更多操作`"
                      @click="openRowMenu(asset, $event)"
                    >
                      ⋯
                    </button>
                  </td>
                </tr>
                <tr v-if="!pagedRows.length" class="no-match"><td :colspan="readonly ? 8 : 9">没有符合条件的设备</td></tr>
              </tbody>
            </table>
          </div>

          <!-- Pagination footer (default 20 per page) -->
          <div class="pager-bar" data-test="assets-pagination">
            <span class="muted-text num">共 {{ filteredRows.length }} 条</span>
            <div class="pager-controls">
              <button type="button" class="pg-btn" :disabled="safePage <= 1" aria-label="上一页" @click="page = safePage - 1">‹</button>
              <template v-for="(p, idx) in visiblePageNumbers" :key="`${p}-${idx}`">
                <span v-if="p === '...'" class="pg-ellipsis">…</span>
                <button
                  v-else
                  type="button"
                  class="pg-btn num"
                  :class="{ active: p === safePage }"
                  :aria-current="p === safePage ? 'page' : undefined"
                  @click="page = p"
                >
                  {{ p }}
                </button>
              </template>
              <button type="button" class="pg-btn" :disabled="safePage >= totalPages" aria-label="下一页" @click="page = safePage + 1">›</button>
              <select v-model.number="pageSize" class="apple-select pg-size" aria-label="每页条数">
                <option :value="20">每页 20 条</option>
                <option :value="50">每页 50 条</option>
                <option :value="100">每页 100 条</option>
              </select>
            </div>
          </div>
        </template>
      </div>
    </main>

    <!-- Independent 360px Right Squeeze Double-Password Drawer (local mode only) -->
    <CredentialPanel
      v-if="!readonly"
      v-model:open="credOpen"
      :asset-id="credAssetId"
      :asset-name="credAssetName"
      :initial-panel="credInitialPanel"
      @updated="onCredentialsUpdated"
    />

    <!-- Single-instance shared action menu (local mode only) -->
    <SharedRowActionMenu
      v-if="!readonly"
      v-model:open="menuOpen"
      :row="menuRow"
      :x="menuX"
      :y="menuY"
      @action="onSharedAction"
    />

    <TargetDetailSheet
      ref="detailSheet"
      v-model:open="detailOpen"
      :target="detailTarget"
      @edit="openEdit"
      @endpoints="(row) => openEndpointEditor(unifiedRows.find((u) => u.rowKey === row.key) ?? null, row)"
      @replace="openReplace"
      @claim="openClaim"
      @credentials="(row) => openCredentialsFor(unifiedRows.find((u) => u.rowKey === row.key) ?? null)"
    />

    <template v-if="!readonly">
      <TargetEditSheet v-model:open="editOpen" :target="editTarget" @saved="() => loadLedgerAssets(true)" />
      <LedgerAssetModal
        v-model:open="endpointModalOpen"
        :asset="endpointModalAsset"
        :fallback-name="endpointModalFallbackName"
        :fallback-address="endpointModalFallbackAddr"
        @saved="() => loadLedgerAssets(true)"
      />
      <ExcelImportWizard
        v-model:open="excelImportOpen"
        @imported="onImported"
        @open-vault="openCredentialsFor(null, 'credentials')"
        @open-vault-restore="openCredentialsFor(null, 'restore')"
        @switch-text-import="textImportOpen = true"
      />
      <BatchImportSheet v-model:open="textImportOpen" />
      <RoundGroupModal v-model:open="roundGroupOpen" />
      <ClaimSheet v-model:open="claimOpen" :rows="claimRows" />
      <ReplaceHardwareDialog v-model:open="replaceOpen" :target="replaceTarget" />
      <NmDialog
        v-model:open="deleteOpen"
        title="删除设备"
        :description="`确定删除「${targetDisplayName(deleteTarget)}」？其历史记录会保留在数据库中。`"
        confirm-text="删除"
        danger
        :busy="busy"
        @confirm="confirmDelete"
      />
      <MaintenanceWindowSheet v-model:open="windowOpen" :target-key="windowTarget" />
      <ReadonlyConfirmDialog v-model:open="roDialogOpen" :targets="roDialogTargets" @updated="onRoUpdated" />
    </template>
  </div>
</template>

<style scoped>
.targets-shell {
  flex: 1;
  min-height: 0;
  min-width: 0;
  display: flex;
  overflow: hidden;
}
.header-left { min-width: 0; }
.vault-badge-btn {
  display: inline-flex; align-items: center; gap: 5px; height: 32px; padding: 0 10px;
  border-radius: var(--r-control); border: 1px solid var(--line-strong); background: var(--surface);
  color: var(--ink); font: 500 12.5px var(--font-ui); cursor: pointer; white-space: nowrap;
}
.vault-badge-btn:hover { background: var(--surface-subtle); }
.vault-badge-btn.vb-ok { color: var(--ok); border-color: rgba(36, 138, 61, 0.28); background: rgba(36, 138, 61, 0.06); }
.vault-badge-btn.vb-warn { color: var(--warn); border-color: rgba(178, 80, 0, 0.28); background: var(--warn-bg); }
.vault-badge-btn.vb-danger { color: var(--danger); border-color: var(--danger-border); background: var(--danger-bg); }

.export-wrap { position: relative; }
.export-pop {
  position: absolute; right: 0; top: calc(100% + 6px); z-index: 45; min-width: 204px;
  padding: 6px; border-radius: 10px; background: var(--surface); border: 1px solid var(--line-strong);
  box-shadow: 0 12px 30px rgba(0, 0, 0, 0.14); display: flex; flex-direction: column; gap: 2px;
}
.export-note { padding: 5px 8px 6px; font-size: 11.5px; color: var(--ink-secondary); border-bottom: 1px solid var(--line); margin-bottom: 3px; }
.exp-item {
  border: none; background: transparent; color: var(--ink); font: 13px var(--font-ui); text-align: left;
  padding: 6px 8px; border-radius: 6px; cursor: pointer;
}
.exp-item:hover { background: var(--accent); color: #fff; }

.frequent-section { margin-bottom: 16px; }
.conflict-ack-banner {
  display: flex; align-items: center; justify-content: space-between; gap: 12px; flex-wrap: wrap;
  padding: 9px 14px; margin-bottom: 12px; border-radius: 10px;
  background: var(--warn-bg); border: 1px solid rgba(178, 80, 0, 0.24); color: var(--warn); font-size: 13px;
}
.freq-head { display: flex; align-items: center; justify-content: space-between; gap: 12px; margin-bottom: 10px; flex-wrap: wrap; }
.freq-head-left { display: flex; align-items: baseline; gap: 10px; flex-wrap: wrap; }
.freq-head h2 { margin: 0; font-size: 15px; font-weight: 700; }
.freq-grid { display: grid; grid-template-columns: repeat(auto-fill, minmax(272px, 1fr)); gap: 10px; }
.freq-card {
  display: flex; align-items: center; gap: 10px; padding: 10px 12px; border-radius: 12px;
  border: 1px solid var(--line); background: var(--surface); color: var(--ink); cursor: pointer;
  text-align: left; font-family: inherit; transition: border-color 0.15s, box-shadow 0.15s, transform 0.12s;
  min-width: 0;
}
@media (max-width: 1400px) {
  .freq-grid { grid-template-columns: repeat(3, minmax(0, 1fr)); gap: 9px; }
  .freq-card { padding: 9px 11px; gap: 9px; }
}
@media (max-width: 960px) {
  .freq-grid { grid-template-columns: repeat(2, minmax(0, 1fr)); }
}
@media (max-width: 640px) {
  .freq-grid { grid-template-columns: 1fr; }
}
.freq-card:hover { border-color: var(--accent); box-shadow: 0 4px 14px rgba(0, 102, 204, 0.08); transform: translateY(-1px); }
.freq-card.is-offline { opacity: 0.72; }
.freq-info { flex: 1; min-width: 0; display: flex; flex-direction: column; gap: 2px; }
.freq-name-row { display: flex; align-items: center; gap: 6px; min-width: 0; font-size: 14px; }
.freq-dot { width: 7px; height: 7px; border-radius: 50%; flex-shrink: 0; background: var(--ink-tertiary); }
.freq-dot.dot-up { background: var(--ok); }
.freq-dot.dot-warn { background: var(--warn); }
.freq-dot.dot-down { background: var(--danger); }
.freq-dot.dot-suppressed { background: var(--suppressed); }
.freq-arrow { color: var(--accent); flex-shrink: 0; }

.table-card-head {
  display: flex; align-items: center; justify-content: space-between; gap: 12px;
  padding: 11px 14px; border-bottom: 1px solid var(--line); flex-wrap: wrap;
}
.tch-left { display: inline-flex; align-items: center; gap: 8px; }
.tch-title { font-size: 14px; font-weight: 700; }
.tch-count { padding: 1px 8px; border-radius: 99px; background: var(--surface-2); font-size: 12px; color: var(--ink-secondary); border: 1px solid var(--line); }
.tch-right { display: inline-flex; align-items: center; gap: 12px; }
.link-inline { border: none; background: none; padding: 0; color: var(--accent); font: 12.5px var(--font-ui); cursor: pointer; }
.link-inline:hover { text-decoration: underline; }
.link-inline:disabled { opacity: 0.5; cursor: default; }

.col-star { padding: 0 4px 0 10px !important; text-align: center; overflow: visible !important; text-overflow: clip !important; }
.star-btn {
  border: none; background: transparent; color: var(--ink-tertiary); cursor: pointer;
  width: 24px; height: 24px; border-radius: 6px; display: inline-flex; align-items: center; justify-content: center;
}
.star-btn:hover { color: #F59E0B; background: rgba(245, 158, 11, 0.08); }
.star-btn.pinned { color: #F59E0B; }

.name { font-weight: 600; }
.name-cell { display: flex; align-items: center; gap: 8px; min-width: 0; }
.name-stack { display: flex; flex-direction: column; min-width: 0; }
.name-line { display: flex; align-items: center; gap: 6px; min-width: 0; }
.row-sub-reason { font-size: 11.5px; line-height: 1.2; }
.entry-cell { display: flex; align-items: center; gap: 6px; min-width: 0; }
.secondary { color: var(--ink-secondary); font-size: 13px; }
.reason-down { color: var(--danger); }
.reason-warn { color: var(--warn); }
.reason-suppressed { color: var(--suppressed); }
.reason-up, .reason-unknown, .reason-disabled { color: var(--ink-secondary); }
.mute-mark { margin-left: 6px; font-size: 12px; color: var(--ink-secondary); border: 1px solid var(--line-strong); border-radius: 4px; padding: 0 4px; }
tr.muted { opacity: 0.85; }
tr.row-offline:not(.row-down) td:nth-child(2) { opacity: 0.8; }
.empty-actions { display: flex; justify-content: center; gap: 8px; flex-wrap: wrap; }
.claim-tag { flex: none; padding: 1px 6px; border-radius: 6px; border: 1px solid var(--line-strong); font-size: 11.5px; color: var(--ink-secondary); white-space: nowrap; }
.ro-badge { margin-left: 5px; padding: 1px 5px; border-radius: 5px; border: 1px solid transparent; font-size: 11px; cursor: pointer; background: rgba(0, 0, 0, 0.05); color: var(--ink-secondary); }
.ro-badge.ro-confirmed { background: rgba(36, 138, 61, 0.12); color: var(--ok); }
.ro-badge.ro-invalidated { background: var(--warn-bg); color: var(--warn); border-color: rgba(178, 80, 0, 0.2); }
.ro-badge.ro-unconfirmed { background: rgba(0, 0, 0, 0.05); color: var(--ink-secondary); }

.cred-pill {
  display: inline-flex; align-items: center; gap: 4px; padding: 3px 8px; border-radius: 99px;
  border: 1px solid var(--line); background: var(--surface-2); color: var(--ink-secondary);
  font: 12px var(--font-ui); cursor: pointer; white-space: nowrap;
}
.cred-pill:hover { border-color: var(--accent); color: var(--accent); }
.cred-pill.cred-ok { background: rgba(36, 138, 61, 0.1); color: var(--ok); border-color: rgba(36, 138, 61, 0.22); }
.cred-pill.cred-warn { background: var(--warn-bg); color: var(--warn); border-color: rgba(178, 80, 0, 0.25); }
.cred-pill.cred-danger { background: var(--danger-bg); color: var(--danger); border-color: var(--danger-border); }
.cred-pill.cred-empty { opacity: 0.85; }

.col-actions-wide { overflow: visible !important; }
.row-action-group { display: inline-flex; align-items: center; gap: 6px; white-space: nowrap; }
.no-match td { text-align: center; color: var(--ink-secondary); cursor: default; }
.nm-table td.col-actions { padding: 0 8px; overflow: visible; text-overflow: clip; }
.sr-only { position: absolute; width: 1px; height: 1px; overflow: hidden; clip: rect(0 0 0 0); }
tbody tr:focus-visible { outline: 2px solid var(--accent); outline-offset: -2px; }

.targets-filter-bar { gap: 8px; }
.targets-filter-bar .toolbar-right { flex: 1 1 auto; justify-content: flex-end; gap: 6px; }
.targets-search-box { flex: 1 1 180px; min-width: 150px; max-width: 248px; }
.targets-search-input { width: 100%; }
@media (max-width: 1400px) {
  .targets-filter-bar { gap: 6px; }
  .targets-filter-bar .toolbar-right { gap: 6px; }
  .targets-filter-bar .targets-search-box { flex: 1 1 170px; min-width: 150px; max-width: 224px; }
  .targets-filter-bar .apple-select { padding: 0 22px 0 8px; font-size: 12.5px; max-width: 112px; }
  .targets-filter-bar :deep(.nm-btn) { padding: 0 10px; font-size: 12.5px; }
}
.proto-cell { display: inline-flex; align-items: center; gap: 4px; white-space: nowrap; }

.targets-table-scroll {
  overflow-x: auto;
  overscroll-behavior-x: contain;
  scrollbar-width: thin;
  scrollbar-color: var(--line-strong) transparent;
}
.targets-table {
  border-collapse: separate;
  border-spacing: 0;
}
.targets-table tbody td {
  border-bottom: 1px solid var(--line);
}
.targets-table tbody tr:last-child td {
  border-bottom: none;
}
.assets-login-table { min-width: 920px; }
.assets-metrics-table { min-width: 880px; }

.targets-table thead th.col-sticky-action {
  position: sticky;
  right: 0;
  z-index: 3;
  background: var(--surface-subtle);
  box-shadow: -6px 0 10px -4px rgba(0, 0, 0, 0.1);
}
.targets-table tbody td.col-sticky-action {
  position: sticky;
  right: 0;
  z-index: 2;
  background: var(--surface);
  box-shadow: -6px 0 10px -4px rgba(0, 0, 0, 0.1);
  overflow: visible !important;
  text-overflow: clip !important;
}
.targets-table tbody tr:hover td.col-sticky-action {
  background: var(--surface-2);
}
.targets-table tbody tr.selected td.col-sticky-action {
  background: #EEF5FC;
}
.targets-table tbody tr.row-down td.col-sticky-action {
  background: var(--danger-bg);
}
.targets-table tbody tr.row-down:hover td.col-sticky-action {
  background: #FFE6E4;
}

@media (max-width: 1600px) {
  .targets-shell.drawer-open .page-body {
    padding: 16px 14px 24px;
  }
  .targets-shell.drawer-open .nm-table .col-group {
    display: none;
  }
  .targets-shell.drawer-open .assets-login-table {
    min-width: 780px;
  }
  .targets-shell.drawer-open .assets-login-table th.col-name {
    width: 158px !important;
  }
  .targets-shell.drawer-open .assets-login-table th.col-entry {
    width: 204px !important;
  }
  .targets-shell.drawer-open .assets-metrics-table {
    min-width: 760px;
  }
}

.pager-bar {
  display: flex; align-items: center; justify-content: space-between; gap: 12px;
  padding: 10px 14px; border-top: 1px solid var(--line); flex-wrap: wrap;
}
.pager-controls { display: flex; align-items: center; gap: 5px; flex-wrap: wrap; }
.pg-btn {
  min-width: 28px; height: 28px; padding: 0 7px; border-radius: 7px;
  border: 1px solid var(--line-strong); background: var(--surface); color: var(--ink);
  font: 12.5px var(--font-ui); cursor: pointer;
}
.pg-btn:hover:not(:disabled) { background: var(--surface-2); }
.pg-btn.active { background: var(--accent); color: #fff; border-color: var(--accent); font-weight: 600; }
.pg-btn:disabled { opacity: 0.45; cursor: default; }
.pg-ellipsis { padding: 0 4px; color: var(--ink-secondary); font-size: 12px; }
.pg-size { height: 28px; font-size: 12.5px; margin-left: 4px; }
</style>
