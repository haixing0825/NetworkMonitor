<script setup lang="ts">
// primary: one per page at most (spec §7.5). danger: destructive confirmations only.
withDefaults(
  defineProps<{
    variant?: "primary" | "secondary" | "quiet" | "danger";
    size?: "md" | "sm";
    type?: "button" | "submit";
    disabled?: boolean;
    loading?: boolean;
  }>(),
  { variant: "secondary", size: "md", type: "button", disabled: false, loading: false },
);
</script>

<template>
  <button
    :type="type"
    class="nm-btn"
    :class="[`nm-btn-${variant}`, `nm-btn-${size}`, { 'is-loading': loading }]"
    :disabled="disabled || loading"
    :aria-busy="loading || undefined"
  >
    <span v-if="loading" class="spinner" aria-hidden="true" />
    <slot />
  </button>
</template>

<style scoped>
.nm-btn {
  display: inline-flex; align-items: center; justify-content: center; gap: 6px;
  height: 32px; padding: 0 13px; border-radius: var(--r-control);
  font: 500 13px/1 var(--font-ui); cursor: pointer; white-space: nowrap;
  transition: background 0.14s ease, color 0.14s ease, box-shadow 0.14s ease;
}
.nm-btn-sm { height: 29px; padding: 0 10px; font-size: 12.5px; }
.nm-btn :deep(svg) { width: 15px; height: 15px; }
.nm-btn:disabled { cursor: default; opacity: 0.5; }
.nm-btn-primary { background: var(--accent); color: #FFFFFF; border: 1px solid rgba(0, 0, 0, 0.06); box-shadow: 0 1px 2px rgba(0, 102, 204, 0.22); }
.nm-btn-primary:hover:not(:disabled) { background: var(--accent-hover); }
.nm-btn-secondary { background: var(--surface); color: var(--ink); border: 1px solid var(--line-strong); box-shadow: 0 1px 1px rgba(0, 0, 0, 0.02); }
.nm-btn-secondary:hover:not(:disabled) { background: var(--surface-subtle); }
.nm-btn-quiet { background: transparent; color: var(--accent); border: none; padding: 0 8px; }
.nm-btn-quiet:hover:not(:disabled) { background: var(--accent-soft); }
.nm-btn-danger { background: var(--danger); color: #FFFFFF; border: 1px solid rgba(0, 0, 0, 0.06); }
.nm-btn-danger:hover:not(:disabled) { filter: brightness(0.92); }
.spinner { width: 12px; height: 12px; border-radius: 50%; border: 2px solid currentColor; border-right-color: transparent; animation: spin 0.8s linear infinite; }
@keyframes spin { to { transform: rotate(360deg); } }
</style>
