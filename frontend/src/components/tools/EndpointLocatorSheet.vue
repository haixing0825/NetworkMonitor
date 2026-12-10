<script setup lang="ts">
import { ref } from "vue";
import { api } from "../../api/client";
import { toastError } from "../../composables/toast";
import NmButton from "../ui/NmButton.vue";
import NmSheet from "../ui/NmSheet.vue";

interface PortMatch { switch_name: string; switch_address: string; port_name: string; vlan: string; speed: string; port_mac_count: number; location: string; is_uplink: boolean; classification: string }
interface LocateResult { ok: boolean; error?: string; query_type?: string; ip?: string; mac?: string; arp_sources?: string[]; access_matches?: PortMatch[]; uplink_matches?: PortMatch[]; scanned_switches?: number; note?: string }

const open = defineModel<boolean>("open", { default: false });
const query = ref("");
const busy = ref(false);
const result = ref<LocateResult | null>(null);

async function locate(): Promise<void> {
  if (!query.value.trim()) return;
  busy.value = true;
  try {
    result.value = await api.post<LocateResult>("/tools/locator", { query: query.value.trim() });
  } catch (e) {
    toastError(e, "定位失败");
  } finally {
    busy.value = false;
  }
}
</script>

<template>
  <NmSheet v-model:open="open" title="IP / MAC 终端定位" :width="680" description="依次读取已启用 SNMP 的交换机与路由器的 ARP 表和 MAC 地址表，判断终端接入的端口；学习到大量 MAC 的端口会被识别为上联口。">
    <form class="inline-actions" @submit.prevent="locate">
      <input v-model="query" class="nm-input num grow" placeholder="IP（如 10.10.3.25）或 MAC（如 00:1A:2B:3C:4D:5E）" aria-label="IP 或 MAC" />
      <NmButton variant="primary" type="submit" :loading="busy" :disabled="!query.trim()">开始定位</NmButton>
    </form>
    <p v-if="busy" class="form-hint">正在逐台读取交换机，设备较多时可能需要几十秒…</p>
    <template v-if="result && !busy">
      <p v-if="!result.ok" class="form-error">{{ result.error }}</p>
      <template v-else>
        <div class="summary">
          <div><span>IP</span><b class="num">{{ result.ip || "—" }}</b></div>
          <div><span>MAC</span><b class="num">{{ result.mac || "—" }}</b></div>
          <div><span>扫描设备</span><b class="num">{{ result.scanned_switches ?? 0 }} 台</b></div>
          <div><span>ARP 来源</span><b>{{ result.arp_sources?.join("、") || "—" }}</b></div>
        </div>
        <p v-if="result.note" class="form-hint">{{ result.note }}</p>
        <section class="sheet-section">
          <h3>接入端口</h3>
          <p v-if="!result.access_matches?.length" class="form-hint">没有找到接入端口（终端可能离线，或所在交换机未纳入 SNMP 监控）。</p>
          <table v-else class="data-table">
            <thead><tr><th>交换机</th><th>端口</th><th>VLAN</th><th>速率</th><th>位置</th></tr></thead>
            <tbody>
              <tr v-for="m in result.access_matches" :key="m.switch_address + m.port_name">
                <td>{{ m.switch_name }}<div class="num muted-text">{{ m.switch_address }}</div></td>
                <td class="num">{{ m.port_name }}</td><td class="num">{{ m.vlan }}</td><td class="num">{{ m.speed }}</td><td>{{ m.location || "—" }}</td>
              </tr>
            </tbody>
          </table>
        </section>
        <section v-if="result.uplink_matches?.length" class="sheet-section">
          <h3>经过的上联口</h3>
          <table class="data-table">
            <thead><tr><th>交换机</th><th>端口</th><th>学习 MAC</th><th>判断依据</th></tr></thead>
            <tbody>
              <tr v-for="m in result.uplink_matches" :key="m.switch_address + m.port_name">
                <td>{{ m.switch_name }}</td><td class="num">{{ m.port_name }}</td><td class="num">{{ m.port_mac_count }}</td><td>{{ m.classification }}</td>
              </tr>
            </tbody>
          </table>
        </section>
      </template>
    </template>
  </NmSheet>
</template>

<style scoped>
.grow { flex: 1; }
.summary { display: grid; grid-template-columns: repeat(4, 1fr); gap: 10px; margin: 16px 0; }
.summary div { display: flex; flex-direction: column; gap: 2px; padding: 10px 12px; border: 1px solid var(--line); border-radius: var(--r-control); }
.summary span { font-size: 12px; color: var(--ink-secondary); }
.summary b { font-size: 13.5px; font-weight: 600; word-break: break-all; }
</style>
