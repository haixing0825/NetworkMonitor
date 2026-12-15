<script setup lang="ts">
import { computed } from "vue";
import { isReadonlyMode } from "../../api/client";
import { toastError } from "../../composables/toast";
import { useMonitorStore } from "../../stores/monitor";
import { formatCheckTime } from "../../utils/status";
import NmButton from "../ui/NmButton.vue";

const store = useMonitorStore();
const readonly = isReadonlyMode();

// One banner at a time, most severe first (spec §7.6).
const banner = computed(() => {
  if (store.daemonExited) return { cls: "disconnected", text: "网哨后台已退出，此窗口不再更新。请从开始菜单或桌面快捷方式重新启动。", resume: false };
  if (store.superseded) return { cls: "disconnected", text: "网哨已在新窗口中打开，此窗口不再更新，可以关闭。", resume: false };
  if (store.connectionLost) return { cls: "disconnected", text: "与本机后台的连接已中断，正在自动重连（期间每 5 秒刷新一次）。画面已置灰，请勿以此判断设备状态。", resume: false };
  if (store.paused) {
    const at = store.snapshot?.paused_at ? `已于 ${formatCheckTime(store.snapshot.paused_at)} ` : "";
    return { cls: "paused", text: `监控${at}暂停 — 暂停期间不发起检测与告警（定时交换机备份已同步挂起）。`, resume: !readonly };
  }
  if (store.dataExpired) return { cls: "expired", text: "超过 3 个检测周期没有新的检测结果，数据可能已过期。", resume: false };
  return null;
});

function resume(): void {
  store.resumeMonitoring().catch((e) => toastError(e, "恢复监控失败"));
}
</script>

<template>
  <div v-if="banner" class="state-banner" :class="banner.cls" role="alert">
    <span>{{ banner.text }}</span>
    <NmButton v-if="banner.resume" size="sm" @click="resume">恢复监控</NmButton>
  </div>
</template>
