/** How a period divides, in percent; null: not enough data. The names are those of the API. */
export interface Shares {
  availability: number | null;
  clear_availability: number | null;
  coverage: number | null;
  unknown_share: number | null;
  maintenance_share: number | null;
}

export const NO_DATA = "数据不足";

export function percentText(value: number | null | undefined): string {
  return value === null || value === undefined ? NO_DATA : `${value.toFixed(2)}%`;
}

export const SHARE_LABELS: [keyof Shares, string, string][] = [
  ["availability", "可用率", "正常时长 ÷（正常时长 + 故障时长），不含未知"],
  ["clear_availability", "扣除维护后", "同上，去掉维护期间"],
  ["coverage", "覆盖率", "有明确结果（正常或故障）的时长占全部时长的比例"],
  ["unknown_share", "未知", "没有检测，或检测结果无法判断的时长占比"],
  ["maintenance_share", "维护", "处于维护窗口内的时长占比"],
];

/** A share of results as text; an outage never disappears by rounding. */
export function countPercent(share: number): string {
  const text = (share * 100).toFixed(1);
  return `${text === "100.0" && share < 1 ? "99.9" : text}%`;
}

/** Share of "up" among the results that say something; null without any. */
export function upShare(counts: { up: number; down?: number; total: number }): number | null {
  const known = counts.up + (counts.down ?? counts.total - counts.up);
  return known > 0 ? counts.up / known : null;
}
