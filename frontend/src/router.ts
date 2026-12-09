import { createRouter, createWebHashHistory, type RouteRecordRaw } from "vue-router";
import OverviewView from "./views/OverviewView.vue";
import TargetsView from "./views/TargetsView.vue";
import ComingSoonView from "./views/ComingSoonView.vue";

// Hash history: the daemon serves the SPA only at "/", so a reload of any view
// must not ask the server for another path.
export const routes: RouteRecordRaw[] = [
  { path: "/", redirect: "/targets" },
  { path: "/overview", name: "overview", component: OverviewView, meta: { title: "概览" } },
  { path: "/targets", name: "targets", component: TargetsView, meta: { title: "目标" } },
  { path: "/topology", name: "topology", component: ComingSoonView, meta: { title: "拓扑" } },
  { path: "/noc", name: "noc", component: ComingSoonView, meta: { title: "大屏", immersive: true } },
  { path: "/tools", name: "tools", component: ComingSoonView, meta: { title: "工具", localOnly: true } },
  { path: "/data", name: "data", component: ComingSoonView, meta: { title: "数据与报告", localOnly: true } },
  { path: "/settings", name: "settings", component: ComingSoonView, meta: { title: "设置", localOnly: true } },
  { path: "/:pathMatch(.*)*", redirect: "/targets" },
];

export function createAppRouter() {
  return createRouter({ history: createWebHashHistory(), routes });
}
