<script setup lang="ts">
import { DialogContent, DialogDescription, DialogOverlay, DialogPortal, DialogRoot, DialogTitle } from "reka-ui";
import { useOverlayRegistration } from "../../composables/overlayBus";
import NmButton from "./NmButton.vue";

// Lightweight centred confirmation layer (spec §7.1: sheets for depth, small dialogs for confirmations).
withDefaults(
  defineProps<{ title: string; description?: string; confirmText?: string; danger?: boolean; busy?: boolean; confirmDisabled?: boolean }>(),
  { description: "", confirmText: "确定", danger: false, busy: false, confirmDisabled: false },
);
const open = defineModel<boolean>("open", { default: false });
useOverlayRegistration(open, "nm-dialog");
const emit = defineEmits<{ confirm: [] }>();
</script>

<template>
  <DialogRoot v-model:open="open">
    <DialogPortal>
      <DialogOverlay class="nm-dialog-mask" />
      <DialogContent class="nm-dialog" :aria-describedby="undefined">
        <DialogTitle class="nm-dialog-title">{{ title }}</DialogTitle>
        <DialogDescription v-if="description" class="nm-dialog-desc">{{ description }}</DialogDescription>
        <div v-if="$slots.default" class="nm-dialog-body"><slot /></div>
        <div class="nm-dialog-actions">
          <NmButton @click="open = false">取消</NmButton>
          <NmButton :variant="danger ? 'danger' : 'primary'" :loading="busy" :disabled="confirmDisabled" @click="emit('confirm')">{{ confirmText }}</NmButton>
        </div>
      </DialogContent>
    </DialogPortal>
  </DialogRoot>
</template>

<style>
.nm-dialog-mask { position: fixed; inset: 0; background: rgba(0, 0, 0, 0.18); z-index: 60; }
.nm-dialog {
  position: fixed; top: 50%; left: 50%; transform: translate(-50%, -50%); z-index: 61;
  width: min(420px, calc(100vw - 32px)); background: var(--surface); color: var(--ink);
  border-radius: var(--r-sheet); border: 1px solid var(--line-strong); padding: 20px;
  box-shadow: 0 18px 48px rgba(0, 0, 0, 0.18);
}
.nm-dialog:focus { outline: none; }
.nm-dialog-title { font-size: 15px; font-weight: 600; margin: 0; }
.nm-dialog-desc { margin: 6px 0 0; font-size: 13px; color: var(--ink-secondary); }
.nm-dialog-body { margin-top: 14px; }
.nm-dialog-actions { display: flex; justify-content: flex-end; gap: 8px; margin-top: 18px; }
</style>
