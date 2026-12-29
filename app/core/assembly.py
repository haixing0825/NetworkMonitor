"""Builds the monitoring core shared by every front end (the web desktop daemon and its tests)."""
from __future__ import annotations

import logging
import queue
from dataclasses import dataclass
from typing import Any

from app.core.alert import AlertEngine
from app.core.config_backup import backup_targets_batch, summarize_backup_results
from app.core.identity_sync import identify_at_start
from app.core.ledger_service import LedgerService
from app.core.maintenance_keeper import MaintenanceKeeper
from app.core.monitor import MonitorEngine
from app.core.runtime import MonitorRuntime
from app.core.snmp_inspection.service import SnmpInspectionService
from app.core.snmp_profiles import load_custom_profiles, set_custom_profiles
from app.core.ssh_credentials import load_ssh_credentials
from app.integrations.notifiers import MultiChannelNotifier
from app.utils.config import ConfigManager
from app.utils.database import MonitorDatabase
from app.utils.logger import setup_logging
from app.utils.upgrade_guard import ensure_upgrade_safe


@dataclass
class MonitorCore:
    config: ConfigManager
    settings: dict[str, Any]
    targets: list[dict[str, Any]]
    logger: logging.Logger
    database: MonitorDatabase
    event_queue: queue.Queue[dict[str, Any]]
    notifier: MultiChannelNotifier
    monitor: MonitorEngine
    runtime: MonitorRuntime


def build_monitor_core(config: ConfigManager | None = None) -> MonitorCore:
    """Load config, open the database and wire engine + runtime (nothing is started)."""
    config = config or ConfigManager()
    # Attach the log file before the upgrade guard so migration progress is recorded;
    # the configured level is applied once settings are loaded below.
    setup_logging(config.root / "logs")
    ensure_upgrade_safe(config.root, show_notice=True)
    config.ensure_files()
    set_custom_profiles(load_custom_profiles(config.custom_oid_profiles_path))
    settings = config.load_settings()
    logger = setup_logging(config.root / "logs", str(settings.get("log_level", "INFO")))
    database = MonitorDatabase(config.root / "data" / "monitor.db")

    targets, settings = config.absorb_old_mutes(config.load_targets(), settings)
    targets, settings = identify_at_start(config, database, targets, settings, logger)
    # Its own file and its own faults: whatever happens here, the monitoring starts.
    ledger = LedgerService(config.root, logger)
    ledger.start(targets, database.list_assets)
    event_queue: queue.Queue[dict[str, Any]] = queue.Queue()
    notifier = MultiChannelNotifier(settings, logger, log=database)
    maintenance = MaintenanceKeeper(database, logger)
    alert_engine = AlertEngine(
        settings, notifier, logger, state_store=database, event_queue=event_queue, maintenance=maintenance)

    def run_scheduled_config_backup() -> None:
        creds = {c["id"]: c for c in load_ssh_credentials(config.ssh_credentials_path)}
        if not creds:
            return
        results = backup_targets_batch(monitor.targets, creds, config.config_dir, config.config_backups_dir)
        summary = summarize_backup_results(results)
        if results:
            logger.info(
                "定时交换机配置备份完成：共 %d 台，成功 %d 台，有变更 %d 台",
                summary["total"], summary["ok"], summary["changed"],
            )
        for item in summary["new_host_keys"]:
            logger.warning(
                "定时备份首次信任 %s (%s) 的 SSH 主机密钥 %s，请与设备核对",
                item.get("name"), item.get("address"), item.get("new_host_key"),
            )
        for item in summary["host_key_changed"]:
            logger.error("定时备份拒绝连接 %s (%s)：SSH 主机密钥已变化", item.get("name"), item.get("address"))
        if summary["alert_markdown"] and not notifier.send_markdown(summary["alert_markdown"]):
            logger.error("SSH 主机密钥变化告警发送失败（未配置或渠道不可用）")

    monitor = MonitorEngine(
        targets, database, alert_engine, event_queue, logger, config_backup_callback=run_scheduled_config_backup,
        maintenance=maintenance, clean_at_start=True,
    )
    runtime = MonitorRuntime(
        config=config, database=database, monitor=monitor, alert_engine=alert_engine, notifier=notifier,
        event_queue=event_queue, logger=logger, targets=targets, settings=settings, maintenance=maintenance,
    )
    runtime.snmp_inspections = SnmpInspectionService(runtime, config_dir=config.config_dir)
    ledger.attach(runtime)
    return MonitorCore(config, settings, targets, logger, database, event_queue, notifier, monitor, runtime)
