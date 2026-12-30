import { onBeforeUnmount, readonly, ref, watch, type Ref } from "vue";

/**
 * Global Airspace overlay depth counter (05 × 03 Contract #3).
 *
 * Every full-screen modal, right-side sheet, quick search dialog, or floating
 * menu increments `overlayDepth` while open and decrements it on close/unmount.
 * When `overlayDepth > 0`, the session host triggers JPEG CapturePreview (~80ms)
 * to temporarily hide native HWND WebView2 surfaces so Vue overlays are never clipped.
 */
const activeOverlayIds = new Set<string>();
const overlayDepth = ref(0);
let seq = 0;

function syncDepth(): void {
  overlayDepth.value = activeOverlayIds.size;
}

export function pushOverlay(id?: string): () => void {
  const key = id || `overlay-${++seq}`;
  activeOverlayIds.add(key);
  syncDepth();
  return () => popOverlay(key);
}

export function popOverlay(id: string): void {
  if (activeOverlayIds.delete(id)) {
    syncDepth();
  }
}

export function resetOverlayBus(): void {
  activeOverlayIds.clear();
  overlayDepth.value = 0;
}

export function useOverlayBus() {
  return {
    overlayDepth: readonly(overlayDepth),
    pushOverlay,
    popOverlay,
  };
}

/**
 * Automatically tracks a boolean `open` ref in the global overlay bus.
 * Safe against double-opening and guaranteed to clean up on component unmount.
 */
export function useOverlayRegistration(open: Ref<boolean>, idPrefix = "overlay"): void {
  const token = `${idPrefix}-${++seq}`;
  watch(
    open,
    (isOpen) => {
      if (isOpen) pushOverlay(token);
      else popOverlay(token);
    },
    { immediate: true },
  );
  onBeforeUnmount(() => {
    popOverlay(token);
  });
}
