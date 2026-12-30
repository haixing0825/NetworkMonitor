<script setup lang="ts">
import { computed, ref, watch } from "vue";
import { localV44Api } from "../../api/localV44";
import { upsertCachedLedgerAsset } from "../../composables/ledger";
import { showToast, toastError } from "../../composables/toast";
import type {
  AssetEndpoint,
  EndpointKind,
  EndpointScheme,
  LedgerAsset,
  LedgerEndpointPayload,
  LoginAdapterTemplate,
} from "../../types/v44";
import NmButton from "../ui/NmButton.vue";
import NmSheet from "../ui/NmSheet.vue";

interface EndpointDraft {
  key: string;
  endpoint_id?: string;
  label: string;
  kind: EndpointKind;
  scheme: EndpointScheme;
  host: string;
  port: number | null;
  path: string;
  username_hint: string;
  is_primary: boolean;
  allow_http_autofill: boolean;
  auto_submit: boolean;
  adapter_id: string;
  auto_submit_eligible?: boolean;
}

const props = defineProps<{
  asset: LedgerAsset | null;
  fallbackName?: string;
  fallbackAddress?: string;
}>();

const open = defineModel<boolean>("open", { default: false });
const emit = defineEmits<{ saved: [asset: LedgerAsset] }>();

const adapters = ref<LoginAdapterTemplate[]>([]);
const adaptersLoading = ref(false);
const drafts = ref<EndpointDraft[]>([]);
const saving = ref(false);
const error = ref("");
let draftSeq = 0;

const titleText = computed(() => {
  const name = props.asset?.name || props.fallbackName || "设备";
  return `登录入口配置 · ${name}`;
});

function inferKindFromScheme(scheme: string): EndpointKind {
  const s = scheme.toLowerCase();
  if (s === "ssh") return "ssh";
  if (s === "rdp") return "rdp";
  return "web";
}

function normalizeScheme(raw?: string | null, kind?: string | null): EndpointScheme {
  const s = String(raw || "").trim().toLowerCase();
  if (s === "http" || s === "https" || s === "ssh" || s === "rdp") return s;
  const k = String(kind || "").trim().toLowerCase();
  if (k === "ssh") return "ssh";
  if (k === "rdp") return "rdp";
  return "https";
}

function defaultPortForScheme(scheme: EndpointScheme): number {
  if (scheme === "http") return 80;
  if (scheme === "ssh") return 22;
  if (scheme === "rdp") return 3389;
  return 443;
}

function toDraft(ep: AssetEndpoint): EndpointDraft {
  const scheme = normalizeScheme(ep.scheme ?? ep.protocol, ep.kind);
  const kind = inferKindFromScheme(scheme);
  const parsedPort =
    ep.port !== undefined && ep.port !== null && Number.isFinite(Number(ep.port))
      ? Math.trunc(Number(ep.port))
      : null;
  return {
    key: ep.endpoint_id || `draft-${++draftSeq}`,
    endpoint_id: ep.endpoint_id ? String(ep.endpoint_id) : undefined,
    label: String(ep.label ?? ""),
    kind,
    scheme,
    host: String(ep.host ?? ""),
    port: parsedPort,
    path: String(ep.path ?? ""),
    username_hint: String(ep.username_hint ?? ""),
    is_primary: Boolean(ep.is_primary),
    allow_http_autofill: Boolean(ep.allow_http_autofill),
    auto_submit: Boolean(ep.auto_submit),
    adapter_id: ep.adapter_id ? String(ep.adapter_id) : "",
    auto_submit_eligible: ep.auto_submit_eligible,
  };
}

function createDefaultDraft(isPrimary: boolean): EndpointDraft {
  const rawAddr = String(props.asset?.mgmt_ip || props.fallbackAddress || "").trim();
  let scheme: EndpointScheme = "https";
  let host = rawAddr;
  let port: number | null = 443;
  let path = "";

  if (rawAddr.includes("://")) {
    try {
      const u = new URL(rawAddr);
      scheme = normalizeScheme(u.protocol.replace(/:$/, ""), null);
      host = u.hostname;
      port = u.port ? Number(u.port) : defaultPortForScheme(scheme);
      path = u.pathname && u.pathname !== "/" ? u.pathname : "";
    } catch {
      host = rawAddr;
    }
  } else if (/^[^:]+:\d+$/.test(rawAddr)) {
    const [h, p] = rawAddr.split(":");
    host = h;
    port = Number(p);
    if (port === 22) scheme = "ssh";
    else if (port === 3389) scheme = "rdp";
    else if (port === 80 || port === 8080) scheme = "http";
  }

  return {
    key: `draft-${++draftSeq}`,
    label: "",
    kind: inferKindFromScheme(scheme),
    scheme,
    host,
    port,
    path,
    username_hint: "",
    is_primary: isPrimary,
    allow_http_autofill: false,
    auto_submit: false,
    adapter_id: "",
  };
}

function onSchemeChange(ep: EndpointDraft, nextScheme: EndpointScheme): void {
  const prevDefault = defaultPortForScheme(ep.scheme);
  ep.scheme = nextScheme;
  ep.kind = inferKindFromScheme(nextScheme);
  if (ep.port === null || ep.port === prevDefault) {
    ep.port = defaultPortForScheme(nextScheme);
  }
  if (ep.kind !== "web") {
    ep.auto_submit = false;
    ep.allow_http_autofill = false;
    ep.adapter_id = "";
  }
}

function setPrimary(index: number): void {
  drafts.value.forEach((item, i) => {
    item.is_primary = i === index;
  });
}

function addEndpoint(): void {
  drafts.value = [...drafts.value, createDefaultDraft(drafts.value.length === 0)];
}

function removeEndpoint(index: number): void {
  if (drafts.value.length <= 1) return;
  const next = drafts.value.filter((_, i) => i !== index);
  if (next.length && !next.some((item) => item.is_primary)) {
    next[0].is_primary = true;
  }
  drafts.value = next;
}

function isGenericOrAutoAdapter(adapterId: string): boolean {
  const v = adapterId.trim().toLowerCase();
  return !v || v === "generic_password" || v === "generic_captcha";
}

function resetDrafts(): void {
  error.value = "";
  const eps = props.asset?.endpoints ?? [];
  if (eps.length > 0) {
    drafts.value = eps.map(toDraft);
    if (!drafts.value.some((d) => d.is_primary)) {
      drafts.value[0].is_primary = true;
    }
  } else {
    drafts.value = [createDefaultDraft(true)];
  }
}

async function loadAdapters(): Promise<void> {
  adaptersLoading.value = true;
  try {
    adapters.value = await localV44Api.listLoginAdapters();
  } catch {
    adapters.value = [];
  } finally {
    adaptersLoading.value = false;
  }
}

watch(
  [open, () => props.asset?.asset_id, () => props.asset?.revision],
  ([isOpen]) => {
    if (!isOpen) return;
    resetDrafts();
    void loadAdapters();
  },
  { immediate: true },
);

async function save(): Promise<void> {
  error.value = "";
  const valid = drafts.value.filter((d) => d.host.trim().length > 0);
  if (!valid.length) {
    error.value = "请至少填写一个有效管理入口主机地址";
    return;
  }
  if (!valid.some((d) => d.is_primary)) {
    valid[0].is_primary = true;
  }

  const endpointsPayload: LedgerEndpointPayload[] = valid.map((d) => {
    const isWeb = d.kind === "web";
    const adapterVal = isWeb ? (d.adapter_id.trim() || null) : null;
    return {
      ...(d.endpoint_id ? { endpoint_id: d.endpoint_id } : {}),
      label: d.label.trim(),
      kind: d.kind,
      scheme: d.scheme,
      host: d.host.trim(),
      port: d.port !== null && Number.isFinite(Number(d.port)) ? Math.trunc(Number(d.port)) : null,
      path: isWeb ? d.path.trim() : "",
      username_hint: d.username_hint.trim(),
      is_primary: Boolean(d.is_primary),
      allow_http_autofill: isWeb && d.scheme === "http" ? Boolean(d.allow_http_autofill) : false,
      auto_submit: isWeb ? Boolean(d.auto_submit) : false,
      adapter_id: adapterVal,
    };
  });

  saving.value = true;
  try {
    const saved = props.asset?.asset_id
      ? await localV44Api.patchLedgerAsset(props.asset.asset_id, {
          revision: props.asset.revision,
          endpoints: endpointsPayload,
        })
      : await localV44Api.createLedgerAsset({
          name: props.fallbackName || valid[0].host.trim(),
          mgmt_ip: valid[0].host.trim(),
          endpoints: endpointsPayload,
        });
    upsertCachedLedgerAsset(saved);
    showToast("已保存设备登录入口配置");
    emit("saved", saved);
    open.value = false;
  } catch (err) {
    error.value = err instanceof Error ? err.message : String(err);
    toastError(err, "保存登录入口配置失败");
  } finally {
    saving.value = false;
  }
}
</script>

<template>
  <NmSheet
    v-model:open="open"
    :title="titleText"
    :width="640"
    description="为设备配置 Web / SSH / RDP 管理入口、登录表单模板与首次自动提交开关。"
    data-test="ledger-asset-modal"
  >
    <form id="ledger-endpoints-form" class="ep-form" @submit.prevent="save">
      <section
        v-for="(ep, idx) in drafts"
        :key="ep.key"
        class="ep-card"
        :data-test="`endpoint-card-${idx}`"
      >
        <div class="ep-card-head">
          <div class="ep-card-title">
            <strong>入口 {{ idx + 1 }}</strong>
            <span v-if="ep.is_primary" class="ep-primary-badge">主入口</span>
            <span v-if="ep.kind === 'web' && ep.auto_submit_eligible" class="ep-eligible-badge">已放行自动提交</span>
          </div>
          <div class="ep-card-actions">
            <button
              v-if="!ep.is_primary"
              type="button"
              class="ep-link-btn"
              @click="setPrimary(idx)"
            >
              设为主入口
            </button>
            <button
              v-if="drafts.length > 1"
              type="button"
              class="ep-link-btn danger"
              @click="removeEndpoint(idx)"
            >
              移除
            </button>
          </div>
        </div>

        <div class="row2">
          <label class="field">
            <span>协议</span>
            <select
              class="apple-select"
              :value="ep.scheme"
              :data-test="`endpoint-scheme-${idx}`"
              @change="onSchemeChange(ep, ($event.target as HTMLSelectElement).value as EndpointScheme)"
            >
              <option value="https">HTTPS（Web 管理）</option>
              <option value="http">HTTP（明文 Web）</option>
              <option value="ssh">SSH 终端</option>
              <option value="rdp">RDP 远程桌面</option>
            </select>
          </label>
          <label class="field">
            <span>入口标签（可选）</span>
            <input v-model.trim="ep.label" maxlength="64" placeholder="例如：Web 控制台 / 带外管理" />
          </label>
        </div>

        <div class="row-host">
          <label class="field">
            <span>主机 / IP</span>
            <input
              v-model.trim="ep.host"
              required
              class="num"
              placeholder="例如：10.0.0.1"
              :data-test="`endpoint-host-${idx}`"
            />
          </label>
          <label class="field">
            <span>端口</span>
            <input
              v-model.number="ep.port"
              type="number"
              min="1"
              max="65535"
              class="num"
              :data-test="`endpoint-port-${idx}`"
            />
          </label>
        </div>

        <div class="row2">
          <label v-if="ep.kind === 'web'" class="field">
            <span>登录路径（可选）</span>
            <input v-model.trim="ep.path" class="num" placeholder="例如：/login" />
          </label>
          <label class="field">
            <span>默认账号提示（可选）</span>
            <input v-model.trim="ep.username_hint" maxlength="80" placeholder="例如：admin" />
          </label>
        </div>

        <template v-if="ep.kind === 'web'">
          <label class="field">
            <span>登录表单适配模板</span>
            <select
              v-model="ep.adapter_id"
              class="apple-select"
              :disabled="adaptersLoading"
              :data-test="`endpoint-adapter-${idx}`"
              data-test-role="endpoint-adapter-select"
            >
              <option value="">自动 / 通用模板（默认，仅填密不自动提交）</option>
              <option v-for="ad in adapters" :key="ad.adapter_id" :value="ad.adapter_id">
                {{ ad.vendor }}{{ ad.model_pattern ? ` · ${ad.model_pattern}` : "" }} ({{ ad.adapter_id }}){{ ad.builtin ? " · 内置" : "" }}
              </option>
            </select>
          </label>

          <label class="ep-check">
            <input
              v-model="ep.auto_submit"
              type="checkbox"
              :data-test="`endpoint-auto-submit-${idx}`"
              data-test-role="endpoint-auto-submit"
            />
            <span>仅对已验证模板启用首次自动提交（默认关闭）</span>
          </label>
          <p class="ep-help">
            默认仅自动填入账号密码、不自动点登录。勾选后仅在页面首次就绪时单次提交，遇验证码或认证失败自动停机且绝不自动切换备用槽位。
          </p>
          <p v-if="ep.auto_submit && isGenericOrAutoAdapter(ep.adapter_id)" class="ep-warn-hint">
            提示：当前为自动/通用模板，会话宿主仅对已验证非通用模板且配置明确成功信号的设备放行首次自动提交。
          </p>

          <label v-if="ep.scheme === 'http'" class="ep-check">
            <input v-model="ep.allow_http_autofill" type="checkbox" :data-test="`endpoint-allow-http-${idx}`" />
            <span>允许明文 HTTP 自动填密（存在凭据明文传输风险，默认关闭）</span>
          </label>
        </template>
      </section>

      <div>
        <NmButton size="sm" type="button" data-test="add-endpoint-btn" @click="addEndpoint">
          + 添加登录入口
        </NmButton>
      </div>
    </form>

    <p v-if="error" class="form-error" role="alert">{{ error }}</p>

    <template #footer>
      <NmButton @click="open = false">取消</NmButton>
      <NmButton variant="primary" type="submit" form="ledger-endpoints-form" :loading="saving" data-test="save-endpoints-btn">
        保存入口配置
      </NmButton>
    </template>
  </NmSheet>
</template>

<style scoped>
.ep-form {
  display: flex;
  flex-direction: column;
  gap: 14px;
}
.ep-card {
  display: flex;
  flex-direction: column;
  gap: 10px;
  padding: 14px;
  border-radius: 10px;
  border: 1px solid var(--line);
  background: var(--surface-subtle);
}
.ep-card-head {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 10px;
}
.ep-card-title {
  display: inline-flex;
  align-items: center;
  gap: 8px;
  font-size: 13.5px;
}
.ep-primary-badge {
  padding: 1px 6px;
  border-radius: 5px;
  font-size: 11px;
  font-weight: 600;
  background: var(--accent-soft);
  color: var(--accent);
}
.ep-eligible-badge {
  padding: 1px 6px;
  border-radius: 5px;
  font-size: 11px;
  font-weight: 600;
  background: color-mix(in srgb, var(--ok) 14%, transparent);
  color: var(--ok);
}
.ep-card-actions {
  display: inline-flex;
  align-items: center;
  gap: 10px;
}
.ep-link-btn {
  border: none;
  background: transparent;
  padding: 0;
  color: var(--accent);
  font-size: 12.5px;
  cursor: pointer;
}
.ep-link-btn.danger {
  color: var(--danger);
}
.row-host {
  display: grid;
  grid-template-columns: 1fr 120px;
  gap: 10px;
}
.ep-check {
  display: inline-flex;
  align-items: center;
  gap: 8px;
  font-size: 13px;
  color: var(--ink);
  cursor: pointer;
}
.ep-help {
  margin: -4px 0 0;
  font-size: 12px;
  color: var(--ink-secondary);
  line-height: 1.45;
}
.ep-warn-hint {
  margin: -2px 0 0;
  font-size: 12px;
  color: var(--warn);
  line-height: 1.45;
}
</style>
