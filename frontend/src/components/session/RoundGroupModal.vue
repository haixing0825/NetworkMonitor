<script setup lang="ts">
import { computed, ref, watch } from "vue";
import { AlertTriangle, ExternalLink, FolderKanban, Pencil, Play, Plus, Search, Trash2 } from "lucide-vue-next";
import { localV44Api } from "../../api/localV44";
import { useCapabilities } from "../../composables/capabilities";
import { useLedgerAssets } from "../../composables/ledger";
import { useMonitorStore } from "../../stores/monitor";
import type { RoundGroup } from "../../types/v44";
import {
  buildAssetSearchIndex,
  filterIndexedAssets,
  mergeTargetsAndLedger,
  type UnifiedAssetRow,
} from "../../utils/assetIndex";
import { launchExternalClient } from "../../utils/launcher";
import { targetDisplayName, uiStatus } from "../../utils/status";
import DeviceTypeIcon from "../targets/DeviceTypeIcon.vue";
import NmButton from "../ui/NmButton.vue";
import NmSheet from "../ui/NmSheet.vue";
import { showToast, toastError } from "../../composables/toast";

const open = defineModel<boolean>("open", { default: false });

const store = useMonitorStore();
const ledger = useLedgerAssets();
const caps = useCapabilities();

const groups = ref<RoundGroup[]>([]);
const loading = ref(false);
const saving = ref(false);
const launching = ref(false);

// Editor state (create / edit)
const mode = ref<"list" | "edit" | "overlimit">("list");
const editingGroupId = ref<string | null>(null);
const formName = ref("");
const formAssetIds = ref<string[]>([]);
const assetSearch = ref("");

// Over-limit (>6) confirmation state
const pendingGroup = ref<RoundGroup | null>(null);
const subsetIds = ref<string[]>([]);

// Limit / low-memory fallback state
const remainingFallbackIds = ref<string[]>([]);
const fallbackNotice = ref("");

const batchLimit = computed(() => caps.limits.value.round_group_batch_limit ?? 6);

const unifiedAssets = computed<UnifiedAssetRow[]>(() =>
  mergeTargetsAndLedger(store.targets, ledger.assets.value, new Set()),
);

const indexedAssets = computed(() => buildAssetSearchIndex(unifiedAssets.value));

const filteredPickerAssets = computed(() =>
  filterIndexedAssets(indexedAssets.value, { keyword: assetSearch.value }),
);

const assetMap = computed(() => {
  const m = new Map<string, UnifiedAssetRow>();
  for (const row of unifiedAssets.value) {
    m.set(row.assetId, row);
    m.set(row.rowKey, row);
  }
  return m;
});

function resolveAsset(id: string): UnifiedAssetRow | null {
  return assetMap.value.get(id) ?? null;
}

async function loadGroups(): Promise<void> {
  loading.value = true;
  try {
    groups.value = await localV44Api.listRoundGroups();
  } catch (err) {
    toastError(err, "加载每日巡检组失败");
  } finally {
    loading.value = false;
  }
}

watch(
  open,
  (isOpen) => {
    if (isOpen) {
      mode.value = "list";
      remainingFallbackIds.value = [];
      fallbackNotice.value = "";
      void ledger.loadAll();
      void loadGroups();
    }
  },
  { immediate: true },
);

function startCreate(): void {
  editingGroupId.value = null;
  formName.value = "";
  formAssetIds.value = [];
  assetSearch.value = "";
  mode.value = "edit";
}

function startEdit(group: RoundGroup): void {
  editingGroupId.value = group.group_id;
  formName.value = group.name;
  formAssetIds.value = [...group.asset_ids];
  assetSearch.value = "";
  mode.value = "edit";
}

function toggleFormAsset(assetId: string): void {
  if (formAssetIds.value.includes(assetId)) {
    formAssetIds.value = formAssetIds.value.filter((id) => id !== assetId);
  } else {
    formAssetIds.value = [...formAssetIds.value, assetId];
  }
}

async function saveGroup(): Promise<void> {
  const name = formName.value.trim();
  if (!name) {
    showToast("请输入巡检组名称", "error");
    return;
  }
  if (!formAssetIds.value.length) {
    showToast("请至少勾选 1 台设备资产", "error");
    return;
  }
  saving.value = true;
  try {
    if (editingGroupId.value) {
      const updated = await localV44Api.updateRoundGroup(editingGroupId.value, {
        name,
        asset_ids: formAssetIds.value,
      });
      groups.value = groups.value.map((g) => (g.group_id === updated.group_id ? updated : g));
      showToast(`已更新巡检组「${updated.name}」`);
    } else {
      const created = await localV44Api.createRoundGroup({
        name,
        asset_ids: formAssetIds.value,
      });
      groups.value = [created, ...groups.value];
      showToast(`已创建巡检组「${created.name}」`);
    }
    mode.value = "list";
  } catch (err) {
    toastError(err, "保存巡检组失败");
  } finally {
    saving.value = false;
  }
}

async function removeGroup(group: RoundGroup): Promise<void> {
  try {
    await localV44Api.deleteRoundGroup(group.group_id);
    groups.value = groups.value.filter((g) => g.group_id !== group.group_id);
    showToast(`已删除巡检组「${group.name}」`);
  } catch (err) {
    toastError(err, "删除巡检组失败");
  }
}

function sleep(ms: number): Promise<void> {
  return new Promise((resolve) => setTimeout(resolve, ms));
}

async function launchBatch(
  assetIds: string[],
  launchMode: "auto" | "external",
): Promise<{ opened: number; stoppedIds: string[]; stopMessage: string }> {
  launching.value = true;
  remainingFallbackIds.value = [];
  fallbackNotice.value = "";

  const concurrency = 3;
  const staggerMs = 300;
  let opened = 0;
  const stoppedIds: string[] = [];
  let stopMessage = "";

  try {
    for (let i = 0; i < assetIds.length; i += concurrency) {
      if (stopMessage) {
        stoppedIds.push(...assetIds.slice(i));
        break;
      }
      const chunk = assetIds.slice(i, i + concurrency);
      const results = await Promise.all(
        chunk.map(async (aid, idx) => {
          const row = resolveAsset(aid);
          const st = row ? uiStatus(row.target) : "unknown";
          const res = await launchExternalClient({
            asset_id: row?.assetId || aid,
            endpoint_id: row?.endpointId || undefined,
            check_id: row?.target.check_id || undefined,
            target_key: row && !row.rowKey.startsWith("ledger|") ? row.target.key : undefined,
            address: row?.managementAddress || row?.target.address,
            protocol: row?.protocol,
            offline: st === "down" || st === "unknown" || st === "suppressed",
            deviceName: row ? targetDisplayName(row.target) : aid,
            mode: launchMode,
            background: idx > 0 || i > 0,
          });
          return { aid, res };
        }),
      );

      for (const item of results) {
        if (item.res?.degraded_reason === "hard_limit" || item.res?.degraded_reason === "low_memory") {
          stopMessage = item.res.message || "已达到内置标签上限或可用内存不足 1GB，剩余设备建议改用外部打开";
          stoppedIds.push(item.aid);
        } else if (item.res) {
          opened++;
        }
      }

      if (!stopMessage && i + concurrency < assetIds.length) {
        await sleep(staggerMs);
      }
    }

    if (stopMessage && stoppedIds.length) {
      fallbackNotice.value = stopMessage;
      remainingFallbackIds.value = stoppedIds;
    } else if (opened > 0) {
      showToast(`已启动巡检组中的 ${opened} 台设备会话`);
      open.value = false;
    }
  } finally {
    launching.value = false;
  }

  return { opened, stoppedIds, stopMessage };
}

async function handleOpenGroup(group: RoundGroup): Promise<void> {
  if (!group.asset_ids.length) {
    showToast("该巡检组尚未添加设备", "error");
    return;
  }
  if (group.asset_ids.length > batchLimit.value) {
    pendingGroup.value = group;
    subsetIds.value = group.asset_ids.slice(0, batchLimit.value);
    mode.value = "overlimit";
    return;
  }
  await launchBatch(group.asset_ids, "auto");
}

function toggleSubsetAsset(assetId: string): void {
  if (subsetIds.value.includes(assetId)) {
    subsetIds.value = subsetIds.value.filter((id) => id !== assetId);
  } else if (subsetIds.value.length < batchLimit.value) {
    subsetIds.value = [...subsetIds.value, assetId];
  }
}

async function openSelectedSubset(): Promise<void> {
  if (!subsetIds.value.length) return;
  await launchBatch(subsetIds.value, "auto");
}

async function openFirstBatch(): Promise<void> {
  if (!pendingGroup.value) return;
  await launchBatch(pendingGroup.value.asset_ids.slice(0, batchLimit.value), "auto");
}

async function openAllExternal(): Promise<void> {
  if (!pendingGroup.value) return;
  await launchBatch(pendingGroup.value.asset_ids, "external");
}

async function openRemainingExternal(): Promise<void> {
  if (!remainingFallbackIds.value.length) return;
  const ids = [...remainingFallbackIds.value];
  remainingFallbackIds.value = [];
  fallbackNotice.value = "";
  await launchBatch(ids, "external");
}
</script>

<template>
  <NmSheet
    v-model:open="open"
    title="每日巡检组"
    description="将每日例行巡检的核心设备编组；≤6 台将按并发 3 错峰 300ms 批量拉起，>6 台可勾选子集或改用外部打开。"
    :width="580"
  >
    <template #actions>
      <template v-if="mode === 'list'">
        <NmButton variant="primary" size="sm" data-test="round-group-create-btn" @click="startCreate">
          <Plus :size="14" aria-hidden="true" />
          <span>新建巡检组</span>
        </NmButton>
      </template>
      <template v-else>
        <NmButton size="sm" @click="mode = 'list'">← 返回巡检组列表</NmButton>
      </template>
    </template>

    <!-- Limit / low memory fallback banner -->
    <div v-if="fallbackNotice" class="rg-alert" role="alert" data-test="round-group-limit-alert">
      <div class="rg-alert-copy">
        <AlertTriangle :size="15" aria-hidden="true" />
        <span>{{ fallbackNotice }}</span>
      </div>
      <NmButton size="sm" variant="primary" data-test="round-group-fallback-external" @click="openRemainingExternal">
        <ExternalLink :size="13" aria-hidden="true" />
        <span>其余 {{ remainingFallbackIds.length }} 台改用外部打开</span>
      </NmButton>
    </div>

    <!-- Mode 1: List of Round Groups -->
    <div v-if="mode === 'list'" class="rg-list" data-test="round-group-list">
      <p v-if="loading && !groups.length" class="muted-text rg-empty">正在加载巡检组…</p>
      <div v-else-if="!groups.length" class="rg-empty-box">
        <FolderKanban :size="28" class="rg-empty-ico" aria-hidden="true" />
        <strong>还没有每日巡检组</strong>
        <p class="muted-text">例如创建「早间核心巡检」，勾选出口防火墙、核心交换机和日志审计，每天一键拉起。</p>
        <NmButton variant="primary" @click="startCreate">新建巡检组</NmButton>
      </div>

      <article v-for="g in groups" :key="g.group_id" class="rg-card" :data-test="`round-group-card-${g.group_id}`">
        <div class="rg-card-top">
          <div class="rg-card-info">
            <strong>{{ g.name }}</strong>
            <span class="rg-count num" :class="{ warn: g.asset_ids.length > batchLimit }">
              {{ g.asset_ids.length }} 台设备{{ g.asset_ids.length > batchLimit ? `（超过 ${batchLimit} 台需确认）` : "" }}
            </span>
          </div>
          <div class="rg-card-actions">
            <NmButton
              size="sm"
              variant="primary"
              :loading="launching"
              :data-test="`round-group-open-${g.group_id}`"
              @click="handleOpenGroup(g)"
            >
              <Play :size="12" aria-hidden="true" />
              <span>一键打开</span>
            </NmButton>
            <button type="button" class="rg-icon-btn" title="编辑巡检组" :data-test="`round-group-edit-${g.group_id}`" @click="startEdit(g)">
              <Pencil :size="14" aria-hidden="true" />
            </button>
            <button type="button" class="rg-icon-btn danger" title="删除巡检组" :data-test="`round-group-delete-${g.group_id}`" @click="removeGroup(g)">
              <Trash2 :size="14" aria-hidden="true" />
            </button>
          </div>
        </div>
        <div class="rg-chips">
          <span v-for="aid in g.asset_ids.slice(0, 8)" :key="aid" class="rg-chip">
            {{ resolveAsset(aid) ? targetDisplayName(resolveAsset(aid)!.target) : aid }}
          </span>
          <span v-if="g.asset_ids.length > 8" class="rg-chip muted">+{{ g.asset_ids.length - 8 }} 台</span>
        </div>
      </article>
    </div>

    <!-- Mode 2: Create / Edit Round Group -->
    <div v-else-if="mode === 'edit'" class="rg-editor" data-test="round-group-editor">
      <label class="rg-field">
        <span class="rg-label">巡检组名称</span>
        <input
          v-model="formName"
          type="text"
          class="rg-input"
          placeholder="例如：早间核心安全巡检"
          data-test="round-group-name-input"
        />
      </label>

      <div class="rg-picker-head">
        <span class="rg-label">勾选设备资产（已选 <b class="num">{{ formAssetIds.length }}</b> 台）</span>
        <span v-if="formAssetIds.length > batchLimit" class="rg-over-tip">
          超过 {{ batchLimit }} 台，打开时将提示勾选子集或分批
        </span>
      </div>

      <div class="rg-search-wrap">
        <Search :size="13" class="rgs-ico" aria-hidden="true" />
        <input
          v-model="assetSearch"
          type="search"
          class="rg-input rg-search"
          placeholder="按名称、IP 或分组筛选设备…"
        />
      </div>

      <div class="rg-asset-list">
        <label
          v-for="row in filteredPickerAssets"
          :key="row.rowKey"
          class="rg-asset-row"
          :class="{ checked: formAssetIds.includes(row.assetId) }"
        >
          <input
            type="checkbox"
            :checked="formAssetIds.includes(row.assetId)"
            :data-test="`rg-pick-${row.assetId}`"
            @change="toggleFormAsset(row.assetId)"
          />
          <DeviceTypeIcon :kind="row.deviceType" variant="icon" />
          <span class="rg-asset-name">{{ targetDisplayName(row.target) }}</span>
          <span class="rg-asset-addr num muted-text">{{ row.managementAddress }}</span>
        </label>
        <p v-if="!filteredPickerAssets.length" class="muted-text rg-empty">没有可选的设备资产</p>
      </div>
    </div>

    <!-- Mode 3: Over-Limit (>6) Confirmation Sub-View -->
    <div v-else-if="mode === 'overlimit' && pendingGroup" class="rg-overlimit" data-test="round-group-overlimit-confirm">
      <div class="rg-over-banner">
        <AlertTriangle :size="16" aria-hidden="true" />
        <div>
          <strong>「{{ pendingGroup.name }}」包含 {{ pendingGroup.asset_ids.length }} 台设备，超过单批内置标签上限（{{ batchLimit }} 台）</strong>
          <p>请勾选最多 {{ batchLimit }} 台设备作为本次内置标签子集，或选择分批/外部打开。</p>
        </div>
      </div>

      <div class="rg-subset-head">
        <span>已选内置打开子集：<strong class="num">{{ subsetIds.length }} / {{ batchLimit }}</strong></span>
      </div>

      <div class="rg-asset-list">
        <label
          v-for="aid in pendingGroup.asset_ids"
          :key="aid"
          class="rg-asset-row"
          :class="{
            checked: subsetIds.includes(aid),
            disabled: !subsetIds.includes(aid) && subsetIds.length >= batchLimit,
          }"
        >
          <input
            type="checkbox"
            :checked="subsetIds.includes(aid)"
            :disabled="!subsetIds.includes(aid) && subsetIds.length >= batchLimit"
            :data-test="`rg-subset-${aid}`"
            @change="toggleSubsetAsset(aid)"
          />
          <span class="rg-asset-name">{{ resolveAsset(aid) ? targetDisplayName(resolveAsset(aid)!.target) : aid }}</span>
          <span class="rg-asset-addr num muted-text">{{ resolveAsset(aid)?.managementAddress || "" }}</span>
        </label>
      </div>

      <div class="rg-over-actions">
        <NmButton
          variant="primary"
          :loading="launching"
          :disabled="!subsetIds.length"
          data-test="round-group-open-subset"
          @click="openSelectedSubset"
        >
          打开已选内置标签（{{ subsetIds.length }} 台）
        </NmButton>
        <NmButton :loading="launching" data-test="round-group-open-first-batch" @click="openFirstBatch">
          分批打开（先开前 {{ batchLimit }} 台）
        </NmButton>
        <NmButton :loading="launching" data-test="round-group-open-all-external" @click="openAllExternal">
          <ExternalLink :size="13" aria-hidden="true" />
          <span>全部改用外部打开</span>
        </NmButton>
      </div>
    </div>

    <template v-if="mode === 'edit'" #footer>
      <NmButton @click="mode = 'list'">取消</NmButton>
      <NmButton variant="primary" :loading="saving" data-test="round-group-save-btn" @click="saveGroup">
        保存巡检组
      </NmButton>
    </template>
  </NmSheet>
</template>

<style scoped>
.rg-alert {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 10px;
  flex-wrap: wrap;
  padding: 10px 12px;
  border-radius: 10px;
  background: var(--warn-bg);
  border: 1px solid rgba(178, 80, 0, 0.28);
  color: var(--warn);
  font-size: 12.5px;
}
.rg-alert-copy {
  display: inline-flex;
  align-items: center;
  gap: 6px;
}

.rg-list {
  display: flex;
  flex-direction: column;
  gap: 10px;
}

.rg-empty {
  text-align: center;
  padding: 20px 12px;
  margin: 0;
}

.rg-empty-box {
  display: flex;
  flex-direction: column;
  align-items: center;
  text-align: center;
  gap: 8px;
  padding: 30px 16px;
  border-radius: 12px;
  background: var(--surface-2);
  border: 1px dashed var(--line-strong);
}
.rg-empty-ico { color: var(--ink-tertiary); }
.rg-empty-box p { margin: 0 0 6px; max-width: 340px; }

.rg-card {
  padding: 12px 14px;
  border-radius: 10px;
  border: 1px solid var(--line);
  background: var(--surface);
  display: flex;
  flex-direction: column;
  gap: 8px;
}

.rg-card-top {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 10px;
  flex-wrap: wrap;
}

.rg-card-info {
  display: flex;
  align-items: center;
  gap: 8px;
  min-width: 0;
}
.rg-count {
  font-size: 12px;
  color: var(--ink-secondary);
}
.rg-count.warn {
  color: var(--warn);
  font-weight: 600;
}

.rg-card-actions {
  display: inline-flex;
  align-items: center;
  gap: 6px;
}

.rg-icon-btn {
  width: 28px;
  height: 28px;
  border-radius: 7px;
  border: 1px solid var(--line);
  background: var(--surface);
  color: var(--ink-secondary);
  cursor: pointer;
  display: inline-flex;
  align-items: center;
  justify-content: center;
}
.rg-icon-btn:hover { color: var(--ink); border-color: var(--line-strong); }
.rg-icon-btn.danger:hover { color: var(--danger); border-color: var(--danger-border); }

.rg-chips {
  display: flex;
  flex-wrap: wrap;
  gap: 5px;
}
.rg-chip {
  padding: 2px 8px;
  border-radius: 99px;
  background: var(--surface-2);
  border: 1px solid var(--line);
  font-size: 12px;
  color: var(--ink);
}
.rg-chip.muted {
  color: var(--ink-secondary);
}

.rg-editor, .rg-overlimit {
  display: flex;
  flex-direction: column;
  gap: 12px;
}

.rg-field {
  display: flex;
  flex-direction: column;
  gap: 5px;
}
.rg-label {
  font-size: 12.5px;
  font-weight: 600;
  color: var(--ink);
}
.rg-input {
  height: 34px;
  padding: 0 10px;
  border-radius: 8px;
  border: 1px solid var(--line-strong);
  background: var(--surface);
  color: var(--ink);
  font: 13px var(--font-ui);
  outline: none;
}
.rg-input:focus {
  border-color: var(--accent);
}

.rg-picker-head, .rg-subset-head {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 8px;
  flex-wrap: wrap;
  font-size: 12.5px;
}
.rg-over-tip {
  color: var(--warn);
  font-size: 12px;
}

.rg-search-wrap {
  position: relative;
  display: flex;
  align-items: center;
}
.rgs-ico {
  position: absolute;
  left: 10px;
  color: var(--ink-tertiary);
  pointer-events: none;
}
.rg-search {
  width: 100%;
  padding-left: 30px;
}

.rg-asset-list {
  max-height: 290px;
  overflow-y: auto;
  border: 1px solid var(--line);
  border-radius: 10px;
  padding: 5px;
  display: flex;
  flex-direction: column;
  gap: 2px;
}

.rg-asset-row {
  display: flex;
  align-items: center;
  gap: 8px;
  padding: 6px 8px;
  border-radius: 7px;
  cursor: pointer;
  font-size: 13px;
}
.rg-asset-row:hover { background: var(--surface-2); }
.rg-asset-row.checked { background: var(--accent-soft); }
.rg-asset-row.disabled { opacity: 0.5; cursor: not-allowed; }
.rg-asset-name {
  flex: 1;
  min-width: 0;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
  font-weight: 500;
}
.rg-asset-addr {
  font-size: 12px;
  flex-shrink: 0;
}

.rg-over-banner {
  display: flex;
  align-items: flex-start;
  gap: 10px;
  padding: 12px;
  border-radius: 10px;
  background: var(--warn-bg);
  border: 1px solid rgba(178, 80, 0, 0.25);
  color: var(--warn);
  font-size: 12.5px;
}
.rg-over-banner p {
  margin: 4px 0 0;
  color: var(--ink-secondary);
}

.rg-over-actions {
  display: flex;
  flex-wrap: wrap;
  gap: 8px;
  justify-content: flex-end;
}
</style>
