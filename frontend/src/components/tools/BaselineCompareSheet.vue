<script setup lang="ts">
import { ref, watch } from "vue";
import { api } from "../../api/client";
import { showToast, toastError } from "../../composables/toast";
import NmButton from "../ui/NmButton.vue";
import NmSheet from "../ui/NmSheet.vue";

interface BaselineInfo { exists: boolean; label?: string; created_at?: string; count?: number }
interface Change { name: string; address: string; before?: string; after?: string; error?: string }
interface CompareResult { baseline_time: string; baseline_label: string; compared_at: string; total_checked: number; unchanged_up: number; new_failures: Change[]; recovered: Change[]; still_down: Change[]; port_regressions: string[] }

const open = defineModel<boolean>("open", { default: false });
const info = ref<BaselineInfo | null>(null);
const label = ref("");
const busy = ref<"" | "capture" | "compare">("");
const result = ref<CompareResult | null>(null);
const STATUS: Record<string, string> = { up: "正常", down: "故障", unknown: "无数据", disabled: "已停用" };
const fmt = (t?: string) => (t ? t.replace("T", " ") : "—");

async function load(): Promise<void> {
  try {
    info.value = await api.get<BaselineInfo>("/tools/baseline");
  } catch (e) {
    toastError(e, "读取基线失败");
  }
}
watch(open, (v) => { if (v) void load(); }, { immediate: true });

async function capture(): Promise<void> {
  busy.value = "capture";
  try {
    const r = await api.post<{ label: string; created_at: string; count: number }>("/tools/baseline/capture", { label: label.value });
    info.value = { exists: true, ...r };
    result.value = null;
    showToast(`已保存基线快照（${r.count} 个目标）`);
  } catch (e) {
    toastError(e, "拍摄基线失败");
  } finally {
    busy.value = "";
  }
}
async function compare(): Promise<void> {
  busy.value = "compare";
  try {
    result.value = await api.post<CompareResult>("/tools/baseline/compare");
  } catch (e) {
    toastError(e, "对比失败");
  } finally {
    busy.value = "";
  }
}
</script>

<template>
  <NmSheet v-model:open="open" title="割接基线对比" :width="620" description="割接或维护前拍下全网状态快照；完成后对比，立刻看到哪些设备新出故障、哪些恢复、哪些关键端口掉线。">
    <section class="sheet-section">
      <h3>1. 割接前：拍摄基线</h3>
      <p class="form-hint">{{ info?.exists ? `当前基线：${info.label || fmt(info.created_at)} · ${info.count} 个目标` : "还没有基线快照。" }}</p>
      <div class="inline-actions">
        <input v-model="label" class="nm-input grow" maxlength="100" placeholder="基线名称（可选），如：核心交换机升级前" aria-label="基线名称" />
        <NmButton :loading="busy === 'capture'" @click="capture">{{ info?.exists ? "重新拍摄" : "拍摄基线" }}</NmButton>
      </div>
    </section>
    <section class="sheet-section">
      <h3>2. 割接后：对比当前状态</h3>
      <div class="inline-actions"><NmButton variant="primary" :disabled="!info?.exists" :loading="busy === 'compare'" @click="compare">开始对比</NmButton></div>
    </section>
    <template v-if="result">
      <div class="kpis">
        <div><span>对比目标</span><b class="num">{{ result.total_checked }}</b></div>
        <div><span>保持正常</span><b class="num ok">{{ result.unchanged_up }}</b></div>
        <div><span>新增故障</span><b class="num bad">{{ result.new_failures.length }}</b></div>
        <div><span>已恢复</span><b class="num">{{ result.recovered.length }}</b></div>
      </div>
      <section v-if="result.new_failures.length" class="sheet-section">
        <h3 class="bad">新增故障</h3>
        <table class="data-table"><tbody>
          <tr v-for="c in result.new_failures" :key="c.name + c.address"><td>{{ c.name }}<div class="num muted-text">{{ c.address }}</div></td><td>{{ STATUS[c.before ?? ""] ?? c.before }} → {{ STATUS[c.after ?? ""] ?? c.after }}</td><td class="muted-text">{{ c.error }}</td></tr>
        </tbody></table>
      </section>
      <section v-if="result.port_regressions.length" class="sheet-section">
        <h3 class="bad">端口回退</h3>
        <ul class="plain"><li v-for="p in result.port_regressions" :key="p">{{ p }}</li></ul>
      </section>
      <section v-if="result.still_down.length" class="sheet-section">
        <h3>割接前后都处于故障</h3>
        <table class="data-table"><tbody>
          <tr v-for="c in result.still_down" :key="c.name + c.address"><td>{{ c.name }}</td><td class="muted-text">{{ c.error }}</td></tr>
        </tbody></table>
      </section>
      <section v-if="result.recovered.length" class="sheet-section">
        <h3>已恢复</h3>
        <ul class="plain"><li v-for="c in result.recovered" :key="c.name + c.address">{{ c.name }}（{{ c.address }}）</li></ul>
      </section>
      <p v-if="!result.new_failures.length && !result.port_regressions.length" class="form-hint ok">✓ 没有发现新增故障或端口回退。</p>
    </template>
  </NmSheet>
</template>

<style scoped>
.grow { flex: 1; }
.kpis { display: grid; grid-template-columns: repeat(4, 1fr); gap: 10px; margin-bottom: 18px; }
.kpis div { display: flex; flex-direction: column; gap: 2px; padding: 10px 12px; border: 1px solid var(--line); border-radius: var(--r-control); }
.kpis span { font-size: 12px; color: var(--ink-secondary); }
.kpis b { font-size: 20px; font-weight: 700; }
.ok { color: var(--ok); }
.bad { color: var(--danger); }
.plain { margin: 0; padding-left: 18px; font-size: 13px; line-height: 1.7; }
</style>
