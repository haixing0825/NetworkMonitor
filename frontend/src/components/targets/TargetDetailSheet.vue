<script setup lang="ts">
import { computed, onBeforeUnmount, ref, watch } from "vue";
import { api, encodeKey, isReadonlyMode } from "../../api/client";
import { showToast, toastError } from "../../composables/toast";
import { useMonitorStore } from "../../stores/monitor";
import type { TargetRow } from "../../types/monitor";
import { extractHost } from "../../utils/host";
import { launchExternalClient } from "../../utils/launcher";
import { CHECK_TYPE_LABELS, faultReason, formatCheckTime, formatLatency, groupLabel, targetDisplayName, uiStatus } from "../../utils/status";
import { percentText, SHARE_LABELS, type Shares } from "../../utils/availability";
import { maintenanceText, muteResult } from "../../utils/maintenance";
import MetricTrendChart, { type TrendPoint } from "../charts/MetricTrendChart.vue";
import NmButton from "../ui/NmButton.vue";
import NmSegmented from "../ui/NmSegmented.vue";
import NmSheet from "../ui/NmSheet.vue";
import { unknownHint, unknownText } from "../../utils/kinds";
import NmStatusBadge from "../ui/NmStatusBadge.vue";
import LiveDiagTerminal from "./LiveDiagTerminal.vue";

interface HistoryPoint { status: string; latency: number | null; check_time: string; metrics?: Record<string, unknown> | null }
interface SnmpInterface { index: number; name: string; oper_status: string; oper_code: number; speed?: string; in_mbps?: number | null; out_mbps?: number | null; errors?: number }
interface SnmpLive {
  ok?: boolean; error_msg?: string; vendor_label?: string; uptime?: string; sys_descr?: string;
  cpu_percent?: number | null; mem_percent?: number | null; temp_c?: number | null;
  fan_status?: string | null; psu_status?: string | null; hardware_issues?: string[]; interfaces?: SnmpInterface[];
}
interface Detail {
  summary: { total: number; up: number; down: number; avg_latency: number | null } & Shares;
  history: HistoryPoint[];
  transitions: { time: string; from_status: string; to_status: string; duration: string; error_msg: string }[];
  critical_ports: string[];
  warranty_days_left: number | null;
  snmp: SnmpLive | null;
  target: TargetRow;
  /** Devices that this one took the place of. */
  replaces?: { asset_id: string; name: string; asset_tag: string; retired_at: string }[];
}

const props = withDefaults(
  defineProps<{
    target: TargetRow | null;
    readonlyMode?: boolean;
    /** Persist whitelisted quick fields (notes, critical ports…); defaults to PATCH quick-meta. */
    onSaveQuickMeta?: (key: string, changes: Record<string, string>) => Promise<unknown>;
  }>(),
  { readonlyMode: () => isReadonlyMode(), onSaveQuickMeta: undefined },
);
const open = defineModel<boolean>("open", { default: false });
const emit = defineEmits<{ edit: [target: TargetRow]; endpoints: [target: TargetRow]; replace: [target: TargetRow]; claim: [target: TargetRow]; credentials: [target: TargetRow] }>();

const store = useMonitorStore();
const hours = ref("24");
const metric = ref("latency");
const detail = ref<Detail | null>(null);
const loading = ref(false);
const snmpLive = ref<SnmpLive | null>(null);
const snmpLoading = ref(false);
const notes = ref("");
const notesState = ref<"" | "saving" | "saved" | "error">("");
const criticalPorts = ref<string[]>([]);
const terminal = ref<InstanceType<typeof LiveDiagTerminal> | null>(null);
let notesTimer: ReturnType<typeof setTimeout> | null = null;

const row = computed<TargetRow | null>(() => {
  if (!props.target) return null;
  return store.targets.find((t) => t.key === props.target!.key) ?? props.target;
});
const assetBusy = ref(false);
const joinWith = ref("");
watch(() => row.value?.key, () => { joinWith.value = ""; });
const others = computed(() => store.targets.filter((t) => t.key !== row.value?.key).sort((a, b) => a.name.localeCompare(b.name, "zh")));
/** The ledger (number, place, owner, warranty) belongs to the device: its checks share it. */
async function setAsset(other: string | null): Promise<void> {
  if (!row.value || other === "") return;
  assetBusy.value = true;
  try {
    await api.put(`/targets/${encodeKey(row.value.key)}/asset`, { with: other });
    await store.fetchSnapshotOnce();
    joinWith.value = "";
    showToast(other ? "已归为同一台设备" : "已拆分为单独的设备");
  } catch (error) {
    toastError(error, "修改所属设备失败");
  } finally {
    assetBusy.value = false;
  }
}
const status = computed(() => (row.value ? uiStatus(row.value) : "unknown"));
const unknownLabelText = computed(() => (row.value && status.value === "unknown" ? unknownText(row.value) : ""));
const unknownHintText = computed(() => (row.value && status.value === "unknown" ? unknownHint(row.value) : ""));
const isSnmp = computed(() => row.value?.check_type === "snmp");
const host = computed(() => extractHost(String(row.value?.address ?? "")));

const metricOptions = computed(() => [
  { value: "latency", label: "延迟" },
  ...(isSnmp.value ? [{ value: "cpu", label: "CPU" }, { value: "mem", label: "内存" }, { value: "temp", label: "温度" }] : []),
]);
const METRIC_META: Record<string, { unit: string; label: string; color: string; setting: string }> = {
  latency: { unit: "ms", label: "延迟", color: "#0066CC", setting: "slow_warning_threshold_ms" },
  cpu: { unit: "%", label: "CPU", color: "#6E56CF", setting: "snmp_cpu_threshold" },
  mem: { unit: "%", label: "内存", color: "#248A3D", setting: "snmp_mem_threshold" },
  temp: { unit: "℃", label: "温度", color: "#B25000", setting: "snmp_temp_threshold" },
};
const meta = computed(() => METRIC_META[metric.value]);
const points = computed<TrendPoint[]>(() =>
  (detail.value?.history ?? []).map((p) => {
    let value: unknown = metric.value === "latency" ? p.latency : p.metrics?.[metric.value];
    if (p.status !== "up") value = null;
    const n = Number(value);
    return { time: p.check_time, value: value === null || value === undefined || !Number.isFinite(n) ? null : n };
  }),
);
const threshold = computed(() => {
  const v = Number(store.settings[meta.value.setting]);
  return Number.isFinite(v) && v > 0 ? v : null;
});

// Physical ports only for the panel; fall back to every interface when names are unusual.
const PHYSICAL = /(ethernet|^eth|^ge|^gi|^xge|^xe|^te|^fa|^10ge|^25ge|^40ge|^100ge|^port|^mgmt)/i;
const ports = computed(() => {
  const list = snmpLive.value?.interfaces ?? [];
  const physical = list.filter((i) => PHYSICAL.test(i.name.trim()));
  return (physical.length ? physical : list).slice(0, 96);
});
function portLabel(name: string): string {
  const m = name.match(/(\d+)\s*$/);
  return m ? m[1] : name.slice(0, 4);
}
function portClass(p: SnmpInterface): string {
  const critical = criticalPorts.value.includes(p.name);
  if (p.oper_code === 1) return "up";
  return critical ? "down-crit" : "down-idle";
}

const muteText = computed(() => maintenanceText(row.value?.maintenance));

async function loadDetail(): Promise<void> {
  if (!row.value || props.readonlyMode) return;
  loading.value = true;
  try {
    detail.value = await api.get<Detail>(`/targets/${encodeKey(row.value.key)}/detail`, { hours: hours.value });
    criticalPorts.value = [...(detail.value.critical_ports ?? [])];
  } catch (error) {
    toastError(error, "读取设备详情失败");
  } finally {
    loading.value = false;
  }
}

async function loadSnmpLive(): Promise<void> {
  if (!row.value) return;
  snmpLoading.value = true;
  try {
    const res = await api.get<Detail>(`/targets/${encodeKey(row.value.key)}/detail`, { hours: hours.value, snmp_live: true });
    detail.value = res;
    snmpLive.value = res.snmp;
    criticalPorts.value = [...(res.critical_ports ?? [])];
    if (res.snmp && res.snmp.ok === false) toastError(res.snmp.error_msg || "SNMP 读取失败");
  } catch (error) {
    toastError(error, "读取端口面板失败");
  } finally {
    snmpLoading.value = false;
  }
}

function saveQuick(changes: Record<string, string>): Promise<unknown> {
  const key = row.value!.key;
  if (props.onSaveQuickMeta) return props.onSaveQuickMeta(key, changes);
  return api.patch(`/targets/${encodeKey(key)}/quick-meta`, changes);
}

async function toggleCritical(port: SnmpInterface): Promise<void> {
  if (props.readonlyMode) return;
  const before = [...criticalPorts.value];
  const next = before.includes(port.name) ? before.filter((p) => p !== port.name) : [...before, port.name];
  criticalPorts.value = next;
  try {
    await saveQuick({ snmp_critical_ports: next.join(",") });
    showToast(next.includes(port.name) ? `已将 ${port.name} 设为关键端口` : `已取消关键端口 ${port.name}`);
  } catch (error) {
    criticalPorts.value = before;
    toastError(error, "保存关键端口失败");
  }
}

function onNotesInput(): void {
  if (notesTimer) clearTimeout(notesTimer);
  notesState.value = "saving";
  notesTimer = setTimeout(flushNotes, 800);
}
async function flushNotes(): Promise<void> {
  notesTimer = null;
  if (!row.value) return;
  try {
    await saveQuick({ notes: notes.value });
    notesState.value = "saved";
  } catch (error) {
    notesState.value = "error";
    toastError(error, "保存运维备注失败");
  }
}

async function launch(kind: "ssh" | "rdp" | "browser"): Promise<void> {
  const target = row.value;
  if (!target) return;
  open.value = false;
  const s = uiStatus(target);
  await launchExternalClient({
    asset_id: target.asset_id || undefined,
    check_id: target.check_id || undefined,
    target_key: target.key,
    address: target.address,
    protocol: kind === "browser" ? "HTTPS" : kind.toUpperCase(),
    legacyKind: kind,
    offline: s === "down" || s === "unknown" || s === "suppressed",
    deviceName: targetDisplayName(target),
  });
}

async function launchPrimary(): Promise<void> {
  const target = row.value;
  if (!target) return;
  open.value = false;
  const s = uiStatus(target);
  await launchExternalClient({
    asset_id: target.asset_id || undefined,
    check_id: target.check_id || undefined,
    target_key: target.key,
    address: target.address,
    offline: s === "down" || s === "unknown" || s === "suppressed",
    deviceName: targetDisplayName(target),
  });
}

async function mute(minutes: number): Promise<void> {
  try {
    const res = await api.post<{ target: TargetRow }>(`/targets/${encodeKey(row.value!.key)}/mute`, { minutes });
    await store.fetchSnapshotOnce();
    showToast(muteResult(res.target, !minutes, minutes ? `已静默 ${minutes} 分钟` : "已取消静默"));
  } catch (error) {
    toastError(error, "设置静默失败");
  }
}

watch([open, () => props.target?.key], ([isOpen, key], [wasOpen, oldKey]) => {
  if (!isOpen) {
    if (notesTimer) { clearTimeout(notesTimer); void flushNotes(); }
    void terminal.value?.stop();
    return;
  }
  if (isOpen && (!wasOpen || key !== oldKey)) {
    detail.value = null;
    snmpLive.value = null;
    metric.value = "latency";
    notes.value = String(row.value?.notes ?? "");
    notesState.value = "";
    criticalPorts.value = String(row.value?.snmp_critical_ports ?? "").split(/[,，\n]/).map((s) => s.trim()).filter(Boolean);
    void loadDetail();
  }
}, { immediate: true });
watch(hours, () => { void loadDetail(); });

onBeforeUnmount(() => { if (notesTimer) { clearTimeout(notesTimer); void flushNotes(); } });

defineExpose({ startDiag: (kind: "ping" | "traceroute") => terminal.value?.start(kind) });
</script>

<template>
  <NmSheet v-model:open="open" :title="targetDisplayName(row)" :width="600">
    <template #title>
      <NmStatusBadge v-if="row" :status="status" icon-only />
      <span>{{ targetDisplayName(row) }}</span>
    </template>
    <template #meta>
      <span class="num">{{ row?.address }}</span>
      <span class="proto-chip">{{ CHECK_TYPE_LABELS[String(row?.check_type)] ?? row?.check_type }}</span>
      <span v-if="row && groupLabel(row)">{{ groupLabel(row) }}</span>
      <span v-if="muteText" class="mute-tag">{{ muteText }}</span>
    </template>
    <template v-if="!readonlyMode && row" #actions>
      <NmButton size="sm" variant="primary" @click="launchPrimary">一键外部登录</NmButton>
      <NmButton size="sm" @click="emit('credentials', row)">双密码凭据</NmButton>
      <NmButton size="sm" data-test="detail-edit-endpoints" @click="emit('endpoints', row)">登录入口配置</NmButton>
      <NmButton size="sm" @click="emit('edit', row)">编辑目标</NmButton>
      <NmButton size="sm" @click="launch('ssh')">SSH 终端</NmButton>
      <NmButton size="sm" @click="launch('rdp')">远程桌面</NmButton>
      <NmButton v-if="row.check_type === 'http'" size="sm" @click="launch('browser')">浏览器打开</NmButton>
      <NmButton v-if="row.muted" size="sm" variant="quiet" @click="mute(0)">取消静默</NmButton>
      <NmButton v-else size="sm" variant="quiet" @click="mute(30)">静默 30 分钟</NmButton>
    </template>

    <template v-if="row">
      <section class="sheet-card">
        <div class="facts">
          <div><span class="muted-text">当前状态</span><span :title="unknownHintText || undefined"><NmStatusBadge :status="status" :label="unknownLabelText" /></span><span v-if="unknownHintText" class="muted-text unknown-hint">{{ unknownHintText }}</span></div>
          <div><span class="muted-text">响应延迟</span><strong class="num">{{ formatLatency(row.latency) }}</strong></div>
          <div><span class="muted-text">最近检测</span><strong class="num">{{ formatCheckTime(row.check_time) }}</strong></div>
          <template v-if="detail">
            <div v-for="[name, label, hint] in SHARE_LABELS" :key="name" :title="hint" :data-share="name">
              <span class="muted-text">{{ hours }}h {{ label }}</span><strong class="num">{{ percentText(detail.summary[name]) }}</strong>
            </div>
            <div><span class="muted-text">{{ hours }}h 平均延迟</span><strong class="num">{{ formatLatency(detail.summary.avg_latency) }}</strong></div>
            <div><span class="muted-text">{{ hours }}h 故障采样</span><strong class="num">{{ detail.summary.down }}/{{ detail.summary.total }}</strong></div>
          </template>
        </div>
        <p v-if="faultReason(row)" class="reason" :class="`reason-${status}`">{{ faultReason(row) }}</p>
      </section>

      <section v-if="!readonlyMode">
        <div class="sheet-section-head">
          <span class="sheet-section-title">趋势</span>
          <div class="trend-controls">
            <NmSegmented v-if="metricOptions.length > 1" v-model="metric" label="指标" :options="metricOptions" />
            <NmSegmented v-model="hours" label="时间范围" :options="[{ value: '1', label: '1h' }, { value: '6', label: '6h' }, { value: '24', label: '24h' }]" />
          </div>
        </div>
        <div class="sheet-card chart-card" :class="{ 'is-loading': loading }">
          <MetricTrendChart :points="points" :unit="meta.unit" :label="meta.label" :color="meta.color" :threshold="threshold" />
        </div>
      </section>

      <section v-if="isSnmp && !readonlyMode">
        <div class="sheet-section-head">
          <span class="sheet-section-title">端口面板与硬件</span>
          <NmButton size="sm" :loading="snmpLoading" @click="loadSnmpLive">{{ snmpLive ? "刷新" : "读取端口面板" }}</NmButton>
        </div>
        <div v-if="snmpLive && snmpLive.ok !== false" class="sheet-card">
          <div class="facts hw">
            <div><span class="muted-text">CPU</span><strong class="num">{{ snmpLive.cpu_percent ?? "-" }}{{ snmpLive.cpu_percent != null ? "%" : "" }}</strong></div>
            <div><span class="muted-text">内存</span><strong class="num">{{ snmpLive.mem_percent ?? "-" }}{{ snmpLive.mem_percent != null ? "%" : "" }}</strong></div>
            <div><span class="muted-text">温度</span><strong class="num">{{ snmpLive.temp_c ?? "-" }}{{ snmpLive.temp_c != null ? "℃" : "" }}</strong></div>
            <div><span class="muted-text">风扇</span><strong>{{ snmpLive.fan_status || "-" }}</strong></div>
            <div><span class="muted-text">电源</span><strong>{{ snmpLive.psu_status || "-" }}</strong></div>
            <div><span class="muted-text">运行时长</span><strong class="num">{{ snmpLive.uptime || "-" }}</strong></div>
          </div>
          <ul v-if="snmpLive.hardware_issues?.length" class="hw-issues">
            <li v-for="issue in snmpLive.hardware_issues" :key="issue">▲ {{ issue }}</li>
          </ul>
          <template v-if="ports.length">
            <p class="muted-text port-hint">点击端口设为 / 取消关键端口（★），关键端口断开会触发告警。</p>
            <div class="port-grid" role="list">
              <button v-for="p in ports" :key="p.index" type="button" role="listitem" class="port-cell num" :class="portClass(p)"
                      :title="`${p.name} · ${p.oper_status}${p.speed ? ' · ' + p.speed : ''}${criticalPorts.includes(p.name) ? ' · 关键端口' : ''}`"
                      :aria-pressed="criticalPorts.includes(p.name)" @click="toggleCritical(p)">
                {{ portLabel(p.name) }}
                <span v-if="criticalPorts.includes(p.name)" class="port-star-dot" aria-hidden="true" />
              </button>
            </div>
          </template>
        </div>
        <p v-else-if="snmpLive" class="reason reason-down">{{ snmpLive.error_msg || "SNMP 读取失败" }}</p>
      </section>

      <section v-if="!readonlyMode && host">
        <div class="sheet-section-head"><span class="sheet-section-title">实时排障</span><span class="muted-text num">{{ host }}</span></div>
        <LiveDiagTerminal ref="terminal" :host="host" />
      </section>

      <section v-if="detail?.transitions?.length">
        <div class="sheet-section-head"><span class="sheet-section-title">状态变化</span></div>
        <ol class="timeline">
          <li v-for="(t, i) in detail.transitions" :key="i">
            <span class="num muted-text">{{ formatCheckTime(t.time) }}</span>
            <NmStatusBadge :status="t.to_status" />
            <span class="muted-text">此前{{ t.from_status === "up" ? "正常" : t.from_status === "down" ? "故障" : "未知" }}持续 {{ t.duration }}</span>
            <span v-if="t.error_msg && t.to_status === 'down'" class="cell-ellipsis tl-err" :title="t.error_msg">{{ t.error_msg }}</span>
          </li>
        </ol>
      </section>

      <section v-if="!readonlyMode" class="device">
        <div class="sheet-section-head">
          <span class="sheet-section-title">所属设备</span>
          <NmButton size="sm" @click="emit('replace', row)">更换硬件…</NmButton>
        </div>
        <div class="sheet-card">
          <p v-if="row.unclaimed?.length">待认领：{{ row.unclaimed.map((m) => `${m.label}（「${m.name}」）`).join("；") }}。<button type="button" class="link-btn" @click="emit('claim', row)">确认归属…</button></p>
          <p v-if="row.asset_checks?.length">同一台设备的其他检查项：{{ row.asset_checks.map((c) => `「${c.name}」`).join("、") }}。<button type="button" class="link-btn" :disabled="assetBusy" @click="setAsset(null)">拆分为单独的设备</button></p>
          <div v-else class="join">
            <label for="same-device">与其他目标是同一台设备时，资产编号、位置、负责人和维保以所选目标为准</label>
            <div class="join-row">
              <select id="same-device" v-model="joinWith" class="apple-select" :disabled="assetBusy">
                <option value="">选择目标…</option>
                <option v-for="t in others" :key="t.key" :value="t.key">{{ t.name }}（{{ t.address }}）</option>
              </select>
              <NmButton size="sm" :disabled="!joinWith" :loading="assetBusy" @click="setAsset(joinWith)">归为同一台</NmButton>
            </div>
          </div>
          <p v-for="old in detail?.replaces ?? []" :key="old.asset_id" class="muted-text">{{ formatCheckTime(old.retired_at) }} 更换了硬件，原设备{{ old.asset_tag ? `资产编号 ${old.asset_tag}` : "没有资产编号" }}</p>
        </div>
      </section>

      <section v-if="!readonlyMode">
        <div class="sheet-section-head">
          <span class="sheet-section-title">运维备注</span>
          <span class="muted-text" role="status">{{ notesState === "saving" ? "保存中…" : notesState === "saved" ? "已自动保存" : notesState === "error" ? "保存失败" : "" }}</span>
        </div>
        <textarea v-model="notes" class="notes" rows="3" maxlength="2000" placeholder="记录机柜位置、厂商工单号、处置经验…（自动保存）" @input="onNotesInput" />
      </section>
    </template>
  </NmSheet>
</template>

<style scoped>
.device .sheet-card { display: grid; gap: 8px; font-size: 13px; }
.device p { margin: 0; overflow-wrap: anywhere; }
.join { display: grid; gap: 6px; font-size: 12.5px; color: var(--ink-secondary); }
.join-row { display: flex; gap: 8px; align-items: center; }
.join-row select { flex: 1; min-width: 0; }
.link-btn { border: 0; background: none; padding: 0; color: var(--accent); font-size: 13px; cursor: pointer; }
.facts { display: grid; grid-template-columns: repeat(3, 1fr); gap: 10px 14px; }
.facts > div { display: flex; flex-direction: column; gap: 2px; min-width: 0; }
.facts strong { font-weight: 600; color: var(--ink); }
.reason { margin: 10px 0 0; font-size: 13px; }
.reason-down { color: var(--danger); }
.reason-warn { color: var(--warn); }
.reason-suppressed { color: var(--suppressed); }
.reason-up, .reason-unknown, .reason-disabled { color: var(--ink-secondary); }
.trend-controls { display: flex; gap: 8px; }
.chart-card { padding: 8px 6px 4px; }
.chart-card.is-loading { opacity: 0.6; }
.hw { margin-bottom: 10px; }
.hw-issues { margin: 0 0 10px; padding: 0; list-style: none; color: var(--warn); font-size: 13px; }
.port-hint { margin: 4px 0; }
.port-cell { font-family: var(--font-num); color: var(--ink); }
.mute-tag { color: var(--warn); }
.timeline { list-style: none; margin: 0; padding: 0; display: flex; flex-direction: column; gap: 6px; font-size: 13px; }
.timeline li { display: grid; grid-template-columns: 92px auto 1fr; gap: 10px; align-items: center; }
.timeline .tl-err { grid-column: 2 / -1; color: var(--ink-secondary); font-size: 12px; }
.notes { width: 100%; resize: vertical; border-radius: var(--r-control); border: 1px solid var(--line-strong); padding: 8px 10px; font: 13px/1.5 var(--font-ui); color: var(--ink); background: var(--surface); }
.notes:focus { outline: none; border-color: var(--accent); box-shadow: 0 0 0 3px var(--accent-soft); }
</style>
