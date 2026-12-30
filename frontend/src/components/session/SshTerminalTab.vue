<script setup lang="ts">
import { computed, nextTick, onBeforeUnmount, onMounted, ref, watch } from "vue";
import { Terminal as XTerm } from "@xterm/xterm";
import { FitAddon } from "@xterm/addon-fit";
import "@xterm/xterm/css/xterm.css";
import {
  AlertTriangle,
  ExternalLink,
  KeyRound,
  RotateCw,
  ShieldAlert,
  ShieldCheck,
  Terminal,
} from "lucide-vue-next";
import { localV44Api } from "../../api/localV44";
import { sessionHostApi } from "../../api/sessionHost";
import { useSessions, type SessionTab } from "../../composables/sessions";
import { showToast, toastError } from "../../composables/toast";
import type { SshSessionResponse } from "../../types/v44";
import CredentialPanel from "../vault/CredentialPanel.vue";
import NmButton from "../ui/NmButton.vue";

const props = defineProps<{ tab: SessionTab }>();

const sessions = useSessions();
const termHostRef = ref<HTMLDivElement | null>(null);
const connecting = ref(false);
const trusting = ref(false);
const sshResponse = ref<SshSessionResponse | null>(props.tab.sshState ?? null);
const errorText = ref("");
const wsConnected = ref(false);
const vaultLockedClosed = ref(false);
const normalEnded = ref(false);

let terminal: XTerm | null = null;
let fitAddon: FitAddon | null = null;
let ws: WebSocket | null = null;
let resizeObserver: ResizeObserver | null = null;
const utf8Encoder = typeof TextEncoder !== "undefined" ? new TextEncoder() : null;

const altSlot = computed<"A" | "B">(() => (props.tab.activeSlot === "A" ? "B" : "A"));

const statusBadge = computed(() => {
  const st = props.tab.status;
  const connected = wsConnected.value;
  const isConnecting = connecting.value;
  const lockedClosed = vaultLockedClosed.value;
  const endedNormally = normalEnded.value;
  if (isConnecting) return { text: "连接中…", cls: "sb-info" };
  if (lockedClosed) return { text: "保险箱已锁定", cls: "sb-warn" };
  if (endedNormally) return { text: "已正常结束", cls: "sb-muted" };
  if (st === "ready" && connected) return { text: "已连接", cls: "sb-ok" };
  if (st === "connecting") return { text: "连接中…", cls: "sb-info" };
  if (st === "tofu") return { text: "等待确认主机密钥", cls: "sb-warn" };
  if (st === "auth_failed") return { text: "认证失败（已停机）", cls: "sb-danger" };
  if (st === "error") return { text: "连接异常", cls: "sb-danger" };
  return { text: "已断开", cls: "sb-muted" };
});

function teardownSocket(): void {
  if (ws) {
    try {
      ws.onopen = null;
      ws.onmessage = null;
      ws.onerror = null;
      ws.onclose = null;
      ws.close();
    } catch {
      // ignore
    }
    ws = null;
  }
  wsConnected.value = false;
}

function sendResize(): void {
  if (!terminal || !ws || ws.readyState !== WebSocket.OPEN) return;
  try {
    ws.send(JSON.stringify({ type: "resize", cols: terminal.cols, rows: terminal.rows }));
  } catch {
    // ignore
  }
}

function fitTerminal(): { cols: number; rows: number } {
  try {
    fitAddon?.fit();
  } catch {
    // jsdom / hidden container fallback
  }
  const cols = terminal?.cols && terminal.cols > 0 ? terminal.cols : 100;
  const rows = terminal?.rows && terminal.rows > 0 ? terminal.rows : 30;
  return { cols, rows };
}

function initXterm(): void {
  if (terminal || !termHostRef.value) return;
  try {
    terminal = new XTerm({
      cursorBlink: true,
      fontSize: 13.5,
      fontFamily: '"Cascadia Mono", "JetBrains Mono", "SF Mono", Consolas, monospace',
      theme: {
        background: "#0D1117",
        foreground: "#E6EDF3",
        cursor: "#2997FF",
        selectionBackground: "rgba(41, 151, 255, 0.35)",
      },
      scrollback: 5000,
    });
    fitAddon = new FitAddon();
    terminal.loadAddon(fitAddon);
    terminal.open(termHostRef.value);
    fitTerminal();
    terminal.onData((data) => {
      if (ws && ws.readyState === WebSocket.OPEN) {
        ws.send(utf8Encoder ? utf8Encoder.encode(data) : data);
      }
    });
  } catch {
    // Graceful fallback in jsdom where canvas/terminal measurements are stubbed.
    terminal = null;
    fitAddon = null;
  }
}

async function connectWebSocket(res: SshSessionResponse): Promise<void> {
  teardownSocket();
  vaultLockedClosed.value = false;
  normalEnded.value = false;
  if (!res.ws_path || !res.ws_ticket) {
    props.tab.status = "ready";
    return;
  }
  try {
    const wsBase = await sessionHostApi.getHostWsBase();
    const sep = res.ws_path.includes("?") ? "&" : "?";
    const fullUrl = `${wsBase}${res.ws_path}${sep}ticket=${encodeURIComponent(res.ws_ticket)}`;
    ws = new WebSocket(fullUrl);
    ws.binaryType = "arraybuffer";
    ws.onopen = () => {
      wsConnected.value = true;
      props.tab.status = "ready";
      const { cols, rows } = fitTerminal();
      try {
        ws?.send(JSON.stringify({ type: "resize", cols, rows }));
      } catch {
        // ignore
      }
      terminal?.focus();
    };
    ws.onmessage = (event) => {
      const payload = event.data;
      if (typeof payload === "string") {
        if (payload.startsWith("{")) {
          try {
            const ctrl = JSON.parse(payload) as { type?: string };
            if (ctrl && ctrl.type === "pong") return;
          } catch {
            // Not a control frame; write as terminal output
          }
        }
        terminal?.write(payload);
      } else if (payload instanceof ArrayBuffer) {
        terminal?.write(new Uint8Array(payload));
      } else if (ArrayBuffer.isView(payload)) {
        terminal?.write(new Uint8Array(payload.buffer, payload.byteOffset, payload.byteLength));
      } else if (typeof Blob !== "undefined" && payload instanceof Blob) {
        if (typeof payload.arrayBuffer === "function") {
          void payload.arrayBuffer().then((buf) => {
            terminal?.write(new Uint8Array(buf));
          });
        } else if (typeof FileReader !== "undefined") {
          const reader = new FileReader();
          reader.onload = () => {
            if (reader.result instanceof ArrayBuffer) {
              terminal?.write(new Uint8Array(reader.result));
            }
          };
          reader.readAsArrayBuffer(payload);
        }
      }
    };
    ws.onerror = () => {
      errorText.value = "终端 WebSocket 连接出现异常";
      props.tab.status = "error";
    };
    ws.onclose = (event) => {
      wsConnected.value = false;
      const code = typeof event?.code === "number" ? event.code : 0;
      if (code === 4423) {
        vaultLockedClosed.value = true;
        props.tab.status = "closed";
        errorText.value = "保险箱已锁定，SSH 会话已安全断开，请重新解锁保险箱后再连接";
        terminal?.writeln("\r\n\x1b[33m[保险箱已锁定，SSH 会话已安全断开，请重新解锁保险箱后再连接]\x1b[0m");
        return;
      }
      if (code === 1000) {
        normalEnded.value = true;
        props.tab.status = "closed";
        terminal?.writeln("\r\n\x1b[32m[SSH 会话已正常结束]\x1b[0m");
        return;
      }
      if (props.tab.status === "ready") {
        props.tab.status = "closed";
        terminal?.writeln("\r\n\x1b[33m[会话已断开]\x1b[0m");
      }
    };
  } catch (err) {
    errorText.value = err instanceof Error ? err.message : "无法建立 SSH 终端 WebSocket 通道";
    props.tab.status = "error";
  }
}

async function applySshResponse(res: SshSessionResponse): Promise<void> {
  sshResponse.value = res;
  props.tab.sshState = res;
  props.tab.sshSessionId = res.ssh_session_id;
  errorText.value = "";
  vaultLockedClosed.value = false;
  normalEnded.value = false;

  if (res.auth_slot_used === "A" || res.auth_slot_used === "B") {
    props.tab.activeSlot = res.auth_slot_used;
  }

  if (res.status === "ready") {
    props.tab.status = "ready";
    await connectWebSocket(res);
    return;
  }
  if (res.status === "host_key_untrusted" || res.status === "host_key_changed") {
    props.tab.status = "tofu";
    return;
  }
  if (res.status === "auth_failed") {
    props.tab.status = "auth_failed";
    errorText.value = res.message || "SSH 认证失败，已停止自动重试防止账号锁定";
    return;
  }
  props.tab.status = "error";
  errorText.value = res.message || "SSH 会话建立失败";
}

async function startSession(slot: "A" | "B" | "key" = props.tab.activeSlot): Promise<void> {
  if (connecting.value) return;
  connecting.value = true;
  errorText.value = "";
  vaultLockedClosed.value = false;
  normalEnded.value = false;
  props.tab.status = "connecting";
  teardownSocket();

  if (props.tab.sshSessionId) {
    await sessionHostApi.deleteSshSession(props.tab.sshSessionId).catch(() => undefined);
    props.tab.sshSessionId = undefined;
  }

  const { cols, rows } = fitTerminal();
  try {
    const res = await sessionHostApi.createSshSession({
      asset_id: props.tab.assetId,
      endpoint_id: props.tab.endpointId,
      host: props.tab.host,
      port: props.tab.port,
      username: props.tab.username,
      auth_slot: slot,
      cols,
      rows,
    });
    await applySshResponse(res);
  } catch (err) {
    props.tab.status = "error";
    errorText.value = err instanceof Error ? err.message : "建立内置 SSH 会话失败";
    toastError(err, "建立内置 SSH 会话失败");
  } finally {
    connecting.value = false;
  }
}

async function trustHostKey(acceptChange: boolean): Promise<void> {
  const sid = sshResponse.value?.ssh_session_id || props.tab.sshSessionId;
  const fp = sshResponse.value?.host_key_fingerprint || "";
  if (!sid || !fp || trusting.value) return;
  trusting.value = true;
  try {
    const res = await sessionHostApi.trustSshHostKey(sid, {
      fingerprint: fp,
      accept_change: acceptChange,
    });
    showToast(acceptChange ? "已确认更新 SSH 主机密钥指纹" : "已信任并保存 SSH 主机密钥");
    await applySshResponse(res);
  } catch (err) {
    toastError(err, "信任 SSH 主机密钥失败");
  } finally {
    trusting.value = false;
  }
}

function rejectHostKey(): void {
  void sessions.closeTab(props.tab.id);
}

async function openExternalTerminal(): Promise<void> {
  try {
    const res = await localV44Api.openLauncher({
      endpoint_id: props.tab.endpointId,
      asset_id: props.tab.assetId,
      mode: "external",
    });
    showToast(res.message || `已唤起外部终端连接「${props.tab.title}」`);
  } catch (err) {
    toastError(err, "唤起外部终端失败");
  }
}

watch(() => sessions.credDockOpen.value, () => {
  void nextTick(() => {
    fitTerminal();
    sendResize();
  });
});

watch(() => sessions.deviceTreeCollapsed.value, () => {
  void nextTick(() => {
    fitTerminal();
    sendResize();
  });
});

onMounted(() => {
  initXterm();
  if (typeof ResizeObserver !== "undefined" && termHostRef.value) {
    resizeObserver = new ResizeObserver(() => {
      fitTerminal();
      sendResize();
    });
    resizeObserver.observe(termHostRef.value);
  }
  void startSession(props.tab.activeSlot);
});

onBeforeUnmount(() => {
  resizeObserver?.disconnect();
  resizeObserver = null;
  teardownSocket();
  try {
    terminal?.dispose();
  } catch {
    // ignore
  }
  terminal = null;
  fitAddon = null;
});
</script>

<template>
  <div class="ssh-workspace" data-test="ssh-terminal-tab">
    <!-- 40px SSH Toolbar -->
    <div class="ssh-toolbar" data-test="ssh-toolbar">
      <div class="st-left">
        <span class="ssh-chip">
          <Terminal :size="13" aria-hidden="true" />
          <span>SSH</span>
        </span>
        <strong class="ssh-title">{{ tab.title }}</strong>
        <span class="ssh-addr num">{{ tab.username ? `${tab.username}@` : "" }}{{ tab.host }}:{{ tab.port }}</span>
        <span class="ssh-status-badge" :class="statusBadge.cls" data-test="ssh-status-badge">{{ statusBadge.text }}</span>
      </div>

      <div class="st-right">
        <NmButton size="sm" :loading="connecting" data-test="ssh-reconnect-btn" @click="startSession(tab.activeSlot)">
          <RotateCw :size="13" aria-hidden="true" />
          <span>重连</span>
        </NmButton>
        <NmButton size="sm" data-test="ssh-external-btn" @click="openExternalTerminal">
          <ExternalLink :size="13" aria-hidden="true" />
          <span>改用外部终端</span>
        </NmButton>
        <NmButton
          size="sm"
          :aria-pressed="sessions.credDockOpen.value"
          data-test="ssh-cred-dock-btn"
          @click="sessions.toggleCredDock()"
        >
          <KeyRound :size="13" aria-hidden="true" />
          <span>双密码</span>
        </NmButton>
      </div>
    </div>

    <!-- Auth Failed Anti-Lockout Banner -->
    <div
      v-if="sshResponse?.status === 'auth_failed'"
      class="ssh-alert-bar danger"
      role="alert"
      data-test="ssh-auth-failed"
    >
      <div class="sab-copy">
        <ShieldAlert :size="15" aria-hidden="true" />
        <span>{{ errorText || "SSH 认证失败，已停止自动重试防止设备账号被锁定" }}</span>
      </div>
      <div class="sab-actions">
        <NmButton
          size="sm"
          variant="primary"
          data-test="ssh-retry-alt-slot"
          @click="startSession(altSlot)"
        >
          切换备用密码（槽位 {{ altSlot }}）重连
        </NmButton>
        <NmButton size="sm" data-test="ssh-fallback-external" @click="openExternalTerminal">
          改用外部终端
        </NmButton>
        <NmButton size="sm" variant="quiet" @click="sessions.toggleCredDock(true)">查看双密码</NmButton>
      </div>
    </div>

    <!-- Vault Locked (WS 4423) Safe Disconnect Banner -->
    <div
      v-else-if="vaultLockedClosed"
      class="ssh-alert-bar warn"
      role="alert"
      data-test="ssh-vault-locked-banner"
    >
      <div class="sab-copy">
        <AlertTriangle :size="15" aria-hidden="true" />
        <span>保险箱已锁定，SSH 会话已安全断开，请重新解锁保险箱后再连接</span>
      </div>
      <div class="sab-actions">
        <NmButton size="sm" variant="primary" data-test="ssh-unlock-vault-btn" @click="sessions.toggleCredDock(true)">
          解锁保险箱
        </NmButton>
        <NmButton size="sm" data-test="ssh-reconnect-after-unlock-btn" @click="startSession(tab.activeSlot)">
          重新连接
        </NmButton>
      </div>
    </div>

    <!-- Generic error bar -->
    <div v-else-if="errorText" class="ssh-alert-bar warn" role="alert" data-test="ssh-error-bar">
      <div class="sab-copy">
        <AlertTriangle :size="15" aria-hidden="true" />
        <span>{{ errorText }}</span>
      </div>
      <div class="sab-actions">
        <NmButton size="sm" @click="startSession(tab.activeSlot)">重试连接</NmButton>
        <NmButton size="sm" @click="openExternalTerminal">改用外部终端</NmButton>
      </div>
    </div>

    <!-- Main Terminal Body + Optional 360px Right Squeeze CredentialPanel Dock -->
    <div class="ssh-stage-row">
      <div class="ssh-term-container">
        <div ref="termHostRef" class="xterm-mount" data-test="xterm-mount" />

        <!-- TOFU First-Connect Host Key Confirmation Modal -->
        <div
          v-if="sshResponse?.status === 'host_key_untrusted'"
          class="tofu-overlay"
          role="dialog"
          aria-modal="true"
          aria-label="首次连接 SSH 主机密钥确认"
          data-test="ssh-tofu-first"
        >
          <div class="tofu-card">
            <div class="tofu-head">
              <ShieldCheck :size="20" class="tofu-ico warn" aria-hidden="true" />
              <div>
                <h3>首次连接此 SSH 设备，请核对主机密钥指纹</h3>
                <p class="muted-text num">{{ tab.host }}:{{ tab.port }} · {{ sshResponse.host_key_type || "SSH Host Key" }}</p>
              </div>
            </div>
            <div class="tofu-fp-box num" data-test="ssh-tofu-fingerprint">
              {{ sshResponse.host_key_fingerprint || "未知指纹" }}
            </div>
            <p class="tofu-desc">确认指纹与设备侧一致后点击信任，后续连接将自动校验主机密钥防止中间人攻击。</p>
            <div class="tofu-actions">
              <NmButton data-test="ssh-tofu-cancel" @click="rejectHostKey">取消并关闭</NmButton>
              <NmButton variant="primary" :loading="trusting" data-test="ssh-tofu-trust" @click="trustHostKey(false)">
                信任主机密钥并连接
              </NmButton>
            </div>
          </div>
        </div>

        <!-- TOFU Host Key Changed High-Severity Red Blocking Alert -->
        <div
          v-else-if="sshResponse?.status === 'host_key_changed'"
          class="tofu-overlay danger"
          role="alertdialog"
          aria-modal="true"
          aria-label="SSH 主机密钥变更高危警告"
          data-test="ssh-tofu-changed"
        >
          <div class="tofu-card danger-card">
            <div class="tofu-head">
              <ShieldAlert :size="22" class="tofu-ico danger" aria-hidden="true" />
              <div>
                <h3>高危警告：SSH 主机密钥指纹已发生变更！</h3>
                <p class="tofu-danger-sub num">{{ tab.host }}:{{ tab.port }} · 已阻断连接以防中间人攻击</p>
              </div>
            </div>
            <div class="tofu-diff-grid">
              <div>
                <span class="diff-label">已记录原指纹</span>
                <div class="tofu-fp-box num">{{ sshResponse.expected_fingerprint || "未知" }}</div>
              </div>
              <div>
                <span class="diff-label danger-text">当前返回新指纹</span>
                <div class="tofu-fp-box danger-fp num">{{ sshResponse.host_key_fingerprint || "未知" }}</div>
              </div>
            </div>
            <p class="tofu-desc">除非您明确知道该设备刚刚更换硬件或重装了系统，否则请立即断开连接并核查网络路径。</p>
            <div class="tofu-actions">
              <NmButton variant="danger" data-test="ssh-tofu-reject-changed" @click="rejectHostKey">
                断开连接（推荐）
              </NmButton>
              <NmButton :loading="trusting" data-test="ssh-tofu-accept-changed" @click="trustHostKey(true)">
                确认已重装，信任新指纹
              </NmButton>
            </div>
          </div>
        </div>
      </div>

      <!-- Right 360px Squeeze CredentialPanel Dock -->
      <CredentialPanel
        v-model:open="sessions.credDockOpen.value"
        :asset-id="tab.assetId"
        :asset-name="tab.title"
      />
    </div>

    <!-- Gentle Idle-Lock Notice Status Strip (M2) -->
    <footer class="ssh-status-bar" data-test="ssh-status-bar">
      <span class="ssb-notice" data-test="ssh-idle-lock-notice">
        注：10 分钟无键盘输入将自动锁定保险箱并断开会话
      </span>
      <span class="ssb-meta num">凭据槽位 {{ tab.activeSlot }}</span>
    </footer>
  </div>
</template>

<style scoped>
.ssh-workspace {
  flex: 1;
  min-width: 0;
  min-height: 0;
  display: flex;
  flex-direction: column;
  background: #0D1117;
  overflow: hidden;
}

.ssh-toolbar {
  height: 40px;
  min-height: 40px;
  max-height: 40px;
  flex-shrink: 0;
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 10px;
  padding: 0 12px;
  background: var(--surface);
  border-bottom: 1px solid var(--line);
}

.st-left, .st-right {
  display: inline-flex;
  align-items: center;
  gap: 8px;
  min-width: 0;
}
.st-right { flex-shrink: 0; }

.ssh-chip {
  display: inline-flex;
  align-items: center;
  gap: 4px;
  padding: 2px 7px;
  border-radius: 5px;
  background: #1B6EF3;
  color: #fff;
  font-size: 11.5px;
  font-weight: 600;
  flex-shrink: 0;
}

.ssh-title {
  font-size: 13px;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}

.ssh-addr {
  font-size: 12px;
  color: var(--ink-secondary);
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}

.ssh-status-badge {
  padding: 1px 7px;
  border-radius: 99px;
  font-size: 11.5px;
  font-weight: 600;
  white-space: nowrap;
  flex-shrink: 0;
}
.sb-ok { background: rgba(36, 138, 61, 0.12); color: var(--ok); }
.sb-info { background: var(--accent-soft); color: var(--accent); }
.sb-warn { background: var(--warn-bg); color: var(--warn); }
.sb-danger { background: var(--danger-bg); color: var(--danger); }
.sb-muted { background: var(--surface-2); color: var(--ink-secondary); }

.ssh-alert-bar {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 10px;
  padding: 6px 12px;
  font-size: 12.5px;
  flex-wrap: wrap;
  flex-shrink: 0;
}
.ssh-alert-bar.danger {
  background: #FFF0F0;
  color: #B40014;
  border-bottom: 1px solid rgba(215, 0, 21, 0.25);
}
.ssh-alert-bar.warn {
  background: #FFF8E6;
  color: #8A4B00;
  border-bottom: 1px solid rgba(178, 80, 0, 0.22);
}
.sab-copy, .sab-actions {
  display: inline-flex;
  align-items: center;
  gap: 7px;
  flex-wrap: wrap;
}

.ssh-stage-row {
  flex: 1;
  min-width: 0;
  min-height: 0;
  display: flex;
  overflow: hidden;
}

.ssh-term-container {
  flex: 1;
  min-width: 0;
  min-height: 0;
  position: relative;
  background: #0D1117;
  padding: 8px 10px;
  overflow: hidden;
}

.xterm-mount {
  width: 100%;
  height: 100%;
}

.tofu-overlay {
  position: absolute;
  inset: 0;
  z-index: 20;
  background: rgba(9, 13, 22, 0.82);
  display: flex;
  align-items: center;
  justify-content: center;
  padding: 16px;
}
.tofu-overlay.danger {
  background: rgba(58, 8, 14, 0.86);
}

.tofu-card {
  width: min(520px, 100%);
  max-height: 100%;
  overflow-y: auto;
  background: var(--surface);
  color: var(--ink);
  border-radius: 12px;
  border: 1px solid var(--line-strong);
  padding: 18px 20px;
  box-shadow: 0 20px 48px rgba(0, 0, 0, 0.36);
}
.danger-card {
  border: 2px solid var(--danger);
}

.tofu-head {
  display: flex;
  align-items: flex-start;
  gap: 10px;
  margin-bottom: 12px;
}
.tofu-head h3 {
  margin: 0;
  font-size: 15px;
  font-weight: 700;
}
.tofu-head p {
  margin: 3px 0 0;
  font-size: 12px;
}
.tofu-danger-sub {
  color: var(--danger);
  font-weight: 600;
}
.tofu-ico.warn { color: var(--warn); flex-shrink: 0; }
.tofu-ico.danger { color: var(--danger); flex-shrink: 0; }

.tofu-diff-grid {
  display: flex;
  flex-direction: column;
  gap: 8px;
  margin-bottom: 10px;
}
.diff-label {
  display: block;
  font-size: 12px;
  color: var(--ink-secondary);
  margin-bottom: 3px;
}
.danger-text {
  color: var(--danger);
  font-weight: 600;
}

.tofu-fp-box {
  padding: 9px 11px;
  border-radius: 8px;
  background: var(--surface-2);
  border: 1px solid var(--line-strong);
  color: var(--ink);
  font-size: 12px;
  font-weight: 500;
  word-break: break-all;
}
.danger-fp {
  background: var(--danger-bg);
  border-color: var(--danger-border);
  color: #A8071A;
  font-weight: 600;
}
:global(.theme-dark) .tofu-danger-sub,
:global([data-theme="dark"]) .tofu-danger-sub,
:global(.theme-dark) .danger-text,
:global([data-theme="dark"]) .danger-text {
  color: #FF8A80;
}
:global(.theme-dark) .danger-fp,
:global([data-theme="dark"]) .danger-fp {
  background: rgba(255, 69, 58, 0.18);
  border-color: rgba(255, 105, 97, 0.55);
  color: #FFD0CC;
}

.tofu-desc {
  margin: 10px 0 16px;
  font-size: 12.5px;
  color: var(--ink-secondary);
}

.tofu-actions {
  display: flex;
  justify-content: flex-end;
  gap: 8px;
  flex-wrap: wrap;
}

.ssh-status-bar {
  height: 26px;
  min-height: 26px;
  flex-shrink: 0;
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 12px;
  padding: 0 12px;
  background: var(--surface);
  border-top: 1px solid var(--line);
  font-size: 11.5px;
  color: var(--ink-secondary);
}

.ssb-notice {
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}

.ssb-meta {
  flex-shrink: 0;
  color: var(--ink-muted, var(--ink-secondary));
}
</style>
