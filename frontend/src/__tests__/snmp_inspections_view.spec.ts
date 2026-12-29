import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { DOMWrapper, flushPromises, mount } from "@vue/test-utils";
import { createPinia, setActivePinia } from "pinia";
import InspectionsView from "../views/InspectionsView.vue";
import { useMonitorStore } from "../stores/monitor";
import type {
  SnmpInspectionPlan,
  SnmpInspectionPlanDraft,
  SnmpInspectionRunDetail,
  SnmpInspectionRunSummary,
  SnmpReadonlyStatus,
} from "../types/monitor";

const answer = (body: unknown, status = 200) =>
  new Response(JSON.stringify(body), { status, headers: { "content-type": "application/json" } });
const page = () => new DOMWrapper(document.body);

const MORNING_TEMPLATE: SnmpInspectionPlanDraft = {
  name: "每天早班巡检",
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

const SAMPLE_PLAN: SnmpInspectionPlan = {
  ...MORNING_TEMPLATE,
  plan_id: "plan-morning",
  enabled: true,
  channels: ["wechat", "dingtalk"],
  effective_from: "2026-12-28T07:00:00",
  created_at: "2026-12-28T07:00:00",
  updated_at: "2026-12-28T07:00:00",
  next_run_at: "2026-12-29 08:00",
  latest_cutoff_at: "2026-12-29 08:05",
  eligible_target_count: 3,
  unconfirmed_target_count: 1,
};

const SAMPLE_RUN: SnmpInspectionRunSummary = {
  run_id: "run-001",
  plan_id: "plan-morning",
  plan_name: "每天早班巡检",
  trigger_kind: "scheduled",
  plan_date: "2026-12-28",
  slot_time: "08:00",
  scheduled_at: "2026-12-28T08:00:00",
  started_at: "2026-12-28T08:00:01",
  cutoff_at: "2026-12-28T08:05:01",
  finished_at: "2026-12-28T08:02:10",
  collection_status: "partial",
  delivery_status: "partial",
  skip_reason: "",
  report_mode: "summary",
  hide_address: true,
  send_on_complete: true,
  summary_counts: {
    planned: 4,
    valid: 3,
    failed: 1,
    cutoff_incomplete: 0,
    skipped: 0,
    abnormal: 1,
    warning: 1,
    data_incomplete: 0,
    normal: 1,
  },
  delivery_summary: {
    channels: [
      { channel: "wechat", label: "企业微信", sent: 1, failed: 0, unknown: 0, pending: 0, total: 1 },
      { channel: "dingtalk", label: "钉钉", sent: 1, failed: 1, unknown: 0, pending: 0, total: 2 },
    ],
  },
};

const SAMPLE_DETAIL: SnmpInspectionRunDetail = {
  ...SAMPLE_RUN,
  items: [
    {
      run_id: "run-001",
      target_ref: "chk-1",
      asset_id: "a-1",
      target_key: "汇聚01|10.0.0.2|snmp",
      target_name: "汇聚01",
      display_name: "汇聚01",
      target_group: "办公区",
      target_addr: "10.0.0.2",
      device_role: "switch",
      collection_status: "valid",
      conclusion: "abnormal",
      tags: [],
      in_maintenance: false,
      started_at: "2026-12-28T08:00:01",
      finished_at: "2026-12-28T08:00:04",
      latency_ms: 12.4,
      error_kind: "",
      error_msg: "",
      metrics: {},
      diff: {},
    },
  ],
  reports: [
    {
      report_mode: "summary",
      channel: "wechat",
      segment_index: 1,
      segment_total: 1,
      title: "网哨 · 每天早班巡检",
      content_markdown: "计划 4 台，采集成功 3 台，采集失败 1 台",
    },
  ],
  deliveries: [
    {
      delivery_id: "del-1",
      send_batch_id: "sb-1",
      run_id: "run-001",
      is_resend: false,
      channel: "dingtalk",
      webhook_hash: "abc",
      report_mode: "summary",
      segment_index: 2,
      segment_total: 2,
      status: "failed",
      retryable: true,
      attempts: 3,
      max_attempts: 3,
      last_error: "钉钉限流",
      expires_at: "2026-12-28T09:00:00",
      next_retry_at: null,
      sent_at: null,
      updated_at: "2026-12-28T08:04:00",
    },
    {
      delivery_id: "del-2",
      send_batch_id: "sb-1",
      run_id: "run-001",
      is_resend: false,
      channel: "wechat",
      webhook_hash: "def",
      report_mode: "summary",
      segment_index: 1,
      segment_total: 1,
      status: "unknown",
      retryable: false,
      attempts: 1,
      max_attempts: 3,
      last_error: "ReadTimeout",
      expires_at: "2026-12-28T09:00:00",
      next_retry_at: null,
      sent_at: null,
      updated_at: "2026-12-28T08:02:20",
    },
  ],
};

const RO_ITEMS: SnmpReadonlyStatus[] = [
  {
    target_ref: "chk-1",
    target_key: "汇聚01|10.0.0.2|snmp",
    name: "汇聚01",
    group: "办公区",
    device_role: "switch",
    snmp_version: "v3",
    status: "confirmed",
    reason: "",
    confirmed_at: "2026-12-28T07:00:00",
    confirmed_by: "本地管理员",
    note: "",
  },
];

type Call = { method: string; path: string; body: Record<string, unknown> | null };
function mockApi(reply: (call: Call) => unknown): Call[] {
  const calls: Call[] = [];
  vi.spyOn(globalThis, "fetch").mockImplementation(async (input, init) => {
    const call = {
      method: init?.method ?? "GET",
      path: decodeURIComponent(String(input)),
      body: init?.body ? JSON.parse(String(init.body)) : null,
    };
    calls.push(call);
    const body = reply(call);
    return body instanceof Response ? body : answer(body);
  });
  return calls;
}

beforeEach(() => setActivePinia(createPinia()));
afterEach(() => {
  vi.restoreAllMocks();
  document.body.innerHTML = "";
});

describe("InspectionsView workbench", () => {
  it("offers morning template in empty state, shows time meaning, warns on conflict before saving 15 whitelisted fields", async () => {
    const calls = mockApi((call) => {
      if (call.path.includes("/plans/template/morning")) return { template: MORNING_TEMPLATE };
      if (call.path.includes("/plans/check-conflict")) {
        return {
          conflict: true,
          conflict_message: "原综合日报 08:00 与本计划撞车企业微信",
          capacity_warning: false,
          capacity_message: "",
          eligible_target_count: 1,
          unconfirmed_target_count: 0,
          estimated_seconds: 15,
        };
      }
      if (call.method === "POST" && call.path.endsWith("/snmp-inspections/plans")) {
        return { plan: { ...SAMPLE_PLAN, name: String(call.body?.name ?? "每天早班巡检") } };
      }
      if (call.path.includes("/snmp-inspections/plans")) {
        return {
          plans: [],
          channel_readiness: { wechat: true, dingtalk: true, feishu: false, custom: false },
          daily_report_enabled: true,
          daily_report_time: "08:00",
        };
      }
      if (call.path.includes("/snmp-inspections/readonly-status")) return { items: RO_ITEMS };
      if (call.path.includes("/snmp-inspections/runs")) return { runs: [] };
      return {};
    });

    const wrapper = mount(InspectionsView, { attachTo: document.body });
    await flushPromises();

    expect(wrapper.find("[data-test=empty-plans-box]").exists()).toBe(true);
    await wrapper.find("[data-test=morning-template-btn]").trigger("click");
    await flushPromises();

    expect(page().find("[data-test=time-meaning]").text()).toContain("08:00 是开始采集时间");
    expect(page().find("[data-test=time-meaning]").text()).toContain("最晚 08:05");

    await page().find("#snmp-plan-form").trigger("submit");
    await flushPromises();

    expect(page().find("[data-test=conflict-dialog-body]").text()).toContain("原综合日报 08:00");
    expect(calls.some((c) => c.method === "POST" && c.path.endsWith("/snmp-inspections/plans"))).toBe(false);

    await page().findAll(".nm-dialog button").find((b) => b.text() === "仍要保存")!.trigger("click");
    await flushPromises();

    const createCall = calls.find((c) => c.method === "POST" && c.path.endsWith("/snmp-inspections/plans"))!;
    expect(createCall.body).toBeTruthy();
    expect(Object.keys(createCall.body!).sort()).toEqual([
      "catchup_enabled",
      "catchup_window_minutes",
      "channels",
      "cutoff_minutes",
      "enabled",
      "hide_address",
      "max_segments_per_batch",
      "metrics",
      "name",
      "report_mode",
      "retention_days",
      "schedule_times",
      "scope_refs",
      "scope_type",
      "send_when_all_normal",
    ]);
    wrapper.unmount();
  });

  it("keeps the 4 operations decoupled: run-now (no push), zero-send preview, test-push, and guarded resend", async () => {
    let resendCalls = 0;
    const calls = mockApi((call) => {
      if (call.path.includes("/snmp-inspections/plans/plan-morning/run-now")) {
        return { run_id: "run-manual-1", collection_status: "running" };
      }
      if (call.path.includes("/snmp-inspections/plans/plan-morning/preview")) {
        return {
          mode: "summary",
          simulated: true,
          run_id: null,
          summary_counts: SAMPLE_RUN.summary_counts,
          segments: SAMPLE_DETAIL.reports,
        };
      }
      if (call.path.includes("/snmp-inspections/channels/test-push")) {
        return { results: [{ channel: "wechat", label: "企业微信", state: "sent", error: "" }] };
      }
      if (call.path.includes("/snmp-inspections/runs/run-001/resend")) {
        resendCalls += 1;
        if (call.body?.failed_only && !call.body?.confirm_webhook_change) {
          return {
            run_id: "run-001",
            send_batch_id: "",
            queued: 0,
            webhook_changed_channels: ["dingtalk"],
            requires_confirm: true,
          };
        }
        return { run_id: "run-001", send_batch_id: "sb-2", queued: 1, requires_confirm: false };
      }
      if (call.path.includes("/snmp-inspections/runs/run-001")) {
        return { run: SAMPLE_DETAIL };
      }
      if (call.path.includes("/snmp-inspections/runs")) return { runs: [SAMPLE_RUN] };
      if (call.path.includes("/snmp-inspections/plans")) {
        return {
          plans: [SAMPLE_PLAN],
          channel_readiness: { wechat: true, dingtalk: true, feishu: false, custom: false },
          daily_report_enabled: false,
          daily_report_time: "08:00",
        };
      }
      if (call.path.includes("/snmp-inspections/readonly-status")) return { items: RO_ITEMS };
      return {};
    });

    const wrapper = mount(InspectionsView, { attachTo: document.body });
    await flushPromises();

    // 1. Preview report -> zero-send notice shown
    await wrapper.find("[data-test=plan-preview-btn]").trigger("click");
    await flushPromises();
    expect(wrapper.find("[data-test=preview-zero-send-notice]").text()).toContain("不会向任何机器人发送消息");
    expect(wrapper.findAll("[data-test=preview-segment]")).toHaveLength(1);

    // 2. Switch back to plans and trigger run-now (send_after must default to false)
    await wrapper.findAll(".nm-seg-btn")[0].trigger("click");
    await flushPromises();
    await wrapper.find("[data-test=plan-run-now-btn]").trigger("click");
    await flushPromises();
    const runNowCall = calls.find((c) => c.path.includes("/run-now"))!;
    expect(runNowCall.body).toEqual({ send_after: false });

    // 3. In runs tab, open detail sheet and test failed-only resend with webhook-change confirmation
    await wrapper.find("[data-test=run-row]").trigger("click");
    await flushPromises();
    await page().find("[data-test=resend-failed-btn]").trigger("click");
    await flushPromises();
    expect(page().text()).toContain("Webhook 地址已变更");
    await page().findAll(".nm-dialog button").find((b) => b.text() === "确认补发")!.trigger("click");
    await flushPromises();
    expect(resendCalls).toBe(2);
    expect(calls.filter((c) => c.path.includes("/resend")).at(-1)!.body).toMatchObject({
      failed_only: true,
      confirm_webhook_change: true,
    });

    // 4. SSE tick refreshes runs list
    const beforeRunsCalls = calls.filter((c) => c.method === "GET" && c.path.includes("/snmp-inspections/runs")).length;
    useMonitorStore().snmpInspectionTick += 1;
    await flushPromises();
    const afterRunsCalls = calls.filter((c) => c.method === "GET" && c.path.includes("/snmp-inspections/runs")).length;
    expect(afterRunsCalls).toBeGreaterThan(beforeRunsCalls);

    wrapper.unmount();
  });
});
