import { computed } from "vue";
import { api } from "../api/client";
import { useMonitorStore } from "../stores/monitor";
import { showToast, toastError } from "./toast";

interface RunSummary {
  status?: string;
  total?: number;
  completed?: number;
  up?: number;
  down?: number;
  unknown?: number;
  pending?: number;
}

/** Today's website inspection: live progress from SSE, else the stored run summary. */
export function useInspection() {
  const store = useMonitorStore();
  const live = computed(() => (store.snapshot?.inspection_state ?? {}) as { status?: string; total?: number; summary?: RunSummary });
  const today = computed(() => (store.snapshot?.overview?.today_inspection ?? {}) as RunSummary);
  const running = computed(() => live.value.status === "started" || live.value.status === "progress");

  const label = computed(() => {
    if (running.value) {
      const s = live.value.summary ?? {};
      const total = s.total ?? live.value.total ?? 0;
      return `巡检中 ${s.completed ?? 0}/${total}`;
    }
    const t = today.value;
    if (!t.status || t.status === "not_started") return t.total ? `未开始（${t.total} 个网页）` : "无网页目标";
    const down = t.down ?? 0;
    const unknown = t.unknown ?? 0;
    const base = down ? `${t.completed ?? 0}/${t.total ?? 0} · ${down} 项失败` : `${t.completed ?? 0}/${t.total ?? 0} 正常`;
    return unknown ? `${base} · 未知 ${unknown}` : base;
  });
  const hasFailures = computed(() => !running.value && (today.value.down ?? 0) > 0);

  async function start(retryOnly = false): Promise<void> {
    try {
      const res = await api.post<{ queued: number }>("/monitor/inspect-websites", { retry_only: retryOnly });
      showToast(res.queued ? `已开始${retryOnly ? "重测失败项" : "今日网页巡检"}（${res.queued} 个目标）` : "没有需要巡检的网页目标");
    } catch (error) {
      toastError(error, "启动巡检失败");
    }
  }

  return { label, running, hasFailures, today, start };
}
