import type { Maintenance, MaintenanceWindow, TargetRow } from "../types/monitor";

// Times travel as UTC ("…Z") and are shown and typed in the local time of this computer.
export const WEEKDAYS = ["周一", "周二", "周三", "周四", "周五", "周六", "周日"]; // 0 is Monday, as in the backend
export const NO_GROUP = "默认";

const pad = (n: number) => String(n).padStart(2, "0");
const clock = (d: Date) => `${pad(d.getHours())}:${pad(d.getMinutes())}`;

export function toLocalInput(utc: string | null | undefined): string {
  const d = new Date(utc ?? "");
  if (!utc || Number.isNaN(d.getTime())) return "";
  return `${d.getFullYear()}-${pad(d.getMonth() + 1)}-${pad(d.getDate())}T${clock(d)}`;
}

export function fromLocalInput(text: string): string | null {
  const d = new Date(text);
  return !text || Number.isNaN(d.getTime()) ? null : d.toISOString().replace(/\.\d+Z$/, "Z");
}

function moment(utc: string, now: Date): string {
  const d = new Date(utc);
  if (Number.isNaN(d.getTime())) return utc;
  if (d.toDateString() === now.toDateString()) return clock(d);
  const day = `${pad(d.getMonth() + 1)}-${pad(d.getDate())}`;
  return `${d.getFullYear() === now.getFullYear() ? "" : `${d.getFullYear()}-`}${day} ${clock(d)}`;
}

/** "维护中 · 至 02:00", with the reason unless the window is for this very device. */
export function maintenanceText(m: Maintenance | null | undefined, now: Date = new Date()): string {
  if (!m) return "";
  const until = m.until ? `维护中 · 至 ${moment(m.until, now)}` : "长期维护";
  return m.scope === "target" ? until : `${until}（${m.label}）`;
}

/** What to say after muting or unmuting: a window of the device, its group or all may go on. */
export function muteResult(row: TargetRow | undefined, unmuted: boolean, done: string): string {
  return unmuted && row?.maintenance
    ? `${done}，但设备仍在${maintenanceText(row.maintenance).replace("维护中 · ", "维护中，")}；可在“设置 → 维护窗口”中修改`
    : done;
}

/** When a window applies: "每天 22:00–次日 02:00". */
export function windowTimes(w: MaintenanceWindow, now: Date = new Date()): string {
  const start = new Date(w.start_utc);
  const end = new Date(w.end_utc);
  if (w.repeat === "once") return `${moment(w.start_utc, now)} 至 ${moment(w.end_utc, now)}`;
  const midnight = (d: Date) => new Date(d.getFullYear(), d.getMonth(), d.getDate()).getTime();
  const days = Math.round((midnight(end) - midnight(start)) / 86_400_000);
  const until = w.until_utc ? `，重复到 ${moment(w.until_utc, now)}` : "";
  const every = w.repeat === "daily" ? "每天" : `每${w.days.map((d) => WEEKDAYS[d]).join("、")}`;
  return `${every} ${clock(start)}–${days === 0 ? "" : days === 1 ? "次日 " : `${days} 天后 `}${clock(end)}${until}`;
}

export function windowScope(w: MaintenanceWindow): string {
  const none = w.matched ? "" : "（匹配 0 台设备）";
  if (w.scope === "global") return `全部设备${none}`;
  if (w.scope === "group") return `分组「${w.ref}」${none}`;
  return w.matched ? w.ref_label : `${w.ref_label}（设备已不存在）`;
}

export interface WindowForm {
  scope: string;
  ref: string;
  start: string;
  end: string;
  repeat: string;
  days: number[];
  until: string;
  note: string;
}

/** What is wrong with the form, for the user; "" when it can be sent. */
export function formProblem(form: WindowForm): string {
  if (form.scope === "target" && !form.ref) return "请选择要维护的设备。";
  if (form.scope === "group" && !form.ref) return "请选择要维护的分组。";
  const [start, end] = [new Date(form.start).getTime(), new Date(form.end).getTime()];
  if (Number.isNaN(start) || Number.isNaN(end)) return "请填写开始和结束时间。";
  if (end <= start) return "结束时间必须晚于开始时间。";
  const day = 86_400_000;
  if (form.repeat === "daily" && end - start >= day) return "每天重复的维护必须短于 24 小时。";
  if (form.repeat === "weekly" && end - start >= 7 * day) return "每周重复的维护必须短于 7 天。";
  if (form.repeat === "weekly" && !form.days.length) return "请选择每周重复的日期。";
  if (form.repeat !== "once" && form.until && new Date(form.until).getTime() <= start) return "重复截止时间必须晚于首次开始时间。";
  return "";
}

export function formBody(form: WindowForm): Record<string, unknown> {
  return {
    scope: form.scope, ref: form.scope === "global" ? "" : form.ref, repeat: form.repeat, note: form.note,
    start_utc: fromLocalInput(form.start), end_utc: fromLocalInput(form.end),
    days: form.repeat === "weekly" ? [...form.days].sort() : [],
    until_utc: form.repeat === "once" ? null : fromLocalInput(form.until),
  };
}
