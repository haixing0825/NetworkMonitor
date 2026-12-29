<script setup lang="ts">
import { computed, reactive, ref, watch } from "vue";
import { api, encodeKey } from "../../api/client";
import { showToast, toastError } from "../../composables/toast";
import { useMonitorStore } from "../../stores/monitor";
import type { TargetRow } from "../../types/monitor";
import { kindHint, kindLabel } from "../../utils/kinds";
import { formatLatency, targetDisplayName } from "../../utils/status";
import NmButton from "../ui/NmButton.vue";
import NmSegmented from "../ui/NmSegmented.vue";
import NmSheet from "../ui/NmSheet.vue";
import NmStatusBadge from "../ui/NmStatusBadge.vue";
import NmSwitch from "../ui/NmSwitch.vue";

const DEFAULTS = {
  name: "", address: "", check_type: "ping", device_role: "other", group: "默认", interval: 60,
  alert_enabled: true, enabled: true, snmp_port: 161, snmp_version: "v2c", snmp_community: "public",
  snmp_v3_user: "", snmp_v3_auth_proto: "SHA", snmp_v3_auth_key: "", snmp_v3_priv_proto: "AES", snmp_v3_priv_key: "",
  snmp_critical_ports: "", http_expected_text: "", http_timeout_seconds: 5, http_verify_tls: true, notes: "", baseline: false,
  parent: "", asset_tag: "", location: "", owner: "", warranty_until: "", ssh_credential_id: "", ssh_vendor: "auto",
};
type Draft = typeof DEFAULTS;

/** target === null → create. A copy of an existing row can be passed as `template` (duplicate flow). */
const props = defineProps<{ target: TargetRow | null }>();
const open = defineModel<boolean>("open", { default: false });
const emit = defineEmits<{ saved: [target: TargetRow] }>();

const store = useMonitorStore();
const draft = reactive<Draft>({ ...DEFAULTS });
const saving = ref(false);
const testing = ref(false);
interface TestResult { status: string; latency: number | null; error_msg?: string; detail?: string; error_kind?: string; error_kind_label?: string; error_kind_hint?: string }
const testResult = ref<TestResult | null>(null);
const unknownLabel = computed(() => testResult.value?.error_kind_label || kindLabel(testResult.value?.error_kind) || "未知");
const unknownHint = computed(() => testResult.value?.error_kind_hint || kindHint(testResult.value?.error_kind));
const suggestedName = ref("");
const error = ref("");
const credentials = ref<{ id: string; name: string; username: string }[]>([]);

const editing = computed(() => props.target !== null);
const groups = computed(() => [...new Set(store.targets.map((t) => String(t.group || "")).filter(Boolean))]);
const parentOptions = computed(() => store.targets.map((t) => t.name).filter((n) => n !== props.target?.name));

const ADDRESS_HINT: Record<string, string> = {
  ping: "IP 或主机名，例如 10.0.0.1",
  tcp: "主机:端口，例如 10.0.0.5:3389",
  http: "完整网址，例如 https://oa.example.local/login",
  snmp: "设备管理 IP，例如 10.0.0.1",
};

function reset(): void {
  Object.assign(draft, DEFAULTS);
  if (props.target) {
    for (const key of Object.keys(DEFAULTS) as (keyof Draft)[]) {
      const value = props.target[key];
      if (value !== undefined && value !== null) (draft as Record<string, unknown>)[key] = value;
    }
  }
  testResult.value = null;
  suggestedName.value = "";
  error.value = "";
}

watch(open, (isOpen) => {
  if (!isOpen) return;
  reset();
  api.get<{ id: string; name: string; username: string }[]>("/tools/ssh-credentials")
    .then((list) => { credentials.value = list; })
    .catch(() => { credentials.value = []; });
}, { immediate: true });

function payload(): Record<string, unknown> {
  return { ...draft, interval: Number(draft.interval) || 60, snmp_port: Number(draft.snmp_port) || 161, http_timeout_seconds: Number(draft.http_timeout_seconds) || 5 };
}

async function testConnection(): Promise<void> {
  testing.value = true;
  testResult.value = null;
  error.value = "";
  try {
    const res = await api.post<{ result: TestResult; suggested_name: string }>(
      "/targets/test-connection", { ...payload(), source_key: props.target?.key ?? "" },
    );
    testResult.value = res.result;
    suggestedName.value = res.suggested_name || "";
  } catch (e) {
    error.value = e instanceof Error ? e.message : String(e);
  } finally {
    testing.value = false;
  }
}

async function save(): Promise<void> {
  saving.value = true;
  error.value = "";
  try {
    const res = editing.value
      ? await api.put<{ target: TargetRow }>(`/targets/${encodeKey(props.target!.key)}`, payload())
      : await api.post<{ target: TargetRow }>("/targets", payload());
    await store.fetchSnapshotOnce();
    showToast(editing.value ? `已保存「${draft.name}」` : `已添加「${draft.name}」`);
    emit("saved", res.target);
    open.value = false;
  } catch (e) {
    error.value = e instanceof Error ? e.message : String(e);
    toastError(e, "保存失败");
  } finally {
    saving.value = false;
  }
}
</script>

<template>
  <NmSheet v-model:open="open" :title="editing ? `编辑目标 · ${targetDisplayName(target)}` : '添加监控目标'" :width="600"
           description="保存前可先测试连接；密码类字段显示为 •••••••• 时表示保持原值不变。">
    <form id="target-edit-form" class="form" @submit.prevent="save">
      <fieldset>
        <legend>基本信息</legend>
        <label class="field"><span>检测方式</span>
          <NmSegmented v-model="draft.check_type" label="检测方式"
                       :options="[{ value: 'ping', label: 'Ping' }, { value: 'tcp', label: 'TCP 端口' }, { value: 'http', label: '网页' }, { value: 'snmp', label: 'SNMP' }]" />
        </label>
        <label class="field"><span>名称</span><input v-model.trim="draft.name" required maxlength="80" placeholder="例如：核心交换机-S12700" /></label>
        <label class="field"><span>地址</span><input v-model.trim="draft.address" required class="num" :placeholder="ADDRESS_HINT[draft.check_type]" /></label>
        <div class="row2">
          <label class="field"><span>分组</span><input v-model.trim="draft.group" list="nm-groups" /></label>
          <label class="field"><span>设备角色</span>
            <select v-model="draft.device_role" class="apple-select"><option value="switch">交换机 / 网络设备</option><option value="server">服务器</option><option value="other">其他</option></select>
          </label>
        </div>
        <datalist id="nm-groups"><option v-for="g in groups" :key="g" :value="g" /></datalist>
        <div class="row2">
          <label class="field"><span>上游设备（根因抑制）</span>
            <select v-model="draft.parent" class="apple-select"><option value="">无</option><option v-for="n in parentOptions" :key="n" :value="n">{{ n }}</option></select>
          </label>
          <label class="field"><span>检测间隔（秒）</span><input v-model.number="draft.interval" type="number" min="1" max="86400" class="num" /></label>
        </div>
        <div class="switches">
          <label class="sw"><NmSwitch v-model="draft.enabled" label="启用监控" /><span>启用监控</span></label>
          <label class="sw"><NmSwitch v-model="draft.alert_enabled" label="发送告警" /><span>发送告警</span></label>
        </div>
        <label class="sw baseline"><input v-model="draft.baseline" type="checkbox" /><span>作为内网基准点</span></label>
        <p class="baseline-help">至少配置 2 个基准点；全部无响应时暂缓其他设备告警</p>
      </fieldset>

      <fieldset v-if="draft.check_type === 'http'">
        <legend>网页检测</legend>
        <label class="field"><span>页面须包含的文字（可选）</span><input v-model="draft.http_expected_text" maxlength="200" /></label>
        <div class="row2">
          <label class="field"><span>超时（秒）</span><input v-model.number="draft.http_timeout_seconds" type="number" min="1" max="60" class="num" /></label>
          <label class="sw sw-inline"><NmSwitch v-model="draft.http_verify_tls" label="校验 HTTPS 证书" /><span>校验 HTTPS 证书</span></label>
        </div>
      </fieldset>

      <fieldset v-if="draft.check_type === 'snmp'">
        <legend>SNMP</legend>
        <div class="row2">
          <label class="field"><span>版本</span>
            <select v-model="draft.snmp_version" class="apple-select"><option value="v1">v1</option><option value="v2c">v2c</option><option value="v3">v3</option></select>
          </label>
          <label class="field"><span>端口</span><input v-model.number="draft.snmp_port" type="number" min="1" max="65535" class="num" /></label>
        </div>
        <label v-if="draft.snmp_version !== 'v3'" class="field"><span>团体名</span><input v-model="draft.snmp_community" type="password" autocomplete="off" /></label>
        <template v-else>
          <label class="field"><span>用户名</span><input v-model="draft.snmp_v3_user" autocomplete="off" /></label>
          <div class="row2">
            <label class="field"><span>认证协议</span>
              <select v-model="draft.snmp_v3_auth_proto" class="apple-select"><option v-for="p in ['NONE', 'MD5', 'SHA', 'SHA256']" :key="p">{{ p }}</option></select>
            </label>
            <label class="field"><span>认证密码</span><input v-model="draft.snmp_v3_auth_key" type="password" autocomplete="off" /></label>
          </div>
          <div class="row2">
            <label class="field"><span>加密协议</span>
              <select v-model="draft.snmp_v3_priv_proto" class="apple-select"><option v-for="p in ['NONE', 'DES', 'AES', 'AES128']" :key="p">{{ p }}</option></select>
            </label>
            <label class="field"><span>加密密码</span><input v-model="draft.snmp_v3_priv_key" type="password" autocomplete="off" /></label>
          </div>
        </template>
        <label class="field"><span>关键端口（逗号分隔，断开即告警）</span><input v-model="draft.snmp_critical_ports" class="num" placeholder="GigabitEthernet1/0/1, GigabitEthernet1/0/24" /></label>
        <p class="form-hint">提示：参与自动巡检前须在目标列表或“自动巡检”页确认只读授权；修改地址、端口、SNMP 凭据或设备角色后，原有只读确认会自动失效。</p>
        <div class="row2">
          <label class="field"><span>配置备份 SSH 凭据</span>
            <select v-model="draft.ssh_credential_id" class="apple-select"><option value="">不备份</option><option v-for="c in credentials" :key="c.id" :value="c.id">{{ c.name }}（{{ c.username }}）</option></select>
          </label>
          <label class="field"><span>设备厂商</span>
            <select v-model="draft.ssh_vendor" class="apple-select">
              <option value="auto">自动识别</option><option value="huawei">华为</option><option value="h3c">华三</option><option value="ruijie">锐捷</option>
              <option value="zte">中兴</option><option value="maipu">迈普</option><option value="hillstone">山石</option><option value="cisco">思科</option>
            </select>
          </label>
        </div>
      </fieldset>

      <fieldset>
        <legend>资产信息</legend>
        <p v-if="target?.asset_checks?.length" class="muted-text shared">与同一台设备的{{ target.asset_checks.map((c) => `「${c.name}」`).join("、") }}共用（备注除外）。</p>
        <div class="row2">
          <label class="field"><span>资产编号</span><input v-model.trim="draft.asset_tag" maxlength="80" /></label>
          <label class="field"><span>位置 / 机柜</span><input v-model.trim="draft.location" maxlength="120" /></label>
        </div>
        <div class="row2">
          <label class="field"><span>负责人</span><input v-model.trim="draft.owner" maxlength="80" /></label>
          <label class="field"><span>维保到期</span><input v-model="draft.warranty_until" type="date" class="num" /></label>
        </div>
        <label class="field"><span>备注</span><textarea v-model="draft.notes" rows="2" maxlength="2000" /></label>
      </fieldset>
    </form>

    <div v-if="testResult" class="sheet-card test-result" role="status">
      <NmStatusBadge v-if="testResult.status === 'unknown'" status="unknown" :label="unknownLabel" :title="unknownHint || undefined" />
      <NmStatusBadge v-else :status="testResult.status === 'up' ? 'up' : 'down'" :label="testResult.status === 'up' ? '连接成功' : '连接失败'" />
      <span class="num">{{ formatLatency(testResult.latency) }}</span>
      <span class="cell-ellipsis" :title="testResult.status === 'unknown' ? unknownHint || testResult.error_msg : testResult.error_msg || testResult.detail">{{ testResult.error_msg || testResult.detail }}</span>
      <span v-if="testResult.status === 'unknown' && unknownHint" class="unknown-hint">{{ unknownHint }}</span>
      <NmButton v-if="suggestedName && suggestedName !== draft.name" size="sm" variant="quiet" @click="draft.name = suggestedName">使用设备名「{{ suggestedName }}」</NmButton>
    </div>
    <p v-if="error" class="form-error" role="alert">{{ error }}</p>

    <template #footer>
      <NmButton :loading="testing" :disabled="!draft.address" @click="testConnection">测试连接</NmButton>
      <NmButton @click="open = false">取消</NmButton>
      <NmButton variant="primary" type="submit" form="target-edit-form" :loading="saving">{{ editing ? "保存" : "添加" }}</NmButton>
    </template>
  </NmSheet>
</template>

<style scoped>
.shared { margin: 0; font-size: 12.5px; }
/* Field, fieldset and row2 styles live in styles/forms.css. */
.switches { display: flex; gap: 20px; }
.sw { display: inline-flex; align-items: center; gap: 8px; font-size: 13px; color: var(--ink); }
.baseline { margin-top: 8px; }
.baseline-help { font-size: 12px; color: var(--ink-secondary); margin: 2px 0 0; }
.unknown-hint { font-size: 12px; color: var(--ink-secondary); }
.sw-inline { height: 32px; }
.test-result { display: flex; align-items: center; gap: 12px; font-size: 13px; }
</style>
