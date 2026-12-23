// What the user may decide about a target that could be a device that is already there (V4.2 R4.2).
export type Action = "update" | "same_asset" | "separate" | "unclaimed" | "skip";

export interface ImportConflict { kind: string; label: string; key: string; name: string; address: string; check_type: string; actions: Action[] }
export interface ImportItem { index: number; name: string; address: string; check_type: string; exists?: boolean; conflicts: ImportConflict[] }
export interface UnclaimedMark { kind: string; label: string; check_id: string; name: string; address: string; check_type: string }

export interface Choice { value: string; label: string }
/** One line of the list: a target, what it may be, and what can be chosen. */
export interface Question { id: string; name: string; address: string; check_type: string; hints: string[]; choices: Choice[] }

const PLAIN: Record<"separate" | "unclaimed" | "skip", string> = {
  unclaimed: "先导入并监控，稍后认领", separate: "是另一台设备", skip: "不导入",
};
const which = (other: { name: string; address: string }) => `「${other.name}」（${other.address}）`;
const hint = (other: { label: string; name: string; address: string }) => `${other.label}：${which(other)}`;
const sameCheck = (other: { name: string; address: string }) => `就是${which(other)}，沿用它的历史`;
const sameAsset = (other: { name: string; address: string }) => `与${which(other)}是同一台设备，检查项不同`;
const encode = (action: Action, other = "") => (other ? `${action}\n${other}` : action);

export function questionOf(item: ImportItem): Question {
  const plain = (["unclaimed", "separate", "skip"] as const).filter((action) => item.conflicts.some((c) => c.actions.includes(action)));
  return {
    id: String(item.index), name: item.name, address: item.address, check_type: item.check_type,
    hints: item.conflicts.map(hint),
    choices: [
      ...plain.filter((action) => action === "unclaimed").map((action) => ({ value: encode(action), label: PLAIN[action] })),
      ...item.conflicts.flatMap((c) => [
        ...(c.actions.includes("update") ? [{ value: encode("update", c.key), label: sameCheck(c) }] : []),
        ...(c.actions.includes("same_asset") ? [{ value: encode("same_asset", c.key), label: sameAsset(c) }] : []),
      ]),
      ...plain.filter((action) => action !== "unclaimed").map((action) => ({ value: encode(action), label: PLAIN[action] })),
    ],
  };
}

export function decisionsOf(chosen: Record<string, string>): Record<string, { action: Action; with?: string }> {
  return Object.fromEntries(Object.entries(chosen).map(([index, value]) => {
    const [action, other] = value.split("\n");
    return [index, other ? { action: action as Action, with: other } : { action: action as Action }];
  }));
}

export function claimQuestion(row: { key: string; name: string; address: string; check_type: string }, marks: UnclaimedMark[]): Question {
  return {
    id: row.key, name: row.name, address: row.address, check_type: row.check_type, hints: marks.map(hint),
    choices: [
      { value: "", label: "暂不处理" },
      { value: "separate", label: PLAIN.separate },
      ...marks.flatMap((mark) => [
        ...(mark.kind === "other_protocol" ? [] : [{ value: encode("update", mark.check_id), label: sameCheck(mark) }]),
        { value: encode("same_asset", mark.check_id), label: sameAsset(mark) },
      ]),
    ],
  };
}

export function claimsOf(chosen: Record<string, string>): { key: string; action: Action; check_id?: string }[] {
  return Object.entries(chosen).filter(([, value]) => value).map(([key, value]) => {
    const [action, check] = value.split("\n");
    return check ? { key, action: action as Action, check_id: check } : { key, action: action as Action };
  });
}
