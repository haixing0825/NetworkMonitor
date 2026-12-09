<script setup lang="ts">
// macOS System Settings style grouped list: white rounded card, rows of
// title + grey description on the left and a control on the right (spec §7.5).
defineProps<{ title?: string; footer?: string }>();
</script>

<template>
  <section class="nm-group-wrap">
    <h3 v-if="title" class="nm-group-title">{{ title }}</h3>
    <div class="nm-group"><slot /></div>
    <p v-if="footer" class="nm-group-footer">{{ footer }}</p>
  </section>
</template>

<style scoped>
.nm-group-wrap { margin-bottom: 18px; }
.nm-group-title { font-size: 13px; font-weight: 600; color: var(--ink-secondary); margin: 0 0 6px 4px; }
.nm-group { background: var(--surface); border: 1px solid var(--line); border-radius: var(--r-card); overflow: hidden; }
.nm-group-footer { font-size: 12px; color: var(--ink-secondary); margin: 6px 4px 0; }
</style>
