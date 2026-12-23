<script setup lang="ts">
import { computed, reactive, ref, watch } from "vue";
import { api, encodeKey } from "../../api/client";
import { showToast } from "../../composables/toast";
import { useMonitorStore } from "../../stores/monitor";
import type { MaintenanceWindow } from "../../types/monitor";
import { formBody, formProblem, NO_GROUP, toLocalInput, WEEKDAYS, type WindowForm } from "../../utils/maintenance";
import NmButton from "../ui/NmButton.vue";
import NmSegmented from "../ui/NmSegmented.vue";
import NmSheet from "../ui/NmSheet.vue";

/** `edit`: the window to change; else a new one, for the device `targetKey` if given. */
const props = defineProps<{ edit?: MaintenanceWindow | null; targetKey?: string }>();
const open = defineModel<boolean>("open", { default: false });
const emit = defineEmits<{ saved: [windows: MaintenanceWindow[]] }>();
const store = useMonitorStore();

const form = reactive<WindowForm>({ scope: "target", ref: "", start: "", end: "", repeat: "once", days: [], until: "", note: "" });
const error = ref("");
const saving = ref(false);
const groups = computed(() => [...new Set(store.targets.map((t) => String(t.group || NO_GROUP)))]);
const problem = computed(() => formProblem(form));

watch(open, (isOpen) => {
  if (!isOpen) return;
  error.value = "";
  const w = props.edit;
  const now = new Date();
  Object.assign(form, w
    ? { scope: w.scope, ref: w.ref, start: toLocalInput(w.start_utc), end: toLocalInput(w.end_utc), repeat: w.repeat,
        days: [...w.days], until: toLocalInput(w.until_utc), note: w.note }
    : { scope: "target", ref: props.targetKey ?? "", start: toLocalInput(now.toISOString()),
        end: toLocalInput(new Date(now.getTime() + 4 * 3600_000).toISOString()), repeat: "once", days: [], until: "", note: "" });
}, { immediate: true });
// A reference of one scope means nothing in another.
function setScope(scope: string): void {
  if (scope === form.scope) return;
  form.scope = scope;
  form.ref = scope === "target" ? props.targetKey ?? "" : "";
}
function toggleDay(day: number): void {
  form.days = form.days.includes(day) ? form.days.filter((d) => d !== day) : [...form.days, day];
}

async function save(): Promise<void> {
  error.value = problem.value;
  if (error.value) return;
  saving.value = true;
  try {
    const answer = props.edit
      ? await api.put<{ windows: MaintenanceWindow[] }>(`/maintenance-windows/${encodeKey(props.edit.id)}`, formBody(form))
      : await api.post<{ windows: MaintenanceWindow[] }>("/maintenance-windows", formBody(form));
    showToast(props.edit ? "维护窗口已更新" : "维护窗口已添加");
    emit("saved", answer.windows);
    open.value = false;
    await store.fetchSnapshotOnce();
  } catch (e) {
    error.value = e instanceof Error ? e.message : String(e);
  } finally {
    saving.value = false;
  }
}
</script>

<template>
  <NmSheet v-model:open="open" :title="edit ? '编辑维护窗口' : '添加维护窗口'" :width="520"
           description="维护期间照常检测，但不发告警；维护结束后仍未恢复的设备会补发一次通知。">
    <form id="maintenance-form" class="form" @submit.prevent="save">
      <fieldset>
        <legend>范围</legend>
        <NmSegmented :model-value="form.scope" label="维护范围" @update:model-value="setScope"
                     :options="[{ value: 'target', label: '单设备' }, { value: 'group', label: '分组' }, { value: 'global', label: '全部设备' }]" />
        <label v-if="form.scope === 'target'" class="field"><span>设备</span>
          <select v-model="form.ref" class="apple-select" data-test="window-target">
            <option value="" disabled>请选择设备</option>
            <option v-for="t in store.targets" :key="t.key" :value="t.key">{{ t.name }}（{{ t.address }}）</option>
          </select>
        </label>
        <label v-else-if="form.scope === 'group'" class="field"><span>分组</span>
          <select v-model="form.ref" class="apple-select" data-test="window-group">
            <option value="" disabled>请选择分组</option>
            <option v-if="form.ref && !groups.includes(form.ref)" :value="form.ref">{{ form.ref }}（暂无设备）</option>
            <option v-for="g in groups" :key="g" :value="g">{{ g }}</option>
          </select>
        </label>
      </fieldset>
      <fieldset>
        <legend>时间</legend>
        <NmSegmented v-model="form.repeat" label="重复方式"
                     :options="[{ value: 'once', label: '一次性' }, { value: 'daily', label: '每天' }, { value: 'weekly', label: '每周' }]" />
        <div class="row2">
          <label class="field"><span>{{ form.repeat === "once" ? "开始" : "首次开始" }}</span><input v-model="form.start" type="datetime-local" class="num" data-test="window-start" /></label>
          <label class="field"><span>{{ form.repeat === "once" ? "结束" : "首次结束" }}</span><input v-model="form.end" type="datetime-local" class="num" data-test="window-end" /></label>
        </div>
        <div v-if="form.repeat === 'weekly'" class="days" role="group" aria-label="每周重复的日期">
          <button v-for="(name, day) in WEEKDAYS" :key="day" type="button" class="day" :class="{ on: form.days.includes(day) }"
                  :aria-pressed="form.days.includes(day)" @click="toggleDay(day)">{{ name }}</button>
        </div>
        <label v-if="form.repeat !== 'once'" class="field"><span>重复到（可不填，表示一直重复）</span><input v-model="form.until" type="datetime-local" class="num" data-test="window-until" /></label>
      </fieldset>
      <label class="field"><span>说明（可不填，局域网只读页面不显示）</span><input v-model="form.note" maxlength="200" placeholder="例如：核心机房割接" /></label>
      <p v-if="error" class="form-error" role="alert">{{ error }}</p>
    </form>
    <template #footer>
      <NmButton @click="open = false">取消</NmButton>
      <NmButton variant="primary" type="submit" form="maintenance-form" :loading="saving" data-test="window-save">{{ edit ? "保存" : "添加" }}</NmButton>
    </template>
  </NmSheet>
</template>

<style scoped>
.days { display: flex; flex-wrap: wrap; gap: 6px; }
.day { height: 30px; padding: 0 10px; border: 1px solid var(--line-strong); border-radius: var(--r-control); background: var(--surface); color: var(--ink); font: 12.5px var(--font-ui); cursor: pointer; }
.day.on { background: var(--accent-soft); border-color: var(--accent); color: var(--accent); }
.day:focus-visible { outline: none; box-shadow: 0 0 0 3px var(--accent-soft); }
</style>
