/** Collection-result kinds; identical to KIND_LABELS in app/core/result_kinds.py. */
export const KIND_LABELS: Record<string, [label: string, hint: string]> = {
  ok: ["正常", ""],
  timeout: ["无响应", "目标在超时时间内没有响应"],
  refused: ["拒绝或不可达", "目标拒绝连接、不可达，或返回内容不符合要求"],
  dns_fail: ["域名解析失败", "本机无法解析该域名，请检查本机 DNS 设置；这不代表设备故障"],
  tool_missing: ["缺少系统命令", "本机缺少 ping 命令，请安装后重试，或改用 TCP 检测"],
  permission: ["权限不足", "当前账户没有发送 ICMP 的权限，请以管理员身份运行或授予相应权限"],
  internal: ["采集异常", "采集器内部错误或执行超时，详见日志"],
};

export function kindLabel(kind: string | undefined | null): string {
  return (kind && KIND_LABELS[kind]?.[0]) || "";
}

export function kindHint(kind: string | undefined | null): string {
  return (kind && KIND_LABELS[kind]?.[1]) || "";
}

/** Text for a row whose status is unknown: the kind label, else 未知 (stale rows carry 数据过期). */
export function unknownText(row: { error_kind_label?: string }): string {
  return String(row.error_kind_label || "未知");
}

/** Tooltip for an unknown row: backend hint, else the local hint for its kind (LAN rows carry no hint). */
export function unknownHint(row: { error_kind?: string; error_kind_hint?: string }): string {
  return String(row.error_kind_hint || kindHint(row.error_kind) || "");
}
