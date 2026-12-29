"""JSON configuration management with safe first-run defaults."""
from __future__ import annotations

import json
import logging
import os
import re
import shutil
import sys
import tempfile
import zipfile
from copy import deepcopy
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from app.core.maintenance import absorb_muted_until
from app.utils.address import strip_login
from app.utils.fs_retry import replace_with_retry
from app.utils.redaction import redact_text


CONFIG_VERSION = 3
CONFIG_VERSION_HINT = (
    "请把 config_version 改回原来的整数版本号（不确定时可删除该字段，程序会按最旧的配置版本升级），"
    "或按回退指南恢复升级前备份。原配置与数据未做任何修改。"
)


class ConfigVersionError(ValueError):
    """settings.json holds a config_version that is not an integer version number."""


def parse_config_version(raw: Any) -> int:
    """The one parser of ``config_version`` (ConfigManager and the upgrade guard both use it).

    A missing value (None) is v1, from before versioning; an int, an integral float or a
    numeric string is that number. Anything else (bool, "abc", 3.5, ...) raises
    ConfigVersionError instead of passing for an old config.
    """
    if raw is None:
        return 1
    if isinstance(raw, int) and not isinstance(raw, bool):
        return raw
    if isinstance(raw, float) and raw.is_integer():
        return int(raw)
    if isinstance(raw, str) and re.fullmatch(r"\s*[+-]?\d+\s*", raw):
        return int(raw)
    shown = json.dumps(raw, ensure_ascii=False) if isinstance(raw, (str, bool, int, float, list, dict)) else repr(raw)
    raise ConfigVersionError(f"config_version 无法识别：{shown}")

# The app targets offline intranets: ship only a LAN example, never a public
# address that would show as down (and alert) on every fresh install.
DEFAULT_TARGETS = [
    {
        "name": "内网网关示例",
        "address": "192.168.1.1",
        "check_type": "ping",
        "device_role": "other",
        "group": "默认",
        "interval": 60,
        "alert_enabled": True,
        "enabled": True,
        "snmp_port": 161,
        "snmp_version": "v2c",
        "snmp_community": "public",
        "http_expected_text": "",
        "http_timeout_seconds": 5,
        "http_verify_tls": True,
        "asset_tag": "",
        "location": "",
        "owner": "",
        "warranty_until": "",
    },
]

DEFAULT_SETTINGS = {
    "config_version": CONFIG_VERSION,
    "wechat_enabled": True,
    "wechat_webhook": "",
    "dingtalk_enabled": False,
    "dingtalk_webhook": "",
    "dingtalk_secret": "",
    "feishu_enabled": False,
    "feishu_webhook": "",
    "feishu_secret": "",
    "custom_webhook_enabled": False,
    "custom_webhook_url": "",
    "custom_webhook_headers": "",
    "custom_webhook_template": "",
    "failure_threshold": 3,
    "cooldown_minutes": 5,
    "send_recovery_notification": True,
    # Local alerts stay useful even when the outbound webhook is unavailable.
    # Each active outage plays at most one sound and one visual prompt.
    "desktop_alert_enabled": True,
    "desktop_alert_sound_enabled": True,
    "desktop_alert_flash_enabled": True,
    "log_level": "INFO",
    "history_retention_days": 30,
    "ping_count": 1,
    "ping_timeout_ms": 2000,
    # Daily inspection report (C08)
    "daily_report_enabled": True,
    "daily_report_time": "08:00",
    # Slow-response / degraded warning (C07); 0 = disabled
    "slow_warning_threshold_ms": 0,
    "slow_warning_consecutive": 3,
    # Multi-target correlation hint threshold (C02); 0 = disabled
    "correlation_alert_threshold": 3,
    # Platform events for unknown results (V4.2 R2.1/R2.2)
    "unknown_escalate_cycles": 5,
    "unknown_escalate_percent": 20,
    "aggregate_min_checks": 3,
    # Free space on the disk with the data (V4.2 R5.2): warn below the larger of the first two;
    # below the third, large files that can wait are not written any more. 0 = off
    "disk_warn_mb": 2048,
    "disk_warn_percent": 10,
    "disk_protect_mb": 500,
    # One-time flag so the shortcut offer dialog is shown only once (C14)
    "shortcut_offered": False,
    # Startup view: "wall" (monitoring wall) or "workbench" (main workbench)
    "startup_view": "wall",
    # Windows HKCU Run autostart (silent to tray)
    "autostart_enabled": False,
    # SNMP resource threshold alerts (0 = disabled)
    "snmp_cpu_threshold": 90,
    "snmp_mem_threshold": 90,
    "snmp_disk_threshold": 90,
    "snmp_temp_threshold": 75,
    "snmp_port_error_threshold": 10,
    "snmp_ddm_low_rx_dbm": -20.0,
    "snmp_hardware_alert_enabled": True,
    # HTTPS certificate expiry warning window in days (0 = disabled)
    "tls_expiry_warn_days": 30,
    # Asset warranty expiry warning window in days (0 = disabled)
    "warranty_warn_days": 30,
    # Built-in LAN read-only Web dashboard (v4.0, disabled by default)
    "web_dashboard_enabled": False,
    "web_dashboard_host": "127.0.0.1",
    "web_dashboard_port": 8765,
    "web_dashboard_password": "",
    # Scheduled read-only switch config backup (v4.0, disabled by default)
    "config_backup_enabled": False,
    "config_backup_time": "02:30",
    # Maintenance windows (app.core.maintenance), and how long a device may take to come back after one
    "maintenance_windows": [],
    "maintenance_grace_seconds": 90,
}

REDACTED_SETTING_KEYS = (
    "wechat_webhook",
    "dingtalk_webhook",
    "dingtalk_secret",
    "feishu_webhook",
    "feishu_secret",
    "custom_webhook_url",
    "custom_webhook_headers",
    "web_dashboard_password",
)

REDACTED_TARGET_KEYS = (
    "snmp_community",
    "snmp_v3_auth_key",
    "snmp_v3_priv_key",
)


def migrate_settings_dict(saved: dict[str, Any]) -> tuple[dict[str, Any], bool]:
    """Upgrade a loaded settings dict to CONFIG_VERSION with backward-compatible defaults."""
    current_ver = parse_config_version(saved.get("config_version"))  # ConfigVersionError if unreadable
    merged = deepcopy(DEFAULT_SETTINGS)
    merged.update(saved)
    migrated = current_ver < CONFIG_VERSION
    if migrated:
        # Preserve legacy WeCom behavior: if upgrading from v1 without explicit toggle, keep enabled.
        if "wechat_enabled" not in saved:
            merged["wechat_enabled"] = True
        merged["config_version"] = CONFIG_VERSION
    return merged, migrated


def migrate_targets_list(raw_targets: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Populate v3.1+ optional asset ledger defaults on older target lists without losing fields."""
    upgraded: list[dict[str, Any]] = []
    for item in raw_targets:
        if not isinstance(item, dict):
            continue
        target = dict(item)
        for field in ("asset_tag", "location", "owner", "warranty_until"):
            target.setdefault(field, "")
        upgraded.append(target)
    return upgraded


def application_root() -> Path:
    """Return the writable folder next to the app, falling back to XDG data dir on read-only Linux installs."""
    if getattr(sys, "frozen", False):
        candidate = Path(sys.executable).resolve().parent
        if sys.platform.startswith("linux") and not os.access(candidate, os.W_OK):
            data_home = Path(os.environ.get("XDG_DATA_HOME") or (Path.home() / ".local" / "share"))
            return data_home / "NetworkMonitor"
        return candidate
    return Path(__file__).resolve().parents[2]


class ConfigManager:
    """Loads and saves target/settings JSON files in the application folder."""

    def __init__(self, root: Path | None = None) -> None:
        self.root = root or application_root()
        self.config_dir = self.root / "config"
        self.targets_path = self.config_dir / "targets.json"
        self.settings_path = self.config_dir / "settings.json"
        self.topology_layout_path = self.config_dir / "topology_layout.json"
        self.custom_oid_profiles_path = self.config_dir / "custom_oid_profiles.json"
        self.ssh_credentials_path = self.config_dir / "ssh_credentials.json"
        self.config_backups_dir = self.root / "data" / "config_backups"

    def ensure_files(self) -> None:
        """Create all runtime folders and default configuration files if absent."""
        for folder in (self.config_dir, self.root / "data", self.root / "logs"):
            folder.mkdir(parents=True, exist_ok=True)
        if not self.targets_path.exists():
            self.save_targets(deepcopy(DEFAULT_TARGETS))
        if not self.settings_path.exists():
            self.save_settings(deepcopy(DEFAULT_SETTINGS))

    def _backup_before_migration(self, from_ver: int, to_ver: int) -> Path:
        """Snapshot existing config files into config/backups/ before an in-place upgrade; fail closed."""
        stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
        backup_dir = self.config_dir / "backups" / f"pre-migrate-v{from_ver}-to-v{to_ver}-{stamp}"
        try:
            backup_dir.mkdir(parents=True, exist_ok=True)
            for candidate in (self.settings_path, self.targets_path, self.topology_layout_path):
                if candidate.exists():
                    shutil.copy2(candidate, backup_dir / candidate.name)
            return backup_dir
        except OSError as exc:
            from app.utils.upgrade_guard import UpgradeBlocked  # lazy: upgrade_guard imports this module

            raise UpgradeBlocked(
                f"升级前备份失败：{exc}", "原配置与数据未做任何修改。请检查磁盘与权限后重新启动。"
            ) from exc

    def load_targets(self) -> list[dict[str, Any]]:
        self.ensure_files()
        value = self._read_json(self.targets_path, DEFAULT_TARGETS)
        return value if isinstance(value, list) else deepcopy(DEFAULT_TARGETS)

    def save_targets(self, targets: list[dict[str, Any]]) -> None:
        self._write_json(self.targets_path, targets)

    def load_settings(self) -> dict[str, Any]:
        self.ensure_files()
        saved = self._read_json(self.settings_path, {})
        if not isinstance(saved, dict):
            return deepcopy(DEFAULT_SETTINGS)
        try:
            old_ver = parse_config_version(saved.get("config_version"))
        except ConfigVersionError as exc:
            from app.utils.upgrade_guard import UpgradeBlocked  # lazy: upgrade_guard imports this module

            raise UpgradeBlocked(f"配置文件 {self.settings_path} 的 {exc}", CONFIG_VERSION_HINT) from exc
        settings, migrated = migrate_settings_dict(saved)
        if migrated:
            self._backup_before_migration(old_ver, CONFIG_VERSION)
            self._write_json(self.settings_path, settings)
        return settings

    def migrate_settings_file(self, *, pre_upgrade_backup: Path) -> bool:
        """The config step of the guarded upgrade: rewrite settings.json at CONFIG_VERSION.

        The verified pre-upgrade backup already holds these exact files, so no
        config/backups snapshot is taken here (it would only need more room). Returns
        True when the file was migrated.
        """
        if not self.settings_path.is_file():
            return False
        try:
            saved = json.loads(self.settings_path.read_text(encoding="utf-8"))
        except ValueError:
            return False  # unreadable JSON: load_settings keeps a .broken copy and starts from defaults
        if not isinstance(saved, dict):
            return False
        settings, migrated = migrate_settings_dict(saved)
        if migrated:
            self._write_json(self.settings_path, settings)
            logging.getLogger("network_monitor.upgrade").info(
                "配置文件已升级到 v%d（原文件保存在升级前备份 %s）", CONFIG_VERSION, pre_upgrade_backup)
        return migrated

    def absorb_old_mutes(
        self, targets: list[dict[str, Any]], settings: dict[str, Any],
    ) -> tuple[list[dict[str, Any]], dict[str, Any]]:
        """Turn the ``muted_until`` of v4.1.1 into maintenance windows, in memory and on disk.

        Done at every start, not as a step of the guarded upgrade: v4.1.1 may have written the files
        since, and which mutes are over depends on the clock. The windows are stored first; when the
        second file cannot be written, the next start finds the same windows and adds nothing.
        """
        windows = settings.get("maintenance_windows")
        targets, windows, changed = absorb_muted_until(
            targets, windows if isinstance(windows, list) else [], datetime.now(timezone.utc))
        if not changed:
            return targets, settings
        settings = {**settings, "maintenance_windows": windows}
        try:
            self.save_settings(settings)
            self.save_targets(targets)
        except OSError:
            logging.getLogger("network_monitor").warning("旧的静默设置已转为维护窗口，但暂时无法保存，下次启动时重试", exc_info=True)
        return targets, settings

    def save_settings(self, settings: dict[str, Any]) -> None:
        merged = deepcopy(DEFAULT_SETTINGS)
        merged.update(settings)
        merged["config_version"] = CONFIG_VERSION
        self._write_json(self.settings_path, merged)

    def load_topology_layout(self) -> dict[str, dict[str, float]]:
        """Load persisted drag-and-drop node coordinates keyed by target name."""
        if not self.topology_layout_path.exists():
            return {}
        raw = self._read_json(self.topology_layout_path, {})
        if not isinstance(raw, dict):
            return {}
        positions: dict[str, dict[str, float]] = {}
        for name, coords in raw.items():
            if not isinstance(coords, dict):
                continue
            try:
                positions[str(name)] = {"x": float(coords["x"]), "y": float(coords["y"])}
            except (KeyError, TypeError, ValueError):
                continue
        return positions

    def save_topology_layout(self, positions: dict[str, dict[str, float]]) -> None:
        """Persist custom topology node coordinates atomically."""
        cleaned: dict[str, dict[str, float]] = {}
        for name, coords in positions.items():
            try:
                cleaned[str(name)] = {"x": round(float(coords["x"]), 1), "y": round(float(coords["y"]), 1)}
            except (KeyError, TypeError, ValueError):
                continue
        self._write_json(self.topology_layout_path, cleaned)

    @staticmethod
    def _read_json(path: Path, fallback: Any) -> Any:
        try:
            with path.open("r", encoding="utf-8") as file:
                return json.load(file)
        except json.JSONDecodeError:
            ConfigManager._backup_corrupt_file(path)
            return deepcopy(fallback)
        except OSError:
            return deepcopy(fallback)

    @staticmethod
    def _write_json(path: Path, content: Any) -> None:
        """Atomically replace JSON only after a recoverable backup is made."""
        path.parent.mkdir(parents=True, exist_ok=True)
        temporary_path: Path | None = None
        try:
            with tempfile.NamedTemporaryFile(
                mode="w", encoding="utf-8", dir=path.parent, prefix=f".{path.stem}.", suffix=".tmp", delete=False,
            ) as file:
                temporary_path = Path(file.name)
                json.dump(content, file, ensure_ascii=False, indent=2)
                file.flush()
                os.fsync(file.fileno())
            if path.exists():
                shutil.copy2(path, path.with_suffix(path.suffix + ".bak"))
            replace_with_retry(temporary_path, path)  # rides out a brief antivirus/indexer lock
            temporary_path = None
        finally:
            if temporary_path is not None:
                try:
                    temporary_path.unlink(missing_ok=True)
                except OSError:
                    pass

    @staticmethod
    def _backup_corrupt_file(path: Path) -> None:
        """Leave a timestamped copy behind instead of erasing hand-edited JSON."""
        if not path.exists():
            return
        stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
        backup = path.with_name(f"{path.stem}.broken-{stamp}{path.suffix}")
        try:
            shutil.copy2(path, backup)
        except OSError:
            # The caller still receives defaults so the desktop program can
            # start; a later save will retain the last valid .bak copy.
            pass


def _without_logins(
    targets: list[dict[str, Any]], settings: dict[str, Any], layout: dict[str, dict[str, float]] | None,
) -> tuple[list[dict[str, Any]], dict[str, Any], dict[str, dict[str, float]] | None]:
    """Addresses without their logins, but still addresses: the bundle can be taken in again. What refers to
    a target by its name or key (parent, map, maintenance, open questions) follows."""
    def key(target: dict[str, Any]) -> str:
        return f"{target.get('name', '')}|{target.get('address', '')}|{target.get('check_type', '')}"

    def cleaned(row: dict[str, Any]) -> dict[str, Any]:
        address = str(row.get("address") or "")
        return {**redact_text(row, address), "address": strip_login(address)}

    safe, names, keys = [], {}, {}
    for target in targets:
        shown = cleaned(target)
        if isinstance(target.get("unclaimed"), list):
            shown["unclaimed"] = [cleaned(mark) if isinstance(mark, dict) else mark for mark in target["unclaimed"]]
        base, number = shown.get("name", ""), 2
        while shown.get("name") != target.get("name") and shown["name"] in names.values():
            shown["name"], number = f"{base} {number}", number + 1
        names[str(target.get("name", ""))] = shown.get("name", "")
        keys[key(target)] = key(shown)
        safe.append(shown)
    for shown, target in zip(safe, targets, strict=True):
        if target.get("parent") in names:
            shown["parent"] = names[target["parent"]]
    windows = settings.get("maintenance_windows")
    if isinstance(windows, list):
        settings = {**settings, "maintenance_windows": [
            {**redact_text(window), "ref": keys.get(str(window.get("ref")), redact_text(window.get("ref")))} if isinstance(window, dict) else window
            for window in windows]}
    return safe, settings, {names.get(name, name): place for name, place in layout.items()} if layout else layout


def export_config_bundle(
    destination: Path,
    targets: list[dict[str, Any]],
    settings: dict[str, Any],
    *,
    redact_secrets: bool = False,
    topology_layout: dict[str, dict[str, float]] | None = None,
) -> None:
    """Export targets, settings, and optional topology layout into a portable ZIP archive."""
    safe_targets = deepcopy(targets)
    safe_settings = deepcopy(settings)
    if redact_secrets:
        safe_targets, safe_settings, topology_layout = _without_logins(safe_targets, safe_settings, topology_layout)
        for key in REDACTED_SETTING_KEYS:
            if key in safe_settings:
                safe_settings[key] = ""
        for window in safe_settings.get("maintenance_windows") or []:
            if isinstance(window, dict):
                window["note"] = ""  # free text: may name people
        for item in safe_targets:
            for key in (*REDACTED_TARGET_KEYS, "notes"):  # notes are free text as well
                if key in item:
                    item[key] = ""
    with zipfile.ZipFile(destination, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("targets.json", json.dumps(safe_targets, ensure_ascii=False, indent=2))
        zf.writestr("settings.json", json.dumps(safe_settings, ensure_ascii=False, indent=2))
        if topology_layout:
            zf.writestr("topology_layout.json", json.dumps(topology_layout, ensure_ascii=False, indent=2))


def _read_zip_member(zf: zipfile.ZipFile, name: str, max_bytes: int | None) -> bytes:
    """Read one member, refusing anything that inflates past ``max_bytes``.

    The declared size is checked first, then the bytes actually inflated,
    because a crafted archive can lie in its header.
    """
    if max_bytes is None:
        return zf.read(name)
    if zf.getinfo(name).file_size > max_bytes:
        raise ValueError(f"配置包中的 {name} 过大。")
    with zf.open(name) as member:
        data = member.read(max_bytes + 1)
    if len(data) > max_bytes:
        raise ValueError(f"配置包中的 {name} 过大。")
    return data


def import_config_bundle(
    source: Path, *, max_member_bytes: int | None = None,
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """Load and validate targets.json and settings.json from a backup ZIP archive."""
    with zipfile.ZipFile(source, "r") as zf:
        names = set(zf.namelist())
        if "targets.json" not in names or "settings.json" not in names:
            raise ValueError("压缩包缺少 targets.json 或 settings.json。")
        raw_targets = json.loads(_read_zip_member(zf, "targets.json", max_member_bytes).decode("utf-8"))
        raw_settings = json.loads(_read_zip_member(zf, "settings.json", max_member_bytes).decode("utf-8"))
    if not isinstance(raw_targets, list) or not isinstance(raw_settings, dict):
        raise ValueError("配置包内容格式无效。")
    merged_settings, _migrated = migrate_settings_dict(raw_settings)
    return migrate_targets_list(raw_targets), merged_settings
