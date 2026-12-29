"""What the read-only screens may show: fixed lists of fields, without logins (V4.4 Q4-B).

Both read-only servers (``app.web.readonly_app`` and the older ``app.core.web_server``) answer from here,
so that there is one list. A field that is not named below is not shown.

Inside, a target goes by "name|address|type", which holds its address. Outside it goes by its check id.
Whatever needs the inner key (maintenance, the last result) is looked up before the key is changed.
"""
from __future__ import annotations

import hashlib
import hmac
import re
import secrets
from collections.abc import Iterable
from typing import Any

from app.core.assets import collect_warranty_warnings
from app.core.identity import valid_id
from app.utils.address import has_login, login_parts, login_passwords
from app.utils.redaction import redact_text, safe_address, shown_name, without_login

Row = dict[str, Any]
_SALT = secrets.token_bytes(32)  # keys of targets without an id are good until the next start

TARGET_FIELDS = (
    "key", "name", "address", "check_type", "device_role", "group", "parent", "status", "stale", "latency", "error_msg",
    "check_time", "detail", "metrics", "error_kind", "error_kind_label", "asset_tag", "location", "warranty_until",
    "maintenance", "muted", "down_ancestor", "warnings",
)
MAINTENANCE_FIELDS = ("until", "scope", "label")
TREND_FIELDS = ("key", "name", "address", "check_type", "up", "down", "total", "avg_latency", "last_check_time")
BUCKET_FIELDS = ("key", "hour_start", "up", "down", "other", "total", "last_check_time")
HOURLY_FIELDS = ("bucket_minutes", "window_start", "window_end_exclusive", "hours")
INSPECTION_FIELDS = ("run_id", "inspection_type", "started_at", "finished_at", "status", "total", "completed", "up", "down",
                     "unknown", "pending")
COUNT_FIELDS = ("total", "up", "down", "unknown")
WARRANTY_FIELDS = ("name", "address", "asset_tag", "location", "warranty_until", "days_left", "label")
NODE_FIELDS = ("key", "name", "address", "check_type", "device_role", "group", "parent", "x", "y", "state", "latency", "error_msg",
               "detail", "down_ancestor", "asset_tag", "location")
EDGE_FIELDS = ("source", "target", "state", "label")
GRAPH_COUNT_FIELDS = ("total", "up", "down", "impacted", "edges")
REPORT_FIELDS = ("generated_at", "days", "total_targets", "overall_availability", "overall", "total_incidents")
REPORT_TARGET_FIELDS = ("name", "address", "check_type", "group", "enabled", "samples", "availability", "clear_availability",
                        "coverage", "unknown_share", "maintenance_share", "avg_latency", "outages", "down_samples")
# Not here on purpose: resolution, incident_key, target_key, owner, notes.
INCIDENT_FIELDS = ("key", "name", "address", "check_type", "started_at", "recovered_at", "duration_minutes", "error_msg")
PLATFORM_EVENT_FIELDS = ("title", "affected", "opened_at", "closed_at")

# Made by the program out of its own words, numbers and times. A password that is such a word ("down", "2030") is not
# looked for here: hiding it would spoil the screen and tell nothing less.
FIXED_FIELDS = frozenset((
    "check_type", "device_role", "status", "state", "check_time", "last_check_time", "started_at", "recovered_at", "opened_at", "closed_at",
    "warranty_until", "error_kind", "error_kind_label"))

# The notes are free text; of "上联口：GE0/0/1 -> ..." only what is certainly the name of a port may be shown.
_PORT = re.compile(
    r"(?:(?:(?:ten|forty|hundred|25|40|50|100|200|400|x|m)?-?(?:gigabit|fast)?-?ethernet|(?:25|40|50|100|200|400|x|m)?ge|gi|te|fa|fo|hu|eth"
    r"|eth-trunk|bridge-aggregation|port-channel|lag|trunk|port|vlanif|vlan|ens|eno|bond)\s?\d{1,4}(?:/\d{1,3}){0,3}(?:\.\d{1,4})?"
    r"|\d{1,3}(?:/\d{1,3}){1,3})(?![0-9A-Za-z/._-])", re.IGNORECASE)


def _only(row: Row, fields: Iterable[str]) -> Row:
    return {name: row[name] for name in fields if name in row}


def port_label(label: Any) -> str:
    """``GE0/0/1 -> 核心:GE0/0/2 …`` as ``GE0/0/1 -> GE0/0/2``; empty if it does not begin with a port."""
    local, arrow, remote = str(label or "").strip().partition("->")
    found = _PORT.match(local.strip())
    if found is None:
        return ""
    other = _PORT.match(remote.rsplit(":", 1)[-1].strip()) if arrow else None
    return f"{found[0]} -> {other[0]}" if other else found[0]


class PublicView:
    """For one state of the target list."""

    def __init__(self, targets: list[Row]) -> None:
        self.targets = targets
        self._address: dict[str, str] = {}
        self._names: dict[str, str] = {}
        self._keys: dict[str, str] = {}
        # Of the logins only the passwords: a user name such as "admin" is also a word in other texts.
        self._secrets: list[tuple[str, str]] = []
        taken: set[str] = set()
        for target in targets:
            name, address = str(target.get("name") or ""), str(target.get("address") or "")
            key = f"{target.get('name', '')}|{target.get('address', '')}|{target.get('check_type', '')}"
            shown = shown_name(name, address)
            base, number = shown, 2
            while shown != name and shown in taken:  # names tell the nodes of the map apart
                shown, number = f"{base} ({number})", number + 1
            taken.add(shown)
            self._address[key] = address
            self._names[name] = shown
            self._keys[key] = valid_id(target, "check_id") or self._hashed(key)
            if has_login(address):
                self._secrets.append((address, safe_address(address)))
                self._secrets += [(piece, "***") for piece in (*login_parts(address)[:1], *login_passwords(address))]
        # The longest first: one may be a part of another, whose rest would stay.
        self._secrets.sort(key=lambda secret: -len(secret[0]))

    @staticmethod
    def _hashed(key: str) -> str:
        return "k" + hmac.new(_SALT, key.encode("utf-8", "surrogatepass"), hashlib.sha256).hexdigest()[:24]

    def key(self, key: Any) -> str:
        return self._keys.get(str(key)) or self._hashed(str(key))

    def name(self, name: Any) -> str:
        text = str(name or "")
        return self._names.get(text) or shown_name(text)

    def text(self, value: Any) -> Any:
        """A text that may be about any target."""
        if isinstance(value, dict):
            return {self.text(key): self.text(item) for key, item in value.items()}
        if isinstance(value, (list, tuple)):
            return [self.text(item) for item in value]
        if not isinstance(value, str):
            return value
        for secret, shown in self._secrets:
            value = value.replace(secret, shown)
        return without_login(value)

    def _clean(self, row: Row, fields: Iterable[str], address: str | None = None) -> Row:
        """The named fields; every text without logins, and names and keys as they are known outside."""
        address = str(row.get("address") or "") if address is None else address
        shown = {}
        for field, value in _only(row, fields).items():
            if field == "key":
                value = self.key(value)
            elif field in ("name", "parent", "down_ancestor", "source", "target"):
                value = self.name(value) if value else value
            elif field == "address":
                value = safe_address(value)
            else:
                value = redact_text(value, address)
                if field not in FIXED_FIELDS:
                    value = self.text(value)
            shown[field] = value
        return shown

    # -- what the pages ask for ------------------------------------------------
    def rows(self, rows: list[Row]) -> list[Row]:
        """Rows of targets with their inner keys, after everything was looked up by these."""
        shown = []
        for row in rows:
            if isinstance(row.get("maintenance"), dict):
                row = {**row, "maintenance": _only(row["maintenance"], MAINTENANCE_FIELDS)}
            shown.append(self._clean(row, TARGET_FIELDS))
        return shown

    def overview(self, snapshot: Row, settings: Row) -> Row:
        counts = snapshot.get("status_counts") or {
            "total": len(self.targets), "up": 0, "down": 0, "unknown": len(self.targets)}
        known = int(counts.get("up", 0)) + int(counts.get("down", 0))
        hourly = snapshot.get("hourly_history") or {"hours": [], "buckets": []}
        warn_days = max(0, int(settings.get("warranty_warn_days", 30) or 0))
        return {
            "generated_at": snapshot.get("generated_at", ""),
            "status_counts": _only(counts, COUNT_FIELDS),
            "availability": f"{int(counts.get('up', 0)) / known * 100:.1f}%" if known else "--",
            "today_inspection": _only(snapshot.get("today_inspection") or {}, INSPECTION_FIELDS),
            # 24h aggregates for the wall's heatmap; names are already public on /api/targets.
            "trends": [self._clean(row, TREND_FIELDS) for row in snapshot.get("trends") or []],
            "hourly_history": {**_only(hourly, HOURLY_FIELDS),
                               "buckets": [{**_only(row, BUCKET_FIELDS), "key": self.key(row.get("key"))} for row in hourly.get("buckets") or []]},
            "warranty_warnings": [
                self._clean(row, WARRANTY_FIELDS) for row in collect_warranty_warnings(self.targets, warn_days=warn_days)],
        }

    def topology(self, graph: Row) -> Row:
        return {
            "nodes": [self._clean(node, NODE_FIELDS) for node in graph.get("nodes") or []],
            "edges": [{**self._clean(edge, EDGE_FIELDS), "label": port_label(edge.get("label"))} for edge in graph.get("edges") or []],
            "counts": _only(graph.get("counts") or {}, GRAPH_COUNT_FIELDS),
        }

    def incidents(self, report: Row) -> Row:
        return {
            **_only(report, REPORT_FIELDS),
            "targets": [self._clean(row, REPORT_TARGET_FIELDS) for row in report.get("targets") or []],
            "incidents": [self._clean({**row, "key": row.get("target_key")}, INCIDENT_FIELDS) for row in report.get("incidents") or []],
        }

    def platform_events(self, rows: list[Row]) -> list[Row]:
        return [{**self._clean(row, PLATFORM_EVENT_FIELDS, ""), "affected": [self.name(name) for name in row.get("affected") or []]}
                for row in rows]


def no_incidents() -> Row:
    return {"days": 7, "total_incidents": 0, "overall_availability": None, "incidents": []}
