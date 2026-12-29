"""Gets the reports of the SNMP inspections to the robots.

A delivery (one segment for one channel) is marked as being sent before anything is sent, so that whatever
happens in between, nothing is sent twice: what may have arrived is ``unknown`` and only sent again when
somebody asks for it. Fault alerts share the channels and go first.
"""
from __future__ import annotations

import logging
import sqlite3
import threading
import uuid
from collections.abc import Callable, Iterable
from datetime import datetime, timedelta
from typing import Any

from app.core.snmp_inspection.report_builder import prepend_resend_header
from app.integrations.notifiers import CHANNEL_LABELS

_logger = logging.getLogger("network_monitor.snmp_inspection")

MAX_ATTEMPTS = 3
RETRY_SECONDS = 30  # doubled with each attempt
EXPIRED = "已过期，请按需手动补发"
ADDRESS_CHANGED = "通知地址已更换，已停止自动发送；请确认目标群后手动补发"
INTERRUPTED = "程序在发送途中退出，无法确定是否已送达"


def iso(when: datetime) -> str:
    return when.isoformat(timespec="seconds")


def new_deliveries(
    segments: Iterable[dict[str, Any]], *, webhook_hash: Callable[[str], str], expires_at: datetime, now: datetime, resend: bool = False,
) -> list[dict[str, Any]]:
    """Rows for segments that are to be sent, all of one batch."""
    batch = uuid.uuid4().hex
    return [{
        "delivery_id": uuid.uuid4().hex, "send_batch_id": batch, "is_resend": int(resend), "channel": segment["channel"],
        "webhook_hash": webhook_hash(segment["channel"]), "report_mode": segment["report_mode"], "segment_index": segment["segment_index"],
        "segment_total": segment["segment_total"], "status": "pending", "max_attempts": MAX_ATTEMPTS, "expires_at": iso(expires_at),
        "updated_at": iso(now),
    } for segment in segments]


def is_open(row: dict[str, Any]) -> bool:
    """Whether it will still be sent without anybody asking."""
    return row["status"] == "pending" or row["status"] == "failed" and bool(row["retryable"]) and row["attempts"] < row["max_attempts"]


def segment_states(rows: Iterable[dict[str, Any]]) -> dict[tuple[str, int], str]:
    """By channel and segment: ``sent`` if any attempt or resend arrived, else how the last one stands.
    ``rows``: in the order in which they were added."""
    states: dict[tuple[str, int], str] = {}
    for row in rows:
        key = row["channel"], row["segment_index"]
        if states.get(key) != "sent":
            states[key] = "pending" if row["status"] == "sending" or is_open(row) else row["status"]
    return states


def delivery_summary(rows: Iterable[dict[str, Any]]) -> dict[str, Any]:
    by_channel: dict[str, list[str]] = {}
    for (channel, _index), state in segment_states(rows).items():
        by_channel.setdefault(channel, []).append(state)
    return {"channels": [
        {"channel": channel, "label": CHANNEL_LABELS.get(channel, channel),
         **{state: states.count(state) for state in ("sent", "failed", "unknown", "pending")}, "total": len(states)}
        for channel, states in by_channel.items()]}


def overall_status(rows: Iterable[dict[str, Any]]) -> str:
    states = set(segment_states(rows).values())
    if not states:
        return "not_sent"
    if "pending" in states:
        return "pending"
    if len(states) == 1:
        return states.pop()
    return "partial" if "sent" in states else "unknown"


class ReportDispatcher:
    """``tick`` sends what is due. ``changed``: called with the run whose deliveries have changed."""

    def __init__(self, runtime: Any, *, now: Callable[[], datetime], changed: Callable[[str], None], stop: threading.Event) -> None:
        self._runtime, self._database = runtime, runtime.database
        self._now, self._changed, self._stop = now, changed, stop
        self._lock = threading.Lock()
        self._unsaved: dict[str, tuple[str, dict[str, Any]]] = {}  # what became of deliveries, not in the database yet
        self._stale: set[str] = set()  # runs whose state does not say yet what became of their deliveries

    def recover(self) -> None:
        """After a start of the program: nothing is being sent now."""
        runs = set()
        now = iso(self._now())
        for row in self._database.list_snmp_deliveries(statuses=("sending", "pending", "failed")):
            if row["status"] == "sending":
                patch = {"status": "unknown", "retryable": 0, "last_error": INTERRUPTED}
            elif is_open(row) and row["expires_at"] < now:
                patch = {"status": "failed", "retryable": 0, "last_error": EXPIRED}
            else:
                continue
            self._database.update_snmp_delivery(row["delivery_id"], {**patch, "updated_at": now})
            runs.add(row["run_id"])
        # The program may also have ended after a delivery was stored and before its run was. A run without any
        # deliveries is not touched: the service still has to make them.
        for run_id, status in self._database.list_unsettled_snmp_runs().items():
            rows = self._database.list_snmp_deliveries(run_ids=[run_id])
            if rows and overall_status(rows) != status:
                runs.add(run_id)
        self._stale |= runs
        self._refresh()

    def tick(self) -> None:
        with self._lock:
            self._save_the_rest()
            waiting: set[str] = set()  # channels that take nothing now
            held: set[tuple[str, str]] = set()  # batches whose next segment has to wait: they arrive in order
            runs: dict[str, dict[str, Any] | None] = {}
            for row in self._database.list_snmp_deliveries(statuses=("pending", "failed")):
                if self._stop.is_set():
                    return
                channel, lane = row["channel"], (row["send_batch_id"], row["channel"])
                if not is_open(row) or row["delivery_id"] in self._unsaved:
                    continue
                now = iso(self._now())
                if row["expires_at"] < now:
                    self._settle(row, {"status": "failed", "retryable": 0, "last_error": EXPIRED})
                elif row["webhook_hash"] != self._runtime.notifier.channel_webhook_hash(channel):
                    self._settle(row, {"status": "failed", "retryable": 0, "last_error": ADDRESS_CHANGED})
                elif channel in waiting or lane in held:
                    continue
                elif row["next_retry_at"] and row["next_retry_at"] > now:
                    held.add(lane)
                elif self._runtime.notifier.report_wait_seconds(channel) > 0:
                    waiting.add(channel)
                else:
                    if row["run_id"] not in runs:
                        runs[row["run_id"]] = self._database.get_snmp_run_detail(row["run_id"])
                    if not self._send(row, runs[row["run_id"]]):
                        held.add(lane)

    def _send(self, row: dict[str, Any], run: dict[str, Any] | None) -> bool:
        """Whether the next segment may follow."""
        text = next((segment["content_markdown"] for segment in (run or {}).get("reports", ()) if all(
            segment[name] == row[name] for name in ("report_mode", "channel", "segment_index"))), None)
        if run is None or text is None:
            self._settle(row, {"status": "failed", "retryable": 0, "last_error": "报告内容已不存在"})
            return True
        if row["is_resend"]:
            text = prepend_resend_header(text, run["started_at"])
        try:
            if not self._database.claim_snmp_delivery(row["delivery_id"], iso(self._now())):
                return False
        except sqlite3.Error:
            _logger.exception("无法登记巡检报告的发送，本次不发送")
            return False
        outcome = self._runtime.notifier.send_channel_detailed(row["channel"], text, priority="report", log_kind="report")
        now, attempts = self._now(), row["attempts"] + 1
        patch: dict[str, Any] = {"status": outcome.state, "retryable": int(outcome.retryable), "last_error": outcome.error or "", "next_retry_at": None}
        if outcome.state == "sent":
            patch |= {"sent_at": iso(now), "last_error": ""}
        elif outcome.state == "failed" and outcome.retryable:
            wait = max(outcome.retry_after_seconds or 0, RETRY_SECONDS * 2 ** attempts)
            patch["next_retry_at"] = iso(now + timedelta(seconds=wait))
        self._settle(row, patch)
        return not (outcome.state == "failed" and outcome.retryable and attempts < row["max_attempts"])

    def _settle(self, row: dict[str, Any], patch: dict[str, Any]) -> None:
        self._unsaved[row["delivery_id"]] = row["run_id"], {**patch, "updated_at": iso(self._now())}
        self._save_the_rest()

    def _save_the_rest(self) -> None:
        for delivery_id, (run_id, patch) in list(self._unsaved.items()):
            try:
                self._database.update_snmp_delivery(delivery_id, patch)
            except sqlite3.Error:
                _logger.exception("无法保存巡检报告的投递结果，稍后重试（不会重复发送）")
                break
            except ValueError:  # deleted in the meantime
                del self._unsaved[delivery_id]
                continue
            del self._unsaved[delivery_id]
            self._stale.add(run_id)
        self._refresh()

    def _refresh(self) -> None:
        for run_id in list(self._stale):
            try:
                status = overall_status(self._database.list_snmp_deliveries(run_ids=[run_id]))
                self._database.finalize_snmp_run_atomic(run_id, {"delivery_status": status}, [], [], [])
                self._changed(run_id)
            except sqlite3.Error:
                _logger.exception("无法更新巡检批次的投递状态，稍后重试")
                return
            except ValueError:  # deleted in the meantime
                pass
            self._stale.discard(run_id)
