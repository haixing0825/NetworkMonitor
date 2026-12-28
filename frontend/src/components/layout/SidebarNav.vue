<script setup lang="ts">
import { computed } from "vue";
import { RouterLink } from "vue-router";
import { Activity, ClipboardCheck, FileBarChart, LayoutDashboard, MonitorPlay, Network, Server, Settings, Wrench } from "lucide-vue-next";
import { isReadonlyMode } from "../../api/client";
import { useMonitorStore } from "../../stores/monitor";
import { uiStatus } from "../../utils/status";

const store = useMonitorStore();
const readonly = isReadonlyMode();
const downCount = computed(() => store.targets.filter((t) => uiStatus(t) === "down").length);

const items = computed(() => [
  { to: "/overview", label: "概览", icon: LayoutDashboard, badge: downCount.value || null, danger: true },
  { to: "/targets", label: "目标", icon: Server, badge: store.targets.length, danger: false },
  { to: "/topology", label: "拓扑", icon: Network, badge: null, danger: false },
  { to: "/noc", label: "大屏", icon: MonitorPlay, hint: "F11", badge: null, danger: false },
  ...(readonly ? [] : [
    { to: "/inspections", label: "自动巡检", icon: ClipboardCheck, badge: null, danger: false },
    { to: "/tools", label: "工具", icon: Wrench, badge: null, danger: false },
    { to: "/health", label: "平台健康", icon: Activity, badge: store.openPlatformEventCount || null, danger: true },
    { to: "/data", label: "数据与报告", icon: FileBarChart, badge: null, danger: false },
  ]),
]);

const hint = computed(() => {
  if (store.daemonExited) return { text: "网哨后台已退出", tone: "down" };
  if (store.connectionLost) return { text: "与后台连接中断 · 重连中", tone: "down" };
  if (store.paused) return { text: "监控已暂停", tone: "warn" };
  if (readonly) return { text: "局域网只读大屏", tone: "ok" };
  return { text: "后台运行中 · 纯内网离线", tone: "ok" };
});
const version = computed(() => (store.snapshot?.version ? `v${store.snapshot.version}` : ""));
</script>

<template>
  <aside class="sidebar" aria-label="主导航">
    <div class="brand-row">
      <div class="brand-icon" aria-hidden="true"><Network :size="17" /></div>
      <div>
        <div class="brand-name">网哨</div>
        <div class="brand-sub">{{ readonly ? "局域网只读视图" : "网络监控工作台" }}</div>
      </div>
    </div>
    <nav class="nav-list">
      <RouterLink v-for="item in items" :key="item.to" :to="item.to" custom v-slot="{ navigate, isActive }">
        <button class="nav-item" :class="{ active: isActive }" :aria-current="isActive ? 'page' : undefined" @click="navigate">
          <span class="nav-item-left"><component :is="item.icon" aria-hidden="true" />{{ item.label }}</span>
          <span v-if="item.badge" class="nav-count num" :class="{ danger: item.danger }">{{ item.badge }}</span>
          <span v-else-if="item.hint" class="nav-count">{{ item.hint }}</span>
        </button>
      </RouterLink>
    </nav>
    <div class="sidebar-spacer" />
    <template v-if="!readonly">
      <div class="sidebar-divider" />
      <RouterLink to="/settings" custom v-slot="{ navigate, isActive }">
        <button class="nav-item" :class="{ active: isActive }" @click="navigate">
          <span class="nav-item-left"><Settings aria-hidden="true" />设置</span>
          <span class="nav-count">{{ version }}</span>
        </button>
      </RouterLink>
    </template>
    <div class="local-hint" role="status">
      <i :class="`hint-${hint.tone}`" aria-hidden="true" />
      <span>{{ hint.text }}</span>
    </div>
  </aside>
</template>

<style scoped>
.local-hint i { width: 6px; height: 6px; display: inline-block; flex-shrink: 0; }
.hint-ok { border-radius: 50%; background: var(--ok); }
.hint-warn { width: 0 !important; height: 0 !important; border-left: 4px solid transparent; border-right: 4px solid transparent; border-bottom: 7px solid var(--warn); }
.hint-down { border-radius: 1.5px; background: var(--danger); }
</style>
