<script setup lang="ts">
import { computed, ref, watch } from "vue";
import { api } from "../../api/client";
import { showToast, toastError } from "../../composables/toast";
import { useMonitorStore } from "../../stores/monitor";
import type { TargetRow } from "../../types/monitor";
import { claimQuestion, claimsOf } from "../../utils/identity";
import NmButton from "../ui/NmButton.vue";
import NmSheet from "../ui/NmSheet.vue";
import ConflictList from "./ConflictList.vue";

const props = defineProps<{ rows: TargetRow[] }>();
const open = defineModel<boolean>("open", { default: false });
const store = useMonitorStore();
const chosen = ref<Record<string, string>>({});
const busy = ref(false);
watch(open, (isOpen) => { if (isOpen) chosen.value = {}; });

const questions = computed(() => props.rows.map((row) => claimQuestion(row, row.unclaimed ?? [])));
const claims = computed(() => {
  const listed = new Set(props.rows.map((row) => row.key));
  return claimsOf(chosen.value).filter((claim) => listed.has(claim.key));
});

async function submit(): Promise<void> {
  busy.value = true;
  try {
    const res = await api.post<{ resolved: number }>("/targets/unclaimed/resolve", { items: claims.value });
    await store.fetchSnapshotOnce();
    showToast(`已确认 ${res.resolved} 个目标的归属`);
    chosen.value = {};
    if (!props.rows.length) open.value = false;
  } catch (error) {
    toastError(error, "确认归属失败");
  } finally {
    busy.value = false;
  }
}
</script>

<template>
  <NmSheet v-model:open="open" title="确认设备归属" :width="560" description="这些目标可能与已有设备重复。它们一直在正常监控；名称或地址相同只是线索，由您决定是不是同一台。选“就是某个目标”后，待认领期间单独积累的记录不会并入它的历史。">
    <p v-if="!questions.length" class="muted-text">没有待认领的目标。</p>
    <ConflictList v-else v-model="chosen" :questions="questions" />
    <template #footer>
      <NmButton @click="open = false">关闭</NmButton>
      <NmButton variant="primary" :loading="busy" :disabled="!claims.length" @click="submit">确认 {{ claims.length }} 项</NmButton>
    </template>
  </NmSheet>
</template>
