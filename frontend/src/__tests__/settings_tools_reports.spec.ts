import { describe, expect, it, beforeEach } from "vitest";
import { mount } from "@vue/test-utils";
import { createPinia, setActivePinia } from "pinia";
import SettingsView from "../views/SettingsView.vue";
import ToolsView from "../views/ToolsView.vue";

describe("Grouped Settings & Tools Center", () => {
  beforeEach(() => {
    setActivePinia(createPinia());
  });

  it("isolates settings sections cleanly and blocks passwordless 0.0.0.0 LAN exposure", async () => {
    const wrapper = mount(SettingsView, {
      props: {
        initialSettings: {
          wechat_enabled: true,
          web_dashboard_enabled: true,
          web_dashboard_host: "0.0.0.0",
          web_dashboard_password: "",
        },
      },
    });
    // 默认在“通知与机器人”分区，不混排开机自启项
    expect(wrapper.text()).toContain("企业微信");
    expect(wrapper.text()).not.toContain("开机自动静默启动");

    // 切换到“局域网大屏与启动”分区并校验无密码拦截
    await wrapper.find('[data-stab="lan"]').trigger("click");
    expect(wrapper.text()).toContain("开机自动静默启动");
    await wrapper.find('[data-testid="save-settings"]').trigger("click");
    expect(wrapper.text()).toContain("密码");
  });

  it("renders all 6 troubleshooting tool cards and opens corresponding slide-out sheet", async () => {
    const wrapper = mount(ToolsView);
    const cards = wrapper.findAll('[data-testid^="tool-card-"]');
    expect(cards.length).toBe(6);
    await wrapper.find('[data-testid="tool-card-backup"]').trigger("click");
    expect(wrapper.text()).toContain("SSH");
  });
});
