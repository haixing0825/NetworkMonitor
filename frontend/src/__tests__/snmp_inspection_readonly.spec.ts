import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { DOMWrapper, flushPromises, mount } from "@vue/test-utils";
import { createPinia, setActivePinia } from "pinia";
import { createMemoryHistory, createRouter } from "vue-router";
import SidebarNav from "../components/layout/SidebarNav.vue";
import TargetsView from "../views/TargetsView.vue";
import { installGuards, routes } from "../router";
import { useMonitorStore } from "../stores/monitor";
import type { SnmpReadonlyStatus, TargetRow } from "../types/monitor";

const answer = (body: unknown, status = 200) =>
  new Response(JSON.stringify(body), { status, headers: { "content-type": "application/json" } });
const setMode = (mode?: string) => {
  (window as unknown as { __NM_MODE__?: string }).__NM_MODE__ = mode;
};
const page = () => new DOMWrapper(document.body);

const SNMP_TARGET = (over: Partial<TargetRow> = {}): TargetRow => ({
  key: "核心01|10.0.0.1|snmp",
  check_id: "chk-core-01",
  name: "核心01",
  address: "10.0.0.1",
  check_type: "snmp",
  status: "up",
  group: "办公区",
  ...over,
});

const RO_ITEM = (over: Partial<SnmpReadonlyStatus> = {}): SnmpReadonlyStatus => ({
  target_ref: "chk-core-01",
  target_key: "核心01|10.0.0.1|snmp",
  name: "核心01",
  group: "办公区",
  device_role: "switch",
  snmp_version: "v3",
  status: "unconfirmed",
  reason: "",
  confirmed_at: null,
  confirmed_by: "本地管理员",
  note: "",
  ...over,
});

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
  setMode(undefined);
  document.body.innerHTML = "";
});

describe("SNMP inspection navigation and route guards", () => {
  it("shows SNMP 巡检 in local mode and hides/redirects it in LAN readonly mode", async () => {
    const localRouter = installGuards(createRouter({ history: createMemoryHistory(), routes }));
    await localRouter.push("/targets");
    await localRouter.isReady();
    const localNav = mount(SidebarNav, { global: { plugins: [localRouter] } });
    expect(localNav.text()).toContain("SNMP 巡检");
    await localRouter.push("/inspections");
    expect(localRouter.currentRoute.value.path).toBe("/inspections");
    localNav.unmount();

    setMode("readonly");
    const roRouter = installGuards(createRouter({ history: createMemoryHistory(), routes }));
    await roRouter.push("/noc");
    await roRouter.isReady();
    const roNav = mount(SidebarNav, { global: { plugins: [roRouter] } });
    expect(roNav.text()).not.toContain("SNMP 巡检");
    await roRouter.push("/inspections");
    expect(roRouter.currentRoute.value.path).toBe("/noc");
    roNav.unmount();
  });
});

describe("TargetsView SNMP readonly confirmation linkage", () => {
  it("renders readonly badge, confirms with ack checkbox, and supports revoking via POST /readonly-revoke", async () => {
    let statusItem = RO_ITEM({ status: "unconfirmed" });
    const calls = mockApi((call) => {
      if (call.path.includes("/snmp-inspections/readonly-status")) return { items: [statusItem] };
      if (call.path.includes("/snmp-inspections/readonly-confirm")) {
        statusItem = RO_ITEM({ status: "confirmed", confirmed_at: "2026-12-28T18:00:00", note: String(call.body?.note ?? "") });
        return { confirmed: [statusItem.target_ref], items: [statusItem] };
      }
      if (call.path.includes("/snmp-inspections/readonly-revoke")) {
        statusItem = RO_ITEM({ status: "unconfirmed" });
        return { revoked: 1, items: [statusItem] };
      }
      return {};
    });

    useMonitorStore().targets = [SNMP_TARGET()];
    const wrapper = mount(TargetsView, { attachTo: document.body });
    await flushPromises();

    const badge = wrapper.find("[data-test=snmp-ro-badge]");
    expect(badge.exists()).toBe(true);
    expect(badge.text()).toBe("待确认只读");

    await badge.trigger("click");
    await flushPromises();

    const confirmBtn = page().findAll(".nm-dialog button").find((b) => b.text() === "确认只读授权")!;
    expect(confirmBtn.attributes("disabled")).toBeDefined();

    await page().find("[data-test=ro-ack]").setValue(true);
    await confirmBtn.trigger("click");
    await flushPromises();

    const confirmCall = calls.find((c) => c.path.includes("/snmp-inspections/readonly-confirm"))!;
    expect(confirmCall.method).toBe("POST");
    expect(confirmCall.body).toMatchObject({ target_refs: ["chk-core-01"] });
    expect(wrapper.find("[data-test=snmp-ro-badge]").text()).toBe("只读已确认");

    await wrapper.find("[data-test=snmp-ro-badge]").trigger("click");
    await flushPromises();
    await page().find("[data-test=ro-revoke-btn]").trigger("click");
    await flushPromises();

    const revokeCall = calls.find((c) => c.path.includes("/snmp-inspections/readonly-revoke"))!;
    expect(revokeCall.method).toBe("POST");
    expect(revokeCall.body).toEqual({ target_refs: ["chk-core-01"] });
    expect(wrapper.find("[data-test=snmp-ro-badge]").text()).toBe("待确认只读");

    wrapper.unmount();
  });
});
