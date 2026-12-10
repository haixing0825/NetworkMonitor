<script setup lang="ts">
import { onBeforeUnmount, onMounted, ref, watch } from "vue";
import * as echarts from "echarts/core";
import { LineChart } from "echarts/charts";
import { GridComponent, MarkLineComponent, TooltipComponent } from "echarts/components";
import { CanvasRenderer } from "echarts/renderers";

echarts.use([LineChart, GridComponent, TooltipComponent, MarkLineComponent, CanvasRenderer]);

export interface TrendPoint {
  time: string;
  value: number | null;
}

const props = withDefaults(
  defineProps<{ points: TrendPoint[]; unit: string; label: string; color?: string; threshold?: number | null; height?: number }>(),
  { color: "#0066CC", threshold: null, height: 168 },
);

const el = ref<HTMLDivElement | null>(null);
let chart: echarts.ECharts | null = null;
let observer: ResizeObserver | null = null;

function option(): echarts.EChartsCoreOption {
  return {
    animation: false,
    grid: { left: 44, right: 12, top: 12, bottom: 24 },
    tooltip: {
      trigger: "axis",
      valueFormatter: (v: unknown) => (v === null || v === undefined ? "-" : `${Number(v).toFixed(1)} ${props.unit}`),
    },
    xAxis: {
      type: "category",
      data: props.points.map((p) => p.time.replace("T", " ").slice(5, 16)),
      axisLabel: { color: "#6E6E73", fontSize: 12, hideOverlap: true },
      axisLine: { lineStyle: { color: "rgba(0,0,0,0.13)" } },
      axisTick: { show: false },
    },
    yAxis: {
      type: "value",
      name: "",
      axisLabel: { color: "#6E6E73", fontSize: 12, formatter: (v: number) => `${v}` },
      splitLine: { lineStyle: { color: "rgba(0,0,0,0.06)" } },
    },
    series: [{
      name: props.label,
      type: "line",
      data: props.points.map((p) => p.value),
      connectNulls: false,
      showSymbol: false,
      lineStyle: { width: 1.6, color: props.color },
      itemStyle: { color: props.color },
      areaStyle: { color: props.color, opacity: 0.06 },
      markLine: props.threshold
        ? { silent: true, symbol: "none", lineStyle: { color: "#B25000", type: "dashed" }, data: [{ yAxis: props.threshold }], label: { show: false } }
        : undefined,
    }],
  };
}

onMounted(() => {
  if (!el.value) return;
  try {
    chart = echarts.init(el.value, undefined, { renderer: "canvas" });
    chart.setOption(option());
    observer = new ResizeObserver(() => chart?.resize());
    observer.observe(el.value);
  } catch {
    chart = null; // no canvas (e.g. unit tests): the summary numbers still show
  }
});

watch(() => [props.points, props.threshold, props.unit], () => chart?.setOption(option(), true), { deep: true });

onBeforeUnmount(() => {
  observer?.disconnect();
  chart?.dispose();
  chart = null;
});
</script>

<template>
  <div class="trend">
    <div v-if="!points.some((p) => p.value !== null)" class="trend-empty" :style="{ height: `${height}px` }">所选时段内暂无{{ label }}数据</div>
    <div v-show="points.some((p) => p.value !== null)" ref="el" class="trend-canvas" :style="{ height: `${height}px` }" role="img" :aria-label="`${label}趋势图`" />
  </div>
</template>

<style scoped>
.trend-canvas { width: 100%; }
.trend-empty { display: flex; align-items: center; justify-content: center; color: var(--ink-secondary); font-size: 12.5px; }
</style>
