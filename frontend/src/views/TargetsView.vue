<script setup lang="ts">
import { computed, inject, nextTick, ref, watch } from "vue";
import { routeLocationKey, routerKey } from "vue-router";
import { Search } from "lucide-vue-next";
import { api, encodeKey, isReadonlyMode } from "../api/client";
import { snmpInspectionsApi } from "../api/snmpInspections";
import { useInspection } from "../composables/inspection";
import { showToast, toastError } from "../composables/toast";
import { useMonitorStore } from "../stores/monitor";
import type { SnmpReadonlyStatus, TargetRow } from "../types/monitor";
import { unknownHint, unknownText } from "../utils/kinds";
import { CHECK_TYPE_LABELS, categoryOf, compareRows, faultReason, formatCheckTime, formatLatency, groupLabel, uiStatus } from "../utils/status";
import { maintenanceText, muteResult } from "../utils/maintenance";
import BatchImportSheet from "../components/targets/BatchImportSheet.vue";
import ClaimSheet from "../components/targets/ClaimSheet.vue";
import ReplaceHardwareDialog from "../components/targets/ReplaceHardwareDialog.vue";
import TargetDetailSheet from "../components/targets/TargetDetailSheet.vue";
import TargetEditSheet from "../components/targets/TargetEditSheet.vue";
import TargetRowMenu, { type RowAction } from "../components/targets/TargetRowMenu.vue";
import ReadonlyConfirmDialog from "../components/inspections/ReadonlyConfirmDialog.vue";
import MaintenanceWindowSheet from "../components/maintenance/MaintenanceWindowSheet.vue";
import NmButton from "../components/ui/NmButton.vue";
import NmDialog from "../components/ui/NmDialog.vue";
import NmSegmented from "../components/ui/NmSegmented.vue";
import NmStatusBadge from "../components/ui/NmStatusBadge.vue";

const store = useMonitorStore();
const readonly = isReadonlyMode();
// Optional router: the view also renders standalone (unit tests, embedded use).
const route = inject(routeLocationKey, null);
const router = inject(routerKey, null);
const inspection = useInspection();

const COMPACT_KEY = "nm.targets.compact";
const filter = ref(String(route?.query.filter ?? "all"));
const search = ref("");
const group = ref("all");
const compact = ref(localStorage.getItem(COMPACT_KEY) === "1");
watch(compact, (v) => localStorage.setItem(COMPACT_KEY, v ? "1" : "0"));
watch(() => route?.query.filter, (v) => { if (v) filter.value = String(v); });

const isBad = (t: TargetRow) => ["down", "suppressed", "warn"].includes(uiStatus(t));
const unclaimed = computed(() => (readonly ? [] : store.targets.filter((t) => t.unclaimed?.length)));
const segments = computed(() => {
  const all = store.targets;
  return [
    { value: "all", label: "全部", count: all.length },
    { value: "bad", label: "仅看异常", count: all.filter(isBad).length },
    { value: "network", label: "网络与安全", count: all.filter((t) => categoryOf(t) === "network").length },
    { value: "server", label: "服务器", count: all.filter((t) => categoryOf(t) === "server").length },
    { value: "web", label: "网页与业务", count: all.filter((t) => categoryOf(t) === "web").length },
    ...(unclaimed.value.length || filter.value === "unclaimed" ? [{ value: "unclaimed", label: "待认领", count: unclaimed.value.length }] : []),
  ];
});
const groups = computed(() => [...new Set(store.targets.map((t) => String(t.group || "")).filter(Boolean))].sort());

const rows = computed(() => {
  const keyword = search.value.trim().toLowerCase();
  return store.targets
    .filter((t) => {
      if (filter.value === "bad" && !isBad(t)) return false;
      if (filter.value === "unclaimed" && !t.unclaimed?.length) return false;
      if (["network", "server", "web"].includes(filter.value) && categoryOf(t) !== filter.value) return false;
      if (group.value !== "all" && t.group !== group.value) return false;
      if (!keyword) return true;
      return [t.name, t.address, t.group, t.location, t.asset_tag, t.owner, t.notes, t.error_msg, t.detail]
        .some((v) => String(v ?? "").toLowerCase().includes(keyword));
    })
    .sort(compareRows);
});

// ---- sheets & menus -------------------------------------------------------
const detailOpen = ref(false);
const detailTarget = ref<TargetRow | null>(null);
const detailSheet = ref<InstanceType<typeof TargetDetailSheet> | null>(null);
const editOpen = ref(false);
const editTarget = ref<TargetRow | null>(null);
const importOpen = ref(false);
const menuKey = ref<string | null>(null);
const deleteTarget = ref<TargetRow | null>(null);
const deleteOpen = ref(false);
const windowTarget = ref("");
const windowOpen = ref(false);
const busy = ref(false);
const replaceTarget = ref<TargetRow | null>(null);
const replaceOpen = ref(false);
const claimKeys = ref<string[] | null>(null); // null: all of them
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
    // Non-fatal: older mock environments may not expose SNMP inspection endpoints.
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
watch(() => route?.query.focus, (key) => {
  const row = key ? store.targets.find((t) => t.key === key) : null;
  if (row) openDetail(row);
}, { immediate: true });

function onContextMenu(row: TargetRow, event: MouseEvent): void {
  if (readonly) return;
  event.preventDefault();
  menuKey.value = row.key;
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

async function launch(row: TargetRow, kind: "ssh" | "rdp" | "browser"): Promise<void> {
  try {
    const res = await api.post<{ message?: string }>("/system/launch-client", { kind, target_key: row.key });
    showToast(res.message || "已在本机打开");
  } catch (error) {
    toastError(error, "打开本机客户端失败");
  }
}

async function onAction(row: TargetRow, action: RowAction): Promise<void> {
  menuKey.value = null;
  switch (action) {
    case "detail": return openDetail(row);
    case "edit": return openEdit(row);
    case "replace": return openReplace(row);
    case "duplicate":
      try {
        const res = await api.post<{ target: TargetRow }>(`/targets/${encodeKey(row.key)}/duplicate`);
        await store.fetchSnapshotOnce();
        showToast(`已复制为「${res.target.name}」`);
        openEdit(store.targets.find((t) => t.key === res.target.key) ?? res.target);
      } catch (error) {
        toastError(error, "复制目标失败");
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
    case "browser": return launch(row, action);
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
    if (detailTarget.value?.key === row.key) detailOpen.value = false;
    showToast(`已删除「${row.name}」`);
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

/** Unknown rows show why (collector-side problem) instead of a bare "等待结果". */
function unknownLabel(row: TargetRow): string {
  return uiStatus(row) === "unknown" ? unknownText(row) : "";
}

function rowClass(row: TargetRow): Record<string, boolean> {
  const s = uiStatus(row);
  return { "row-down": s === "down", selected: detailOpen.value && detailTarget.value?.key === row.key, muted: Boolean(row.muted) };
}
</script>

<template>
  <main class="page-body">
    <div class="page-header">
      <div>
        <h1 class="page-title">监控目标</h1>
        <p class="page-subtitle">点击任意行在右侧滑出设备详情、端口面板与快捷排障；异常设备自动置顶。</p>
      </div>
      <div v-if="!readonly" class="page-actions">
        <NmButton :disabled="inspection.running.value" @click="inspection.start(false)">网页巡检</NmButton>
        <NmButton @click="goDiscovery">SNMP 发现</NmButton>
        <NmButton @click="importOpen = true">批量导入</NmButton>
        <NmButton variant="primary" @click="openEdit(null)">+ 添加目标</NmButton>
      </div>
    </div>

    <div v-if="store.targets.length" class="filter-bar">
      <NmSegmented v-model="filter" label="目标分类" :options="segments" />
      <div class="toolbar-right">
        <div class="search-box">
          <Search aria-hidden="true" />
          <input v-model="search" type="search" class="search-input" placeholder="搜索名称、IP、机柜位置…" aria-label="搜索目标" />
        </div>
        <select v-model="group" class="apple-select" aria-label="分组">
          <option value="all">全部分组</option>
          <option v-for="g in groups" :key="g" :value="g">{{ g }}</option>
        </select>
        <NmButton v-if="filter === 'unclaimed' && unclaimed.length" variant="primary" @click="openClaim(null)">确认归属…</NmButton>
        <NmButton :aria-pressed="compact" title="切换标准 40px / 紧凑 31px 行高" @click="compact = !compact">{{ compact ? "标准行高" : "紧凑行高" }}</NmButton>
      </div>
    </div>

    <div class="table-card" :class="{ 'stale-dim': store.isStaleView }">
      <div v-if="!store.targets.length" class="empty-box">
        <h3>还没有监控目标</h3>
        <p>添加交换机、服务器或业务网页后，网哨会持续检测并在异常时第一时间提醒。</p>
        <div v-if="!readonly" class="empty-actions">
          <NmButton variant="primary" @click="openEdit(null)">+ 添加目标</NmButton>
          <NmButton @click="goDiscovery">网段 SNMP 自动发现</NmButton>
          <NmButton @click="importOpen = true">批量导入</NmButton>
        </div>
        <p v-else class="muted-text">请在本机网哨工作台中添加目标（添加、SNMP 自动发现或批量导入）。</p>
      </div>
      <div v-else class="table-scroll">
        <table class="nm-table" :class="{ compact }">
          <thead>
            <tr>
              <th style="width: 120px">状态</th>
              <th style="width: 168px">设备名称</th>
              <th style="width: 180px">地址 / 端点</th>
              <th class="col-proto" style="width: 90px">协议</th>
              <th class="col-group" style="width: 160px">分组与位置</th>
              <th style="width: 100px; text-align: right">响应延迟</th>
              <th>关键指标 / 故障原因</th>
              <th class="col-time" style="width: 96px">最近检测</th>
              <th v-if="!readonly" class="col-actions" style="width: 48px"><span class="sr-only">操作</span></th>
            </tr>
          </thead>
          <tbody>
            <tr v-for="row in rows" :key="row.key" :class="rowClass(row)" tabindex="0"
                @click="openDetail(row)" @keydown.enter="openDetail(row)" @contextmenu="onContextMenu(row, $event)">
              <td><span :title="unknownLabel(row) ? unknownHint(row) || undefined : undefined"><NmStatusBadge :status="uiStatus(row)" :label="unknownLabel(row)" /></span><span v-if="row.muted" class="mute-mark" :title="maintenanceText(row.maintenance) || undefined">维护中</span></td>
              <td><div class="name-cell"><span class="cell-ellipsis name" :title="row.name">{{ row.name }}</span><span v-if="!readonly && row.unclaimed?.length" class="claim-tag" title="可能与已有设备重复，等待确认">待认领</span></div></td>
              <td><span class="cell-ellipsis num" :title="row.address">{{ row.address }}</span></td>
              <td class="col-proto">
                <span class="proto-chip">{{ CHECK_TYPE_LABELS[row.check_type] ?? row.check_type }}</span>
                <button
                  v-if="roStatusFor(row)"
                  type="button"
                  class="ro-badge"
                  :class="`ro-${roStatusFor(row)!.status}`"
                  :title="roStatusFor(row)!.reason || '点击核对或撤销 SNMP 只读授权'"
                  data-test="snmp-ro-badge"
                  @click.stop="openRoConfirm(row)"
                >
                  {{ roStatusFor(row)!.status === "confirmed" ? "只读已确认" : roStatusFor(row)!.status === "invalidated" ? "需重确认" : "待确认只读" }}
                </button>
              </td>
              <td class="col-group"><span class="cell-ellipsis secondary" :title="groupLabel(row)">{{ groupLabel(row) || "-" }}</span></td>
              <td class="num" style="text-align: right">{{ formatLatency(row.latency) }}</td>
              <td><span class="cell-ellipsis" :class="`reason-${uiStatus(row)}`" :title="faultReason(row)">{{ faultReason(row) || "-" }}</span></td>
              <td class="col-time num secondary">{{ formatCheckTime(row.check_time) }}</td>
              <td v-if="!readonly" class="col-actions" @click.stop>
                <TargetRowMenu :row="row" :open="menuKey === row.key" @update:open="(v) => (menuKey = v ? row.key : null)" @action="(a) => onAction(row, a)" />
              </td>
            </tr>
            <tr v-if="!rows.length" class="no-match"><td :colspan="readonly ? 8 : 9">没有符合条件的目标</td></tr>
          </tbody>
        </table>
      </div>
    </div>

    <TargetDetailSheet ref="detailSheet" v-model:open="detailOpen" :target="detailTarget" @edit="openEdit" @replace="openReplace" @claim="openClaim" />
    <template v-if="!readonly">
      <TargetEditSheet v-model:open="editOpen" :target="editTarget" />
      <BatchImportSheet v-model:open="importOpen" />
      <ClaimSheet v-model:open="claimOpen" :rows="claimRows" />
      <ReplaceHardwareDialog v-model:open="replaceOpen" :target="replaceTarget" />
      <NmDialog v-model:open="deleteOpen" title="删除监控目标" :description="`确定删除「${deleteTarget?.name}」？其历史记录会保留在数据库中。`"
                confirm-text="删除" danger :busy="busy" @confirm="confirmDelete" />
      <MaintenanceWindowSheet v-model:open="windowOpen" :target-key="windowTarget" />
      <ReadonlyConfirmDialog v-model:open="roDialogOpen" :targets="roDialogTargets" @updated="onRoUpdated" />
    </template>
  </main>
</template>

<style scoped>
.name { font-weight: 600; }
.secondary { color: var(--ink-secondary); font-size: 13px; }
.reason-down { color: var(--danger); }
.reason-warn { color: var(--warn); }
.reason-suppressed { color: var(--suppressed); }
.reason-up, .reason-unknown, .reason-disabled { color: var(--ink-secondary); }
.mute-mark { margin-left: 6px; font-size: 12px; color: var(--ink-secondary); border: 1px solid var(--line-strong); border-radius: 4px; padding: 0 4px; }
tr.muted { opacity: 0.85; }
.empty-actions { display: flex; justify-content: center; gap: 8px; }
.name-cell { display: flex; align-items: center; gap: 6px; min-width: 0; }
.claim-tag { flex: none; padding: 1px 6px; border-radius: 6px; border: 1px solid var(--line-strong); font-size: 11.5px; color: var(--ink-secondary); white-space: nowrap; }
.ro-badge { margin-left: 5px; padding: 1px 5px; border-radius: 5px; border: 1px solid transparent; font-size: 11px; cursor: pointer; background: rgba(0, 0, 0, 0.05); color: var(--ink-secondary); }
.ro-badge.ro-confirmed { background: rgba(36, 138, 61, 0.12); color: var(--ok); }
.ro-badge.ro-invalidated { background: var(--warn-bg); color: var(--warn); border-color: rgba(178, 80, 0, 0.2); }
.ro-badge.ro-unconfirmed { background: rgba(0, 0, 0, 0.05); color: var(--ink-secondary); }
.no-match td { text-align: center; color: var(--ink-secondary); cursor: default; }
.nm-table td.col-actions { padding: 0 8px; overflow: visible; text-overflow: clip; }
.sr-only { position: absolute; width: 1px; height: 1px; overflow: hidden; clip: rect(0 0 0 0); }
tbody tr:focus-visible { outline: 2px solid var(--accent); outline-offset: -2px; }
</style>
