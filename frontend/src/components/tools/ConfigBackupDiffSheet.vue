<script setup lang="ts">
import { computed, reactive, ref, watch } from "vue";
import { api } from "../../api/client";
import { showToast, toastError } from "../../composables/toast";
import { useMonitorStore } from "../../stores/monitor";
import type { TargetRow } from "../../types/monitor";
import NmButton from "../ui/NmButton.vue";
import NmDialog from "../ui/NmDialog.vue";
import NmSegmented from "../ui/NmSegmented.vue";
import NmSheet from "../ui/NmSheet.vue";

interface Credential { id: string; name: string; username: string; port: number; vendor: string; has_password: boolean }
interface BackupResult { name: string; address: string; ok: boolean; changed: boolean; filename?: string; lines?: number; changed_lines?: number; error?: string }
interface BackupSummary { total: number; ok: number; changed: number; host_key_changed: string[]; new_host_keys: string[]; alert_markdown: string }
interface Snapshot { timestamp: string; filename: string; lines: number; changed_lines: number; size: number }
interface DiffLine { tag: "header" | "hunk" | "add" | "del" | "ctx"; text: string }

const VENDORS: Record<string, string> = {
  auto: "自动识别", huawei: "华为 VRP", h3c: "华三 Comware", cisco: "思科 IOS / NX-OS", ruijie: "锐捷 RGOS",
  zte: "中兴 ZXR10", maipu: "迈普 MyPower", hillstone: "山石网科 StoneOS",
};

const open = defineModel<boolean>("open", { default: false });
const store = useMonitorStore();
const section = ref("devices");
const SECTIONS = [{ value: "devices", label: "设备与备份" }, { value: "diff", label: "快照对比" }, { value: "creds", label: "SSH 凭据模板" }];

// ── credentials ────────────────────────────────────────────────────────────
const creds = ref<Credential[]>([]);
const credForm = reactive({ id: "", name: "", username: "", password: "", port: 22, vendor: "auto" });
const credFormOpen = ref(false);
const credSaving = ref(false);
const credDeleting = ref<Credential | null>(null);

async function loadCreds(): Promise<void> {
  try {
    creds.value = await api.get<Credential[]>("/tools/ssh-credentials");
  } catch (e) {
    toastError(e, "读取凭据模板失败");
  }
}
watch(open, (v) => { if (v) void loadCreds(); }, { immediate: true });

function editCred(c: Credential | null): void {
  Object.assign(credForm, c ? { ...c, password: "" } : { id: "", name: "", username: "", password: "", port: 22, vendor: "auto" });
  credFormOpen.value = true;
}
async function saveCred(): Promise<void> {
  credSaving.value = true;
  const body = { name: credForm.name, username: credForm.username, password: credForm.password, port: credForm.port, vendor: credForm.vendor };
  try {
    if (credForm.id) await api.put(`/tools/ssh-credentials/${encodeURIComponent(credForm.id)}`, body);
    else await api.post("/tools/ssh-credentials", body);
    showToast("凭据模板已加密保存");
    credFormOpen.value = false;
    await loadCreds();
  } catch (e) {
    toastError(e, "保存凭据失败");
  } finally {
    credSaving.value = false;
  }
}
async function deleteCred(): Promise<void> {
  if (!credDeleting.value) return;
  try {
    await api.delete(`/tools/ssh-credentials/${encodeURIComponent(credDeleting.value.id)}`);
    credDeleting.value = null;
    await loadCreds();
    showToast("凭据模板已删除");
  } catch (e) {
    toastError(e, "删除凭据失败");
  }
}
const credDeleteOpen = computed({ get: () => credDeleting.value !== null, set: (v: boolean) => { if (!v) credDeleting.value = null; } });

// ── devices: bind / back up / forget host key ────────────────────────────────
const devices = computed<TargetRow[]>(() => store.targets.filter((t) => t.check_type !== "http"));
const picked = ref<string[]>([]);
const bindCred = ref("");
const bindVendor = ref("auto");
const busy = ref<"" | "bind" | "run" | "forget">("");
const results = ref<BackupResult[] | null>(null);
const summary = ref<BackupSummary | null>(null);
const forgetOpen = ref(false);
const credName = (id: unknown) => creds.value.find((c) => c.id === id)?.name ?? "";
const allPicked = computed({
  get: () => devices.value.length > 0 && picked.value.length === devices.value.length,
  set: (v: boolean) => { picked.value = v ? devices.value.map((d) => d.key) : []; },
});

async function bind(): Promise<void> {
  busy.value = "bind";
  try {
    const r = await api.post<{ updated: number }>("/tools/config-backup/bind", { target_keys: picked.value, credential_id: bindCred.value, vendor: bindVendor.value });
    showToast(bindCred.value ? `已为 ${r.updated} 台设备绑定凭据` : `已解除 ${r.updated} 台设备的凭据绑定`);
    store.scheduleRefresh();
  } catch (e) {
    toastError(e, "绑定失败");
  } finally {
    busy.value = "";
  }
}
async function runBackup(all: boolean): Promise<void> {
  busy.value = "run";
  results.value = null;
  try {
    const r = await api.post<{ results: BackupResult[]; summary: BackupSummary }>("/tools/config-backup/run", all ? {} : { target_keys: picked.value });
    results.value = r.results;
    summary.value = r.summary;
  } catch (e) {
    toastError(e, "备份失败");
  } finally {
    busy.value = "";
  }
}
async function forgetKeys(): Promise<void> {
  busy.value = "forget";
  try {
    const r = await api.post<{ removed: number; errors: string[] }>("/tools/config-backup/forget-host-key", { target_keys: picked.value });
    forgetOpen.value = false;
    showToast(r.errors.length ? `已重置 ${r.removed} 台；${r.errors.join("；")}` : `已重置 ${r.removed} 台设备的主机密钥，下次备份将重新信任`, r.errors.length ? "error" : "info");
  } catch (e) {
    toastError(e, "重置主机密钥失败");
  } finally {
    busy.value = "";
  }
}

// ── snapshots & diff ────────────────────────────────────────────────────────
const boundDevices = computed(() => store.targets.filter((t) => String(t.ssh_credential_id ?? "")));
const diffDevice = ref("");
const snapshots = ref<Snapshot[]>([]);
const oldFile = ref("");
const newFile = ref("");
const diff = ref<DiffLine[] | null>(null);

watch(diffDevice, async (name) => {
  snapshots.value = [];
  diff.value = null;
  if (!name) return;
  try {
    snapshots.value = await api.get<Snapshot[]>(`/tools/config-backup/snapshots/${encodeURIComponent(name)}`);
    newFile.value = snapshots.value[0]?.filename ?? "";
    oldFile.value = snapshots.value[1]?.filename ?? "";
  } catch (e) {
    toastError(e, "读取快照失败");
  }
});
async function compare(): Promise<void> {
  try {
    diff.value = (await api.get<{ lines: DiffLine[] }>("/tools/config-backup/diff", { device: diffDevice.value, old: oldFile.value, new: newFile.value })).lines;
  } catch (e) {
    toastError(e, "对比失败");
  }
}
const snapshotUrl = (file: string) => api.url(`/tools/config-backup/snapshots/${encodeURIComponent(diffDevice.value)}/${encodeURIComponent(file)}`);
</script>

<template>
  <NmSheet v-model:open="open" title="交换机配置备份与 Diff" :width="680" description="通过只读 SSH 拉取交换机配置并归档；内容变化时自动保存新快照，可随时对比任意两个版本。凭据密码加密保存在本机。">
    <NmSegmented v-model="section" label="配置备份分区" :options="SECTIONS" />

    <!-- 设备与备份 -->
    <div v-if="section === 'devices'" class="pane">
      <p v-if="!creds.length" class="form-hint">请先在“SSH 凭据模板”中添加一个只读账号，再为设备绑定。</p>
      <table class="data-table">
        <thead><tr><th class="check-col"><input v-model="allPicked" type="checkbox" aria-label="全选设备" /></th><th>设备</th><th>凭据模板</th><th>厂商</th></tr></thead>
        <tbody>
          <tr v-for="d in devices" :key="d.key">
            <td><input v-model="picked" type="checkbox" :value="d.key" :aria-label="`选择 ${d.name}`" /></td>
            <td>{{ d.name }}<div class="num muted-text">{{ d.address }}</div></td>
            <td>{{ credName(d.ssh_credential_id) || "未绑定" }}</td>
            <td>{{ VENDORS[String(d.ssh_vendor || "auto")] ?? d.ssh_vendor }}</td>
          </tr>
        </tbody>
      </table>
      <div class="inline-actions">
        <select v-model="bindCred" class="apple-select" aria-label="凭据模板"><option value="">（解除绑定）</option><option v-for="c in creds" :key="c.id" :value="c.id">{{ c.name }}</option></select>
        <select v-model="bindVendor" class="apple-select" aria-label="厂商"><option v-for="(label, v) in VENDORS" :key="v" :value="v">{{ label }}</option></select>
        <NmButton :disabled="!picked.length" :loading="busy === 'bind'" @click="bind">绑定所选（{{ picked.length }}）</NmButton>
      </div>
      <div class="inline-actions">
        <NmButton variant="primary" :disabled="!picked.length" :loading="busy === 'run'" @click="runBackup(false)">备份所选</NmButton>
        <NmButton :loading="busy === 'run'" @click="runBackup(true)">备份全部已绑定设备</NmButton>
        <NmButton variant="quiet" :disabled="!picked.length" @click="forgetOpen = true">重置主机密钥…</NmButton>
      </div>
      <template v-if="results">
        <p v-if="summary" class="form-hint">共 {{ summary.total }} 台：成功 {{ summary.ok }} 台，其中配置有变化 {{ summary.changed }} 台。<template v-if="summary.new_host_keys.length">首次信任主机密钥：{{ summary.new_host_keys.join("、") }}。</template></p>
        <p v-if="summary?.host_key_changed.length" class="form-error">⚠ 主机密钥发生变化，已拒绝连接（可能存在中间人攻击）：{{ summary.host_key_changed.join("、") }}。确认设备确实更换过密钥后，再用“重置主机密钥”。</p>
        <table class="data-table">
          <thead><tr><th>设备</th><th>结果</th><th>行数</th><th>变化行</th></tr></thead>
          <tbody>
            <tr v-for="r in results" :key="r.address + r.name">
              <td>{{ r.name }}</td>
              <td :class="r.ok ? 'ok-text' : 'bad-text'">{{ r.ok ? (r.changed ? "已保存新快照" : "无变化") : r.error }}</td>
              <td class="num">{{ r.lines ?? "—" }}</td><td class="num">{{ r.changed_lines ?? "—" }}</td>
            </tr>
          </tbody>
        </table>
      </template>
    </div>

    <!-- 快照对比 -->
    <div v-else-if="section === 'diff'" class="pane">
      <label class="field">设备
        <select v-model="diffDevice" class="apple-select"><option value="">请选择已绑定凭据的设备</option><option v-for="d in boundDevices" :key="d.key" :value="d.name">{{ d.name }}</option></select>
      </label>
      <p v-if="diffDevice && !snapshots.length" class="form-hint">该设备还没有配置快照，请先执行一次备份。</p>
      <template v-if="snapshots.length">
        <div class="row2">
          <label class="field">旧版本<select v-model="oldFile" class="apple-select"><option v-for="s in snapshots" :key="s.filename" :value="s.filename">{{ s.timestamp.replace("T", " ") }}（{{ s.lines }} 行）</option></select></label>
          <label class="field">新版本<select v-model="newFile" class="apple-select"><option v-for="s in snapshots" :key="s.filename" :value="s.filename">{{ s.timestamp.replace("T", " ") }}（{{ s.lines }} 行）</option></select></label>
        </div>
        <div class="inline-actions">
          <NmButton variant="primary" :disabled="!oldFile || !newFile || oldFile === newFile" @click="compare">对比</NmButton>
          <a v-if="newFile" class="link-btn" :href="snapshotUrl(newFile)" download>下载新版本配置</a>
        </div>
        <p v-if="diff && !diff.length" class="form-hint">两个版本完全一致。</p>
        <pre v-else-if="diff" class="mono-box diff" aria-label="配置差异"><span v-for="(l, i) in diff" :key="i" :class="`d-${l.tag}`">{{ l.text || " " }}</span></pre>
      </template>
    </div>

    <!-- SSH 凭据模板 -->
    <div v-else class="pane">
      <template v-if="!credFormOpen">
        <div class="inline-actions"><span class="grow form-hint">建议使用交换机上的只读账号；密码加密保存，界面与配置包中均不显示明文。</span><NmButton size="sm" variant="primary" @click="editCred(null)">新建模板</NmButton></div>
        <table v-if="creds.length" class="data-table">
          <thead><tr><th>名称</th><th>用户名</th><th>端口</th><th>厂商</th><th /></tr></thead>
          <tbody>
            <tr v-for="c in creds" :key="c.id">
              <td>{{ c.name }}</td><td class="num">{{ c.username }}</td><td class="num">{{ c.port }}</td><td>{{ VENDORS[c.vendor] ?? c.vendor }}</td>
              <td class="row-actions"><NmButton size="sm" variant="quiet" @click="editCred(c)">编辑</NmButton><NmButton size="sm" variant="quiet" @click="credDeleting = c">删除</NmButton></td>
            </tr>
          </tbody>
        </table>
      </template>
      <form v-else class="form" @submit.prevent="saveCred">
        <div class="row2">
          <label class="field">模板名称<input v-model="credForm.name" required /></label>
          <label class="field">厂商<select v-model="credForm.vendor" class="apple-select"><option v-for="(label, v) in VENDORS" :key="v" :value="v">{{ label }}</option></select></label>
          <label class="field">用户名<input v-model="credForm.username" required autocomplete="off" /></label>
          <label class="field">SSH 端口<input v-model.number="credForm.port" class="num" type="number" min="1" max="65535" /></label>
        </div>
        <label class="field">密码<input v-model="credForm.password" type="password" autocomplete="new-password" :placeholder="credForm.id ? '留空则保持原密码' : ''" :required="!credForm.id" /></label>
        <div class="inline-actions"><NmButton @click="credFormOpen = false">取消</NmButton><NmButton variant="primary" type="submit" :loading="credSaving">保存</NmButton></div>
      </form>
    </div>
  </NmSheet>
  <NmDialog v-model:open="forgetOpen" title="重置 SSH 主机密钥" :description="`将删除所选 ${picked.length} 台设备已信任的主机密钥，下次备份时重新信任新密钥。只在确认设备更换过系统或密钥时操作。`" confirm-text="重置" danger :busy="busy === 'forget'" @confirm="forgetKeys" />
  <NmDialog v-model:open="credDeleteOpen" title="删除凭据模板" :description="`确定删除「${credDeleting?.name ?? ''}」？绑定该模板的设备将无法继续备份。`" confirm-text="删除" danger @confirm="deleteCred" />
</template>

<style scoped>
.pane { display: flex; flex-direction: column; gap: 14px; margin-top: 16px; }
.grow { flex: 1; }
.row-actions { text-align: right; white-space: nowrap; }
.ok-text { color: var(--ok); }
.bad-text { color: var(--danger); }
.diff { max-height: 460px; }
.diff span { display: block; padding: 0 6px; }
.d-header { color: var(--ink-secondary); font-weight: 600; }
.d-hunk { color: #6E56CF; background: rgba(110, 86, 207, 0.08); }
.d-add { color: #1A7F37; background: rgba(26, 127, 55, 0.10); }
.d-del { color: #C4161C; background: rgba(196, 22, 28, 0.09); }
</style>
