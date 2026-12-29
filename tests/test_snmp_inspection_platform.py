"""SNMP inspections across history cleanup, rollback and a move to another computer."""
from __future__ import annotations

import csv
import json
import shutil
import sqlite3
import tempfile
import unittest
from contextlib import closing
from datetime import datetime, timedelta
from pathlib import Path
from unittest import mock

from app.core.snmp_inspection.service import SnmpInspectionService
from app.utils import database, history_cleanup, rollback_export
from app.utils.database import MonitorDatabase
from app.utils.upgrade_guard import ensure_upgrade_safe
from tests.test_snmp_inspection_db import NOW, TABLES, delivery_row, item_row, plan_row, report_row, run_row


class InspectionPlatformTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name) / "旧安装"
        self.config = self.root / "config"
        self.config.mkdir(parents=True)
        self.path = self.root / "data" / "monitor.db"
        self.db = MonitorDatabase(self.path)

    def test_history_cleanup_runs_snmp_inspection_purge_in_short_batches(self):
        now = datetime.now()
        for name in ("expired1", "expired2", "running", "pending", "sending", "future", "orphan"):
            expiry = now + timedelta(minutes=30 if name == "future" else -30)
            self.db.claim_snmp_run(run_row(name, trigger_kind="manual", slot_time="", purge_after=expiry.isoformat(timespec="seconds")))
            self.db.finalize_snmp_run_atomic(
                name, {"collection_status": "running" if name == "running" else "completed"},
                [item_row()], [report_row()], [delivery_row(name, status=name if name in ("pending", "sending") else "sent")])
        with closing(sqlite3.connect(self.path)) as con:
            con.execute("DELETE FROM snmp_inspection_runs WHERE run_id = 'orphan'")
            con.commit()
            turn = mock.MagicMock()
            limits = history_cleanup.Limits.of(30)
            cleanup = history_cleanup.Cleanup(con, limits, lambda: bool(turn.__exit__.call_count), turn)
            # Make a single run fill a batch, then stop as soon as the write turn is released.
            with mock.patch.object(database, "BATCH_ROWS", 2):
                self.assertFalse(cleanup.run())
            self.assertFalse(con.in_transaction)
            self.assertEqual((cleanup.removed, turn.__enter__.call_count, turn.__exit__.call_count), (1, 1, 1))
            cleanup = history_cleanup.Cleanup(con, limits, lambda: False, turn)
            self.assertTrue(cleanup.run())
            self.assertEqual(cleanup.removed, 1)
            self.assertFalse(con.in_transaction)
            for suffix in ("runs", "items", "reports", "deliveries"):
                rows = con.execute(f"SELECT run_id FROM snmp_inspection_{suffix}")
                self.assertEqual({row[0] for row in rows}, {"running", "pending", "sending", "future"}, suffix)

    def test_rollback_export_includes_inspection_tables_without_fingerprints(self):
        backup = self.root / "before.db"
        shutil.copyfile(self.path, backup)
        hook = "https://example.invalid/send?key=hook-token"
        credentials = {"snmp_community": "test-community", "snmp_v3_auth_key": "test-auth", "snmp_v3_priv_key": "test-priv"}
        target = {"check_type": "snmp", "name": "核心", "address": "192.0.2.1", **credentials}
        (self.config / "targets.json").write_text(json.dumps([target]), encoding="utf-8")
        (self.config / ".snmp_ro_hmac.key").write_text("ab" * 32, encoding="ascii")
        self.db.upsert_readonly_confirmation({
            "target_ref": "t1", "target_key": "核心|192.0.2.1|snmp", "credential_fingerprint": "private-fingerprint",
            "approved_custom_profiles_json": {"template": "private-digest"}, "confirmed_at": NOW, "note": hook})
        self.db.save_snmp_plan(plan_row(name=f"巡检 {hook}"))
        self.db.claim_snmp_run(run_row("r1", config_snapshot_json=credentials))
        self.db.finalize_snmp_run_atomic(
            "r1", {"collection_status": "completed"}, [item_row(target_name="核心", error_msg=hook, metrics_json=credentials)],
            [report_row(content_markdown=hook)], [delivery_row("d1", last_error=hook, webhook_hash="private-hash")])
        folder = rollback_export.export_since(self.root, backup)
        self.assertIsNotNone(folder)
        self.assertEqual({path.name for path in folder.glob("SNMP*.csv")}, {
            "SNMP巡检计划.csv", "SNMP巡检批次.csv", "SNMP巡检明细.csv", "SNMP巡检投递.csv", "SNMP只读确认.csv",
        })
        for name, column, value in (("巡检计划", "计划编号", "p1"), ("巡检批次", "巡检编号", "r1"),
                                    ("巡检明细", "名称", "核心"), ("巡检投递", "投递编号", "d1"), ("只读确认", "目标标识", "t1")):
            with (folder / f"SNMP{name}.csv").open(encoding="utf-8-sig", newline="") as handle:
                self.assertEqual([row[column] for row in csv.DictReader(handle)], [value])
        exported = "".join(path.name + path.read_text("utf-8-sig") for path in folder.iterdir())
        for secret in ("credential_fingerprint", "approved_custom_profiles_json", "private-fingerprint", "private-digest",
                       "private-hash", ".snmp_ro_hmac.key", "ab" * 32, "hook-token", *credentials.values()):
            self.assertNotIn(secret, exported)
        shutil.copyfile(self.path, backup)
        self.assertIsNone(rollback_export.export_since(self.root, backup))

    def test_rollback_export_redacts_snmp_labels_and_preserves_operational_fields(self):
        backup = self.root / "before.db"
        shutil.copyfile(self.path, backup)
        self.db.save_snmp_plan(plan_row(name="巡检 https://example.invalid/send?key=hook-secret"))
        run_id = "run-20261228-001"
        self.db.claim_snmp_run(run_row(
            run_id, plan_name="早班 192.0.2.10 token=secret123 Bearer secret_tok v4.2.0.1", started_at=NOW))
        self.db.finalize_snmp_run_atomic(
            run_id, {"collection_status": "completed"},
            [item_row(target_name="核心 2001:db8::42 password=pass-secret 版本 4.2.0.1 "
                                  "token = spaced-secret key='quoted secret'")],
            [report_row(content_markdown="private-report")], [delivery_row("d1")])
        self.db.upsert_readonly_confirmation({
            "target_ref": "t1", "target_key": "private-target", "credential_fingerprint": "private-fingerprint",
            "approved_custom_profiles_json": {"template": "private-digest"}, "confirmed_at": NOW,
            "confirmed_by": "运维 key=key-secret&access_token=access-secret&sign=sign-secret"})
        folder = rollback_export.export_since(self.root, backup)
        self.assertIsNotNone(folder)

        def read_row(name):
            with (folder / f"SNMP{name}.csv").open(encoding="utf-8-sig", newline="") as handle:
                row, = csv.DictReader(handle)
                return row

        self.assertEqual(read_row("巡检计划")["名称"], "[地址已隐藏]")
        run = read_row("巡检批次")
        self.assertEqual((run["巡检编号"], run["计划编号"], run["开始时间"], run["采集状态"]),
                         (run_id, "p1", NOW, "completed"))
        self.assertIn("早班 [地址已隐藏]", run["计划名称"])
        self.assertIn("v4.2.0.1", run["计划名称"])
        item = read_row("巡检明细")
        self.assertIn("核心 [地址已隐藏]", item["名称"])
        self.assertIn("版本 4.2.0.1", item["名称"])
        self.assertEqual((item["目标标识"], item["采集状态"]), ("t1", "valid"))
        confirmation = read_row("只读确认")
        self.assertEqual(set(confirmation), {"目标标识", "设备角色", "确认时间", "确认人"})
        self.assertIn("运维", confirmation["确认人"])
        exported = "".join(path.read_text("utf-8-sig") for path in folder.iterdir())
        for secret in ("example.invalid", "hook-secret", "192.0.2.10", "2001:db8::42", "secret123", "secret_tok",
                       "pass-secret", "spaced-secret", "quoted secret", "key-secret", "access-secret", "sign-secret", "private-report",
                       "private-fingerprint", "private-digest", "snmp_inspection_reports"):
            self.assertNotIn(secret, exported)

    def test_v4_to_v5_upgrade_guard_and_cross_machine_db_copy(self):
        with closing(sqlite3.connect(self.path)) as con, con:
            for table in TABLES:  # v4.2.0 predates the six inspection tables.
                con.execute(f"DROP TABLE {table}")
            con.execute("PRAGMA user_version = 4")
            con.execute("INSERT INTO check_history (target_name, target_addr, check_type, status, check_time) "
                        "VALUES ('核心', '192.0.2.1', 'snmp', 'up', ?)", (NOW,))
            con.execute("INSERT INTO inspection_runs VALUES ('web', 'website', ?, NULL, 'running', 1)", (NOW,))
        backup = ensure_upgrade_safe(self.root)
        self.assertIsNotNone(backup)
        for path, version in ((backup / "monitor.db", 4), (self.path, 5)):
            with closing(sqlite3.connect(path)) as con:
                self.assertEqual(con.execute("PRAGMA user_version").fetchone()[0], version)
                self.assertEqual(con.execute("SELECT target_name, status, check_time FROM check_history").fetchall(),
                                 [("核心", "up", NOW)])
                self.assertEqual(con.execute("SELECT run_id FROM inspection_runs").fetchall(), [("web",)])
                names = {row[0] for row in con.execute("SELECT name FROM sqlite_master WHERE type='table'")}
                self.assertEqual(names & TABLES, TABLES if version == 5 else set())
        self.assertIsNone(ensure_upgrade_safe(self.root))

        def service(root):
            runtime = mock.Mock(database=MonitorDatabase(root / "data" / "monitor.db"))
            runtime.get_state_snapshot.return_value = {"targets": [
                {"name": ref, "check_id": ref, "address": f"192.0.2.{i}", "check_type": "snmp", "enabled": True,
                 "snmp_version": ref, "device_role": "switch"} for i, ref in enumerate(("v2c", "v3"), 1)]}
            result = SnmpInspectionService(runtime, config_dir=root / "config")
            self.addCleanup(result.stop)
            return result

        original = service(self.root)
        original.confirm_readonly(["v2c", "v3"])
        self.assertEqual([row["status"] for row in original.readonly_status()], ["confirmed"] * 2)
        other = self.root.parent / "新安装"
        (other / "data").mkdir(parents=True)
        shutil.copyfile(self.path, other / "data" / "monitor.db")
        self.assertFalse((other / "config" / ".snmp_ro_hmac.key").exists())
        copied = service(other)
        self.assertEqual([row["status"] for row in copied.readonly_status()], ["invalidated"] * 2)
        with self.assertRaisesRegex(ValueError, "已确认只读授权"):
            copied.create_plan({**copied.morning_template(), "enabled": True, "channels": ["wechat"]})
