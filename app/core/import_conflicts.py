"""Imported targets that may or may not be a device that is already there (V4.2 R4.2).

The same name or the same address is a hint, never a proof. What the user has not decided is taken
in as a target of its own and marked ``unclaimed``: it is monitored, and nothing is merged or lost.
"""
from __future__ import annotations

from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass
from typing import Any
from urllib.parse import urlsplit

from app.core.identity import IDS, LEDGER_FIELDS, Triple, new_id, triple_of, valid_id, without_ids

Target = dict[str, Any]
KINDS = {
    "same_name": "名称相同，地址不同",
    "same_address": "地址相同，名称不同",
    "same_host": "主机相同，端口或网址不同",
    "other_protocol": "主机相同，检测方式不同",
    "other_address": "资产编号相同，地址不同",
}
MARK_FIELDS = ("check_id", "asset_id", "name", "address", "check_type")
MAX_HINTS = 8  # for one target: a hundred pages of one server say no more than the first few
UPDATE, SAME_ASSET, SEPARATE, UNCLAIMED, SKIP = "update", "same_asset", "separate", "unclaimed", "skip"


@dataclass(frozen=True)
class Conflict:
    index: int  # of the imported target
    kind: str
    other: Target

    def view(self, *, present: bool, skip: bool = False) -> dict[str, Any]:
        """``present``: the other one is monitored now, so that this one can be it."""
        actions = [*([UPDATE] if present and self.kind != "other_protocol" else []), SAME_ASSET, SEPARATE, UNCLAIMED,
                   *([SKIP] if skip else [])]
        return {"kind": self.kind, "label": KINDS[self.kind], "key": "|".join(triple_of(self.other)), "actions": actions,
                **{name: str(self.other.get(name, "")) for name in ("name", "address", "check_type")}}


def host_of(target: Target) -> str:
    address = str(target.get("address", "")).strip().lower()
    if "://" in address:
        try:
            return urlsplit(address).hostname or address
        except ValueError:
            return address
    host, _colon, port = address.partition(":")
    return host if port.isdigit() else address


def _kind(new: Target, other: Target) -> str | None:
    if host_of(new) == host_of(other):
        if new.get("check_type") != other.get("check_type"):
            return "other_protocol"
        if str(new.get("name", "")).strip() == str(other.get("name", "")).strip():
            return "same_name"
        return "same_address" if new.get("address") == other.get("address") else "same_host"
    if str(new.get("name", "")).strip() == str(other.get("name", "")).strip():
        return "same_name"
    tag = str(new.get("asset_tag") or "").strip()
    return "other_address" if tag and tag == str(other.get("asset_tag") or "").strip() else None


def find_conflicts(new: list[Target], existing: Iterable[Target], *, among_new: bool = True) -> list[list[Conflict]]:
    """For each of ``new``: what it may be the same as, at most ``MAX_HINTS`` each, those of ``existing``
    first. ``among_new``: earlier ones of ``new`` count too."""
    by_hint: dict[tuple[str, str], list[Target]] = {}

    def hints(target: Target) -> list[tuple[str, str]]:
        tag = str(target.get("asset_tag") or "").strip()
        return [("host", host_of(target)), ("name", str(target.get("name", "")).strip()), *([("tag", tag)] if tag else [])]

    def remember(target: Target) -> None:
        for hint in hints(target):
            if len(known := by_hint.setdefault(hint, [])) < MAX_HINTS:
                known.append(target)
    for target in existing:
        remember(target)
    found = []
    for index, target in enumerate(new):
        others = {id(other): other for hint in hints(target) for other in by_hint.get(hint, ())}
        found.append([Conflict(index, kind, other) for other in others.values() if (kind := _kind(target, other)) is not None][:MAX_HINTS])
        if among_new:
            remember(target)
    return found


def mark(target: Target, conflicts: list[Conflict]) -> Target:
    """Taken in, but whether it is one of the others is still open."""
    if not conflicts:
        return target
    return {**target, "unclaimed": [_mark(found.kind, found.other) for found in conflicts]}


def _mark(kind: str, other: Target) -> dict[str, str]:
    return {"kind": kind, **{name: str(other.get(name, "")) for name in MARK_FIELDS}}


def marks_of(target: Target) -> list[dict[str, str]]:
    """The open questions of a target, without what is damaged or asks whether it is itself: files and
    bundles may say anything."""
    marks = target.get("unclaimed")
    return [{name: item[name] for name in ("kind", *MARK_FIELDS)} for item in marks
            if isinstance(item, dict) and all(isinstance(item.get(name), str) for name in ("kind", *MARK_FIELDS))
            and item["kind"] in KINDS and item["check_id"] not in ("", target.get("check_id")) and item["asset_id"]] if isinstance(marks, list) else []


def with_marks(target: Target, marks: list[dict[str, str]]) -> Target:
    return {**target, "unclaimed": marks} if marks else claimed(target)


def redirect_marks(targets: list[Target], now: dict[str, Target]) -> list[Target]:
    """``now``: by check id, the target that took the place of that check. The questions about it are
    about its successor now; nobody asks twice, or about oneself."""
    def redirect(target: Target) -> Target:
        marks = marks_of(target)
        if not any(item["check_id"] in now for item in marks):
            return target
        left: dict[str, dict[str, str]] = {}
        for item in marks:
            other = now.get(item["check_id"])
            if other is not None:
                item = _mark(_kind(target, other) or item["kind"], other)
            if item["check_id"] != target.get("check_id"):
                left.setdefault(item["check_id"], item)
        return with_marks(target, list(left.values()))
    return [redirect(target) for target in targets]


def claimed(target: Target) -> Target:
    return {key: value for key, value in target.items() if key != "unclaimed"}


def unclaimed_view(target: Target) -> list[dict[str, str]]:
    return [{"label": KINDS[item["kind"]], **{name: value for name, value in item.items() if name != "asset_id"}}
            for item in marks_of(target)]


def free_name(target: Target, names: set[str]) -> str:
    """Names are unique. What makes this one different is added to it."""
    name = str(target["name"])
    if name not in names:
        return name
    for longer in _longer_names(target):
        if longer not in names:
            return longer
    number = 2
    while f"{longer} {number}" in names:
        number += 1
    return f"{longer} {number}"


def _longer_names(target: Target) -> tuple[str, str]:
    name, address = target["name"], target["address"]
    return f"{name} ({address})", f"{name} ({address} {str(target['check_type']).upper()})"


def with_identity(target: Target) -> Target:
    return {**target, **{name: valid_id(target, name) or new_id() for name in IDS}}


def share_ledger(targets: list[Target], index: int) -> list[Target]:
    """The ledger describes the device: all its checks say the same."""
    source = targets[index]
    shared = {name: source.get(name, "") for name in LEDGER_FIELDS}
    return [{**target, **shared} if target.get("asset_id") and target.get("asset_id") == source.get("asset_id") else target
            for target in targets]


def join_asset(targets: list[Target], index: int, asset: str, like: Target | None) -> list[Target]:
    """Make a target a check of that device. What only one of them had in the ledger is kept."""
    joined = {**claimed(targets[index]), "asset_id": asset}
    if like is not None:
        joined.update({name: like.get(name) or joined.get(name, "") for name in LEDGER_FIELDS})
    result = share_ledger([joined if at == index else target for at, target in enumerate(targets)], index)
    own = {target.get("check_id") for target in result if target.get("asset_id") == asset}
    return [_decided(target, own) if target.get("asset_id") == asset else target for target in result]


def _decided(target: Target, own: set[Any]) -> Target:
    """Without the marks for checks that are known to be of the same device now."""
    return with_marks(target, [item for item in marks_of(target) if item["check_id"] not in own])


def moved_target(old: Target, new: Target, kind: str) -> Target:
    """``new`` turned out to be ``old`` with another address, or another name."""
    if kind == "same_name":  # by now ``new`` may have a longer one
        return {**old, "address": new["address"]}
    return {**old, "name": new["name"], "address": new["address"]}


@dataclass
class Merged:
    """The target list after an import, and what became of the imported ones."""
    targets: list[Target]
    created: list[str]
    updated: list[str]
    skipped: list[str]
    unclaimed: list[str]
    errors: list[str]


def merge(new: list[Target], existing: list[Target], decisions: dict[str, Any],
          validate: Callable[[Target, set[str]], Target]) -> Merged:
    """Add imported targets as the user decided: ``{"<index>": {"action": ..., "with": <key>}}``."""
    done = Merged(list(existing), [], [], [], [], [])
    conflicts = find_conflicts(new, existing)
    where = {id(target): at for at, target in enumerate(existing)}  # in the new list; nothing is taken out of it
    places = {triple_of(target): at for at, target in enumerate(existing)}
    names = {str(target.get("name", "")) for target in existing}
    updated: set[int] = set()
    for index, target in enumerate(new):
        decision = decisions.get(str(index))
        decision = decision if isinstance(decision, dict) else {}
        action, name = str(decision.get("action") or UNCLAIMED), str(target["name"])
        if action == SKIP or (there := already_there(target, places)) is not None:
            done.skipped.append(name)
            if action != SKIP:
                where[id(target)] = there
            continue
        others = [found for found in conflicts[index] if id(found.other) in where]
        chosen = next((found for found in others if "|".join(triple_of(found.other)) == decision.get("with")), None)
        if action == UPDATE and chosen is not None and (
                chosen.kind == "other_protocol" or where[id(chosen.other)] >= len(existing)):
            chosen = None
        if action == UPDATE and chosen is not None and where[id(chosen.other)] in updated:
            done.errors.append(f"{name}：前面已有一行被选为与「{chosen.other.get('name')}」是同一个")
            continue
        if action not in (SEPARATE, UNCLAIMED) and chosen is None:
            done.errors.append(f"{name}：所选的设备已不存在，请重新预检")
            continue
        try:
            if chosen is not None and action == UPDATE:
                at = where[id(chosen.other)]
                old = done.targets[at]
                done.targets[at] = validate(moved_target(old, target, chosen.kind), names - {str(old["name"])})
                updated.add(at)
                where[id(target)] = at
                places.pop(triple_of(old), None)
                places[triple_of(done.targets[at])] = at
                names = names - {str(old["name"])} | {str(done.targets[at]["name"])}
                done.updated.append(str(done.targets[at]["name"]))
                continue
            added = with_identity(validate({**fresh(target), "name": free_name(target, names)}, names))
        except ValueError as error:
            done.errors.append(f"{name}：{error}")
            continue
        if action == UNCLAIMED and others:
            added = mark(added, [Conflict(index, found.kind, done.targets[where[id(found.other)]]) for found in others])
            done.unclaimed.append(str(added["name"]))
        where[id(target)] = places[triple_of(added)] = len(done.targets)
        names.add(str(added["name"]))
        done.targets.append(added)
        done.created.append(str(added["name"]))
        if chosen is not None and action == SAME_ASSET:
            like = done.targets[where[id(chosen.other)]]
            done.targets = join_asset(done.targets, len(done.targets) - 1, str(like["asset_id"]), like)
    return done


def already_there(target: Target, places: Mapping[Triple, int]) -> int | None:
    """Where an earlier import of the very same line went, maybe under a longer name."""
    names = (str(target["name"]), *_longer_names(target))
    return next((places[triple] for name in names if (triple := triple_of({**target, "name": name})) in places), None)


def fresh(target: Target) -> Target:
    """Imported as a device of its own."""
    return with_identity(claimed(without_ids(target)))


@dataclass
class Matched:
    """A configuration that replaces the present one."""
    targets: list[Target]
    conflicts: list[list[Conflict]]  # by target
    kept: int  # are the same checks as now
    gone: list[str]  # names of present targets that are not in it
    overruled: list[tuple[str, str]]  # whose ledger differed from that of another check of its device, and which one


def match_configuration(new: list[Target], current: list[Target], decisions: dict[str, Any]) -> Matched:
    """Which present target each one of ``new`` is. The id or the whole key says so by itself; anything
    less is a conflict that the user decides, see ``merge``. Raises ``ValueError`` for impossible decisions."""
    by_check = {target["check_id"]: target for target in current if valid_id(target, "check_id")}
    by_triple = {triple_of(target): target for target in current}
    result = [with_marks(target, marks_of(target)) for target in new]
    same: dict[int, Target] = {}
    taken: set[int] = set()
    for find in (lambda target: by_check.get(valid_id(target, "check_id")), lambda target: by_triple.get(triple_of(target))):
        for index, target in enumerate(result):
            if index not in same and (known := find(target)) is not None and id(known) not in taken:
                same[index] = known
                taken.add(id(known))
    devices = _devices(result, same, {str(target.get("asset_id")) for target in current})
    for index, target in enumerate(result):
        known = same.get(index, {})
        asset = devices.get(valid_id(target, "asset_id")) or known.get("asset_id")
        target.update({name: value for name, value in (("asset_id", asset), ("check_id", known.get("check_id"))) if value})
    left = [target for target in current if id(target) not in taken]
    result = [with_identity(target) for target in result]
    # Targets from a version without ids may be checks of one device; with ids that is known.
    among = find_conflicts(result, [])
    against = find_conflicts(result, left, among_new=False)
    conflicts = [[] if index in same else (against[index] + ([] if valid_id(new[index], "check_id") else among[index]))[:MAX_HINTS]
                 for index in range(len(result))]
    claimed_by: dict[int, int] = {}
    for index, found in enumerate(conflicts):
        decision = decisions.get(str(index))
        decision = decision if isinstance(decision, dict) else {}
        action = str(decision.get("action") or UNCLAIMED)
        if not found or action == SEPARATE:
            continue
        if action == UNCLAIMED:
            result[index] = mark(result[index], found)
            continue
        chosen = next((item for item in found if "|".join(triple_of(item.other)) == decision.get("with")), None)
        name = result[index].get("name")
        if chosen is None or action not in (UPDATE, SAME_ASSET):
            raise ValueError(f"「{name}」的选择无效，请重新预检。")
        if action == UPDATE:
            if chosen.kind == "other_protocol" or not any(chosen.other is target for target in left):
                raise ValueError(f"「{name}」不能当作同一个检查项，请选择其他处理方式。")
            if claimed_by.setdefault(id(chosen.other), index) != index:
                raise ValueError(f"有两个目标都被选为与「{chosen.other.get('name')}」是同一个检查项。")
            result[index]["check_id"] = chosen.other.get("check_id") or result[index]["check_id"]
        result[index]["asset_id"] = chosen.other.get("asset_id") or result[index]["asset_id"]
    gone = [str(target.get("name", "")) for target in left if id(target) not in claimed_by]
    result = redirect_marks(result, {check: target for old, target in zip(new, result, strict=True)
                                     if (check := valid_id(old, "check_id")) and check != target["check_id"]})
    result, overruled = _one_ledger(result)
    return Matched(result, conflicts, len(same) + len(claimed_by), gone, overruled)


def _devices(new: list[Target], same: dict[int, Target], present: set[str]) -> dict[str, str]:
    """Which checks are of one device is what the bundle says, if it says it. Its device is the present
    one with that id, or else the one that a check of it belongs to now; two never become one."""
    devices = {asset: asset for target in new if (asset := valid_id(target, "asset_id")) in present}
    used = set(devices)
    for index, target in enumerate(new):
        asset = valid_id(target, "asset_id")
        if not asset or asset in devices or index not in same:
            continue
        now = str(same[index].get("asset_id") or "")
        if now and now not in used:
            devices[asset] = now
            used.add(now)
    return {asset: devices.get(asset, asset) for target in new if (asset := valid_id(target, "asset_id"))}


def _one_ledger(targets: list[Target]) -> tuple[list[Target], list[tuple[str, str]]]:
    """The checks of a device say the same about it: what the first one says that says anything."""
    shared: dict[str, dict[str, tuple[str, str]]] = {}
    for target in targets:
        own = shared.setdefault(target["asset_id"], {})
        for name in LEDGER_FIELDS:
            if value := str(target.get(name) or ""):
                own.setdefault(name, (value, str(target.get("name", ""))))
    overruled = {str(target.get("name", "")): own[name][1] for target in targets for own in (shared[target["asset_id"]],)
                 for name in LEDGER_FIELDS if name in own and str(target.get(name) or own[name][0]) != own[name][0]}
    return [{**target, **{name: value for name, (value, _by) in shared[target["asset_id"]].items()}} for target in targets], \
        list(overruled.items())


def mark_shared_addresses(targets: list[Target]) -> list[Target]:
    """Targets that get their ids for the first time: some may be checks of one device."""
    return [mark(target, found) for target, found in zip(targets, find_conflicts(targets, []), strict=True)]


def resolve(targets: list[Target], items: list[dict[str, Any]]) -> tuple[list[Target], list[tuple[str, str | None]]]:
    """What the user decided later about unclaimed targets: ``{"key", "action", "check_id"}`` each, in any
    order. Returns the targets, and the keys that changed (None: the target is gone, it was another one)."""
    by_key = {"|".join(triple_of(target)): target for target in targets}
    keys = [str(item.get("key") or "") for item in items]
    if not all(key in by_key for key in keys) or len(set(keys)) != len(keys):
        raise ValueError("有目标已不存在或重复，请刷新后重试。")
    checks = [by_key[key].get("check_id") for key in keys]
    if not all(checks):
        raise ValueError("目标还没有标识，请重启程序后重试。")
    became: dict[str, str] = {}  # check -> the one that it was all along
    updated: dict[str, str] = {}  # check -> name of the target that it was claimed by
    changed: list[tuple[str, str | None]] = []
    for item, check in zip(items, checks, strict=True):
        index = next(at for at, target in enumerate(targets) if target.get("check_id") == check)
        target, action = targets[index], str(item.get("action") or "")
        marks = marks_of(target)
        if action == SEPARATE:
            if not marks and not became:
                raise ValueError(f"「{target.get('name')}」没有待确认的事项。")
            targets = [claimed(target) if at == index else other for at, other in enumerate(targets)]
            continue
        wanted = item.get("check_id") if isinstance(item.get("check_id"), str) else ""
        while wanted in became:  # ends: nothing became itself, nor what is gone by now
            wanted = became[wanted]
        chosen = next((found for found in marks if found["check_id"] == wanted), None)
        if chosen is None or action not in (SAME_ASSET, UPDATE):
            raise ValueError(f"请选择「{target.get('name')}」是哪一台设备。")
        at = next((at for at, other in enumerate(targets) if other.get("check_id") == wanted), None)
        if action == SAME_ASSET:
            like = targets[at] if at is not None else None
            targets = join_asset(targets, index, str(like["asset_id"] if like else chosen["asset_id"]), like)
            continue
        if chosen["kind"] == "other_protocol":
            raise ValueError("检测方式不同，不能当作同一个检查项；可以归为同一台设备。")
        if wanted in updated:
            raise ValueError(f"「{updated[wanted]}」和「{target.get('name')}」都被选为同一个检查项，请只选一个。")
        updated[wanted] = str(target.get("name"))
        became[str(target["check_id"])] = wanted
        if at is None:  # that target is gone, but its history is there
            now = {**claimed(target), "asset_id": chosen["asset_id"], "check_id": wanted}
            targets = [now if pos == index else other for pos, other in enumerate(targets)]
        else:
            now = moved_target(targets[at], target, chosen["kind"])
            changed += [("|".join(triple_of(target)), None), ("|".join(triple_of(targets[at])), "|".join(triple_of(now)))]
            targets = [now if pos == at else {**other, "parent": now["name"]} if other.get("parent") == target["name"] else other
                       for pos, other in enumerate(targets) if pos != index]
        targets = redirect_marks(targets, {str(target["check_id"]): now, wanted: now})
    return targets, changed
