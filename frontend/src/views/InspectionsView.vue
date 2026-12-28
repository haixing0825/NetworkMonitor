<script setup lang="ts">
import { computed, onMounted, ref, watch } from "vue";
import { isReadonlyMode } from "../api/client";
import {
  CHANNEL_LABEL_MAP,
  COLLECTION_STATUS_LABELS,
  DELIVERY_STATUS_LABELS,
  SNMP_CHANNEL_OPTIONS,
  TRIGGER_KIND_LABELS,
  snmpInspectionsApi,
} from "../api/snmpInspections";
import { showToast, toastError } from "../composables/toast";
import { useMonitorStore } from "../stores/monitor";
import type {
  SnmpChannelKey,
  SnmpInspectionPlan,
  SnmpInspectionPlanDraft,
  SnmpInspectionRunSummary,
  SnmpReadonlyStatus,
  SnmpTestPushChannelResult,
} from "../types/monitor";
import InspectionPlanSheet from "../components/inspections/InspectionPlanSheet.vue";
import InspectionPreviewPanel from "../components/inspections/InspectionPreviewPanel.vue";
import InspectionRunDetailSheet from "../components/inspections/InspectionRunDetailSheet.vue";
import ReadonlyConfirmDialog from "../components/inspections/ReadonlyConfirmDialog.vue";
import NmButton from "../components/ui/NmButton.vue";
import NmDialog from "../components/ui/NmDialog.vue";
import NmSegmented from "../components/ui/NmSegmented.vue";
import NmSwitch from "../components/ui/NmSwitch.vue";

const store = useMonitorStore();
const readonly = isReadonlyMode();

const tab = ref<"plans" | "runs" | "preview">("plans");
const loading = ref(false);
const loadError = ref("");

const plans = ref<SnmpInspectionPlan[]>([]);
const channelReadiness = ref<Record<SnmpChannelKey, boolean>>({
  wechat: false,
  dingtalk: false,
  feishu: false,
  custom: false,
});
const readonlyItems = ref<SnmpReadonlyStatus[]>([]);
const runs = ref<SnmpInspectionRunSummary[]>([]);

// Filters for Tab 2 (执行记录)
const runPlanFilter = ref("");
const runCollectionFilter = ref("");
const runDeliveryFilter = ref("");
const runDateFrom = ref("");
const runDateTo = ref("");

// Sheets & dialogs
const planSheetOpen = ref(false);
const editingPlan = ref<SnmpInspectionPlan | null>(null);
const templateDraft = ref<SnmpInspectionPlanDraft | null>(null);

const detailOpen = ref(false);
const detailRunId = ref<string | null>(null);

const previewPlanId = ref("");

const confirmDialogOpen = ref(false);
const confirmTargets = ref<SnmpReadonlyStatus[]>([]);

const deleteOpen = ref(false);
const deletePlanTarget = ref<SnmpInspectionPlan | null>(null);
const deleting = ref(false);

const testPushOpen = ref(false);
const testPushPlan = ref<SnmpInspectionPlan | null>(null);
const testPushChannels = ref<SnmpChannelKey[]>([]);
const testPushBusy = ref(false);
const testPushResults = ref<SnmpTestPushChannelResult[]>([]);

const runNowBusyId = ref<string | null>(null);

const confirmedCount = computed(() => readonlyItems.value.filter((i) => i.status === "confirmed").length);
const pendingRoItems = computed(() => readonlyItems.value.filter((i) => i.status !== "confirmed"));

async function loadPlansAndReadonly(): Promise<void> {
  if (readonly) return;
  loading.value = true;
  loadError.value = "";
  try {
    const [plansRes, roRes] = await Promise.all([
      snmpInspectionsApi.listPlans(),
      snmpInspectionsApi.getReadonlyStatus(),
    ]);
    plans.value = plansRes.plans ?? [];
    channelReadiness.value = {
      wechat: Boolean(plansRes.channel_readiness?.wechat),
      dingtalk: Boolean(plansRes.channel_readiness?.dingtalk),
      feishu: Boolean(plansRes.channel_readiness?.feishu),
      custom: Boolean(plansRes.channel_readiness?.custom),
    };
    readonlyItems.value = roRes.items ?? [];
  } catch (e) {
    loadError.value = e instanceof Error ? e.message : String(e);
  } finally {
    loading.value = false;
  }
}

async function loadRuns(): Promise<void> {
  if (readonly) return;
  try {
    const res = await snmpInspectionsApi.listRuns({
      plan_id: runPlanFilter.value || undefined,
      collection_status: runCollectionFilter.value || undefined,
      delivery_status: runDeliveryFilter.value || undefined,
      date_from: runDateFrom.value || undefined,
      date_to: runDateTo.value || undefined,
      limit: 50,
    });
    runs.value = res.runs ?? [];
  } catch (e) {
    toastError(e, "加载执行记录失败");
  }
}

async function refreshAll(): Promise<void> {
  await Promise.all([loadPlansAndReadonly(), loadRuns()]);
}

onMounted(() => {
  void refreshAll();
});

watch(() => store.snmpInspectionTick, () => {
  void loadRuns();
});

function openCreateBlank(): void {
  editingPlan.value = null;
  templateDraft.value = null;
  planSheetOpen.value = true;
}

async function openMorningTemplate(): Promise<void> {
  try {
    const res = await snmpInspectionsApi.getMorningTemplate();
    editingPlan.value = null;
    templateDraft.value = res.template;
    planSheetOpen.value = true;
  } catch (e) {
    toastError(e, "加载早班模板失败");
  }
}

function openEditPlan(plan: SnmpInspectionPlan): void {
  editingPlan.value = plan;
  templateDraft.value = null;
  planSheetOpen.value = true;
}

async function togglePlan(plan: SnmpInspectionPlan, nextEnabled: boolean): Promise<void> {
  try {
    await snmpInspectionsApi.togglePlan(plan.plan_id, nextEnabled);
    showToast(nextEnabled ? `已启用「${plan.name}」` : `已停用「${plan.name}」`);
    await loadPlansAndReadonly();
  } catch (e) {
    toastError(e, nextEnabled ? "启用计划失败" : "停用计划失败");
  }
}

async function runPlanNow(plan: SnmpInspectionPlan): Promise<void> {
  runNowBusyId.value = plan.plan_id;
  try {
    const res = await snmpInspectionsApi.runNow(plan.plan_id, false);
    showToast(`已发起立即巡检（批次 ${res.run_id}，仅保存结果、不自动推送机器人）`);
    tab.value = "runs";
    await loadRuns();
  } catch (e) {
    toastError(e, "发起立即巡检失败");
  } finally {
    runNowBusyId.value = null;
  }
}

function openPreviewFor(plan: SnmpInspectionPlan): void {
  previewPlanId.value = plan.plan_id;
  tab.value = "preview";
}

function openTestPush(plan: SnmpInspectionPlan | null): void {
  testPushPlan.value = plan;
  const preset = plan?.channels.filter((c) => channelReadiness.value[c]) ?? [];
  testPushChannels.value = preset.length
    ? [...preset]
    : SNMP_CHANNEL_OPTIONS.filter((c) => channelReadiness.value[c.key]).map((c) => c.key);
  testPushResults.value = [];
  testPushOpen.value = true;
}

function toggleTestChannel(key: SnmpChannelKey): void {
  testPushChannels.value = testPushChannels.value.includes(key)
    ? testPushChannels.value.filter((k) => k !== key)
    : [...testPushChannels.value, key];
}

async function submitTestPush(): Promise<void> {
  if (!testPushChannels.value.length) return;
  testPushBusy.value = true;
  try {
    const res = await snmpInspectionsApi.testPush(testPushChannels.value, testPushPlan.value?.name ?? "");
    testPushResults.value = res.results ?? [];
    const sent = testPushResults.value.filter((r) => r.state === "sent").length;
    showToast(`测试推送已执行：${sent}/${testPushResults.value.length} 个渠道送达（显式模拟消息，未访问设备）`);
  } catch (e) {
    toastError(e, "测试推送失败");
  } finally {
    testPushBusy.value = false;
  }
}

function askDeletePlan(plan: SnmpInspectionPlan): void {
  deletePlanTarget.value = plan;
  deleteOpen.value = true;
}

async function confirmDeletePlan(): Promise<void> {
  if (!deletePlanTarget.value) return;
  deleting.value = true;
  try {
    await snmpInspectionsApi.deletePlan(deletePlanTarget.value.plan_id);
    showToast(`已删除计划「${deletePlanTarget.value.name}」（留存期内历史报告已保留）`);
    deleteOpen.value = false;
    await loadPlansAndReadonly();
  } catch (e) {
    toastError(e, "删除计划失败");
  } finally {
    deleting.value = false;
  }
}

function openConfirmDialog(items: SnmpReadonlyStatus[]): void {
  if (!items.length) return;
  confirmTargets.value = items;
  confirmDialogOpen.value = true;
}

function onReadonlyUpdated(items: SnmpReadonlyStatus[]): void {
  readonlyItems.value = items;
  void loadPlansAndReadonly();
}

function openRunDetail(run: SnmpInspectionRunSummary): void {
  detailRunId.value = run.run_id;
  detailOpen.value = true;
}

function collectionSummaryText(run: SnmpInspectionRunSummary): string {
  const c = run.summary_counts;
  const parts: string[] = [];
  if (c?.valid) parts.push(`${c.valid} 台成功`);
  if (c?.failed) parts.push(`${c.failed} 台失败`);
  if (c?.cutoff_incomplete) parts.push(`${c.cutoff_incomplete} 台未完成`);
  if (c?.skipped) parts.push(`${c.skipped} 台跳过`);
  return parts.length ? parts.join(" · ") : COLLECTION_STATUS_LABELS[run.collection_status] ?? run.collection_status;
}

function deliverySummaryText(run: SnmpInspectionRunSummary): string {
  const channels = run.delivery_summary?.channels ?? [];
  if (!channels.length) return DELIVERY_STATUS_LABELS[run.delivery_status] ?? run.delivery_status;
  return channels
    .map((ch) => {
      if (ch.unknown > 0) return `${ch.label} 送达不明(${ch.unknown})`;
      if (ch.failed > 0) return `${ch.label} ${ch.sent}/${ch.total}（${ch.failed} 段失败）`;
      if (ch.sent === ch.total && ch.total > 0) return `${ch.label} 完成(${ch.sent}/${ch.total})`;
      return `${ch.label} ${ch.sent}/${ch.total}`;
    })
    .join(" · ");
}
</script>

<template>
  <main class="page-body">
    <div class="page-header">
      <div>
        <h1 class="page-title">自动巡检</h1>
        <p class="page-subtitle">严格只读 SNMP 定时巡检与机器人分群日报（零 SET、不影响原综合日报与实时告警）。</p>
      </div>
      <div class="page-actions">
        <NmButton v-if="pendingRoItems.length" data-test="batch-ro-confirm-btn" @click="openConfirmDialog(pendingRoItems)">
          核对只读授权（{{ pendingRoItems.length }} 待确认）
        </NmButton>
        <NmButton data-test="test-push-top-btn" @click="openTestPush(null)">测试推送</NmButton>
        <NmButton variant="primary" data-test="new-plan-btn" @click="openCreateBlank">+ 新建计划</NmButton>
      </div>
    </div>

    <div class="filter-bar">
      <NmSegmented
        v-model="tab"
        label="自动巡检分区"
        :options="[
          { value: 'plans', label: '巡检计划', count: plans.length },
          { value: 'runs', label: '执行记录', count: runs.length },
          { value: 'preview', label: '报告预览' },
        ]"
      />
      <div class="toolbar-right muted-text num">
        SNMP 只读已确认 {{ confirmedCount }}/{{ readonlyItems.length }} 台
      </div>
    </div>

    <p v-if="loadError" class="form-error" role="alert">{{ loadError }}</p>

    <!-- Tab 1: 巡检计划 -->
    <section v-if="tab === 'plans'">
      <div v-if="!loading && !plans.length" class="table-card empty-box" data-test="empty-plans-box">
        <h3>还没有 SNMP 自动巡检计划</h3>
        <p>设置一次只读巡检计划，每天按时采集选定交换机与服务器并向指定机器人推送状态日报；正常也报平安，异常有明细。</p>
        <div class="empty-actions">
          <NmButton variant="primary" data-test="morning-template-btn" @click="openMorningTemplate">
            一键创建「每天早班巡检」模板
          </NmButton>
          <NmButton @click="openCreateBlank">自定义新建计划</NmButton>
        </div>
      </div>

      <div v-else class="plan-list">
        <article v-for="plan in plans" :key="plan.plan_id" class="table-card plan-card" data-test="plan-card">
          <div class="plan-head">
            <div>
              <div class="plan-title-row">
                <h3>{{ plan.name }}</h3>
                <span class="mode-chip">{{ plan.report_mode === "detailed" ? "模式 B · 逐台详情" : "模式 A · 汇总明细" }}</span>
                <span class="mode-chip">{{ plan.hide_address ? "地址已隐藏" : "显示地址" }}</span>
              </div>
              <p class="muted-text num">
                时点：{{ plan.schedule_times.join("、") }} · 汇总截止 {{ plan.cutoff_minutes }} 分钟
                <template v-if="plan.next_run_at"> · 下次执行 {{ plan.next_run_at }}</template>
                <template v-if="plan.latest_cutoff_at">（最晚汇总 {{ plan.latest_cutoff_at }}）</template>
              </p>
            </div>
            <label class="sw">
              <NmSwitch :model-value="plan.enabled" :label="`启用 ${plan.name}`" @update:model-value="(v) => togglePlan(plan, v)" />
              <span>{{ plan.enabled ? "已启用" : "已停用" }}</span>
            </label>
          </div>

          <div class="plan-meta-row">
            <span>已确认可采 <strong class="num">{{ plan.eligible_target_count }}</strong> 台</span>
            <span v-if="plan.unconfirmed_target_count > 0" class="warn-text">
              未确认将跳过 <strong class="num">{{ plan.unconfirmed_target_count }}</strong> 台
            </span>
            <span>渠道：{{ plan.channels.length ? plan.channels.map((c) => CHANNEL_LABEL_MAP[c] ?? c).join("、") : "未勾选" }}</span>
          </div>

          <div class="plan-actions">
            <NmButton size="sm" :loading="runNowBusyId === plan.plan_id" data-test="plan-run-now-btn" @click="runPlanNow(plan)">
              立即巡检
            </NmButton>
            <NmButton size="sm" data-test="plan-preview-btn" @click="openPreviewFor(plan)">预览报告</NmButton>
            <NmButton size="sm" data-test="plan-test-push-btn" @click="openTestPush(plan)">测试推送</NmButton>
            <NmButton size="sm" @click="openEditPlan(plan)">编辑</NmButton>
            <NmButton size="sm" variant="danger" @click="askDeletePlan(plan)">删除</NmButton>
          </div>
        </article>
      </div>
    </section>

    <!-- Tab 2: 执行记录 -->
    <section v-if="tab === 'runs'" class="runs-section">
      <div class="filter-bar">
        <div class="inline-actions">
          <select v-model="runPlanFilter" class="apple-select" aria-label="按计划筛选" @change="loadRuns">
            <option value="">全部计划</option>
            <option v-for="p in plans" :key="p.plan_id" :value="p.plan_id">{{ p.name }}</option>
          </select>
          <select v-model="runCollectionFilter" class="apple-select" aria-label="按采集结果筛选" @change="loadRuns">
            <option value="">全部采集状态</option>
            <option v-for="(label, key) in COLLECTION_STATUS_LABELS" :key="key" :value="key">{{ label }}</option>
          </select>
          <select v-model="runDeliveryFilter" class="apple-select" aria-label="按投递状态筛选" @change="loadRuns">
            <option value="">全部投递状态</option>
            <option v-for="(label, key) in DELIVERY_STATUS_LABELS" :key="key" :value="key">{{ label }}</option>
          </select>
          <input v-model="runDateFrom" type="date" class="nm-input num" aria-label="开始日期" @change="loadRuns" />
          <input v-model="runDateTo" type="date" class="nm-input num" aria-label="结束日期" @change="loadRuns" />
          <NmButton size="sm" @click="loadRuns">刷新</NmButton>
        </div>
      </div>

      <div class="table-card">
        <div class="table-scroll">
          <table class="nm-table">
            <thead>
              <tr>
                <th style="width: 155px">计划与触发</th>
                <th style="width: 155px">计划日 / 开始时间</th>
                <th style="width: 200px">采集结果</th>
                <th>机器人投递状态</th>
                <th style="width: 96px">详情</th>
              </tr>
            </thead>
            <tbody>
              <tr v-for="run in runs" :key="run.run_id" data-test="run-row" @click="openRunDetail(run)">
                <td>
                  <div class="run-plan-name">{{ run.plan_name }}</div>
                  <div class="muted-text">{{ TRIGGER_KIND_LABELS[run.trigger_kind] ?? run.trigger_kind }}</div>
                </td>
                <td class="num">
                  <div>{{ run.plan_date }} {{ run.slot_time || "手动" }}</div>
                  <div class="muted-text">{{ run.started_at }}</div>
                </td>
                <td>{{ collectionSummaryText(run) }}</td>
                <td>{{ deliverySummaryText(run) }}</td>
                <td @click.stop>
                  <NmButton size="sm" @click="openRunDetail(run)">核查 / 补发</NmButton>
                </td>
              </tr>
              <tr v-if="!runs.length" class="no-match"><td colspan="5">暂无符合条件的巡检执行记录</td></tr>
            </tbody>
          </table>
        </div>
      </div>
    </section>

    <!-- Tab 3: 报告预览 -->
    <section v-if="tab === 'preview'">
      <InspectionPreviewPanel :plans="plans" :runs="runs" :initial-plan-id="previewPlanId" />
    </section>

    <InspectionPlanSheet
      v-model:open="planSheetOpen"
      :edit="editingPlan"
      :template-draft="templateDraft"
      :readonly-items="readonlyItems"
      :channel-readiness="channelReadiness"
      @saved="loadPlansAndReadonly"
      @request-confirm="openConfirmDialog"
    />

    <InspectionRunDetailSheet v-model:open="detailOpen" :run-id="detailRunId" @resent="loadRuns" />

    <ReadonlyConfirmDialog
      v-model:open="confirmDialogOpen"
      :targets="confirmTargets"
      @updated="onReadonlyUpdated"
    />

    <NmDialog
      v-model:open="deleteOpen"
      title="删除巡检计划"
      :description="`确定删除「${deletePlanTarget?.name}」？停用后不再发起新批次，留存期内的历史报告和执行记录会保留。`"
      confirm-text="删除"
      danger
      :busy="deleting"
      @confirm="confirmDeletePlan"
    />

    <NmDialog
      v-model:open="testPushOpen"
      title="测试机器人推送"
      description="仅发送显式标记【模拟测试】的验证消息，不访问任何设备，也不生成正式巡检批次。"
      confirm-text="发送模拟测试"
      :busy="testPushBusy"
      :confirm-disabled="!testPushChannels.length"
      @confirm="submitTestPush"
    >
      <div class="tp-dialog">
        <div class="check-grid">
          <label v-for="ch in SNMP_CHANNEL_OPTIONS" :key="ch.key" class="chk-pill" :class="{ unready: !channelReadiness[ch.key] }">
            <input
              type="checkbox"
              :checked="testPushChannels.includes(ch.key)"
              :disabled="!channelReadiness[ch.key]"
              @change="toggleTestChannel(ch.key)"
            />
            <span>{{ ch.label }}</span>
          </label>
        </div>
        <div v-if="testPushResults.length" class="tp-results">
          <div v-for="r in testPushResults" :key="r.channel" class="tp-res-row">
            <strong>{{ r.label }}</strong>
            <span :class="`st-${r.state}`">{{ r.state === "sent" ? "已送达" : r.state === "unknown" ? "送达不明" : "失败" }}</span>
            <span v-if="r.error" class="muted-text">{{ r.error }}</span>
          </div>
        </div>
      </div>
    </NmDialog>
  </main>
</template>

<style scoped>
.empty-actions { display: flex; justify-content: center; gap: 10px; }
.plan-list { display: flex; flex-direction: column; gap: 12px; }
.plan-card { padding: 16px 18px; display: flex; flex-direction: column; gap: 10px; }
.plan-head { display: flex; justify-content: space-between; align-items: flex-start; gap: 12px; }
.plan-title-row { display: flex; align-items: center; gap: 8px; flex-wrap: wrap; }
.plan-title-row h3 { margin: 0; font-size: 16px; }
.mode-chip { font-size: 11.5px; padding: 1px 7px; border-radius: 5px; background: rgba(0, 0, 0, 0.05); color: var(--ink-secondary); }
.plan-meta-row { display: flex; flex-wrap: wrap; gap: 14px; font-size: 13px; color: var(--ink-secondary); }
.warn-text { color: var(--warn); }
.plan-actions { display: flex; flex-wrap: wrap; gap: 8px; padding-top: 4px; border-top: 1px solid var(--line); }
.sw { display: inline-flex; align-items: center; gap: 8px; font-size: 13px; }
.run-plan-name { font-weight: 600; }
.no-match td { text-align: center; color: var(--ink-secondary); cursor: default; }
.tp-dialog { display: flex; flex-direction: column; gap: 12px; }
.check-grid { display: flex; flex-wrap: wrap; gap: 8px; }
.chk-pill { display: inline-flex; align-items: center; gap: 6px; padding: 5px 10px; border: 1px solid var(--line-strong); border-radius: 8px; font-size: 13px; cursor: pointer; }
.chk-pill.unready { opacity: 0.5; cursor: not-allowed; }
.tp-results { display: flex; flex-direction: column; gap: 6px; font-size: 13px; }
.tp-res-row { display: flex; gap: 8px; align-items: center; }
.st-sent { color: var(--ok); font-weight: 600; }
.st-failed { color: var(--danger); font-weight: 600; }
.st-unknown { color: var(--warn); font-weight: 600; }
</style>
