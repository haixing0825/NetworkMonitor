<script setup lang="ts">
defineProps<{ title: string; description?: string }>();
</script>

<template>
  <div class="nm-row">
    <div class="nm-row-text">
      <div class="nm-row-title">{{ title }}</div>
      <div v-if="description || $slots.description" class="nm-row-desc"><slot name="description">{{ description }}</slot></div>
    </div>
    <div class="nm-row-control"><slot /></div>
  </div>
</template>

<style scoped>
.nm-row { display: flex; align-items: center; justify-content: space-between; padding: 12px 16px; border-bottom: 1px solid var(--line); gap: 16px; min-height: 48px; }
.nm-row:last-child { border-bottom: none; }
.nm-row-text { min-width: 0; }
.nm-row-title { font-size: 14px; font-weight: 500; }
.nm-row-desc { font-size: 12px; color: var(--ink-secondary); margin-top: 2px; }
.nm-row-control { display: flex; align-items: center; gap: 8px; flex-shrink: 0; }
</style>
