"""Watches the space on the disk with the data, and results that could not be stored (V4.2 R5.2).

Three levels: ``ok``, ``low`` (told) and ``protect`` (told; large files that can wait are refused, so
that the results of the checks, a restore and the cleanup still find room). Results are stored for as
long as the disk takes them. What it did not take is counted and shown as lost, never as measured.

The database may be just what cannot be written. So the events are kept here until they are stored,
and telling somebody does not depend on that.
"""
from __future__ import annotations

import json
import logging
import shutil
import sqlite3
import threading
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any, Protocol

LOOK_EVERY = 15.0
RETRY_EVERY, RETRY_AT_MOST = 60.0, 3600.0  # an undelivered message; twice as long each time
LOST_SETTLE = 60.0  # lost for this long is told
LOST_OVER = 600.0  # stored again for this long is over; less, and a disk that is nearly full tells each time
_LEAVE = 1.1  # a level ends once there is this much more than its limit
_MB = 1024 * 1024
_RANK = {"ok": 0, "low": 1, "protect": 2}
RULE_PREFIX = "storage:"
_LOST = "storage:lost"
_TOLD = "storage_told"
_LOSSES = "storage_losses"  # the count, and the ends that nobody was told yet


class EventStore(Protocol):
    def open_platform_event(self, event: Any, opened_at: str, *, notified: bool = False, detail: dict[str, Any] | None = None) -> int: ...
    def close_platform_event(self, rule_key: str, closed_at: str, *, title: str | None = None, row_id: int | None = None) -> None: ...
    def mark_platform_event_notified(self, row_id: int) -> None: ...
    def list_platform_events(self, *, open_only: bool = False, limit: int = 50) -> list[dict[str, Any]]: ...
    def load_app_state(self) -> dict[str, str]: ...
    def save_app_state(self, key: str, value: str) -> None: ...


@dataclass
class _Event:
    rule_key: str
    title: str
    opened_at: str
    affected: tuple[str, ...] = ()
    closed_at: str | None = None
    notified: bool = False
    row_id: int | None = None
    notified_stored: bool = False


def size_text(size: float) -> str:
    return f"{size / 1024 ** 3:.1f} GB" if size >= 1024 ** 3 else f"{size / _MB:.0f} MB"


def _number(settings: Mapping[str, Any], key: str, default: int) -> int:
    try:
        return max(0, int(settings.get(key, default)))
    except (TypeError, ValueError):
        return default


class StorageGuard:
    def __init__(
        self, path: Path, settings: Callable[[], Mapping[str, Any]], store: EventStore, send: Callable[[str], bool],
        show: Callable[[str, str], None], logger: logging.Logger, *, clock: Callable[[], float] = time.monotonic,
        usage: Callable[[Path], Any] | None = None, changed: Callable[[str, str, str], None] = lambda _action, _rule, _title: None,
    ) -> None:
        """``changed``: told of each event that opens or closes, for the window."""
        self._path, self._settings, self._store = path, settings, store
        self._send, self._show, self._logger, self._clock = send, show, logger, clock
        self._usage = usage or (lambda path: shutil.disk_usage(path))
        self._changed = changed
        self._known: dict[str, str] = {}  # the open events that ``changed`` has heard of
        self._lock = threading.Lock()  # the level, the events and the losses
        self._level = "ok"
        self._told = "ok"  # the level that was told outside
        self._told_stored = ""
        self._open: dict[str, _Event] = {}
        self._unstored: list[_Event] = []  # over, but the database does not know yet
        self._farewells: list[_Event] = []  # losses that were told, and whose end was not
        self._lost = 0
        self._losses_stored = ""
        self._lost_since = self._last_lost = 0.0
        self._lost_error = ""
        self._saved_at: tuple[float, str] | None = None  # the first result stored after the last loss
        self._next_send = float("-inf")
        self._retry = RETRY_EVERY
        self._write_failed = False
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._restore()

    # ---------------------------------------------------------------- life
    def start(self) -> None:
        self._stop.clear()
        self._thread = threading.Thread(target=self._run, name="storage-guard", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()

    def _run(self) -> None:
        while True:
            try:
                self.look()
            except Exception:
                self._logger.exception("检查磁盘空间时出错")
            if self._stop.wait(LOOK_EVERY):
                return

    def _restore(self) -> None:
        try:
            for row in self._store.list_platform_events(open_only=True, limit=500):
                rule = str(row["rule_key"])
                if rule.startswith(RULE_PREFIX):
                    event = _Event(rule, str(row["title"]), str(row["opened_at"]), notified=bool(row.get("open_notified")), row_id=int(row["id"]))
                    event.notified_stored = event.notified
                    self._open[rule] = event
            state = self._store.load_app_state()
            self._told_stored = state.get(_TOLD, "ok")
            self._losses_stored = state.get(_LOSSES, "")
            losses = json.loads(self._losses_stored or "{}")
            self._lost = int(losses.get("count", 0)) if _LOST in self._open else 0
            self._farewells = [_Event(_LOST, *map(str, end[:2]), closed_at=str(end[2])) for end in losses.get("ends", ())]
        except Exception:
            self._logger.exception("读取未关闭的磁盘事件失败")
        self._told = self._told_stored if self._told_stored in _RANK else "ok"
        self._level = "protect" if "storage:protect" in self._open else "low" if "storage:low" in self._open else "ok"
        if _LOST in self._open:  # over with the first result that is stored now
            self._lost_since = self._last_lost = self._clock()
        self._known = {rule: event.title for rule, event in self._open.items()}

    # ---------------------------------------------------------------- what others ask and tell
    def _limits(self, total: int) -> tuple[int, int]:
        settings = self._settings()
        warn = max(_number(settings, "disk_warn_mb", 2048) * _MB, total * _number(settings, "disk_warn_percent", 10) // 100)
        return warn, _number(settings, "disk_protect_mb", 500) * _MB

    def _space(self) -> tuple[int, int] | None:
        try:
            usage = self._usage(self._path)
            return int(usage.free), int(usage.total)
        except OSError:
            return None  # nobody knows: no reason to alarm anybody or to refuse anything

    def refuse_large(self, expected: int = 0) -> str:
        """Why a large file that can wait must not be written now; empty if it may."""
        space = self._space()
        if space is None:
            return ""
        protect = self._limits(space[1])[1]
        if not protect:
            return ""  # switched off
        with self._lock:
            limit = protect * _LEAVE if self._level == "protect" else protect
        if space[0] - expected >= limit:
            return ""
        if space[0] >= limit:
            return f"磁盘剩余空间（{size_text(space[0])}）放不下这个文件，它大约需要 {size_text(expected)}。请先清理磁盘。"
        return f"磁盘剩余空间不足（{size_text(space[0])}），已暂停写入较大的文件，请先清理磁盘。检测不受影响。"

    def lost(self, error: str) -> None:
        """A result could not be stored."""
        now = self._clock()
        with self._lock:
            if _LOST not in self._open:
                self._open[_LOST] = _Event(_LOST, "检测结果未能保存", _stamp())
                self._lost, self._lost_since = 0, now
                self._next_send, self._retry = float("-inf"), RETRY_EVERY
            self._lost += 1
            self._last_lost, self._lost_error, self._saved_at = now, error, None

    def saved(self) -> None:
        """A result was stored."""
        if _LOST not in self._open or self._saved_at is not None:
            return  # nearly always: no lock for every result
        with self._lock:
            self._saved_at = self._clock(), _stamp()

    def snapshot(self) -> dict[str, Any]:
        space = self._space()
        free, total = space or (None, None)
        warn, protect = self._limits(total or 0)
        with self._lock:
            lost = self._open.get(_LOST)
            return {
                "path": str(self._path), "free_bytes": free, "total_bytes": total, "level": self._level,
                "warn_below": warn, "protect_below": protect,
                "lost": {"since": lost.opened_at, "count": self._lost} if lost is not None else None,
            }

    def open_events(self) -> list[dict[str, Any]]:
        with self._lock:
            return [{"rule_key": event.rule_key, "title": self._title(event), "affected": [], "open_notified": event.notified}
                    for event in self._open.values()]

    def _title(self, event: _Event) -> str:
        return f"{event.title}：{self._lost} 条" if event.rule_key == _LOST and self._lost else event.title

    # ---------------------------------------------------------------- the look at regular intervals
    def look(self) -> None:
        now, space = self._clock(), self._space()
        with self._lock:
            worse = space is not None and self._judge(*space)
            self._judge_lost(now)
            words = self._words(space[0]) if space is not None else ("", "")
        if worse:  # without the lock: the tray may take its time, and results come in
            self._show(*words)
        self._tell(now, space)
        self._write()
        self._pass_on()

    def _pass_on(self) -> None:
        with self._lock:
            known, self._known = self._known, {rule: event.title for rule, event in self._open.items()}
            now = self._known
        for rule in [rule for rule in now if rule not in known]:
            self._changed("open", rule, now[rule])
        for rule in [rule for rule in known if rule not in now]:
            self._changed("close", rule, known[rule])

    def _judge(self, free: int, total: int) -> bool:
        """Whether it got worse."""
        warn, protect = self._limits(total)
        rank = _RANK[self._level]
        level = "ok"
        if free < (warn * _LEAVE if rank >= 1 else warn):
            level = "low"
        if free < (protect * _LEAVE if rank >= 2 else protect):
            level = "protect"
        if level == self._level:
            return False
        self._level = level
        for name, title in (("low", "磁盘空间不足"), ("protect", "磁盘空间严重不足")):
            rule = RULE_PREFIX + name
            if _RANK[level] >= _RANK[name]:
                self._open.setdefault(rule, _Event(rule, f"{title}：剩余 {size_text(free)}", _stamp()))
            else:
                self._close(rule, _stamp())
        self._next_send, self._retry = float("-inf"), RETRY_EVERY
        if _RANK[level] <= rank:
            self._logger.info("磁盘空间：剩余 %s，级别 %s", size_text(free), level)
        return _RANK[level] > rank

    def _judge_lost(self, now: float) -> None:
        if _LOST in self._open and self._saved_at is not None and now - self._saved_at[0] >= LOST_OVER:
            event = self._open[_LOST]
            event.title = self._title(event)
            if event.notified:
                self._farewells.append(event)
            self._close(_LOST, self._saved_at[1])
            self._saved_at = None

    def _close(self, rule: str, when: str) -> None:
        event = self._open.pop(rule, None)
        if event is not None:
            event.closed_at = when
            self._unstored.append(event)

    def _words(self, free: int) -> tuple[str, str]:
        if self._level == "protect":
            return "磁盘空间严重不足", f"剩余 {size_text(free)}。已暂停配置备份和报表导出，检测照常进行。请尽快清理磁盘。"
        if self._level == "low":
            return "磁盘空间不足", f"剩余 {size_text(free)}。请清理磁盘，否则检测结果可能无法保存。"
        return "磁盘空间已恢复", f"剩余 {size_text(free)}。"

    # ---------------------------------------------------------------- outside
    def _tell(self, now: float, space: tuple[int, int] | None) -> None:
        if now < self._next_send:
            return
        with self._lock:
            level, told, event = self._level, self._told, self._open.get(_LOST)
            lost = event if event is not None and not event.notified and self._saved_at is None and (
                now - self._lost_since >= LOST_SETTLE or "full" in self._lost_error.lower()) and self._lost else None
            title, text = self._words(space[0]) if space is not None else ("", "")
            count, error = self._lost, self._lost_error
        ok = True
        if level != told and space is not None:
            better = _RANK[level] < _RANK[told]
            if level == "low" and better:
                title, text = "已退出磁盘保护", f"剩余 {size_text(space[0])}，仍然偏少。配置备份和报表导出已恢复。"
            ok = self._deliver("【平台恢复】" if better else "【平台事件】", title, text)
            if ok:
                with self._lock:
                    self._told = level
                    for name in ("low", "protect"):
                        if RULE_PREFIX + name in self._open:
                            self._open[RULE_PREFIX + name].notified = True
        if ok and lost is not None:
            ok = self._deliver("【平台事件】", "检测结果未能保存",
                               f"从 {lost.opened_at.replace('T', ' ')} 起已有 {count} 条结果没有保存（{error[:200]}）。这段时间在历史中显示为无数据。")
            if ok:
                lost.notified = True
                self._show("检测结果未能保存", f"已有 {count} 条结果没有保存")
        while ok and self._farewells:
            over = self._farewells[0]
            ok = self._deliver("【平台恢复】", "检测结果已恢复保存",
                               f"{over.title}，从 {over.opened_at} 到 {over.closed_at}。".replace("T", " "))
            if ok:
                self._farewells.pop(0)
        if ok:
            self._retry = RETRY_EVERY
        else:  # a disk can be short of space for weeks, and there may be no channel at all
            self._next_send, self._retry = now + self._retry, min(2 * self._retry, RETRY_AT_MOST)

    def _deliver(self, kind: str, title: str, text: str) -> bool:
        return bool(self._send(f"{kind}{title}\n> {text}"))

    # ---------------------------------------------------------------- the database
    def _write(self) -> None:
        with self._lock:
            events = [*self._unstored, *self._open.values()]
            told = self._told
            ends = [[event.title, event.opened_at, event.closed_at] for event in self._farewells]
            losses = json.dumps({"count": self._lost if _LOST in self._open else 0, "ends": ends}, ensure_ascii=False)
        try:
            for event in events:
                self._write_event(event)
            if told != self._told_stored:
                self._store.save_app_state(_TOLD, told)
                self._told_stored = told
            if losses != self._losses_stored:
                self._store.save_app_state(_LOSSES, losses)
                self._losses_stored = losses
            self._write_failed = False
        except sqlite3.Error as error:  # with the next look again
            if not self._write_failed:
                self._logger.warning("磁盘事件暂时无法写入数据库，稍后重试：%s", error)
            self._write_failed = True

    def _write_event(self, event: _Event) -> None:
        if event.row_id is None:
            event.row_id = self._store.open_platform_event(event, event.opened_at, notified=event.notified)
            event.notified_stored = event.notified
        elif event.notified and not event.notified_stored:
            self._store.mark_platform_event_notified(event.row_id)
            event.notified_stored = True
        if event.closed_at is not None:
            self._store.close_platform_event(event.rule_key, event.closed_at, title=event.title, row_id=event.row_id)
            with self._lock:
                self._unstored.remove(event)


def _stamp() -> str:
    return datetime.now().isoformat(timespec="seconds")
