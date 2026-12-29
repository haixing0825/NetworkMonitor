import { createRouter, createWebHashHistory, type Router, type RouteRecordRaw } from "vue-router";
import OverviewView from "./views/OverviewView.vue";
import TargetsView from "./views/TargetsView.vue";
import AlertsView from "./views/AlertsView.vue";
import DataReportsView from "./views/DataReportsView.vue";
import SettingsView from "./views/SettingsView.vue";
import ToolsView from "./views/ToolsView.vue";
import NocWallView from "./views/NocWallView.vue";
import TopologyView from "./views/TopologyView.vue";
import HealthView from "./views/HealthView.vue";
import InspectionsView from "./views/InspectionsView.vue";
import { isReadonlyMode } from "./api/client";

// Hash history: the daemon serves the SPA only at "/", so a reload of any view
// must not ask the server for another path.
export const routes: RouteRecordRaw[] = [
  // The LAN read-only page is a wall display first.
  // The local daemon injects window.__NM_STARTUP__ from the startup_view setting.
  { path: "/", redirect: () => (isReadonlyMode() || window.__NM_STARTUP__ === "noc" ? "/noc" : "/targets") },
  { path: "/overview", name: "overview", component: OverviewView, meta: { title: "概览" } },
  { path: "/targets", name: "targets", component: TargetsView, meta: { title: "设备资产" } },
  { path: "/topology", name: "topology", component: TopologyView, meta: { title: "监控拓扑" } },
  { path: "/alerts", name: "alerts", component: AlertsView, meta: { title: "告警中心", localOnly: true } },
  { path: "/noc", name: "noc", component: NocWallView, meta: { title: "监控大屏", immersive: true } },
  { path: "/tools", name: "tools", component: ToolsView, meta: { title: "运维工具", localOnly: true } },
  { path: "/inspections", name: "inspections", component: InspectionsView, meta: { title: "SNMP 巡检", localOnly: true } },
  { path: "/health", name: "health", component: HealthView, meta: { title: "平台健康", localOnly: true } },
  { path: "/data", name: "data", component: DataReportsView, meta: { title: "运维报告", localOnly: true } },
  { path: "/settings", name: "settings", component: SettingsView, meta: { title: "系统设置", localOnly: true } },
  { path: "/:pathMatch(.*)*", redirect: "/" },
];

/** The LAN read-only page has no management API: local-only routes fall back to the wall. */
export function installGuards(router: Router): Router {
  router.beforeEach((to) => (to.meta.localOnly && isReadonlyMode() ? "/noc" : true));
  return router;
}

export function createAppRouter() {
  return installGuards(createRouter({ history: createWebHashHistory(), routes }));
}
