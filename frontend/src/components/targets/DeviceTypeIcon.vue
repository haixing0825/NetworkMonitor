<script setup lang="ts">
export type DeviceTypeKind = "firewall" | "switch" | "router" | "server" | "audit" | "wireless" | "web" | "other";

withDefaults(
  defineProps<{
    kind?: DeviceTypeKind | string;
    variant?: "icon" | "card";
  }>(),
  { kind: "other", variant: "icon" },
);
</script>

<template>
  <!-- Compact row vector badge (22x22) -->
  <span v-if="variant === 'icon'" class="dev-ico" :class="`dev-${kind}`" aria-hidden="true">
    <svg v-if="kind === 'firewall'" viewBox="0 0 24 24" width="16" height="16" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round">
      <rect x="3" y="5" width="18" height="14" rx="2" />
      <path d="M3 10h18M3 14h18M9 5v5M15 5v5M12 10v4M8 14v5M16 14v5" />
    </svg>
    <svg v-else-if="kind === 'switch'" viewBox="0 0 24 24" width="16" height="16" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round">
      <rect x="2.5" y="7" width="19" height="10" rx="2.5" />
      <path d="M6.5 12h.01M9.5 12h.01M12.5 12h.01M15.5 12h.01M18 12h.01" stroke-width="2.4" />
    </svg>
    <svg v-else-if="kind === 'router'" viewBox="0 0 24 24" width="16" height="16" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round">
      <rect x="4" y="13" width="16" height="6" rx="2" />
      <path d="M8 13V8M16 13V6M12 16h.01M16 16h.01" />
    </svg>
    <svg v-else-if="kind === 'audit'" viewBox="0 0 24 24" width="16" height="16" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round">
      <path d="M12 3l7 3v5c0 4.5-3 8.2-7 10-4-1.8-7-5.5-7-10V6l7-3z" />
      <path d="M9.5 12l1.8 1.8 3.4-3.6" />
    </svg>
    <svg v-else-if="kind === 'wireless'" viewBox="0 0 24 24" width="16" height="16" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round">
      <path d="M5 10.5a10 10 0 0 1 14 0M8.2 13.8a5.5 5.5 0 0 1 7.6 0" />
      <circle cx="12" cy="17.5" r="1.4" fill="currentColor" stroke="none" />
    </svg>
    <svg v-else-if="kind === 'server'" viewBox="0 0 24 24" width="16" height="16" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round">
      <rect x="3" y="4" width="18" height="7" rx="1.8" />
      <rect x="3" y="13" width="18" height="7" rx="1.8" />
      <path d="M7 7.5h.01M7 16.5h.01M14 7.5h3M14 16.5h3" />
    </svg>
    <svg v-else viewBox="0 0 24 24" width="16" height="16" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round">
      <circle cx="12" cy="12" r="8.5" />
      <path d="M3.8 12h16.4M12 3.5a13 13 0 0 1 0 17M12 3.5a13 13 0 0 0 0 17" />
    </svg>
  </span>

  <!-- Frequent-device card hardware vector illustration (64x40, inline SVG, 0 external refs) -->
  <span v-else class="dev-art" :class="`art-${kind}`" aria-hidden="true">
    <svg v-if="kind === 'firewall'" viewBox="0 0 68 42" width="64" height="40">
      <polygon points="8,11 58,11 64,17 4,17" fill="#D9DCE3" />
      <rect x="4" y="17" width="60" height="17" rx="2.5" fill="#ECEFF5" stroke="#B7BECC" stroke-width="1" />
      <polygon points="4,17 18,17 13,34 4,34" fill="#E03B2D" />
      <rect x="24" y="24" width="5" height="5" rx="0.8" fill="#2A3142" />
      <rect x="31" y="24" width="5" height="5" rx="0.8" fill="#2A3142" />
      <rect x="38" y="24" width="5" height="5" rx="0.8" fill="#2A3142" />
      <rect x="45" y="24" width="5" height="5" rx="0.8" fill="#2A3142" />
      <circle cx="56" cy="26.5" r="1.7" fill="#248A3D" />
    </svg>
    <svg v-else-if="kind === 'switch' || kind === 'router'" viewBox="0 0 68 42" width="64" height="40">
      <polygon points="9,11 59,11 64,17 4,17" fill="#3B6DD8" />
      <rect x="4" y="17" width="60" height="17" rx="2.5" fill="#1D4EB8" stroke="#153B8F" stroke-width="1" />
      <circle cx="10" cy="23" r="1.4" fill="#34C759" />
      <circle cx="14" cy="23" r="1.4" fill="#34C759" />
      <circle cx="10" cy="28" r="1.4" fill="#FFD60A" />
      <rect x="20" y="21" width="38" height="10" rx="1.5" fill="#0F1F47" />
      <path d="M24 24h4v4h-4zm6 0h4v4h-4zm6 0h4v4h-4zm6 0h4v4h-4zm6 0h4v4h-4z" fill="#90B4FF" />
    </svg>
    <svg v-else-if="kind === 'audit' || kind === 'server'" viewBox="0 0 68 42" width="64" height="40">
      <polygon points="8,10 60,10 64,16 4,16" fill="#464E5E" />
      <rect x="4" y="16" width="60" height="19" rx="2.5" fill="#242934" stroke="#161A22" stroke-width="1" />
      <rect x="9" y="20" width="15" height="5" rx="1" fill="#3A4252" />
      <rect x="9" y="27" width="15" height="5" rx="1" fill="#3A4252" />
      <rect x="27" y="20" width="15" height="5" rx="1" fill="#3A4252" />
      <rect x="27" y="27" width="15" height="5" rx="1" fill="#3A4252" />
      <rect x="45" y="20" width="14" height="12" rx="1.2" fill="#191D26" />
      <circle cx="52" cy="24" r="1.8" fill="#2997FF" />
      <circle cx="52" cy="29" r="1.5" fill="#30D158" />
    </svg>
    <svg v-else viewBox="0 0 68 42" width="64" height="40">
      <rect x="8" y="12" width="52" height="22" rx="4" fill="#EAF2FE" stroke="#BDD6FA" stroke-width="1.2" />
      <circle cx="34" cy="23" r="6.5" fill="none" stroke="#0066CC" stroke-width="1.8" />
      <path d="M27.5 23h13M34 16.5a9.5 9.5 0 0 1 0 13M34 16.5a9.5 9.5 0 0 0 0 13" fill="none" stroke="#0066CC" stroke-width="1.3" />
    </svg>
  </span>
</template>

<style scoped>
.dev-ico {
  width: 24px;
  height: 24px;
  border-radius: 6px;
  display: inline-flex;
  align-items: center;
  justify-content: center;
  flex-shrink: 0;
  background: rgba(0, 102, 204, 0.08);
  color: var(--accent);
}
.dev-firewall { background: rgba(215, 0, 21, 0.09); color: #D70015; }
.dev-switch { background: rgba(0, 102, 204, 0.1); color: #0066CC; }
.dev-router { background: rgba(54, 79, 199, 0.1); color: #364FC7; }
.dev-audit { background: rgba(110, 86, 207, 0.11); color: #6E56CF; }
.dev-wireless { background: rgba(2, 132, 199, 0.1); color: #0284C7; }
.dev-server { background: rgba(71, 85, 105, 0.11); color: #475569; }
.dev-web, .dev-other { background: rgba(0, 102, 204, 0.08); color: var(--accent); }

.dev-art {
  width: 64px;
  height: 40px;
  display: inline-flex;
  align-items: center;
  justify-content: center;
  flex-shrink: 0;
}
</style>
