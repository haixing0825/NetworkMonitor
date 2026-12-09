<script setup lang="ts">
import { ref, watch } from "vue";
import { api } from "../../api/client";
import { showToast, toastError } from "../../composables/toast";
import { useMonitorStore } from "../../stores/monitor";
import NmButton from "../ui/NmButton.vue";
import NmSheet from "../ui/NmSheet.vue";

const open = defineModel<boolean>("open", { default: false });
const store = useMonitorStore();
const text = ref("");
const group = ref("");
const checkType = ref("ping");
const role = ref("other");
const busy = ref(false);
const result = ref<{ created: string[]; skipped: string[]; errors: string[] } | null>(null);

watch(open, (isOpen) => { if (isOpen) result.value = null; });

async function submit(): Promise<void> {
  busy.value = true;
  try {
    result.value = await api.post("/targets/batch-import", {
      text: text.value, default_group: group.value, default_check_type: checkType.value, default_role: role.value,
    });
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
    <textarea v-model="text" class="bulk num" rows="12" placeholder="核心交换机,10.0.0.1,snmp&#10;OA 门户,https://oa.local,http&#10;10.0.1.1-30" />
    <div class="opts">
      <label>默认分组<input v-model.trim="group" placeholder="默认" /></label>
      <label>默认检测方式
        <select v-model="checkType" class="apple-select"><option value="ping">Ping</option><option value="tcp">TCP</option><option value="http">网页</option><option value="snmp">SNMP</option></select>
      </label>
      <label>默认角色
        <select v-model="role" class="apple-select"><option value="switch">交换机</option><option value="server">服务器</option><option value="other">其他</option></select>
      </label>
    </div>
    <div v-if="result" class="sheet-card" role="status">
      <p>新增 <strong class="num">{{ result.created.length }}</strong> 个，跳过重复 <strong class="num">{{ result.skipped.length }}</strong> 个，错误 <strong class="num">{{ result.errors.length }}</strong> 个。</p>
      <ul v-if="result.errors.length" class="errs"><li v-for="e in result.errors" :key="e">{{ e }}</li></ul>
    </div>
    <template #footer>
      <NmButton @click="open = false">关闭</NmButton>
      <NmButton variant="primary" :loading="busy" :disabled="!text.trim()" @click="submit">导入</NmButton>
    </template>
  </NmSheet>
</template>

<style scoped>
.bulk { width: 100%; border-radius: var(--r-control); border: 1px solid var(--line-strong); padding: 8px 10px; font-size: 13px; resize: vertical; color: var(--ink); background: var(--surface); }
.opts { display: grid; grid-template-columns: repeat(3, 1fr); gap: 10px; }
.opts label { display: flex; flex-direction: column; gap: 4px; font-size: 12.5px; color: var(--ink-secondary); }
.opts input { height: 32px; padding: 0 10px; border-radius: var(--r-control); border: 1px solid var(--line-strong); font: 13px var(--font-ui); }
.sheet-card p { margin: 0; font-size: 13px; }
.errs { margin: 8px 0 0; padding-left: 18px; color: var(--danger); font-size: 12.5px; }
</style>
