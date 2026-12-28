<script setup lang="ts">
import { ref, watch } from "vue";
import { CHANNEL_LABEL_MAP, snmpInspectionsApi } from "../../api/snmpInspections";
import type {
  SnmpInspectionPlan,
  SnmpInspectionRunSummary,
  SnmpPreviewResult,
  SnmpReportMode,
} from "../../types/monitor";
import NmButton from "../ui/NmButton.vue";
import NmSegmented from "../ui/NmSegmented.vue";
import NmSwitch from "../ui/NmSwitch.vue";

const props = defineProps<{
  plans: SnmpInspectionPlan[];
  runs: SnmpInspectionRunSummary[];
  initialPlanId?: string;
}>();

const selectedPlanId = ref(props.initialPlanId || "");
const selectedRunId = ref("");
const reportMode = ref<SnmpReportMode>("summary");
const hideAddress = ref(true);
const loading = ref(false);
const error = ref("");
const result = ref<SnmpPreviewResult | null>(null);

watch(() => props.initialPlanId, (id) => {
  if (id) {
    selectedPlanId.value = id;
    const plan = props.plans.find((p) => p.plan_id === id);
    if (plan) {
      reportMode.value = plan.report_mode;
      hideAddress.value = plan.hide_address;
    }
    void loadPreview();
  }
}, { immediate: true });

watch(() => props.plans, (list) => {
  if (!selectedPlanId.value && list.length) {
    selectedPlanId.value = list[0].plan_id;
    reportMode.value = list[0].report_mode;
    hideAddress.value = list[0].hide_address;
    void loadPreview();
  }
}, { immediate: true });

async function loadPreview(): Promise<void> {
  if (!selectedPlanId.value) return;
  loading.value = true;
  error.value = "";
  try {
    result.value = await snmpInspectionsApi.previewReport(selectedPlanId.value, {
      run_id: selectedRunId.value || null,
      report_mode: reportMode.value,
      hide_address: hideAddress.value,
    });
  } catch (e) {
    error.value = e instanceof Error ? e.message : String(e);
  } finally {
    loading.value = false;
  }
}
</script>

<template>
  <div class="preview-wrap">
    <div class="preview-notice" role="status" data-test="preview-zero-send-notice">
      预览仅在本机渲染机器人群可见内容与脱敏效果，<strong>不会向任何机器人发送消息</strong>，也不会访问设备。
    </div>

    <div v-if="!plans.length" class="table-card empty-box">
      <h3>暂无可预览的巡检计划</h3>
      <p>请先在“巡检计划”中创建或套用“每天早班巡检”模板，随后即可零投递预览群内效果。</p>
    </div>

    <template v-else>
      <div class="preview-toolbar">
        <select v-model="selectedPlanId" class="apple-select" aria-label="选择巡检计划" @change="loadPreview">
          <option v-for="p in plans" :key="p.plan_id" :value="p.plan_id">{{ p.name }}</option>
        </select>
        <select v-model="selectedRunId" class="apple-select" aria-label="选择历史批次" @change="loadPreview">
          <option value="">最新批次（无历史时使用模拟样例）</option>
          <option v-for="r in runs.filter((x) => x.plan_id === selectedPlanId)" :key="r.run_id" :value="r.run_id">
            {{ r.plan_date }} {{ r.slot_time || "手动" }} · {{ r.started_at }}
          </option>
        </select>
        <NmSegmented
          v-model="reportMode"
          label="预览模式"
          :options="[
            { value: 'summary', label: '模式 A · 汇总' },
            { value: 'detailed', label: '模式 B · 逐台' },
          ]"
          @update:model-value="loadPreview"
        />
        <label class="sw"><NmSwitch v-model="hideAddress" label="隐藏设备地址" @update:model-value="loadPreview" /><span>隐藏地址</span></label>
        <NmButton :loading="loading" @click="loadPreview">刷新预览</NmButton>
      </div>

      <p v-if="error" class="form-error" role="alert">{{ error }}</p>

      <div v-if="result" class="preview-output">
        <div class="preview-meta">
          <span class="meta-pill" :class="{ sim: result.simulated }">
            {{ result.simulated ? "模拟样例数据" : `历史批次 ${result.run_id}` }}
          </span>
          <span class="muted-text num">
            计划 {{ result.summary_counts.planned ?? 0 }} · 成功 {{ result.summary_counts.valid ?? 0 }} · 失败 {{ result.summary_counts.failed ?? 0 }} · 异常 {{ result.summary_counts.abnormal ?? 0 }} · 预警 {{ result.summary_counts.warning ?? 0 }}
          </span>
        </div>

        <div v-for="seg in result.segments" :key="`${seg.channel}-${seg.segment_index}`" class="table-card seg-box" data-test="preview-segment">
          <div class="seg-header">
            <strong>{{ seg.title }}</strong>
            <span class="muted-text num">{{ CHANNEL_LABEL_MAP[seg.channel] ?? seg.channel }} · 第 {{ seg.segment_index }}/{{ seg.segment_total }} 段</span>
          </div>
          <pre class="mono-box">{{ seg.content_markdown }}</pre>
        </div>
      </div>
    </template>
  </div>
</template>

<style scoped>
.preview-wrap { display: flex; flex-direction: column; gap: 14px; }
.preview-notice { padding: 10px 14px; border-radius: 10px; background: var(--accent-soft); color: var(--accent); font-size: 13px; }
.preview-toolbar { display: flex; flex-wrap: wrap; align-items: center; gap: 10px; }
.sw { display: inline-flex; align-items: center; gap: 7px; font-size: 13px; }
.preview-output { display: flex; flex-direction: column; gap: 12px; }
.preview-meta { display: flex; align-items: center; gap: 10px; flex-wrap: wrap; }
.meta-pill { padding: 2px 8px; border-radius: 6px; font-size: 12px; font-weight: 600; background: rgba(36, 138, 61, 0.12); color: var(--ok); }
.meta-pill.sim { background: var(--warn-bg); color: var(--warn); }
.seg-box { padding: 14px 16px; display: flex; flex-direction: column; gap: 8px; }
.seg-header { display: flex; justify-content: space-between; align-items: center; font-size: 13px; }
</style>
