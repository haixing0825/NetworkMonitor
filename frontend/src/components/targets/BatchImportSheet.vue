<script setup lang="ts">
import { computed, ref, watch } from "vue";
import { api } from "../../api/client";
import { showToast, toastError } from "../../composables/toast";
import { useMonitorStore } from "../../stores/monitor";
import { decisionsOf, questionOf, type ImportItem } from "../../utils/identity";
import ConflictList from "./ConflictList.vue";
import NmButton from "../ui/NmButton.vue";
import NmSheet from "../ui/NmSheet.vue";

const open = defineModel<boolean>("open", { default: false });
const store = useMonitorStore();
const text = ref("");
const group = ref("");
const checkType = ref("ping");
const role = ref("other");
const busy = ref(false);
const result = ref<{ created: string[]; updated: string[]; unclaimed: string[]; skipped: string[]; errors: string[] } | null>(null);
const preview = ref<{ items: ImportItem[]; repeated?: number; errors: string[] } | null>(null);
const chosen = ref<Record<string, string>>({});

const questions = computed(() => (preview.value?.items ?? []).filter((item) => item.conflicts.length).map(questionOf));
const known = computed(() => (preview.value?.items ?? []).filter((item) => item.exists).length + (preview.value?.repeated ?? 0));
const fresh = computed(() => (preview.value?.items ?? []).filter((item) => !item.exists).length - questions.value.length);
const body = () => ({ text: text.value, default_group: group.value, default_check_type: checkType.value, default_role: role.value });

watch(open, (isOpen) => { if (isOpen) { result.value = null; preview.value = null; } });
// The decisions belong to the lines that were looked at.
watch([text, group, checkType, role], () => { preview.value = null; });

/** Looks first. Without a conflict there is nothing to decide, and it goes on at once. */
async function check(): Promise<void> {
  busy.value = true;
  result.value = null;
  try {
    preview.value = await api.post("/targets/batch-import/preview", body());
    chosen.value = {};
  } catch (error) {
    toastError(error, "预检失败");
    return;
  } finally {
    busy.value = false;
  }
  if (!questions.value.length) await submit();
}

async function submit(): Promise<void> {
  busy.value = true;
  try {
    result.value = await api.post("/targets/batch-import", { ...body(), decisions: decisionsOf(chosen.value) });
    preview.value = null;
    await store.fetchSnapshotOnce();
    showToast(`已导入 ${result.value!.created.length} 个目标`);
    if (result.value!.created.length && !result.value!.errors.length) text.value = "";
  } catch (error) {
    toastError(error, "批量导入失败");
  } finally {
    busy.value = false;
  }
}
</script>

<template>
  <NmSheet v-model:open="open" title="批量导入目标" :width="560" description="每行一个：「名称,地址,检测方式」或「名称,地址」，也可只写 IP / IP 段（如 10.0.0.1-20）。# 开头的行会被忽略。">
    <textarea v-model="text" :disabled="busy" class="bulk num" rows="12" placeholder="核心交换机,10.0.0.1,snmp&#10;OA 门户,https://oa.local,http&#10;10.0.1.1-30" />
    <div class="opts">
      <label>默认分组<input v-model.trim="group" :disabled="busy" placeholder="默认" /></label>
      <label>默认检测方式
        <select v-model="checkType" :disabled="busy" class="apple-select"><option value="ping">Ping</option><option value="tcp">TCP</option><option value="http">网页</option><option value="snmp">SNMP</option></select>
      </label>
      <label>默认角色
        <select v-model="role" :disabled="busy" class="apple-select"><option value="switch">交换机</option><option value="server">服务器</option><option value="other">其他</option></select>
      </label>
    </div>
    <section v-if="preview && questions.length" class="preview">
      <p role="status">有 <strong class="num">{{ questions.length }}</strong> 个目标可能与已有设备重复，请选择如何处理；其余新增 <strong class="num">{{ fresh }}</strong> 个，已存在 <strong class="num">{{ known }}</strong> 个，错误 <strong class="num">{{ preview.errors.length }}</strong> 个。</p>
      <ConflictList v-model="chosen" :questions="questions" />
    </section>
    <div v-if="result" class="sheet-card" role="status">
      <p>新增 <strong class="num">{{ result.created.length }}</strong> 个<template v-if="result.unclaimed.length">（其中待认领 <strong class="num">{{ result.unclaimed.length }}</strong> 个）</template>，更新 <strong class="num">{{ result.updated.length }}</strong> 个，跳过 <strong class="num">{{ result.skipped.length }}</strong> 个，错误 <strong class="num">{{ result.errors.length }}</strong> 个。</p>
      <ul v-if="result.errors.length" class="errs"><li v-for="e in result.errors" :key="e">{{ e }}</li></ul>
    </div>
    <template #footer>
      <NmButton @click="open = false">关闭</NmButton>
      <NmButton variant="primary" :loading="busy" :disabled="!text.trim()" @click="preview ? submit() : check()">{{ preview ? "按所选方式导入" : "导入" }}</NmButton>
    </template>
  </NmSheet>
</template>

<style scoped>
.preview p { font-size: 13px; margin: 0 0 8px; }
.bulk { width: 100%; border-radius: var(--r-control); border: 1px solid var(--line-strong); padding: 8px 10px; font-size: 13px; resize: vertical; color: var(--ink); background: var(--surface); }
.opts { display: grid; grid-template-columns: repeat(3, 1fr); gap: 10px; }
.opts label { display: flex; flex-direction: column; gap: 4px; font-size: 12.5px; color: var(--ink-secondary); }
.opts input { height: 32px; padding: 0 10px; border-radius: var(--r-control); border: 1px solid var(--line-strong); font: 13px var(--font-ui); }
.sheet-card p { margin: 0; font-size: 13px; }
.errs { margin: 8px 0 0; padding-left: 18px; color: var(--danger); font-size: 12.5px; }
</style>
