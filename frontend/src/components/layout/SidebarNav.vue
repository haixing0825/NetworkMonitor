<script setup lang="ts">
import { computed } from "vue";
import { RouterLink, useRoute, useRouter } from "vue-router";
import { Bell, ClipboardCheck, FileBarChart, LayoutDashboard, MonitorPlay, Network, Server, Settings } from "lucide-vue-next";
import { isReadonlyMode } from "../../api/client";
import { useLedgerAssets } from "../../composables/ledger";
import { useMonitorStore } from "../../stores/monitor";
import { uiStatus } from "../../utils/status";

const store = useMonitorStore();
const ledger = useLedgerAssets();
const route = useRoute();
const router = useRouter();
const readonly = isReadonlyMode();
const downCount = computed(() => store.targets.filter((t) => uiStatus(t) === "down").length);
const alertBadge = computed(() => store.activeAlertCount || downCount.value || null);
const healthWarningCount = computed(() => store.healthWarningCount);
const assetBadge = computed(() => {
  if (readonly) return store.targets.length || null;
  if (ledger.total.value > 0) return ledger.total.value;
  return store.targets.length || null;
});

/**
 * Q10=A: 7 primary items in local workbench:
 * 1. 概览  2. 设备资产  3. 监控拓扑  4. 告警中心  5. 运维报告  6. SNMP 巡检  7. 系统设置 (bottom)
 * Platform health (/health) lives in the bottom "监控运行中" status pill.
 */
const items = computed(() =>
  readonly
    ? [
        { to: "/overview", label: "概览", icon: LayoutDashboard, badge: downCount.value || null, danger: true },
        { to: "/targets", label: "设备资产", icon: Server, badge: store.targets.length || null, danger: false },
        { to: "/topology", label: "监控拓扑", icon: Network, badge: null, danger: false },
        { to: "/noc", label: "监控大屏", icon: MonitorPlay, hint: "F11", badge: null, danger: false },
      ]
    : [
        { to: "/overview", label: "概览", icon: LayoutDashboard, badge: downCount.value || null, danger: true },
        { to: "/targets", label: "设备资产", icon: Server, badge: assetBadge.value, danger: false },
        { to: "/topology", label: "监控拓扑", icon: Network, badge: null, danger: false },
        { to: "/alerts", label: "告警中心", icon: Bell, badge: alertBadge.value, danger: true },
        { to: "/data", label: "运维报告", icon: FileBarChart, badge: null, danger: false },
        { to: "/inspections", label: "SNMP 巡检", icon: ClipboardCheck, badge: null, danger: false },
      ],
);

const hint = computed(() => {
  if (store.daemonExited) return { text: "网哨后台已退出", tone: "down" };
  if (store.connectionLost) return { text: "连接中断 · 重连中", tone: "down" };
  if (store.paused) return { text: "监控已暂停", tone: "warn" };
  if (readonly) return { text: "局域网只读大屏", tone: "ok" };
  return { text: "监控运行中", tone: "ok" };
});

const healthActive = computed(() => route.path === "/health");
const version = computed(() => (store.snapshot?.version ? `v${store.snapshot.version}` : ""));

function openHealth(): void {
  if (readonly) return;
  void router.push("/health");
}
</script>

<template>
  <aside class="sidebar" aria-label="主导航">
    <div class="brand-row">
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
        <div class="brand-sub">{{ readonly ? "局域网只读视图" : "网络监控工作台" }}</div>
      </div>
    </div>

    <nav class="nav-list">
      <RouterLink v-for="item in items" :key="item.to" :to="item.to" custom v-slot="{ navigate, isActive }">
        <button type="button" class="nav-item" :class="{ active: isActive }" :aria-current="isActive ? 'page' : undefined" @click="navigate">
          <span class="nav-item-left"><component :is="item.icon" aria-hidden="true" /><span class="nav-label">{{ item.label }}</span></span>
          <span v-if="item.badge" class="nav-count num" :class="{ danger: item.danger }">{{ item.badge }}</span>
          <span v-else-if="item.hint" class="nav-count">{{ item.hint }}</span>
        </button>
      </RouterLink>
    </nav>

    <div class="sidebar-spacer" />

    <template v-if="!readonly">
      <div class="sidebar-divider" />
      <RouterLink to="/settings" custom v-slot="{ navigate, isActive }">
        <button type="button" class="nav-item" :class="{ active: isActive }" :aria-current="isActive ? 'page' : undefined" @click="navigate">
          <span class="nav-item-left"><Settings aria-hidden="true" /><span class="nav-label">系统设置</span></span>
          <span class="nav-count">{{ version }}</span>
        </button>
      </RouterLink>
      <button
        type="button"
        class="local-hint health-entry"
        :class="{ active: healthActive, 'has-warning': healthWarningCount > 0 }"
        :aria-current="healthActive ? 'page' : undefined"
        :aria-label="`平台健康：${hint.text}${healthWarningCount > 0 ? `，${healthWarningCount} 项待关注` : ''}`"
        title="点击查看平台健康状态与存量含账号 URL 提醒"
        data-test="sidebar-health-entry"
        @click="openHealth"
      >
        <span class="health-left">
          <i :class="`hint-${hint.tone}`" aria-hidden="true" />
          <span class="health-text">{{ hint.text }}</span>
        </span>
        <span v-if="healthWarningCount > 0" class="nav-count danger num" data-test="health-warning-badge">
          {{ healthWarningCount }}
        </span>
      </button>
    </template>
    <div v-else class="local-hint" role="status">
      <i :class="`hint-${hint.tone}`" aria-hidden="true" />
      <span>{{ hint.text }}</span>
    </div>
  </aside>
</template>

<style scoped>
.brand-copy { min-width: 0; }
.nav-item-left { min-width: 0; }
.nav-label { overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
.local-hint i { width: 7px; height: 7px; display: inline-block; flex-shrink: 0; }
.hint-ok { border-radius: 50%; background: var(--ok); }
.hint-warn { width: 0 !important; height: 0 !important; border-left: 4px solid transparent; border-right: 4px solid transparent; border-bottom: 7px solid var(--warn); }
.hint-down { border-radius: 1.5px; background: var(--danger); }

.health-entry {
  width: 100%;
  margin-top: 4px;
  padding: 7px 10px;
  border-radius: 8px;
  border: none;
  background: transparent;
  font-family: inherit;
  cursor: pointer;
  justify-content: space-between;
  transition: background 0.12s ease, color 0.12s ease;
}
.health-entry:hover { background: rgba(0, 0, 0, 0.045); color: var(--ink); }
.health-entry.active { background: var(--accent-soft); color: var(--accent); font-weight: 600; }
.health-left { display: inline-flex; align-items: center; gap: 7px; min-width: 0; }
.health-text { overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
.health-entry.has-warning .hint-ok { background: var(--danger); box-shadow: 0 0 0 3px rgba(215, 0, 21, 0.16); }
</style>
