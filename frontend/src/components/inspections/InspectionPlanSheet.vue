<script setup lang="ts">
import { computed, reactive, ref, watch } from "vue";
import { routerKey } from "vue-router";
import { inject } from "vue";
import {
  SNMP_CHANNEL_OPTIONS,
  SNMP_METRIC_OPTIONS,
  pickPlanDraft,
  snmpInspectionsApi,
} from "../../api/snmpInspections";
import { showToast, toastError } from "../../composables/toast";
import type {
  SnmpChannelKey,
  SnmpInspectionMetricKey,
  SnmpInspectionPlan,
  SnmpInspectionPlanDraft,
  SnmpPlanConflictResult,
  SnmpReadonlyStatus,
} from "../../types/monitor";
import NmButton from "../ui/NmButton.vue";
import NmDialog from "../ui/NmDialog.vue";
import NmSegmented from "../ui/NmSegmented.vue";
import NmSheet from "../ui/NmSheet.vue";
import NmSwitch from "../ui/NmSwitch.vue";

const props = defineProps<{
  edit: SnmpInspectionPlan | null;
  templateDraft: SnmpInspectionPlanDraft | null;
  readonlyItems: SnmpReadonlyStatus[];
  channelReadiness: Record<SnmpChannelKey, boolean>;
}>();
const open = defineModel<boolean>("open", { default: false });
const emit = defineEmits<{
  saved: [plan: SnmpInspectionPlan];
  "request-confirm": [items: SnmpReadonlyStatus[]];
}>();

const router = inject(routerKey, null);

const DEFAULT_DRAFT: SnmpInspectionPlanDraft = {
  name: "",
  enabled: false,
  schedule_times: ["08:00"],
  scope_type: "all",
  scope_refs: [],
  metrics: ["identity", "uptime", "resources", "critical_ports", "hardware"],
  report_mode: "summary",
  max_segments_per_batch: 6,
  channels: [],
  hide_address: true,
  send_when_all_normal: true,
  cutoff_minutes: 5,
  catchup_enabled: true,
  catchup_window_minutes: 60,
  retention_days: 30,
};

const draft = reactive<SnmpInspectionPlanDraft>({ ...DEFAULT_DRAFT });
const newTime = ref("17:30");
const saving = ref(false);
const error = ref("");
const conflictDialogOpen = ref(false);
const conflictInfo = ref<SnmpPlanConflictResult | null>(null);

const editing = computed(() => props.edit !== null);
const groups = computed(() => [...new Set(props.readonlyItems.map((i) => i.group || "默认"))].sort());

const matchedItems = computed(() => {
  if (draft.scope_type === "all") return props.readonlyItems;
  if (draft.scope_type === "groups") {
    const set = new Set(draft.scope_refs);
    return props.readonlyItems.filter((i) => set.has(i.group || "默认"));
  }
  const set = new Set(draft.scope_refs);
  return props.readonlyItems.filter((i) => set.has(i.target_ref));
});
const confirmedMatched = computed(() => matchedItems.value.filter((i) => i.status === "confirmed"));
const unconfirmedMatched = computed(() => matchedItems.value.filter((i) => i.status !== "confirmed"));

function addMinutes(hhmm: string, mins: number): string {
  const m = /^(\d{2}):(\d{2})$/.exec(hhmm);
  if (!m) return hhmm;
  const total = (Number(m[1]) * 60 + Number(m[2]) + mins) % (24 * 60);
  const h = String(Math.floor(total / 60)).padStart(2, "0");
  const mm = String(total % 60).padStart(2, "0");
  return `${h}:${mm}`;
}

const timeExplain = computed(() => {
  const first = draft.schedule_times[0] || "08:00";
  const cutoff = addMinutes(first, Math.max(1, Number(draft.cutoff_minutes) || 5));
  return `${first} 是开始采集时间：全部完成即刻发送；若有设备无响应，最晚 ${cutoff} 先发已完成结果与缺失清单。如希望 ${first} 前看到日报，建议提前预留采集与投递时间。`;
});

function resetForm(): void {
  const src = props.edit ?? props.templateDraft ?? DEFAULT_DRAFT;
  Object.assign(draft, pickPlanDraft(src));
  error.value = "";
  conflictInfo.value = null;
  conflictDialogOpen.value = false;
}

watch(open, (isOpen) => {
  if (isOpen) resetForm();
}, { immediate: true });

function addTimeSlot(): void {
  const val = newTime.value.trim();
  if (!/^\d{2}:\d{2}$/.test(val)) return;
  if (!draft.schedule_times.includes(val)) {
    draft.schedule_times = [...draft.schedule_times, val].sort();
  }
}

function removeTimeSlot(slot: string): void {
  draft.schedule_times = draft.schedule_times.filter((t) => t !== slot);
}

function toggleListValue<T extends string>(list: T[], value: T): T[] {
  return list.includes(value) ? list.filter((v) => v !== value) : [...list, value];
}

function toggleMetric(key: SnmpInspectionMetricKey, required?: boolean): void {
  if (required) return;
  draft.metrics = toggleListValue(draft.metrics, key);
}

function toggleChannel(key: SnmpChannelKey): void {
  draft.channels = toggleListValue(draft.channels, key);
}

function toggleScopeRef(refVal: string): void {
  draft.scope_refs = toggleListValue(draft.scope_refs, refVal);
}

function onScopeTypeChange(nextType: string): void {
  draft.scope_type = nextType as SnmpInspectionPlanDraft["scope_type"];
  draft.scope_refs = [];
}

function validateBeforeSubmit(): string {
  if (!draft.name.trim()) return "请填写巡检计划名称。";
  if (!draft.schedule_times.length) return "请至少添加一个有效采集时点。";
  if (draft.scope_type !== "all" && !draft.scope_refs.length) {
    return draft.scope_type === "groups" ? "请至少选择一个设备分组。" : "请至少选择一台 SNMP 设备。";
  }
  if (draft.enabled) {
    if (!confirmedMatched.value.length) return "启用计划须至少包含 1 台已确认只读授权的 SNMP 设备。";
    if (!draft.channels.length) return "启用计划须至少勾选 1 个已配置的机器人接收渠道。";
  }
  return "";
}

async function performSave(): Promise<void> {
  saving.value = true;
  error.value = "";
  try {
    const payload = pickPlanDraft(draft);
    const res = editing.value
      ? await snmpInspectionsApi.updatePlan(props.edit!.plan_id, payload)
      : await snmpInspectionsApi.createPlan(payload);
    showToast(editing.value ? `已更新计划「${res.plan.name}」` : `已创建计划「${res.plan.name}」`);
    emit("saved", res.plan);
    conflictDialogOpen.value = false;
    open.value = false;
  } catch (e) {
    error.value = e instanceof Error ? e.message : String(e);
    toastError(e, "保存巡检计划失败");
  } finally {
    saving.value = false;
  }
}

async function handleSubmit(): Promise<void> {
  const msg = validateBeforeSubmit();
  if (msg) {
    error.value = msg;
    return;
  }
  saving.value = true;
  error.value = "";
  try {
    const check = await snmpInspectionsApi.checkConflict(pickPlanDraft(draft));
    if (check.conflict || check.capacity_warning) {
      conflictInfo.value = check;
      conflictDialogOpen.value = true;
      saving.value = false;
      return;
    }
  } catch {
    // Allow save to proceed to authoritative server validation if conflict probe fails.
  } finally {
    if (!conflictDialogOpen.value) saving.value = false;
  }
  await performSave();
}

function goSettings(): void {
  open.value = false;
  void router?.push({ path: "/settings" });
}
</script>

<template>
  <NmSheet
    v-model:open="open"
    :title="editing ? `编辑巡检计划 · ${edit?.name}` : '新建 SNMP 巡检计划'"
    description="新计划默认关闭，不改动原综合日报的时间、阈值或收件人。"
    :width="640"
  >
    <form id="snmp-plan-form" class="form" @submit.prevent="handleSubmit">
      <fieldset>
        <legend>基本与采集时点</legend>
        <label class="field">
          <span>计划名称</span>
          <input v-model.trim="draft.name" required maxlength="80" placeholder="例如：办公区早班巡检" data-test="plan-name" />
        </label>
        <div class="field">
          <span>采集时点（主机本地时区）</span>
          <div class="slot-row">
            <span v-for="slot in draft.schedule_times" :key="slot" class="slot-chip num">
              {{ slot }}
              <button type="button" class="slot-rm" :aria-label="`删除时点 ${slot}`" @click="removeTimeSlot(slot)">×</button>
            </span>
            <input v-model="newTime" type="time" class="time-input num" aria-label="新增采集时点" />
            <NmButton size="sm" @click="addTimeSlot">+ 添加时点</NmButton>
          </div>
          <p class="time-banner" data-test="time-meaning">{{ timeExplain }}</p>
        </div>
        <div class="row3">
          <label class="field">
            <span>汇总截止（分钟）</span>
            <input v-model.number="draft.cutoff_minutes" type="number" min="1" max="30" class="num" />
          </label>
          <label class="field">
            <span>错过补采窗（分钟）</span>
            <input v-model.number="draft.catchup_window_minutes" type="number" min="5" max="240" class="num" :disabled="!draft.catchup_enabled" />
          </label>
          <label class="field">
            <span>历史留存（天）</span>
            <input v-model.number="draft.retention_days" type="number" min="7" max="365" class="num" />
          </label>
        </div>
        <div class="switches">
          <label class="sw"><NmSwitch v-model="draft.catchup_enabled" label="允许错过后窗口内补采" /><span>错过后窗口内补采（仅补最近合格时点）</span></label>
          <label class="sw"><NmSwitch v-model="draft.enabled" label="启用此计划" /><span>保存后启用计划</span></label>
        </div>
      </fieldset>

      <fieldset>
        <legend>设备范围与只读授权</legend>
        <NmSegmented
          :model-value="draft.scope_type"
          label="设备范围"
          :options="[
            { value: 'all', label: '全部 SNMP 设备' },
            { value: 'groups', label: '按分组' },
            { value: 'targets', label: '指定设备' },
          ]"
          @update:model-value="onScopeTypeChange"
        />

        <div v-if="draft.scope_type === 'groups'" class="check-grid">
          <label v-for="g in groups" :key="g" class="chk-pill">
            <input type="checkbox" :checked="draft.scope_refs.includes(g)" @change="toggleScopeRef(g)" />
            <span>{{ g }}</span>
          </label>
          <span v-if="!groups.length" class="muted-text">暂无 SNMP 设备分组</span>
        </div>

        <div v-if="draft.scope_type === 'targets'" class="target-pick-list">
          <label v-for="item in readonlyItems" :key="item.target_ref" class="target-pick-row">
            <input type="checkbox" :checked="draft.scope_refs.includes(item.target_ref)" @change="toggleScopeRef(item.target_ref)" />
            <span class="tp-name">{{ item.name }}</span>
            <span class="tp-meta">{{ item.group }} · {{ item.snmp_version }}</span>
            <span class="ro-mini" :class="`st-${item.status}`">
              {{ item.status === "confirmed" ? "已确认只读" : item.status === "invalidated" ? "已失效" : "待确认" }}
            </span>
          </label>
          <p v-if="!readonlyItems.length" class="muted-text">当前没有配置 SNMP 监控目标。</p>
        </div>

        <div class="scope-summary" data-test="scope-summary">
          <span>范围内已确认可采 <strong class="num">{{ confirmedMatched.length }}</strong> 台 · 未确认/已失效将跳过 <strong class="num">{{ unconfirmedMatched.length }}</strong> 台</span>
          <NmButton
            v-if="unconfirmedMatched.length"
            size="sm"
            variant="quiet"
            data-test="quick-confirm-btn"
            @click="emit('request-confirm', unconfirmedMatched)"
          >
            一键核对未确认设备…
          </NmButton>
        </div>
      </fieldset>

      <fieldset>
        <legend>巡检内容</legend>
        <div class="metric-grid">
          <label v-for="m in SNMP_METRIC_OPTIONS" :key="m.key" class="metric-card" :class="{ locked: m.required }">
            <input
              type="checkbox"
              :checked="draft.metrics.includes(m.key)"
              :disabled="m.required"
              @change="toggleMetric(m.key, m.required)"
            />
            <div>
              <div class="mc-title">{{ m.label }}<span v-if="m.required" class="mc-req">必采</span></div>
              <div class="mc-desc">{{ m.desc }}</div>
            </div>
          </label>
        </div>
      </fieldset>

      <fieldset>
        <legend>报告形态与接收渠道</legend>
        <div class="row2">
          <div class="field">
            <span>报告模式</span>
            <NmSegmented
              v-model="draft.report_mode"
              label="报告模式"
              :options="[
                { value: 'summary', label: '模式 A · 汇总与异常' },
                { value: 'detailed', label: '模式 B · 总览与逐台' },
              ]"
            />
          </div>
          <label v-if="draft.report_mode === 'detailed'" class="field">
            <span>每批最大分段上限（含总览）</span>
            <input v-model.number="draft.max_segments_per_batch" type="number" min="2" max="12" class="num" />
          </label>
        </div>
        <p class="form-hint">
          全部设备正常时统一发送简洁“全正常短报”；零目标、全跳过或全失败时仅在本机记录告警，不向群内推消息。
        </p>
        <div class="switches">
          <label class="sw"><NmSwitch v-model="draft.hide_address" label="隐藏设备地址" /><span>默认隐藏设备地址（同步脱敏名称内 IP）</span></label>
          <label class="sw"><NmSwitch v-model="draft.send_when_all_normal" label="全部正常也发送" /><span>全部正常也发送短报</span></label>
        </div>
        <div class="field">
          <span>接收机器人渠道（默认不自动勾选）</span>
          <div class="check-grid">
            <label v-for="ch in SNMP_CHANNEL_OPTIONS" :key="ch.key" class="chk-pill" :class="{ unready: !channelReadiness[ch.key] }">
              <input
                type="checkbox"
                :checked="draft.channels.includes(ch.key)"
                :disabled="!channelReadiness[ch.key]"
                @change="toggleChannel(ch.key)"
              />
              <span>{{ ch.label }}</span>
              <span v-if="!channelReadiness[ch.key]" class="ch-off">未配置</span>
            </label>
          </div>
          <p v-if="!Object.values(channelReadiness).some(Boolean)" class="form-hint">
            尚未配置可用的机器人 Webhook，请先前往
            <button type="button" class="inline-link" @click="goSettings">设置 → 告警通知</button>
            配置后再勾选。
          </p>
        </div>
      </fieldset>
    </form>

    <p v-if="error" class="form-error" role="alert">{{ error }}</p>

    <template #footer>
      <NmButton @click="open = false">取消</NmButton>
      <NmButton variant="primary" type="submit" form="snmp-plan-form" :loading="saving" data-test="plan-save-btn">
        {{ editing ? "保存修改" : "创建计划" }}
      </NmButton>
    </template>
  </NmSheet>

  <NmDialog
    v-model:open="conflictDialogOpen"
    title="保存前提示"
    confirm-text="仍要保存"
    :busy="saving"
    @confirm="performSave"
  >
    <div class="conflict-body" data-test="conflict-dialog-body">
      <p v-if="conflictInfo?.conflict" class="warn-box">
        <strong>综合日报提醒：</strong>{{ conflictInfo.conflict_message || "原综合日报与本计划在同一时段使用相同机器人，保存后群内可能收到两份报告。" }}
      </p>
      <p v-if="conflictInfo?.capacity_warning" class="warn-box">
        <strong>采集容量提示：</strong>{{ conflictInfo.capacity_message || "范围内设备较多，在当前并发与截止时间内可能出现部分截止未完成。" }}
      </p>
      <p class="muted-text">你可以保留两份并保存，或点击“取消”返回调整采集时点与渠道。</p>
    </div>
  </NmDialog>
</template>

<style scoped>
.slot-row { display: flex; flex-wrap: wrap; align-items: center; gap: 6px; }
.slot-chip { display: inline-flex; align-items: center; gap: 5px; padding: 3px 8px; border-radius: 6px; background: var(--accent-soft); color: var(--accent); font-size: 13px; font-weight: 600; }
.slot-rm { border: none; background: transparent; color: inherit; cursor: pointer; font-size: 14px; line-height: 1; padding: 0 2px; }
.time-input { width: 112px !important; }
.time-banner { margin: 6px 0 0; padding: 8px 10px; border-radius: 8px; background: var(--surface-subtle); border: 1px solid var(--line); font-size: 12.5px; color: var(--ink-secondary); line-height: 1.5; }
.switches { display: flex; flex-wrap: wrap; gap: 14px 20px; }
.sw { display: inline-flex; align-items: center; gap: 8px; font-size: 13px; color: var(--ink); }
.check-grid { display: flex; flex-wrap: wrap; gap: 8px; }
.chk-pill { display: inline-flex; align-items: center; gap: 6px; padding: 5px 10px; border: 1px solid var(--line-strong); border-radius: 8px; font-size: 13px; color: var(--ink); background: var(--surface); cursor: pointer; }
.chk-pill.unready { opacity: 0.55; cursor: not-allowed; }
.ch-off { font-size: 11.5px; color: var(--ink-secondary); }
.target-pick-list { max-height: 180px; overflow-y: auto; border: 1px solid var(--line); border-radius: 8px; padding: 4px 10px; background: var(--surface-subtle); }
.target-pick-row { display: flex; align-items: center; gap: 8px; padding: 5px 0; border-bottom: 1px solid var(--line); font-size: 13px; cursor: pointer; }
.target-pick-row:last-child { border-bottom: none; }
.tp-name { font-weight: 600; color: var(--ink); }
.tp-meta { font-size: 12px; color: var(--ink-secondary); margin-right: auto; }
.ro-mini { font-size: 11.5px; padding: 1px 6px; border-radius: 5px; }
.ro-mini.st-confirmed { background: rgba(36, 138, 61, 0.12); color: var(--ok); }
.ro-mini.st-unconfirmed { background: rgba(0, 0, 0, 0.06); color: var(--ink-secondary); }
.ro-mini.st-invalidated { background: var(--warn-bg); color: var(--warn); }
.scope-summary { display: flex; align-items: center; justify-content: space-between; gap: 8px; flex-wrap: wrap; padding: 7px 10px; border-radius: 8px; background: var(--surface-subtle); font-size: 12.5px; color: var(--ink-secondary); }
.metric-grid { display: grid; grid-template-columns: 1fr 1fr; gap: 8px; }
.metric-card { display: flex; align-items: flex-start; gap: 8px; padding: 8px 10px; border: 1px solid var(--line); border-radius: 8px; background: var(--surface); cursor: pointer; }
.metric-card.locked { background: var(--surface-subtle); cursor: default; }
.metric-card input { margin-top: 3px; }
.mc-title { font-size: 13px; font-weight: 600; color: var(--ink); display: flex; align-items: center; gap: 6px; }
.mc-req { font-size: 11px; color: var(--ink-secondary); font-weight: 500; border: 1px solid var(--line-strong); border-radius: 4px; padding: 0 4px; }
.mc-desc { font-size: 12px; color: var(--ink-secondary); margin-top: 2px; }
.inline-link { border: none; background: transparent; color: var(--accent); cursor: pointer; padding: 0; font: inherit; text-decoration: underline; }
.conflict-body { display: flex; flex-direction: column; gap: 10px; }
.warn-box { margin: 0; padding: 8px 10px; border-radius: 8px; background: var(--warn-bg); color: var(--warn); font-size: 13px; line-height: 1.5; }
</style>
