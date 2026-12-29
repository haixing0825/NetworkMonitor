<script setup lang="ts">
import { computed, onBeforeUnmount, onMounted, ref } from "vue";
import { RouterView, useRoute, useRouter } from "vue-router";
import SidebarNav from "./components/layout/SidebarNav.vue";
import SentinelTopbar from "./components/layout/SentinelTopbar.vue";
import StateBanner from "./components/layout/StateBanner.vue";
import QuickSearchModal from "./components/layout/QuickSearchModal.vue";
import NmToast from "./components/ui/NmToast.vue";
import { useLedgerAssets } from "./composables/ledger";
import { useMonitorStore } from "./stores/monitor";
import { isReadonlyMode } from "./api/client";

const store = useMonitorStore();
const ledger = useLedgerAssets();
const route = useRoute();
const router = useRouter();
const readonly = isReadonlyMode();
const quickSearchOpen = ref(false);
const immersive = computed(() => Boolean(route.meta.immersive));

// F11 enters the NOC wall, Esc leaves it (spec §7.7).
// Inside the wall F11 toggles real fullscreen; the LAN read-only wall has no way back (spec §7.7).
function onKey(event: KeyboardEvent): void {
  if (event.key === "F11") {
    event.preventDefault();
    if (!immersive.value) void router.push("/noc");
    else if (document.fullscreenElement) void document.exitFullscreen();
    else void document.documentElement.requestFullscreen?.().catch(() => undefined);
  } else if (event.key === "Escape" && immersive.value && !isReadonlyMode() && !document.fullscreenElement) {
    void router.push("/overview");
  }
}

onMounted(() => {
  store.start();
  if (!readonly) void ledger.loadAll();
  window.addEventListener("keydown", onKey);
});
onBeforeUnmount(() => {
  store.stop();
  window.removeEventListener("keydown", onKey);
});
</script>

<template>
  <div v-if="immersive" class="immersive-root"><RouterView /></div>
  <div v-else class="app-root">
    <SidebarNav />
    <div class="main-stage">
      <SentinelTopbar @open-quick-search="quickSearchOpen = true" />
      <StateBanner />
      <RouterView />
    </div>
  </div>
  <QuickSearchModal v-if="!readonly" v-model:open="quickSearchOpen" />
  <NmToast />
</template>

<style scoped>
.immersive-root { height: 100vh; overflow: hidden; }
</style>
