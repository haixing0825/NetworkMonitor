<script setup lang="ts">
import { computed, inject, nextTick, onBeforeUnmount, onMounted, ref, watch } from "vue";
import { routerKey } from "vue-router";
import { ExternalLink, KeyRound, Search } from "lucide-vue-next";
import { isReadonlyMode } from "../../api/client";
import { useLedgerAssets } from "../../composables/ledger";
import { useOverlayRegistration } from "../../composables/overlayBus";
import { useMonitorStore } from "../../stores/monitor";
import { buildAssetSearchIndex, filterIndexedAssets, loginActionLabel, mergeTargetsAndLedger } from "../../utils/assetIndex";
import { launchExternalClient } from "../../utils/launcher";
import { targetDisplayName, uiStatus } from "../../utils/status";
import DeviceTypeIcon from "../targets/DeviceTypeIcon.vue";

const open = defineModel<boolean>("open", { default: false });
useOverlayRegistration(open, "quick-search");
const readonly = isReadonlyMode();
const store = useMonitorStore();
const ledger = useLedgerAssets();
const router = inject(routerKey, null);

const query = ref("");
const activeIdx = ref(0);
const inputEl = ref<HTMLInputElement | null>(null);

const indexed = computed(() =>
  buildAssetSearchIndex(mergeTargetsAndLedger(store.targets, readonly ? [] : ledger.assets.value, new Set())),
);

const results = computed(() =>
  filterIndexedAssets(indexed.value, { keyword: query.value }).slice(0, 12),
);

watch(results, () => {
  activeIdx.value = 0;
});

watch(open, async (isOpen) => {
  if (isOpen) {
    query.value = "";
    activeIdx.value = 0;
    if (!readonly) {
      void ledger.loadAll({ force: true });
    }
    await nextTick();
    inputEl.value?.focus();
  }
});

function close(): void {
  open.value = false;
}

async function launchSelected(idx = activeIdx.value, mode?: "auto" | "external"): Promise<void> {
  const asset = results.value[idx];
  if (!asset) return;
  close();
  const st = uiStatus(asset.target);
  await launchExternalClient({
    asset_id: asset.assetId,
    endpoint_id: asset.endpointId || undefined,
    check_id: asset.target.check_id || undefined,
    target_key: asset.rowKey.startsWith("ledger|") ? undefined : asset.target.key,
    address: asset.managementAddress || asset.target.address,
    protocol: asset.protocol,
    deviceType: asset.deviceType,
    offline: st === "down" || st === "unknown" || st === "suppressed",
    deviceName: targetDisplayName(asset.target),
    ...(mode ? { mode } : {}),
  });
}

function openCredsSelected(idx = activeIdx.value): void {
  const asset = results.value[idx];
  if (!asset) return;
  close();
  void router?.push({ path: "/targets", query: { credential: asset.assetId } });
}

function onModalKeydown(e: KeyboardEvent): void {
  if (e.key === "Escape") {
    e.preventDefault();
    close();
    return;
  }
  if (!results.value.length) return;
  if (e.key === "ArrowDown") {
    e.preventDefault();
    activeIdx.value = (activeIdx.value + 1) % results.value.length;
  } else if (e.key === "ArrowUp") {
    e.preventDefault();
    activeIdx.value = (activeIdx.value - 1 + results.value.length) % results.value.length;
  } else if (e.key === "Enter") {
    e.preventDefault();
    if (e.shiftKey) openCredsSelected();
    else void launchSelected();
  }
}

function onGlobalKeydown(e: KeyboardEvent): void {
  if (readonly) return;
  if ((e.ctrlKey || e.metaKey) && e.key.toLowerCase() === "k") {
    e.preventDefault();
    open.value = !open.value;
  }
}

onMounted(() => {
  if (typeof window !== "undefined") {
    window.addEventListener("keydown", onGlobalKeydown);
  }
});
onBeforeUnmount(() => {
  if (typeof window !== "undefined") {
    window.removeEventListener("keydown", onGlobalKeydown);
  }
});
</script>

<template>
  <Teleport to="body">
    <div
      v-if="!readonly && open"
      class="qs-backdrop"
      role="dialog"
      aria-modal="true"
      aria-label="快捷搜索设备"
      data-test="quick-search-modal"
      @click.self="close"
      @keydown="onModalKeydown"
    >
      <div class="qs-dialog">
        <div class="qs-input-row">
          <Search :size="16" class="qs-ico" aria-hidden="true" />
          <input
            ref="inputEl"
            v-model="query"
            type="search"
            class="qs-input"
            placeholder="输入设备名称、IP、分组或设备类型…（回车一键登录，Shift+回车打开双密码）"
            aria-label="快捷搜索设备"
            data-test="quick-search-input"
          />
          <kbd class="qs-kbd">ESC</kbd>
        </div>

        <div class="qs-list" role="listbox">
          <p v-if="!results.length && ledger.loading.value" class="qs-empty muted-text">正在加载台账资产…</p>
          <p v-else-if="!results.length" class="qs-empty muted-text">没有匹配的设备资产</p>
          <div
            v-for="(asset, idx) in results"
            :key="asset.rowKey"
            class="qs-item"
            :class="{ active: idx === activeIdx }"
            role="option"
            :aria-selected="idx === activeIdx"
            @mouseenter="activeIdx = idx"
            @click="launchSelected(idx)"
          >
            <DeviceTypeIcon :kind="asset.deviceType" variant="icon" />
            <div class="qs-item-main">
              <div class="qs-item-top">
                <strong class="cell-ellipsis">{{ targetDisplayName(asset.target) }}</strong>
                <span class="proto-chip">{{ asset.protocol }}</span>
                <span v-if="asset.target.group" class="muted-text cell-ellipsis">{{ asset.target.group }}</span>
              </div>
              <span class="num muted-text cell-ellipsis">{{ asset.managementAddress }} · {{ asset.deviceTypeLabel }}</span>
            </div>
            <div class="qs-item-actions" @click.stop>
              <button
                type="button"
                class="qs-act-btn"
                title="一键登录（Enter）"
                data-test="qs-launch-btn"
                @click="launchSelected(idx)"
              >
                <ExternalLink :size="13" aria-hidden="true" />
                <span>{{ loginActionLabel(asset.protocol) }}</span>
              </button>
              <button
                type="button"
                class="qs-act-btn quiet"
                title="使用系统外部客户端打开"
                data-test="qs-external-btn"
                @click="launchSelected(idx, 'external')"
              >
                <span>外部</span>
              </button>
              <button
                type="button"
                class="qs-act-btn quiet"
                title="打开双密码抽屉（Shift+Enter）"
                data-test="qs-cred-btn"
                @click="openCredsSelected(idx)"
              >
                <KeyRound :size="13" aria-hidden="true" />
                <span>凭据</span>
              </button>
            </div>
          </div>
        </div>

        <footer class="qs-footer muted-text">
          <span><kbd>↑</kbd><kbd>↓</kbd> 选择</span>
          <span><kbd>Enter</kbd> 一键登录</span>
          <span><kbd>Shift</kbd>+<kbd>Enter</kbd> 双密码抽屉</span>
        </footer>
      </div>
    </div>
  </Teleport>
</template>

<style scoped>
.qs-backdrop {
  position: fixed; inset: 0; z-index: 90; background: rgba(0, 0, 0, 0.28);
  display: flex; align-items: flex-start; justify-content: center; padding: min(10vh, 72px) 12px 16px;
}
.qs-dialog {
  width: min(580px, calc(100vw - 24px));
  max-height: min(520px, calc(100vh - 48px));
  background: var(--surface);
  color: var(--ink);
  border: 1px solid var(--line-strong);
  border-radius: 14px;
  box-shadow: 0 20px 54px rgba(0, 0, 0, 0.24);
  display: flex;
  flex-direction: column;
  overflow: hidden;
}
.qs-input-row {
  display: flex; align-items: center; gap: 10px; padding: 12px 14px;
  border-bottom: 1px solid var(--line); flex-shrink: 0;
}
.qs-ico { color: var(--ink-secondary); flex-shrink: 0; }
.qs-input {
  flex: 1; min-width: 0; border: none; background: transparent; color: var(--ink);
  font: 14px var(--font-ui); outline: none;
}
.qs-kbd, .qs-footer kbd {
  padding: 1px 6px; border-radius: 5px; border: 1px solid var(--line-strong);
  background: var(--surface-2); font: 11px var(--font-num); color: var(--ink-secondary);
}
.qs-list { flex: 1; overflow-y: auto; padding: 6px; display: flex; flex-direction: column; gap: 3px; }
.qs-empty { text-align: center; padding: 26px 12px; margin: 0; }
.qs-item {
  display: flex; align-items: center; gap: 10px; padding: 8px 10px; border-radius: 9px;
  cursor: pointer; transition: background 0.1s; min-width: 0;
}
.qs-item.active, .qs-item:hover { background: var(--accent-soft); }
.qs-item-main { flex: 1; min-width: 0; display: flex; flex-direction: column; gap: 2px; font-size: 13px; }
.qs-item-top { display: flex; align-items: center; gap: 6px; min-width: 0; }
.qs-item-actions { display: flex; align-items: center; gap: 5px; flex-shrink: 0; }
.qs-act-btn {
  display: inline-flex; align-items: center; gap: 4px; padding: 4px 8px; border-radius: 6px;
  border: 1px solid var(--accent); background: var(--accent); color: #fff; font: 12px var(--font-ui); cursor: pointer;
}
.qs-act-btn.quiet {
  border-color: var(--line-strong); background: var(--surface); color: var(--ink);
}
.qs-act-btn.quiet:hover { border-color: var(--accent); color: var(--accent); }
.qs-footer {
  display: flex; align-items: center; gap: 14px; padding: 8px 14px; border-top: 1px solid var(--line);
  background: var(--surface-subtle); font-size: 12px; flex-wrap: wrap; flex-shrink: 0;
}
</style>
