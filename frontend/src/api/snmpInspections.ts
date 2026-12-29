import { api } from "./client";
import type {
  SnmpChannelKey,
  SnmpInspectionMetricKey,
  SnmpInspectionPlan,
  SnmpInspectionPlanDraft,
  SnmpInspectionRunDetail,
  SnmpInspectionRunSummary,
  SnmpPlanConflictResult,
  SnmpPlansListResponse,
  SnmpPreviewResult,
  SnmpReadonlyStatus,
  SnmpReportMode,
  SnmpResendResult,
  SnmpTestPushChannelResult,
} from "../types/monitor";

export const SNMP_METRIC_OPTIONS: { key: SnmpInspectionMetricKey; label: string; desc: string; required?: boolean }[] = [
  { key: "identity", label: "设备身份", desc: "名称、厂商、型号与系统版本", required: true },
  { key: "uptime", label: "运行时长", desc: "sysUpTime 与疑似重启比对", required: true },
  { key: "resources", label: "核心资源", desc: "CPU、内存、服务器磁盘使用率" },
  { key: "critical_ports", label: "关键接口", desc: "在线端口数与关键上联口状态" },
  { key: "hardware", label: "硬件状态", desc: "风扇、电源模块异常检测" },
  { key: "temperature", label: "设备温度", desc: "机箱/主板温度传感器" },
  { key: "bandwidth", label: "接口带宽", desc: "v2c/v3 64 位计数器 2 秒双采样" },
  { key: "port_quality", label: "错包 / 丢包", desc: "2 秒双采样并折算每分钟速率" },
  { key: "optical_ddm", label: "光功率 DDM", desc: "光模块收发光功率与低光预警" },
];

export const SNMP_CHANNEL_OPTIONS: { key: SnmpChannelKey; label: string }[] = [
  { key: "wechat", label: "企业微信" },
  { key: "dingtalk", label: "钉钉" },
  { key: "feishu", label: "飞书" },
  { key: "custom", label: "自定义 Webhook" },
];

export const CHANNEL_LABEL_MAP: Record<string, string> = {
  wechat: "企业微信",
  dingtalk: "钉钉",
  feishu: "飞书",
  custom: "自定义 Webhook",
  preview: "本机预览",
};

export const COLLECTION_STATUS_LABELS: Record<string, string> = {
  running: "采集中",
  completed: "全部完成",
  partial: "部分完成",
  missed: "已错过",
  skipped_paused: "暂停跳过",
  failed: "采集失败",
  aborted_crash: "崩溃中断",
};

export const DELIVERY_STATUS_LABELS: Record<string, string> = {
  not_sent: "未推送",
  suppressed_empty: "无有效采集（仅本机告警）",
  suppressed_normal: "全正常未推送",
  pending: "待发送",
  sent: "已送达",
  partial: "部分失败",
  failed: "发送失败",
  unknown: "送达不明（需核对）",
};

export const CONCLUSION_LABELS: Record<string, string> = {
  abnormal: "异常",
  warning: "预警",
  data_incomplete: "数据不全",
  normal: "正常",
};

export const TRIGGER_KIND_LABELS: Record<string, string> = {
  scheduled: "定时巡检",
  catchup: "错过补采",
  manual: "立即巡检",
};

/** Build a clean 15-field whitelisted plan payload (never sends plan_id/effective_from/timestamps). */
export function pickPlanDraft(draft: Partial<SnmpInspectionPlanDraft>): SnmpInspectionPlanDraft {
  return {
    name: String(draft.name ?? "").trim(),
    enabled: Boolean(draft.enabled ?? false),
    schedule_times: [...(draft.schedule_times ?? ["08:00"])],
    scope_type: draft.scope_type ?? "all",
    scope_refs: [...(draft.scope_refs ?? [])],
    metrics: [...(draft.metrics ?? ["identity", "uptime", "resources", "critical_ports", "hardware"])],
    report_mode: draft.report_mode ?? "summary",
    max_segments_per_batch: Number(draft.max_segments_per_batch ?? 6) || 6,
    channels: [...(draft.channels ?? [])],
    hide_address: draft.hide_address ?? true,
    send_when_all_normal: draft.send_when_all_normal ?? true,
    cutoff_minutes: Number(draft.cutoff_minutes ?? 5) || 5,
    catchup_enabled: draft.catchup_enabled ?? true,
    catchup_window_minutes: Number(draft.catchup_window_minutes ?? 60) || 60,
    retention_days: Number(draft.retention_days ?? 30) || 30,
  };
}

export const snmpInspectionsApi = {
  getReadonlyStatus: () =>
    api.get<{ items: SnmpReadonlyStatus[] }>("/snmp-inspections/readonly-status"),

  confirmReadonly: (target_refs: string[], note = "") =>
    api.post<{ confirmed: string[]; items: SnmpReadonlyStatus[] }>("/snmp-inspections/readonly-confirm", {
      target_refs,
      note,
    }),

  revokeReadonly: (target_refs: string[]) =>
    api.post<{ revoked: number; items: SnmpReadonlyStatus[] }>("/snmp-inspections/readonly-revoke", {
      target_refs,
    }),

  getMorningTemplate: () =>
    api.get<{ template: SnmpInspectionPlanDraft }>("/snmp-inspections/plans/template/morning"),

  checkConflict: (draft: SnmpInspectionPlanDraft) =>
    api.post<SnmpPlanConflictResult>("/snmp-inspections/plans/check-conflict", pickPlanDraft(draft)),

  listPlans: () =>
    api.get<SnmpPlansListResponse>("/snmp-inspections/plans"),

  createPlan: (draft: SnmpInspectionPlanDraft) =>
    api.post<{ plan: SnmpInspectionPlan }>("/snmp-inspections/plans", pickPlanDraft(draft)),

  updatePlan: (planId: string, draft: SnmpInspectionPlanDraft) =>
    api.put<{ plan: SnmpInspectionPlan }>(`/snmp-inspections/plans/${encodeURIComponent(planId)}`, pickPlanDraft(draft)),

  togglePlan: (planId: string, enabled: boolean) =>
    api.post<{ plan: SnmpInspectionPlan }>(`/snmp-inspections/plans/${encodeURIComponent(planId)}/toggle`, { enabled }),

  deletePlan: (planId: string) =>
    api.delete<{ deleted: boolean; plan_id: string }>(`/snmp-inspections/plans/${encodeURIComponent(planId)}`),

  runNow: (planId: string, send_after = false) =>
    api.post<{ run_id: string; collection_status: string }>(
      `/snmp-inspections/plans/${encodeURIComponent(planId)}/run-now`,
      { send_after },
    ),

  previewReport: (
    planId: string,
    opts: { run_id?: string | null; report_mode?: SnmpReportMode | null; hide_address?: boolean | null } = {},
  ) =>
    api.post<SnmpPreviewResult>(`/snmp-inspections/plans/${encodeURIComponent(planId)}/preview`, {
      run_id: opts.run_id ?? null,
      report_mode: opts.report_mode ?? null,
      hide_address: opts.hide_address ?? null,
    }),

  testPush: (channels: SnmpChannelKey[], plan_name = "") =>
    api.post<{ results: SnmpTestPushChannelResult[] }>("/snmp-inspections/channels/test-push", {
      channels,
      plan_name,
    }),

  resendRun: (
    runId: string,
    opts: {
      channels?: SnmpChannelKey[] | null;
      failed_only?: boolean;
      include_unknown?: boolean;
      confirm_webhook_change?: boolean;
    } = {},
  ) =>
    api.post<SnmpResendResult>(`/snmp-inspections/runs/${encodeURIComponent(runId)}/resend`, {
      channels: opts.channels ?? null,
      failed_only: opts.failed_only ?? false,
      include_unknown: opts.include_unknown ?? false,
      confirm_webhook_change: opts.confirm_webhook_change ?? false,
    }),

  listRuns: (query: {
    plan_id?: string;
    date_from?: string;
    date_to?: string;
    collection_status?: string;
    delivery_status?: string;
    limit?: number;
    offset?: number;
  } = {}) =>
    api.get<{ runs: SnmpInspectionRunSummary[] }>("/snmp-inspections/runs", query),

  getRunDetail: (runId: string) =>
    api.get<{ run: SnmpInspectionRunDetail }>(`/snmp-inspections/runs/${encodeURIComponent(runId)}`),
};
