<script setup lang="ts">
import { computed, ref, watch } from "vue";
import {
  CHANNEL_LABEL_MAP,
  COLLECTION_STATUS_LABELS,
  CONCLUSION_LABELS,
  DELIVERY_STATUS_LABELS,
  TRIGGER_KIND_LABELS,
  snmpInspectionsApi,
} from "../../api/snmpInspections";
import { showToast, toastError } from "../../composables/toast";
import type { SnmpInspectionRunDetail } from "../../types/monitor";
import NmButton from "../ui/NmButton.vue";
import NmDialog from "../ui/NmDialog.vue";
import NmSheet from "../ui/NmSheet.vue";

const props = defineProps<{ runId: string | null }>();
const open = defineModel<boolean>("open", { default: false });
const emit = defineEmits<{ resent: [runId: string] }>();

const detail = ref<SnmpInspectionRunDetail | null>(null);
const loading = ref(false);
const loadError = ref("");
const resending = ref(false);

const confirmOpen = ref(false);
const confirmTitle = ref("");
const confirmDesc = ref("");
const pendingOpts = ref<{ failed_only: boolean; include_unknown: boolean; confirm_webhook_change: boolean } | null>(null);

const hasFailed = computed(() => detail.value?.deliveries.some((d) => d.status === "failed") ?? false);
const hasUnknown = computed(() => detail.value?.deliveries.some((d) => d.status === "unknown") ?? false);

async function load(): Promise<void> {
  if (!props.runId) return;
  loading.value = true;
  loadError.value = "";
  try {
    const res = await snmpInspectionsApi.getRunDetail(props.runId);
    detail.value = res.run;
  } catch (e) {
    loadError.value = e instanceof Error ? e.message : String(e);
  } finally {
    loading.value = false;
  }
}

watch([open, () => props.runId], ([isOpen, id]) => {
  if (isOpen && id) void load();
}, { immediate: true });

function triggerResend(failedOnly: boolean): void {
  if (!detail.value) return;
  if (!failedOnly && hasUnknown.value) {
    confirmTitle.value = "确认补发含“送达不明”的历史报告";
    confirmDesc.value = "该批次存在送达状态不明的分段，请先在机器人群内核对是否已收到消息，再决定是否补发，以免重复刷屏。补发沿用原批次数据，不重新访问设备。";
    pendingOpts.value = { failed_only: false, include_unknown: true, confirm_webhook_change: false };
    confirmOpen.value = true;
    return;
  }
  void executeResend({ failed_only: failedOnly, include_unknown: false, confirm_webhook_change: false });
}

async function executeResend(opts: { failed_only: boolean; include_unknown: boolean; confirm_webhook_change: boolean }): Promise<void> {
  if (!detail.value) return;
  resending.value = true;
  try {
    const res = await snmpInspectionsApi.resendRun(detail.value.run_id, opts);
    if (res.requires_confirm && res.webhook_changed_channels?.length) {
      const names = res.webhook_changed_channels.map((c) => CHANNEL_LABEL_MAP[c] ?? c).join("、");
      confirmTitle.value = "Webhook 地址已变更";
      confirmDesc.value = `渠道「${names}」的 Webhook 地址较原批次已发生变化。确认将原批次历史报告发送到当前新配置的目标群？`;
      pendingOpts.value = { ...opts, confirm_webhook_change: true };
      confirmOpen.value = true;
      return;
    }
    confirmOpen.value = false;
    pendingOpts.value = null;
    showToast(`已提交历史补发（${res.queued} 段，沿用原采集时间，未访问设备）`);
    emit("resent", detail.value.run_id);
    await load();
  } catch (e) {
    toastError(e, "补发历史报告失败");
  } finally {
    resending.value = false;
  }
}

function confirmPendingResend(): void {
  if (!pendingOpts.value) return;
  void executeResend(pendingOpts.value);
}

const DELIVERY_SEG_LABELS: Record<string, string> = {
  pending: "待发送",
  sending: "发送中",
  sent: "已送达",
  failed: "失败",
  unknown: "送达不明",
};

const ITEM_STATUS_LABELS: Record<string, string> = {
  valid: "采集成功",
  failed: "采集失败",
  cutoff_incomplete: "截止未完成",
  skipped: "已跳过",
};
</script>

<template>
  <NmSheet
    v-model:open="open"
    :title="detail ? `批次详情 · ${detail.plan_name}` : '批次详情'"
    :description="detail ? `${TRIGGER_KIND_LABELS[detail.trigger_kind] ?? detail.trigger_kind} · 计划日 ${detail.plan_date} ${detail.slot_time || '手动'} · 批次 ${detail.run_id}` : ''"
    :width="680"
  >
    <template v-if="detail" #actions>
      <NmButton v-if="hasFailed" size="sm" variant="primary" :loading="resending" data-test="resend-failed-btn" @click="triggerResend(true)">
        仅补发失败段
      </NmButton>
      <NmButton size="sm" :loading="resending" data-test="resend-all-btn" @click="triggerResend(false)">
        补发历史报告
      </NmButton>
      <span class="action-hint">补发沿用原批次脱敏快照并标注原采集时间，不访问设备</span>
    </template>

    <p v-if="loadError" class="form-error" role="alert">{{ loadError }}</p>
    <p v-else-if="loading && !detail" class="muted-text">加载批次详情…</p>

    <template v-if="detail">
      <div class="sheet-card meta-grid">
        <div><span class="k">开始时间</span><strong class="num">{{ detail.started_at }}</strong></div>
        <div><span class="k">汇总截止</span><strong class="num">{{ detail.cutoff_at }}</strong></div>
        <div><span class="k">完成时间</span><strong class="num">{{ detail.finished_at || "-" }}</strong></div>
        <div><span class="k">采集状态</span><strong>{{ COLLECTION_STATUS_LABELS[detail.collection_status] ?? detail.collection_status }}</strong></div>
        <div><span class="k">投递状态</span><strong>{{ DELIVERY_STATUS_LABELS[detail.delivery_status] ?? detail.delivery_status }}</strong></div>
        <div><span class="k">地址脱敏</span><strong>{{ detail.hide_address ? "已隐藏" : "已显示" }}</strong></div>
      </div>

      <p v-if="detail.skip_reason" class="warn-strip">跳过原因：{{ detail.skip_reason }}</p>

      <div class="count-strip num" data-test="run-counts">
        <span>计划 <strong>{{ detail.summary_counts.planned ?? 0 }}</strong></span>
        <span>成功 <strong>{{ detail.summary_counts.valid ?? 0 }}</strong></span>
        <span>失败 <strong>{{ detail.summary_counts.failed ?? 0 }}</strong></span>
        <span>未完成 <strong>{{ detail.summary_counts.cutoff_incomplete ?? 0 }}</strong></span>
        <span>跳过 <strong>{{ detail.summary_counts.skipped ?? 0 }}</strong></span>
        <span class="sep">|</span>
        <span class="c-abn">异常 {{ detail.summary_counts.abnormal ?? 0 }}</span>
        <span class="c-warn">预警 {{ detail.summary_counts.warning ?? 0 }}</span>
        <span>不全 {{ detail.summary_counts.data_incomplete ?? 0 }}</span>
        <span class="c-ok">正常 {{ detail.summary_counts.normal ?? 0 }}</span>
      </div>

      <section class="sheet-section">
        <h3>逐台设备采集明细（{{ detail.items.length }}）</h3>
        <table class="data-table">
          <thead>
            <tr>
              <th>设备</th>
              <th>采集结果</th>
              <th>结论 / 标签</th>
              <th>说明 / 失败原因</th>
            </tr>
          </thead>
          <tbody>
            <tr v-for="item in detail.items" :key="item.target_ref" data-test="run-item-row">
              <td>
                <div class="item-name">{{ item.display_name || item.target_name }}</div>
                <div class="muted-text">{{ item.target_group }} · {{ item.device_role }}</div>
              </td>
              <td>{{ ITEM_STATUS_LABELS[item.collection_status] ?? item.collection_status }}</td>
              <td>
                <span v-if="item.conclusion" class="concl-tag" :class="`concl-${item.conclusion}`">
                  {{ CONCLUSION_LABELS[item.conclusion] ?? item.conclusion }}
                </span>
                <span v-for="tag in item.tags" :key="tag" class="mini-tag">{{ tag }}</span>
              </td>
              <td class="err-cell">{{ item.error_msg || (item.latency_ms != null ? `延迟 ${item.latency_ms} ms` : "-") }}</td>
            </tr>
            <tr v-if="!detail.items.length"><td colspan="4" class="muted-text">本批次无设备明细</td></tr>
          </tbody>
        </table>
      </section>

      <section class="sheet-section">
        <h3>分渠道分段投递记录（{{ detail.deliveries.length }}）</h3>
        <table class="data-table">
          <thead>
            <tr>
              <th>渠道与分段</th>
              <th>状态</th>
              <th>尝试次数</th>
              <th>时间 / 脱敏原因</th>
            </tr>
          </thead>
          <tbody>
            <tr v-for="d in detail.deliveries" :key="d.delivery_id" data-test="run-delivery-row">
              <td>
                <strong>{{ CHANNEL_LABEL_MAP[d.channel] ?? d.channel }}</strong>
                <span class="num muted-text"> 第 {{ d.segment_index }}/{{ d.segment_total }} 段</span>
                <span v-if="d.is_resend" class="mini-tag">补发</span>
              </td>
              <td>
                <span class="deliv-tag" :class="`ds-${d.status}`">{{ DELIVERY_SEG_LABELS[d.status] ?? d.status }}</span>
              </td>
              <td class="num">{{ d.attempts }}/{{ d.max_attempts }}</td>
              <td class="err-cell">
                <div>{{ d.sent_at || d.updated_at }}</div>
                <div v-if="d.last_error" class="deliv-err">{{ d.last_error }}</div>
                <div v-if="d.status === 'unknown'" class="deliv-warn">请人工核对群消息后再决定是否补发</div>
                <div v-else-if="d.next_retry_at && d.status === 'failed'" class="muted-text">下次重试：{{ d.next_retry_at }}</div>
              </td>
            </tr>
            <tr v-if="!detail.deliveries.length"><td colspan="4" class="muted-text">本批次尚未向任何机器人发起推送</td></tr>
          </tbody>
        </table>
      </section>

      <section v-if="detail.reports.length" class="sheet-section">
        <h3>脱敏报告存档（{{ detail.reports.length }} 段）</h3>
        <div v-for="seg in detail.reports" :key="`${seg.channel}-${seg.report_mode}-${seg.segment_index}`" class="seg-card">
          <div class="seg-head">
            <strong>{{ seg.title }}</strong>
            <span class="muted-text">{{ CHANNEL_LABEL_MAP[seg.channel] ?? seg.channel }} · {{ seg.segment_index }}/{{ seg.segment_total }}</span>
          </div>
          <pre class="mono-box">{{ seg.content_markdown }}</pre>
        </div>
      </section>
    </template>
  </NmSheet>

  <NmDialog
    v-model:open="confirmOpen"
    :title="confirmTitle"
    :description="confirmDesc"
    confirm-text="确认补发"
    :busy="resending"
    @confirm="confirmPendingResend"
  />
</template>

<style scoped>
.action-hint { font-size: 12px; color: var(--ink-secondary); align-self: center; }
.meta-grid { display: grid; grid-template-columns: repeat(3, 1fr); gap: 10px; font-size: 12.5px; }
.meta-grid .k { display: block; color: var(--ink-secondary); font-size: 12px; }
.warn-strip { margin: 0; padding: 8px 10px; border-radius: 8px; background: var(--warn-bg); color: var(--warn); font-size: 13px; }
.count-strip { display: flex; flex-wrap: wrap; gap: 10px; padding: 8px 12px; border-radius: 9px; background: var(--surface-subtle); border: 1px solid var(--line); font-size: 13px; }
.count-strip .sep { color: var(--line-strong); }
.c-abn { color: var(--danger); font-weight: 600; }
.c-warn { color: var(--warn); font-weight: 600; }
.c-ok { color: var(--ok); font-weight: 600; }
.item-name { font-weight: 600; }
.concl-tag, .deliv-tag { display: inline-block; padding: 1px 6px; border-radius: 5px; font-size: 11.5px; font-weight: 600; }
.concl-abnormal, .ds-failed { background: var(--danger-bg); color: var(--danger); }
.concl-warning, .ds-unknown { background: var(--warn-bg); color: var(--warn); }
.concl-data_incomplete, .ds-pending, .ds-sending { background: rgba(0, 0, 0, 0.06); color: var(--ink-secondary); }
.concl-normal, .ds-sent { background: rgba(36, 138, 61, 0.12); color: var(--ok); }
.mini-tag { display: inline-block; margin-left: 4px; padding: 1px 5px; border-radius: 4px; border: 1px solid var(--line-strong); font-size: 11px; color: var(--ink-secondary); }
.err-cell { font-size: 12.5px; color: var(--ink-secondary); max-width: 240px; word-break: break-word; }
.deliv-err { color: var(--danger); margin-top: 2px; }
.deliv-warn { color: var(--warn); margin-top: 2px; }
.seg-card { display: flex; flex-direction: column; gap: 6px; margin-bottom: 10px; }
.seg-head { display: flex; justify-content: space-between; font-size: 12.5px; }
</style>
