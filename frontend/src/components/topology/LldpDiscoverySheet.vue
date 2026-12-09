<script setup lang="ts">
import { computed, ref, watch } from "vue";
import { api } from "../../api/client";
import { showToast, toastError } from "../../composables/toast";
import { useMonitorStore } from "../../stores/monitor";
import NmButton from "../ui/NmButton.vue";
import NmSheet from "../ui/NmSheet.vue";

interface Suggestion {
  child: string; suggested_parent: string; local_port: string; remote_port: string;
  existing_parent: string; has_existing_parent: boolean; already_bound: boolean;
}

const open = defineModel<boolean>("open", { default: false });
const emit = defineEmits<{ applied: [count: number] }>();
const store = useMonitorStore();
const scanning = ref(false);
const applying = ref(false);
const scanned = ref<number | null>(null);
const suggestions = ref<Suggestion[]>([]);
const checked = ref<boolean[]>([]);
const selectedCount = computed(() => checked.value.filter(Boolean).length);

watch(open, (isOpen) => { if (isOpen) { suggestions.value = []; checked.value = []; scanned.value = null; } });

async function scan(): Promise<void> {
  scanning.value = true;
  try {
    const res = await api.post<{ suggestions: Suggestion[]; scanned: number }>("/tools/lldp-discover");
    suggestions.value = res.suggestions;
    scanned.value = res.scanned;
    // Pre-tick new links only; replacing an existing parent stays a deliberate choice.
    checked.value = res.suggestions.map((s) => !s.already_bound && !s.has_existing_parent);
  } catch (error) {
    toastError(error, "LLDP 扫描失败");
  } finally {
    scanning.value = false;
  }
}

async function apply(): Promise<void> {
  const picked = suggestions.value.filter((_, i) => checked.value[i]);
  if (!picked.length) return;
  applying.value = true;
  try {
    const res = await api.post<{ applied: number }>("/tools/lldp-apply", { suggestions: picked });
    await store.fetchSnapshotOnce();
    showToast(`已更新 ${res.applied} 台设备的上游依赖与上联口备注`);
    emit("applied", res.applied);
    open.value = false;
  } catch (error) {
    toastError(error, "写入上游依赖失败");
  } finally {
    applying.value = false;
  }
}
</script>

<template>
  <NmSheet v-model:open="open" title="LLDP 邻居发现" :width="620" description="通过 SNMP 读取各交换机的 LLDP 邻居表，自动推断上下游连接；勾选后写入目标的“上游设备”，用于拓扑连线与根因告警抑制。">
    <div class="scan-row">
      <NmButton :loading="scanning" @click="scan">{{ scanned === null ? "开始扫描" : "重新扫描" }}</NmButton>
      <span v-if="scanned !== null" class="muted-text">已扫描 {{ scanned }} 台 SNMP 设备，发现 {{ suggestions.length }} 条连接</span>
    </div>
    <div v-if="suggestions.length" class="table-card">
      <table class="nm-table lldp">
        <thead>
          <tr><th style="width: 40px"></th><th>下游设备</th><th>上游设备</th><th style="width: 30%">端口（本端 → 对端）</th><th style="width: 22%">现状</th></tr>
        </thead>
        <tbody>
          <tr v-for="(s, i) in suggestions" :key="`${s.child}>${s.suggested_parent}`" @click="checked[i] = !checked[i]">
            <td @click.stop><input v-model="checked[i]" type="checkbox" :aria-label="`将 ${s.suggested_parent} 设为 ${s.child} 的上游`" /></td>
            <td><span class="cell-ellipsis" :title="s.child">{{ s.child }}</span></td>
            <td><span class="cell-ellipsis" :title="s.suggested_parent">{{ s.suggested_parent }}</span></td>
            <td class="num"><span class="cell-ellipsis">{{ s.local_port }} → {{ s.remote_port }}</span></td>
            <td>
              <span v-if="s.already_bound" class="muted-text">已绑定</span>
              <span v-else-if="s.has_existing_parent" class="warn-text" :title="`当前上游：${s.existing_parent}`">将替换 {{ s.existing_parent }}</span>
              <span v-else class="muted-text">新连接</span>
            </td>
          </tr>
        </tbody>
      </table>
    </div>
    <p v-else-if="scanned !== null" class="muted-text">没有发现新的 LLDP 连接。请确认交换机已开启 LLDP 且 SNMP 团体名正确。</p>
    <template #footer>
      <NmButton @click="open = false">关闭</NmButton>
      <NmButton variant="primary" :disabled="!selectedCount" :loading="applying" @click="apply">写入上游依赖（{{ selectedCount }}）</NmButton>
    </template>
  </NmSheet>
</template>

<style scoped>
.scan-row { display: flex; align-items: center; gap: 12px; }
.lldp tbody tr { height: 36px; }
.warn-text { color: var(--warn); font-size: 12.5px; }
</style>
