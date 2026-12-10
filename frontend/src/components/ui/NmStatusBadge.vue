<script setup lang="ts">
import { computed } from "vue";
import type { UiStatus } from "../../types/monitor";

// Shape + colour double encoding (spec §7.2): never colour alone.
const STATUS = {
  down: { shape: "shape-square", text: "status-down-text", label: "故障" },
  warn: { shape: "shape-triangle", text: "status-warn-text", label: "变慢" },
  suppressed: { shape: "shape-suppressed", text: "status-sup-text", label: "受上游影响" },
  up: { shape: "shape-dot", text: "status-ok-text", label: "正常" },
  unknown: { shape: "shape-ring", text: "status-unk-text", label: "等待结果" },
  disabled: { shape: "shape-ring", text: "status-unk-text", label: "已停用" },
} as const;

const props = withDefaults(defineProps<{ status: UiStatus | string; label?: string; iconOnly?: boolean }>(), {
  label: "",
  iconOnly: false,
});

const spec = computed(() => STATUS[(props.status as keyof typeof STATUS)] ?? STATUS.unknown);
const text = computed(() => props.label || spec.value.label);
</script>

<template>
  <span class="nm-status" :title="iconOnly ? text : undefined" :aria-label="iconOnly ? text : undefined">
    <i :class="spec.shape" aria-hidden="true" />
    <span v-if="!iconOnly" :class="spec.text">{{ text }}</span>
  </span>
</template>

<style scoped>
.nm-status { display: inline-flex; align-items: center; gap: 7px; white-space: nowrap; }
i { display: inline-block; flex-shrink: 0; }
.shape-dot { width: 7px; height: 7px; border-radius: 50%; background: var(--ok); }
.shape-square { width: 8px; height: 8px; border-radius: 2px; background: var(--danger); }
.shape-triangle { width: 0; height: 0; border-left: 5px solid transparent; border-right: 5px solid transparent; border-bottom: 8.5px solid var(--warn); }
.shape-ring { width: 7.5px; height: 7.5px; border-radius: 50%; border: 1.6px solid var(--ink-tertiary); }
.shape-suppressed { width: 8px; height: 8px; border-radius: 2px; background: var(--suppressed); }
.status-down-text { color: var(--danger); font-weight: 700; }
.status-warn-text { color: var(--warn); font-weight: 600; }
.status-ok-text { color: var(--ink); font-weight: 400; }
.status-unk-text { color: var(--ink-secondary); }
.status-sup-text { color: var(--suppressed); font-weight: 600; }
</style>
