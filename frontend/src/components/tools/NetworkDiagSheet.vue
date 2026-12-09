<script setup lang="ts">
import { reactive, ref } from "vue";
import { api } from "../../api/client";
import { toastError } from "../../composables/toast";
import LiveDiagTerminal from "../targets/LiveDiagTerminal.vue";
import NmButton from "../ui/NmButton.vue";
import NmSheet from "../ui/NmSheet.vue";

interface PortResult { port: number; status: "open" | "closed" | string; latency: number | null; error_msg: string }

const open = defineModel<boolean>("open", { default: false });
const host = ref("");
const ports = reactive({ list: "22, 80, 443, 3389", timeout: 1.5 });
const busy = ref(false);
const results = ref<PortResult[] | null>(null);

async function testPorts(): Promise<void> {
  busy.value = true;
  results.value = null;
  try {
    results.value = (await api.post<{ results: PortResult[] }>("/tools/port-test", { host: host.value.trim(), ports: ports.list, timeout: ports.timeout })).results;
  } catch (e) {
    toastError(e, "端口测试失败");
  } finally {
    busy.value = false;
  }
}
</script>

<template>
  <NmSheet v-model:open="open" title="Ping / 路由追踪 / 端口测试" :width="640" description="对任意主机做持续 Ping 与路由追踪（实时逐行输出，可随时停止），或批量测试 TCP 端口是否可达。">
    <label class="field">目标主机<input v-model="host" class="nm-input num" placeholder="IP 或域名，如 10.10.0.1" /></label>
    <section class="sheet-section spaced">
      <h3>持续 Ping 与路由追踪</h3>
      <LiveDiagTerminal :host="host.trim()" />
    </section>
    <section class="sheet-section">
      <h3>TCP 端口测试</h3>
      <form class="row-ports" @submit.prevent="testPorts">
        <label class="field">端口（逗号分隔或范围，如 8000-8010）<input v-model="ports.list" class="num" /></label>
        <label class="field">超时（秒）<input v-model.number="ports.timeout" class="num" type="number" min="0.1" max="10" step="0.1" /></label>
        <NmButton type="submit" :loading="busy" :disabled="!host.trim() || !ports.list.trim()">测试</NmButton>
      </form>
      <table v-if="results" class="data-table">
        <thead><tr><th>端口</th><th>结果</th><th>耗时</th><th>说明</th></tr></thead>
        <tbody>
          <tr v-for="r in results" :key="r.port">
            <td class="num">{{ r.port }}</td>
            <td :class="r.status === 'open' ? 'ok-text' : 'bad-text'">{{ r.status === "open" ? "可连接" : "不可达" }}</td>
            <td class="num">{{ r.latency == null ? "—" : `${r.latency} ms` }}</td>
            <td class="muted-text">{{ r.error_msg }}</td>
          </tr>
        </tbody>
      </table>
    </section>
  </NmSheet>
</template>

<style scoped>
.spaced { margin-top: 18px; }
.row-ports { display: grid; grid-template-columns: 1fr 110px auto; gap: 10px; align-items: end; }
.ok-text { color: var(--ok); }
.bad-text { color: var(--danger); }
</style>
