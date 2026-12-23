<script setup lang="ts">
import { ref, watch } from "vue";
import { api } from "../../api/client";
import type { NotificationRow } from "../../types/monitor";
import { formatCheckTime } from "../../utils/status";
import NmSegmented from "../ui/NmSegmented.vue";
import NmSettingsGroup from "../ui/NmSettingsGroup.vue";
import NmSettingsRow from "../ui/NmSettingsRow.vue";

/** Loads again whenever `refresh` changes. */
const props = defineProps<{ refresh: unknown }>();
const rows = ref<NotificationRow[]>([]);
const error = ref("");
const shown = ref("all");

async function load(): Promise<void> {
  const which = shown.value;
  try {
    const answer = await api.get<{ notifications: NotificationRow[] }>("/notifications", { failed_only: which === "failed", limit: 50 });
    if (which !== shown.value) return; // the filter changed while the answer was on its way
    rows.value = answer.notifications;
    error.value = "";
  } catch (e) {
    error.value = e instanceof Error ? e.message : String(e);
  }
}
watch([() => props.refresh, shown], load, { immediate: true });
</script>

<template>
  <NmSettingsGroup title="通知记录" footer="每条消息在每个渠道各记一行，保留时间与历史数据相同。">
    <NmSettingsRow title="最近 50 条">
      <NmSegmented v-model="shown" label="通知记录筛选" :options="[{ value: 'all', label: '全部' }, { value: 'failed', label: '仅失败' }]" />
    </NmSettingsRow>
    <NmSettingsRow v-if="error" title="读取通知记录失败" :description="error" />
    <NmSettingsRow v-for="n in rows" :key="n.id" :title="n.subject || n.kind_label" data-test="notification"
                   :description="[formatCheckTime(n.sent_at), n.channel, n.kind_label, n.error].filter(Boolean).join(' · ')">
      <span class="result" :class="{ bad: !n.ok }">{{ n.ok ? "已发送" : "失败" }}</span>
    </NmSettingsRow>
    <NmSettingsRow v-if="!rows.length && !error" :title="shown === 'failed' ? '没有失败记录' : '暂无通知记录'" />
  </NmSettingsGroup>
</template>

<style scoped>
.result { font-size: 12.5px; color: var(--ink-secondary); }
.result.bad { color: var(--danger); }
</style>
