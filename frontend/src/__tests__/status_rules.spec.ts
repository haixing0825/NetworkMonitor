import { describe, expect, it } from "vitest";
import { categoryOf, compareRows, faultReason, uiStatus } from "../utils/status";
import type { TargetRow } from "../types/monitor";

const row = (over: Partial<TargetRow>): TargetRow => ({ key: "k", name: "n", address: "a", check_type: "ping", status: "up", ...over });

describe("status rules", () => {
  it("derives suppressed, warn, disabled and stale-unknown states", () => {
    expect(uiStatus(row({ status: "down", down_ancestor: "核心" }))).toBe("suppressed");
    expect(uiStatus(row({ status: "down" }))).toBe("down");
    expect(uiStatus(row({ status: "up", warnings: ["响应缓慢"] }))).toBe("warn");
    expect(uiStatus(row({ status: "up" }))).toBe("up");
    expect(uiStatus(row({ status: "up", enabled: false }))).toBe("disabled");
    expect(uiStatus(row({ status: "weird" }))).toBe("unknown");
  });

  it("orders root-cause faults first, then suppressed, warnings, unknown, normal, disabled", () => {
    const rows = [
      row({ name: "e", status: "up", enabled: false }),
      row({ name: "d", status: "up" }),
      row({ name: "c", status: "unknown" }),
      row({ name: "b", status: "up", warnings: ["x"] }),
      row({ name: "a2", status: "down", down_ancestor: "a1" }),
      row({ name: "a1", status: "down" }),
    ];
    expect(rows.sort(compareRows).map((r) => r.name)).toEqual(["a1", "a2", "b", "c", "d", "e"]);
  });

  it("explains the row: fault reason, upstream root cause, warnings, else key metrics", () => {
    expect(faultReason(row({ status: "down", error_msg: "ICMP 超时" }))).toBe("ICMP 超时");
    expect(faultReason(row({ status: "down", down_ancestor: "核心SW" }))).toContain("核心SW");
    expect(faultReason(row({ status: "up", warnings: ["响应缓慢", "CPU 高"] }))).toBe("响应缓慢；CPU 高");
    expect(faultReason(row({ status: "up", detail: "CPU 12%" }))).toBe("CPU 12%");
  });

  it("buckets targets into the segmented categories", () => {
    expect(categoryOf(row({ check_type: "http" }))).toBe("web");
    expect(categoryOf(row({ check_type: "snmp", device_role: "server" }))).toBe("server");
    expect(categoryOf(row({ check_type: "tcp" }))).toBe("server");
    expect(categoryOf(row({ check_type: "snmp", device_role: "switch" }))).toBe("network");
    expect(categoryOf(row({ check_type: "ping" }))).toBe("network");
  });
});

import { sentinelSummary } from "../utils/status";

describe("sentinel pill", () => {
  it("never reports 'all normal' while results are still pending (spec §7.6 first run)", () => {
    expect(sentinelSummary([row({ status: "unknown" }), row({ status: "unknown" })], false)).toMatchObject({ tone: "unknown", text: "等待首轮检测结果" });
    expect(sentinelSummary([row({ status: "up" }), row({ status: "unknown" })], false)).toMatchObject({ tone: "unknown", text: "1 个正常 · 1 个等待结果" });
    expect(sentinelSummary([row({ status: "up" }), row({ status: "up", enabled: false })], false)).toMatchObject({ tone: "ok", text: "全部 1 个目标运行正常" });
  });

  it("puts faults before warnings and pause before everything", () => {
    const rows = [row({ status: "down" }), row({ status: "down", down_ancestor: "x" }), row({ status: "up", warnings: ["w"] })];
    expect(sentinelSummary(rows, false)).toMatchObject({ tone: "down", text: "2 项故障 · 1 台受上游影响" });
    expect(sentinelSummary([row({ status: "up", warnings: ["w"] })], false)).toMatchObject({ tone: "warn", text: "1 项预警" });
    expect(sentinelSummary(rows, true)).toMatchObject({ tone: "paused", text: "监控已暂停" });
    expect(sentinelSummary([], false)).toMatchObject({ tone: "unknown", text: "暂无监控目标" });
  });
});
