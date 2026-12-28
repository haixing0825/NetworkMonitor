"""Unit tests for v3.1 features: migration backups, asset ledger, multi-channel webhooks, topology & LLDP."""
from __future__ import annotations

import csv
import io
import json
import logging
import sqlite3
import tempfile
import unittest
import zipfile
from datetime import date, datetime
from pathlib import Path
from unittest import mock

import requests

from app.core.assets import (
    collect_warranty_warnings,
    export_asset_ledger_csv,
    validate_warranty_date,
    warranty_days_left,
)
from app.core.daily_report import build_daily_report
from app.core.snmp_check import match_lldp_suggestions, parse_lldp_neighbors
from app.core.topology import apply_lldp_suggestions, build_topology_graph, compute_auto_layout
from app.core.target_schema import normalize_target
from app.integrations.notifiers import (
    CustomWebhookNotifier,
    DingTalkNotifier,
    FeishuNotifier,
    MultiChannelNotifier,
    build_dingtalk_signed_url,
    build_feishu_signature,
    parse_custom_headers,
    render_custom_payload,
)
from app.utils.config import (
    CONFIG_VERSION,
    ConfigManager,
    export_config_bundle,
    import_config_bundle,
)
from app.utils.database import SCHEMA_VERSION, MonitorDatabase


def _make_logger(name: str) -> tuple[logging.Logger, io.StringIO]:
    buf = io.StringIO()
    logger = logging.getLogger(name)
    logger.handlers.clear()
    logger.setLevel(logging.DEBUG)
    logger.propagate = False
    logger.addHandler(logging.StreamHandler(buf))
    return logger, buf


class OfflineMigrationTests(unittest.TestCase):
    def test_config_migration_creates_backup_and_preserves_legacy_wechat(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cfg_dir = root / "config"
            cfg_dir.mkdir(parents=True)
            legacy_settings = {
                "wechat_webhook": "https://qyapi.weixin.qq.com/cgi-bin/webhook/send?key=legacy-key",
                "failure_threshold": 5,
            }
            legacy_targets = [
                {"name": "核心交换机", "address": "10.0.0.1", "check_type": "snmp"},
            ]
            (cfg_dir / "settings.json").write_text(json.dumps(legacy_settings), encoding="utf-8")
            (cfg_dir / "targets.json").write_text(json.dumps(legacy_targets), encoding="utf-8")

            manager = ConfigManager(root)
            loaded = manager.load_settings()
            self.assertEqual(loaded["config_version"], CONFIG_VERSION)
            self.assertTrue(loaded["wechat_enabled"])
            self.assertEqual(loaded["failure_threshold"], 5)
            self.assertEqual(loaded["warranty_warn_days"], 30)

            backups = list((cfg_dir / "backups").glob("pre-migrate-v1-to-v*"))
            self.assertEqual(len(backups), 1)
            self.assertTrue((backups[0] / "settings.json").exists())
            self.assertTrue((backups[0] / "targets.json").exists())

            targets = manager.load_targets()
            self.assertEqual(targets[0]["name"], "核心交换机")
            normalized = normalize_target(targets[0])
            self.assertEqual(normalized["asset_tag"], "")
            self.assertEqual(normalized["warranty_until"], "")

    def test_sqlite_migration_backs_up_v0_database_and_preserves_rows(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "data" / "monitor.db"
            db_path.parent.mkdir(parents=True)
            conn = sqlite3.connect(db_path)
            conn.execute(
                """CREATE TABLE check_history (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    target_name TEXT NOT NULL,
                    target_addr TEXT NOT NULL,
                    check_type TEXT NOT NULL,
                    status TEXT NOT NULL,
                    latency REAL,
                    error_msg TEXT,
                    check_time TEXT NOT NULL
                )"""
            )
            conn.execute(
                "INSERT INTO check_history (target_name, target_addr, check_type, status, latency, error_msg, check_time) "
                "VALUES ('SW1', '10.0.0.1', 'ping', 'up', 1.5, '', '2026-11-25T10:00:00')"
            )
            conn.commit()
            conn.close()

            from app.utils.upgrade_guard import ensure_upgrade_safe

            backup_dir = ensure_upgrade_safe(Path(tmp))
            self.assertIsNotNone(backup_dir)

            db = MonitorDatabase(db_path)
            self.assertEqual(db.get_schema_version(), SCHEMA_VERSION)
            self.assertEqual(len(db.export_rows()), 1)
            backups = list((db_path.parent / "backups").glob("pre-upgrade-*"))
            self.assertEqual(len(backups), 1)
            self.assertTrue((backups[0] / "manifest.json").is_file())
            self.assertTrue((backups[0] / "monitor.db").is_file())

    def test_export_config_bundle_redacts_all_webhook_and_snmp_secrets(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            zip_path = Path(tmp) / "bundle.zip"
            targets = [{
                "name": "SW1", "address": "10.0.0.1", "check_type": "snmp",
                "snmp_community": "secret-comm", "snmp_v3_auth_key": "auth123", "snmp_v3_priv_key": "priv123",
            }]
            settings = {
                "wechat_webhook": "https://qyapi.weixin.qq.com/send?key=wxsecret",
                "dingtalk_webhook": "https://oapi.dingtalk.com/robot/send?access_token=ddtok",
                "dingtalk_secret": "SECding123",
                "feishu_webhook": "https://open.feishu.cn/open-apis/bot/v2/hook/fstok",
                "feishu_secret": "fssec123",
                "custom_webhook_url": "https://ops.internal/hook?token=custtok",
                "custom_webhook_headers": '{"Authorization": "Bearer supersecret"}',
            }
            export_config_bundle(zip_path, targets, settings, redact_secrets=True, topology_layout={"SW1": {"x": 100, "y": 80}})
            with zipfile.ZipFile(zip_path, "r") as zf:
                self.assertIn("topology_layout.json", zf.namelist())
                raw_text = zf.read("settings.json").decode("utf-8") + zf.read("targets.json").decode("utf-8")
            for leaked in ("wxsecret", "ddtok", "SECding123", "fstok", "fssec123", "custtok", "supersecret", "secret-comm", "auth123", "priv123"):
                self.assertNotIn(leaked, raw_text)
            imported_targets, imported_settings = import_config_bundle(zip_path)
            self.assertEqual(imported_targets[0]["snmp_community"], "")
            self.assertEqual(imported_settings["dingtalk_secret"], "")


class AssetLedgerTests(unittest.TestCase):
    def test_warranty_validation_and_warnings(self) -> None:
        self.assertEqual(validate_warranty_date(""), "")
        self.assertEqual(validate_warranty_date("2027-05-01"), "2027-05-01")
        with self.assertRaises(ValueError):
            validate_warranty_date("2027/05/01")

        today = date(2026, 11, 25)
        self.assertEqual(warranty_days_left("2026-11-20", today=today), -5)
        targets = [
            {"name": "核心防火墙", "address": "10.0.0.254", "warranty_until": "2026-11-20", "location": "A01-U2"},
            {"name": "核心交换机", "address": "10.0.0.1", "warranty_until": "2026-12-10", "location": "A01-U4"},
            {"name": "新服务器", "address": "10.0.0.20", "warranty_until": "2028-01-01"},
        ]
        warnings = collect_warranty_warnings(targets, warn_days=30, today=today)
        self.assertEqual([w["name"] for w in warnings], ["核心防火墙", "核心交换机"])
        self.assertIn("已过保 5 天", warnings[0]["label"])
        self.assertIn("剩余 15 天", warnings[1]["label"])

    def test_csv_export_utf8_bom_and_daily_report_section(self) -> None:
        today = date(2026, 11, 25)
        targets = [
            {
                "name": "核心交换机", "group": "核心", "address": "10.0.0.1", "check_type": "snmp",
                "device_role": "switch", "enabled": True, "parent": "", "asset_tag": "IT-SW-001",
                "location": "主机房-A02-U10", "owner": "网络组", "warranty_until": "2026-12-05", "notes": "双电源",
            }
        ]
        snapshot = {
            "status_counts": {"total": 1, "up": 1, "down": 0, "unknown": 0},
            "targets": [{**targets[0], "key": "核心交换机|10.0.0.1|snmp", "status": "up"}],
            "exceptions": [],
            "today_inspection": {"status": "not_started", "total": 0, "up": 0, "down": 0},
        }
        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp) / "assets.csv"
            count = export_asset_ledger_csv(out, targets, snapshot=snapshot, today=today)
            self.assertEqual(count, 1)
            raw_bytes = out.read_bytes()
            self.assertTrue(raw_bytes.startswith(b"\xef\xbb\xbf"))
            rows = list(csv.reader(raw_bytes.decode("utf-8-sig").splitlines()))
            self.assertEqual(rows[0][7], "资产编号")
            self.assertEqual(rows[1][7], "IT-SW-001")
            self.assertEqual(rows[1][11], "10天")

        report = build_daily_report(snapshot, {}, {"warranty_warn_days": 30}, now=datetime(2026, 11, 25, 8, 0))
        self.assertIn("资产维保到期提醒", report)
        self.assertIn("核心交换机", report)
        self.assertIn("剩余 10 天", report)


class MultiChannelWebhookTests(unittest.TestCase):
    def test_dingtalk_signing_and_redaction(self) -> None:
        signed = build_dingtalk_signed_url(
            "https://oapi.dingtalk.com/robot/send?access_token=tok123", "SECmysecret", timestamp_ms=1700000000000,
        )
        self.assertIn("timestamp=1700000000000", signed)
        self.assertIn("sign=", signed)

        logger, buf = _make_logger("test-dingtalk")
        notifier = DingTalkNotifier("https://oapi.dingtalk.com/robot/send?access_token=tok123", logger, secret="SECmysecret")
        with mock.patch("requests.post", side_effect=requests.ConnectionError("failed for https://oapi.dingtalk.com/robot/send?access_token=tok123&sign=abc")):
            self.assertFalse(notifier.send_markdown('# <font color="warning">网哨告警</font>\n> **故障对象**：SW1'))
        logged = buf.getvalue()
        self.assertNotIn("tok123", logged)
        self.assertNotIn("SECmysecret", logged)

    def test_feishu_signature_and_card_payload(self) -> None:
        ts, sign = build_feishu_signature("fs-secret", timestamp_sec=1700000000)
        self.assertEqual(ts, "1700000000")
        self.assertTrue(len(sign) > 10)

        logger, _buf = _make_logger("test-feishu")
        fake_resp = mock.Mock(status_code=200, json=mock.Mock(return_value={"code": 0}))
        with mock.patch("requests.post", return_value=fake_resp) as post_mock:
            ok = FeishuNotifier("https://open.feishu.cn/hook/abc", logger, secret="fs-secret").send_markdown(
                '# <font color="warning">网哨告警</font>\n> **故障对象**：核心路由'
            )
        self.assertTrue(ok)
        sent_json = post_mock.call_args.kwargs["json"]
        self.assertEqual(sent_json["msg_type"], "interactive")
        self.assertEqual(sent_json["card"]["header"]["template"], "red")
        self.assertIn("sign", sent_json)

    def test_custom_webhook_template_and_headers_redaction(self) -> None:
        headers = parse_custom_headers("Authorization: Bearer tok-xyz\nX-Env: prod")
        self.assertEqual(headers["Authorization"], "Bearer tok-xyz")
        payload = render_custom_payload(
            '{"alertTitle": "{{title}}", "msg": "{{content}}", "sev": "{{level}}", "host": "{{target}}"}',
            {"title": '标题"带引号"', "content": "第一行\n第二行", "level": "critical", "target": "SW1", "timestamp": "2026-11-25T10:00:00"},
        )
        self.assertEqual(payload["alertTitle"], '标题"带引号"')
        self.assertEqual(payload["msg"], "第一行\n第二行")
        self.assertEqual(payload["host"], "SW1")

        logger, buf = _make_logger("test-custom")
        notifier = CustomWebhookNotifier(
            "https://ops.internal/api?token=secret999",
            logger,
            headers_raw="Authorization: Bearer secret-bearer",
        )
        with mock.patch("requests.post", side_effect=requests.Timeout("timeout Bearer secret-bearer token=secret999")):
            self.assertFalse(notifier.send_markdown("# 网哨告警\n> test"))
        self.assertNotIn("secret-bearer", buf.getvalue())
        self.assertNotIn("secret999", buf.getvalue())

    def test_multi_channel_dispatches_all_enabled_channels(self) -> None:
        logger, _buf = _make_logger("test-multi")
        settings = {
            "wechat_enabled": True,
            "wechat_webhook": "https://qyapi.weixin.qq.com/send?key=k1",
            "dingtalk_enabled": True,
            "dingtalk_webhook": "https://oapi.dingtalk.com/robot/send?access_token=k2",
            "feishu_enabled": False,
            "feishu_webhook": "https://open.feishu.cn/hook/k3",
            "custom_webhook_enabled": True,
            "custom_webhook_url": "https://ops.internal/hook",
        }
        ok_resp = mock.Mock(status_code=200, json=mock.Mock(return_value={"errcode": 0, "code": 0}))
        with mock.patch("requests.post", return_value=ok_resp) as post_mock:
            delivered = MultiChannelNotifier(settings, logger).send_markdown("# 网哨告警\n> **故障对象**：SW1")
        self.assertTrue(delivered)
        self.assertEqual(post_mock.call_count, 3)


class TopologyAndLldpTests(unittest.TestCase):
    def test_auto_layout_and_graph_impact_states(self) -> None:
        targets = [
            {"name": "Core-SW", "address": "10.0.0.1", "check_type": "snmp", "device_role": "switch", "parent": ""},
            {"name": "Agg-SW1", "address": "10.0.0.2", "check_type": "snmp", "device_role": "switch", "parent": "Core-SW", "notes": "上联口：GE0/0/24 -> Core-SW:GE0/0/1"},
            {"name": "Acc-SW1", "address": "10.0.0.3", "check_type": "ping", "device_role": "switch", "parent": "Agg-SW1"},
            {"name": "Web-App", "address": "10.0.0.10", "check_type": "http", "device_role": "server", "parent": "Core-SW"},
        ]
        layout = compute_auto_layout(targets)
        self.assertLess(layout["Core-SW"]["y"], layout["Agg-SW1"]["y"])
        self.assertLess(layout["Agg-SW1"]["y"], layout["Acc-SW1"]["y"])

        snapshot = {
            "targets": [
                {"name": "Core-SW", "status": "up", "latency": 2.0},
                {"name": "Agg-SW1", "status": "down", "latency": None},
                {"name": "Acc-SW1", "status": "down", "latency": None},
                {"name": "Web-App", "status": "up", "latency": 350.0},
            ]
        }
        graph = build_topology_graph(targets, snapshot, slow_threshold_ms=200)
        by_name = {n["name"]: n for n in graph["nodes"]}
        self.assertEqual(by_name["Core-SW"]["state"], "up")
        self.assertEqual(by_name["Agg-SW1"]["state"], "down")
        self.assertEqual(by_name["Acc-SW1"]["state"], "impacted")
        self.assertEqual(by_name["Acc-SW1"]["down_ancestor"], "Agg-SW1")
        self.assertEqual(by_name["Web-App"]["state"], "slow")

        edge_map = {(e["source"], e["target"]): e for e in graph["edges"]}
        self.assertEqual(edge_map[("Core-SW", "Agg-SW1")]["label"], "GE0/0/24 -> Core-SW:GE0/0/1")
        self.assertEqual(edge_map[("Agg-SW1", "Acc-SW1")]["state"], "impacted")

    def test_lldp_parsing_matching_and_cycle_safe_apply(self) -> None:
        neighbors = parse_lldp_neighbors(
            loc_port_ids=[((1, 0, 8802, 1, 1, 2, 1, 3, 7, 1, 3, 24), "GE0/0/24")],
            loc_port_descs=[((1, 0, 8802, 1, 1, 2, 1, 3, 7, 1, 4, 24), "GigabitEthernet0/0/24")],
            rem_sys_names=[((1, 0, 8802, 1, 1, 2, 1, 4, 1, 1, 9, 100, 24, 1), "Core-SW.corp.local")],
            rem_port_ids=[((1, 0, 8802, 1, 1, 2, 1, 4, 1, 1, 7, 100, 24, 1), "GE0/0/1")],
            rem_port_descs=[],
        )
        self.assertEqual(len(neighbors), 1)
        self.assertEqual(neighbors[0]["local_port"], "GigabitEthernet0/0/24")
        self.assertEqual(neighbors[0]["remote_sys_name"], "Core-SW.corp.local")

        targets = [
            {"name": "Core-SW", "address": "10.0.0.1", "check_type": "snmp", "parent": ""},
            {"name": "Access-1", "address": "10.0.0.2", "check_type": "snmp", "parent": ""},
            {"name": "Access-2", "address": "10.0.0.3", "check_type": "snmp", "parent": "Manual-Parent"},
        ]
        suggestions = match_lldp_suggestions(
            targets,
            {
                "Core-SW": {"sys_name": "Core-SW", "neighbors": []},
                "Access-1": {"sys_name": "Access-1", "neighbors": neighbors},
                "Access-2": {"sys_name": "Access-2", "neighbors": neighbors},
            },
        )
        by_child = {s["child"]: s for s in suggestions}
        self.assertFalse(by_child["Access-1"]["has_existing_parent"])
        self.assertTrue(by_child["Access-2"]["has_existing_parent"])

        updated, applied = apply_lldp_suggestions(
            targets,
            [
                by_child["Access-1"],
                # Attempt to create cycle Core-SW -> Access-1 after Access-1 -> Core-SW
                {"child": "Core-SW", "suggested_parent": "Access-1", "local_port": "GE0/0/1", "remote_port": "GE0/0/24"},
            ],
        )
        self.assertEqual(applied, 1)
        upd_map = {t["name"]: t for t in updated}
        self.assertEqual(upd_map["Access-1"]["parent"], "Core-SW")
        self.assertIn("上联口：GigabitEthernet0/0/24 -> Core-SW:GE0/0/1", upd_map["Access-1"]["notes"])
        self.assertEqual(upd_map["Core-SW"]["parent"], "")


if __name__ == "__main__":
    unittest.main()
