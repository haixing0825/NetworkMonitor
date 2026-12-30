<script setup lang="ts">
import { useSessions } from "../../composables/sessions";
import { toastState } from "../../composables/toast";

const sessions = useSessions();
</script>

<template>
  <!-- When a native WebView2 session is visible, toasts render inline inside the 28px bottom status bar instead -->
  <div
    v-if="!sessions.isWebSessionVisible.value"
    class="nm-toast"
    :class="{ show: toastState.visible, error: toastState.tone === 'error', 'in-session': sessions.isSessionMode.value }"
    role="status"
    aria-live="polite"
    data-test="nm-toast"
  >
    {{ toastState.message }}
  </div>
</template>

<style scoped>
.nm-toast {
  position: fixed; bottom: 20px; left: 50%; transform: translateX(-50%) translateY(20px);
  background: rgba(29, 29, 31, 0.92); color: #FFFFFF; padding: 8px 16px; border-radius: 99px;
  font-size: 13px; opacity: 0; pointer-events: none; z-index: 300; max-width: min(720px, calc(100vw - 40px));
  box-shadow: 0 6px 20px rgba(0, 0, 0, 0.2); transition: opacity 0.2s ease, transform 0.2s ease;
}
.nm-toast.in-session { bottom: 40px; }
.nm-toast.show { opacity: 1; transform: translateX(-50%) translateY(0); }
.nm-toast.error { background: rgba(180, 0, 18, 0.94); }
</style>
