<script setup lang="ts">
import { DropdownMenuContent, DropdownMenuItem, DropdownMenuPortal, DropdownMenuRoot, DropdownMenuSeparator, DropdownMenuTrigger } from "reka-ui";
import type { TargetRow } from "../../types/monitor";

export type RowAction =
  | "detail" | "edit" | "duplicate" | "replace" | "mute30" | "mute120" | "maintenance" | "unmute"
  | "ping" | "traceroute" | "ssh" | "rdp" | "browser" | "delete";

defineProps<{ row: TargetRow }>();
const open = defineModel<boolean>("open", { default: false });
const emit = defineEmits<{ action: [action: RowAction] }>();
</script>

<template>
  <DropdownMenuRoot v-model:open="open" :modal="false">
    <DropdownMenuTrigger class="row-more-btn" :aria-label="`${row.name} 的更多操作`" @click.stop>⋯</DropdownMenuTrigger>
    <DropdownMenuPortal>
      <DropdownMenuContent class="nm-menu" align="end" :side-offset="4" @click.stop>
        <DropdownMenuItem class="nm-menu-item" @select="emit('action', 'detail')">查看详情</DropdownMenuItem>
        <DropdownMenuItem class="nm-menu-item" @select="emit('action', 'edit')">编辑目标</DropdownMenuItem>
        <DropdownMenuItem class="nm-menu-item" @select="emit('action', 'duplicate')">复制目标</DropdownMenuItem>
        <DropdownMenuItem class="nm-menu-item" @select="emit('action', 'replace')">更换硬件…</DropdownMenuItem>
        <DropdownMenuSeparator class="nm-menu-sep" />
        <template v-if="row.muted">
          <DropdownMenuItem class="nm-menu-item" @select="emit('action', 'unmute')">取消静默</DropdownMenuItem>
        </template>
        <template v-else>
          <DropdownMenuItem class="nm-menu-item" @select="emit('action', 'mute30')">静默 30 分钟</DropdownMenuItem>
          <DropdownMenuItem class="nm-menu-item" @select="emit('action', 'mute120')">静默 2 小时</DropdownMenuItem>
        </template>
        <DropdownMenuItem class="nm-menu-item" @select="emit('action', 'maintenance')">添加维护窗口…</DropdownMenuItem>
        <DropdownMenuSeparator class="nm-menu-sep" />
        <DropdownMenuItem class="nm-menu-item" @select="emit('action', 'ping')">持续 Ping</DropdownMenuItem>
        <DropdownMenuItem class="nm-menu-item" @select="emit('action', 'traceroute')">路由追踪</DropdownMenuItem>
        <DropdownMenuItem class="nm-menu-item" @select="emit('action', 'ssh')">SSH 连接</DropdownMenuItem>
        <DropdownMenuItem class="nm-menu-item" @select="emit('action', 'rdp')">远程桌面</DropdownMenuItem>
        <DropdownMenuItem v-if="row.check_type === 'http'" class="nm-menu-item" @select="emit('action', 'browser')">浏览器打开</DropdownMenuItem>
        <DropdownMenuSeparator class="nm-menu-sep" />
        <DropdownMenuItem class="nm-menu-item danger" @select="emit('action', 'delete')">删除目标…</DropdownMenuItem>
      </DropdownMenuContent>
    </DropdownMenuPortal>
  </DropdownMenuRoot>
</template>

<style>
.nm-menu {
  min-width: 168px; padding: 5px; z-index: 70; background: var(--surface); color: var(--ink);
  border: 1px solid var(--line-strong); border-radius: 10px; box-shadow: 0 10px 30px rgba(0, 0, 0, 0.14);
}
.nm-menu-item { padding: 6px 10px; border-radius: 6px; font-size: 13px; cursor: pointer; outline: none; user-select: none; }
.nm-menu-item[data-highlighted] { background: var(--accent); color: #FFFFFF; }
.nm-menu-item.danger { color: var(--danger); }
.nm-menu-item.danger[data-highlighted] { background: var(--danger); color: #FFFFFF; }
.nm-menu-sep { height: 1px; background: var(--line); margin: 4px 2px; }
</style>
