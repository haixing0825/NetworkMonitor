<script setup lang="ts">
import { computed, onMounted, reactive, ref, type WritableComputedRef } from "vue";
import { api, ApiError } from "../api/client";
import { showToast, toastError } from "../composables/toast";
import { useMonitorStore } from "../stores/monitor";
import MaintenanceWindowList from "../components/maintenance/MaintenanceWindowList.vue";
import NmButton from "../components/ui/NmButton.vue";
import NmDialog from "../components/ui/NmDialog.vue";
import NmSettingsGroup from "../components/ui/NmSettingsGroup.vue";
import NmSettingsRow from "../components/ui/NmSettingsRow.vue";
import NmSwitch from "../components/ui/NmSwitch.vue";

type Settings = Record<string, unknown>;
type Tab = "notify" | "policy" | "maintenance" | "probe" | "lan" | "about";
type Channel = "wechat" | "dingtalk" | "feishu" | "custom";

const props = defineProps<{ initialSettings?: Settings }>();
const store = useMonitorStore();

const TABS: { id: Tab; label: string }[] = [
  { id: "notify", label: "通知与机器人" },
  { id: "policy", label: "告警策略" },
  { id: "maintenance", label: "维护窗口" },
  { id: "probe", label: "检测参数" },
  { id: "lan", label: "局域网大屏与启动" },
  { id: "about", label: "关于网哨" },
];
const tab = ref<Tab>("notify");
const draft = reactive<Settings>({});
const saved = ref<string>("{}");
const loaded = ref(false);
const saving = ref(false);
const error = ref("");
const testing = ref<Channel | null>(null);

const dirty = computed(() => JSON.stringify(draft) !== saved.value);
const version = computed(() => String((store.snapshot as { version?: string } | null)?.version ?? ""));

function adopt(settings: Settings): void {
  for (const key of Object.keys(draft)) delete draft[key];
  Object.assign(draft, settings);
  saved.value = JSON.stringify(draft);
  loaded.value = true;
}

if (props.initialSettings) adopt({ ...props.initialSettings });
onMounted(async () => {
  if (props.initialSettings) return;
  try {
    adopt(await api.get<Settings>("/settings"));
  } catch (e) {
    toastError(e, "读取设置失败");
  }
});

// Cached two-way bindings so the template can v-model loosely typed settings.
const bindings = new Map<string, WritableComputedRef<boolean> | WritableComputedRef<string>>();
function bool(key: string): WritableComputedRef<boolean> {
  if (!bindings.has(`b:${key}`)) bindings.set(`b:${key}`, computed({ get: () => draft[key] === true, set: (v: boolean) => { draft[key] = v; } }));
  return bindings.get(`b:${key}`) as WritableComputedRef<boolean>;
}
function text(key: string): WritableComputedRef<string> {
  if (!bindings.has(`s:${key}`)) bindings.set(`s:${key}`, computed({ get: () => String(draft[key] ?? ""), set: (v: string) => { draft[key] = v; } }));
  return bindings.get(`s:${key}`) as WritableComputedRef<string>;
}

const LOOPBACK = new Set(["127.0.0.1", "localhost", "::1", ""]);
/** C1 (spec §5.4): the LAN wall may not listen off-loopback without an access password. */
function lanExposureError(): string {
  const host = String(draft.web_dashboard_host ?? "").trim();
  if (draft.web_dashboard_enabled === true && !String(draft.web_dashboard_password ?? "").trim() && !LOOPBACK.has(host)) {
    return `局域网只读大屏监听 ${host} 时必须设置访问密码，否则同网段任何人都能查看设备清单。请填写访问密码，或把监听地址改回 127.0.0.1。`;
  }
  return "";
}

async function save(): Promise<void> {
  error.value = lanExposureError();
  if (error.value) {
    tab.value = "lan";
    return;
  }
  if (!dirty.value) {
    showToast("没有需要保存的更改");
    return;
  }
  saving.value = true;
  try {
    const result = await api.put<{ settings: Settings; warnings: string[] }>("/settings", { ...draft });
    adopt(result.settings);
    showToast(result.warnings.length ? `设置已保存；${result.warnings.join("；")}` : "设置已保存");
    store.scheduleRefresh();
  } catch (e) {
    error.value = e instanceof ApiError ? e.message : "保存设置失败";
  } finally {
    saving.value = false;
  }
}

function discard(): void {
  adopt(JSON.parse(saved.value) as Settings);
  error.value = "";
}

async function testChannel(channel: Channel): Promise<void> {
  testing.value = channel;
  try {
    const result = await api.post<{ ok: boolean; message: string }>("/settings/test-channel", { channel, settings: { ...draft } });
    showToast(result.message || (result.ok ? "测试消息已发送" : "测试发送失败"), result.ok ? "info" : "error");
  } catch (e) {
    toastError(e, "测试发送失败");
  } finally {
    testing.value = null;
  }
}

// Same as the tray's 退出; the only way out when the desktop has no system tray.
const quitOpen = ref(false);
async function quitDaemon(): Promise<void> {
  quitOpen.value = false;
  await systemAction("/system/quit", "网哨正在退出");
}

async function systemAction(path: string, fallback: string): Promise<void> {
  try {
    const result = await api.post<{ message?: string }>(path);
    showToast(result.message || fallback);
  } catch (e) {
    toastError(e, "操作失败");
  }
}

const channels: { id: Channel; title: string; desc: string; fields: { key: string; label: string; secret?: boolean; multiline?: boolean; placeholder?: string }[] }[] = [
  { id: "wechat", title: "企业微信群机器人", desc: "故障、恢复与每日巡检报告推送到企业微信群。", fields: [{ key: "wechat_webhook", label: "Webhook 地址", secret: true, placeholder: "https://qyapi.weixin.qq.com/cgi-bin/webhook/send?key=…" }] },
  { id: "dingtalk", title: "钉钉群机器人", desc: "支持 HMAC-SHA256 加签。", fields: [{ key: "dingtalk_webhook", label: "Webhook 地址", secret: true }, { key: "dingtalk_secret", label: "加签密钥（可选）", secret: true }] },
  { id: "feishu", title: "飞书群机器人", desc: "支持签名校验。", fields: [{ key: "feishu_webhook", label: "Webhook 地址", secret: true }, { key: "feishu_secret", label: "签名密钥（可选）", secret: true }] },
  { id: "custom", title: "自定义 JSON Webhook", desc: "对接内网自建运维平台；模板变量 {title} {content} {level} {target} {timestamp}。", fields: [
    { key: "custom_webhook_url", label: "URL", secret: true },
    { key: "custom_webhook_headers", label: "请求头（每行 Key: Value）", multiline: true },
    { key: "custom_webhook_template", label: "JSON 模板（留空使用默认）", multiline: true },
  ] },
];

const numberRows: Record<"policy" | "probe", { key: string; title: string; desc: string; unit: string; step?: number }[]> = {
  policy: [
    { key: "failure_threshold", title: "连续失败告警阈值", desc: "连续探测失败达到次数后才首次告警，过滤网络抖动。", unit: "次" },
    { key: "cooldown_minutes", title: "重复告警冷却", desc: "同一故障在冷却期内不重复推送。", unit: "分钟" },
    { key: "maintenance_grace_seconds", title: "维护结束宽限", desc: "维护结束后先等待这段时间再判断设备是否恢复（0–3600）。", unit: "秒" },
    { key: "correlation_alert_threshold", title: "批量故障合并阈值", desc: "同一时刻故障数达到该值时合并为一条告警；0 表示不合并。", unit: "台" },
    { key: "slow_warning_threshold_ms", title: "响应变慢预警", desc: "延迟超过该值记为变慢；0 表示关闭。", unit: "ms" },
    { key: "slow_warning_consecutive", title: "变慢连续次数", desc: "连续变慢达到次数后才预警。", unit: "次" },
  ],
  probe: [
    { key: "ping_count", title: "Ping 包数量", desc: "多包时统计丢包率（1–10）。", unit: "包" },
    { key: "ping_timeout_ms", title: "Ping 单包超时", desc: "100–10000 毫秒。", unit: "ms" },
    { key: "snmp_cpu_threshold", title: "SNMP CPU 预警", desc: "设备 CPU 利用率达到该值时预警。", unit: "%" },
    { key: "snmp_mem_threshold", title: "SNMP 内存预警", desc: "内存利用率达到该值时预警。", unit: "%" },
    { key: "snmp_disk_threshold", title: "服务器磁盘预警", desc: "任一分区使用率达到该值时预警。", unit: "%" },
    { key: "snmp_temp_threshold", title: "设备温度预警", desc: "机箱温度达到该值时预警。", unit: "°C" },
    { key: "snmp_port_error_threshold", title: "端口错包预警", desc: "单个检测周期内错包增量达到该值时预警。", unit: "个" },
    { key: "snmp_ddm_low_rx_dbm", title: "光模块收光下限", desc: "收光功率低于该值时预警。", unit: "dBm", step: 0.1 },
    { key: "tls_expiry_warn_days", title: "HTTPS 证书到期提醒", desc: "提前天数，汇总到概览与每日报告。", unit: "天" },
    { key: "warranty_warn_days", title: "资产维保到期提醒", desc: "提前天数。", unit: "天" },
    { key: "history_retention_days", title: "历史数据保留", desc: "1–365 天，过期记录自动清理。", unit: "天" },
    { key: "disk_warn_mb", title: "磁盘预警剩余空间", desc: "剩余空间低于该值时产生平台事件，0 为关闭。", unit: "MB" },
    { key: "disk_warn_percent", title: "磁盘预警剩余占比", desc: "剩余空间低于总容量的这一比例时也会预警，0 为关闭。", unit: "%" },
    { key: "disk_protect_mb", title: "磁盘保护剩余空间", desc: "低于该值时暂停配置备份和报表导出，检测照常；0 为关闭。", unit: "MB" },
  ],
};
</script>

<template>
  <main class="page-body">
    <div class="page-header">
      <div>
        <h1 class="page-title">系统设置</h1>
        <p class="page-subtitle">修改后点击“保存设置”统一生效。</p>
      </div>
      <div class="page-actions">
        <span v-if="dirty" class="muted-text">有未保存的更改</span>
        <NmButton v-if="dirty" @click="discard">放弃更改</NmButton>
        <NmButton variant="primary" data-testid="save-settings" :loading="saving" :disabled="!loaded" @click="save">保存设置</NmButton>
      </div>
    </div>
    <p v-if="error" class="form-error settings-error" data-testid="settings-error" role="alert">{{ error }}</p>

    <div class="settings-layout">
      <nav class="nav-list" aria-label="设置分区">
        <button v-for="t in TABS" :key="t.id" class="nav-item" :class="{ active: tab === t.id }" :data-stab="t.id" @click="tab = t.id">{{ t.label }}</button>
      </nav>

      <div v-if="loaded">
        <!-- 通知与机器人 -->
        <template v-if="tab === 'notify'">
          <NmSettingsGroup v-for="c in channels" :key="c.id" :title="c.title">
            <NmSettingsRow :title="`启用${c.title}`" :description="c.desc">
              <NmButton size="sm" :loading="testing === c.id" @click="testChannel(c.id)">测试发送</NmButton>
              <NmSwitch v-model="bool(`${c.id}_enabled`).value" :label="`启用${c.title}`" />
            </NmSettingsRow>
            <div v-if="draft[`${c.id}_enabled`]" class="channel-fields">
              <label v-for="f in c.fields" :key="f.key" class="field">
                {{ f.label }}
                <textarea v-if="f.multiline" v-model="text(f.key).value" rows="3" />
                <input v-else v-model="text(f.key).value" :type="f.secret ? 'password' : 'text'" :placeholder="f.placeholder" autocomplete="off" />
              </label>
            </div>
          </NmSettingsGroup>
          <NmSettingsGroup title="定时报告">
            <NmSettingsRow title="每日巡检报告" description="每天定时把运行汇总推送到已启用的机器人渠道。">
              <input v-model="text('daily_report_time').value" class="nm-input num time-input" type="time" aria-label="报告时间" />
              <NmSwitch v-model="bool('daily_report_enabled').value" label="每日巡检报告" />
            </NmSettingsRow>
            <NmSettingsRow title="故障恢复通知" description="故障恢复正常后自动发送恢复消息。">
              <NmSwitch v-model="bool('send_recovery_notification').value" label="故障恢复通知" />
            </NmSettingsRow>
          </NmSettingsGroup>
        </template>

        <!-- 告警策略 -->
        <template v-else-if="tab === 'policy'">
          <NmSettingsGroup title="告警触发与抑制" footer="上游设备离线时，下游设备的告警会被自动抑制并标注为“受上游影响”。">
            <NmSettingsRow v-for="r in numberRows.policy" :key="r.key" :title="r.title" :description="r.desc">
              <input v-model.number="draft[r.key]" class="nm-input num num-input" type="number" :aria-label="r.title" /><span class="unit">{{ r.unit }}</span>
            </NmSettingsRow>
          </NmSettingsGroup>
          <NmSettingsGroup title="本机声光告警">
            <NmSettingsRow title="桌面告警弹窗" description="出现新故障时在本机弹出提醒。"><NmSwitch v-model="bool('desktop_alert_enabled').value" label="桌面告警弹窗" /></NmSettingsRow>
            <NmSettingsRow title="告警提示音" description="Windows 系统提示音 / Linux paplay、aplay。"><NmSwitch v-model="bool('desktop_alert_sound_enabled').value" label="告警提示音" /></NmSettingsRow>
            <NmSettingsRow title="标题栏与托盘闪烁" description="有未处理故障时闪烁窗口标题与托盘图标。"><NmSwitch v-model="bool('desktop_alert_flash_enabled').value" label="标题栏与托盘闪烁" /></NmSettingsRow>
          </NmSettingsGroup>
        </template>

        <!-- 检测参数 -->
        <MaintenanceWindowList v-else-if="tab === 'maintenance'" />
        <template v-else-if="tab === 'probe'">
          <NmSettingsGroup title="检测参数与预警阈值">
            <NmSettingsRow v-for="r in numberRows.probe" :key="r.key" :title="r.title" :description="r.desc">
              <input v-model.number="draft[r.key]" class="nm-input num num-input" type="number" :step="r.step ?? 1" :aria-label="r.title" /><span class="unit">{{ r.unit }}</span>
            </NmSettingsRow>
            <NmSettingsRow title="风扇 / 电源硬件告警" description="SNMP 读到风扇或电源异常时告警。"><NmSwitch v-model="bool('snmp_hardware_alert_enabled').value" label="风扇 / 电源硬件告警" /></NmSettingsRow>
          </NmSettingsGroup>
          <NmSettingsGroup title="定时任务与日志">
            <NmSettingsRow title="交换机配置定时备份" description="每天定时通过只读 SSH 拉取已绑定设备的配置。">
              <input v-model="text('config_backup_time').value" class="nm-input num time-input" type="time" aria-label="配置备份时间" />
              <NmSwitch v-model="bool('config_backup_enabled').value" label="交换机配置定时备份" />
            </NmSettingsRow>
            <NmSettingsRow title="日志级别" description="排查问题时可临时调为“调试”。">
              <select v-model="draft.log_level" class="apple-select" aria-label="日志级别">
                <option value="DEBUG">调试</option><option value="INFO">信息</option><option value="WARNING">警告</option><option value="ERROR">错误</option>
              </select>
            </NmSettingsRow>
          </NmSettingsGroup>
        </template>

        <!-- 局域网大屏与启动 -->
        <template v-else-if="tab === 'lan'">
          <NmSettingsGroup title="系统启动">
            <NmSettingsRow title="开机自动静默启动到托盘" description="Windows 注册表启动项 / 银河麒麟 V10 UKUI 自启动目录。">
              <NmSwitch v-model="bool('autostart_enabled').value" label="开机自动静默启动到托盘" />
            </NmSettingsRow>
            <NmSettingsRow title="启动默认视图" description="打开主窗口时默认显示的页面。">
              <select v-model="draft.startup_view" class="apple-select" aria-label="启动默认视图">
                <option value="workbench">个人运维工作台</option><option value="wall">监控大屏</option>
              </select>
            </NmSettingsRow>
            <NmSettingsRow title="桌面快捷方式" description="在当前系统桌面生成“网哨”启动图标（仅安装版）。">
              <NmButton size="sm" @click="systemAction('/system/create-shortcut', '桌面快捷方式已创建')">创建快捷方式</NmButton>
            </NmSettingsRow>
          </NmSettingsGroup>
          <NmSettingsGroup title="局域网只读监控大屏" footer="只读大屏不提供任何修改接口，也不显示联系人信息；监听非 127.0.0.1 地址时必须设置访问密码。">
            <NmSettingsRow title="启用局域网只读大屏" description="同网段电脑用浏览器访问 http://本机IP:端口/ 查看大屏。">
              <NmButton size="sm" @click="systemAction('/system/open-lan-dashboard', '已在浏览器中打开局域网大屏')">打开大屏</NmButton>
              <NmSwitch v-model="bool('web_dashboard_enabled').value" label="启用局域网只读大屏" />
            </NmSettingsRow>
            <div class="channel-fields row3">
              <label class="field">监听地址<input v-model="text('web_dashboard_host').value" class="num" placeholder="127.0.0.1 或 0.0.0.0" /></label>
              <label class="field">端口<input v-model.number="draft.web_dashboard_port" class="num" type="number" min="1" max="65535" /></label>
              <label class="field">访问密码<input v-model="text('web_dashboard_password').value" type="password" autocomplete="new-password" /></label>
            </div>
          </NmSettingsGroup>
        </template>

        <!-- 关于网哨 -->
        <template v-else>
          <NmSettingsGroup>
            <NmSettingsRow title="网哨 · 桌面网络监控系统" :description="`版本 ${version || '—'} · Apache-2.0 开源许可 · 纯内网离线运行`">
              <span class="proto-chip">Windows · 银河麒麟 V10</span>
            </NmSettingsRow>
            <NmSettingsRow title="界面" description="本机 Web 工作台：后台进程负责检测与告警，关闭窗口不影响监控。" />
            <NmSettingsRow title="数据位置" description="配置、历史数据库与配置备份均保存在程序目录下的 config / data 文件夹，可在“数据与报告”页导出配置包。" />
          </NmSettingsGroup>
          <NmSettingsGroup>
            <NmSettingsRow title="退出网哨" description="停止后台监控与告警并关闭窗口，与托盘菜单的“退出”相同；系统没有托盘时可在这里退出。">
              <NmButton size="sm" variant="danger" @click="quitOpen = true">退出网哨</NmButton>
            </NmSettingsRow>
          </NmSettingsGroup>
          <NmDialog v-model:open="quitOpen" title="退出网哨？" description="退出后后台监控和告警都会停止，直到再次启动网哨。" confirm-text="确认退出" danger @confirm="quitDaemon" />
        </template>
      </div>
    </div>
  </main>
</template>

<style scoped>
.settings-error { max-width: 880px; margin-bottom: 12px; padding: 10px 12px; border-radius: var(--r-control); background: var(--danger-soft, rgba(215, 0, 21, 0.07)); }
.channel-fields { display: grid; gap: 10px; padding: 4px 16px 14px; border-bottom: 1px solid var(--line); }
.channel-fields:last-child { border-bottom: none; }
.num-input { width: 96px; text-align: right; }
.time-input { width: 124px; }
.unit { font-size: 12.5px; color: var(--ink-secondary); min-width: 28px; }
</style>
