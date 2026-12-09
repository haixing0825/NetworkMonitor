import { createRouter, createWebHashHistory, type RouteRecordRaw } from "vue-router";
import OverviewView from "./views/OverviewView.vue";
import TargetsView from "./views/TargetsView.vue";
import ComingSoonView from "./views/ComingSoonView.vue";
import NocWallView from "./views/NocWallView.vue";
import TopologyView from "./views/TopologyView.vue";
import { isReadonlyMode } from "./api/client";

// Hash history: the daemon serves the SPA only at "/", so a reload of any view
// must not ask the server for another path.
export const routes: RouteRecordRaw[] = [
  // The LAN read-only page is a wall display first.
  { path: "/", redirect: () => (isReadonlyMode() ? "/noc" : "/targets") },
  { path: "/overview", name: "overview", component: OverviewView, meta: { title: "概览" } },
  { path: "/targets", name: "targets", component: TargetsView, meta: { title: "目标" } },
  { path: "/topology", name: "topology", component: TopologyView, meta: { title: "拓扑" } },
  { path: "/noc", name: "noc", component: NocWallView, meta: { title: "大屏", immersive: true } },
  { path: "/tools", name: "tools", component: ComingSoonView, meta: { title: "工具", localOnly: true } },
  { path: "/data", name: "data", component: ComingSoonView, meta: { title: "数据与报告", localOnly: true } },
  { path: "/settings", name: "settings", component: ComingSoonView, meta: { title: "设置", localOnly: true } },
  { path: "/:pathMatch(.*)*", redirect: "/" },
];

export function createAppRouter() {
  return createRouter({ history: createWebHashHistory(), routes });
}
