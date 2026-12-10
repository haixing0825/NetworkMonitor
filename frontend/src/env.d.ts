declare module "*.vue" {
  import type { DefineComponent } from "vue";
  const component: DefineComponent<object, object, unknown>;
  export default component;
}
interface Window {
  __NM_MODE__?: "local" | "readonly";
  /** Where "/" opens in the local app (startup_view setting). */
  __NM_STARTUP__?: "noc" | "targets";
}
