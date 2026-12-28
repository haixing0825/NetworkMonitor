"""Maintenance windows: whether a target is in maintenance right now, and until when (V4.2 R3.1).

Pure functions of the configured windows and a moment. Everything that has to know asks this
module: the webhook, the local alarm, platform events and the user interface.

Moments are stored in UTC. A repeating window repeats by the clock on the wall of this computer:
one that begins at 23:30 always does, also when daylight saving time begins or ends.
"""
from __future__ import annotations

import hashlib
from collections.abc import Iterator
from dataclasses import dataclass, replace
from datetime import datetime, timedelta, timezone, tzinfo
from typing import Any

SCOPES = ("target", "group", "global")
REPEATS = ("once", "daily", "weekly")
DEFAULT_GROUP = "默认"
DEFAULT_GRACE_SECONDS = 90
MAX_NOTE_CHARS = 200
_DAY = timedelta(days=1)
# More windows than this in a row, each beginning before the last one ends: no end in sight.
_MAX_CHAIN = 40


class WindowError(ValueError):
    """The window makes no sense; the message is for the user."""


def target_ref(target: dict[str, Any]) -> str:
    """What a window of scope ``target`` refers to; the same as ``MonitorDatabase.target_key``."""
    return f"{target.get('name', '')}|{target.get('address', '')}|{target.get('check_type', '')}"


def group_ref(target: dict[str, Any]) -> str:
    return str(target.get("group") or "").strip() or DEFAULT_GROUP


def grace_seconds(raw: object) -> int:
    """How long a target may take to come back after maintenance; the default for a damaged setting."""
    try:
        return min(max(int(raw), 0), 3600)  # type: ignore[call-overload]
    except (TypeError, ValueError, OverflowError):
        return DEFAULT_GRACE_SECONDS


def to_utc_text(moment: datetime) -> str:
    return moment.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def read_iso(text: str) -> datetime:
    """datetime.fromisoformat, with the Z of JavaScript and of to_utc_text also before Python 3.11."""
    text = text.strip()
    return datetime.fromisoformat(f"{text[:-1]}+00:00" if text[-1:] in ("Z", "z") else text)


def parse_utc(raw: object) -> datetime | None:
    """A moment with a time zone, in UTC and whole seconds; None for anything else."""
    if not isinstance(raw, str):
        return None
    try:
        moment = read_iso(raw)
    except ValueError:
        return None
    if moment.tzinfo is None or not 1999 <= moment.year <= 2101:
        return None
    moment = moment.astimezone(timezone.utc).replace(microsecond=0)
    return moment if 2000 <= moment.year <= 2100 else None


def _wall(moment: datetime, zone: tzinfo | None) -> datetime:
    return moment.astimezone(zone).replace(tzinfo=None)


def _from_wall(wall: datetime, zone: tzinfo | None) -> datetime:
    return (wall if zone is None else wall.replace(tzinfo=zone)).astimezone(timezone.utc)


@dataclass(frozen=True)
class Window:
    id: str
    scope: str
    ref: str
    start: datetime  # of the first occurrence, in UTC like all moments here
    end: datetime
    repeat: str = "once"
    days: tuple[int, ...] = ()  # weekly: 0 is Monday, by the local date an occurrence begins on
    until: datetime | None = None  # no occurrence begins at or after this
    note: str = ""
    quick: bool = False  # the "mute for 30 minutes" of one target

    @property
    def last_end(self) -> datetime | None:
        """When it is over for good; None for a series without an end."""
        if self.repeat == "once":
            return self.end
        return self.until + (self.end - self.start) if self.until is not None else None

    def with_ref(self, ref: str) -> Window:
        return replace(self, ref=ref)

    def covers(self, target: dict[str, Any]) -> bool:
        return self.scope == "global" or self.ref == (target_ref(target) if self.scope == "target" else group_ref(target))

    def occurrences(self, after: datetime, before: datetime, zone: tzinfo | None = None) -> Iterator[tuple[datetime, datetime]]:
        """Those that end after ``after`` and begin at or before ``before``, in order."""
        if self.repeat == "once":
            if self.end > after and self.start <= before:
                yield self.start, self.end
            return
        first, length = _wall(self.start, zone), _wall(self.end, zone) - _wall(self.start, zone)
        begin = first + _DAY * max(0, (_wall(after, zone) - length - first).days - 1)
        while True:
            start = _from_wall(begin, zone)
            if start > before or (self.until is not None and start >= self.until):
                return
            end = _from_wall(begin + length, zone)
            if end > max(after, start) and (self.repeat == "daily" or begin.weekday() in self.days):
                yield start, end
            begin += _DAY


def parse_window(raw: object) -> Window:
    if not isinstance(raw, dict):
        raise WindowError("维护窗口格式不正确。")
    ident, scope, repeat = str(raw.get("id") or "").strip(), raw.get("scope"), raw.get("repeat", "once")
    if not ident:
        raise WindowError("维护窗口缺少编号。")
    if scope not in SCOPES:
        raise WindowError("维护范围只能是单设备、分组或全局。")
    ref = str(raw.get("ref") or "").strip() if scope != "global" else ""
    if scope != "global" and not ref:
        raise WindowError("请选择要维护的设备。" if scope == "target" else "请选择要维护的分组。")
    if repeat not in REPEATS:
        raise WindowError("重复方式只能是一次性、每天或每周。")
    start, end = parse_utc(raw.get("start_utc")), parse_utc(raw.get("end_utc"))
    if start is None or end is None:
        raise WindowError("维护时间格式不正确，需要带时区的日期和时间。")
    if end <= start:
        raise WindowError("维护结束时间必须晚于开始时间。")
    if repeat == "daily" and end - start >= _DAY:
        raise WindowError("每天重复的维护必须短于 24 小时。")
    days: tuple[int, ...] = ()
    if repeat == "weekly":
        if end - start >= 7 * _DAY:
            raise WindowError("每周重复的维护必须短于 7 天。")
        listed = raw.get("days")
        if not isinstance(listed, (list, tuple)) or not listed \
                or any(type(day) is not int or not 0 <= day <= 6 for day in listed):
            raise WindowError("请选择每周重复的日期。")
        days = tuple(sorted(set(listed)))
    until = None
    if repeat != "once" and raw.get("until_utc") not in (None, ""):
        until = parse_utc(raw["until_utc"])
        if until is None:
            raise WindowError("重复截止时间格式不正确。")
        if until <= start:
            raise WindowError("重复截止时间必须晚于首次开始时间。")
    note = str(raw.get("note") or "").strip()
    try:
        note.encode("utf-8")
    except UnicodeEncodeError:
        raise WindowError("维护说明中有无法保存的字符。") from None
    if len(note) > MAX_NOTE_CHARS:
        raise WindowError(f"维护说明不能超过 {MAX_NOTE_CHARS} 个字。")
    return Window(ident, scope, ref, start, end, repeat, days, until, note, raw.get("quick") is True)


def window_to_dict(window: Window) -> dict[str, Any]:
    return {
        "id": window.id, "scope": window.scope, "ref": window.ref,
        "start_utc": to_utc_text(window.start), "end_utc": to_utc_text(window.end),
        "repeat": window.repeat, "days": list(window.days),
        "until_utc": to_utc_text(window.until) if window.until is not None else None,
        "note": window.note, "quick": window.quick,
    }


def parse_windows(raw: object) -> tuple[list[Window], list[str]]:
    """The usable windows, and what is wrong with the others."""
    if raw is None:
        return [], []
    if not isinstance(raw, list):
        return [], ["维护窗口列表格式不正确。"]
    windows: dict[str, Window] = {}
    problems: list[str] = []
    for number, item in enumerate(raw, 1):
        try:
            window = parse_window(item)
            if window.id in windows:
                raise WindowError("编号重复。")
            windows[window.id] = window
        except WindowError as error:
            problems.append(f"第 {number} 个维护窗口已忽略：{error}")
    return list(windows.values()), problems


def parse_muted_until(raw: object) -> datetime | None:
    """The end of an old per-device mute; without a time zone it is meant in local time."""
    if not isinstance(raw, str):
        return None
    try:
        moment = read_iso(raw)
        return parse_utc(moment.replace(year=min(moment.year, 2099)).astimezone().isoformat())
    except (ValueError, OverflowError, OSError):
        return None


def is_target_muted(target: dict[str, Any], now: datetime | None = None) -> bool:
    """An old per-device mute that is not over. They become windows when the configuration is loaded
    or imported; this covers a target that brings one along on another way."""
    until = parse_muted_until(target.get("muted_until"))
    return until is not None and (now or datetime.now(timezone.utc)) < until


def absorb_muted_until(
    targets: list[dict[str, Any]], windows: list[dict[str, Any]], now: datetime,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], bool]:
    """Turn the ``muted_until`` of v4.1.1 targets into windows; the flag says whether there was any.

    Doing it again with the same targets adds nothing: the id is made of the target and the old value.
    """
    if not any("muted_until" in target for target in targets):
        return targets, windows, False
    known = {window.get("id") for window in windows if isinstance(window, dict)}
    kept, added = [], []
    for target in targets:
        raw = target.get("muted_until")
        kept.append({key: value for key, value in target.items() if key != "muted_until"})
        end = parse_muted_until(raw)
        ident = hashlib.sha256(f"{target_ref(target)}\n{raw}".encode()).hexdigest()[:16]
        if end is None or end <= now or ident in known:
            continue
        known.add(ident)
        added.append(window_to_dict(Window(ident, "target", target_ref(target), now, end, quick=True)))
    return kept, [*windows, *added], True


@dataclass(frozen=True)
class Hit:
    """A target is in maintenance."""
    until: datetime | None  # the end of all windows that follow without a gap; None: no end in sight
    scope: str  # the widest one
    label: str
    window_ids: tuple[str, ...]  # active right now


class Calendar:
    def __init__(self, windows: list[Window], zone: tzinfo | None = None) -> None:
        self.windows = tuple(windows)
        self._zone = zone  # None: that of this computer
        # The last moment asked about, and the answers for it by the windows of a target.
        self._known: tuple[datetime | None, dict[tuple[int, ...], Hit | None]] = (None, {})

    def hit(self, target: dict[str, Any], now: datetime) -> Hit | None:
        """All targets with the same windows share the answer for one moment."""
        windows = tuple(window for window in self.windows if window.covers(target))
        moment, known = self._known
        if moment != now:
            self._known = moment, known = now, {}
        ids = tuple(id(window) for window in windows)
        if ids not in known:
            known[ids] = self._hit(windows, now)
        return known[ids]

    def _hit(self, windows: tuple[Window, ...], now: datetime) -> Hit | None:
        active = [(window, end) for window in windows if (end := self._end_at(window, now)) is not None]
        if not active:
            return None
        until: datetime | None = max(end for _window, end in active)
        for _ in range(_MAX_CHAIN):
            later = max((end for window in windows if (end := self._end_at(window, until)) is not None), default=until)
            if later <= until:
                break
            until = later
        else:
            until = None
        widest = max((window for window, _end in active), key=lambda window: SCOPES.index(window.scope))
        label = {"target": "单设备", "group": f"分组「{widest.ref}」", "global": "全局"}[widest.scope]
        return Hit(until, widest.scope, label, tuple(window.id for window, _end in active))

    def next_change(self, now: datetime) -> datetime | None:
        """When the next window begins or ends."""
        return min((change for window in self.windows if (change := self._next_change(window, now)) is not None), default=None)

    def is_running(self, window: Window, now: datetime) -> bool:
        return self._end_at(window, now) is not None

    def next_start(self, window: Window, now: datetime) -> datetime | None:
        base = max(now, window.start)
        return next((start for start, _end in window.occurrences(base, base + 9 * _DAY, self._zone) if start > now), None)

    def _next_change(self, window: Window, now: datetime) -> datetime | None:
        base = max(now, window.start)
        return next((start if start > now else end
                     for start, end in window.occurrences(base, base + 9 * _DAY, self._zone)), None)

    def _end_at(self, window: Window, moment: datetime) -> datetime | None:
        return max((end for _start, end in window.occurrences(moment, moment, self._zone)), default=None)
