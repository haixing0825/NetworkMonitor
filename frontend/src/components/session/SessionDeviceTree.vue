<script setup lang="ts">
import { computed, inject, ref } from "vue";
import { routerKey } from "vue-router";
import {
  ChevronDown,
  ChevronRight,
  Folder,
  PanelLeftClose,
  PanelLeftOpen,
  Plus,
  Search,
  Settings,
  Star,
} from "lucide-vue-next";
import { useLedgerAssets } from "../../composables/ledger";
import { useSessions } from "../../composables/sessions";
import { useMonitorStore } from "../../stores/monitor";
import { buildAssetSearchIndex, filterIndexedAssets, mergeTargetsAndLedger, type UnifiedAssetRow } from "../../utils/assetIndex";
import { launchExternalClient } from "../../utils/launcher";
import { targetDisplayName, uiStatus } from "../../utils/status";
import DeviceTypeIcon from "../targets/DeviceTypeIcon.vue";

const emit = defineEmits<{ "open-quick-search": [] }>();

const store = useMonitorStore();
const ledger = useLedgerAssets();
const sessions = useSessions();
const router = inject(routerKey, null);

const search = ref("");
const collapsedGroups = ref<Record<string, boolean>>({});

const unifiedRows = computed(() => mergeTargetsAndLedger(store.targets, ledger.assets.value, new Set()));
const indexed = computed(() => buildAssetSearchIndex(unifiedRows.value));
const filtered = computed(() =>
  filterIndexedAssets(indexed.value, { keyword: search.value }),
);

const favoriteRows = computed(() => filtered.value.filter((r) => r.frequent));

interface TreeSection {
  id: string;
  label: string;
  items: UnifiedAssetRow[];
}

const treeSections = computed<TreeSection[]>(() => {
  const security: UnifiedAssetRow[] = [];
  const network: UnifiedAssetRow[] = [];
  const servers: UnifiedAssetRow[] = [];
  const others: UnifiedAssetRow[] = [];

  for (const row of filtered.value) {
    if (row.deviceType === "firewall" || row.deviceType === "audit") {
      security.push(row);
    } else if (row.deviceType === "switch" || row.deviceType === "router" || row.deviceType === "wireless") {
      network.push(row);
    } else if (row.deviceType === "server") {
      servers.push(row);
    } else {
      others.push(row);
    }
  }

  const out: TreeSection[] = [
    { id: "security", label: "安全设备", items: security },
    { id: "network", label: "网络设备", items: network },
    { id: "servers", label: "服务器", items: servers },
  ];
  if (others.length) {
    out.push({ id: "others", label: "其他设备", items: others });
  }
  return out;
});

function toggleGroup(id: string): void {
  collapsedGroups.value = { ...collapsedGroups.value, [id]: !collapsedGroups.value[id] };
}

function isRowActive(row: UnifiedAssetRow): boolean {
  const cur = sessions.activeTab.value;
  if (!cur) return false;
  return cur.assetId === row.assetId || (Boolean(row.endpointId) && cur.endpointId === row.endpointId);
}

async function openDevice(row: UnifiedAssetRow): Promise<void> {
  const existing = sessions.tabs.value.find(
    (t) => t.assetId === row.assetId || (Boolean(row.endpointId) && t.endpointId === row.endpointId),
  );
  if (existing) {
    await sessions.activateTab(existing.id);
    return;
  }
  const st = uiStatus(row.target);
  await launchExternalClient({
    asset_id: row.assetId,
    endpoint_id: row.endpointId || undefined,
    check_id: row.target.check_id || undefined,
    target_key: row.rowKey.startsWith("ledger|") ? undefined : row.target.key,
    address: row.managementAddress || row.target.address,
    protocol: row.protocol,
    offline: st === "down" || st === "unknown" || st === "suppressed",
    deviceName: targetDisplayName(row.target),
    mode: "auto",
  });
}

function openSettings(): void {
  sessions.activateWorkbench();
  void router?.push("/settings");
}
</script>

<template>
  <!-- Collapsed thin rail with expand button (Ctrl+\) -->
  <aside
    v-if="sessions.deviceTreeCollapsed.value"
    class="tree-rail-collapsed"
    aria-label="已折叠设备树"
    data-test="session-device-tree-collapsed"
  >
    <button
      type="button"
      class="rail-expand-btn"
      title="展开设备树 (Ctrl+\)"
      aria-label="展开设备树"
      data-test="device-tree-expand-btn"
      @click="sessions.toggleDeviceTree(false)"
    >
      <PanelLeftOpen :size="16" aria-hidden="true" />
    </button>
    <button
      type="button"
      class="rail-expand-btn"
      title="新建会话 (Ctrl+K)"
      aria-label="新建会话"
      @click="emit('open-quick-search')"
    >
      <Plus :size="16" aria-hidden="true" />
    </button>
  </aside>

  <!-- Expanded Design 02 Session Device Tree Sidebar -->
  <aside
    v-else
    class="sidebar session-tree"
    aria-label="会话设备树"
    data-test="session-device-tree"
  >
    <div class="brand-row st-brand-row">
      <div class="brand-icon" aria-hidden="true">
        <svg viewBox="0 0 24 24" width="18" height="18" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round">
          <circle cx="12" cy="12" r="8" opacity="0.9" />
          <circle cx="12" cy="12" r="4" opacity="0.7" />
          <path d="M12 12l5.5-5.5" />
          <circle cx="12" cy="12" r="1.4" fill="currentColor" stroke="none" />
        </svg>
      </div>
      <div class="brand-copy">
        <div class="brand-name">网哨</div>
        <div class="brand-sub">网络监控工作台</div>
      </div>
      <button
        type="button"
        class="tree-collapse-btn"
        title="折叠左侧设备树 (Ctrl+\)"
        aria-label="折叠左侧设备树"
        data-test="device-tree-collapse-btn"
        @click="sessions.toggleDeviceTree(true)"
      >
        <PanelLeftClose :size="15" aria-hidden="true" />
      </button>
    </div>

    <div class="tree-search-wrap">
      <Search :size="13" class="ts-ico" aria-hidden="true" />
      <input
        v-model="search"
        type="search"
        class="tree-search-input"
        placeholder="搜索设备"
        aria-label="搜索会话设备"
        data-test="device-tree-search"
      />
    </div>

    <div class="tree-scroll">
      <!-- Favorites section -->
      <div class="tree-section">
        <button
          type="button"
          class="tree-group-head fav-head"
          @click="toggleGroup('favorites')"
        >
          <Star :size="14" class="fav-star" aria-hidden="true" />
          <span>我的收藏</span>
          <span class="tg-count num">{{ favoriteRows.length }}</span>
        </button>
        <div v-if="!collapsedGroups.favorites && favoriteRows.length" class="tree-items">
          <button
            v-for="row in favoriteRows"
            :key="`fav-${row.rowKey}`"
            type="button"
            class="tree-node"
            :class="{ active: isRowActive(row) }"
            :title="`${targetDisplayName(row.target)} (${row.managementAddress})`"
            @click="openDevice(row)"
          >
            <i class="node-dot" :class="`nd-${uiStatus(row.target)}`" aria-hidden="true" />
            <DeviceTypeIcon :kind="row.deviceType" variant="icon" class="node-ico" />
            <span class="node-name">{{ targetDisplayName(row.target) }}</span>
          </button>
        </div>
      </div>

      <!-- Categorized device groups -->
      <div v-for="sec in treeSections" :key="sec.id" class="tree-section">
        <button
          type="button"
          class="tree-group-head"
          :data-test="`tree-group-${sec.id}`"
          @click="toggleGroup(sec.id)"
        >
          <ChevronRight v-if="collapsedGroups[sec.id]" :size="13" class="tg-chev" aria-hidden="true" />
          <ChevronDown v-else :size="13" class="tg-chev" aria-hidden="true" />
          <Folder :size="14" class="tg-folder" aria-hidden="true" />
          <span>{{ sec.label }}</span>
          <span class="tg-count num">{{ sec.items.length }}</span>
        </button>

        <div v-if="!collapsedGroups[sec.id]" class="tree-items">
          <button
            v-for="row in sec.items"
            :key="row.rowKey"
            type="button"
            class="tree-node"
            :class="{ active: isRowActive(row) }"
            :title="`${targetDisplayName(row.target)} (${row.managementAddress})`"
            :data-test="`tree-node-${row.assetId}`"
            @click="openDevice(row)"
          >
            <i class="node-dot" :class="`nd-${uiStatus(row.target)}`" aria-hidden="true" />
            <DeviceTypeIcon :kind="row.deviceType" variant="icon" class="node-ico" />
            <span class="node-name">{{ targetDisplayName(row.target) }}</span>
          </button>
          <div v-if="!sec.items.length" class="tree-empty">暂无设备</div>
        </div>
      </div>
    </div>

    <div class="sidebar-divider" />
    <button
      type="button"
      class="nav-item"
      data-test="device-tree-new-session"
      @click="emit('open-quick-search')"
    >
      <span class="nav-item-left"><Plus :size="15" aria-hidden="true" /><span class="nav-label">新建会话</span></span>
    </button>
    <button
      type="button"
      class="nav-item"
      data-test="device-tree-settings"
      @click="openSettings"
    >
      <span class="nav-item-left"><Settings :size="15" aria-hidden="true" /><span class="nav-label">系统设置</span></span>
    </button>
  </aside>
</template>

<style scoped>
.tree-rail-collapsed {
  width: 34px;
  flex-shrink: 0;
  background: var(--sidebar-bg);
  border-right: 1px solid var(--line);
  display: flex;
  flex-direction: column;
  align-items: center;
  padding: 10px 0;
  gap: 8px;
}

.rail-expand-btn {
  width: 26px;
  height: 26px;
  border-radius: 6px;
  border: none;
  background: transparent;
  color: var(--ink-secondary);
  cursor: pointer;
  display: inline-flex;
  align-items: center;
  justify-content: center;
}
.rail-expand-btn:hover {
  background: var(--hover-bg-strong, rgba(0, 0, 0, 0.07));
  color: var(--ink);
}

.session-tree {
  padding: 12px 10px 10px;
}

.st-brand-row {
  padding: 2px 4px 10px;
  justify-content: space-between;
}

.brand-copy {
  flex: 1;
  min-width: 0;
}

.tree-collapse-btn {
  width: 24px;
  height: 24px;
  border-radius: 6px;
  border: none;
  background: transparent;
  color: var(--ink-secondary);
  cursor: pointer;
  display: inline-flex;
  align-items: center;
  justify-content: center;
  flex-shrink: 0;
}
.tree-collapse-btn:hover {
  background: var(--hover-bg-strong, rgba(0, 0, 0, 0.07));
  color: var(--ink);
}

.tree-search-wrap {
  position: relative;
  display: flex;
  align-items: center;
  margin-bottom: 10px;
}
.ts-ico {
  position: absolute;
  left: 9px;
  color: var(--ink-tertiary);
  pointer-events: none;
}
.tree-search-input {
  width: 100%;
  height: 30px;
  padding: 0 8px 0 28px;
  border-radius: 7px;
  border: 1px solid var(--line-strong);
  background: var(--surface);
  color: var(--ink);
  font: 12.5px var(--font-ui);
  outline: none;
}
.tree-search-input:focus {
  border-color: var(--accent);
}

.tree-scroll {
  flex: 1;
  min-height: 0;
  overflow-y: auto;
  display: flex;
  flex-direction: column;
  gap: 6px;
  padding-right: 2px;
}

.tree-section {
  display: flex;
  flex-direction: column;
  gap: 2px;
}

.tree-group-head {
  display: flex;
  align-items: center;
  gap: 6px;
  padding: 5px 6px;
  border-radius: 7px;
  border: none;
  background: transparent;
  color: var(--ink);
  font: 600 12.5px var(--font-ui);
  cursor: pointer;
  text-align: left;
}
.tree-group-head:hover {
  background: var(--hover-bg, rgba(0, 0, 0, 0.045));
}
.fav-star {
  color: #F59E0B;
  flex-shrink: 0;
}
.tg-chev, .tg-folder {
  color: var(--ink-secondary);
  flex-shrink: 0;
}
.tg-count {
  margin-left: auto;
  font-size: 11px;
  color: var(--ink-secondary);
}

.tree-items {
  display: flex;
  flex-direction: column;
  gap: 1px;
  padding-left: 8px;
}

.tree-node {
  display: flex;
  align-items: center;
  gap: 6px;
  padding: 6px 8px;
  border-radius: 7px;
  border: none;
  background: transparent;
  color: var(--ink);
  font: 12.5px var(--font-ui);
  cursor: pointer;
  text-align: left;
  min-width: 0;
}
.tree-node:hover {
  background: var(--hover-bg, rgba(0, 0, 0, 0.045));
}
.tree-node.active {
  background: var(--accent-soft);
  color: var(--accent);
  font-weight: 600;
}

.node-dot {
  width: 6px;
  height: 6px;
  border-radius: 50%;
  flex-shrink: 0;
  background: var(--ink-tertiary);
}
.nd-up { background: var(--ok); }
.nd-warn { background: var(--warn); }
.nd-down { background: var(--danger); }
.nd-suppressed { background: var(--suppressed); }

.node-ico {
  width: 18px !important;
  height: 18px !important;
  border-radius: 4px !important;
}

.node-name {
  flex: 1;
  min-width: 0;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}

.tree-empty {
  padding: 4px 10px;
  font-size: 12px;
  color: var(--ink-secondary);
}
</style>
