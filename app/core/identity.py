"""Which device and which check a target is, whatever it is called and wherever it is reached (V4.2 R4.1).

The key of a target, "name|address|type", says how it is reached now; everything live goes by it.
Beside it a target carries two ids that never change: ``check_id`` for this check and ``asset_id``
for the device, which may have several checks. The database keeps the keys every check has had, and
since when, so that history from before there were ids is found as well.

A new name or address leaves both ids alone. Another check type is a new check of the same device,
since the latency of a ping and of a web page cannot be compared. The same name or address alone
never makes two targets one device.
"""
from __future__ import annotations

import json
import uuid
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any, TypeVar

Triple = tuple[str, str, str]
IDS = ("asset_id", "check_id")
LEDGER_FIELDS = ("asset_tag", "location", "owner", "warranty_until")
V = TypeVar("V")
ALWAYS = ""  # an alias that is valid since before anything was recorded


@dataclass(frozen=True)
class Alias:
    check_id: str
    triple: Triple
    valid_from: str
    valid_to: str | None = None


@dataclass
class Known:
    """What the database knows. Times are local, like those of the results."""
    assets: dict[str, tuple[str, bool]] = field(default_factory=dict)  # description, retired
    checks: dict[str, tuple[str, bool]] = field(default_factory=dict)  # asset, retired
    aliases: list[Alias] = field(default_factory=list)


@dataclass
class Plan:
    """What has to change so that the database agrees with ``targets``."""
    targets: list[dict[str, Any]]
    now: str
    assets: dict[str, str] = field(default_factory=dict)  # new, back again or described differently
    checks: dict[str, str] = field(default_factory=dict)  # new, back again or of another asset
    retired_checks: list[str] = field(default_factory=list)
    retired_assets: dict[str, str | None] = field(default_factory=dict)  # replaced by
    closed: list[Alias] = field(default_factory=list)
    opened: list[Alias] = field(default_factory=list)
    moves: list[tuple[Alias, Triple]] = field(default_factory=list)

    @property
    def is_empty(self) -> bool:
        return not (self.assets or self.checks or self.retired_checks or self.retired_assets or self.closed or self.opened)

    @property
    def moved(self) -> dict[Triple, Triple]:
        return {alias.triple: triple for alias, triple in self.moves}

    @property
    def renames(self) -> dict[str, str]:
        """``moved`` with the keys as text."""
        return {"|".join(old): "|".join(new) for old, new in self.moved.items()}


def new_id() -> str:
    return uuid.uuid4().hex


def triple_of(target: dict[str, Any]) -> Triple:
    return str(target.get("name", "")), str(target.get("address", "")), str(target.get("check_type", ""))


def without_ids(target: dict[str, Any]) -> dict[str, Any]:
    return {key: value for key, value in target.items() if key not in IDS}


def _described(targets: list[dict[str, Any]]) -> str:
    """The device as its first target shows it; kept so that it can be named when it is gone."""
    first = targets[0]
    return json.dumps({"name": str(first.get("name", "")), "address": str(first.get("address", "")),
                       **{name: str(first.get(name) or "") for name in LEDGER_FIELDS}}, ensure_ascii=False)


def valid_id(target: dict[str, Any], name: str) -> str:
    value = target.get(name)
    return value if isinstance(value, str) and 0 < len(value) <= 64 else ""


def reconcile(targets: list[dict[str, Any]], known: Known, now: str, *,
              last_seen: Callable[[Triple], str | None] | None = None) -> Plan:
    """Give every target its ids and find out what changed.

    ``last_seen`` is given at the start of the program, when the files may have been changed by hand
    or by an older version meanwhile: when results under a key were last stored. Then results without
    ids since that moment belong to the target as it is now.
    """
    open_by_check = {alias.check_id: alias for alias in known.aliases if alias.valid_to is None}
    open_by_triple = {alias.triple: alias for alias in open_by_check.values()}
    owners = _owners(targets, open_by_check)
    claimed = {valid_id(targets[index], "check_id") for index in owners}

    plan = Plan([], now)
    by_asset: dict[str, list[dict[str, Any]]] = {}
    for index, target in enumerate(targets):
        triple = triple_of(target)
        check = valid_id(target, "check_id") if index in owners else ""
        asset = valid_id(target, "asset_id") if check or not valid_id(target, "check_id") else ""
        if not check and (alias := open_by_triple.get(triple)) is not None and alias.check_id not in claimed:
            check = alias.check_id
            claimed.add(check)
        alias = open_by_check.get(check)
        asset = asset or known.checks.get(check, ("", False))[0]
        if alias is not None and alias.triple[2] != triple[2]:
            check = ""
        check, asset = check or new_id(), asset or new_id()
        done = {**target, "asset_id": asset, "check_id": check}
        plan.targets.append(done)
        by_asset.setdefault(asset, []).append(done)
        if known.checks.get(check) != (asset, False):
            plan.checks[check] = asset
        alias = open_by_check.get(check)
        if alias is not None and alias.triple == triple:
            continue
        since = _since(triple, alias, known, now, last_seen)
        plan.opened.append(Alias(check, triple, since))
        if alias is not None:
            plan.closed.append(Alias(check, alias.triple, alias.valid_from, since))
            plan.moves.append((alias, triple))
    _retire(plan, known, by_asset, open_by_check)
    return plan


def _owners(targets: list[dict[str, Any]], open_by_check: dict[str, Alias]) -> set[int]:
    """Of targets with the same check id (copied by hand or by an older version) only one keeps it."""
    owner: dict[str, int] = {}
    for index, target in enumerate(targets):
        check = valid_id(target, "check_id")
        if not check:
            continue
        alias = open_by_check.get(check)
        if check not in owner or alias is not None and alias.triple == triple_of(target):
            owner[check] = index
    return set(owner.values())


def _since(triple: Triple, before: Alias | None, known: Known, now: str,
           last_seen: Callable[[Triple], str | None] | None) -> str:
    if not known.checks:
        return ALWAYS  # the first time: whatever was recorded under this key is its own
    if last_seen is None:
        return now
    if before is not None:
        return last_seen(before.triple) or before.valid_from
    return max((alias.valid_to or now for alias in known.aliases if alias.triple == triple), default=ALWAYS)


def _retire(plan: Plan, known: Known, by_asset: dict[str, list[dict[str, Any]]], open_by_check: dict[str, Alias]) -> None:
    for asset, targets in by_asset.items():
        described = _described(targets)
        if known.assets.get(asset) != (described, False):
            plan.assets[asset] = described
    present = {target["check_id"]: target for target in plan.targets}
    now_at = {triple_of(target): target["asset_id"] for target in plan.targets}
    successor: dict[str, str] = {}
    for check, (asset, retired) in known.checks.items():
        if check in present:
            continue
        alias = open_by_check.get(check)
        if alias is not None:
            plan.closed.append(Alias(check, alias.triple, alias.valid_from, plan.now))
            if alias.triple in now_at:
                successor[asset] = now_at[alias.triple]
        if not retired:
            plan.retired_checks.append(check)
    for asset, (_described_as, retired) in known.assets.items():
        if asset not in by_asset and not retired:
            plan.retired_assets[asset] = successor.get(asset)


def moved_keys(values: dict[str, V], moves: dict[str, str]) -> dict[str, V]:
    """``values`` with the keys as they are now. Works for targets that swapped theirs."""
    taken = set(moves) | set(moves.values())
    return {**{key: value for key, value in values.items() if key not in taken},
            **{new: values[old] for old, new in moves.items() if old in values}}


def ranges_by_key(aliases: list[Alias]) -> dict[Triple, list[tuple[str, str | None]]]:
    """Under which keys, and when, a check was recorded before results had ids."""
    ranges: dict[Triple, list[tuple[str, str | None]]] = {}
    for alias in aliases:
        ranges.setdefault(alias.triple, []).append((alias.valid_from, alias.valid_to))
    return ranges
