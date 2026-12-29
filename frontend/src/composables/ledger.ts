import { computed, ref } from "vue";
import { ApiError, isReadonlyMode } from "../api/client";
import { localV44Api } from "../api/localV44";
import { sessionHostApi } from "../api/sessionHost";
import type { AssetCredentialSummary, AssetEndpoint, CredentialSetMeta, LedgerAsset } from "../types/v44";
import { extractHost } from "../utils/host";

const PAGE_LIMIT = 1000;
const MAX_PAGES = 50;

const assets = ref<LedgerAsset[]>([]);
const serverTotal = ref(0);
const loaded = ref(false);
const loading = ref(false);
const credentialSummaries = ref<Record<string, AssetCredentialSummary>>({});

let inflightLoad: Promise<LedgerAsset[]> | null = null;
let bulkVaultSetsSupported: boolean | null = null;
let bulkVaultSetsSynced = false;
let syncedVaultAssetIds = new Set<string>();

export function resetLedgerState(): void {
  assets.value = [];
  serverTotal.value = 0;
  loaded.value = false;
  loading.value = false;
  credentialSummaries.value = {};
  inflightLoad = null;
  bulkVaultSetsSupported = null;
  bulkVaultSetsSynced = false;
  syncedVaultAssetIds = new Set<string>();
}

/** Derive AssetCredentialSummary metadata from vault CredentialSetMeta[] (zero plaintext). */
export function summarizeCredentialSets(sets: CredentialSetMeta[]): AssetCredentialSummary | null {
  if (!sets.length) return null;
  let slotA = false;
  let slotB = false;
  let activeSlot: "A" | "B" | "unknown" = "unknown";
  let expiryStatus: "ok" | "expiring" | "expired" | "unknown" = "unknown";
  let earliestExpiresAt: string | null = null;
  let expiryPolicy: string | null = null;
  const now = Date.now();

  for (const s of sets) {
    if (s.slot_a?.has_value) slotA = true;
    if (s.slot_b?.has_value) slotB = true;
    if (activeSlot === "unknown" && (s.active_slot === "A" || s.active_slot === "B")) {
      activeSlot = s.active_slot;
    }
    for (const slot of [s.slot_a, s.slot_b]) {
      if (!slot?.has_value) continue;
      if (!expiryPolicy && slot.expiry_policy) expiryPolicy = slot.expiry_policy;
      if (!slot.expires_at) continue;
      const ts = new Date(slot.expires_at).getTime();
      if (Number.isNaN(ts)) continue;
      if (!earliestExpiresAt || ts < new Date(earliestExpiresAt).getTime()) {
        earliestExpiresAt = slot.expires_at;
      }
      const days = Math.ceil((ts - now) / 86_400_000);
      if (days < 0) {
        expiryStatus = "expired";
      } else if (days <= 14 && expiryStatus !== "expired") {
        expiryStatus = "expiring";
      } else if (expiryStatus === "unknown") {
        expiryStatus = "ok";
      }
    }
  }

  if (!slotA && !slotB) return null;
  return {
    has_credential: true,
    active_slot: activeSlot,
    slot_a_has_value: slotA,
    slot_b_has_value: slotB,
    expires_at: earliestExpiresAt,
    expiry_policy: expiryPolicy,
    expiry_status: expiryStatus,
  };
}

/** Merge live vault credential summaries into the ledger asset list without mutating backend records. */
function applyCredentialSummary(asset: LedgerAsset): LedgerAsset {
  const live = credentialSummaries.value[asset.asset_id];
  if (!live) return asset;
  return { ...asset, credential_summary: live };
}

/** Pick the primary or protocol-matching endpoint with a non-empty endpoint_id. */
export function pickAssetEndpoint(
  asset: LedgerAsset | null | undefined,
  preferredKind?: "ssh" | "rdp" | "browser" | string,
): AssetEndpoint | null {
  const raw = asset?.endpoints ?? [];
  if (!raw.length) return null;
  const sorted = [...raw]
    .filter((ep) => Boolean(ep && String(ep.endpoint_id ?? "").trim()))
    .sort((a, b) => {
      const pDiff = (b.is_primary ? 1 : 0) - (a.is_primary ? 1 : 0);
      if (pDiff !== 0) return pDiff;
      return (a.sort_order ?? 0) - (b.sort_order ?? 0);
    });
  if (!sorted.length) return null;

  if (preferredKind) {
    const want = preferredKind.toLowerCase();
    const matched = sorted.find((ep) => {
      const k = String(ep.kind || "").toLowerCase();
      const s = String(ep.scheme || ep.protocol || "").toLowerCase();
      if (want === "browser" || want === "web" || want === "http" || want === "https") {
        return k === "web" || s === "http" || s === "https";
      }
      if (want === "ssh") return k === "ssh" || s === "ssh";
      if (want === "rdp") return k === "rdp" || s === "rdp";
      return k === want || s === want;
    });
    return matched ?? null;
  }

  return sorted[0];
}

export interface LedgerLookupCriteria {
  asset_id?: string;
  check_id?: string;
  target_key?: string;
  address?: string;
  deviceName?: string;
}

export function findCachedLedgerAsset(criteria: LedgerLookupCriteria): LedgerAsset | null {
  const list = assets.value;
  if (!list.length) return null;

  if (criteria.asset_id) {
    const byId = list.find((a) => a.asset_id === criteria.asset_id);
    if (byId) return byId;
  }
  if (criteria.check_id) {
    const byCheck = list.find((a) => a.monitor_check_id === criteria.check_id);
    if (byCheck) return byCheck;
  }
  if (criteria.target_key) {
    const byKey = list.find(
      (a) =>
        a.monitor_check_id === criteria.target_key ||
        a.asset_id === criteria.target_key ||
        Boolean(a.target_keys?.includes(criteria.target_key!)),
    );
    if (byKey) return byKey;
  }

  const targetHost = criteria.address ? extractHost(criteria.address).toLowerCase() : "";
  const targetName = criteria.deviceName ? criteria.deviceName.trim().toLowerCase() : "";
  if (targetHost && targetName) {
    const exact = list.find((a) => {
      const aName = String(a.name || "").trim().toLowerCase();
      const aHost = extractHost(String(a.mgmt_ip || a.primary_address || "")).toLowerCase();
      const epMatch = (a.endpoints ?? []).some((ep) => extractHost(ep.host || ep.url || "").toLowerCase() === targetHost);
      return aName === targetName && (aHost === targetHost || epMatch);
    });
    if (exact) return exact;
  }
  if (targetHost) {
    const hostMatches = list.filter((a) => {
      const aHost = extractHost(String(a.mgmt_ip || a.primary_address || "")).toLowerCase();
      const epMatch = (a.endpoints ?? []).some((ep) => extractHost(ep.host || ep.url || "").toLowerCase() === targetHost);
      return aHost === targetHost || epMatch;
    });
    if (hostMatches.length === 1) return hostMatches[0];
  }
  if (targetName) {
    const nameMatches = list.filter((a) => String(a.name || "").trim().toLowerCase() === targetName);
    if (nameMatches.length === 1) return nameMatches[0];
  }
  return null;
}

export function upsertCachedLedgerAsset(asset: LedgerAsset): void {
  if (!asset?.asset_id) return;
  const idx = assets.value.findIndex((a) => a.asset_id === asset.asset_id);
  if (idx >= 0) {
    const next = [...assets.value];
    next[idx] = asset;
    assets.value = next;
  } else {
    assets.value = [...assets.value, asset];
    if (assets.value.length > serverTotal.value) {
      serverTotal.value = assets.value.length;
    }
  }
}

export async function fetchAllLedgerPages(): Promise<{ items: LedgerAsset[]; total: number }> {
  const all: LedgerAsset[] = [];
  const seenIds = new Set<string>();
  const seenCursors = new Set<string>();
  let cursor: string | undefined = undefined;
  let total = 0;

  for (let pageIdx = 0; pageIdx < MAX_PAGES; pageIdx++) {
    const res = await localV44Api.listLedgerAssets({ limit: PAGE_LIMIT, cursor });
    const items = Array.isArray(res?.items) ? res.items : [];
    if (typeof res?.total === "number" && res.total > total) {
      total = res.total;
    }
    for (const item of items) {
      if (item.asset_id && seenIds.has(item.asset_id)) continue;
      if (item.asset_id) seenIds.add(item.asset_id);
      all.push(item);
    }
    const nextCursor = res?.next_cursor ? String(res.next_cursor) : "";
    if (!nextCursor || seenCursors.has(nextCursor) || items.length === 0) break;
    seenCursors.add(nextCursor);
    cursor = nextCursor;
  }

  return { items: all, total: Math.max(total, all.length) };
}

export function useLedgerAssets() {
  const mergedAssets = computed<LedgerAsset[]>(() => assets.value.map(applyCredentialSummary));

  const activeCount = computed(() => assets.value.filter((a) => !a.archived).length);
  const total = computed(() => {
    if (activeCount.value > 0) return activeCount.value;
    return serverTotal.value;
  });

  async function loadAll(options?: { force?: boolean }): Promise<LedgerAsset[]> {
    if (isReadonlyMode()) return [];
    const force = Boolean(options?.force);
    if (!force && loaded.value && assets.value.length > 0) return assets.value;
    if (inflightLoad && !force) return inflightLoad;

    loading.value = true;
    let task: Promise<LedgerAsset[]> | null = null;
    task = (async () => {
      try {
        const res = await fetchAllLedgerPages();
        assets.value = res.items;
        serverTotal.value = res.total;
        loaded.value = true;
        return assets.value;
      } catch {
        // Non-fatal in legacy or mock environments without /api/local/ledger/assets.
        return assets.value;
      } finally {
        loading.value = false;
        if (inflightLoad === task) inflightLoad = null;
      }
    })();

    inflightLoad = task;
    return task;
  }

  function setAssetCredentialSets(assetId: string, sets: CredentialSetMeta[]): void {
    if (!assetId) return;
    const summary = summarizeCredentialSets(sets);
    const next = { ...credentialSummaries.value };
    if (summary) {
      next[assetId] = summary;
    } else {
      delete next[assetId];
    }
    credentialSummaries.value = next;
    syncedVaultAssetIds.add(assetId);
  }

  function invalidateVaultSummaries(): void {
    bulkVaultSetsSynced = false;
    syncedVaultAssetIds = new Set<string>();
  }

  async function syncVaultSummaries(assetIds?: string[], options?: { force?: boolean }): Promise<void> {
    if (isReadonlyMode()) return;
    const force = Boolean(options?.force);
    if (force) {
      bulkVaultSetsSynced = false;
      syncedVaultAssetIds = new Set<string>();
    }

    // Backend GET /api/host/vault/sets requires asset_id; query directly per asset to avoid 400 console noise.
    if (bulkVaultSetsSupported === true) {
      if (bulkVaultSetsSynced && !force) return;
      try {
        const allSets = await sessionHostApi.listAllCredentialSets();
        bulkVaultSetsSupported = true;
        bulkVaultSetsSynced = true;
        const grouped = new Map<string, CredentialSetMeta[]>();
        for (const s of allSets) {
          if (!s?.asset_id) continue;
          const bucket = grouped.get(s.asset_id) ?? [];
          bucket.push(s);
          grouped.set(s.asset_id, bucket);
        }
        const next: Record<string, AssetCredentialSummary> = {};
        for (const [aid, list] of grouped.entries()) {
          const sum = summarizeCredentialSets(list);
          if (sum) next[aid] = sum;
          syncedVaultAssetIds.add(aid);
        }
        credentialSummaries.value = next;
        return;
      } catch (err) {
        if (err instanceof ApiError && (err.status === 400 || err.status === 422 || err.status === 404)) {
          bulkVaultSetsSupported = false;
        } else {
          // Vault locked or session host unavailable: stop cleanly.
          return;
        }
      }
    }

    // Fallback: query visible page asset IDs individually (bounded batch, skipped if already synced).
    const targets = (assetIds ?? []).filter((id) => Boolean(id) && (force || !syncedVaultAssetIds.has(id))).slice(0, 25);
    if (!targets.length) return;
    await Promise.all(
      targets.map(async (aid) => {
        try {
          const list = await sessionHostApi.listCredentialSets(aid);
          setAssetCredentialSets(aid, list);
        } catch {
          // Non-fatal: vault may have locked mid-flight.
        }
      }),
    );
  }

  return {
    assets: mergedAssets,
    rawAssets: assets,
    total,
    activeCount,
    loaded,
    loading,
    credentialSummaries,
    loadAll,
    setAssetCredentialSets,
    invalidateVaultSummaries,
    syncVaultSummaries,
  };
}
