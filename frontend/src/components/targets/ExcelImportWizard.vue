<script setup lang="ts">
import { computed, ref, watch } from "vue";
import { AlertTriangle, CheckCircle2, FileSpreadsheet, RefreshCw, ShieldAlert, Upload } from "lucide-vue-next";
import { ApiError, isReadonlyMode } from "../../api/client";
import { localV44Api } from "../../api/localV44";
import { HostNotRunningError, HostReloadRequiredError, sessionHostApi } from "../../api/sessionHost";
import { useCapabilities } from "../../composables/capabilities";
import { showToast, toastError } from "../../composables/toast";
import { useMonitorStore } from "../../stores/monitor";
import type {
  HostImportUploadResponse,
  ImportCommitDecision,
  ImportCommitResponse,
  ImportPrecheckResponse,
  ImportPrecheckRow,
} from "../../types/v44";
import NmButton from "../ui/NmButton.vue";
import NmSheet from "../ui/NmSheet.vue";

const open = defineModel<boolean>("open", { default: false });
const emit = defineEmits<{
  imported: [];
  "open-vault": [];
  "open-vault-restore": [];
  "switch-text-import": [];
}>();

const readonly = isReadonlyMode();
const store = useMonitorStore();
const caps = useCapabilities();

const TARGET_FIELDS = [
  { value: "", label: "忽略此列（不显示样例）" },
  { value: "name", label: "设备名称" },
  { value: "address", label: "管理地址 / IP" },
  { value: "protocol", label: "登录协议" },
  { value: "port", label: "端口" },
  { value: "path", label: "登录路径" },
  { value: "group", label: "分组" },
  { value: "device_type", label: "设备类型" },
  { value: "location", label: "位置 / 机柜" },
  { value: "owner", label: "负责人" },
  { value: "username", label: "登录账号" },
  { value: "password_a", label: "密码（槽位 A · 自动隐藏）" },
  { value: "password_b", label: "备用密码（槽位 B · 自动隐藏）" },
  { value: "notes", label: "备注" },
] as const;

const step = ref<1 | 2 | 3 | 4>(1);
const busy = ref(false);
const dragOver = ref(false);
const fileError = ref("");
const nmvaultHint = ref(false);
const reloadRequired = ref(false);
const reloadMessage = ref("");
const fileInput = ref<HTMLInputElement | null>(null);

const uploadResult = ref<HostImportUploadResponse | null>(null);
const selectedSheet = ref("");
const mapping = ref<Record<string, string>>({});
const precheckResult = ref<ImportPrecheckResponse | null>(null);
const precheckErrorKind = ref<"" | "vault_locked" | "precheck_stale">("");
const precheckErrorMessage = ref("");
const idempotencyKey = ref("");
const createMonitors = ref(false);
const rowDecisions = ref<Record<number, "" | "create" | "update" | "skip">>({});
const rowTargetAssetIds = ref<Record<number, string>>({});
const passwordOverwriteConfirmed = ref<Record<number, boolean>>({});
const commitResult = ref<ImportCommitResponse | null>(null);

const importCap = computed(() => caps.feature("excel_import"));
const passwordColSet = computed(() => new Set((uploadResult.value?.password_columns ?? []).map((c) => c.toLowerCase())));

function generateIdempotencyKey(): string {
  if (typeof crypto !== "undefined" && typeof crypto.randomUUID === "function") {
    return crypto.randomUUID();
  }
  return `imp-${Date.now()}-${Math.random().toString(36).slice(2, 10)}`;
}

function reloadPage(): void {
  if (typeof window !== "undefined") {
    window.location.reload();
  }
}

function isPasswordColumn(header: string): boolean {
  const mapped = mapping.value[header] || "";
  if (mapped === "password_a" || mapped === "password_b") return true;
  if (passwordColSet.value.has(header.toLowerCase())) return true;
  return /密码|password|passwd|pwd|secret/i.test(header);
}

/** Security rule: unmapped columns hide sample values; password columns strictly display 已识别（已隐藏）. */
function samplePreviewForColumn(header: string): string {
  if (isPasswordColumn(header)) return "已识别（已隐藏）";
  const mapped = mapping.value[header];
  if (!mapped) return "未映射（已隐藏样例）";
  const rows = uploadResult.value?.sample_rows ?? [];
  for (const r of rows) {
    const v = String(r[header] ?? "").trim();
    if (v) return v;
  }
  return "—";
}

function hasCredentialSlots(row: ImportPrecheckRow): boolean {
  return Array.isArray(row.credential_slots) && row.credential_slots.length > 0;
}

function conflictLevelLabel(row: ImportPrecheckRow): string {
  switch (row.level) {
    case "same_endpoint":
      return "同管理入口冲突";
    case "same_asset_tag":
      return "同资产编号冲突";
    case "same_mgmt_ip":
      return "同管理 IP 冲突";
    case "same_name":
      return "同名设备冲突";
    default:
      if (row.duplicate_of_row) return `与第 ${row.duplicate_of_row} 行重复`;
      return "";
  }
}

const undecidedConflictCount = computed(() => {
  if (!precheckResult.value) return 0;
  let count = 0;
  for (const row of precheckResult.value.rows) {
    if (row.status === "error") continue;
    const dec = rowDecisions.value[row.row_no] || "";
    if (row.decision_required && !dec) {
      count += 1;
      continue;
    }
    if (dec === "update" && (row.matches?.length ?? 0) > 1 && !rowTargetAssetIds.value[row.row_no]) {
      count += 1;
    }
  }
  return count;
});

const unconfirmedPasswordDiffCount = computed(() => {
  if (!precheckResult.value) return 0;
  let count = 0;
  for (const row of precheckResult.value.rows) {
    if (row.status === "error") continue;
    const decision = rowDecisions.value[row.row_no] || "";
    if (hasCredentialSlots(row) && decision === "update" && !passwordOverwriteConfirmed.value[row.row_no]) {
      count += 1;
    }
  }
  return count;
});

const commitErrorCount = computed(() => {
  if (!commitResult.value) return 0;
  if (typeof commitResult.value.errors === "number") return commitResult.value.errors;
  if (Array.isArray(commitResult.value.errors)) return commitResult.value.errors.length;
  return 0;
});

const commitErrorMessages = computed<string[]>(() => {
  if (!commitResult.value) return [];
  const out: string[] = [];
  if (Array.isArray(commitResult.value.errors)) {
    for (const e of commitResult.value.errors) out.push(String(e));
  }
  for (const item of commitResult.value.items ?? []) {
    if (item.error) out.push(`第 ${item.row_no ?? "?"} 行：${item.error}`);
    for (const e of item.errors ?? []) out.push(`第 ${item.row_no ?? "?"} 行：${e}`);
  }
  return out;
});

const credentialsResultLabel = computed(() => {
  const c = commitResult.value?.credentials;
  if (c === "active") return "凭据已加密写入保险箱";
  if (c === "pending") return "凭据待写入（解锁保险箱后自动生效）";
  if (c === "none") return "无凭据变更";
  return "";
});

function resetState(): void {
  step.value = 1;
  busy.value = false;
  dragOver.value = false;
  fileError.value = "";
  nmvaultHint.value = false;
  reloadRequired.value = false;
  reloadMessage.value = "";
  uploadResult.value = null;
  selectedSheet.value = "";
  mapping.value = {};
  precheckResult.value = null;
  precheckErrorKind.value = "";
  precheckErrorMessage.value = "";
  idempotencyKey.value = "";
  createMonitors.value = false;
  rowDecisions.value = {};
  rowTargetAssetIds.value = {};
  passwordOverwriteConfirmed.value = {};
  commitResult.value = null;
}

async function cleanupStaging(): Promise<void> {
  const id = uploadResult.value?.import_id;
  if (!id || step.value === 4) return;
  try {
    await sessionHostApi.deleteImport(id);
  } catch {
    // best-effort cleanup
  }
}

watch(open, (isOpen, wasOpen) => {
  if (isOpen) {
    resetState();
    void caps.load();
  } else if (wasOpen) {
    void cleanupStaging();
  }
});

function validateFile(file: File): boolean {
  fileError.value = "";
  nmvaultHint.value = false;
  const lower = file.name.toLowerCase();
  if (lower.endsWith(".xls")) {
    fileError.value = "暂不支持旧版 .xls 格式，请先在 Excel/WPS 中另存为 .xlsx 后重新导入。";
    return false;
  }
  if (lower.endsWith(".nmvault")) {
    nmvaultHint.value = true;
    fileError.value = "检测到保险箱加密备份文件 (.nmvault)，请前往双密码保险箱中的「恢复备份」入口导入。";
    return false;
  }
  if (!lower.endsWith(".xlsx") && !lower.endsWith(".csv")) {
    fileError.value = "仅支持 .xlsx 或 .csv 资产表格文件。";
    return false;
  }
  const maxBytes = caps.limits.value.import_max_bytes || 10 * 1024 * 1024;
  if (file.size > maxBytes) {
    fileError.value = `文件超出大小上限（最大 ${(maxBytes / 1024 / 1024).toFixed(0)} MB）。`;
    return false;
  }
  return true;
}

async function handleSelectedFile(file: File): Promise<void> {
  if (readonly) return;
  if (!validateFile(file)) return;
  reloadRequired.value = false;
  reloadMessage.value = "";
  busy.value = true;
  try {
    const res = await sessionHostApi.uploadImportRaw(file);
    uploadResult.value = res;
    selectedSheet.value = res.selected_sheet || res.sheets?.[0] || "";
    const nextMap: Record<string, string> = {};
    for (const h of res.headers ?? []) {
      nextMap[h] = res.suggested_mapping?.[h] ?? "";
    }
    mapping.value = nextMap;
    step.value = 2;
  } catch (err) {
    if (err instanceof HostReloadRequiredError) {
      reloadRequired.value = true;
      reloadMessage.value = err.message;
    } else if (err instanceof HostNotRunningError) {
      fileError.value = err.message;
    } else {
      fileError.value = err instanceof Error ? err.message : "上传解析文件失败";
    }
  } finally {
    busy.value = false;
  }
}

function onFileInputChange(event: Event): void {
  const input = event.target as HTMLInputElement;
  const file = input.files?.[0];
  input.value = "";
  if (file) void handleSelectedFile(file);
}

function onDrop(event: DragEvent): void {
  dragOver.value = false;
  const file = event.dataTransfer?.files?.[0];
  if (file) void handleSelectedFile(file);
}

async function onSheetChange(): Promise<void> {
  if (!uploadResult.value) return;
  busy.value = true;
  try {
    const res = await sessionHostApi.updateImportMapping(uploadResult.value.import_id, {
      sheet: selectedSheet.value,
      mapping: mapping.value,
    });
    uploadResult.value = res;
    const nextMap: Record<string, string> = {};
    for (const h of res.headers ?? []) {
      nextMap[h] = res.suggested_mapping?.[h] ?? mapping.value[h] ?? "";
    }
    mapping.value = nextMap;
  } catch (err) {
    if (err instanceof HostReloadRequiredError) {
      reloadRequired.value = true;
      reloadMessage.value = err.message;
    } else {
      toastError(err, "切换工作表失败");
    }
  } finally {
    busy.value = false;
  }
}

async function runPrecheck(): Promise<void> {
  if (!uploadResult.value) return;
  busy.value = true;
  precheckErrorKind.value = "";
  precheckErrorMessage.value = "";
  try {
    await sessionHostApi.updateImportMapping(uploadResult.value.import_id, {
      sheet: selectedSheet.value || undefined,
      mapping: mapping.value,
    });
    const res = await localV44Api.precheckImport(uploadResult.value.import_id, {
      sheet: selectedSheet.value || undefined,
      mapping: mapping.value,
    });
    precheckResult.value = res;
    idempotencyKey.value = generateIdempotencyKey();
    const decisions: Record<number, "" | "create" | "update" | "skip"> = {};
    const targets: Record<number, string> = {};
    for (const row of res.rows ?? []) {
      if (row.status === "error") continue;
      if (row.decision_required) {
        decisions[row.row_no] = "";
      } else if (row.suggested_action === "create" || row.suggested_action === "update" || row.suggested_action === "skip") {
        decisions[row.row_no] = row.suggested_action;
      } else {
        decisions[row.row_no] = row.status === "new" ? "create" : "skip";
      }
      if ((row.matches?.length ?? 0) === 1) {
        targets[row.row_no] = row.matches[0].asset_id;
      } else {
        targets[row.row_no] = "";
      }
    }
    rowDecisions.value = decisions;
    rowTargetAssetIds.value = targets;
    passwordOverwriteConfirmed.value = {};
    step.value = 3;
  } catch (err) {
    if (err instanceof HostReloadRequiredError) {
      reloadRequired.value = true;
      reloadMessage.value = err.message;
    } else {
      toastError(err, "冲突预检失败");
    }
  } finally {
    busy.value = false;
  }
}

async function runCommit(): Promise<void> {
  if (!uploadResult.value || !precheckResult.value) return;
  if (undecidedConflictCount.value > 0) {
    showToast(`还有 ${undecidedConflictCount.value} 行冲突需要您明确选择处理策略或覆盖目标`, "error");
    return;
  }
  if (unconfirmedPasswordDiffCount.value > 0) {
    showToast(`还有 ${unconfirmedPasswordDiffCount.value} 行含密码槽位更新，请先逐行勾选确认或改为跳过`, "error");
    return;
  }
  busy.value = true;
  precheckErrorKind.value = "";
  precheckErrorMessage.value = "";
  try {
    const decisions: ImportCommitDecision[] = [];
    for (const row of precheckResult.value.rows) {
      if (row.status === "error") continue;
      const action = rowDecisions.value[row.row_no];
      if (!action) continue;
      const item: ImportCommitDecision = { row_no: row.row_no, action };
      if (action === "update") {
        const chosenAssetId =
          rowTargetAssetIds.value[row.row_no] ||
          ((row.matches?.length ?? 0) === 1 ? row.matches[0].asset_id : "");
        if (chosenAssetId) item.asset_id = chosenAssetId;
      }
      decisions.push(item);
    }
    commitResult.value = await localV44Api.commitImport(uploadResult.value.import_id, {
      idempotency_key: idempotencyKey.value || generateIdempotencyKey(),
      precheck_digest: precheckResult.value.precheck_digest,
      decisions,
      create_monitors: createMonitors.value,
    });
    step.value = 4;
    await store.fetchSnapshotOnce();
    emit("imported");
    showToast(`导入完成：新增 ${commitResult.value.created}，更新 ${commitResult.value.updated}`);
  } catch (err) {
    if (err instanceof HostReloadRequiredError) {
      reloadRequired.value = true;
      reloadMessage.value = err.message;
    } else if (err instanceof ApiError && (err.status === 423 || err.code === "VAULT_LOCKED")) {
      precheckErrorKind.value = "vault_locked";
      precheckErrorMessage.value = err.message || "保险箱已锁定，含凭据的导入提交需先解锁保险箱。";
    } else if (err instanceof ApiError && (err.status === 409 || err.code === "PRECHECK_STALE")) {
      precheckErrorKind.value = "precheck_stale";
      precheckErrorMessage.value = err.message || "资产台账已更新，当前预检结果已过期，请重新预检后再提交。";
    } else {
      toastError(err, "提交导入失败");
    }
  } finally {
    busy.value = false;
  }
}

function goVaultUnlock(): void {
  open.value = false;
  emit("open-vault");
}

function goVaultRestore(): void {
  open.value = false;
  emit("open-vault-restore");
}

function switchToTextImport(): void {
  open.value = false;
  emit("switch-text-import");
}
</script>

<template>
  <NmSheet
    v-if="!readonly"
    v-model:open="open"
    title="Excel / CSV 资产导入向导"
    :width="880"
    description="原始字节流直传本地会话宿主内存解析，不落临时明文文件；密码列全程自动隐藏。"
  >
    <!-- Step indicator -->
    <ol class="wiz-steps" aria-label="导入步骤">
      <li :class="{ active: step === 1, done: step > 1 }"><span class="num">1</span>选择文件</li>
      <li :class="{ active: step === 2, done: step > 2 }"><span class="num">2</span>工作表与列映射</li>
      <li :class="{ active: step === 3, done: step > 3 }"><span class="num">3</span>行级冲突预检</li>
      <li :class="{ active: step === 4 }"><span class="num">4</span>导入结果</li>
    </ol>

    <div v-if="reloadRequired" class="wiz-alert warn" role="alert" data-test="import-reload-required">
      <ShieldAlert :size="16" aria-hidden="true" />
      <div class="wiz-alert-copy">
        <strong>需要刷新页面以同步会话宿主安全策略（CSP）</strong>
        <span>{{ reloadMessage || "会话宿主在页面加载后才就绪或切换了端口，请刷新页面后重新导入。" }}</span>
        <NmButton size="sm" variant="primary" data-test="import-reload-btn" @click="reloadPage">
          <RefreshCw :size="13" aria-hidden="true" />
          <span>立即刷新页面</span>
        </NmButton>
      </div>
    </div>

    <div v-if="!importCap.supported" class="wiz-alert warn" data-test="import-degraded-notice">
      <ShieldAlert :size="16" aria-hidden="true" />
      <span>{{ caps.degradedMessage("excel_import") }}</span>
    </div>

    <!-- STEP 1: Select file -->
    <section v-else-if="step === 1" class="wiz-pane" data-test="import-step-1">
      <div
        class="dropzone"
        :class="{ over: dragOver }"
        @dragover.prevent="dragOver = true"
        @dragleave="dragOver = false"
        @drop.prevent="onDrop"
      >
        <FileSpreadsheet :size="30" class="dz-ico" aria-hidden="true" />
        <p class="dz-title">拖拽 <code>.xlsx</code> 或 <code>.csv</code> 资产表到此处，或点击选择文件</p>
        <p class="muted-text">支持标准设备清单与双密码列；单文件上限 {{ ((caps.limits.value.import_max_bytes || 10485760) / 1024 / 1024).toFixed(0) }} MB。</p>
        <NmButton variant="primary" :loading="busy" @click="fileInput?.click()">
          <Upload :size="14" aria-hidden="true" />
          <span>选择 Excel / CSV 文件</span>
        </NmButton>
        <input ref="fileInput" type="file" accept=".xlsx,.csv,.xls,.nmvault" hidden data-test="excel-file-input" @change="onFileInputChange" />
      </div>

      <div v-if="fileError" class="wiz-alert danger" role="alert" data-test="import-file-error">
        <AlertTriangle :size="16" aria-hidden="true" />
        <div class="wiz-alert-copy">
          <span>{{ fileError }}</span>
          <NmButton v-if="nmvaultHint" size="sm" variant="quiet" data-test="go-vault-restore-btn" @click="goVaultRestore">
            前往保险箱恢复备份 →
          </NmButton>
        </div>
      </div>

      <div class="wiz-alt">
        <span class="muted-text">只需要快速粘贴 IP 或 IP 段？</span>
        <button type="button" class="link-btn" @click="switchToTextImport">切换到文本批量导入 →</button>
      </div>
    </section>

    <!-- STEP 2: Sheet & column mapping -->
    <section v-else-if="step === 2 && uploadResult" class="wiz-pane" data-test="import-step-2">
      <div v-if="(uploadResult.sheets?.length ?? 0) > 1" class="sheet-picker">
        <label class="field">
          <span>工作表</span>
          <select v-model="selectedSheet" class="apple-select" :disabled="busy" @change="onSheetChange">
            <option v-for="sh in uploadResult.sheets" :key="sh" :value="sh">{{ sh }}</option>
          </select>
        </label>
      </div>

      <div class="table-card">
        <div class="table-scroll">
          <table class="nm-table compact wiz-map-table">
            <thead>
              <tr>
                <th style="width: 24%">表格列名</th>
                <th style="width: 46%; min-width: 260px">映射目标字段</th>
                <th>脱敏样例预览</th>
              </tr>
            </thead>
            <tbody>
              <tr v-for="header in uploadResult.headers" :key="header">
                <td><strong class="cell-ellipsis" :title="header">{{ header }}</strong></td>
                <td class="wiz-select-cell">
                  <select v-model="mapping[header]" class="apple-select map-select" :aria-label="`列 ${header} 映射`">
                    <option v-for="f in TARGET_FIELDS" :key="f.value" :value="f.value">{{ f.label }}</option>
                  </select>
                </td>
                <td style="max-width: 240px">
                  <span
                    class="cell-ellipsis"
                    :class="{ 'pwd-mask': isPasswordColumn(header), 'muted-text': !mapping[header] && !isPasswordColumn(header) }"
                    :title="isPasswordColumn(header) ? '' : samplePreviewForColumn(header)"
                    :data-test="`col-sample-${header}`"
                  >
                    {{ samplePreviewForColumn(header) }}
                  </span>
                </td>
              </tr>
            </tbody>
          </table>
        </div>
      </div>

      <div v-if="uploadResult.normalized_preview?.length" class="sheet-card">
        <div class="sheet-section-title">管理入口标准化抽样（协议://IP:非标端口/路径）</div>
        <ul class="norm-list">
          <li v-for="item in uploadResult.normalized_preview.slice(0, 5)" :key="item.row_index">
            <span class="cell-ellipsis">{{ item.name || `第 ${item.row_index} 行` }}</span>
            <code class="num">{{ item.normalized_url || "-" }}</code>
            <span v-if="item.password_detected" class="pwd-chip">密码已识别(已隐藏)</span>
          </li>
        </ul>
      </div>
    </section>

    <!-- STEP 3: Row-level precheck -->
    <section v-else-if="step === 3 && precheckResult" class="wiz-pane" data-test="import-step-3">
      <div class="stat-strip">
        <div class="stat-pill create">新增 <strong class="num">{{ precheckResult.counts.new }}</strong></div>
        <div class="stat-pill update">冲突 <strong class="num">{{ precheckResult.counts.conflict }}</strong></div>
        <div class="stat-pill error">错误 <strong class="num">{{ precheckResult.counts.error }}</strong></div>
        <div class="stat-pill skip">总行数 <strong class="num">{{ precheckResult.total }}</strong></div>
      </div>

      <div v-if="precheckErrorKind === 'vault_locked'" class="wiz-alert danger" role="alert" data-test="import-vault-locked-alert">
        <AlertTriangle :size="15" aria-hidden="true" />
        <div class="wiz-alert-copy">
          <span>{{ precheckErrorMessage }}</span>
          <NmButton size="sm" variant="primary" data-test="import-unlock-vault-btn" @click="goVaultUnlock">
            前往解锁保险箱 →
          </NmButton>
        </div>
      </div>

      <div v-else-if="precheckErrorKind === 'precheck_stale'" class="wiz-alert warn" role="alert" data-test="import-precheck-stale-alert">
        <AlertTriangle :size="15" aria-hidden="true" />
        <div class="wiz-alert-copy">
          <span>{{ precheckErrorMessage }}</span>
          <NmButton size="sm" variant="primary" :loading="busy" data-test="import-reprecheck-btn" @click="runPrecheck">
            重新预检
          </NmButton>
        </div>
      </div>

      <div v-if="undecidedConflictCount > 0" class="wiz-alert warn" role="status" data-test="conflict-decision-warning">
        <AlertTriangle :size="15" aria-hidden="true" />
        <span>有 {{ undecidedConflictCount }} 行冲突需要您逐行明确选择处理策略（多匹配更新需指定目标资产）。</span>
      </div>

      <div v-if="unconfirmedPasswordDiffCount > 0" class="wiz-alert warn" role="status" data-test="pwd-diff-warning">
        <AlertTriangle :size="15" aria-hidden="true" />
        <span>有 {{ unconfirmedPasswordDiffCount }} 行包含密码槽位更新，请显式勾选覆盖确认，或切换为「跳过」。</span>
      </div>

      <label class="create-mon-opt">
        <input v-model="createMonitors" type="checkbox" data-test="import-create-monitors-chk" />
        <span>同时为新增资产创建基础监控目标（默认关闭，仅导入台账与凭据）</span>
      </label>

      <div class="table-card">
        <div class="table-scroll">
          <table class="nm-table compact wiz-precheck-table">
            <thead>
              <tr>
                <th style="width: 48px">行号</th>
                <th style="width: 200px; min-width: 180px">设备名称</th>
                <th style="width: 156px; min-width: 136px">管理地址 / IP</th>
                <th style="width: 164px; min-width: 160px">处理策略</th>
                <th style="min-width: 200px">冲突说明 / 凭据槽位确认</th>
              </tr>
            </thead>
            <tbody>
              <tr v-for="row in precheckResult.rows" :key="row.row_no">
                <td class="num">{{ row.row_no }}</td>
                <td><span class="cell-ellipsis" :title="row.name">{{ row.name || "-" }}</span></td>
                <td><span class="cell-ellipsis num" :title="row.mgmt_ip || row.normalized_url || row.address || ''">{{ row.mgmt_ip || row.normalized_url || row.address || "-" }}</span></td>
                <td class="wiz-select-cell">
                  <span v-if="row.status === 'error'" class="act-badge act-error">错误</span>
                  <select
                    v-else-if="row.decision_required || row.status === 'conflict'"
                    v-model="rowDecisions[row.row_no]"
                    class="apple-select row-dec-select"
                    :aria-label="`第 ${row.row_no} 行策略`"
                    :data-test="`row-decision-${row.row_no}`"
                  >
                    <option v-if="row.decision_required" value="" disabled>请选择策略…</option>
                    <option v-if="(row.matches?.length ?? 0) > 0" value="update">更新已有资产</option>
                    <option value="create">新增独立资产</option>
                    <option value="skip">跳过</option>
                  </select>
                  <span v-else class="act-badge act-create">
                    {{ rowDecisions[row.row_no] === "skip" ? "跳过" : "新增" }}
                  </span>
                </td>
                <td>
                  <div class="row-note">
                    <span v-if="row.errors?.length" class="err-inline">{{ row.errors.join("；") }}</span>
                    <span v-else-if="conflictLevelLabel(row)" class="muted-text">
                      {{ conflictLevelLabel(row) }}
                      <template v-if="row.matches?.length === 1"> · 匹配「{{ row.matches[0].name }}」</template>
                      <template v-else-if="(row.matches?.length ?? 0) > 1"> · 命中 {{ row.matches.length }} 台资产</template>
                    </span>
                    <select
                      v-if="rowDecisions[row.row_no] === 'update' && (row.matches?.length ?? 0) > 1"
                      v-model="rowTargetAssetIds[row.row_no]"
                      class="apple-select match-select"
                      :aria-label="`第 ${row.row_no} 行覆盖目标`"
                      :data-test="`row-match-select-${row.row_no}`"
                    >
                      <option value="" disabled>请选择要更新的目标资产…</option>
                      <option v-for="m in row.matches" :key="m.asset_id" :value="m.asset_id">
                        {{ m.name }}（{{ m.asset_id }}）
                      </option>
                    </select>
                    <label v-if="hasCredentialSlots(row) && rowDecisions[row.row_no] === 'update'" class="pwd-confirm-chk">
                      <input
                        v-model="passwordOverwriteConfirmed[row.row_no]"
                        type="checkbox"
                        :data-test="`confirm-pwd-diff-${row.row_no}`"
                      />
                      <span>含密码槽位 {{ row.credential_slots?.join(" / ") }}，确认覆盖凭据</span>
                    </label>
                    <span v-else-if="hasCredentialSlots(row) && row.status === 'new'" class="pwd-chip">
                      含密码槽位 {{ row.credential_slots?.join(" / ") }}
                    </span>
                  </div>
                </td>
              </tr>
            </tbody>
          </table>
        </div>
      </div>
    </section>

    <!-- STEP 4: Result summary -->
    <section v-else-if="step === 4 && commitResult" class="wiz-pane" data-test="import-step-4">
      <div class="done-head">
        <CheckCircle2 :size="24" class="done-ico" aria-hidden="true" />
        <div>
          <h3>资产导入完成</h3>
          <p class="muted-text">
            批次 <code class="num">{{ commitResult.batch_id }}</code>
            <template v-if="credentialsResultLabel"> · {{ credentialsResultLabel }}</template>
            <template v-if="commitResult.monitors_created"> · 已新建监控 {{ commitResult.monitors_created }} 项</template>
          </p>
        </div>
      </div>
      <div class="stat-strip">
        <div class="stat-pill create">新增成功 <strong class="num">{{ commitResult.created }}</strong></div>
        <div class="stat-pill update">更新成功 <strong class="num">{{ commitResult.updated }}</strong></div>
        <div class="stat-pill skip">已跳过 <strong class="num">{{ commitResult.skipped }}</strong></div>
        <div class="stat-pill error">错误 <strong class="num">{{ commitErrorCount }}</strong></div>
      </div>
      <div v-if="commitResult.not_monitored_rows?.length" class="wiz-alert warn">
        <AlertTriangle :size="15" aria-hidden="true" />
        <span>以下行已写入台账但未创建监控目标（行号：{{ commitResult.not_monitored_rows.join("、") }}）。</span>
      </div>
      <div v-if="commitErrorMessages.length" class="sheet-card">
        <div class="sheet-section-title">错误明细</div>
        <ul class="err-list">
          <li v-for="(e, i) in commitErrorMessages" :key="i">{{ e }}</li>
        </ul>
      </div>
    </section>

    <template #footer>
      <NmButton v-if="step < 4" @click="open = false">取消</NmButton>
      <NmButton v-if="step === 2" @click="step = 1">上一步</NmButton>
      <NmButton v-if="step === 2" variant="primary" :loading="busy" data-test="import-next-precheck" @click="runPrecheck">
        下一步：冲突预检
      </NmButton>
      <NmButton v-if="step === 3" @click="step = 2">返回映射</NmButton>
      <NmButton
        v-if="step === 3"
        variant="primary"
        :loading="busy"
        :disabled="undecidedConflictCount > 0 || unconfirmedPasswordDiffCount > 0"
        data-test="import-commit-btn"
        @click="runCommit"
      >
        确认提交导入
      </NmButton>
      <NmButton v-if="step === 4" variant="primary" @click="open = false">完成</NmButton>
    </template>
  </NmSheet>
</template>

<style scoped>
.wiz-steps {
  list-style: none; margin: 0; padding: 0; display: grid; grid-template-columns: repeat(4, 1fr); gap: 6px;
}
.wiz-steps li {
  display: flex; align-items: center; gap: 6px; padding: 6px 8px; border-radius: 8px;
  font-size: 12px; color: var(--ink-secondary); background: var(--surface-2); border: 1px solid var(--line);
  white-space: nowrap; overflow: hidden; text-overflow: ellipsis;
}
.wiz-steps li span {
  width: 18px; height: 18px; border-radius: 50%; background: var(--line); color: var(--ink);
  display: inline-flex; align-items: center; justify-content: center; font-size: 11px; font-weight: 700; flex-shrink: 0;
}
.wiz-steps li.active { border-color: var(--accent); color: var(--accent); font-weight: 600; background: var(--accent-soft); }
.wiz-steps li.active span { background: var(--accent); color: #fff; }
.wiz-steps li.done span { background: var(--ok); color: #fff; }
@media (max-width: 680px) { .wiz-steps { grid-template-columns: repeat(2, 1fr); } }

.wiz-pane { display: flex; flex-direction: column; gap: 14px; }
.dropzone {
  border: 1.5px dashed var(--line-strong); border-radius: 12px; padding: 28px 20px; text-align: center;
  background: var(--surface-2); display: flex; flex-direction: column; align-items: center; gap: 8px;
  transition: border-color 0.15s, background 0.15s;
}
.dropzone.over { border-color: var(--accent); background: var(--accent-soft); }
.dz-ico { color: var(--accent); }
.dz-title { margin: 0; font-size: 14px; font-weight: 600; }

.wiz-alert {
  display: flex; align-items: flex-start; gap: 8px; padding: 10px 12px; border-radius: 10px; font-size: 12.5px;
}
.wiz-alert.danger { background: var(--danger-bg); border: 1px solid var(--danger-border); color: var(--danger); }
.wiz-alert.warn { background: var(--warn-bg); border: 1px solid rgba(178, 80, 0, 0.25); color: var(--warn); }
.wiz-alert-copy { display: flex; flex-direction: column; gap: 6px; align-items: flex-start; }

.wiz-alt { display: flex; align-items: center; justify-content: center; gap: 8px; font-size: 12.5px; }
.link-btn { border: none; background: none; padding: 0; color: var(--accent); cursor: pointer; font: inherit; }
.link-btn:hover { text-decoration: underline; }

.sheet-picker { max-width: 260px; }
.wiz-map-table { width: 100%; min-width: 0; }
.wiz-precheck-table { width: 100%; min-width: 760px; }
.wiz-select-cell { overflow: visible !important; }
.map-select { width: 100%; min-width: 240px; height: 28px; font-size: 12.5px; }
.pwd-mask { color: var(--ok); font-weight: 600; font-size: 12px; }
.norm-list { list-style: none; margin: 8px 0 0; padding: 0; display: flex; flex-direction: column; gap: 6px; font-size: 12.5px; }
.norm-list li { display: flex; align-items: center; justify-content: space-between; gap: 8px; flex-wrap: wrap; }
.pwd-chip { font-size: 11.5px; padding: 1px 6px; border-radius: 99px; background: rgba(36, 138, 61, 0.12); color: var(--ok); }

.stat-strip { display: grid; grid-template-columns: repeat(4, 1fr); gap: 8px; }
.stat-pill {
  padding: 10px 12px; border-radius: 10px; background: var(--surface-2); border: 1px solid var(--line);
  font-size: 12.5px; display: flex; justify-content: space-between; align-items: center;
}
.stat-pill.create strong { color: var(--ok); }
.stat-pill.update strong { color: var(--accent); }
.stat-pill.skip strong { color: var(--ink-secondary); }
.stat-pill.error strong { color: var(--danger); }

.row-dec-select { height: 26px; font-size: 12px; padding: 0 24px 0 8px; width: 100%; min-width: 152px; }
.match-select { height: 26px; font-size: 12px; padding: 0 20px 0 6px; margin-top: 2px; max-width: 240px; }
.create-mon-opt { display: inline-flex; align-items: center; gap: 6px; font-size: 12.5px; color: var(--ink-secondary); cursor: pointer; }
.err-inline { color: var(--danger); font-size: 12px; }
.act-badge { font-size: 12px; font-weight: 600; }
.act-create { color: var(--ok); }
.act-error { color: var(--danger); }
.row-note { display: flex; flex-direction: column; gap: 3px; white-space: normal; }
.pwd-confirm-chk { display: inline-flex; align-items: center; gap: 5px; font-size: 12px; color: var(--warn); font-weight: 600; cursor: pointer; }

.done-head { display: flex; align-items: center; gap: 12px; }
.done-ico { color: var(--ok); flex-shrink: 0; }
.done-head h3 { margin: 0; font-size: 16px; }
.done-head p { margin: 2px 0 0; }
.err-list { margin: 6px 0 0; padding-left: 18px; color: var(--danger); font-size: 12.5px; }
</style>
