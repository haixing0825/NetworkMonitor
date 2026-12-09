<script setup lang="ts">
// Placeholder shell — the workbench layout and router arrive in Task 12.
import { onBeforeUnmount, onMounted } from "vue";
import NmStatusBadge from "./components/ui/NmStatusBadge.vue";
import NmToast from "./components/ui/NmToast.vue";
import { useMonitorStore } from "./stores/monitor";

const store = useMonitorStore();
onMounted(() => store.start());
onBeforeUnmount(() => store.stop());
</script>

<template>
  <main style="padding: 24px">
    <h1 style="font-size: 22px">网哨</h1>
    <p v-if="store.loadError" class="muted-text">{{ store.loadError }}</p>
    <ul :class="{ 'stale-dim': store.isStaleView }">
      <li v-for="t in store.targets" :key="t.key"><NmStatusBadge :status="t.status" /> {{ t.name }}</li>
    </ul>
    <NmToast />
  </main>
</template>
