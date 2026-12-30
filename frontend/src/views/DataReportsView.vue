<script setup lang="ts">
import { computed, ref, watch } from "vue";
import { ExternalLink } from "lucide-vue-next";
import { api, encodeKey, isReadonlyMode } from "../api/client";
import { showToast, toastError } from "../composables/toast";
import { useMonitorStore } from "../stores/monitor";
import { percentText, SHARE_LABELS, type Shares } from "../utils/availability";
import { launchExternalClient } from "../utils/launcher";
import ConflictList from "../components/targets/ConflictList.vue";
import { decisionsOf, questionOf, type ImportItem } from "../utils/identity";
import NmButton from "../components/ui/NmButton.vue";
import NmDialog from "../components/ui/NmDialog.vue";
import NmSegmented from "../components/ui/NmSegmented.vue";
import NmSettingsGroup from "../components/ui/NmSettingsGroup.vue";
import NmSettingsRow from "../components/ui/NmSettingsRow.vue";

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
interface ReportData { generated_at: string; days: number; total_targets: number; overall_availability: number | null; overall?: Shares; total_incidents: number; incidents: Incident[] }

const store = useMonitorStore();
const readonly = isReadonlyMode();
const days = ref("7");
/** Local-only opt-in: HTML ops report omits review conclusions by default unless explicitly requested. */
const includeResolution = ref(false);
const report = ref<ReportData | null>(null);
const loading = ref(false);
const reviewing = ref<Incident | null>(null);
const conclusion = ref("");
const savingReview = ref(false);
const fileInput = ref<HTMLInputElement | null>(null);
const pendingFile = ref<File | null>(null);
interface BundlePreview { targets: number; warnings: string[]; conflicts?: ImportItem[]; kept?: number; added?: number; gone?: string[] }
const preview = ref<BundlePreview | null>(null);
const chosen = ref<Record<string, string>>({});
const questions = computed(() => (preview.value?.conflicts ?? []).map(questionOf));
const restoring = ref(false);

async function load(): Promise<void> {
  loading.value = true;
  try {
    report.value = await api.get<ReportData>("/data/incidents", { days: days.value });
  } catch (e) {
    toastError(e, "读取故障归档失败");
  } finally {
    loading.value = false;
  }
}
watch(days, load, { immediate: true });

const ongoing = computed(() => (report.value?.incidents ?? []).filter((i) => !i.recovered_at).length);
const fmt = (t: string | null) => (t ? t.replace("T", " ").slice(0, 16) : "—");
function duration(i: Incident): string {
  if (i.duration_minutes == null) return "持续中";
  const m = i.duration_minutes;
  return m >= 60 ? `${Math.floor(m / 60)} 小时 ${m % 60} 分` : `${m} 分钟`;
}

function openReview(i: Incident): void {
  reviewing.value = i;
  conclusion.value = i.resolution;
}

async function launchIncidentDevice(i: Incident): Promise<void> {
  if (readonly) return;
  const matched =
    store.targets.find((t) => t.key === i.target_key || (Boolean(t.check_id) && t.check_id === i.target_key)) ??
    store.targets.find((t) => t.name === i.name && t.address === i.address) ??
    null;
  await launchExternalClient({
    asset_id: i.asset_id || matched?.asset_id || undefined,
    endpoint_id: i.endpoint_id || undefined,
    check_id: matched?.check_id || undefined,
    target_key: i.target_key,
    address: i.address || matched?.address,
    offline: !i.recovered_at,
    deviceName: i.name,
  });
}
const reviewOpen = computed({ get: () => reviewing.value !== null, set: (v: boolean) => { if (!v) reviewing.value = null; } });
async function saveReview(): Promise<void> {
  if (!reviewing.value) return;
  savingReview.value = true;
  try {
    const r = await api.put<{ conclusion: string }>(`/data/incidents/${encodeKey(reviewing.value.incident_key)}/review`, { conclusion: conclusion.value });
    reviewing.value.resolution = r.conclusion;
    reviewing.value = null;
    showToast("复盘结论已保存，将写入运维月报");
  } catch (e) {
    toastError(e, "保存复盘结论失败");
  } finally {
    savingReview.value = false;
  }
}

const downloads = computed(() => {
  const htmlQuery: Record<string, string> = { days: days.value };
  if (!readonly && includeResolution.value) {
    htmlQuery.include_resolution = "true";
  }
  return [
    {
      key: "ops-report",
      title: "运维月报（HTML，可打印）",
      room: "report",
      desc:
        !readonly && includeResolution.value
          ? `近 ${days.value} 天可用率、故障明细与复盘结论。`
          : `近 ${days.value} 天可用率与故障明细（默认不含复盘结论）。`,
      href: api.url("/data/ops-report.html", htmlQuery),
    },
    { key: "history", title: "检测历史 CSV", room: "history", desc: "全部目标的历史检测记录（UTF-8 BOM，Excel 可直接打开）。", href: api.url("/data/export-history.csv") },
    { key: "availability", title: "可用率 CSV", room: "report", desc: `近 ${days.value} 天各设备的可用率、覆盖率、未知与维护占比。`, href: api.url("/data/export-availability.csv", { days: days.value }) },
    { key: "inspection", title: "今日网页巡检 CSV", room: "", desc: "今天的网页巡检结果与失败原因。", href: api.url("/data/export-today-inspection.csv") },
    { key: "assets", title: "资产台账 CSV", room: "", desc: "设备名称、地址、位置、负责人、资产编号与维保日期。", href: api.url("/data/export-assets.csv") },
  ];
});

/** The browser says nothing of a download that is refused, so ask first. */
async function download(event: MouseEvent, room: string): Promise<void> {
  if (!room) return;
  event.preventDefault();
  const { href } = event.currentTarget as HTMLAnchorElement;
  try {
    const { refused } = await api.get<{ refused?: string }>("/data/room", { file: room });
    if (refused) {
      showToast(refused, "error");
      return;
    }
  } catch (error) {
    toastError(error);
    return;
  }
  const link = document.createElement("a");
  link.href = href;
  link.download = "";
  link.click();
}

function pickBundle(): void {
  fileInput.value?.click();
}
async function onBundleChosen(event: Event): Promise<void> {
  const file = (event.target as HTMLInputElement).files?.[0];
  (event.target as HTMLInputElement).value = "";
  if (!file) return;
  pendingFile.value = file;
  preview.value = null;
  chosen.value = {};
  try {
    preview.value = await uploadBundle(file, true);
  } catch (e) {
    pendingFile.value = null;
    toastError(e, "无法读取配置包");
  }
}
function uploadBundle(file: File, dryRun: boolean): Promise<BundlePreview> {
  const body = new FormData();
  body.append("file", file);
  if (Object.keys(chosen.value).length) body.append("decisions", JSON.stringify(decisionsOf(chosen.value)));
  return api.upload<BundlePreview>("/data/config-bundle/import", body, { dry_run: dryRun ? "true" : "false" });
}
const restoreOpen = computed({ get: () => preview.value !== null, set: (v: boolean) => { if (!v) { preview.value = null; pendingFile.value = null; } } });
async function restore(): Promise<void> {
  if (!pendingFile.value) return;
  restoring.value = true;
  try {
    const r = await uploadBundle(pendingFile.value, false);
    preview.value = null;
    pendingFile.value = null;
    showToast(`配置已恢复：${r.targets} 个监控目标${r.warnings.length ? `；${r.warnings.join("；")}` : ""}`);
    store.scheduleRefresh();
  } catch (e) {
    toastError(e, "恢复配置失败");
  } finally {
    restoring.value = false;
  }
}
</script>

<template>
  <main class="page-body">
    <div class="page-header">
      <div>
        <h1 class="page-title">数据与报告</h1>
        <p class="page-subtitle">故障归档与复盘、运维月报、CSV 导出，以及配置包备份与恢复。</p>
      </div>
      <div class="page-actions">
        <NmSegmented v-model="days" label="统计周期" :options="[{ value: '7', label: '近 7 天' }, { value: '30', label: '近 30 天' }]" />
      </div>
    </div>

    <section class="table-card block">
      <div class="block-head">
        <h2>故障归档与复盘</h2>
        <div v-if="report" class="kpis">
          <span v-for="[name, label, hint] in SHARE_LABELS" :key="name" :title="`${hint}；各设备的平均值`" :data-share="name">
            {{ name === "availability" ? "整体可用率" : label }} <b class="num">{{ percentText(name === "availability" ? report.overall_availability : report.overall?.[name]) }}</b>
          </span>
          <span>故障 <b class="num">{{ report.total_incidents }}</b> 次</span>
          <span v-if="ongoing">其中 <b class="num bad">{{ ongoing }}</b> 次仍未恢复</span>
        </div>
      </div>
      <div v-if="loading && !report" class="empty-box"><p>正在统计…</p></div>
      <div v-else-if="report && !report.incidents.length" class="empty-box"><h3>近 {{ days }} 天没有故障</h3><p>所有监控目标运行平稳。</p></div>
      <table v-else-if="report" class="nm-table" data-testid="incident-table">
        <thead><tr><th>设备</th><th style="width: 158px">开始</th><th style="width: 158px">恢复</th><th style="width: 92px">时长</th><th>原因</th><th>复盘结论</th></tr></thead>
        <tbody>
          <tr v-for="i in report.incidents" :key="i.incident_key">
            <td class="device"><span :title="i.name">{{ i.name }}</span><div class="num muted-text" :title="i.address">{{ i.address }} · {{ i.check_type }}</div></td>
            <td class="num col-dt">{{ fmt(i.started_at) }}</td>
            <td class="num col-dt">{{ fmt(i.recovered_at) }}</td>
            <td :class="{ bad: i.duration_minutes == null }">{{ duration(i) }}</td>
            <td class="reason">{{ i.error_msg }}</td>
            <td class="review">
              <span v-if="i.resolution" class="resolution">{{ i.resolution }}</span>
              <div class="review-actions">
                <NmButton size="sm" variant="quiet" @click="openReview(i)">{{ i.resolution ? "修改" : "填写复盘" }}</NmButton>
                <NmButton v-if="!readonly" size="sm" variant="quiet" data-test="report-incident-launch" @click="launchIncidentDevice(i)">
                  <ExternalLink :size="13" aria-hidden="true" />
                  <span>外部登录</span>
                </NmButton>
              </div>
            </td>
          </tr>
        </tbody>
      </table>
    </section>

    <div class="cols">
      <NmSettingsGroup title="报告与导出">
        <NmSettingsRow v-for="d in downloads" :key="d.key" :title="d.title" :description="d.desc">
          <div class="export-row-actions">
            <label v-if="!readonly && d.key === 'ops-report'" class="report-opt">
              <input v-model="includeResolution" type="checkbox" data-test="include-resolution-checkbox" />
              <span>含复盘结论</span>
            </label>
            <a class="link-btn" :href="d.href" download @click="download($event, d.room)">下载</a>
          </div>
        </NmSettingsRow>
      </NmSettingsGroup>
      <NmSettingsGroup title="配置包备份与恢复" footer="配置包包含监控目标、系统设置与拓扑布局。脱敏导出会清空机器人密钥、SNMP 团体名与访问密码，适合发给他人排查问题。">
        <NmSettingsRow title="完整备份" description="用于本机迁移或重装恢复（含密钥）。">
          <a class="link-btn" :href="api.url('/data/config-bundle.zip')" download>下载 ZIP</a>
        </NmSettingsRow>
        <NmSettingsRow title="脱敏导出" description="去除全部密钥与密码。">
          <a class="link-btn" :href="api.url('/data/config-bundle.zip', { redacted: 'true' })" download>下载 ZIP</a>
        </NmSettingsRow>
        <NmSettingsRow title="上传恢复" description="先预览将导入的内容，确认后覆盖当前配置。">
          <NmButton size="sm" @click="pickBundle">选择配置包…</NmButton>
          <input ref="fileInput" type="file" accept=".zip,application/zip" hidden data-testid="bundle-input" @change="onBundleChosen" />
        </NmSettingsRow>
      </NmSettingsGroup>
    </div>

    <NmDialog v-model:open="reviewOpen" title="复盘结论" :description="reviewing ? `${reviewing.name} · ${fmt(reviewing.started_at)} 开始的故障` : ''" confirm-text="保存" :busy="savingReview" @confirm="saveReview">
      <textarea v-model="conclusion" class="nm-input review-input" rows="4" maxlength="2000" placeholder="故障原因、处理过程与改进措施，将写入运维月报。" aria-label="复盘结论" />
    </NmDialog>
    <NmDialog v-model:open="restoreOpen" title="恢复配置包" :description="preview ? `将用「${pendingFile?.name}」中的 ${preview.targets} 个监控目标和系统设置覆盖当前配置，此操作无法撤销；建议先下载一份完整备份。` : ''" confirm-text="确认恢复" danger :busy="restoring" @confirm="restore">
      <ul v-if="preview?.warnings.length" class="warn-list"><li v-for="w in preview.warnings" :key="w">{{ w }}</li></ul>
      <p v-if="preview?.gone?.length" class="gone">配置包中没有的现有目标将停止监控（历史保留）：{{ preview.gone.join("、") }}</p>
      <div v-if="questions.length" class="matches">
        <p>有 {{ questions.length }} 个目标可能是现有设备，请选择如何处理：</p>
        <ConflictList v-model="chosen" :questions="questions" />
      </div>
    </NmDialog>
  </main>
</template>

<style scoped>
.gone, .matches p { font-size: 13px; margin: 8px 0; overflow-wrap: anywhere; }
.gone { max-height: 96px; overflow: auto; }
.matches { max-height: 40vh; overflow: auto; }
.block { margin-bottom: 20px; }
.block-head { display: flex; align-items: baseline; justify-content: space-between; gap: 16px; padding: 14px 16px 10px; flex-wrap: wrap; }
.block-head h2 { font-size: 15px; font-weight: 600; margin: 0; }
.kpis { display: flex; gap: 16px; font-size: 13px; color: var(--ink-secondary); }
.kpis b { color: var(--ink); font-weight: 600; }
.bad, .kpis b.bad { color: var(--danger); }
.device { max-width: 240px; }
.device > * { display: block; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
.reason { max-width: 260px; color: var(--ink-secondary); }
.review { max-width: 280px; }
.review-actions { display: inline-flex; align-items: center; gap: 4px; flex-wrap: wrap; }
.resolution { display: block; font-size: 12.5px; margin-bottom: 4px; white-space: pre-wrap; }
.cols { display: grid; grid-template-columns: 1fr 1fr; gap: 20px; align-items: start; }
@media (max-width: 1200px) { .cols { grid-template-columns: 1fr; } }
.review-input { width: 100%; height: auto; padding: 8px 10px; resize: vertical; margin-top: 8px; }
.export-row-actions { display: inline-flex; align-items: center; gap: 12px; }
.report-opt { display: inline-flex; align-items: center; gap: 5px; font-size: 12.5px; color: var(--ink-secondary); cursor: pointer; white-space: nowrap; }
.warn-list { margin: 8px 0 0; padding-left: 18px; color: var(--warn-ink, #8A4B00); font-size: 13px; }
.col-dt { white-space: nowrap; }
</style>
