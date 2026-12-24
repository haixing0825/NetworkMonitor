"""What goes by the name or key of a target follows it when these change (V4.2 R4.1).

Used when targets are saved, and once at the start for what an older version changed meanwhile."""
from __future__ import annotations

import logging
import os
from datetime import datetime
from pathlib import Path
from typing import Any

from app.core.config_backup import _safe_device_dir_name
from app.core.identity import Plan, moved_keys, reconcile
from app.core.import_conflicts import mark_shared_addresses
from app.core.maintenance import parse_windows, window_to_dict
from app.utils.config import ConfigManager
from app.utils.database import MonitorDatabase

Targets = list[dict[str, Any]]


def now_text() -> str:
    return datetime.now().isoformat(timespec="seconds")


def new_names(before: Targets, after: Targets) -> dict[str, str]:
    """Old name -> new name, by check id."""
    names = {target["check_id"]: str(target.get("name", "")) for target in before if target.get("check_id")}
    return {names[check]: str(target.get("name", "")) for target in after
            if (check := target.get("check_id")) in names and names[check] != str(target.get("name", ""))}


def follow_parents(targets: Targets, names: dict[str, str], before: Targets | None = None) -> Targets:
    """The children of a renamed target still depend on it, unless they were given another parent."""
    if not names:
        return targets
    present = {str(target.get("name", "")) for target in targets}
    parents = {target["check_id"]: target.get("parent") for target in before or [] if target.get("check_id")}

    def follow(target: dict[str, Any]) -> dict[str, Any]:
        parent = str(target.get("parent") or "")
        if parent in names and (parent not in present or parents.get(target.get("check_id")) == parent):
            return {**target, "parent": names[parent]}
        return target
    return [follow(target) for target in targets]


def move_backup_folders(root: Path, names: dict[str, str], logger: logging.Logger) -> None:
    """The saved configurations of a device are in a folder with its name."""
    waiting: list[tuple[Path, Path]] = []
    for number, (old, new) in enumerate(names.items()):
        source, dest = root / _safe_device_dir_name(old), root / _safe_device_dir_name(new)
        if source == dest or not source.is_dir():
            continue
        aside = root / f".renaming-{os.getpid()}-{number}"
        try:
            source.rename(aside)
            waiting.append((aside, dest))
        except OSError as error:
            logger.warning("设备「%s」改名为「%s」，但配置备份文件夹无法跟随改名：%s", old, new, error)
    for aside, dest in waiting:
        old = root / next(_safe_device_dir_name(name) for name, new in names.items() if _safe_device_dir_name(new) == dest.name)
        try:
            if dest.exists():  # of a device with that name that is gone
                kept = root / f"{dest.name} (原设备 {datetime.now():%Y%m%d-%H%M%S})"
                dest.rename(kept)
                logger.warning("名为「%s」的原设备的配置备份已改存为 %s", dest.name, kept.name)
            aside.rename(dest)
        except OSError as error:
            logger.warning("配置备份文件夹 %s 无法改名：%s", old.name, error)
            try:
                aside.rename(old)
            except OSError:
                logger.exception("配置备份文件夹 %s 暂存为 %s，请手动改回", old.name, aside.name)


def identify_at_start(config: ConfigManager, database: MonitorDatabase, targets: Targets, settings: dict[str, Any],
                      logger: logging.Logger) -> tuple[Targets, dict[str, Any]]:
    """Give ids to targets that have none, and follow what was changed while another version, or
    nobody, looked after the ids. If that cannot be stored now, the next start does it."""
    try:
        known = database.load_identity()
        plan = reconcile(targets, known, now_text(), last_seen=database.last_seen)
        if not known.checks:
            plan.targets = mark_shared_addresses(plan.targets)
        if plan.is_empty and plan.targets == targets:
            return targets, settings
        if not plan.is_empty:
            database.apply_identity(plan)
    except Exception:
        logger.exception("无法核对设备身份，下次启动时重试")
        return targets, settings
    names = {alias.triple[0]: new[0] for alias, new in plan.moves if alias.triple[0] != new[0]}
    targets = follow_parents(plan.targets, names)
    settings = follow_windows(settings, plan)
    try:
        if names:
            config.save_topology_layout(moved_keys(config.load_topology_layout(), names))
            move_backup_folders(config.config_backups_dir, names, logger)
        if plan.moves:
            config.save_settings(settings)
        config.save_targets(targets)
    except OSError:
        logger.warning("设备身份已更新，但暂时无法写入配置文件，下次启动时重试", exc_info=True)
    if plan.checks:
        logger.info("设备身份已核对：%d 个目标，新增 %d 个检查项，%d 个目标的名称或地址有变化",
                    len(targets), len(plan.checks), len(plan.moves))
    return targets, settings


def follow_windows(settings: dict[str, Any], plan: Plan) -> dict[str, Any]:
    windows, _problems = parse_windows(settings.get("maintenance_windows"))
    if not any(window.scope == "target" and window.ref in plan.renames for window in windows):
        return settings
    return {**settings, "maintenance_windows": [
        window_to_dict(window.with_ref(plan.renames.get(window.ref, window.ref)) if window.scope == "target" else window)
        for window in windows]}


def identify(database: MonitorDatabase, targets: Targets, before: Targets) -> tuple[Targets, Plan]:
    """For targets about to be saved: the targets with their ids, and what changes with them."""
    names = new_names(before, targets)
    plan = reconcile(targets, database.load_identity(), now_text())
    return follow_parents(plan.targets, names, before), plan
