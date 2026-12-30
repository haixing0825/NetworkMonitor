<script setup lang="ts">
import { computed, inject, ref, watch } from "vue";
import { routerKey } from "vue-router";
import { ExternalLink, Wrench } from "lucide-vue-next";
import { api, isReadonlyMode } from "../api/client";
import { toastError } from "../composables/toast";
import { useMonitorStore } from "../stores/monitor";
import type { TargetRow } from "../types/monitor";
import { launchExternalClient } from "../utils/launcher";
import { faultReason, formatCheckTime, targetDisplayName, uiStatus } from "../utils/status";
import NmButton from "../components/ui/NmButton.vue";
import NmSegmented from "../components/ui/NmSegmented.vue";
import NmStatusBadge from "../components/ui/NmStatusBadge.vue";

interface Incident {
  incident_key: string;
  target_key: string;
  asset_id?: string;
  endpoint_id?: string;
  name: string;
  address: string;
  check_type: string;
  started_at: string;
  recovered_at: string | null;
  duration_minutes: number | null;
  error_msg: string;
  resolution: string;
}

interface ReportData {
  total_incidents: number;
  incidents: Incident[];
}

const store = useMonitorStore();
const router = inject(routerKey, null);
const readonly = isReadonlyMode();
const days = ref("7");
const loading = ref(false);
const report = ref<ReportData | null>(null);

const activeFaults = computed(() =>
  store.targets.filter((t) => {
    const s = uiStatus(t);
    return s === "down" || s === "suppressed" || s === "warn";
  }),
);

async function loadIncidents(): Promise<void> {
  if (readonly) return;
  loading.value = true;
  try {
    report.value = await api.get<ReportData>("/data/incidents", { days: days.value });
  } catch (error) {
    toastError(error, "读取告警历史失败");
  } finally {
    loading.value = false;
  }
}

watch(days, () => { void loadIncidents(); }, { immediate: true });

const fmt = (t: string | null) => (t ? t.replace("T", " ").slice(0, 16) : "—");

function durationText(i: Incident): string {
  if (i.duration_minutes == null) return "持续中";
  const m = i.duration_minutes;
  return m >= 60 ? `${Math.floor(m / 60)} 小时 ${m % 60} 分` : `${m} 分钟`;
}

function openTarget(key: string): void {
  void router?.push({ path: "/targets", query: { focus: key } });
}

function openTargetCredentials(row: TargetRow): void {
  void router?.push({ path: "/targets", query: { credential: row.asset_id || row.key } });
}

async function launchTarget(row: TargetRow, mode?: "auto" | "external"): Promise<void> {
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

async function launchIncident(i: Incident, mode?: "auto" | "external"): Promise<void> {
  const matched =
    store.targets.find((t) => t.key === i.target_key || (Boolean(t.check_id) && t.check_id === i.target_key)) ??
    store.targets.find((t) => t.name === i.name && t.address === i.address) ??
    null;
  const offline = matched ? ["down", "unknown", "suppressed"].includes(uiStatus(matched)) : !i.recovered_at;
  await launchExternalClient({
    asset_id: i.asset_id || matched?.asset_id || undefined,
    endpoint_id: i.endpoint_id || undefined,
    check_id: matched?.check_id || undefined,
    target_key: i.target_key,
    address: i.address || matched?.address,
    offline,
    deviceName: i.name,
    ...(mode ? { mode } : {}),
  });
}
</script>

<template>
  <main class="page-body">
    <div class="page-header">
      <div>
        <h1 class="page-title">告警中心</h1>
        <p class="page-subtitle">集中处置当前活跃告警与近期故障归档；可一键唤起外部客户端快速排查。</p>
      </div>
      <div class="page-actions">
        <NmButton v-if="!readonly" @click="router?.push('/tools')">
          <Wrench :size="14" aria-hidden="true" />
          <span>运维工具</span>
        </NmButton>
        <NmSegmented v-model="days" label="归档范围" :options="[{ value: '7', label: '近 7 天' }, { value: '30', label: '近 30 天' }]" />
      </div>
    </div>

    <section class="table-card block" :class="{ 'stale-dim': store.isStaleView }">
      <div class="block-head">
        <h2>活跃异常与预警（{{ activeFaults.length }}）</h2>
        <span class="muted-text">故障根因排在最前</span>
      </div>
      <div v-if="!activeFaults.length" class="empty-box compact-empty">
        <p>当前没有活跃告警，所有设备状态平稳。</p>
      </div>
      <div v-else class="table-scroll">
        <table class="nm-table" data-testid="active-alerts-table">
          <thead>
            <tr>
              <th style="width: 112px">状态</th>
              <th style="width: 180px">设备名称</th>
              <th style="width: 170px">地址</th>
              <th>告警原因</th>
              <th class="col-time" style="width: 96px">最近检测</th>
              <th v-if="!readonly" style="width: 180px">快捷处置</th>
            </tr>
          </thead>
          <tbody>
            <tr v-for="row in activeFaults" :key="row.key" :class="{ 'row-down': uiStatus(row) === 'down' }" @click="openTarget(row.key)">
              <td><NmStatusBadge :status="uiStatus(row)" /></td>
              <td><span class="cell-ellipsis name" :title="targetDisplayName(row)">{{ targetDisplayName(row) }}</span></td>
              <td><span class="cell-ellipsis num" :title="row.address">{{ row.address }}</span></td>
              <td><span class="cell-ellipsis reason" :title="faultReason(row)">{{ faultReason(row) || "-" }}</span></td>
              <td class="col-time num muted-text">{{ formatCheckTime(row.check_time) }}</td>
              <td v-if="!readonly" class="action-cell" @click.stop>
                <NmButton size="sm" variant="quiet" data-test="alert-launch-btn" @click="launchTarget(row)">
                  <ExternalLink :size="13" aria-hidden="true" />
                  <span>登录</span>
                </NmButton>
                <NmButton size="sm" variant="quiet" title="使用外部客户端打开" data-test="alert-external-btn" @click="launchTarget(row, 'external')">外部</NmButton>
                <NmButton size="sm" variant="quiet" @click="openTargetCredentials(row)">凭据</NmButton>
              </td>
            </tr>
          </tbody>
        </table>
      </div>
    </section>

    <section class="table-card block">
      <div class="block-head">
        <h2>近期故障归档（{{ report?.total_incidents ?? 0 }}）</h2>
        <NmButton v-if="!readonly" size="sm" variant="quiet" @click="router?.push('/data')">前往运维报告与复盘 →</NmButton>
      </div>
      <div v-if="loading && !report" class="empty-box compact-empty"><p>正在加载故障归档…</p></div>
      <div v-else-if="report && !report.incidents.length" class="empty-box compact-empty"><p>近 {{ days }} 天无故障归档记录。</p></div>
      <div v-else-if="report" class="table-scroll">
        <table class="nm-table" data-testid="alerts-incident-table">
          <thead>
            <tr>
              <th style="width: 200px">设备</th>
              <th style="width: 164px; min-width: 164px">开始时间</th>
              <th style="width: 164px; min-width: 164px">恢复时间</th>
              <th style="width: 96px">持续时长</th>
              <th>故障原因</th>
              <th v-if="!readonly" style="width: 120px">操作</th>
            </tr>
          </thead>
          <tbody>
            <tr v-for="item in report.incidents" :key="item.incident_key">
              <td>
                <span class="cell-ellipsis name" :title="item.name">{{ item.name }}</span>
                <span class="cell-ellipsis num muted-text" :title="item.address">{{ item.address }}</span>
              </td>
              <td class="num col-dt">{{ fmt(item.started_at) }}</td>
              <td class="num col-dt">{{ fmt(item.recovered_at) }}</td>
              <td :class="{ bad: item.duration_minutes == null }">{{ durationText(item) }}</td>
              <td><span class="cell-ellipsis muted-text" :title="item.error_msg">{{ item.error_msg || "-" }}</span></td>
              <td v-if="!readonly" class="action-cell">
                <NmButton size="sm" variant="quiet" data-test="incident-launch-btn" @click="launchIncident(item)">
                  <ExternalLink :size="13" aria-hidden="true" />
                  <span>登录</span>
                </NmButton>
                <NmButton size="sm" variant="quiet" title="使用外部客户端打开" @click="launchIncident(item, 'external')">外部</NmButton>
              </td>
            </tr>
          </tbody>
        </table>
      </div>
    </section>
  </main>
</template>

<style scoped>
.block { margin-bottom: 18px; }
.block-head { display: flex; align-items: center; justify-content: space-between; gap: 12px; padding: 14px 16px 10px; flex-wrap: wrap; border-bottom: 1px solid var(--line); }
.block-head h2 { margin: 0; font-size: 15px; font-weight: 600; }
.compact-empty { padding: 28px 20px; }
.compact-empty p { margin: 0; }
.name { font-weight: 600; }
.reason { color: var(--danger); }
.bad { color: var(--danger); font-weight: 600; }
.action-cell { display: flex; align-items: center; gap: 4px; }
.col-dt { white-space: nowrap; min-width: 164px; overflow: visible !important; text-overflow: clip !important; }
</style>
