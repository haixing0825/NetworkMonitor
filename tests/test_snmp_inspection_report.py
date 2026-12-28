"""The report of an SNMP inspection: counts, comparison with yesterday, texts and their limits (Task 7)."""
from __future__ import annotations

import unittest

from app.core.snmp_inspection.report_builder import (
    CHANNEL_SEGMENT_LIMITS, RESEND_PREFIX_RESERVE_BYTES, attach_yesterday_diffs, compute_summary_counts, decide_delivery_mode,
    prepend_resend_header, render_report_segments,
)

RAW = "Huawei Versatile Routing Platform Software secret-banner"


def ok(value, **more):
    return {"state": "ok", "value": value, **more}


def item(name="接入", status="valid", conclusion="normal", *, metrics=None, tags=(), ref=None, **changes):
    if metrics is None:
        metrics = {"identity": ok("SW", vendor="华为 (Huawei VRP)", model="S5735", version="V200R019C10"), "uptime": ok("12天3小时", seconds=1),
                   "cpu": ok(20.0, unit="%", threshold=90), "critical_ports": ok({"GE1/0/1": "UP"}, down=[], unread=[], missing=[])}
    return {
        "target_ref": ref or name, "asset_id": "", "target_key": f"{name}|10.0.0.9|snmp", "target_name": name, "display_name": name,
        "target_group": "机房", "target_addr": "10.0.0.9", "device_role": "switch", "collection_status": status,
        "conclusion": conclusion if status == "valid" else "", "tags_json": list(tags), "in_maintenance": 0,
        "started_at": "2026-12-28T08:00:01", "finished_at": "2026-12-28T08:00:05", "latency_ms": 2.0, "uptime_ticks": 105_000_000,
        "error_kind": "", "error_msg": "", "metrics_json": metrics if status == "valid" else {}, "diff_json": {}, **changes}


def run(**changes):
    return {"run_id": "r1", "plan_name": "早班巡检", "slot_time": "08:00", "plan_date": "2026-12-28", "started_at": "2026-12-28T08:00:00",
            "finished_at": "2026-12-28T08:03:10", "config_snapshot_json": {"scope_label": "核心机房"}, **changes}


def sample():
    """The four devices of the requirements: normal, warning, a critical port down, no answer."""
    return [
        item("正常机"),
        item("资源机", conclusion="warning", tags=["cpu_high"], metrics={"cpu": ok(92.0, unit="%", threshold=90), "mem": ok(41.0, unit="%", threshold=90)}),
        item("断口机", conclusion="abnormal", tags=["critical_port_down"], metrics={
            "critical_ports": ok({"GE1/0/24": "DOWN", "GE1/0/1": "UP"}, down=["GE1/0/24"], unread=[], missing=[])}),
        # Old values that must never show up:
        {**item("超时机", "failed", error_kind="timeout", error_msg="超时（也可能是团体字错误）"), "metrics_json": {"cpu": ok(13.0, unit="%")}},
    ]


def render(items, mode="summary", channel="preview", hide=True, **options):
    return render_report_segments(options.pop("run", run()), items, channel=channel, report_mode=mode, hide_address=hide, **options)


def text_of(segments):
    return "\n".join(segment["content_markdown"] for segment in segments)


class CountTests(unittest.TestCase):
    def test_counts_add_up_or_it_is_an_error(self):
        counts = compute_summary_counts([*sample(), item("b", "skipped"), item("c", "cutoff_incomplete"), item("d", conclusion="data_incomplete")])
        self.assertEqual(counts, {"planned": 7, "valid": 4, "failed": 1, "cutoff_incomplete": 1, "skipped": 1,
                                  "abnormal": 1, "warning": 1, "data_incomplete": 1, "normal": 1})
        self.assertEqual(set(compute_summary_counts([]).values()), {0})
        for wrong in ({**item(), "conclusion": ""}, {**item(), "collection_status": "lost"}):
            with self.subTest(wrong["collection_status"]), self.assertRaises(AssertionError):
                compute_summary_counts([wrong])

    def test_mode_b_all_normal_uses_short_report_and_empty_suppresses_push(self):
        def decide(items, mode="detailed", always=True):
            return decide_delivery_mode(compute_summary_counts(items), report_mode=mode, send_when_all_normal=always)

        for mode in ("summary", "detailed"):
            with self.subTest(mode):
                self.assertEqual(decide([item("a"), item("b")], mode), "all_normal_short")
                self.assertEqual(decide([item("a")], mode, always=False), "suppressed_normal")
                self.assertEqual(decide(sample(), mode, always=False), mode)
                self.assertEqual(decide([item("a"), item("b", "skipped")], mode), mode)
                for nothing in ([], [item("a", "skipped")], [item("a", "failed"), item("b", "failed")], [item("a", "failed"), item("b", "cutoff_incomplete")]):
                    self.assertEqual(decide(nothing, mode), "suppressed_empty")
                segments = render([item("a"), item("b")], mode)
                self.assertEqual((len(segments), segments[0]["report_mode"]), (1, "all_normal_short"))
                self.assertIn("核心机房早班巡检完成，2 台全部采集成功，未发现已配置项目异常，关键口无新增中断。采集时间 08:00–08:03。",
                              segments[0]["content_markdown"])
        for items in ([], [item("a", "skipped")]):
            self.assertNotIn("全部采集成功", text_of(render(items)))


class DiffTests(unittest.TestCase):
    DAY = 86_400.0
    HOUR = 360_000

    def diff(self, now, before, elapsed=DAY):
        return attach_yesterday_diffs([now], {before["target_ref"]: before} if before else {}, elapsed_seconds=elapsed)[0]

    def rebooted(self, before, now, elapsed=DAY):
        found = self.diff(item(uptime_ticks=now), item(uptime_ticks=before), elapsed)
        self.assertEqual("suspected_reboot" in found["tags_json"], found["diff_json"]["suspected_reboot"])
        return found["diff_json"]["suspected_reboot"]

    def test_reboot_detection_short_uptime_and_497_day_wrap(self):
        day = 24 * self.HOUR
        self.assertTrue(self.rebooted(self.HOUR, 23 * self.HOUR))
        self.assertTrue(self.rebooted(100 * day, 5_000))
        self.assertFalse(self.rebooted(self.HOUR, 25 * self.HOUR))
        self.assertFalse(self.rebooted(2**32 - 10_000, day - 10_000))  # the counter starts again after 497 days
        self.assertFalse(self.rebooted(day, 2 * day - 299 * 100))
        self.assertTrue(self.rebooted(day, 2 * day - 301 * 100))
        self.assertFalse(self.rebooted(day, 2 * day + 200 * 100))  # its clock runs a little fast

    def test_a_reboot_is_not_hidden_in_the_report_that_all_is_well(self):
        found = self.diff(item(uptime_ticks=23 * self.HOUR), item(uptime_ticks=self.HOUR))
        self.assertEqual(found["conclusion"], "warning")
        self.assertIn("疑似重启", text_of(render([found])))

    def test_without_the_time_between_the_items_say_it_themselves(self):
        before = item(uptime_ticks=self.HOUR, started_at="2026-12-27T08:00:01")
        self.assertTrue(self.diff(item(uptime_ticks=23 * self.HOUR), before, None)["diff_json"]["suspected_reboot"])
        self.assertFalse(self.diff(item(uptime_ticks=25 * self.HOUR), before, None)["diff_json"]["suspected_reboot"])
        self.assertIsNone(self.diff(item(), item(started_at=None), None)["diff_json"]["suspected_reboot"])

    def test_percentages_differ_by_points_and_only_from_a_real_value(self):
        now = item(conclusion="warning", metrics={"cpu": ok(92.0, unit="%", threshold=90), "temperature": ok(40.0, unit="℃", threshold=75)})
        before = item(metrics={"cpu": ok(80.0, unit="%"), "temperature": ok(43.0, unit="℃")})
        found = self.diff(now, before)
        self.assertEqual((found["diff_json"]["cpu"]["change"], found["diff_json"]["temperature"]["change"]), (12.0, -3.0))
        self.assertIn("较昨日 +12.0 个百分点", text_of(render([found])))
        self.assertNotIn("12.0%", text_of(render([found])))
        without = self.diff(now, None)
        self.assertEqual(without["diff_json"], {"comparable": False, "note": "不可比"})
        self.assertIn("昨日不可比", text_of(render([without])))
        lost = self.diff(now, item(metrics={"cpu": {"state": "missing", "value": None}}))
        self.assertNotIn("cpu", lost["diff_json"])

    def test_ports_that_went_down_or_came_back(self):
        def ports(**states):
            return {"critical_ports": ok(states, down=[p for p, s in states.items() if s == "DOWN"], unread=[], missing=[])}

        found = self.diff(item(conclusion="abnormal", metrics=ports(A="DOWN", B="UP", C="UP", D="DOWN")),
                          item(metrics=ports(A="UP", B="DOWN", C="UNREAD", D="UNREAD")))
        self.assertEqual(found["diff_json"]["ports"], {"new_down": ["A"], "still_down": [], "recovered": ["B"]})
        # Not measured yesterday: nothing has "come back", and nobody knows since when it is down.
        text = text_of(render([found]))
        self.assertIn("A DOWN（昨日正常，新增中断）", text)
        self.assertNotIn("C 已恢复", text)

    def test_what_was_not_collected_is_not_compared_and_nothing_is_changed_in_place(self):
        failed, before = item(status="failed"), item()
        self.assertEqual(self.diff(failed, before)["diff_json"], {})
        now = item(uptime_ticks=23 * self.HOUR)
        self.diff(now, item(uptime_ticks=self.HOUR))
        self.assertEqual((now["diff_json"], now["tags_json"], now["conclusion"]), ({}, [], "normal"))


class RenderTests(unittest.TestCase):
    def test_four_device_prd_sample_summary_and_detailed_counts_match(self):
        items = sample()
        summary, detailed = render(items), render(items, "detailed")
        for segments in (summary, detailed):
            first = segments[0]["content_markdown"]
            self.assertIn("计划 4 台｜有效 3｜失败 1｜未完成 0｜跳过 0", first)
            self.assertIn("异常 1｜预警 1｜数据不全 0｜正常 1", first)
            self.assertIn("网哨 · 早班巡检 ｜ 核心机房 ｜ 08:00–08:03", first.splitlines()[0])
            self.assertIn("地址已隐藏", first)
            self.assertNotIn("13", text_of(segments).replace("08:03", ""))  # the old CPU value of the one that failed
            self.assertEqual([s["segment_index"] for s in segments], list(range(1, len(segments) + 1)))
            self.assertEqual({s["segment_total"] for s in segments}, {len(segments)})
        text = text_of(summary)
        order = [text.index(word) for word in ("优先处理", "断口机", "资源预警", "资源机", "待核实", "超时机", "其余 1 台")]
        self.assertEqual(order, sorted(order))
        self.assertIn("GE1/0/24 DOWN", text)
        self.assertIn("CPU 92%（阈值 90%", text)
        self.assertIn("超时（也可能是团体字错误）", text)
        self.assertNotIn("正常机", text)
        details = detailed[1]["content_markdown"]
        self.assertIn("网哨 · 核心机房 ｜ 08:00 批次 ｜ 设备明细 1/1", details.splitlines()[0])
        order = [details.index(name) for name in ("断口机", "资源机", "超时机", "正常机")]
        self.assertEqual(order, sorted(order))
        self.assertIn("S5735", details)

    def test_mode_b_merges_devices_and_caps_at_max_segments(self):
        trouble = [item(f"坏{n}", conclusion="abnormal", metrics={"critical_ports": ok({"GE1": "DOWN"}, down=["GE1"], unread=[], missing=[])}) for n in range(5)]
        trouble += [item(f"慢{n}", conclusion="warning", metrics={"cpu": ok(95.0, unit="%", threshold=90)}) for n in range(5)]
        for channel in CHANNEL_SEGMENT_LIMITS:
            for count in (110, 600):
                with self.subTest(channel, count=count):
                    names = [f"正常设备{n:03}" for n in range(count)]
                    segments = render([*map(item, names), *trouble], "detailed", channel)
                    self.assertLessEqual(len(segments), 6)
                    text = text_of(segments[1:])
                    self.assertTrue(all(f"坏{n}" in text and f"慢{n}" in text for n in range(5)))
                    self.assertLess(text.index("坏0"), text.index("慢0"))
                    if count == 600:  # more than fits: all of the normal ones go, none of the others
                        self.assertIn("其余 600 台正常设备请在本机执行记录查看", segments[-1]["content_markdown"])
                        self.assertNotIn("正常设备0", text)
                    else:  # either every device is there, or the text says that it is not
                        self.assertTrue(all(name in text for name in names) or "其余 110 台正常设备请在本机执行记录查看" in text)
        few = render([*map(item, "abc"), trouble[-1]], "detailed", "wechat")
        self.assertEqual(len(few), 2)  # the devices share one segment
        self.assertNotIn("请在本机执行记录查看", text_of(few))

    def test_more_trouble_than_fits_is_said_and_not_dropped_in_silence(self):
        bad = [item(f"坏设备{n:03}", "failed", error_msg="超时" * 40) for n in range(400)] + [item("好")]
        for mode in ("summary", "detailed"):
            for cap in (1, 2, 6):
                with self.subTest(mode=mode, cap=cap):
                    segments = render(bad, mode, "wechat", max_segments=cap)
                    self.assertLessEqual(len(segments), cap)
                    self.assertRegex(segments[-1]["content_markdown"], r"另有 \d+ 台.*请在本机执行记录查看")

    def test_full_redaction_covers_plan_group_port_and_omits_raw_sys_descr(self):
        dirty = item("核心 10.1.2.3", conclusion="abnormal", target_group="段 10.1.2.0", metrics={
            "identity": ok("sw-10.1.2.4", vendor="华为", model="", version="", sys_descr=RAW),
            "critical_ports": ok({"to 10.1.2.5": "DOWN"}, down=["to 10.1.2.5"], unread=[], missing=[])})
        failed = item("fe80::1 机", "failed", error_msg="连接 10.1.2.6 失败")
        batch = run(plan_name="巡检 10.1.2.7", config_snapshot_json={"scope_label": "分组 10.1.2.8"})
        for mode in ("summary", "detailed"):
            segments = render([dirty, failed], mode, run=batch)
            everything = text_of(segments) + "".join(s["title"] for s in segments)
            self.assertNotRegex(everything, r"10\.1\.2\.\d|fe80|10\.0\.0\.9")
            self.assertIn("[地址已隐藏]", everything)
            self.assertNotIn("secret-banner", everything)
        shown = text_of(render([dirty, failed], "detailed", run=batch, hide=False))
        self.assertIn("10.1.2.5", shown)
        self.assertIn("10.0.0.9", shown)
        self.assertNotIn("secret-banner", shown)

    def test_every_segment_leaves_room_for_the_header_of_a_resend(self):
        long = [item(f"{'很长的设备名称' * 12}{n} 10.0.0.{n}", ("failed", "valid")[n % 2], "abnormal", error_msg="错误说明" * 200) for n in range(60)]
        for channel, (unit, limit) in CHANNEL_SEGMENT_LIMITS.items():
            for mode in ("summary", "detailed"):
                for segment in render(long, mode, channel, run=run(plan_name="计划" * 60)):
                    content = segment["content_markdown"]
                    size = len(content.encode()) if unit == "bytes" else len(content)
                    self.assertLessEqual(size, limit - RESEND_PREFIX_RESERVE_BYTES, (channel, mode))
        header = prepend_resend_header("# 正文", "2026-12-27T08:00:03")
        self.assertEqual(header, "【历史补发 · 原采集于 2026-12-27 08:00】\n# 正文")
        self.assertLessEqual(len(header.encode()) - len("# 正文".encode()), RESEND_PREFIX_RESERVE_BYTES)
        self.assertEqual(CHANNEL_SEGMENT_LIMITS["wechat"], ("bytes", 3600))

    def test_names_cannot_mention_people_or_hide_links(self):
        text = text_of(render([item("<@all> [点我](http://x.example)", conclusion="abnormal")], "detailed"))
        self.assertNotIn("<@all>", text)
        self.assertNotIn("](http", text)

    def test_sampling_and_missing_values_are_named(self):
        found = item(conclusion="warning", tags=["port_errors", "missing_metrics"], metrics={
            "mem": {"state": "missing", "value": None, "unit": "%"},
            "port_quality": ok([{"port": "GE1", "errors_per_min": 90.0, "discards_per_min": 0.0}], breached=["GE1"], interval_s=2.03, threshold=10.0)})
        text = text_of(render([found]))
        self.assertIn("错包/丢包 GE1 90.0/分钟", text)
        self.assertIn("2.03 秒采样折算", text)
        self.assertIn("未取到：内存", text)


if __name__ == "__main__":
    unittest.main()
