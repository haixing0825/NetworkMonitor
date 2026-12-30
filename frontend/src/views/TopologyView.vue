<script setup lang="ts">
import { computed, inject, onBeforeUnmount, onMounted, ref, watch } from "vue";
import { routerKey } from "vue-router";
import * as echarts from "echarts/core";
import { GraphChart } from "echarts/charts";
import { TooltipComponent } from "echarts/components";
import { CanvasRenderer } from "echarts/renderers";
import { ExternalLink, KeyRound, X } from "lucide-vue-next";
import { api, isReadonlyMode } from "../api/client";
import { useLedgerAssets } from "../composables/ledger";
import { showToast, toastError } from "../composables/toast";
import { useMonitorStore } from "../stores/monitor";
import type { TargetRow } from "../types/monitor";
import { launchExternalClient } from "../utils/launcher";
import { targetDisplayName, uiStatus } from "../utils/status";
import { buildGraphSeries, targetKeyOf, topologyTooltip, type TooltipParams, type TopoGraph, type TopoNode } from "../utils/topology";
import LldpDiscoverySheet from "../components/topology/LldpDiscoverySheet.vue";
import TargetDetailSheet from "../components/targets/TargetDetailSheet.vue";
import NmButton from "../components/ui/NmButton.vue";
import NmDialog from "../components/ui/NmDialog.vue";

echarts.use([GraphChart, TooltipComponent, CanvasRenderer]);

const store = useMonitorStore();
const ledger = useLedgerAssets();
const router = inject(routerKey, null);
const readonly = isReadonlyMode();
const el = ref<HTMLDivElement | null>(null);
const graph = ref<TopoGraph | null>(null);
const lldpOpen = ref(false);
const resetOpen = ref(false);
const detailOpen = ref(false);
const detailTarget = ref<TargetRow | null>(null);
const selectedTarget = ref<TargetRow | null>(null);
let chart: echarts.ECharts | null = null;
let observer: ResizeObserver | null = null;
let saveTimer: ReturnType<typeof setTimeout> | null = null;
let dragging = false;

const counts = computed(() => {
  const c: Record<string, number> = { up: 0, slow: 0, down: 0, impacted: 0, unknown: 0 };
  for (const n of graph.value?.nodes ?? []) c[n.state] = (c[n.state] ?? 0) + 1;
  return c;
});
const linked = computed(() => (graph.value?.edges ?? []).length);

async function load(): Promise<void> {
  if (dragging) return;
  try {
    graph.value = await api.get<TopoGraph>("/topology");
    render();
  } catch (error) {
    toastError(error, "读取拓扑失败");
  }
}

function render(): void {
  if (!chart || !graph.value) return;
  chart.setOption({
    animation: false,
    tooltip: { trigger: "item", formatter: (p: unknown) => topologyTooltip(graph.value, p as TooltipParams), confine: true },
    series: [buildGraphSeries(graph.value, { draggable: !readonly })],
  }, { replaceMerge: ["series"] });
}

// After a drag, persist every node's position (spec: 拖拽即保存). ECharts does not
// reliably emit node-level mouse events around its own drag handling, so diff the
// rendered layout against the last saved positions on every canvas mouseup.
function currentLayout(): Record<string, { x: number; y: number }> {
  const model = (chart as unknown as { getModel(): { getSeriesByIndex(i: number): { getData(): { count(): number; getName(i: number): string; getItemLayout(i: number): number[] } } | undefined } })
    .getModel().getSeriesByIndex(0);
  const positions: Record<string, { x: number; y: number }> = {};
  const data = model?.getData();
  for (let i = 0; i < (data?.count() ?? 0); i++) {
    const [x, y] = data!.getItemLayout(i) ?? [];
    if (Number.isFinite(x) && Number.isFinite(y)) positions[data!.getName(i)] = { x: Math.round(x), y: Math.round(y) };
  }
  return positions;
}

function scheduleSave(): void {
  if (readonly || !chart || !graph.value) { dragging = false; return; }
  if (saveTimer) clearTimeout(saveTimer);
  saveTimer = setTimeout(async () => {
    saveTimer = null;
    const positions = currentLayout();
    const moved = graph.value!.nodes.some((n) => {
      const p = positions[n.name];
      return p && (Math.abs(p.x - n.x) > 1 || Math.abs(p.y - n.y) > 1);
    });
    if (!moved) { dragging = false; return; }
    try {
      await api.put("/topology/layout", positions);
      for (const node of graph.value!.nodes) {
        const p = positions[node.name];
        if (p) Object.assign(node, p);
      }
    } catch (error) {
      toastError(error, "保存拓扑布局失败");
    } finally {
      dragging = false;
    }
  }, 300);
}

async function resetLayout(): Promise<void> {
  try {
    await api.put("/topology/layout", {});
    resetOpen.value = false;
    showToast("已恢复自动分层布局");
    await load();
  } catch (error) {
    toastError(error, "恢复自动布局失败");
  }
}

function findTargetForNode(node: TopoNode): TargetRow | null {
  const key = targetKeyOf(node);
  const fallbackKey = `${node.name}|${node.address}|${node.check_type}`;
  return (
    store.targets.find((t) => t.key === key || (Boolean(t.check_id) && t.check_id === key)) ??
    store.targets.find((t) => t.key === fallbackKey) ??
    store.targets.find((t) => t.name === node.name && t.address === node.address) ??
    null
  );
}

function selectNode(node: TopoNode, openSheet = false): void {
  const row = findTargetForNode(node);
  if (!row) return;
  selectedTarget.value = row;
  if (openSheet && !readonly) {
    detailTarget.value = row;
    detailOpen.value = true;
  }
}

async function launchSelectedNode(row: TargetRow, mode?: "auto" | "external"): Promise<void> {
  if (detailOpen.value) detailOpen.value = false;
  const s = uiStatus(row);
  await launchExternalClient({
    asset_id: row.asset_id || undefined,
    check_id: row.check_id || undefined,
    target_key: row.key,
    address: row.address,
    offline: s === "down" || s === "unknown" || s === "suppressed",
    deviceName: targetDisplayName(row),
    ...(mode ? { mode } : {}),
  });
}

function openNodeCredentials(row: TargetRow): void {
  void router?.push({ path: "/targets", query: { credential: row.asset_id || row.key } });
}

onMounted(() => {
  if (el.value) {
    try {
      chart = echarts.init(el.value);
      chart.getZr().on("mousedown", () => { dragging = true; });
      chart.getZr().on("mouseup", () => scheduleSave());
      chart.on("click", { dataType: "node" }, (p) => {
        const node = graph.value?.nodes.find((n) => n.name === (p as { name: string }).name);
        if (node) selectNode(node, false);
      });
      chart.on("dblclick", { dataType: "node" }, (p) => {
        const node = graph.value?.nodes.find((n) => n.name === (p as { name: string }).name);
        if (node) selectNode(node, true);
      });
      observer = new ResizeObserver(() => chart?.resize());
      observer.observe(el.value);
    } catch {
      chart = null;
    }
  }
  if (!readonly) void ledger.loadAll();
  void load();
});
// Re-colour on every snapshot refresh (state changes arrive via SSE / polling).
watch(() => store.lastUpdatedAt, () => { void load(); });

onBeforeUnmount(() => {
  observer?.disconnect();
  chart?.dispose();
  if (saveTimer) clearTimeout(saveTimer);
});
</script>

<template>
  <main class="page-body topo-page">
    <div class="page-header">
      <div>
        <h1 class="page-title">网络拓扑</h1>
        <p class="page-subtitle">按“上游设备”依赖分层展示，连线随状态染色；{{ readonly ? "点击节点查看状态。" : "拖动节点即自动保存布局，点击节点显示快捷外部登录条（双击或点「查看详情」打开详情）。" }}</p>
      </div>
      <div v-if="!readonly" class="page-actions">
        <NmButton @click="resetOpen = true">恢复自动布局</NmButton>
        <NmButton variant="primary" @click="lldpOpen = true">LLDP 自动发现</NmButton>
      </div>
    </div>
    <div class="legend">
      <span><i class="lg-dot" />正常 <b class="num">{{ counts.up }}</b></span>
      <span><i class="lg-tri" />变慢 <b class="num">{{ counts.slow }}</b></span>
      <span><i class="lg-sq" />故障 <b class="num">{{ counts.down }}</b></span>
      <span><i class="lg-sup" />受上游影响 <b class="num">{{ counts.impacted }}</b></span>
      <span><i class="lg-ring" />等待结果 <b class="num">{{ counts.unknown }}</b></span>
      <span class="muted-text">{{ linked }} 条上下游连线</span>
    </div>
    <div v-if="!readonly && selectedTarget" class="topo-quick-bar" data-test="topo-node-launch-bar">
      <div class="tqb-info">
        <strong>{{ targetDisplayName(selectedTarget) }}</strong>
        <span class="num muted-text">{{ selectedTarget.address }}</span>
      </div>
      <div class="tqb-actions">
        <NmButton size="sm" variant="primary" data-test="topo-launch-btn" @click="launchSelectedNode(selectedTarget)">
          <ExternalLink :size="13" aria-hidden="true" />
          <span>一键登录</span>
        </NmButton>
        <NmButton size="sm" data-test="topo-external-btn" @click="launchSelectedNode(selectedTarget, 'external')">
          <span>外部打开</span>
        </NmButton>
        <NmButton size="sm" @click="openNodeCredentials(selectedTarget)">
          <KeyRound :size="13" aria-hidden="true" />
          <span>双密码凭据</span>
        </NmButton>
        <NmButton size="sm" variant="quiet" @click="detailTarget = selectedTarget; detailOpen = true">查看详情</NmButton>
        <button type="button" class="tqb-close" aria-label="收起节点快捷条" @click="selectedTarget = null">
          <X :size="14" aria-hidden="true" />
        </button>
      </div>
    </div>
    <div class="table-card canvas-card" :class="{ 'stale-dim': store.isStaleView }">
      <div ref="el" class="topo-canvas" role="img" aria-label="网络拓扑图" />
      <div v-if="graph && !graph.nodes.length" class="empty-box overlay"><h3>还没有监控目标</h3><p>添加目标并设置“上游设备”后，这里会自动生成分层拓扑。</p></div>
      <div v-else-if="graph && !linked" class="hint muted-text">目前没有上下游连线：在目标编辑中设置“上游设备”，或使用 LLDP 自动发现。</div>
    </div>
    <template v-if="!readonly">
      <LldpDiscoverySheet v-model:open="lldpOpen" @applied="load" />
      <TargetDetailSheet v-model:open="detailOpen" :target="detailTarget" />
      <NmDialog v-model:open="resetOpen" title="恢复自动布局" description="将清除所有手动拖动的位置，改为按上下游层级自动排列。" confirm-text="恢复" @confirm="resetLayout" />
    </template>
  </main>
</template>

<style scoped>
.topo-page { display: flex; flex-direction: column; }
.legend { display: flex; align-items: center; gap: 16px; font-size: 13px; color: var(--ink-secondary); margin-bottom: 12px; flex-wrap: wrap; }
.legend span { display: inline-flex; align-items: center; gap: 6px; }
.legend b { color: var(--ink); font-weight: 600; }
.legend i { display: inline-block; }
.lg-dot { width: 8px; height: 8px; border-radius: 50%; background: var(--ok); }
.lg-tri { width: 0; height: 0; border-left: 5px solid transparent; border-right: 5px solid transparent; border-bottom: 8.5px solid var(--warn); }
.lg-sq { width: 8px; height: 8px; border-radius: 1px; background: var(--danger); }
.lg-sup { width: 9px; height: 9px; border-radius: 3px; background: var(--suppressed); }
.lg-ring { width: 8px; height: 8px; border-radius: 50%; border: 1.6px solid var(--ink-tertiary); }
.canvas-card { flex: 1; position: relative; min-height: 420px; }
.topo-canvas { position: absolute; inset: 0; }
.overlay { position: absolute; inset: 0; display: flex; flex-direction: column; align-items: center; justify-content: center; }
.hint { position: absolute; left: 16px; bottom: 12px; }
.topo-quick-bar {
  display: flex; align-items: center; justify-content: space-between; gap: 12px; flex-wrap: wrap;
  padding: 9px 14px; margin-bottom: 10px; border-radius: 10px;
  background: var(--surface); border: 1px solid var(--line-strong);
}
.tqb-info { display: inline-flex; align-items: center; gap: 8px; min-width: 0; font-size: 13.5px; }
.tqb-actions { display: inline-flex; align-items: center; gap: 6px; flex-wrap: wrap; }
.tqb-close {
  width: 24px; height: 24px; border-radius: 6px; border: none; background: transparent;
  color: var(--ink-secondary); cursor: pointer; display: inline-flex; align-items: center; justify-content: center;
}
.tqb-close:hover { background: var(--surface-2); color: var(--ink); }
</style>
