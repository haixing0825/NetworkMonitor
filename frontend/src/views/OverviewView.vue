<script setup lang="ts">
import { computed, inject, onMounted, ref } from "vue";
import { routerKey } from "vue-router";
import { KeyRound } from "lucide-vue-next";
import { isReadonlyMode } from "../api/client";
import { sessionHostApi } from "../api/sessionHost";
import { useInspection } from "../composables/inspection";
import { useMonitorStore } from "../stores/monitor";
import type { TargetRow } from "../types/monitor";
import type { ExpiringCredentialItem } from "../types/v44";
import { faultReason, formatCheckTime, formatLatency, targetDisplayName, uiStatus } from "../utils/status";
import { countPercent, upShare } from "../utils/availability";
import LanPlatformEvents from "../components/health/LanPlatformEvents.vue";
import NmButton from "../components/ui/NmButton.vue";

interface Trend { key: string; name: string; address: string; check_type: string; up: number; down?: number; total: number; avg_latency: number | null; last_check_time: string }
interface Bucket { key: string; hour_start: string; up: number; down: number; other: number; total: number }
interface WarrantyWarning { name: string; address: string; location: string; owner?: string; days_left: number; label: string }

const store = useMonitorStore();
const router = inject(routerKey, null);
const readonly = isReadonlyMode();
const inspection = useInspection();
const showAllStability = ref(false);
const expiringCredentials = ref<ExpiringCredentialItem[]>([]);
const expiringVaultState = ref<"idle" | "loaded" | "locked" | "unavailable">("idle");

async function loadExpiringCredentials(): Promise<void> {
  if (readonly) return;
  try {
    const items = await sessionHostApi.getExpiringCredentials();
    // Never fabricate expiry dates: keep strictly items with a real expires_at date.
    expiringCredentials.value = items.filter((item) => Boolean(item.expires_at && !Number.isNaN(new Date(item.expires_at).getTime())));
    expiringVaultState.value = "loaded";
  } catch (err) {
    const msg = err instanceof Error ? err.message : "";
    if (msg.includes("锁定") || msg.includes("423")) {
      expiringVaultState.value = "locked";
    } else {
      expiringVaultState.value = "unavailable";
    }
  }
}

onMounted(() => {
  void loadExpiringCredentials();
});

function openCredentialAsset(assetId: string): void {
  void router?.push({ path: "/targets", query: { credential: assetId } });
}

const overview = computed(() => (store.snapshot?.overview ?? {}) as Record<string, unknown>);
const trends = computed(() => (overview.value.trends ?? []) as Trend[]);
const byKey = computed(() => new Map(store.targets.map((t) => [t.key, t])));

const rootFaults = computed(() => store.targets.filter((t) => uiStatus(t) === "down"));
const warnRows = computed(() => store.targets.filter((t) => uiStatus(t) === "warn"));
const warranty = computed(() => (store.snapshot?.warranty_warnings ?? []) as WarrantyWarning[]);
function suppressedUnder(name: string): number {
  return store.targets.filter((t) => t.down_ancestor === name).length;
}

const availability24h = computed(() => {
  const up = trends.value.reduce((n, t) => n + t.up, 0);
  const down = trends.value.reduce((n, t) => n + (t.down ?? t.total - t.up), 0);
  const share = upShare({ up, down, total: up + down });
  return share === null ? "-" : countPercent(share);
});

// 24 hourly cells per target from the SQLite aggregate (no extra probes).
const hours = computed(() => ((overview.value.hourly_history as { hours?: string[] } | undefined)?.hours ?? []));
const bucketMap = computed(() => {
  const map = new Map<string, Bucket>();
  for (const b of ((overview.value.hourly_history as { buckets?: Bucket[] } | undefined)?.buckets ?? [])) map.set(`${b.key}@${b.hour_start}`, b);
  return map;
});
function cellClass(key: string, hour: string): string {
  const b = bucketMap.value.get(`${key}@${hour}`);
  if (!b || !b.total) return "empty";
  if (b.down === 0) return "ok";
  return b.down >= b.total ? "down" : "mix";
}
function cellTitle(key: string, hour: string): string {
  const b = bucketMap.value.get(`${key}@${hour}`);
  const label = hour.slice(11, 16);
  return b && b.total ? `${label} · ${b.up}/${b.total} 次正常` : `${label} · 无数据`;
}

const stability = computed(() => {
  const list = trends.value
    .filter((t) => upShare(t) !== null)
    .map((t) => ({ ...t, rate: upShare(t)! * 100, group: String(byKey.value.get(t.key)?.group ?? "") }))
    .sort((a, b) => a.rate - b.rate || (b.avg_latency ?? 0) - (a.avg_latency ?? 0));
  return showAllStability.value ? list : list.slice(0, 12);
});
const stabilityTotal = computed(() => trends.value.filter((t) => upShare(t) !== null).length);

function focus(key: string): void {
  void router?.push({ path: "/targets", query: { focus: key } });
}
function focusRow(row: TargetRow): void {
  focus(row.key);
}
</script>

<template>
  <main class="page-body">
    <div class="page-header">
      <div>
        <h1 class="page-title">运行概览</h1>
        <p class="page-subtitle">异常优先：先处置断联根因设备，再确认慢响应、证书与维保提醒。</p>
      </div>
      <div class="page-actions">
        <NmButton variant="primary" @click="router?.push('/noc')">进入沉浸大屏</NmButton>
      </div>
    </div>

    <LanPlatformEvents v-if="isReadonlyMode()" />

    <div class="kpi-strip" :class="{ 'stale-dim': store.isStaleView }">
      <div class="kpi-tile"><div class="label">纳管目标总数</div><div class="val num">{{ store.targets.length }}</div></div>
      <div class="kpi-tile">
        <div class="label">当前故障（未抑制）</div>
        <div class="val num" :class="{ danger: rootFaults.length }">{{ rootFaults.length }}</div>
      </div>
      <div class="kpi-tile" title="按检测次数统计，不含无法判断的结果"><div class="label">24 小时综合可用率</div><div class="val num">{{ availability24h }}</div></div>
      <div class="kpi-tile">
        <div class="label">今日网页巡检</div>
        <div class="val num insp">
          <span :class="{ danger: inspection.hasFailures.value }">{{ inspection.label.value }}</span>
          <NmButton v-if="!readonly" size="sm" :disabled="inspection.running.value" @click="inspection.start(inspection.hasFailures.value)">
            {{ inspection.hasFailures.value ? "重测失败项" : "开始巡检" }}
          </NmButton>
        </div>
      </div>
    </div>

    <div class="overview-grid">
      <section class="table-card panel" :class="{ 'stale-dim': store.isStaleView }">
        <div class="panel-head">
          <h2>待处置异常与根因分析</h2>
          <span class="muted-text">点击直接定位并打开详情</span>
        </div>
        <p v-if="!rootFaults.length" class="quiet"><i class="dot" aria-hidden="true" />当前没有故障设备</p>
        <div class="cards">
          <button v-for="row in rootFaults" :key="row.key" type="button" class="fault-card" @click="focusRow(row)">
            <div class="fc-top">
              <strong class="fc-name"><i class="sq" aria-hidden="true" />{{ targetDisplayName(row) }}<span class="num">（{{ row.address }}）</span></strong>
              <span class="num fc-time">{{ formatCheckTime(row.check_time) }}</span>
            </div>
            <div class="fc-reason">
              {{ faultReason(row) }}
              <template v-if="suppressedUnder(row.name)"> · 已自动抑制下游 {{ suppressedUnder(row.name) }} 台连坐告警</template>
            </div>
          </button>
        </div>
      </section>

      <section class="table-card panel">
        <div class="panel-head"><h2>预警与资产维保提醒</h2></div>
        <p v-if="!warnRows.length && !warranty.length" class="quiet">暂无预警</p>
        <div class="cards">
          <button v-for="row in warnRows" :key="row.key" type="button" class="warn-card" @click="focusRow(row)">
            <div class="wc-title"><i class="tri" aria-hidden="true" />{{ (row.warnings ?? [])[0] }}</div>
            <div class="muted-text">{{ targetDisplayName(row) }}（{{ row.address }}）<template v-if="(row.warnings ?? []).length > 1"> · 另有 {{ (row.warnings ?? []).length - 1 }} 项</template></div>
          </button>
          <div v-for="w in warranty" :key="`${w.name}-${w.address}`" class="asset-card">
            <div class="ac-title">资产维保{{ w.days_left < 0 ? "已过期" : "临期" }}（{{ w.label }}）</div>
            <div class="muted-text">{{ [w.name, w.location, w.owner ? `负责人：${w.owner}` : ""].filter(Boolean).join(" · ") }}</div>
          </div>
        </div>
      </section>
    </div>

    <!-- AC-10: Password expiry reminder card (local mode only; never fabricates unknown expiry dates) -->
    <section
      v-if="!readonly && (expiringCredentials.length || expiringVaultState === 'locked')"
      class="table-card panel expiry-panel"
      data-test="password-expiry-card"
    >
      <div class="panel-head">
        <h2 class="expiry-title"><KeyRound :size="15" aria-hidden="true" />密码临期提醒</h2>
        <span class="muted-text">仅展示已配置有效期的凭据，未知有效期绝不估算到期日</span>
      </div>
      <div v-if="expiringVaultState === 'locked'" class="expiry-locked">
        <span class="muted-text">保险箱当前处于锁定状态，解锁后可查看密码临期提醒。</span>
        <NmButton size="sm" @click="router?.push({ path: '/targets', query: { credential: 'vault' } })">前往解锁</NmButton>
      </div>
      <div v-else class="cards">
        <button
          v-for="item in expiringCredentials"
          :key="`${item.set_id}-${item.slot}`"
          type="button"
          class="warn-card expiry-item"
          @click="openCredentialAsset(item.asset_id)"
        >
          <div class="wc-title">
            <span>{{ item.asset_name }}（槽位 {{ item.slot }}）</span>
            <span class="num" :class="item.days_left < 0 ? 'danger' : ''">
              {{ item.days_left < 0 ? `已过期 ${Math.abs(item.days_left)} 天` : `${item.days_left} 天后到期` }}
            </span>
          </div>
          <div class="muted-text num">
            到期日：{{ item.expires_at.slice(0, 10) }}<template v-if="item.username"> · 账号：{{ item.username }}</template>
          </div>
        </button>
      </div>
    </section>

    <section class="table-card stability" :class="{ 'stale-dim': store.isStaleView }">
      <div class="panel-head padded">
        <h2>近 24 小时稳定性排行</h2>
        <span class="muted-text">基于本地历史聚合，不发起额外网络探测；成功率最低的排在前面</span>
      </div>
      <p v-if="!stability.length" class="quiet padded">近 24 小时还没有检测记录</p>
      <table v-else class="nm-table">
        <thead>
          <tr>
            <th style="width: 22%">设备名称</th>
            <th style="width: 12%">分组</th>
            <th style="width: 9%; text-align: right">24h 采样</th>
            <th style="width: 9%; text-align: right">成功率</th>
            <th style="width: 10%; text-align: right">平均延迟</th>
            <th>逐小时（左旧右新）</th>
            <th class="col-time" style="width: 11%">最近检测</th>
          </tr>
        </thead>
        <tbody>
          <tr v-for="t in stability" :key="t.key" tabindex="0" @click="focus(t.key)" @keydown.enter="focus(t.key)">
            <td><span class="cell-ellipsis name" :title="t.name">{{ t.name }}</span></td>
            <td><span class="cell-ellipsis muted-text">{{ t.group || "-" }}</span></td>
            <td class="num" style="text-align: right">{{ t.total }}</td>
            <td class="num" style="text-align: right" :class="{ 'rate-bad': t.rate < 99, 'rate-down': t.rate < 90 }">{{ countPercent(t.rate / 100) }}</td>
            <td class="num" style="text-align: right">{{ formatLatency(t.avg_latency) }}</td>
            <td>
              <div class="heat" role="img" :aria-label="`${t.name} 近 24 小时逐小时状态`">
                <span v-for="h in hours" :key="h" class="heat-cell" :class="cellClass(t.key, h)" :title="cellTitle(t.key, h)" />
              </div>
            </td>
            <td class="col-time num muted-text">{{ formatCheckTime(t.last_check_time) }}</td>
          </tr>
        </tbody>
      </table>
      <div v-if="stabilityTotal > 12" class="more padded">
        <NmButton size="sm" variant="quiet" @click="showAllStability = !showAllStability">
          {{ showAllStability ? "收起" : `显示全部 ${stabilityTotal} 个` }}
        </NmButton>
      </div>
    </section>
  </main>
</template>

<style scoped>
.kpi-tile .val.danger, .danger { color: var(--danger); }
.insp { font-size: 17px; margin-top: 8px; display: flex; align-items: center; justify-content: space-between; gap: 8px; }
.panel { padding: 16px 18px; }
.panel-head { display: flex; justify-content: space-between; align-items: center; margin-bottom: 12px; gap: 12px; }
.panel-head h2 { font-size: 15px; font-weight: 600; margin: 0; }
.padded { padding: 14px 18px 10px; margin: 0; }
.stability .panel-head { border-bottom: 1px solid var(--line); }
.stability { margin-top: 16px; }
.cards { display: flex; flex-direction: column; gap: 10px; }
.quiet { margin: 0; color: var(--ink-secondary); font-size: 13px; display: flex; align-items: center; gap: 7px; }
.dot { width: 7px; height: 7px; border-radius: 50%; background: var(--ok); display: inline-block; }
.fault-card, .warn-card { text-align: left; font: inherit; color: inherit; cursor: pointer; border-radius: 10px; padding: 12px 14px; }
.fault-card { background: var(--danger-bg); border: 1px solid var(--danger-border); }
.fc-top { display: flex; justify-content: space-between; gap: 10px; }
.fc-name { color: var(--danger); display: inline-flex; align-items: center; gap: 7px; min-width: 0; }
.fc-name .num { font-weight: 500; }
.fc-time { font-size: 12px; color: var(--danger); flex-shrink: 0; }
.fc-reason { font-size: 12.5px; color: #7A1C24; margin-top: 4px; }
.sq { width: 8px; height: 8px; border-radius: 2px; background: var(--danger); display: inline-block; flex-shrink: 0; }
.warn-card { background: var(--warn-bg); border: 1px solid transparent; }
.wc-title { font-weight: 600; color: var(--warn); display: flex; align-items: center; gap: 7px; font-size: 13px; }
.tri { width: 0; height: 0; border-left: 5px solid transparent; border-right: 5px solid transparent; border-bottom: 8.5px solid var(--warn); display: inline-block; }
.asset-card { padding: 10px 12px; border-radius: 9px; background: var(--surface-2); font-size: 13px; }
.ac-title { font-weight: 600; }
.name { font-weight: 600; }
.rate-bad { color: var(--warn); font-weight: 600; }
.rate-down { color: var(--danger); }
.heat { display: grid; grid-template-columns: repeat(24, 1fr); gap: 2px; height: 14px; }
.heat-cell { border-radius: 2px; background: rgba(0, 0, 0, 0.06); }
.heat-cell.ok { background: rgba(36, 138, 61, 0.45); }
.heat-cell.mix { background: var(--warn); }
.heat-cell.down { background: var(--danger); }
.more { display: flex; justify-content: center; }
.expiry-panel { margin-top: 16px; }
.expiry-title { display: inline-flex; align-items: center; gap: 6px; }
.expiry-locked { display: flex; align-items: center; justify-content: space-between; gap: 12px; flex-wrap: wrap; }
.expiry-item .wc-title { justify-content: space-between; }
</style>
