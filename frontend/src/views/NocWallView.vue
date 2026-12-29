<script setup lang="ts">
import { computed, inject, onBeforeUnmount, onMounted, ref, watch } from "vue";
import { routerKey } from "vue-router";
import { isReadonlyMode } from "../api/client";
import { toastError } from "../composables/toast";
import { useMonitorStore } from "../stores/monitor";
import type { TargetRow } from "../types/monitor";
import { unknownHint, unknownText } from "../utils/kinds";
import { compareRows, faultReason, formatCheckTime, formatClock, formatLatency, targetDisplayName, uiStatus } from "../utils/status";
import { upShare } from "../utils/availability";
import { maintenanceText } from "../utils/maintenance";

interface Trend { key: string; name: string; up: number; down?: number; total: number }
interface Bucket { key: string; hour_start: string; up: number; down: number; total: number }

const props = withDefaults(defineProps<{ readonlyMode?: boolean; pageSeconds?: number }>(), {
  readonlyMode: () => isReadonlyMode(),
  pageSeconds: 12,
});

const store = useMonitorStore();
const router = inject(routerKey, null);
const page = ref(0);
const hovering = ref(false);
const perPage = ref(9);
let rotateTimer: ReturnType<typeof setInterval> | null = null;

const enabled = computed(() => store.targets.filter((t) => uiStatus(t) !== "disabled"));
const counts = computed(() => {
  const c = { up: 0, down: 0, warn: 0, suppressed: 0, unknown: 0 };
  for (const t of enabled.value) {
    const s = uiStatus(t);
    if (s in c) c[s as keyof typeof c]++;
  }
  return c;
});
/** Share of enabled devices answering right now (slow still counts as online). */
const onlineRate = computed(() => {
  const total = enabled.value.length;
  return total ? ((counts.value.up + counts.value.warn) / total) * 100 : null;
});
const DONUT_R = 27;
const donutLen = 2 * Math.PI * DONUT_R;

const sorted = computed(() => [...store.targets].sort(compareRows));
const pages = computed(() => Math.max(1, Math.ceil(sorted.value.length / perPage.value)));
const visible = computed(() => sorted.value.slice(page.value * perPage.value, (page.value + 1) * perPage.value));
watch(pages, (n) => { if (page.value >= n) page.value = 0; });

const rootFaults = computed(() => sorted.value.filter((t) => uiStatus(t) === "down"));
function downstream(name: string): string[] {
  return store.targets.filter((t) => t.down_ancestor === name).map((t) => targetDisplayName(t));
}

function metric(row: TargetRow, field: "cpu" | "mem"): number | null {
  if (row.status !== "up") return null; // a lost device has no current reading, never "0%"
  const v = Number((row.metrics ?? {})[field]);
  return Number.isFinite(v) ? v : null;
}
function barColor(v: number): string {
  return v >= 90 ? "#FF453A" : v >= 75 ? "#FF9F0A" : "#64D2FF";
}

// 24h heatmap for the least stable targets.
const overview = computed(() => (store.snapshot?.overview ?? {}) as { trends?: Trend[]; hourly_history?: { hours?: string[]; buckets?: Bucket[] } });
const hours = computed(() => overview.value.hourly_history?.hours ?? []);
const heatRows = computed(() =>
  (overview.value.trends ?? [])
    .filter((t) => upShare(t) !== null)
    .sort((a, b) => upShare(a)! - upShare(b)!)
    .slice(0, 6),
);
const bucketMap = computed(() => new Map((overview.value.hourly_history?.buckets ?? []).map((b) => [`${b.key}@${b.hour_start}`, b])));
function heatClass(key: string, hour: string): string {
  const b = bucketMap.value.get(`${key}@${hour}`);
  if (!b || !b.total) return "none";
  return b.down === 0 ? "" : b.down >= b.total ? "down" : "mix";
}

const banner = computed(() => {
  if (store.daemonExited) return "网哨后台已退出，大屏不再更新";
  if (store.connectionLost) return "与后台的连接已中断 — 当前展示的是断开前最后一次采集快照";
  if (store.paused) {
    const at = store.snapshot?.paused_at ? `已于 ${formatCheckTime(store.snapshot.paused_at)} ` : "";
    return `监控${at}暂停 — 当前大屏展示的是暂停前最后一次采集快照`;
  }
  if (store.dataExpired) return "超过 3 个检测周期没有新结果，数据可能已过期";
  return "";
});

function fitPerPage(): void {
  // 3 columns; rows by height (card ≈ 96 px) leaving room for header, KPIs and gaps.
  const rows = Math.max(2, Math.floor((window.innerHeight - 330) / 104));
  perPage.value = rows * 3;
}

function toggleFullscreen(): void {
  if (document.fullscreenElement) void document.exitFullscreen();
  else void document.documentElement.requestFullscreen?.().catch(() => undefined);
}

function exit(): void {
  if (document.fullscreenElement) void document.exitFullscreen();
  void router?.push("/overview");
}

function resume(): void {
  store.resumeMonitoring().catch((e) => toastError(e, "恢复监控失败"));
}

function open(row: TargetRow): void {
  if (props.readonlyMode) return;
  void router?.push({ path: "/targets", query: { focus: row.key } });
}

onMounted(() => {
  fitPerPage();
  window.addEventListener("resize", fitPerPage);
  rotateTimer = setInterval(() => {
    if (!hovering.value && pages.value > 1) page.value = (page.value + 1) % pages.value;
  }, props.pageSeconds * 1000);
});
onBeforeUnmount(() => {
  window.removeEventListener("resize", fitPerPage);
  if (rotateTimer) clearInterval(rotateTimer);
});

defineExpose({ toggleFullscreen });
</script>

<template>
  <section class="noc-wall theme-dark">
    <header class="noc-topbar">
      <div class="brand">
        <div class="brand-icon" aria-hidden="true">
          <svg viewBox="0 0 24 24" width="18" height="18" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round">
            <circle cx="12" cy="12" r="8" opacity="0.9" />
            <circle cx="12" cy="12" r="4" opacity="0.7" />
            <path d="M12 12l5.5-5.5" />
            <circle cx="12" cy="12" r="1.4" fill="currentColor" stroke="none" />
          </svg>
        </div>
        <div>
          <h1>网哨 · 实时网络监控大屏</h1>
          <p>正常克制，故障高亮 · 异常设备自动置顶</p>
        </div>
      </div>
      <div class="top-right">
        <span v-if="pages > 1" class="pager num">第 {{ page + 1 }} / {{ pages }} 页 · {{ pageSeconds }}s 自动轮播</span>
        <span class="clock num">{{ formatClock(store.now) }}</span>
        <button type="button" class="dark-btn" @click="toggleFullscreen">全屏 (F11)</button>
        <button v-if="!readonlyMode" type="button" class="dark-btn" @click="exit">返回工作台 (Esc)</button>
      </div>
    </header>

    <div v-if="banner" class="noc-banner" role="alert">
      <span>▲ {{ banner }}</span>
      <button v-if="store.paused && !readonlyMode" type="button" class="dark-btn warn" @click="resume">恢复监控</button>
    </div>

    <div id="noc-kpi-row" class="noc-kpi-row noc-stale" :class="{ 'stale-dim': store.isStaleView }">
      <div class="noc-kpi"><span class="k">纳管目标总数</span><span class="v num">{{ store.targets.length }}</span></div>
      <div class="noc-kpi"><span class="k">运行正常</span><span class="v num ok">{{ counts.up }}</span></div>
      <div class="noc-kpi" :class="{ 'fault-active': counts.down }">
        <span class="k" :class="{ down: counts.down }">■ 当前故障（待处置）</span><span class="v num" :class="{ down: counts.down }">{{ counts.down }}</span>
      </div>
      <div class="noc-kpi"><span class="k">▲ 变慢预警 / 受上游抑制</span><span class="v num warn">{{ counts.warn }} / {{ counts.suppressed }}</span></div>
      <div class="noc-kpi donut-tile">
        <div>
          <span class="k">当前设备在线率</span>
          <div class="v num rate">{{ onlineRate === null ? "—" : `${onlineRate.toFixed(1)}%` }}</div>
          <span class="sub">在线 {{ counts.up + counts.warn }} / 启用 {{ enabled.length }}</span>
        </div>
        <svg width="68" height="68" viewBox="0 0 68 68" role="img" :aria-label="`当前设备在线率 ${onlineRate?.toFixed(1) ?? '—'}%`">
          <circle cx="34" cy="34" :r="DONUT_R" fill="none" stroke="rgba(255,255,255,0.09)" stroke-width="6.5" />
          <circle cx="34" cy="34" :r="DONUT_R" fill="none" :stroke="counts.down ? '#FF9F0A' : '#30D158'" stroke-width="6.5" stroke-linecap="round"
                  :stroke-dasharray="`${((onlineRate ?? 0) / 100) * donutLen} ${donutLen}`" transform="rotate(-90 34 34)" />
        </svg>
      </div>
    </div>

    <div class="noc-main noc-stale" :class="{ 'stale-dim': store.isStaleView }">
      <div class="noc-panel" @mouseenter="hovering = true" @mouseleave="hovering = false">
        <div class="noc-panel-head">
          <strong>节点态势（异常置顶{{ readonlyMode ? "" : " · 点击卡片直达设备排障" }}）</strong>
          <span class="muted">SNMP 设备显示 CPU / 内存水位</span>
        </div>
        <p v-if="!store.targets.length" class="muted">暂无监控目标</p>
        <div class="noc-cards-grid">
          <article v-for="row in visible" :key="row.key" class="noc-node-card" :class="{ down: uiStatus(row) === 'down', warn: uiStatus(row) === 'warn', sup: uiStatus(row) === 'suppressed', clickable: !readonlyMode }"
                   :tabindex="readonlyMode ? undefined : 0" @click="open(row)" @keydown.enter="open(row)">
            <div class="card-head">
              <i :class="`s-${uiStatus(row)}`" aria-hidden="true" />
              <strong class="cell-ellipsis" :title="targetDisplayName(row)">{{ targetDisplayName(row) }}</strong>
              <span class="lat num">{{ formatLatency(row.latency) }}</span>
            </div>
            <div class="addr num cell-ellipsis">{{ row.address }}</div>
            <div v-if="row.maintenance" class="maint cell-ellipsis" :title="maintenanceText(row.maintenance)">{{ maintenanceText(row.maintenance) }}</div>
            <template v-if="row.check_type === 'snmp'">
              <div class="meters num">
                <span>CPU {{ metric(row, "cpu") === null ? "—" : `${metric(row, "cpu")!.toFixed(0)}%` }}</span>
                <span>·</span>
                <span>内存 {{ metric(row, "mem") === null ? "—" : `${metric(row, "mem")!.toFixed(0)}%` }}</span>
              </div>
              <div class="bars">
                <div class="noc-bar"><span :style="{ width: `${metric(row, 'cpu') ?? 0}%`, background: barColor(metric(row, 'cpu') ?? 0) }" /></div>
                <div class="noc-bar"><span :style="{ width: `${metric(row, 'mem') ?? 0}%`, background: barColor(metric(row, 'mem') ?? 0) }" /></div>
              </div>
            </template>
            <div v-if="['down', 'suppressed', 'warn'].includes(uiStatus(row))" class="why cell-ellipsis" :class="`why-${uiStatus(row)}`" :title="faultReason(row)">{{ faultReason(row) }}</div>
            <div v-else-if="uiStatus(row) === 'unknown'" class="why why-unknown cell-ellipsis" :title="unknownHint(row) || undefined">{{ unknownText(row) }}</div>
          </article>
        </div>
      </div>

      <div class="side">
        <div class="noc-panel grow">
          <div class="noc-panel-head">
            <strong>活动故障与根因抑制队列</strong>
            <span class="num" :class="rootFaults.length ? 'down' : 'muted'">{{ rootFaults.length }} 项活动故障</span>
          </div>
          <p v-if="!rootFaults.length" class="muted calm"><i class="s-up" aria-hidden="true" />当前没有活动故障</p>
          <ul class="incidents">
            <li v-for="row in rootFaults" :key="row.key">
              <div class="inc-head"><strong class="down">■ {{ targetDisplayName(row) }}</strong><span class="num muted">{{ formatCheckTime(row.check_time) }}</span></div>
              <div class="muted">{{ faultReason(row) }}</div>
              <div v-if="downstream(row.name).length" class="sup-line">⛓ 已抑制下游 {{ downstream(row.name).length }} 台：{{ downstream(row.name).slice(0, 4).join("、") }}{{ downstream(row.name).length > 4 ? " 等" : "" }}</div>
            </li>
          </ul>
        </div>
        <div v-if="heatRows.length" class="noc-panel">
          <div class="noc-panel-head"><strong>近 24 小时稳定性热力图</strong><span class="muted">成功率最低的 {{ heatRows.length }} 个</span></div>
          <div v-for="t in heatRows" :key="t.key" class="heatmap-row">
            <span class="cell-ellipsis" :title="t.name">{{ t.name }}</span>
            <span v-for="h in hours" :key="h" class="heat-cell" :class="heatClass(t.key, h)" :title="h.slice(11, 16)" />
          </div>
        </div>
      </div>
    </div>
  </section>
</template>

<style scoped>
.noc-wall { height: 100vh; background: #090B10; color: #F5F5F7; display: flex; flex-direction: column; padding: 16px 22px 18px; gap: 14px; overflow: hidden; }
.noc-topbar { display: flex; align-items: center; justify-content: space-between; padding: 10px 16px; background: #12151E; border: 1px solid rgba(255, 255, 255, 0.08); border-radius: 12px; }
.brand { display: flex; align-items: center; gap: 12px; }
.brand-icon { width: 32px; height: 32px; border-radius: 8px; background: linear-gradient(180deg, #1A7EF7 0%, #0062CC 100%); display: flex; align-items: center; justify-content: center; color: #FFFFFF; flex-shrink: 0; }
.brand h1 { font-size: 16px; font-weight: 700; margin: 0; letter-spacing: -0.01em; }
.brand p { font-size: 12px; color: #98989D; margin: 0; }
.top-right { display: flex; align-items: center; gap: 14px; }
.pager { font-size: 12.5px; color: #98989D; background: #1A1E2B; padding: 4px 10px; border-radius: 99px; }
.clock { font-size: 16px; font-weight: 600; }
.dark-btn { height: 30px; padding: 0 12px; border-radius: 8px; background: #1B2030; color: #F5F5F7; border: 1px solid rgba(255, 255, 255, 0.14); font: 500 13px var(--font-ui); cursor: pointer; }
.dark-btn:hover { background: #232a3d; }
.dark-btn.warn { background: #262114; color: #FFD60A; border-color: rgba(255, 159, 10, 0.4); height: 26px; font-size: 12px; }
.noc-banner { display: flex; justify-content: space-between; align-items: center; padding: 8px 16px; border-radius: 10px; background: rgba(255, 159, 10, 0.16); border: 1px solid rgba(255, 159, 10, 0.45); color: #FFD60A; font-size: 13px; }
.noc-kpi-row { display: grid; grid-template-columns: repeat(4, 1fr) 1.25fr; gap: 12px; }
.noc-kpi { background: #131620; border: 1px solid rgba(255, 255, 255, 0.08); border-radius: 12px; padding: 14px 18px; display: flex; flex-direction: column; justify-content: space-between; }
.noc-kpi.fault-active { background: rgba(255, 69, 58, 0.11); border-color: rgba(255, 69, 58, 0.55); }
.noc-kpi .k { font-size: 12.5px; color: #98989D; }
.noc-kpi .v { font-size: 42px; font-weight: 700; line-height: 1.1; margin-top: 6px; }
.noc-kpi .v.rate { font-size: 38px; }
.donut-tile { flex-direction: row; align-items: center; }
.sub { font-size: 12px; color: #98989D; }
.ok { color: #30D158; }
.down { color: #FF453A; }
.warn { color: #FF9F0A; }
.muted { color: #98989D; font-size: 12px; }
.stale-dim { filter: grayscale(0.88); opacity: 0.68; transition: filter 0.2s ease, opacity 0.2s ease; }
.noc-main { flex: 1; display: grid; grid-template-columns: minmax(0, 2.05fr) minmax(0, 1fr); gap: 14px; min-height: 0; }
.noc-panel { background: #131620; border: 1px solid rgba(255, 255, 255, 0.08); border-radius: 12px; padding: 15px 16px; display: flex; flex-direction: column; min-height: 0; }
.noc-panel-head { display: flex; align-items: center; justify-content: space-between; margin-bottom: 12px; gap: 10px; }
.noc-panel-head strong { font-size: 14.5px; }
.noc-cards-grid { display: grid; grid-template-columns: repeat(3, minmax(0, 1fr)); gap: 10px; align-content: start; }
.noc-node-card { background: #181C28; border: 1px solid rgba(255, 255, 255, 0.07); border-radius: 10px; padding: 12px 13px; min-height: 92px; transition: border-color 0.15s, background 0.15s; }
.noc-node-card.clickable { cursor: pointer; }
.noc-node-card.clickable:hover { background: #1F2433; border-color: rgba(255, 255, 255, 0.18); }
.noc-node-card.down { background: rgba(255, 69, 58, 0.1); border-color: rgba(255, 69, 58, 0.52); }
.noc-node-card.warn { border-color: rgba(255, 159, 10, 0.42); }
.noc-node-card.sup { border-color: rgba(191, 90, 242, 0.42); }
.card-head { display: flex; align-items: center; gap: 8px; }
.card-head strong { flex: 1; font-size: 14px; }
.lat { font-size: 12.5px; color: #98989D; }
.addr { font-size: 12px; color: #98989D; margin-top: 2px; }
.meters { display: flex; gap: 6px; font-size: 12px; color: #C7C7CC; margin-top: 6px; }
.bars { display: grid; grid-template-columns: 1fr 1fr; gap: 8px; }
.noc-bar { height: 4px; border-radius: 99px; background: rgba(255, 255, 255, 0.09); overflow: hidden; margin-top: 4px; }
.noc-bar > span { display: block; height: 100%; border-radius: 99px; }
.maint { font-size: 12px; margin-top: 4px; color: #64D2FF; }
.why { font-size: 12px; margin-top: 6px; }
.why-down { color: #FF6961; }
.why-warn { color: #FF9F0A; }
.why-suppressed { color: #BF5AF2; }
.why-unknown { color: #8E8E93; }
.s-up, .s-down, .s-warn, .s-suppressed, .s-unknown, .s-disabled { display: inline-block; flex-shrink: 0; }
.s-up { width: 7px; height: 7px; border-radius: 50%; background: #30D158; }
.s-down { width: 8px; height: 8px; border-radius: 2px; background: #FF453A; }
.s-suppressed { width: 8px; height: 8px; border-radius: 2px; background: #BF5AF2; }
.s-warn { width: 0; height: 0; border-left: 5px solid transparent; border-right: 5px solid transparent; border-bottom: 8.5px solid #FF9F0A; }
.s-unknown, .s-disabled { width: 7.5px; height: 7.5px; border-radius: 50%; border: 1.6px solid #8E8E93; }
.side { display: flex; flex-direction: column; gap: 14px; min-height: 0; }
.grow { flex: 1; overflow: hidden; }
.calm { display: flex; align-items: center; gap: 7px; font-size: 13px; }
.incidents { list-style: none; margin: 0; padding: 0; display: flex; flex-direction: column; gap: 10px; font-size: 13px; overflow-y: auto; }
.incidents li { padding-bottom: 10px; border-bottom: 1px solid rgba(255, 255, 255, 0.06); }
.inc-head { display: flex; justify-content: space-between; gap: 8px; }
.sup-line { color: #BF5AF2; font-size: 12px; margin-top: 2px; }
.heatmap-row { display: grid; grid-template-columns: 112px repeat(24, 1fr); gap: 3px; align-items: center; font-size: 12px; margin-bottom: 6px; }
.heat-cell { height: 14px; border-radius: 3px; background: rgba(48, 209, 88, 0.68); }
.heat-cell.none { background: rgba(255, 255, 255, 0.06); }
.heat-cell.down { background: #FF453A; }
.heat-cell.mix { background: #FF9F0A; }
@media (max-width: 1100px) {
  .noc-kpi-row { grid-template-columns: repeat(2, 1fr); }
  .noc-main { grid-template-columns: 1fr; }
  .noc-cards-grid { grid-template-columns: repeat(2, 1fr); }
}
</style>
