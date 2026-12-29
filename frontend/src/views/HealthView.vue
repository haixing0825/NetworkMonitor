<script setup lang="ts">
import { computed, inject, onMounted, onUnmounted, ref } from "vue";
import { routerKey } from "vue-router";
import { api, isReadonlyMode } from "../api/client";
import { useMonitorStore } from "../stores/monitor";
import type { PlatformHealth } from "../types/monitor";
import { KIND_LABELS } from "../utils/kinds";
import NotificationList from "../components/health/NotificationList.vue";
import NmButton from "../components/ui/NmButton.vue";
import NmSettingsGroup from "../components/ui/NmSettingsGroup.vue";
import NmSettingsRow from "../components/ui/NmSettingsRow.vue";

const POLL_MS = 10_000;
const STALL_AGE_S = 60;

const store = useMonitorStore();
const router = inject(routerKey, null);
const health = ref<PlatformHealth | null>(null);
const loadError = ref("");
let timer: ReturnType<typeof setInterval> | null = null;

let loading = false;
async function load(): Promise<void> {
  if (loading) return; // a slow response must not stack requests or be overwritten by an older one
  loading = true;
  try {
    const data = await api.get<PlatformHealth>("/platform-health");
    health.value = data;
    store.applyPlatformHealth(data);
    loadError.value = "";
  } catch (error) {
    loadError.value = error instanceof Error ? error.message : String(error);
  } finally {
    loading = false;
  }
}

onMounted(() => {
  if (isReadonlyMode()) return;
  void load();
  timer = setInterval(() => { void load(); }, POLL_MS);
});
onUnmounted(() => {
  if (timer) clearInterval(timer);
  timer = null;
});

const gb = (bytes: number | null | undefined) => (bytes === null || bytes === undefined ? "-" : `${(bytes / 1024 ** 3).toFixed(1)} GB`);
const DISK_LEVELS = { ok: "", low: "空间不足", protect: "已进入保护：暂停配置备份和报表导出" };
const diskFlag = computed(() => DISK_LEVELS[health.value?.disk.level ?? "ok"]);
const diskHint = computed(() => {
  const disk = health.value?.disk;
  const limit = disk?.warn_below ? `低于 ${gb(disk.warn_below)} 时预警` : "";
  return [disk?.path, limit].filter(Boolean).join(" · ");
});
const cleanupText = computed(() => {
  const last = health.value?.disk.cleanup;
  if (!last) return "尚未清理";
  if (!last.finished) return "清理中";
  if (last.error) return "清理失败";
  return `${last.finished.replace("T", " ")} · 删除 ${last.removed} 条${last.complete ? "" : " · 未完成"}`;
});
const cleanupHint = computed(() => {
  const last = health.value?.disk.cleanup;
  if (last?.error) return `${last.error}；一小时后重试`;
  return last?.finished && !last.complete ? "程序退出时中断，下次启动后继续" : "";
});
const age = computed(() => health.value?.scheduler.heartbeat_age_s ?? null);
const stalled = computed(() => age.value !== null && age.value > STALL_AGE_S);
const backlogged = computed(() => (health.value?.scheduler.due_backlog ?? 0) > 0);
const kindRows = computed(() => Object.keys(KIND_LABELS).map((kind) => ({
  kind, label: KIND_LABELS[kind][0], count: health.value?.collection.by_kind?.[kind] ?? 0,
})));
const credentialWarnings = computed(() => {
  const w = health.value?.credential_url_warnings;
  if (!w || !w.count) return null;
  return { count: w.count, names: w.names ?? [] };
});
function goMigrateTarget(name: string): void {
  void router?.push({ path: "/targets", query: { search: name } });
}
</script>

<template>
  <main class="page-body">
    <div class="page-header">
      <div>
        <h1 class="page-title">平台健康</h1>
        <p class="page-subtitle">监控平台自身是否在正常工作；每 10 秒自动刷新。</p>
      </div>
    </div>

    <p v-if="loadError" class="form-error" role="alert">{{ loadError }}</p>
    <p v-else-if="!health" class="muted-text">加载中…</p>

    <template v-if="health">
      <NmSettingsGroup
        v-if="credentialWarnings"
        title="存量含账号 URL 迁移提醒"
        footer="为避免凭据明文泄露，此处仅展示目标名称（不含地址或密码）。请前往「设备资产」将账号密码迁入双密码保险箱，再编辑目标清理监控地址中的内联账号。"
        data-test="credential-url-warnings"
      >
        <NmSettingsRow
          title="待迁移监控目标"
          :description="`检测到 ${credentialWarnings.count} 个监控目标的 URL 中包含内联账号凭据（如 user:pass@），建议逐台迁入保险箱后清理。`"
        >
          <span class="flag bad num">{{ credentialWarnings.count }} 台</span>
        </NmSettingsRow>
        <NmSettingsRow
          v-for="name in credentialWarnings.names"
          :key="name"
          :title="name"
          description="请先将密码存入双密码保险箱，再清理目标 URL 中的内联账号"
        >
          <NmButton size="sm" @click="goMigrateTarget(name)">前往迁移</NmButton>
        </NmSettingsRow>
      </NmSettingsGroup>

      <NmSettingsGroup title="调度与采集">
        <NmSettingsRow title="调度心跳">
          <span class="num" :class="{ bad: stalled }" data-test="heartbeat">
            {{ age === null ? "暂无心跳" : `${Math.round(age)} 秒前` }}
          </span>
          <span v-if="stalled" class="flag bad">调度可能已停滞</span>
        </NmSettingsRow>
        <NmSettingsRow title="积压" :description="`执行中 ${health.scheduler.in_flight}`">
          <span class="num" :class="{ bad: backlogged }" data-test="backlog">{{ health.scheduler.due_backlog }}</span>
          <span v-if="backlogged" class="flag bad">有任务到期未执行</span>
        </NmSettingsRow>
        <NmSettingsRow title="最后成功采集">
          <span class="num">{{ health.last_success_at ?? "7 天内无成功采集" }}</span>
        </NmSettingsRow>
      </NmSettingsGroup>

      <NmSettingsGroup title="本机资源">
        <NmSettingsRow title="存储错误" :description="health.storage_errors.last ? `${health.storage_errors.last.time} ${health.storage_errors.last.target}：${health.storage_errors.last.error}` : ''">
          <span class="num" :class="{ bad: health.storage_errors.count > 0 }">{{ health.storage_errors.count }}</span>
        </NmSettingsRow>
        <NmSettingsRow v-if="health.disk.lost" title="未能保存的检测结果" :description="`从 ${health.disk.lost.since.replace('T', ' ')} 起，这段时间在历史中为无数据`">
          <span class="num bad" data-test="lost">{{ health.disk.lost.count }}</span>
        </NmSettingsRow>
        <NmSettingsRow title="磁盘余量" :description="diskHint">
          <span class="num" :class="{ bad: diskFlag }" data-test="disk">{{ gb(health.disk.free_bytes) }} / {{ gb(health.disk.total_bytes) }}</span>
          <span v-if="diskFlag" class="flag bad">{{ diskFlag }}</span>
        </NmSettingsRow>
        <NmSettingsRow title="历史清理" :description="cleanupHint">
          <span class="num" :class="{ bad: health.disk.cleanup?.error }" data-test="cleanup">{{ cleanupText }}</span>
        </NmSettingsRow>
        <NmSettingsRow title="最近可用备份" :description="health.latest_backup?.problem || (health.latest_backup?.path ?? '')">
          <span v-if="health.latest_backup?.restorable === false">默认恢复不可用</span>
          <span v-else-if="health.latest_backup" class="num">{{ health.latest_backup.created_at ?? "-" }}{{ health.latest_backup.config_only ? " · 仅配置" : "" }}</span>
          <span v-else>暂无可用备份</span>
        </NmSettingsRow>
        <NmSettingsRow title="通知失败" :description="health.notifications.last ? `${health.notifications.last.time} ${health.notifications.last.channel}：${health.notifications.last.error}` : '近 24 小时'">
          <span class="num" :class="{ bad: health.notifications.count_24h > 0 }">{{ health.notifications.count_24h }}</span>
        </NmSettingsRow>
      </NmSettingsGroup>

      <NotificationList :refresh="health" />

      <NmSettingsGroup title="采集结果分类">
        <NmSettingsRow v-for="row in kindRows" :key="row.kind" :title="row.label">
          <span class="num" :data-kind="row.kind">{{ row.count }}</span>
        </NmSettingsRow>
        <NmSettingsRow title="数据过期">
          <span class="num">{{ health.collection.stale }}</span>
        </NmSettingsRow>
      </NmSettingsGroup>

      <NmSettingsGroup v-if="health.collection.unknown_checks.length" title="状态未知的检测项" footer="这些检测项因本机采集问题无法判断，不代表设备故障。">
        <NmSettingsRow v-for="c in health.collection.unknown_checks" :key="`${c.name}-${c.check_type}`" :title="c.name" :description="c.hint">
          <span class="unknown-check">{{ c.label || "未知" }}</span>
        </NmSettingsRow>
      </NmSettingsGroup>

      <NmSettingsGroup title="平台事件">
        <NmSettingsRow v-for="e in health.platform_events.open" :key="e.rule_key" :title="e.title" :description="e.affected.join('、')">
          <span class="flag bad">进行中</span>
        </NmSettingsRow>
        <NmSettingsRow v-for="e in health.platform_events.recent" :key="`${e.rule_key}-${e.opened_at}`" :title="e.title" :description="`${e.opened_at ?? ''} → ${e.closed_at ?? ''}`">
          <span class="muted-text">已恢复</span>
        </NmSettingsRow>
        <NmSettingsRow v-if="!health.platform_events.open.length && !health.platform_events.recent.length" title="暂无平台事件">
          <span class="muted-text">-</span>
        </NmSettingsRow>
      </NmSettingsGroup>
    </template>
  </main>
</template>

<style scoped>
.bad { color: var(--danger); font-weight: 600; }
.flag { font-size: 12px; }
.unknown-check { font-size: 13px; color: var(--warn); font-weight: 600; }
</style>
