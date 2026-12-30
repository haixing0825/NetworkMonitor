<script setup lang="ts">
import { DialogClose, DialogContent, DialogDescription, DialogOverlay, DialogPortal, DialogRoot, DialogTitle } from "reka-ui";
import { useOverlayRegistration } from "../../composables/overlayBus";

// Right-hand overlay sheet (spec §7.4): masks the page instead of squeezing the table;
// Esc or a click on the mask closes it. Width 520–680 px.
withDefaults(defineProps<{ title: string; description?: string; width?: number }>(), { description: "", width: 520 });
const open = defineModel<boolean>("open", { default: false });
useOverlayRegistration(open, "nm-sheet");
</script>

<template>
  <DialogRoot v-model:open="open">
    <DialogPortal>
      <DialogOverlay class="nm-sheet-mask" />
      <DialogContent class="nm-sheet" :style="{ width: `${Math.min(Math.max(width, 520), 680)}px` }" :aria-describedby="undefined">
        <header class="nm-sheet-header">
          <div class="nm-sheet-heading">
            <DialogTitle class="nm-sheet-title"><slot name="title">{{ title }}</slot></DialogTitle>
            <DialogDescription v-if="description || $slots.meta" class="nm-sheet-meta">
              <slot name="meta">{{ description }}</slot>
            </DialogDescription>
          </div>
          <DialogClose class="nm-sheet-close" aria-label="关闭">✕</DialogClose>
        </header>
        <div v-if="$slots.actions" class="nm-sheet-actions"><slot name="actions" /></div>
        <div class="nm-sheet-body"><slot /></div>
        <footer v-if="$slots.footer" class="nm-sheet-footer"><slot name="footer" /></footer>
      </DialogContent>
    </DialogPortal>
  </DialogRoot>
</template>

<style>
/* Not scoped: DialogPortal teleports to <body>. */
.nm-sheet-mask { position: fixed; inset: 0; background: rgba(0, 0, 0, 0.14); z-index: 40; animation: nm-fade var(--dur-sheet) var(--ease); }
.nm-sheet {
  position: fixed; top: 8px; right: 8px; bottom: 8px; max-width: calc(100vw - 24px); z-index: 50;
  display: flex; flex-direction: column; overflow: hidden;
  background: var(--surface); border: 1px solid var(--line-strong); border-radius: var(--r-sheet);
  box-shadow: -12px 0 36px rgba(0, 0, 0, 0.11), 0 2px 8px rgba(0, 0, 0, 0.06);
  animation: nm-slide-in var(--dur-sheet) var(--ease);
}
@supports ((backdrop-filter: blur(24px)) or (-webkit-backdrop-filter: blur(24px))) {
  .nm-sheet:not(.theme-dark .nm-sheet) { background: rgba(255, 255, 255, 0.96); backdrop-filter: saturate(180%) blur(24px); -webkit-backdrop-filter: saturate(180%) blur(24px); }
}
.nm-sheet:focus { outline: none; }
.nm-sheet-header { padding: 16px 20px 14px; border-bottom: 1px solid var(--line); display: flex; align-items: flex-start; justify-content: space-between; gap: 12px; }
.nm-sheet-title { font-size: 17px; font-weight: 700; margin: 0; display: flex; align-items: center; gap: 8px; line-height: 1.25; }
.nm-sheet-meta { margin: 4px 0 0; font-size: 12.5px; color: var(--ink-secondary); display: flex; flex-wrap: wrap; gap: 8px; align-items: center; }
.nm-sheet-close { width: 28px; height: 28px; border-radius: 50%; border: none; background: rgba(0, 0, 0, 0.06); color: var(--ink-secondary); cursor: pointer; font-size: 14px; display: flex; align-items: center; justify-content: center; flex-shrink: 0; }
.nm-sheet-close:hover { background: rgba(0, 0, 0, 0.12); color: var(--ink); }
.nm-sheet-actions { padding: 10px 20px; background: var(--surface-subtle); border-bottom: 1px solid var(--line); display: flex; gap: 6px; flex-wrap: wrap; }
.nm-sheet-body { flex: 1; overflow-y: auto; padding: 16px 20px 24px; display: flex; flex-direction: column; gap: 18px; }
.nm-sheet-footer { padding: 12px 20px; border-top: 1px solid var(--line); display: flex; justify-content: flex-end; gap: 8px; background: var(--surface-subtle); }
@keyframes nm-slide-in { from { transform: translateX(calc(100% + 20px)); } to { transform: translateX(0); } }
@keyframes nm-fade { from { opacity: 0; } to { opacity: 1; } }
</style>
