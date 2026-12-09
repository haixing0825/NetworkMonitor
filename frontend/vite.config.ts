import { defineConfig } from "vitest/config";
import vue from "@vitejs/plugin-vue";
import { fileURLToPath } from "node:url";

// The daemon serves the built SPA from app/web_static and injects a per-request
// CSP nonce into <script> tags, so everything must be same-origin files: no CDN,
// no inline scripts, no external fonts (spec §5.4 / §9).
export default defineConfig({
  base: "./",
  plugins: [vue()],
  build: {
    outDir: fileURLToPath(new URL("../app/web_static", import.meta.url)),
    emptyOutDir: true,
    assetsDir: "assets",
    target: "es2020",
    // A single module chunk keeps the nonce-injected <script> count at one.
    modulePreload: { polyfill: false },
    chunkSizeWarningLimit: 1500,
  },
  server: {
    proxy: { "/api": "http://127.0.0.1:8765" },
  },
  test: {
    environment: "jsdom",
    setupFiles: ["src/__tests__/setup.ts"],
    globals: true,
  },
});
