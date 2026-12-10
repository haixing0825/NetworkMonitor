<script setup lang="ts">
import { computed, reactive, ref, watch } from "vue";
import { api } from "../../api/client";
import { showToast, toastError } from "../../composables/toast";
import NmButton from "../ui/NmButton.vue";
import NmDialog from "../ui/NmDialog.vue";
import NmSheet from "../ui/NmSheet.vue";

interface OidProfile {
  id: string; label: string; category: string; enterprise_prefixes: string[]; keywords: string[];
  cpu_oids: string[]; mem_oids: string[]; temp_oids: string[]; fan_status_oids: string[]; fan_ok_values: number[];
  psu_status_oids: string[]; psu_ok_values: number[]; ddm_rx_oids: string[]; ddm_tx_oids: string[]; ddm_scale: number;
}
interface ProbeResult { ok: boolean; error?: string; sys_name?: string; sys_descr?: string; sys_object_id?: string; cpu?: unknown; mem?: unknown; temp?: unknown; fan?: unknown; psu?: unknown; ddm_count?: number; min_rx_dbm?: unknown }

const open = defineModel<boolean>("open", { default: false });
const custom = ref<OidProfile[]>([]);
const builtin = ref<OidProfile[]>([]);
const editingId = ref<string | null>(null); // null = new
const showForm = ref(false);
const saving = ref(false);
const deleting = ref<OidProfile | null>(null);
const probe = reactive({ address: "", community: "public", port: 161 });
const probing = ref(false);
const probeResult = ref<ProbeResult | null>(null);

const LIST_FIELDS: { key: keyof OidProfile; label: string; hint: string }[] = [
  { key: "enterprise_prefixes", label: "sysObjectID 前缀", hint: "如 1.3.6.1.4.1.2011" },
  { key: "keywords", label: "sysDescr 关键字", hint: "匹配设备描述，如 VRP" },
  { key: "cpu_oids", label: "CPU 利用率 OID", hint: "" },
  { key: "mem_oids", label: "内存利用率 OID", hint: "" },
  { key: "temp_oids", label: "温度 OID", hint: "" },
  { key: "fan_status_oids", label: "风扇状态 OID", hint: "" },
  { key: "fan_ok_values", label: "风扇正常值", hint: "如 1" },
  { key: "psu_status_oids", label: "电源状态 OID", hint: "" },
  { key: "psu_ok_values", label: "电源正常值", hint: "如 1" },
  { key: "ddm_rx_oids", label: "光模块收光 OID", hint: "" },
  { key: "ddm_tx_oids", label: "光模块发光 OID", hint: "" },
];
const form = reactive<Record<string, string>>({});

function fill(profile: Partial<OidProfile> | null): void {
  form.label = profile?.label ?? "";
  form.category = profile?.category ?? "custom";
  form.ddm_scale = String(profile?.ddm_scale ?? 0.01);
  for (const f of LIST_FIELDS) form[f.key] = ((profile?.[f.key] as unknown[] | undefined) ?? []).join("\n");
}

function payload(): Record<string, unknown> {
  const split = (text: string) => text.split(/[\n,，]+/).map((s) => s.trim()).filter(Boolean);
  const body: Record<string, unknown> = { label: form.label.trim(), category: form.category || "custom", ddm_scale: Number(form.ddm_scale) || 0.01 };
  for (const f of LIST_FIELDS) {
    const items = split(form[f.key] ?? "");
    body[f.key] = f.key.endsWith("_values") ? items.map(Number).filter(Number.isFinite) : items;
  }
  return body;
}

async function load(): Promise<void> {
  try {
    [custom.value, builtin.value] = await Promise.all([api.get<OidProfile[]>("/tools/oid-profiles"), api.get<OidProfile[]>("/tools/oid-profiles/builtin")]);
  } catch (e) {
    toastError(e, "读取 OID 模板失败");
  }
}
watch(open, (v) => { if (v) void load(); }, { immediate: true });

function startNew(base: OidProfile | null = null): void {
  editingId.value = null;
  fill(base ? { ...base, label: `${base.label}（自定义）`, category: "custom" } : null);
  showForm.value = true;
  probeResult.value = null;
}
function edit(p: OidProfile): void {
  editingId.value = p.id;
  fill(p);
  showForm.value = true;
  probeResult.value = null;
}

async function save(): Promise<void> {
  saving.value = true;
  try {
    if (editingId.value) await api.put(`/tools/oid-profiles/${encodeURIComponent(editingId.value)}`, payload());
    else await api.post("/tools/oid-profiles", payload());
    showToast("OID 模板已保存，下一轮 SNMP 检测生效");
    showForm.value = false;
    await load();
  } catch (e) {
    toastError(e, "保存模板失败");
  } finally {
    saving.value = false;
  }
}

async function remove(): Promise<void> {
  if (!deleting.value) return;
  try {
    await api.delete(`/tools/oid-profiles/${encodeURIComponent(deleting.value.id)}`);
    showToast("模板已删除");
    deleting.value = null;
    await load();
  } catch (e) {
    toastError(e, "删除模板失败");
  }
}

async function runProbe(): Promise<void> {
  probing.value = true;
  probeResult.value = null;
  try {
    probeResult.value = await api.post<ProbeResult>("/tools/oid-profiles/probe", { ...probe, profile: { id: "probe", ...payload() } });
  } catch (e) {
    toastError(e, "探测失败");
  } finally {
    probing.value = false;
  }
}

const show = (v: unknown) => (v === null || v === undefined || v === "" ? "—" : typeof v === "object" ? JSON.stringify(v) : String(v));
const deleteOpen = computed({ get: () => deleting.value !== null, set: (v: boolean) => { if (!v) deleting.value = null; } });
</script>

<template>
  <NmSheet v-model:open="open" title="自定义 SNMP OID 模板" :width="680" description="内置厂商库覆盖华为、华三、思科、锐捷等常见设备；非标准设备可在这里编写 OID 模板，按 sysObjectID 前缀或描述关键字自动匹配。">
    <template v-if="!showForm">
      <section class="sheet-section">
        <div class="inline-actions"><h3 class="grow">我的模板</h3><NmButton size="sm" variant="primary" @click="startNew()">新建模板</NmButton></div>
        <p v-if="!custom.length" class="form-hint">还没有自定义模板。可以从下方内置模板复制一份再修改。</p>
        <table v-else class="data-table">
          <thead><tr><th>名称</th><th>匹配规则</th><th /></tr></thead>
          <tbody>
            <tr v-for="p in custom" :key="p.id">
              <td>{{ p.label }}</td>
              <td class="num muted-text">{{ [...p.enterprise_prefixes, ...p.keywords].join("，") || "—" }}</td>
              <td class="row-actions"><NmButton size="sm" variant="quiet" @click="edit(p)">编辑</NmButton><NmButton size="sm" variant="quiet" @click="deleting = p">删除</NmButton></td>
            </tr>
          </tbody>
        </table>
      </section>
      <section class="sheet-section">
        <h3>内置厂商库（参考）</h3>
        <table class="data-table">
          <thead><tr><th>厂商</th><th>sysObjectID 前缀</th><th>CPU OID</th><th /></tr></thead>
          <tbody>
            <tr v-for="p in builtin" :key="p.id">
              <td>{{ p.label }}</td>
              <td class="num muted-text">{{ p.enterprise_prefixes.join("，") || "—" }}</td>
              <td class="num muted-text oid">{{ p.cpu_oids[0] ?? "—" }}</td>
              <td class="row-actions"><NmButton size="sm" variant="quiet" @click="startNew(p)">复制为新模板</NmButton></td>
            </tr>
          </tbody>
        </table>
      </section>
    </template>

    <form v-else class="form" @submit.prevent="save">
      <div class="row2">
        <label class="field">模板名称<input v-model="form.label" required maxlength="60" /></label>
        <label class="field">光功率换算系数<input v-model="form.ddm_scale" class="num" inputmode="decimal" /></label>
      </div>
      <p class="form-hint">每个 OID 一行（或用逗号分隔）；多个 OID 时取第一个能读到的值。</p>
      <div class="row2">
        <label v-for="f in LIST_FIELDS" :key="f.key" class="field">{{ f.label }}<textarea v-model="form[f.key]" class="num" rows="2" :placeholder="f.hint" /></label>
      </div>
      <fieldset>
        <legend>在线真机探测</legend>
        <div class="row3">
          <label class="field">设备地址<input v-model="probe.address" class="num" placeholder="10.10.0.1" /></label>
          <label class="field">团体名<input v-model="probe.community" type="password" autocomplete="off" /></label>
          <label class="field">端口<input v-model.number="probe.port" class="num" type="number" /></label>
        </div>
        <div class="inline-actions"><NmButton :loading="probing" :disabled="!probe.address.trim()" @click="runProbe">用当前模板探测</NmButton></div>
        <template v-if="probeResult">
          <p v-if="!probeResult.ok" class="form-error">{{ probeResult.error }}</p>
          <table v-else class="data-table">
            <tbody>
              <tr><td>设备名称</td><td>{{ show(probeResult.sys_name) }}</td></tr>
              <tr><td>sysObjectID</td><td class="num">{{ show(probeResult.sys_object_id) }}</td></tr>
              <tr><td>CPU / 内存 / 温度</td><td class="num">{{ show(probeResult.cpu) }} / {{ show(probeResult.mem) }} / {{ show(probeResult.temp) }}</td></tr>
              <tr><td>风扇 / 电源</td><td class="num">{{ show(probeResult.fan) }} / {{ show(probeResult.psu) }}</td></tr>
              <tr><td>光模块</td><td class="num">{{ probeResult.ddm_count ?? 0 }} 路 · 最低收光 {{ show(probeResult.min_rx_dbm) }} dBm</td></tr>
            </tbody>
          </table>
        </template>
      </fieldset>
    </form>
    <template v-if="showForm" #footer>
      <NmButton @click="showForm = false">返回列表</NmButton>
      <NmButton variant="primary" :loading="saving" :disabled="!form.label?.trim()" @click="save">保存模板</NmButton>
    </template>
  </NmSheet>
  <NmDialog v-model:open="deleteOpen" title="删除 OID 模板" :description="`确定删除「${deleting?.label ?? ''}」？使用该模板的设备将改用内置厂商库自动匹配。`" confirm-text="删除" danger @confirm="remove" />
</template>

<style scoped>
.grow { flex: 1; }
.row-actions { text-align: right; white-space: nowrap; }
.oid { max-width: 200px; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
</style>
