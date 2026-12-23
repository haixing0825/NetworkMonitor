<script setup lang="ts">
import { onMounted, ref } from "vue";
import { api, encodeKey } from "../../api/client";
import { showToast, toastError } from "../../composables/toast";
import { useMonitorStore } from "../../stores/monitor";
import type { MaintenanceWindow } from "../../types/monitor";
import { windowScope, windowTimes } from "../../utils/maintenance";
import NmButton from "../ui/NmButton.vue";
import NmDialog from "../ui/NmDialog.vue";
import NmSettingsGroup from "../ui/NmSettingsGroup.vue";
import NmSettingsRow from "../ui/NmSettingsRow.vue";
import MaintenanceWindowSheet from "./MaintenanceWindowSheet.vue";

const store = useMonitorStore();
const windows = ref<MaintenanceWindow[] | null>(null);
const problems = ref<string[]>([]);
const sheetOpen = ref(false);
const editing = ref<MaintenanceWindow | null>(null);
const deleting = ref<MaintenanceWindow | null>(null);
const deleteOpen = ref(false);
const busy = ref(false);

onMounted(async () => {
  try {
    const answer = await api.get<{ windows: MaintenanceWindow[]; problems: string[] }>("/maintenance-windows");
    windows.value = answer.windows;
    problems.value = answer.problems;
  } catch (e) {
    toastError(e, "读取维护窗口失败");
  }
});

function edit(w: MaintenanceWindow | null): void {
  editing.value = w;
  sheetOpen.value = true;
}
function askDelete(w: MaintenanceWindow): void {
  deleting.value = w;
  deleteOpen.value = true;
}
async function remove(): Promise<void> {
  busy.value = true;
  try {
    windows.value = (await api.delete<{ windows: MaintenanceWindow[] }>(`/maintenance-windows/${encodeKey(deleting.value!.id)}`)).windows;
    deleteOpen.value = false;
    showToast("维护窗口已删除");
    await store.fetchSnapshotOnce();
  } catch (e) {
    toastError(e, "删除维护窗口失败");
  } finally {
    busy.value = false;
  }
}
function state(w: MaintenanceWindow): string {
  return w.active ? (w.matched ? "维护中" : "无匹配设备") : w.next_start ? "未开始" : "已结束";
}
</script>

<template>
  <NmSettingsGroup title="维护窗口" footer="维护期间照常检测和记录，但不发告警。这里的修改立即生效，不需要点“保存设置”；已结束的窗口保留 30 天。">
    <NmSettingsRow title="计划内的割接、重启、停电" description="可按单设备、分组或全部设备设置，支持每天或每周重复。">
      <NmButton size="sm" data-test="add-window" @click="edit(null)">添加维护窗口</NmButton>
    </NmSettingsRow>
    <NmSettingsRow v-for="w in windows ?? []" :key="w.id" :title="windowScope(w)" :description="[windowTimes(w), w.note].filter(Boolean).join(' · ')" data-test="window">
      <span class="state" :class="{ active: w.active && w.matched }">{{ state(w) }}</span>
      <NmButton size="sm" @click="edit(w)">编辑</NmButton>
      <NmButton size="sm" variant="quiet" @click="askDelete(w)">删除</NmButton>
    </NmSettingsRow>
    <NmSettingsRow v-if="windows && !windows.length" title="暂无维护窗口" />
    <NmSettingsRow v-for="p in problems" :key="p" title="无法使用的维护窗口" :description="p" />
  </NmSettingsGroup>
  <MaintenanceWindowSheet v-model:open="sheetOpen" :edit="editing" @saved="(w) => (windows = w)" />
  <NmDialog v-model:open="deleteOpen" title="删除维护窗口" :description="deleting ? `删除「${windowScope(deleting)}」的维护窗口？${deleting.active ? '正在进行的维护会立即结束。' : ''}` : ''"
            confirm-text="删除" danger :busy="busy" @confirm="remove" />
</template>

<style scoped>
.state { font-size: 12.5px; color: var(--ink-secondary); }
.state.active { color: var(--accent); font-weight: 600; }
</style>
