"""Availability by time, not by number of results (V4.2 R3.3).

A result stands for the time until the next one, at most two check cycles (of the interval the
target had then); what is left is unknown,
as is the time covered by an unknown result. So a check that could not be carried out is neither
"up" nor "down", and a gap (the program was off or paused) does not look like an outage.

    coverage                 known time (up or down) of all time
    observed availability    up of the known time
    availability without     the same after taking out the maintenance (the union of its spans)
      maintenance
"""
from __future__ import annotations

from collections.abc import Callable, Iterable
from dataclasses import dataclass, fields
from datetime import datetime
from typing import Any

from app.core.maintenance import parse_utc

CYCLES_PER_RESULT = 2
NO_DATA = "数据不足"
Span = tuple[datetime, datetime]


def _rounded(percent: float) -> float:
    value = round(percent, 2)
    return 99.99 if value == 100 and percent < 100 else value  # an outage never disappears by rounding


def _percent(part: float, whole: float) -> float | None:
    return _rounded(part / whole * 100) if whole > 0 else None


@dataclass(frozen=True)
class Shares:
    """Seconds. ``*_clear``: outside maintenance."""
    total: float = 0
    up: float = 0
    down: float = 0
    maintenance: float = 0
    up_clear: float = 0
    down_clear: float = 0

    @property
    def unknown(self) -> float:
        return self.total - self.up - self.down

    @property
    def coverage(self) -> float | None:
        return _percent(self.up + self.down, self.total)

    @property
    def unknown_share(self) -> float | None:
        return _percent(self.unknown, self.total)

    @property
    def maintenance_share(self) -> float | None:
        return _percent(self.maintenance, self.total)

    @property
    def observed_availability(self) -> float | None:
        return _percent(self.up, self.up + self.down)

    @property
    def clear_availability(self) -> float | None:
        return _percent(self.up_clear, self.up_clear + self.down_clear)

    def summary(self) -> dict[str, float | None]:
        """The figures under the names the API uses."""
        return {
            "availability": self.observed_availability, "clear_availability": self.clear_availability,
            "coverage": self.coverage, "unknown_share": self.unknown_share, "maintenance_share": self.maintenance_share,
        }


def combined(shares: Iterable[Shares]) -> Shares:
    items = list(shares)
    return Shares(*(sum(getattr(item, field.name) for item in items) for field in fields(Shares)))


def percent_text(value: float | None) -> str:
    return NO_DATA if value is None else f"{value:.2f}%"


def describe(shares: Shares) -> str:
    return (f"覆盖率 {percent_text(shares.coverage)}｜未知 {percent_text(shares.unknown_share)}"
            f"｜维护 {percent_text(shares.maintenance_share)}｜可用率 {percent_text(shares.observed_availability)}"
            f"｜扣除维护后 {percent_text(shares.clear_availability)}")


def local_spans(stored: Iterable[tuple[str, str]], start: datetime, end: datetime) -> list[Span]:
    """Stored maintenance (UTC) as the union of its spans in local time, within a period."""
    found: list[Span] = []
    for first, last in stored:
        begin, stop = parse_utc(first), parse_utc(last)  # no usable end: it goes on
        if begin is not None:
            span = (max(start, begin.astimezone().replace(tzinfo=None)),
                    min(end, stop.astimezone().replace(tzinfo=None)) if stop is not None else end)
            if span[0] < span[1]:
                found.append(span)
    merged: list[Span] = []
    for begin, stop in sorted(found):
        if merged and begin <= merged[-1][1]:
            merged[-1] = (merged[-1][0], max(merged[-1][1], stop))
        else:
            merged.append((begin, stop))
    return merged


def measure(
    known: Callable[[datetime, datetime], tuple[float, float]], maintenance: list[Span], start: datetime, end: datetime,
) -> Shares:
    """``known`` gives the seconds (up, down) within a period."""
    if end <= start:
        return Shares()
    up, down = known(start, end)
    within = [known(*span) for span in maintenance]
    return Shares(
        (end - start).total_seconds(), up, down, sum((stop - begin).total_seconds() for begin, stop in maintenance),
        max(0.0, up - sum(part[0] for part in within)), max(0.0, down - sum(part[1] for part in within)))


def mean_summary(rows: list[dict[str, Any]]) -> dict[str, float | None]:
    """The plain mean over the targets with data: each counts the same, whatever its interval."""
    means: dict[str, float | None] = {}
    for name in Shares().summary():
        values = [row[name] for row in rows if row.get(name) is not None]
        means[name] = _rounded(sum(values) / len(values)) if values else None
    return means
