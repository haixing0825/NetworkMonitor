<script setup lang="ts">
import { computed, ref } from "vue";
import { useRouter } from "vue-router";
import { Search, Volume2, VolumeX } from "lucide-vue-next";
import { api, isReadonlyMode } from "../../api/client";
import { useInspection } from "../../composables/inspection";
import { showToast, toastError } from "../../composables/toast";
import { useMonitorStore } from "../../stores/monitor";
import { formatClock, sentinelSummary } from "../../utils/status";
import NmButton from "../ui/NmButton.vue";
import NmSwitch from "../ui/NmSwitch.vue";

const emit = defineEmits<{ "open-quick-search": [] }>();
const store = useMonitorStore();
const router = useRouter();
const readonly = isReadonlyMode();
const inspection = useInspection();
const checking = ref(false);

const PILL = {
  down: { cls: "has-fault", shape: "square" },
  warn: { cls: "paused", shape: "tri" },
  paused: { cls: "paused", shape: "tri" },
  ok: { cls: "all-ok", shape: "dot" },
  unknown: { cls: "", shape: "ring" },
} as const;
const pill = computed(() => {
  const summary = sentinelSummary(store.targets, store.paused);
  return { ...PILL[summary.tone], text: summary.text };
});

const timeText = computed(() => {
  const at = formatClock(store.lastUpdatedAt);
  if (store.daemonExited) return `最后更新于 ${at}（后台已退出）`;
  if (store.connectionLost) return `最后更新于 ${at}（连接中断）`;
  if (store.paused) return `最后更新于 ${at}（已暂停）`;
  if (store.dataExpired) return `最后更新于 ${at}（数据过期）`;
  return `更新于 ${at}`;
});

const soundOn = computed(() => store.settings.desktop_alert_sound_enabled !== false);
const monitorOn = computed({
  get: () => !store.paused,
  set: (on: boolean) => {
    const action = on ? store.resumeMonitoring() : store.pauseMonitoring();
    action.then(() => showToast(on ? "监控已恢复" : "监控已暂停")).catch((e) => toastError(e, "切换监控状态失败"));
  },
});

async function toggleSound(): Promise<void> {
  try {
    await api.put("/settings", { desktop_alert_sound_enabled: !soundOn.value });
    await store.fetchSnapshotOnce();
    showToast(soundOn.value ? "本机告警音已开启" : "本机告警音已静音");
  } catch (error) {
    toastError(error, "切换告警音失败");
  }
}

async function checkNow(): Promise<void> {
  checking.value = true;
  try {
    const res = await api.post<{ queued?: number }>("/monitor/check-now");
    showToast(res.queued ? `已开始检测 ${res.queued} 个目标` : "已触发立即检测");
  } catch (error) {
    toastError(error, "立即检测失败");
  } finally {
    checking.value = false;
  }
}

function showFaults(): void {
  void router.push({ path: "/targets", query: { filter: "bad" } });
}
</script>

<template>
  <header class="topbar">
    <div class="sentinel-left">
      <button type="button" class="sentinel-pill" :class="pill.cls" title="查看全部异常设备" @click="showFaults">
        <i :class="`pill-${pill.shape}`" aria-hidden="true" />
        <span>{{ pill.text }}</span>
      </button>
      <button v-if="!readonly" type="button" class="inspection-capsule" title="开始或重测今日网页巡检"
              :disabled="inspection.running.value" @click="inspection.start(inspection.hasFailures.value)">
        <span>今日网页巡检</span>
        <strong class="num" :class="{ 'insp-bad': inspection.hasFailures.value }">{{ inspection.label.value }}</strong>
      </button>
      <span class="sentinel-meta num" role="status">{{ timeText }}</span>
    </div>
    <div v-if="!readonly" class="topbar-right">
      <button type="button" class="icon-toggle quick-k-btn" title="快捷搜索并一键登录设备 (Ctrl+K)" data-test="topbar-quick-search" @click="emit('open-quick-search')">
        <Search :size="13" aria-hidden="true" />
        <span>快搜</span>
        <kbd class="num">Ctrl+K</kbd>
      </button>
      <button type="button" class="icon-toggle" :class="{ active: soundOn }" :aria-pressed="soundOn" title="本机故障提示音开关" @click="toggleSound">
        <Volume2 v-if="soundOn" :size="14" aria-hidden="true" /><VolumeX v-else :size="14" aria-hidden="true" />
        <span>{{ soundOn ? "告警音已开" : "告警音已关" }}</span>
      </button>
      <label class="switch-wrap">
        <span>监控运行</span>
        <NmSwitch v-model="monitorOn" label="监控开关" :disabled="store.daemonExited" />
      </label>
      <NmButton :loading="checking" :disabled="store.paused || store.daemonExited" @click="checkNow">立即检测</NmButton>
    </div>
  </header>
</template>

<style scoped>
.sentinel-pill { font-family: inherit; background: rgba(0, 0, 0, 0.04); color: var(--ink-secondary); }
.inspection-capsule { font-family: inherit; }
.inspection-capsule strong { color: var(--ink); }
.inspection-capsule strong.insp-bad { color: var(--danger); }
.inspection-capsule:disabled { cursor: default; }
.pill-square { width: 8px; height: 8px; border-radius: 2px; background: currentColor; display: inline-block; }
.pill-dot { width: 7px; height: 7px; border-radius: 50%; background: currentColor; display: inline-block; }
.pill-ring { width: 7.5px; height: 7.5px; border-radius: 50%; border: 1.6px solid var(--ink-tertiary); display: inline-block; }
.pill-tri { width: 0; height: 0; border-left: 5px solid transparent; border-right: 5px solid transparent; border-bottom: 8.5px solid currentColor; display: inline-block; }
.quick-k-btn kbd { font-size: 11px; padding: 0 4px; border-radius: 4px; background: var(--surface-2); border: 1px solid var(--line); color: var(--ink-secondary); }
@media (max-width: 1120px) { .sentinel-meta { display: none; } }
</style>
