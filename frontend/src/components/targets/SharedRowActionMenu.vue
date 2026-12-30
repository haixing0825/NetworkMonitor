<script setup lang="ts">
import { computed, nextTick, onBeforeUnmount, onMounted, ref, watch } from "vue";
import { useOverlayRegistration } from "../../composables/overlayBus";
import type { TargetRow } from "../../types/monitor";

export type SharedRowAction =
  | "detail"
  | "credentials"
  | "endpoints"
  | "launch"
  | "launch-external"
  | "edit"
  | "duplicate"
  | "replace"
  | "mute30"
  | "mute120"
  | "maintenance"
  | "unmute"
  | "ping"
  | "traceroute"
  | "ssh"
  | "rdp"
  | "browser"
  | "delete";

const props = defineProps<{
  row: TargetRow | null;
  x: number;
  y: number;
}>();

const open = defineModel<boolean>("open", { default: false });
useOverlayRegistration(open, "shared-row-menu");
const emit = defineEmits<{ action: [row: TargetRow, action: SharedRowAction] }>();

const FALLBACK_MENU_H = 520;
const menuRef = ref<HTMLElement | null>(null);
const measuredH = ref(0);
const resizeTick = ref(0);

watch(
  [open, () => props.row?.key, () => props.x, () => props.y],
  async ([isOpen]) => {
    if (!isOpen) {
      measuredH.value = 0;
      return;
    }
    await nextTick();
    const el = menuRef.value;
    if (el) {
      const rectH = typeof el.getBoundingClientRect === "function" ? el.getBoundingClientRect().height : 0;
      const h = Math.max(rectH, el.offsetHeight || 0, el.scrollHeight || 0);
      if (h > 0) measuredH.value = Math.ceil(h);
    }
  },
  { flush: "post" },
);

const menuStyle = computed(() => {
  void resizeTick.value;
  const vw = typeof window !== "undefined" ? window.innerWidth : 1280;
  const vh = typeof window !== "undefined" ? window.innerHeight : 720;
  const menuW = 188;
  const maxAvailableH = Math.max(120, vh - 16);
  const actualH = Math.min(measuredH.value > 0 ? measuredH.value : FALLBACK_MENU_H, maxAvailableH);
  const left = Math.max(8, Math.min(props.x - menuW, vw - menuW - 8));
  const top = Math.max(8, Math.min(props.y, vh - actualH - 8));
  return { left: `${left}px`, top: `${top}px` };
});

function pick(action: SharedRowAction): void {
  const current = props.row;
  open.value = false;
  if (current) emit("action", current, action);
}

function onGlobalClick(): void {
  if (open.value) open.value = false;
}

function onGlobalKeydown(e: KeyboardEvent): void {
  if (e.key === "Escape" && open.value) open.value = false;
}

function onWindowResize(): void {
  if (open.value) resizeTick.value++;
}

onMounted(() => {
  window.addEventListener("click", onGlobalClick);
  window.addEventListener("keydown", onGlobalKeydown);
  window.addEventListener("resize", onWindowResize);
});
onBeforeUnmount(() => {
  window.removeEventListener("click", onGlobalClick);
  window.removeEventListener("keydown", onGlobalKeydown);
  window.removeEventListener("resize", onWindowResize);
});
</script>

<template>
  <Teleport to="body">
    <div
      v-if="open && row"
      ref="menuRef"
      class="shared-menu"
      role="menu"
      :aria-label="`${row.name} 的操作菜单`"
      :style="menuStyle"
      data-test="shared-row-menu"
      @click.stop
    >
      <button type="button" class="sm-item" role="menuitem" @click="pick('launch')">一键登录</button>
      <button type="button" class="sm-item" role="menuitem" @click="pick('launch-external')">外部打开</button>
      <button type="button" class="sm-item" role="menuitem" @click="pick('credentials')">管理双密码凭据</button>
      <button type="button" class="sm-item" role="menuitem" data-test="menu-edit-endpoints" @click="pick('endpoints')">配置登录入口</button>
      <div class="sm-sep" role="separator" />
      <button type="button" class="sm-item" role="menuitem" @click="pick('detail')">查看监控详情</button>
      <button type="button" class="sm-item" role="menuitem" @click="pick('edit')">编辑设备</button>
      <button type="button" class="sm-item" role="menuitem" @click="pick('duplicate')">复制设备</button>
      <button type="button" class="sm-item" role="menuitem" @click="pick('replace')">更换硬件…</button>
      <div class="sm-sep" role="separator" />
      <template v-if="row.muted">
        <button type="button" class="sm-item" role="menuitem" @click="pick('unmute')">取消静默</button>
      </template>
      <template v-else>
        <button type="button" class="sm-item" role="menuitem" @click="pick('mute30')">静默 30 分钟</button>
        <button type="button" class="sm-item" role="menuitem" @click="pick('mute120')">静默 2 小时</button>
      </template>
      <button type="button" class="sm-item" role="menuitem" @click="pick('maintenance')">添加维护窗口…</button>
      <div class="sm-sep" role="separator" />
      <button type="button" class="sm-item" role="menuitem" @click="pick('ping')">持续 Ping</button>
      <button type="button" class="sm-item" role="menuitem" @click="pick('traceroute')">路由追踪</button>
      <button type="button" class="sm-item" role="menuitem" @click="pick('ssh')">SSH 连接</button>
      <button type="button" class="sm-item" role="menuitem" @click="pick('rdp')">远程桌面</button>
      <button v-if="row.check_type === 'http'" type="button" class="sm-item" role="menuitem" @click="pick('browser')">浏览器打开</button>
      <div class="sm-sep" role="separator" />
      <button type="button" class="sm-item danger" role="menuitem" @click="pick('delete')">删除设备…</button>
    </div>
  </Teleport>
</template>

<style scoped>
.shared-menu {
  position: fixed;
  z-index: 80;
  width: 188px;
  max-height: calc(100vh - 16px);
  overflow-y: auto;
  padding: 5px;
  background: var(--surface);
  color: var(--ink);
  border: 1px solid var(--line-strong);
  border-radius: 10px;
  box-shadow: 0 12px 32px rgba(0, 0, 0, 0.16);
  display: flex;
  flex-direction: column;
}
.sm-item {
  width: 100%;
  text-align: left;
  border: none;
  background: transparent;
  color: inherit;
  font: 13px/1.35 var(--font-ui);
  padding: 6px 10px;
  border-radius: 6px;
  cursor: pointer;
}
.sm-item:hover, .sm-item:focus-visible {
  background: var(--accent);
  color: #FFFFFF;
  outline: none;
}
.sm-item.danger { color: var(--danger); }
.sm-item.danger:hover, .sm-item.danger:focus-visible {
  background: var(--danger);
  color: #FFFFFF;
}
.sm-sep { height: 1px; background: var(--line); margin: 4px 2px; }
</style>
