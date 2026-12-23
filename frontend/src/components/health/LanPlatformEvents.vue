<script setup lang="ts">
// The LAN page has no health page: here is what the monitor cannot check at the moment.
import { onMounted, onUnmounted, ref } from "vue";
import { api } from "../../api/client";
import { formatCheckTime } from "../../utils/status";
import NmSettingsGroup from "../ui/NmSettingsGroup.vue";
import NmSettingsRow from "../ui/NmSettingsRow.vue";

interface Row { title: string; affected: string[]; opened_at: string | null; closed_at: string | null }
const POLL_MS = 30_000;
const open = ref<Row[]>([]);
let timer: ReturnType<typeof setInterval> | null = null;

async function load(): Promise<void> {
  try {
    open.value = (await api.get<{ open: Row[] }>("/platform-events")).open;
  } catch { /* the state banner tells when the connection is lost */ }
}
onMounted(() => { void load(); timer = setInterval(() => { void load(); }, POLL_MS); });
onUnmounted(() => { if (timer) clearInterval(timer); });
</script>

<template>
  <NmSettingsGroup v-if="open.length" title="平台事件" footer="监控平台自身无法采集，不代表设备故障。" data-test="platform-events">
    <NmSettingsRow v-for="e in open" :key="`${e.title}-${e.opened_at}`" :title="e.title" :description="e.affected.join('、')">
      <span class="since num">自 {{ formatCheckTime(e.opened_at) }}</span>
    </NmSettingsRow>
  </NmSettingsGroup>
</template>

<style scoped>
.since { font-size: 12.5px; color: var(--ink-secondary); }
</style>
