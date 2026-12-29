<script setup lang="ts">
import { computed, ref, watch } from "vue";
import { snmpInspectionsApi } from "../../api/snmpInspections";
import { showToast, toastError } from "../../composables/toast";
import type { SnmpReadonlyStatus } from "../../types/monitor";
import NmButton from "../ui/NmButton.vue";
import NmDialog from "../ui/NmDialog.vue";

const props = defineProps<{
  targets: SnmpReadonlyStatus[];
}>();
const open = defineModel<boolean>("open", { default: false });
const emit = defineEmits<{ updated: [items: SnmpReadonlyStatus[]] }>();

const note = ref("");
const checked = ref(false);
const busy = ref(false);
const revoking = ref(false);

const refs = computed(() => props.targets.map((t) => t.target_ref));
const hasConfirmed = computed(() => props.targets.some((t) => t.status === "confirmed"));
const title = computed(() =>
  props.targets.length > 1
    ? `批量确认只读授权（${props.targets.length} 台设备）`
    : `确认只读授权 · ${props.targets[0]?.name ?? ""}`,
);

watch(open, (isOpen) => {
  if (!isOpen) return;
  note.value = props.targets.length === 1 ? props.targets[0]?.note ?? "" : "";
  checked.value = false;
});

async function submitConfirm(): Promise<void> {
  if (!refs.value.length || !checked.value) return;
  busy.value = true;
  try {
    const res = await snmpInspectionsApi.confirmReadonly(refs.value, note.value.trim());
    showToast(`已确认 ${res.confirmed.length} 台设备的 SNMP 只读授权`);
    emit("updated", res.items);
    open.value = false;
  } catch (error) {
    toastError(error, "确认只读授权失败");
  } finally {
    busy.value = false;
  }
}

async function submitRevoke(): Promise<void> {
  if (!refs.value.length) return;
  revoking.value = true;
  try {
    const res = await snmpInspectionsApi.revokeReadonly(refs.value);
    showToast(`已撤销 ${res.revoked} 台设备的只读授权确认`);
    emit("updated", res.items);
    open.value = false;
  } catch (error) {
    toastError(error, "撤销只读授权失败");
  } finally {
    revoking.value = false;
  }
}
</script>

<template>
  <NmDialog
    v-model:open="open"
    :title="title"
    description="网哨自动巡检严格遵循只读边界（零 SET、无写入能力）。凭据、地址、角色或自定义 OID 模板变更后，原确认会自动失效。"
    confirm-text="确认只读授权"
    :busy="busy"
    :confirm-disabled="!checked || !refs.length"
    @confirm="submitConfirm"
  >
    <div class="ro-dialog-body">
      <div class="ro-list">
        <div v-for="item in targets" :key="item.target_ref" class="ro-item">
          <div>
            <span class="ro-name">{{ item.name }}</span>
            <span class="ro-meta">{{ item.group }} · SNMP {{ item.snmp_version }}</span>
          </div>
          <span class="ro-tag" :class="`st-${item.status}`">
            {{ item.status === "confirmed" ? "已确认" : item.status === "invalidated" ? "已失效" : "待确认" }}
          </span>
        </div>
      </div>
      <p v-if="targets.some((t) => t.status === 'invalidated' && t.reason)" class="ro-warn">
        失效原因：{{ targets.find((t) => t.status === "invalidated")?.reason }}
      </p>
      <label class="field">
        <span>核对备注（可选，不含凭据）</span>
        <input v-model="note" maxlength="200" placeholder="例如：已在交换机绑定专用只读视图 ro-view" />
      </label>
      <label class="ro-check">
        <input v-model="checked" type="checkbox" data-test="ro-ack" />
        <span>我已核对上述设备端仅授予只读 SNMP 权限（不接入可写团体字或可写 v3 用户）</span>
      </label>
      <div v-if="hasConfirmed" class="ro-revoke-row">
        <NmButton size="sm" variant="danger" :loading="revoking" data-test="ro-revoke-btn" @click="submitRevoke">
          撤销已确认授权
        </NmButton>
      </div>
    </div>
  </NmDialog>
</template>

<style scoped>
.ro-dialog-body { display: flex; flex-direction: column; gap: 12px; }
.ro-list { max-height: 150px; overflow-y: auto; border: 1px solid var(--line); border-radius: 8px; padding: 6px 10px; background: var(--surface-subtle); }
.ro-item { display: flex; align-items: center; justify-content: space-between; gap: 8px; padding: 4px 0; font-size: 13px; border-bottom: 1px solid var(--line); }
.ro-item:last-child { border-bottom: none; }
.ro-name { font-weight: 600; margin-right: 6px; }
.ro-meta { font-size: 12px; color: var(--ink-secondary); }
.ro-tag { font-size: 11.5px; padding: 1px 6px; border-radius: 5px; white-space: nowrap; }
.ro-tag.st-confirmed { background: rgba(36, 138, 61, 0.12); color: var(--ok); }
.ro-tag.st-unconfirmed { background: rgba(0, 0, 0, 0.06); color: var(--ink-secondary); }
.ro-tag.st-invalidated { background: var(--warn-bg); color: var(--warn); }
.ro-warn { margin: 0; font-size: 12.5px; color: var(--warn); background: var(--warn-bg); padding: 6px 10px; border-radius: 7px; }
.ro-check { display: flex; align-items: flex-start; gap: 8px; font-size: 12.5px; color: var(--ink); line-height: 1.45; cursor: pointer; }
.ro-check input { margin-top: 3px; flex-shrink: 0; }
.ro-revoke-row { display: flex; justify-content: flex-start; padding-top: 2px; }
</style>
