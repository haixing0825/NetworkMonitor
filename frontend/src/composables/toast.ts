import { reactive } from "vue";

export interface ToastState {
  message: string;
  tone: "info" | "error";
  visible: boolean;
}

export const toastState = reactive<ToastState>({ message: "", tone: "info", visible: false });
let hideTimer: ReturnType<typeof setTimeout> | null = null;

/** Bottom capsule toast (spec §7.5). Errors stay a little longer. */
export function showToast(message: string, tone: ToastState["tone"] = "info"): void {
  toastState.message = message;
  toastState.tone = tone;
  toastState.visible = true;
  if (hideTimer) clearTimeout(hideTimer);
  hideTimer = setTimeout(() => { toastState.visible = false; }, tone === "error" ? 5000 : 2600);
}

export function toastError(error: unknown, prefix = ""): void {
  const text = error instanceof Error ? error.message : String(error);
  showToast(prefix ? `${prefix}：${text}` : text, "error");
}
