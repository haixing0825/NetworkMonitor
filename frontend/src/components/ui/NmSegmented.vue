<script setup lang="ts">
import { ToggleGroupItem, ToggleGroupRoot } from "reka-ui";

export interface SegmentOption {
  value: string;
  label: string;
  count?: number;
}

defineProps<{ options: SegmentOption[]; label: string }>();
const model = defineModel<string>({ required: true });

// A segmented control always has one selection: ignore Reka's "deselect" (undefined).
function onUpdate(value: unknown): void {
  if (typeof value === "string" && value) model.value = value;
}
</script>

<template>
  <ToggleGroupRoot type="single" :model-value="model" class="nm-seg" :aria-label="label" @update:model-value="onUpdate">
    <ToggleGroupItem v-for="opt in options" :key="opt.value" :value="opt.value" class="nm-seg-btn">
      {{ opt.label }}<span v-if="opt.count !== undefined" class="nm-seg-count num">{{ opt.count }}</span>
    </ToggleGroupItem>
  </ToggleGroupRoot>
</template>

<style scoped>
.nm-seg { display: inline-flex; background: rgba(118, 118, 128, 0.12); padding: 3px; border-radius: 9px; gap: 2px; }
.nm-seg-btn {
  border: none; background: transparent; color: var(--ink-secondary); font: 500 13px/1.4 var(--font-ui);
  padding: 4px 12px; border-radius: 7px; cursor: pointer; display: inline-flex; align-items: center; gap: 5px;
  transition: background 0.15s ease, color 0.15s ease;
}
.nm-seg-btn:hover { color: var(--ink); }
.nm-seg-btn[data-state="on"] {
  background: var(--surface); color: var(--ink); font-weight: 600;
  box-shadow: 0 1px 3px rgba(0, 0, 0, 0.1), 0 0.5px 1px rgba(0, 0, 0, 0.06);
}
.nm-seg-count { font-size: 12px; color: var(--ink-secondary); }
</style>
