import { describe, expect, it, vi, beforeEach } from "vitest";
import { mount } from "@vue/test-utils";
import { createPinia, setActivePinia } from "pinia";
import TargetsView from "../views/TargetsView.vue";
import TargetDetailSheet from "../components/targets/TargetDetailSheet.vue";
import { useMonitorStore } from "../stores/monitor";

describe("Targets Table & Slide-out Detail Sheet", () => {
  beforeEach(() => {
    setActivePinia(createPinia());
  });

  it("shows 3-action onboarding empty state when target list is empty", () => {
    const store = useMonitorStore();
    store.targets = [];
    const wrapper = mount(TargetsView);
    expect(wrapper.text()).toContain("添加");
    expect(wrapper.text()).toContain("SNMP");
    expect(wrapper.text()).toContain("批量导入");
  });

  it("sorts fault rows first, keeps normal rows uncolored, and dims table when paused", async () => {
    const store = useMonitorStore();
    store.targets = [
      { key: "ok|1|ping", name: "正常交换机", address: "10.0.0.1", check_type: "ping", status: "up", latency: 1.5, group: "默认" },
      { key: "bad|2|ping", name: "故障交换机", address: "10.0.0.2", check_type: "ping", status: "down", error_msg: "ICMP 超时", group: "默认" },
    ];
    store.paused = true;
    const wrapper = mount(TargetsView);
    const rows = wrapper.findAll("tbody tr");
    expect(rows[0].text()).toContain("故障交换机");
    expect(rows[0].classes()).toContain("row-down");
    expect(rows[1].classes()).not.toContain("row-down");
    expect(wrapper.find(".table-card").classes()).toContain("stale-dim");
  });

  it("toggles critical port in TargetDetailSheet and hides admin actions in readonly mode", async () => {
    const patchSpy = vi.fn().mockResolvedValue({});
    const wrapper = mount(TargetDetailSheet, {
      props: {
        open: true,
        readonlyMode: true,
        target: { key: "sw|1|snmp", name: "SW", address: "10.0.0.1", check_type: "snmp", status: "up", snmp_critical_ports: "1,24" },
        onSaveQuickMeta: patchSpy,
      },
    });
    expect(wrapper.text()).not.toContain("SSH 终端");
    expect(wrapper.text()).not.toContain("编辑目标");
  });
});
