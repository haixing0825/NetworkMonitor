<script setup lang="ts">
import { computed, reactive, ref } from "vue";
import { api } from "../../api/client";
import { showToast, toastError } from "../../composables/toast";
import { useMonitorStore } from "../../stores/monitor";
import NmButton from "../ui/NmButton.vue";
import NmSheet from "../ui/NmSheet.vue";

interface Device { address: string; sys_name: string; sys_descr: string; uptime: string; device_role: string; latency: number | null; existing: boolean }

const open = defineModel<boolean>("open", { default: false });
const store = useMonitorStore();
const form = reactive({ ranges: "", community: "public", version: "v2c", port: 161, group: "" });
const busy = ref<"" | "scan" | "import">("");
const devices = ref<Device[] | null>(null);
const scanned = ref(0);
const picked = ref<string[]>([]);
const ROLES: Record<string, string> = { switch: "交换机", router: "路由器", firewall: "防火墙", server: "服务器", ap: "无线 AP", printer: "打印机", other: "其他" };
const fresh = computed(() => (devices.value ?? []).filter((d) => !d.existing));

async function scan(): Promise<void> {
  busy.value = "scan";
  devices.value = null;
  try {
    const r = await api.post<{ devices: Device[]; scanned: number }>("/tools/snmp-discover", { ranges: form.ranges, community: form.community, version: form.version, port: form.port });
    devices.value = r.devices;
    scanned.value = r.scanned;
    picked.value = r.devices.filter((d) => !d.existing).map((d) => d.address);
  } catch (e) {
    toastError(e, "扫描失败");
  } finally {
    busy.value = "";
  }
}
async function importPicked(): Promise<void> {
  busy.value = "import";
  try {
    const chosen = (devices.value ?? []).filter((d) => picked.value.includes(d.address));
    const r = await api.post<{ created: string[] }>("/tools/snmp-discover/import", { devices: chosen, group: form.group, community: form.community, version: form.version, port: form.port });
    showToast(`已添加 ${r.created.length} 台 SNMP 监控目标`);
    for (const d of devices.value ?? []) if (picked.value.includes(d.address)) d.existing = true;
    picked.value = [];
    store.scheduleRefresh();
  } catch (e) {
    toastError(e, "导入失败");
  } finally {
    busy.value = "";
  }
}
</script>

<template>
  <NmSheet v-model:open="open" title="网段 SNMP 自动发现" :width="680" description="并发探测指定网段中开启 SNMP 的设备，读取设备名称与描述并推测设备类型；勾选后批量加入监控（SNMP 检测，间隔 60 秒）。">
    <form class="form" @submit.prevent="scan">
      <label class="field">扫描范围<textarea v-model="form.ranges" class="num" rows="2" placeholder="10.10.3.1-254, 10.10.4.1-50, 10.10.0.1（每行或逗号分隔，单次最多 1024 个地址）" /></label>
      <div class="row3">
        <label class="field">团体名<input v-model="form.community" type="password" autocomplete="off" /></label>
        <label class="field">版本<select v-model="form.version" class="apple-select"><option value="v2c">v2c</option><option value="v1">v1</option></select></label>
        <label class="field">端口<input v-model.number="form.port" class="num" type="number" /></label>
      </div>
      <div class="inline-actions"><NmButton variant="primary" type="submit" :loading="busy === 'scan'" :disabled="!form.ranges.trim()">开始扫描</NmButton><span v-if="busy === 'scan'" class="form-hint">扫描中，可能需要一分钟…</span></div>
    </form>
    <template v-if="devices">
      <p class="form-hint">共探测 {{ scanned }} 个地址，发现 {{ devices.length }} 台设备，其中 {{ fresh.length }} 台尚未监控。</p>
      <table v-if="devices.length" class="data-table">
        <thead><tr><th class="check-col" /><th>设备</th><th>类型</th><th>运行时间</th></tr></thead>
        <tbody>
          <tr v-for="d in devices" :key="d.address" :class="{ dim: d.existing }">
            <td><input v-model="picked" type="checkbox" :value="d.address" :disabled="d.existing" :aria-label="`选择 ${d.sys_name}`" /></td>
            <td>{{ d.sys_name }}<span v-if="d.existing" class="muted-text">（已在监控）</span><div class="num muted-text">{{ d.address }}</div><div class="descr muted-text">{{ d.sys_descr }}</div></td>
            <td>{{ ROLES[d.device_role] ?? d.device_role }}</td>
            <td class="num">{{ d.uptime }}</td>
          </tr>
        </tbody>
      </table>
    </template>
    <template v-if="devices?.length" #footer>
      <input v-model="form.group" class="nm-input" placeholder="加入分组（默认：默认）" aria-label="加入分组" />
      <NmButton variant="primary" :disabled="!picked.length" :loading="busy === 'import'" @click="importPicked">加入监控（{{ picked.length }}）</NmButton>
    </template>
  </NmSheet>
</template>

<style scoped>
.dim td { opacity: 0.6; }
.descr { font-size: 12px; max-width: 380px; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
</style>
