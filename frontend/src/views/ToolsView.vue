<script setup lang="ts">
import { ref, type Component } from "vue";
import { Activity, Cpu, GitCompareArrows, MapPin, Radar, ServerCog } from "lucide-vue-next";
import EndpointLocatorSheet from "../components/tools/EndpointLocatorSheet.vue";
import OidProfileSheet from "../components/tools/OidProfileSheet.vue";
import ConfigBackupDiffSheet from "../components/tools/ConfigBackupDiffSheet.vue";
import BaselineCompareSheet from "../components/tools/BaselineCompareSheet.vue";
import SnmpDiscoverySheet from "../components/tools/SnmpDiscoverySheet.vue";
import NetworkDiagSheet from "../components/tools/NetworkDiagSheet.vue";

type ToolId = "locator" | "oid" | "backup" | "baseline" | "snmp" | "diag";
const TOOLS: { id: ToolId; title: string; desc: string; icon: Component }[] = [
  { id: "locator", title: "IP / MAC 终端定位", desc: "通过交换机 ARP 与 MAC 表找到终端接在哪台交换机的哪个端口。", icon: MapPin },
  { id: "oid", title: "自定义 SNMP OID 模板", desc: "为非标准设备编写 CPU / 内存 / 温度 / 风扇 / 光模块 OID，并在线真机探测。", icon: Cpu },
  { id: "backup", title: "交换机配置备份与 Diff", desc: "只读 SSH 凭据模板、设备绑定、手动备份、彩色差异对比与主机密钥重置。", icon: ServerCog },
  { id: "baseline", title: "割接基线对比", desc: "割接前拍下全网状态快照，割接后一键对比新增故障与端口回退。", icon: GitCompareArrows },
  { id: "snmp", title: "网段 SNMP 自动发现", desc: "扫描指定网段中开启 SNMP 的设备，勾选后批量加入监控。", icon: Radar },
  { id: "diag", title: "Ping / 路由追踪 / 端口测试", desc: "实时逐行输出的持续 Ping 与路由追踪，以及批量 TCP 端口连通性测试。", icon: Activity },
];
const open = ref<Record<ToolId, boolean>>({ locator: false, oid: false, backup: false, baseline: false, snmp: false, diag: false });
</script>

<template>
  <main class="page-body">
    <div class="page-header">
      <div>
        <h1 class="page-title">工具</h1>
        <p class="page-subtitle">现场排障与运维套件，点击卡片从右侧打开工作面板。</p>
      </div>
    </div>
    <div class="tool-grid">
      <button v-for="t in TOOLS" :key="t.id" class="tool-card" :data-testid="`tool-card-${t.id}`" @click="open[t.id] = true">
        <span class="tool-icon"><component :is="t.icon" :size="20" :stroke-width="1.8" /></span>
        <span class="tool-title">{{ t.title }}</span>
        <span class="tool-desc">{{ t.desc }}</span>
      </button>
    </div>
    <EndpointLocatorSheet v-model:open="open.locator" />
    <OidProfileSheet v-model:open="open.oid" />
    <ConfigBackupDiffSheet v-model:open="open.backup" />
    <BaselineCompareSheet v-model:open="open.baseline" />
    <SnmpDiscoverySheet v-model:open="open.snmp" />
    <NetworkDiagSheet v-model:open="open.diag" />
  </main>
</template>

<style scoped>
.tool-grid { display: grid; grid-template-columns: repeat(auto-fill, minmax(280px, 1fr)); gap: 14px; max-width: 1100px; }
.tool-card {
  display: flex; flex-direction: column; align-items: flex-start; gap: 8px; text-align: left; cursor: pointer;
  padding: 18px; border-radius: var(--r-card); border: 1px solid var(--line); background: var(--surface); color: var(--ink);
  font-family: inherit; transition: border-color 0.12s ease, box-shadow 0.12s ease;
}
.tool-card:hover { border-color: var(--accent); box-shadow: 0 0 0 3px var(--accent-soft); }
.tool-card:focus-visible { outline: none; border-color: var(--accent); box-shadow: 0 0 0 3px var(--accent-soft); }
.tool-icon { display: inline-flex; width: 36px; height: 36px; align-items: center; justify-content: center; border-radius: 9px; background: var(--accent-soft); color: var(--accent); }
.tool-title { font-size: 14.5px; font-weight: 600; }
.tool-desc { font-size: 12.5px; color: var(--ink-secondary); line-height: 1.5; }
</style>
