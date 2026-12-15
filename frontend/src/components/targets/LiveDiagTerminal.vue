<script setup lang="ts">
import { nextTick, onBeforeUnmount, ref } from "vue";
import { api, withSession } from "../../api/client";
import { toastError } from "../../composables/toast";
import NmButton from "../ui/NmButton.vue";

// Streams `ping` / `traceroute` output from /tools/diag (SSE "line" / "end").
const props = defineProps<{ host: string }>();
const MAX_LINES = 500;

const lines = ref<string[]>([]);
const running = ref<"ping" | "traceroute" | null>(null);
const box = ref<HTMLPreElement | null>(null);
let taskId = "";
let source: EventSource | null = null;

function append(text: string): void {
  lines.value.push(text);
  if (lines.value.length > MAX_LINES) lines.value.splice(0, lines.value.length - MAX_LINES);
  void nextTick(() => { if (box.value) box.value.scrollTop = box.value.scrollHeight; });
}

function closeStream(): void {
  source?.close();
  source = null;
}

async function start(kind: "ping" | "traceroute"): Promise<void> {
  await stop();
  lines.value = [`$ ${kind === "ping" ? "ping" : "traceroute"} ${props.host}`];
  try {
    const res = await api.post<{ task_id: string }>("/tools/diag/start", { kind, host: props.host });
    taskId = res.task_id;
    running.value = kind;
    source = new EventSource(withSession(`/api/local/tools/diag/${encodeURIComponent(taskId)}/stream`), { withCredentials: true });
    source.addEventListener("line", (event) => {
      try { append(String(JSON.parse((event as MessageEvent).data).text)); } catch { /* ignore malformed */ }
    });
    source.addEventListener("end", () => {
      append("— 已结束 —");
      closeStream();
      running.value = null;
      taskId = "";
    });
    source.onerror = () => {
      if (running.value) append("— 连接中断 —");
      closeStream();
      running.value = null;
    };
  } catch (error) {
    running.value = null;
    toastError(error, "启动诊断失败");
  }
}

async function stop(): Promise<void> {
  closeStream();
  const id = taskId;
  taskId = "";
  if (running.value && id) {
    running.value = null;
    append("— 已停止 —");
    try { await api.post(`/tools/diag/${encodeURIComponent(id)}/stop`); } catch { /* task already gone */ }
  }
  running.value = null;
}

defineExpose({ start, stop });
onBeforeUnmount(() => { void stop(); });
</script>

<template>
  <div class="diag">
    <div class="diag-bar">
      <NmButton size="sm" :disabled="!host || running === 'ping'" @click="start('ping')">持续 Ping</NmButton>
      <NmButton size="sm" :disabled="!host || running === 'traceroute'" @click="start('traceroute')">路由追踪</NmButton>
      <NmButton v-if="running" size="sm" variant="danger" @click="stop">停止</NmButton>
    </div>
    <pre v-if="lines.length" ref="box" class="live-ping-box" aria-live="polite">{{ lines.join("\n") }}</pre>
  </div>
</template>

<style scoped>
.diag-bar { display: flex; gap: 6px; margin-bottom: 8px; }
</style>
