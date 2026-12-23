"""One calendar decides whether a target is in maintenance, and until when (V4.2 R3.1)."""
from __future__ import annotations

import time
import unittest
from datetime import datetime, timedelta, timezone
from typing import Any
from unittest import mock
from zoneinfo import ZoneInfo

from app.core.maintenance import Calendar, Window, WindowError, parse_window, parse_windows, window_to_dict

SHANGHAI = ZoneInfo("Asia/Shanghai")
SWITCH = {"name": "SW1", "address": "10.0.0.1", "check_type": "ping", "group": "机房"}
KEY = "SW1|10.0.0.1|ping"


def at(text: str, zone: ZoneInfo = SHANGHAI) -> datetime:
    return datetime.fromisoformat(text).replace(tzinfo=zone).astimezone(timezone.utc)


def raw(start: str, end: str, repeat: str = "once", *, zone: ZoneInfo = SHANGHAI, **more: Any) -> dict[str, Any]:
    return {"id": more.pop("id", f"{start}-{end}-{repeat}"), "scope": "global", "ref": "", "repeat": repeat,
            "start_utc": at(start, zone).isoformat(), "end_utc": at(end, zone).isoformat(), **more}


def calendar(*windows: dict[str, Any], zone: ZoneInfo = SHANGHAI) -> Calendar:
    return Calendar([parse_window(w) for w in windows], zone)


class CalendarTests(unittest.TestCase):
    def _until(self, cal: Calendar, moment: str, zone: ZoneInfo = SHANGHAI) -> str | None:
        hit = cal.hit(SWITCH, at(moment, zone))
        return hit and (hit.until.astimezone(zone).strftime("%m-%d %H:%M") if hit.until else "open")

    def test_g3_overlap(self) -> None:
        cal = calendar(raw("2026-12-20T23:30", "2026-12-21T01:00", "daily"),
                       raw("2026-12-21T00:30", "2026-12-21T02:00", "daily"))
        for moment in ("2026-12-23T23:30", "2026-12-24T00:45", "2026-12-24T01:15", "2026-12-24T01:59"):
            self.assertEqual(self._until(cal, moment), "12-24 02:00", moment)
        self.assertIsNone(self._until(cal, "2026-12-24T02:00"))
        self.assertIsNone(self._until(cal, "2026-12-23T23:29"))

    def test_adjacent_windows_are_one(self) -> None:
        cal = calendar(raw("2026-12-23T10:00", "2026-12-23T11:00"), raw("2026-12-23T11:00", "2026-12-23T12:00"))
        self.assertEqual(self._until(cal, "2026-12-23T10:30"), "12-23 12:00")

    def test_weekly_over_midnight(self) -> None:
        cal = calendar(raw("2026-12-20T23:00", "2026-12-21T02:00", "weekly", days=[6]))  # a Sunday
        self.assertEqual(self._until(cal, "2026-12-28T01:00"), "12-28 02:00")
        self.assertIsNone(self._until(cal, "2026-12-28T23:30"))
        self.assertIsNone(self._until(cal, "2026-12-14T01:00"))  # before the first one

    def test_weekly_of_several_days(self) -> None:
        cal = calendar(raw("2026-12-21T08:00", "2026-12-21T09:00", "weekly", days=[0, 3]))
        self.assertEqual(self._until(cal, "2026-12-24T08:30"), "12-24 09:00")
        self.assertIsNone(self._until(cal, "2026-12-23T08:30"))

    def test_until_ends_the_series(self) -> None:
        cal = calendar(raw("2026-12-20T10:00", "2026-12-20T11:00", "daily", until_utc=at("2026-12-22T00:00").isoformat()))
        self.assertEqual(self._until(cal, "2026-12-21T10:30"), "12-21 11:00")
        self.assertIsNone(self._until(cal, "2026-12-22T10:30"))
        self.assertIsNone(cal.next_change(at("2026-12-21T11:00")))

    def test_scope_matching(self) -> None:
        span = ("2026-12-23T10:00", "2026-12-23T11:00")
        now = at("2026-12-23T10:30")
        for scope, ref, target, matches, label in (
                ("target", KEY, SWITCH, True, "单设备"),
                ("target", "SW1|10.0.0.2|ping", SWITCH, False, ""),
                ("group", "机房", SWITCH, True, "分组「机房」"),
                ("group", "默认", {**SWITCH, "group": ""}, True, "分组「默认」"),
                ("group", "办公", SWITCH, False, ""),
                ("global", "", SWITCH, True, "全局")):
            with self.subTest(scope=scope, ref=ref):
                hit = calendar(raw(*span, scope=scope, ref=ref)).hit(target, now)
                self.assertEqual(hit is not None, matches)
                if hit:
                    self.assertEqual((hit.scope, hit.label), (scope, label))

    def test_the_widest_scope_is_shown_and_the_union_counts(self) -> None:
        cal = calendar(raw("2026-12-23T10:00", "2026-12-23T12:00", id="own", scope="target", ref=KEY),
                       raw("2026-12-23T10:00", "2026-12-23T11:00", id="all"))
        hit = cal.hit(SWITCH, at("2026-12-23T10:30"))
        self.assertEqual((hit.label, set(hit.window_ids)), ("全局", {"own", "all"}))
        self.assertEqual(self._until(cal, "2026-12-23T10:30"), "12-23 12:00")

    def test_wall_clock_over_dst(self) -> None:
        berlin = ZoneInfo("Europe/Berlin")
        cal = calendar(raw("2026-10-20T23:30", "2026-10-21T04:00", "daily", zone=berlin), zone=berlin)
        for day in range(20, 30):
            start = f"2026-10-{day}T23:30"
            self.assertEqual(self._until(cal, start, berlin), f"10-{day + 1} 04:00")
            self.assertIsNone(cal.hit(SWITCH, at(start, berlin) - timedelta(seconds=1)))

    def test_next_change(self) -> None:
        cal = calendar(raw("2026-12-20T23:30", "2026-12-21T01:00", "daily"), raw("2026-12-25T10:00", "2026-12-25T11:00"))
        self.assertEqual(cal.next_change(at("2026-12-23T12:00")), at("2026-12-23T23:30"))
        self.assertEqual(cal.next_change(at("2026-12-23T23:30")), at("2026-12-24T01:00"))
        self.assertEqual(cal.next_change(at("2026-12-25T10:00")), at("2026-12-25T11:00"))
        self.assertIsNone(calendar().next_change(at("2026-12-23T12:00")))
        far = calendar(raw("2027-06-01T10:00", "2027-06-01T11:00", "weekly", days=[1]))
        self.assertEqual(far.next_change(at("2026-12-23T12:00")), at("2027-06-01T10:00"))

    def test_permanent_cover_has_no_end(self) -> None:
        cal = calendar(raw("2026-12-20T00:00", "2026-12-20T12:00", "daily"), raw("2026-12-20T12:00", "2026-12-21T00:00", "daily"))
        began = time.perf_counter()
        for _ in range(20):
            self.assertEqual(self._until(cal, "2026-12-23T10:30"), "open")
        self.assertLess((time.perf_counter() - began) / 20, 0.005)

    def test_a_long_single_window_has_an_end(self) -> None:
        cal = calendar(raw("2026-12-20T00:00", "2027-03-20T12:00"))
        self.assertEqual(self._until(cal, "2026-12-23T10:30"), "03-20 12:00")

    def test_system_zone(self) -> None:
        start = datetime.now().replace(microsecond=0) - timedelta(days=3, minutes=5)
        window = parse_window({"id": "x", "scope": "global", "repeat": "daily", "start_utc": start.astimezone().isoformat(),
                               "end_utc": (start + timedelta(minutes=10)).astimezone().isoformat()})
        self.assertIsNotNone(Calendar([window]).hit(SWITCH, datetime.now(timezone.utc)))


class ParseTests(unittest.TestCase):
    def test_round_trip_is_in_utc(self) -> None:
        window = parse_window(raw("2026-12-23T23:30", "2026-12-24T01:00", "weekly", days=[4, 2, 2], note=" 割接 ", quick=True))
        stored = window_to_dict(window)
        self.assertEqual((stored["start_utc"], stored["end_utc"]), ("2026-12-23T15:30:00Z", "2026-12-23T17:00:00Z"))
        self.assertEqual((stored["days"], stored["note"], stored["quick"], stored["until_utc"]), ([2, 4], "割接", True, None))
        self.assertEqual(parse_window(stored), window)

    def test_invalid_windows(self) -> None:
        good = raw("2026-12-23T10:00", "2026-12-23T11:00")
        for name, change in {
            "end": {"end_utc": good["start_utc"]}, "no end": {"end_utc": None},
            "daily": {"repeat": "daily", "end_utc": at("2026-12-24T10:00").isoformat()},
            "weekly": {"repeat": "weekly", "days": [2], "end_utc": at("2026-12-30T10:00").isoformat()},
            "days": {"repeat": "weekly"}, "bad days": {"repeat": "weekly", "days": [7]}, "bool day": {"repeat": "weekly", "days": [True]},
            "scope": {"scope": "site"}, "target": {"scope": "target"}, "group": {"scope": "group", "ref": " "},
            "zone": {"start_utc": "2026-12-23T10:00:00"}, "text": {"start_utc": "soon"}, "number": {"start_utc": 5},
            "repeat": {"repeat": "monthly"}, "id": {"id": ""}, "year": {"end_utc": "9999-12-31T23:59:59Z"},
            "until": {"repeat": "daily", "until_utc": "2026-01-01T00:00:00Z"}, "long note": {"note": "x" * 201},
        }.items():
            with self.subTest(name), self.assertRaises(WindowError) as caught:
                parse_window({**good, **change})
            self.assertRegex(str(caught.exception), "[\u4e00-\u9fff]")

    def test_a_broken_window_does_not_take_the_others_with_it(self) -> None:
        good = raw("2026-12-23T10:00", "2026-12-23T11:00")
        windows, problems = parse_windows([good, {"id": "b"}, "text", {**good, "note": "same id"}])
        self.assertEqual([w.id for w in windows], [good["id"]])
        self.assertEqual(len(problems), 3)
        self.assertEqual(parse_windows(None), ([], []))
        self.assertEqual(len(parse_windows({"id": 1})[1]), 1)


class ManyTargetsTests(unittest.TestCase):
    def test_one_moment_is_worked_out_once(self) -> None:
        cal = calendar(*(raw("2026-12-20T23:30", "2026-12-21T01:00", "daily", id=str(n)) for n in range(5)))
        targets = [{"name": f"T{n}", "address": "x", "check_type": "ping", "group": "机房"} for n in range(50)]
        with mock.patch.object(Window, "occurrences", autospec=True, side_effect=Window.occurrences) as worked:
            hits = {cal.hit(target, at("2026-12-24T00:10")) for target in targets}
            self.assertEqual((len(hits), worked.call_count <= 20), (1, True))
            self.assertIsNone(cal.hit(targets[0], at("2026-12-24T03:00")))


if __name__ == "__main__":
    unittest.main()
