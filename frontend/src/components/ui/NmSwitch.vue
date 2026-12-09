<script setup lang="ts">
import { SwitchRoot, SwitchThumb } from "reka-ui";

defineProps<{ label: string; disabled?: boolean }>();
const model = defineModel<boolean>({ default: false });
</script>

<template>
  <SwitchRoot v-model="model" class="nm-switch" :aria-label="label" :disabled="disabled">
    <SwitchThumb class="nm-switch-thumb" />
  </SwitchRoot>
</template>

<style scoped>
.nm-switch {
  width: 36px; height: 20px; border-radius: 99px; background: var(--switch-off);
  position: relative; border: none; padding: 0; cursor: pointer; flex-shrink: 0;
  transition: background 0.18s ease;
}
.nm-switch[data-state="checked"] { background: var(--switch-on); }
.nm-switch[data-disabled] { opacity: 0.5; cursor: default; }
.nm-switch-thumb {
  position: absolute; top: 2px; left: 2px; width: 16px; height: 16px; border-radius: 50%;
  background: #FFFFFF; box-shadow: 0 1px 3px rgba(0, 0, 0, 0.22);
  transition: transform 0.18s var(--ease);
}
.nm-switch-thumb[data-state="checked"] { transform: translateX(16px); }
</style>
