<script setup lang="ts">
import { computed } from "vue";
import { Columns2, LayoutGrid, Plus, Terminal, X } from "lucide-vue-next";
import { useSessions, type SessionTab } from "../../composables/sessions";
import { useMonitorStore } from "../../stores/monitor";
import { uiStatus } from "../../utils/status";
import DeviceTypeIcon from "../targets/DeviceTypeIcon.vue";

const emit = defineEmits<{ "open-quick-search": [] }>();
const sessions = useSessions();
const store = useMonitorStore();

const faultCount = computed(() => {
  const down = store.targets.filter((t) => uiStatus(t) === "down").length;
  return store.activeAlertCount || down;
});

function statusClass(tab: SessionTab): string {
  switch (tab.status) {
    case "connecting":
      return "st-connecting";
    case "ready":
      return "st-ready";
    case "suspended":
      return "st-suspended";
    case "tofu":
      return "st-warn";
    case "auth_failed":
    case "error":
      return "st-error";
    default:
      return "st-idle";
  }
}

function statusTitle(tab: SessionTab): string {
  switch (tab.status) {
    case "connecting":
      return "连接中";
    case "ready":
      return "已连接";
    case "suspended":
      return "已挂起";
    case "tofu":
      return "等待证书/主机密钥确认";
    case "auth_failed":
      return "认证失败";
    case "error":
      return "连接异常";
    default:
      return "已关闭";
  }
}

function isSplitMember(tabId: string): boolean {
  if (!sessions.splitEnabled.value) return false;
  return sessions.splitLeftTabId.value === tabId || sessions.splitRightTabId.value === tabId;
}
</script>

<template>
  <!-- Top 38px multi-tab shell bar: native OS titlebar preserved, ZERO custom macOS/Win window buttons -->
  <div
    v-if="sessions.showTabShell.value"
    class="session-tabbar"
    role="tablist"
    aria-label="工作台与设备会话标签"
    data-test="session-tabbar"
  >
    <!-- Pinned Workbench Tab -->
    <button
      type="button"
      role="tab"
      class="st-tab st-pinned"
      :class="{ active: sessions.activeTabId.value === null }"
      :aria-selected="sessions.activeTabId.value === null"
      data-test="tab-workbench"
      @click="sessions.activateWorkbench()"
    >
      <LayoutGrid :size="14" class="st-wb-ico" aria-hidden="true" />
      <span class="st-label">工作台</span>
      <span
        v-if="faultCount > 0"
        class="st-fault-badge num"
        :title="`当前 ${faultCount} 项活跃故障`"
        data-test="workbench-fault-badge"
      >
        {{ faultCount > 99 ? "99+" : faultCount }}
      </span>
    </button>

    <!-- Horizontally scrollable dynamic Web / SSH device tabs -->
    <div class="st-scroll" data-test="session-tabs-scroll">
      <div
        v-for="tab in sessions.tabs.value"
        :key="tab.id"
        role="tab"
        tabindex="0"
        class="st-tab st-device-tab"
        :class="{
          active: sessions.activeTabId.value === tab.id,
          'split-member': isSplitMember(tab.id),
        }"
        :aria-selected="sessions.activeTabId.value === tab.id"
        :title="`${tab.title} (${tab.url}) · ${statusTitle(tab)}`"
        :data-test="`session-tab-${tab.id}`"
        @click="sessions.activateTab(tab.id)"
        @keydown.enter.prevent="sessions.activateTab(tab.id)"
        @auxclick.middle.prevent="sessions.requestCloseTab(tab.id)"
      >
        <span class="st-ico-wrap" aria-hidden="true">
          <span v-if="tab.kind === 'ssh'" class="st-ssh-badge">
            <Terminal :size="11" />
          </span>
          <DeviceTypeIcon v-else :kind="tab.deviceType" variant="icon" class="st-dev-ico" />
        </span>

        <i class="st-status-dot" :class="statusClass(tab)" :title="statusTitle(tab)" aria-hidden="true" />

        <span class="st-label">{{ tab.title }}</span>

        <Columns2
          v-if="isSplitMember(tab.id)"
          :size="11"
          class="st-split-mark"
          title="当前处于分屏对比"
          aria-hidden="true"
        />

        <button
          type="button"
          class="st-close"
          :aria-label="`关闭 ${tab.title}`"
          :data-test="`close-tab-${tab.id}`"
          @click.stop="sessions.requestCloseTab(tab.id)"
        >
          <X :size="12" aria-hidden="true" />
        </button>
      </div>
    </div>

    <!-- New session '+' button (opens Ctrl+K quick launch modal) -->
    <button
      type="button"
      class="st-add-btn"
      title="新建设备会话 (Ctrl+K)"
      aria-label="新建设备会话"
      data-test="tabbar-new-session"
      @click="emit('open-quick-search')"
    >
      <Plus :size="15" aria-hidden="true" />
    </button>
  </div>
</template>

<style scoped>
.session-tabbar {
  height: 38px;
  min-height: 38px;
  max-height: 38px;
  flex-shrink: 0;
  display: flex;
  align-items: flex-end;
  gap: 2px;
  padding: 4px 10px 0 8px;
  background: var(--tabbar-bg, #E8EBF0);
  border-bottom: 1px solid var(--line-strong);
  user-select: none;
  overflow: hidden;
  z-index: 25;
}

.st-scroll {
  display: flex;
  align-items: flex-end;
  gap: 2px;
  min-width: 0;
  max-width: calc(100% - 148px);
  overflow-x: auto;
  overflow-y: hidden;
  scrollbar-width: none;
}
.st-scroll::-webkit-scrollbar {
  display: none;
}

.st-tab {
  height: 33px;
  display: inline-flex;
  align-items: center;
  gap: 6px;
  padding: 0 10px;
  border: 1px solid transparent;
  border-bottom: none;
  border-radius: 8px 8px 0 0;
  background: transparent;
  color: var(--ink-secondary);
  font: 500 12.5px/1 var(--font-ui);
  cursor: pointer;
  flex-shrink: 0;
  transition: background 0.12s ease, color 0.12s ease;
  position: relative;
}

.st-tab:hover {
  background: var(--tab-hover-bg, rgba(255, 255, 255, 0.56));
  color: var(--ink);
}

.st-tab.active {
  background: var(--tab-active-bg, var(--surface));
  color: var(--ink);
  font-weight: 600;
  border-color: var(--line);
  box-shadow: 0 -1px 4px rgba(0, 0, 0, 0.04);
}
.st-tab.active::after {
  content: "";
  position: absolute;
  left: 0;
  right: 0;
  bottom: -1px;
  height: 2px;
  background: var(--tab-active-bg, var(--surface));
}

.st-pinned {
  min-width: 88px;
  padding: 0 12px;
}

.st-wb-ico {
  color: var(--accent);
  flex-shrink: 0;
}

.st-fault-badge {
  min-width: 16px;
  height: 16px;
  padding: 0 5px;
  border-radius: 99px;
  background: var(--danger);
  color: #fff;
  font-size: 11px;
  font-weight: 700;
  line-height: 16px;
  text-align: center;
  flex-shrink: 0;
}

.st-device-tab {
  min-width: 112px;
  max-width: 204px;
  padding: 0 6px 0 9px;
}

.st-device-tab.split-member:not(.active) {
  background: var(--accent-soft);
  color: var(--ink);
}

.st-ico-wrap {
  display: inline-flex;
  align-items: center;
  justify-content: center;
  flex-shrink: 0;
}

.st-dev-ico {
  width: 18px !important;
  height: 18px !important;
  border-radius: 4px !important;
}

.st-ssh-badge {
  width: 18px;
  height: 18px;
  border-radius: 4px;
  background: #1B6EF3;
  color: #fff;
  display: inline-flex;
  align-items: center;
  justify-content: center;
}

.st-status-dot {
  width: 6px;
  height: 6px;
  border-radius: 50%;
  flex-shrink: 0;
}
.st-ready { background: var(--ok); }
.st-connecting { background: var(--accent); animation: st-pulse 1.2s ease-in-out infinite; }
.st-suspended { background: var(--warn); }
.st-warn { background: #F59E0B; }
.st-error { background: var(--danger); }
.st-idle { background: var(--ink-tertiary); }

@keyframes st-pulse {
  0%, 100% { opacity: 1; }
  50% { opacity: 0.35; }
}

.st-label {
  flex: 1;
  min-width: 0;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
  text-align: left;
}

.st-split-mark {
  color: var(--accent);
  flex-shrink: 0;
}

.st-close {
  width: 18px;
  height: 18px;
  border-radius: 5px;
  border: none;
  background: transparent;
  color: var(--ink-secondary);
  cursor: pointer;
  display: inline-flex;
  align-items: center;
  justify-content: center;
  flex-shrink: 0;
  padding: 0;
}
.st-close:hover {
  background: var(--hover-bg-strong, rgba(0, 0, 0, 0.1));
  color: var(--ink);
}

.st-add-btn {
  width: 28px;
  height: 28px;
  margin: 0 0 4px 4px;
  border-radius: 7px;
  border: none;
  background: transparent;
  color: var(--ink-secondary);
  cursor: pointer;
  display: inline-flex;
  align-items: center;
  justify-content: center;
  flex-shrink: 0;
}
.st-add-btn:hover {
  background: var(--hover-bg-strong, rgba(0, 0, 0, 0.08));
  color: var(--ink);
}
</style>
