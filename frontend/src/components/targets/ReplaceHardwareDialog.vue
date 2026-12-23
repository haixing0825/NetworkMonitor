<script setup lang="ts">
import { computed, ref, watch } from "vue";
import { api, encodeKey } from "../../api/client";
import { showToast, toastError } from "../../composables/toast";
import { useMonitorStore } from "../../stores/monitor";
import type { TargetRow } from "../../types/monitor";
import NmDialog from "../ui/NmDialog.vue";

const props = defineProps<{ target: TargetRow | null }>();
const open = defineModel<boolean>("open", { default: false });
const store = useMonitorStore();
const assetTag = ref("");
const warranty = ref("");
const busy = ref(false);
watch(open, (isOpen) => { if (isOpen) { assetTag.value = ""; warranty.value = ""; } });

const others = computed(() => (props.target?.asset_checks ?? []).map((c) => `「${c.name}」`).join("、"));
const description = computed(() => `「${props.target?.name}」换成了另一台设备，名称和地址不变。新设备从现在开始累计历史；原设备的历史保留在数据库中，并留在资产台账里。${others.value ? `同一台设备的 ${others.value} 一起更换。` : ""}`);

async function submit(): Promise<void> {
  if (!props.target) return;
  busy.value = true;
  try {
    await api.post(`/targets/${encodeKey(props.target.key)}/replace-hardware`, { asset_tag: assetTag.value, warranty_until: warranty.value });
    await store.fetchSnapshotOnce();
    open.value = false;
    showToast(`已登记「${props.target.name}」更换硬件`);
  } catch (error) {
    toastError(error, "登记更换失败");
  } finally {
    busy.value = false;
  }
}
</script>

<template>
  <NmDialog v-model:open="open" title="更换硬件" :description="description" confirm-text="登记更换" :busy="busy" @confirm="submit">
    <div class="replace">
      <label>新设备的资产编号<input v-model.trim="assetTag" maxlength="80" placeholder="可留空" /></label>
      <label>新设备的维保到期<input v-model="warranty" type="date" class="num" /></label>
    </div>
  </NmDialog>
</template>

<style scoped>
.replace { display: grid; gap: 10px; }
.replace label { display: flex; flex-direction: column; gap: 4px; font-size: 12.5px; color: var(--ink-secondary); }
.replace input { height: 32px; padding: 0 10px; border-radius: var(--r-control); border: 1px solid var(--line-strong); font-size: 13px; background: var(--surface); color: var(--ink); }
</style>
