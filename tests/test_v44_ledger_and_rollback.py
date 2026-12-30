"""V4.4 module 3: the asset ledger beside targets.json and monitor.db, and the way back to V4.3."""
import csv
import hashlib
import io
import json
import logging
import os
import shutil
import sqlite3
import stat
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from datetime import datetime, timedelta
from pathlib import Path
from unittest import mock

from fastapi.testclient import TestClient

from app.core.ledger_service import LedgerService
from app.core.session_host_client import HostError, SessionHostClient
from app.core.session_host_protocol import ProtocolError, UsedNonces, issue_ticket, verify_ticket
from app.utils import ledger_backup
from app.utils.config import CONFIG_VERSION, ConfigManager
from app.utils.database import SCHEMA_VERSION
from app.utils.ledger_db import APPLICATION_ID, LedgerDatabase
from app.utils.lock_order import LEDGER_DB, TARGETS_EDIT, LockOrderError, OrderedLock
from tests._fake_session_host import FakeSessionHost
from tests._local_session import login

REPO = Path(__file__).resolve().parents[1]
FOUR = ("asset_tag", "location", "owner", "warranty_until")
SW, WEB, WIN = "a" * 32, "b" * 32, "c" * 32
TARGETS = [
    {"name": "核心", "address": "192.0.2.1", "check_type": "snmp", "device_role": "switch", "group": "机房", "asset_id": SW, "check_id": "1" * 32,
     "asset_tag": "SW-1", "location": "A 柜", "owner": "甲", "warranty_until": "2030-01-01", "snmp_community": "c0mmunity-secret"},
    {"name": "核心 443", "address": "192.0.2.1:443", "check_type": "tcp", "asset_id": SW, "check_id": "2" * 32,
     "asset_tag": "SW-1", "location": "A 柜", "owner": "甲", "warranty_until": "2030-01-01"},
    {"name": "门户", "address": "https://admin:pw-secret@[2001:db8::9]:8443/x", "check_type": "http", "asset_id": WEB, "check_id": "3" * 32},
    {"name": "跳板", "address": "192.0.2.3:3389", "check_type": "tcp", "asset_id": WIN, "check_id": "4" * 32},
]


def write_v43_root(root: Path, targets: list[dict] | None = None) -> None:
    """What V4.3.0 leaves behind, written by the same classes (their formats have not changed)."""
    from app.core.identity_sync import identify_at_start
    from app.utils.database import MonitorDatabase

    config = ConfigManager(root)
    config.ensure_files()
    config.save_targets(targets if targets is not None else TARGETS)
    database = MonitorDatabase(root / "data" / "monitor.db")
    identify_at_start(config, database, config.load_targets(), config.load_settings(), logging.getLogger("test-v44"))


def start(root: Path):
    from app.core.assembly import build_monitor_core

    with mock.patch("app.core.assembly.setup_logging", return_value=logging.getLogger("test-v44")):
        return build_monitor_core(ConfigManager(root))


class Rooted(unittest.TestCase):
    TARGETS = TARGETS

    def setUp(self) -> None:
        logging.getLogger("test-v44").setLevel(logging.CRITICAL)
        self.addCleanup(logging.getLogger("test-v44").setLevel, logging.NOTSET)
        if os.environ.get("NM_TEST_LOG"):
            logging.getLogger("test-v44").setLevel(logging.DEBUG)
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name) / "app"
        self.runtime_dir = Path(tmp.name) / "run"
        self.runtime_dir.mkdir()
        write_v43_root(self.root, self.TARGETS)

    def config_targets(self) -> list[dict]:
        return ConfigManager(self.root).load_targets()

    def sql(self, query: str, *values) -> list[tuple]:
        connection = sqlite3.connect(self.root / "data" / "ledger.db")
        try:
            rows = connection.execute(query, values).fetchall()
            connection.commit()
            return rows
        finally:
            connection.close()


class LedgerApi(Rooted):
    PORT = 19520

    def setUp(self) -> None:
        super().setUp()
        self.boot()

    def boot(self) -> None:
        from app.web.local_app import create_local_app
        from app.web.local_auth import LocalAuthManager

        static = self.root / "web"
        static.mkdir(exist_ok=True)
        (static / "index.html").write_text("<html><head></head></html>", encoding="utf-8")
        self.core = start(self.root)
        self.rt = self.core.runtime
        self.ledger = self.rt.ledger
        self.ledger.host = SessionHostClient(lambda: self.runtime_dir, timeout=5)
        auth = LocalAuthManager(expected_port=self.PORT)
        self.app = create_local_app(self.rt, auth, on_show_window=lambda: None, static_dir=static)
        auth.issue_bootstrap_file(self.root)
        self.client = TestClient(self.app, base_url=f"http://127.0.0.1:{self.PORT}", client=("127.0.0.1", 50000))
        login(self.client, auth)
        self.hdrs = {"X-NM-Requested-With": "1", "Origin": f"http://127.0.0.1:{self.PORT}"}

    def call(self, method: str, path: str, body=None, status: int = 200):
        response = self.client.request(method, f"/api/local/ledger{path}", json=body, headers=self.hdrs)
        self.assertEqual(response.status_code, status, response.text[:600])
        return response.json()

    def asset(self, asset_id: str) -> dict:
        return self.call("GET", f"/assets/{asset_id}")["asset"]

    def host(self) -> FakeSessionHost:
        host = FakeSessionHost(self.runtime_dir)
        self.addCleanup(host.close)
        return host


class UpgradeTests(Rooted):
    def test_the_first_start_builds_the_ledger_and_leaves_the_rest_alone(self) -> None:
        before = (self.root / "config" / "targets.json").read_bytes()
        start(self.root)
        self.assertEqual((self.root / "config" / "targets.json").read_bytes(), before)
        self.assertEqual((CONFIG_VERSION, SCHEMA_VERSION), (3, 5))
        self.assertEqual(self.sql("PRAGMA application_id") + self.sql("PRAGMA user_version") + self.sql("PRAGMA journal_mode"),
                         [(APPLICATION_ID,), (1,), ("wal",)])
        self.assertEqual({row[0] for row in self.sql("SELECT name FROM sqlite_master WHERE type = 'table'")},
                         {"asset", "login_endpoint", "login_adapter", "round_group", "import_batch", "op_log", "migration_log"})
        self.assertEqual(self.sql("SELECT asset_id, name, mgmt_ip, asset_tag, owner, monitor_check_id FROM asset ORDER BY asset_id"), [
            (SW, "核心", "192.0.2.1", "SW-1", "甲", "1" * 32), (WEB, "门户", "2001:db8::9", "", "", "3" * 32),
            (WIN, "跳板", "192.0.2.3", "", "", "4" * 32)])
        self.assertEqual(self.sql("SELECT asset_id, kind, scheme, host, port, path, username_hint FROM login_endpoint ORDER BY asset_id, sort_order"), [
            (SW, "ssh", "ssh", "192.0.2.1", 22, "", ""), (SW, "web", "https", "192.0.2.1", 443, "/", ""),
            (WEB, "web", "https", "2001:db8::9", 8443, "/x", ""), (WIN, "rdp", "rdp", "192.0.2.3", 3389, "", "")])

    def test_no_secret_gets_into_the_ledger(self) -> None:
        start(self.root)
        raw = b"".join(path.read_bytes() for path in (self.root / "data").rglob("*") if path.is_file() and "ledger" in str(path))
        for secret in (b"pw-secret", b"c0mmunity-secret"):
            self.assertNotIn(secret, raw)

    def test_starting_again_changes_nothing(self) -> None:
        start(self.root)
        dump = self.sql("SELECT * FROM asset ORDER BY asset_id") + self.sql("SELECT * FROM login_endpoint ORDER BY endpoint_id")
        start(self.root)
        self.assertEqual(self.sql("SELECT * FROM asset ORDER BY asset_id") + self.sql("SELECT * FROM login_endpoint ORDER BY endpoint_id"), dump)

    def test_a_ledger_that_cannot_be_used_does_not_stop_the_monitoring(self) -> None:
        path = self.root / "data" / "ledger.db"
        start(self.root)
        for spoil in (lambda: self.sql("PRAGMA user_version = 9"), lambda: self.sql("PRAGMA application_id = 5"),
                      lambda: path.write_bytes(b"not a database" * 500)):
            spoil()
            for suffix in ("-wal", "-shm"):
                Path(f"{path}{suffix}").unlink(missing_ok=True)
            before = path.read_bytes()
            core = start(self.root)
            self.assertEqual(len(core.targets), 4)
            self.assertTrue(core.runtime.ledger.problem)
            self.assertEqual(path.read_bytes(), before)  # is left for the user to look at


class AutoSubmitColumnTests(Rooted):
    """The one column that came after phase 1. The number of the file stays, so that a program of phase 1 still opens it."""

    def columns(self) -> list[str]:
        return [row[1] for row in self.sql("PRAGMA table_info(login_endpoint)")]

    def endpoints(self) -> list[tuple]:
        return self.sql("SELECT endpoint_id, asset_id, kind, host, port, adapter_id, allow_http_autofill, created_at FROM login_endpoint ORDER BY endpoint_id")

    def phase_1(self) -> None:
        start(self.root)
        self.sql("ALTER TABLE login_endpoint DROP COLUMN auto_submit")
        self.sql("UPDATE login_endpoint SET adapter_id = 'huawei_usg', allow_http_autofill = 1 WHERE kind = 'web'")
        self.assertNotIn("auto_submit", self.columns())

    def test_a_new_file_and_one_of_phase_1_become_the_same(self) -> None:
        start(self.root)
        new = self.sql("PRAGMA table_info(login_endpoint)")
        self.assertIn(("auto_submit", "INTEGER", 1, "0"), [row[1:5] for row in new])
        self.phase_1()
        before = self.endpoints()
        core = start(self.root)
        self.assertEqual(core.runtime.ledger.problem, "")
        self.assertEqual(self.sql("PRAGMA table_info(login_endpoint)"), new)
        self.assertEqual(self.endpoints(), before)
        self.assertEqual(self.sql("SELECT DISTINCT auto_submit FROM login_endpoint"), [(0,)])
        self.assertEqual(self.sql("PRAGMA user_version") + self.sql("SELECT version FROM migration_log"), [(1,), (1,)])

    def test_it_is_backed_up_before_and_only_once(self) -> None:
        self.phase_1()
        for _ in range(3):
            start(self.root)
            self.assertEqual(self.columns().count("auto_submit"), 1)
        database = LedgerDatabase(self.root / "data" / "ledger.db")
        made = [path for path in ledger_backup.list_backups(database) if path.name.endswith(ledger_backup.UPGRADE)]
        self.assertEqual(len(made), 1)
        copy = sqlite3.connect(made[0] / "ledger.db")
        self.addCleanup(copy.close)
        self.assertNotIn("auto_submit", [row[1] for row in copy.execute("PRAGMA table_info(login_endpoint)")])

    def test_without_a_backup_the_file_is_left_as_it_is(self) -> None:
        self.phase_1()
        with mock.patch("app.utils.ledger_backup._copy", side_effect=OSError("full")):
            core = start(self.root)
        self.assertTrue(core.runtime.ledger.problem)
        self.assertEqual(len(core.targets), 4)
        self.assertNotIn("auto_submit", self.columns())
        self.assertEqual(start(self.root).runtime.ledger.problem, "")

    def test_a_program_of_phase_1_can_go_on_writing(self) -> None:
        start(self.root)
        self.sql("INSERT INTO login_endpoint (endpoint_id, asset_id, kind, host, created_at, updated_at) VALUES ('old', ?, 'web', '192.0.2.1', '', '')", SW)
        self.assertEqual(self.sql("SELECT auto_submit FROM login_endpoint WHERE endpoint_id = 'old'"), [(0,)])


class UnavailableApiTests(LedgerApi):
    def boot(self) -> None:
        (self.root / "data" / "ledger.db").write_bytes(b"x" * 9000)
        super().boot()

    def test_the_answer_says_so(self) -> None:
        self.assertEqual(self.call("GET", "/assets", status=503)["code"], "LEDGER_UNAVAILABLE")
        self.assertEqual(self.client.get("/api/local/targets").status_code, 200)


class RollbackTests(Rooted):
    def test_the_upgrade_backup_knows_nothing_of_the_ledger(self) -> None:
        for name in ("upgrade_guard", "upgrade_identity", "upgrade_record", "rollback_export"):
            text = (REPO / "app" / "utils" / f"{name}.py").read_text(encoding="utf-8")
            for word in ("ledger.db", "ledger_db", "ledger-backups", "ledger_backup"):
                self.assertNotIn(word, text)

    def test_v430_itself_runs_on_what_v44_leaves_and_v44_again_after_it(self) -> None:
        if not (REPO / ".git").exists() or subprocess.run(["git", "rev-parse", "v4.3.0^{commit}"], cwd=REPO, capture_output=True).returncode:
            self.skipTest("the tag v4.3.0 is not here")
        old = Path(self.root).parent / "v430"
        old.mkdir()
        archive = subprocess.run(["git", "archive", "v4.3.0", "app"], cwd=REPO, capture_output=True, check=True).stdout
        subprocess.run(["tar", "-x", "-C", str(old)], input=archive, check=True)
        core = start(self.root)
        core.runtime.ledger.update_asset(SW, {"revision": 1, "owner": "乙", "notes": "只在台账"})
        door = {"kind": "web", "scheme": "https", "host": "192.0.2.1", "adapter_id": "huawei_usg", "auto_submit": True}
        core.runtime.ledger.update_asset(WEB, {"revision": 1, "endpoints": [door]})
        script = (
            "import sys, json\nfrom app.core.assembly import build_monitor_core\nfrom app.utils.config import ConfigManager\nfrom app.version import APP_VERSION\n"
            f"core = build_monitor_core(ConfigManager(__import__('pathlib').Path({str(self.root)!r})))\n"
            "targets = core.runtime.get_state_snapshot()['targets']\n"
            "core.runtime.update_targets([{**t, 'location': 'B 柜'} if t['asset_id'] == 'a' * 32 else t for t in targets])\n"
            "print(json.dumps([APP_VERSION, len(targets), targets[0]['owner'], core.database.get_schema_version()]))\n")
        done = subprocess.run([sys.executable, "-B", "-c", script], cwd=old, capture_output=True, text=True, timeout=60, env={**os.environ, "PYTHONPATH": str(old)})
        self.assertEqual(done.returncode, 0, done.stderr[-2000:])
        self.assertEqual(json.loads(done.stdout.splitlines()[-1]), ["4.3.0", 4, "乙", 5])
        ledger = start(self.root).runtime.ledger
        again = ledger.get_asset(SW)
        self.assertEqual([endpoint["auto_submit"] for endpoint in ledger.get_asset(WEB)["endpoints"]], [True])
        self.assertEqual(self.sql("PRAGMA user_version"), [(1,)])
        self.assertEqual((again["notes"], again["owner"], again["location"]), ("只在台账", "乙", "A 柜"))
        self.assertEqual([(field["field"], field["ledger"], field["monitor"]) for field in again["conflict"]["fields"]], [("location", "A 柜", "B 柜")])


class WriteBackTests(LedgerApi):
    def test_four_fields_go_to_all_checks_in_one_save(self) -> None:
        with mock.patch.object(self.rt, "update_targets", wraps=self.rt.update_targets) as save:
            body = self.call("PATCH", f"/assets/{SW}", {"revision": 1, "owner": "乙", "asset_tag": "SW-9", "name": "核心新名"})
        self.assertEqual(save.call_count, 1)
        self.assertEqual((body["asset"]["owner"], body["asset"]["revision"], body["asset"]["conflict"]), ("乙", 2, None))
        saved = self.config_targets()
        self.assertEqual([(t.get("owner", ""), t.get("asset_tag", "")) for t in saved], [("乙", "SW-9"), ("乙", "SW-9"), ("", ""), ("", "")])
        self.assertEqual([t["name"] for t in saved], [t["name"] for t in TARGETS])  # only the four fields go back
        self.assertEqual([t["address"] for t in saved], [t["address"] for t in TARGETS])

    def test_other_fields_do_not_touch_the_monitoring(self) -> None:
        with mock.patch.object(self.rt, "update_targets") as save:
            self.call("PATCH", f"/assets/{SW}", {"revision": 1, "notes": "备注", "frequent": True, "mgmt_ip": "192.0.2.200"})
        save.assert_not_called()

    def test_an_old_revision_is_refused(self) -> None:
        self.call("PATCH", f"/assets/{SW}", {"revision": 1, "notes": "一"})
        body = self.call("PATCH", f"/assets/{SW}", {"revision": 1, "notes": "二"}, status=409)
        self.assertEqual((body["code"], body["detail"]["revision"]), ("REVISION_CONFLICT", 2))
        self.assertTrue(body["detail"]["message"])
        self.assertEqual(self.asset(SW)["notes"], "一")
        self.call("PATCH", f"/assets/{SW}", {"notes": "二"}, status=400)

    def test_a_failed_save_changes_neither_side(self) -> None:
        with mock.patch.object(self.rt.config, "save_targets", side_effect=PermissionError(13, "x")), self.assertRaises(PermissionError):
            self.client.patch(f"/api/local/ledger/assets/{SW}", json={"revision": 1, "owner": "乙"}, headers=self.hdrs)
        self.assertEqual((self.asset(SW)["owner"], self.config_targets()[0]["owner"]), ("甲", "甲"))
        with mock.patch.object(LedgerService, "_apply", side_effect=sqlite3.OperationalError("locked")), self.assertRaises(sqlite3.OperationalError):
            self.client.patch(f"/api/local/ledger/assets/{SW}", json={"revision": 1, "owner": "乙"}, headers=self.hdrs)
        self.assertEqual((self.asset(SW)["owner"], self.config_targets()[0]["owner"]), ("甲", "甲"))
        self.assertIsNone(self.asset(SW)["conflict"])

    def test_edits_on_the_old_pages_reach_the_ledger(self) -> None:
        targets = self.rt.get_state_snapshot()["targets"]
        self.rt.update_targets([{**t, "owner": "丙", "group": "新组"} if t["asset_id"] == SW else t for t in targets]
                               + [{"name": "新", "address": "192.0.2.50", "check_type": "ping"}])
        asset = self.asset(SW)
        self.assertEqual((asset["owner"], asset["group_name"], asset["conflict"]), ("丙", "新组", None))
        self.assertEqual([item["name"] for item in self.call("GET", "/assets?q=192.0.2.50")["items"]], ["新"])
        self.rt.update_targets(self.rt.get_state_snapshot()["targets"][:-1])
        gone = self.call("GET", "/assets?q=192.0.2.50")["items"][0]
        self.assertEqual((gone["monitor"], gone["archived"]), (None, False))


class DriftTests(LedgerApi):
    def boot(self) -> None:
        start(self.root)
        config = ConfigManager(self.root)  # an older version, or an editor, while V4.4 did not run
        config.save_targets([{**t, "owner": "外部", "location": "外部位置"} if t["asset_id"] == SW else t for t in config.load_targets()])
        super().boot()

    def test_nothing_is_overwritten_until_the_user_decides(self) -> None:
        self.assertEqual((self.asset(SW)["owner"], self.config_targets()[0]["owner"]), ("甲", "外部"))
        self.assertEqual([field["field"] for field in self.asset(SW)["conflict"]["fields"]], ["location", "owner"])
        self.assertEqual([bool(item["conflict"]) for item in self.call("GET", "/assets")["items"]].count(True), 1)
        body = self.call("PATCH", f"/assets/{SW}", {"revision": 1, "asset_tag": "X"}, status=409)
        self.assertEqual(body["code"], "SYNC_CONFLICT")
        self.call("PATCH", f"/assets/{SW}", {"revision": 1, "notes": "仍可改备注"})
        self.assertEqual(self.config_targets()[0]["asset_tag"], "SW-1")

    def test_the_user_takes_the_ledger(self) -> None:
        self.call("PATCH", f"/assets/{SW}", {"revision": 1, "conflict_action": "use_ledger"})
        self.assertEqual(([t["owner"] for t in self.config_targets()[:2]], self.asset(SW)["conflict"]), (["甲", "甲"], None))

    def test_the_user_takes_the_monitoring(self) -> None:
        self.call("PATCH", f"/assets/{SW}", {"revision": 1, "conflict_action": "use_monitor", "asset_tag": "SW-2"})
        asset = self.asset(SW)
        self.assertEqual((asset["owner"], asset["location"], asset["asset_tag"], asset["conflict"]), ("外部", "外部位置", "SW-2", None))
        self.assertEqual(self.config_targets()[1]["asset_tag"], "SW-2")

    def test_the_same_change_on_both_sides_is_no_conflict(self) -> None:
        self.sql("UPDATE asset SET owner = '外部', location = '外部位置' WHERE asset_id = ?", SW)
        self.boot_again()
        self.assertIsNone(self.asset(SW)["conflict"])

    def boot_again(self) -> None:
        LedgerApi.boot(self)


class AssetApiTests(LedgerApi):
    def test_list_filter_and_pages(self) -> None:
        first = self.call("GET", "/assets?limit=2")
        self.assertEqual((first["total"], len(first["items"])), (3, 2))
        second = self.call("GET", f"/assets?limit=2&cursor={first['next_cursor']}")
        self.assertEqual((len(second["items"]), second["next_cursor"]), (1, None))
        self.assertEqual({item["asset_id"] for item in first["items"] + second["items"]}, {SW, WEB, WIN})
        self.assertEqual([item["asset_id"] for item in self.call("GET", "/assets?group=机房")["items"]], [SW])
        self.assertEqual(self.call("GET", "/assets?frequent=true")["total"], 0)
        self.assertEqual(self.call("GET", "/assets?q=%25")["total"], 0)
        self.call("GET", "/assets?limit=1001", status=422)
        self.call("GET", "/assets?cursor=%2A", status=400)

    def test_an_address_with_a_login_is_never_shown(self) -> None:
        text = json.dumps([self.call("GET", "/assets"), self.call("GET", f"/assets/{WEB}")], ensure_ascii=False)
        self.assertNotIn("pw-secret", text)
        self.assertNotIn("admin", text)
        web = self.asset(WEB)
        self.assertEqual((web["address"], web["monitor"]["credential_url"]), ("https://[2001:db8::9]:8443/x", True))

    def test_create_with_and_without_a_monitoring_target(self) -> None:
        alone = self.call("POST", "/assets", {"name": "打印机", "mgmt_ip": "192.0.2.60", "endpoints": [{"url": "http://192.0.2.60:631/admin"}]})["asset"]
        self.assertEqual((alone["monitor"], alone["endpoints"][0]["port"], alone["endpoints"][0]["is_primary"]), (None, 631, True))
        both = self.call("POST", "/assets", {"name": "新交换机", "mgmt_ip": "192.0.2.61", "owner": "丁", "device_type": "switch",
                                             "monitor": {"check_type": "ping", "interval": 30}})["asset"]
        saved = self.config_targets()[-1]
        self.assertEqual((saved["asset_id"], saved["check_id"], saved["owner"], saved["interval"]), (both["asset_id"], both["monitor"]["check_id"], "丁", 30))
        self.assertIsNone(both["conflict"])
        self.assertEqual({row[0] for row in self.sql("SELECT state FROM op_log")}, {"done"})
        self.call("POST", "/assets", {"name": "又", "mgmt_ip": "192.0.2.62", "monitor": {"name": "核心"}}, status=400)
        self.assertEqual(self.call("GET", "/assets?q=192.0.2.62")["total"], 0)

    def test_bad_input_is_refused_without_repeating_it(self) -> None:
        for body in ({"name": ""}, {"name": "x", "mgmt_ip": "http://a:pw-secret@h/"}, {"name": "x", "mgmt_ip": "-oProxy"},
                     {"name": "x", "endpoints": [{"url": "http://a:pw-secret@192.0.2.1/"}]}, {"name": "x", "endpoints": [{"kind": "ssh", "host": "h", "port": 70000}]},
                     {"name": "x", "endpoints": [{"kind": "telnet", "host": "h"}]}, {"name": "x", "warranty_until": "明年"},
                     {"name": "x", "endpoints": [{"kind": "ssh", "host": "192.0.2.1", "username_hint": "-oProxyCommand=x"}]},
                     {"name": "x", "endpoints": [{"kind": "web", "host": "192.0.2.1", "path": "x\r\ny"}]},
                     {"name": "x", "password": "pw-secret"}, {"name": "x", "endpoints": [{"kind": "ssh", "host": "h", "password": "pw-secret"}]}):
            text = json.dumps(self.call("POST", "/assets", body, status=400), ensure_ascii=False)
            self.assertNotIn("pw-secret", text)

    def test_endpoints_are_replaced_as_a_list_and_keep_their_ids(self) -> None:
        old = self.asset(SW)["endpoints"]
        new = self.call("PATCH", f"/assets/{SW}", {"revision": 1, "endpoints": [{**old[0], "port": 2222, "username_hint": "ops"}]})["asset"]["endpoints"]
        self.assertEqual([(e["endpoint_id"], e["port"], e["username_hint"], e["is_primary"]) for e in new], [(old[0]["endpoint_id"], 2222, "ops", True)])
        other = self.asset(WEB)["endpoints"][0]["endpoint_id"]
        self.call("PATCH", f"/assets/{SW}", {"revision": 2, "endpoints": [{"endpoint_id": other, "kind": "ssh", "host": "192.0.2.1"}]}, status=400)

    def test_delete_keeps_the_monitoring_unless_told(self) -> None:
        body = self.call("DELETE", f"/assets/{SW}")
        self.assertEqual((body["archived"], body["monitors_deleted"], len(self.config_targets())), (True, 0, 4))
        self.assertEqual(self.call("GET", "/assets")["total"], 2)
        self.assertEqual(self.call("GET", "/assets?archived=true")["total"], 1)
        body = self.call("DELETE", f"/assets/{WIN}?delete_monitor=true&delete_credentials=true")
        self.assertEqual((body["monitors_deleted"], body["credentials"]), (1, "HOST_ACTION_REQUIRED"))
        self.assertEqual([t["asset_id"] for t in self.config_targets()], [SW, SW, WEB])
        self.boot()
        self.assertEqual(self.call("GET", "/assets")["total"], 1)  # does not come back
        self.call("PATCH", f"/assets/{SW}", {"revision": self.asset(SW)["revision"], "archived": False})
        self.assertEqual(self.call("GET", "/assets")["total"], 2)
        self.call("DELETE", "/assets/none", status=404)

    def test_export_has_fixed_columns_and_no_formulas(self) -> None:
        self.call("POST", "/assets", {"name": "=cmd|' /C calc'!A0", "mgmt_ip": "192.0.2.70", "owner": "@SUM(1)", "notes": "note-secret",
                                      "endpoints": [{"kind": "ssh", "host": "192.0.2.70", "username_hint": "hint-secret"}]})
        response = self.client.get("/api/local/ledger/export?format=csv")
        rows = list(csv.reader(io.StringIO(response.content.decode("utf-8-sig"))))
        self.assertEqual(rows[0], ["名称", "分组", "设备类型", "管理 IP", "资产编号", "位置", "负责人", "维保到期日", "常用", "登录入口"])
        self.assertIn("'=cmd|' /C calc'!A0", [row[0] for row in rows])
        for data in (response.content, *self.xlsx_parts()):
            for secret in (b"note-secret", b"hint-secret", b"pw-secret", b"admin", b"c0mmunity"):
                self.assertNotIn(secret, data)
        self.assertEqual(self.client.get("/api/local/ledger/export?format=pdf").status_code, 422)

    def xlsx_parts(self) -> list[bytes]:
        import zipfile

        from openpyxl import load_workbook
        data = self.client.get("/api/local/ledger/export?format=xlsx").content
        sheet = load_workbook(io.BytesIO(data)).active
        self.assertEqual({cell.data_type for row in sheet.iter_rows() for cell in row if cell.value is not None}, {"s"})
        with zipfile.ZipFile(io.BytesIO(data)) as book:
            return [book.read(name) for name in book.namelist()]

    def test_the_lan_has_no_ledger(self) -> None:
        from app.web.readonly_app import create_readonly_app

        app = create_readonly_app(self.rt.build_legacy_web_state, password="")
        self.assertEqual([route.path for route in app.routes if any(word in route.path for word in ("ledger", "session-host", "launcher", "capabilities"))], [])
        self.assertEqual(self.client.post("/api/local/ledger/assets", json={"name": "x"}).status_code, 403)  # no header: no change
        self.assertEqual(TestClient(self.app, base_url=f"http://127.0.0.1:{self.PORT}", client=("127.0.0.1", 1)).get("/api/local/ledger/assets").status_code, 401)


class LatencyTests(LedgerApi):
    TARGETS = [{"name": f"设备{i:04d}", "address": f"198.51.100.{i % 250}:{1000 + i}", "check_type": "tcp", "group": f"组{i % 9}"} for i in range(1000)]

    def test_a_thousand_assets_in_300_ms(self) -> None:
        for path in ("/assets?limit=1000", "/assets?q=设备09&limit=1000", "/assets?group=组3&limit=1000"):
            self.call("GET", path)
            took = []
            for _ in range(5):
                began = time.perf_counter()
                self.call("GET", path)
                took.append(time.perf_counter() - began)
            self.assertLessEqual(sorted(took)[2], 0.3, path)
        self.assertEqual(len(self.call("GET", "/assets?limit=1000")["items"]), 1000)


class BackupTests(Rooted):
    def setUp(self) -> None:
        super().setUp()
        self.logger = logging.getLogger("test-v44")
        start(self.root)
        self.db = LedgerDatabase(self.root / "data" / "ledger.db")
        self.folder = self.root / "data" / "ledger-backups"

    def test_a_backup_is_made_at_the_first_start_of_a_day(self) -> None:
        first = ledger_backup.list_backups(self.db)
        self.assertEqual([path.name.split("-", 2)[2] for path in first], ["daily"])
        start(self.root)
        self.assertEqual(ledger_backup.list_backups(self.db), first)
        self.assertIsNotNone(ledger_backup.daily_backup(self.db, self.logger, datetime.now() + timedelta(days=1)))

    def test_manifest_permissions_and_the_last_seven(self) -> None:
        for minute in range(9):
            path = ledger_backup.create_backup(self.db, ledger_backup.IMPORT, self.logger, datetime(2031, 1, 1, 1, minute))
        (self.folder / "我的文件").mkdir()
        self.assertEqual([item.name.split("-", 2)[2] for item in ledger_backup.list_backups(self.db)], ["daily", *["before-import"] * 7])
        self.assertTrue((self.folder / "我的文件").is_dir())
        manifest = json.loads((path / "manifest.json").read_text(encoding="utf-8"))
        self.assertEqual(manifest["files"][0]["sha256"], hashlib.sha256((path / "ledger.db").read_bytes()).hexdigest())
        self.assertEqual((manifest["user_version"], manifest["assets"]), (1, 3))
        self.assertEqual(sorted(item.name for item in path.iterdir()), ["ledger.db", "manifest.json"])
        if os.name == "posix":
            self.assertEqual({stat.S_IMODE(item.stat().st_mode) for item in path.iterdir()}, {0o600})

    def test_many_imports_do_not_push_out_the_backup_before_an_upgrade(self) -> None:
        upgrade = ledger_backup.create_backup(self.db, ledger_backup.UPGRADE, self.logger, datetime(2030, 1, 1))
        restore = ledger_backup.create_backup(self.db, ledger_backup.RESTORE, self.logger, datetime(2030, 1, 2))
        for minute in range(9):
            ledger_backup.create_backup(self.db, ledger_backup.IMPORT, self.logger, datetime(2031, 1, 1, 1, minute))
        self.assertTrue(upgrade.is_dir() and restore.is_dir())
        for day in range(1, 10):
            ledger_backup.create_backup(self.db, ledger_backup.UPGRADE, self.logger, datetime(2032, 1, day))
        self.assertFalse(upgrade.exists())  # each kind has its own seven
        kinds = [path.name.split("-", 2)[2] for path in ledger_backup.list_backups(self.db)]
        self.assertEqual({kind: kinds.count(kind) for kind in kinds}, {"daily": 1, "before-restore": 1, "before-import": 7, "schema-upgrade": 7})

    def test_two_backups_at_once_do_not_take_each_others_files(self) -> None:
        (self.folder / ".tmp-left-behind").mkdir()
        real, inside, second_done, failed = ledger_backup._copy, threading.Event(), threading.Event(), []

        def slow(source: Path, target: Path) -> tuple[int, int]:
            if not inside.is_set():
                inside.set()
                second_done.wait(1)  # without a lock the second one is through by then, and has cleaned up
            return real(source, target)

        def backup() -> None:
            try:
                ledger_backup.create_backup(self.db, ledger_backup.IMPORT, self.logger, datetime(2031, 1, 1))
            except ledger_backup.BackupError as error:
                failed.append(error)

        with mock.patch.object(ledger_backup, "_copy", slow):
            first = threading.Thread(target=backup)
            first.start()
            self.assertTrue(inside.wait(5))
            backup()
            second_done.set()
            first.join(10)
        self.assertEqual(failed, [])
        self.assertEqual(sum(path.name.endswith("before-import") for path in ledger_backup.list_backups(self.db)), 2)
        self.assertEqual(list(self.folder.glob(".tmp-*")), [])

    def test_restore_brings_the_ledger_back_and_backs_up_first(self) -> None:
        path = ledger_backup.create_backup(self.db, ledger_backup.IMPORT, self.logger)
        self.sql("DELETE FROM login_endpoint")
        self.sql("DELETE FROM asset")
        ledger_backup.restore_backup(self.db, path, self.logger)
        self.assertEqual(self.sql("SELECT COUNT(*) FROM asset"), [(3,)])
        newest = ledger_backup.list_backups(self.db)[-1]
        self.assertEqual(json.loads((newest / "manifest.json").read_text())["reason"], "before-restore")

    def test_restore_over_a_damaged_ledger(self) -> None:
        path = ledger_backup.list_backups(self.db)[0]
        for suffix in ("-wal", "-shm"):
            Path(f"{self.db.path}{suffix}").unlink(missing_ok=True)
        self.db.path.write_bytes(b"x" * 5000)
        ledger_backup.restore_backup(self.db, path, self.logger)
        self.assertEqual(self.sql("SELECT COUNT(*) FROM asset"), [(3,)])
        self.assertTrue(list(self.db.path.parent.glob("ledger.db.damaged-*")))

    def test_a_changed_backup_is_refused(self) -> None:
        path = ledger_backup.list_backups(self.db)[0]
        with (path / "ledger.db").open("ab") as handle:
            handle.write(b"x")
        with self.assertRaises(ledger_backup.BackupError):
            ledger_backup.restore_backup(self.db, path, self.logger)
        self.assertEqual(self.sql("SELECT COUNT(*) FROM asset"), [(3,)])

    def test_before_a_new_structure(self) -> None:
        from app.utils import ledger_db

        with mock.patch.object(ledger_db, "USER_VERSION", 2), mock.patch.dict(ledger_db.MIGRATIONS, {2: lambda c: c.execute("CREATE TABLE later (x)")}):
            start(self.root)
        self.assertEqual(self.sql("PRAGMA user_version"), [(2,)])
        saved = [path for path in ledger_backup.list_backups(self.db) if path.name.endswith("schema-upgrade")]
        self.assertEqual(json.loads((saved[0] / "manifest.json").read_text())["user_version"], 1)


def row(number: int, name: str, ip: str = "", **more) -> dict:
    return {"row_no": number, "name": name, "group_name": "", "device_type": "", "mgmt_ip": ip, "asset_tag": "", "location": "", "owner": "",
            "warranty_until": "", "endpoints": [], "credential": {"slots": ["A", "B"]}, "errors": [], **more}


class ImportTests(LedgerApi):
    def rows(self) -> list[dict]:
        ssh = [{"kind": "ssh", "host": "192.0.2.1", "port": 22}]
        return [row(2, "全新", "192.0.2.80", owner="戊"), row(3, "核心", "192.0.2.1", endpoints=ssh, owner="新主"),
                row(4, "别名", "", asset_tag="SW-1"), row(5, "别的", "192.0.2.3"), row(6, "门户", "192.0.2.90"),
                row(7, "全新", "192.0.2.80"), row(8, "", "192.0.2.81"), row(9, "坏", "http://a:row-secret@h/")]

    def precheck(self, import_id: str = "imp1", status: int = 200) -> dict:
        return self.call("POST", f"/imports/{import_id}/precheck", {}, status=status)

    def commit(self, digest: str, decisions: list[dict], key: str = "key-1", status: int = 200, **more) -> dict:
        return self.call("POST", "/imports/imp1/commit", {"idempotency_key": key, "precheck_digest": digest, "decisions": decisions, **more}, status=status)

    DECISIONS = [{"row_no": 4, "action": "skip"}, {"row_no": 5, "action": "create"}, {"row_no": 6, "action": "skip"}, {"row_no": 7, "action": "skip"}]

    def test_the_five_levels(self) -> None:
        self.host().rows["imp1"] = self.rows()
        body = self.precheck()
        self.assertEqual([(item["row_no"], item["status"], item["level"], item["suggested_action"], item["decision_required"]) for item in body["rows"]], [
            (2, "new", "none", "create", False), (3, "conflict", "same_endpoint", "update", False), (4, "conflict", "same_asset_tag", "update", True),
            (5, "conflict", "same_mgmt_ip", "update", True), (6, "conflict", "same_name", "skip", True), (7, "conflict", "same_mgmt_ip", "skip", True),
            (8, "error", "none", "skip", False), (9, "error", "none", "skip", False)])
        self.assertEqual(body["rows"][5]["duplicate_of_row"], 2)
        self.assertNotIn("row-secret", json.dumps(body))
        self.assertEqual(body["precheck_digest"], self.precheck()["precheck_digest"])

    def test_commit_writes_all_sides_once(self) -> None:
        host = self.host()
        host.rows["imp1"] = self.rows()
        digest = self.precheck()["precheck_digest"]
        self.assertEqual(self.commit(digest, [], status=409)["detail"]["rows"], [4, 5, 6, 7])
        done = self.commit(digest, self.DECISIONS, create_monitors=True)
        self.assertEqual((done["created"], done["updated"], done["skipped"], done["errors"], done["credentials"]), (2, 1, 3, 2, "active"))
        self.assertEqual(self.asset(SW)["owner"], "新主")
        self.assertEqual([t.get("owner", "") for t in self.config_targets()], ["新主", "新主", "", "", "戊", ""])
        ids = {item["row_no"]: item["asset_id"] for item in done["items"] if item["asset_id"]}
        self.assertEqual(list(host.staged.values()), [[{"row_no": number, "asset_id": ids[number]} for number in (2, 3, 5)]])
        self.assertEqual(list(host.ops.values()), ["active"])
        self.assertEqual(self.commit(digest, self.DECISIONS, create_monitors=True), done)  # sent again: the same answer, nothing done
        self.assertEqual(self.call("GET", "/assets")["total"], 5)
        self.assertEqual(self.commit(digest, [], status=409)["code"], "IDEMPOTENCY_KEY_REUSED")
        self.assertEqual(self.sql("SELECT total_rows, created_count, updated_count, skipped_count, error_count FROM import_batch"), [(8, 2, 1, 3, 2)])
        self.assertTrue(any(path.name.endswith("before-import") for path in ledger_backup.list_backups(self.ledger.db)))
        self.assertNotIn("row-secret", str(self.sql("SELECT plan_json FROM op_log")))

    def test_an_import_neither_turns_auto_submit_on_nor_off(self) -> None:
        own = self.asset(SW)["endpoints"]
        self.call("PATCH", f"/assets/{SW}", {"revision": 1, "endpoints": [{**endpoint, "auto_submit": True} for endpoint in own]})
        added = [{"kind": "ssh", "host": "192.0.2.1", "port": 22}, {"kind": "web", "scheme": "https", "host": "192.0.2.1", "port": 9443}]
        self.host().rows["imp1"] = [row(2, "全新", "192.0.2.80", endpoints=[{"kind": "web", "host": "192.0.2.80"}]), row(3, "核心", "192.0.2.1", endpoints=added)]
        done = self.commit(self.precheck()["precheck_digest"], [])
        self.assertEqual((done["created"], done["updated"]), (1, 1))
        self.assertEqual([(endpoint["port"], endpoint["auto_submit"]) for endpoint in self.asset(SW)["endpoints"]], [(22, True), (443, True), (9443, False)])
        created = next(item["asset_id"] for item in done["items"] if item["row_no"] == 2)
        self.assertEqual([endpoint["auto_submit"] for endpoint in self.asset(created)["endpoints"]], [False])

    def test_a_change_after_the_precheck_makes_it_stale(self) -> None:
        host = self.host()
        host.rows["imp1"] = self.rows()
        digest = self.precheck()["precheck_digest"]
        self.call("PATCH", f"/assets/{SW}", {"revision": 1, "notes": "x"})
        self.assertEqual(self.commit(digest, self.DECISIONS, status=409)["code"], "PRECHECK_STALE")
        self.assertNotIn("stage", [action for action, _body in host.calls])
        digest = self.precheck()["precheck_digest"]
        host.on_call = lambda action, _body: action == "stage" and self.ledger.update_asset(WIN, {"revision": 1, "notes": "gleichzeitig"})
        self.assertEqual(self.commit(digest, self.DECISIONS, status=409)["code"], "PRECHECK_STALE")
        self.assertEqual(list(host.ops.values()), ["discarded"])
        self.assertEqual((self.call("GET", "/assets")["total"], self.config_targets()[0]["owner"]), (3, "甲"))
        host.on_call = lambda action, body: None
        self.commit(self.precheck()["precheck_digest"], self.DECISIONS)  # the same key: the first try left nothing

    def test_a_host_that_fails(self) -> None:
        self.assertEqual(self.precheck(status=503)["code"], "HOST_NOT_RUNNING")
        host = self.host()
        self.assertEqual(self.precheck(status=404)["code"], "IMPORT_NOT_FOUND")
        host.rows["imp1"] = self.rows()
        digest = self.precheck()["precheck_digest"]
        host.refuse = {"stage"}
        locked = self.commit(digest, self.DECISIONS, status=423)
        self.assertEqual((locked["code"], locked["detail"]["code"], locked["detail"]["message"]),
                         ("VAULT_LOCKED", "VAULT_LOCKED", "保险箱已锁定，请先解锁后再提交含密码的导入。"))
        self.assertEqual(self.call("GET", "/assets")["total"], 3)
        host.refuse = {"activate"}
        done = self.commit(digest, self.DECISIONS)
        self.assertEqual((done["credentials"], self.call("GET", "/assets")["total"]), ("pending", 5))
        host.refuse = set()
        self.assertEqual(self.precheck()["pending_operations"], 0)
        self.assertIn("active", host.ops.values())
        self.assertEqual(self.commit(digest, self.DECISIONS)["credentials"], "active")

    def two_waiting(self) -> tuple[FakeSessionHost, list[str]]:
        """Two imports that are done but for their credentials, the older one first."""
        host = self.host()
        host.refuse = {"activate"}
        for number in (1, 2):
            host.rows["imp1"] = [row(2, f"新机 {number}", f"192.0.2.20{number}")]
            self.assertEqual(self.commit(self.precheck()["precheck_digest"], [], f"key-{number}")["credentials"], "pending")
        host.refuse = set()
        return host, [op for (op,) in self.sql("SELECT op_id FROM op_log ORDER BY rowid")]

    def states(self) -> list[str]:
        return [state for (state,) in self.sql("SELECT state FROM op_log ORDER BY rowid")]

    def test_what_the_host_refuses_for_good_does_not_hold_up_the_rest(self) -> None:
        host, (first, second) = self.two_waiting()
        host.refuse_op[first] = (404, "OPERATION_NOT_FOUND")
        self.assertEqual(self.precheck()["pending_operations"], 0)
        self.assertEqual((self.states(), host.ops[second]), (["conflict", "done"], "active"))
        warning, = self.call("GET", "/assets")["warnings"]
        self.assertIn("凭据", warning)
        calls = len(host.calls)
        self.ledger.settle_host()
        self.assertEqual(len(host.calls), calls)  # is left to the user, and not asked for again
        start(self.root)
        self.assertEqual(self.states(), ["conflict", "done"])

    def test_a_host_that_is_only_busy_is_asked_again(self) -> None:
        host, (first, second) = self.two_waiting()
        for refusal in ((503, "VAULT_UNAVAILABLE"), (403, "FORBIDDEN"), (423, "VAULT_LOCKED"), (429, "RETRY_LATER")):
            with self.subTest(refusal=refusal):
                host.refuse_op[first] = refusal
                self.assertEqual(self.precheck()["pending_operations"], 2)
                self.assertEqual(host.ops[second], "staged")
        host.refuse_op[first] = (500, "INTERNAL_ERROR")  # perhaps only this one: the other goes on, and this one stays
        self.assertEqual(self.precheck()["pending_operations"], 1)
        self.assertEqual(self.states(), ["ledger_written", "done"])
        # Another program at the port of a host that is gone: its "404" says nothing about the import.
        for stranger in ((404, {"detail": "Not Found"}), (404, ["nothing"])):
            with self.subTest(stranger=stranger), mock.patch.object(host, "answer", return_value=stranger):
                self.ledger.settle_host()
                self.assertEqual(self.states(), ["ledger_written", "done"])
        host.refuse_op.clear()
        self.assertEqual(self.precheck()["pending_operations"], 0)
        self.assertEqual(self.states(), ["done", "done"])

    def test_the_backup_before_an_import_knows_nothing_of_it(self) -> None:
        """Otherwise the next start after a restore would find it unfinished, and do it once more."""
        host = self.host()
        host.rows["imp1"] = self.rows()
        self.commit(self.precheck()["precheck_digest"], self.DECISIONS)
        self.assertEqual(self.config_targets()[0]["owner"], "新主")
        saved = next(path for path in ledger_backup.list_backups(self.ledger.db) if path.name.endswith("before-import"))
        ledger_backup.restore_backup(self.ledger.db, saved, logging.getLogger("test-v44"))
        self.assertEqual(self.sql("SELECT state FROM op_log"), [])
        ledger = start(self.root).runtime.ledger
        self.assertEqual(self.sql("SELECT state FROM op_log"), [])
        self.assertEqual(self.sql("SELECT COUNT(*) FROM asset WHERE name = '全新'"), [(0,)])
        self.assertEqual([(field["field"], field["ledger"], field["monitor"]) for field in ledger.get_asset(SW)["conflict"]["fields"]], [("owner", "甲", "新主")])

    def test_without_a_backup_nothing_is_begun(self) -> None:
        host = self.host()
        host.rows["imp1"] = self.rows()
        digest = self.precheck()["precheck_digest"]
        with mock.patch.object(ledger_backup, "create_backup", side_effect=ledger_backup.BackupError("磁盘已满。")):
            self.assertEqual(self.commit(digest, self.DECISIONS, status=507)["code"], "LEDGER_BACKUP_FAILED")
        self.assertEqual((self.sql("SELECT state FROM op_log"), host.staged, self.call("GET", "/assets")["total"]), ([], {}, 3))

    def test_a_refused_commit_makes_no_backup(self) -> None:
        self.host().rows["imp1"] = self.rows()
        self.commit(self.precheck()["precheck_digest"], [], status=409)
        self.assertFalse(any(path.name.endswith("before-import") for path in ledger_backup.list_backups(self.ledger.db)))

    def test_notes_come_along(self) -> None:
        host = self.host()
        ssh = [{"kind": "ssh", "host": "192.0.2.1", "port": 22}]
        host.rows["imp1"] = [row(2, "全新", "192.0.2.80", notes="三楼\n弱电间"), row(3, "核心", "192.0.2.1", endpoints=ssh, notes="双电源")]
        done = self.commit(self.precheck()["precheck_digest"], [])
        self.assertEqual([self.asset(item["asset_id"])["notes"] for item in done["items"]], ["三楼\n弱电间", "双电源"])
        host.rows["imp1"] = [row(3, "核心", "192.0.2.1", endpoints=ssh)]
        self.commit(self.precheck()["precheck_digest"], [], "key-2")
        self.assertEqual(self.asset(SW)["notes"], "双电源")  # an empty cell takes nothing away

    def test_a_file_that_comes_only_in_part_is_not_taken(self) -> None:
        host = self.host()
        host.rows["imp1"] = self.rows()
        whole = host.answer
        host.answer = lambda action, body: (200, {**whole(action, body)[1], "total": 99}) if action == "rows" else whole(action, body)
        self.assertEqual(self.precheck(status=502)["code"], "HOST_CONTRACT_VIOLATION")

    def test_a_ledger_fault_before_the_writing_leaves_nothing_open(self) -> None:
        host = self.host()
        host.rows["imp1"] = self.rows()
        digest = self.precheck()["precheck_digest"]
        real, calls = self.ledger.imports._judged, []

        def judged(rows):
            calls.append(1)
            if len(calls) == 2:
                raise sqlite3.OperationalError("disk I/O error")
            return real(rows)

        with mock.patch.object(self.ledger.imports, "_judged", side_effect=judged), self.assertRaises(sqlite3.OperationalError):
            self.commit(digest, self.DECISIONS)
        self.assertEqual((self.sql("SELECT state FROM op_log"), list(host.ops.values())), ([("rolled_back",)], ["discarded"]))

    def test_a_host_that_sends_a_password_is_not_listened_to(self) -> None:
        self.host().rows["imp1"] = [row(2, "x", password="row-secret")]
        body = self.precheck(status=502)
        self.assertEqual(body["code"], "HOST_CONTRACT_VIOLATION")
        self.assertNotIn("row-secret", json.dumps(body))


CHILD = """
import logging, os, sys
from pathlib import Path
from tests.test_v44_ledger_and_rollback import start
from app.core.ledger_service import LedgerService
from app.core.session_host_client import SessionHostClient
root, run, kind, stop = Path(sys.argv[1]), Path(sys.argv[2]), sys.argv[3], sys.argv[4]
core = start(root)
ledger = core.runtime.ledger
ledger.host = SessionHostClient(lambda: run)
def reached(self, state):
    if state == stop:
        os._exit(77)
LedgerService._reached = reached
if kind == "patch":
    ledger.update_asset("a" * 32, {"revision": 1, "owner": "NEU", "notes": "NEU"})
elif kind == "create":
    ledger.create_asset({"name": "NEU", "mgmt_ip": "192.0.2.99", "owner": "NEU", "monitor": {"check_type": "ping"}})
elif kind == "delete":
    ledger.delete_asset("c" * 32, delete_monitor=True)
else:
    ledger.imports.commit("imp1", {"idempotency_key": "k", "precheck_digest": ledger.imports.precheck("imp1")["precheck_digest"], "decisions": []})
"""


class KillTests(Rooted):
    """The program is killed right after each step; the next start must find all sides in agreement."""

    def kill_at(self, kind: str, state: str) -> None:
        done = subprocess.run([sys.executable, "-B", "-c", CHILD, str(self.root), str(self.runtime_dir), kind, state], cwd=REPO,
                              capture_output=True, text=True, timeout=60)
        self.assertEqual(done.returncode, 77, done.stderr[-1500:])

    def check(self, kind: str, state: str, written: bool) -> LedgerService:
        self.kill_at(kind, state)
        ledger = start(self.root).runtime.ledger
        targets = self.config_targets()
        assets = {asset["asset_id"]: asset for asset in ledger.list_assets(limit=100, archived=None)["items"]}
        self.assertFalse(any(asset["conflict"] for asset in assets.values()))
        if kind == "patch":
            self.assertEqual((targets[0]["owner"], targets[1]["owner"], assets[SW]["owner"]), ("NEU",) * 3 if written else ("甲",) * 3)
        elif kind == "create":
            self.assertEqual((len(targets), len(assets)), (5, 4) if written else (4, 3))
        elif kind == "delete":
            self.assertEqual((len(targets), assets[WIN]["archived"]), (3, True) if written else (4, False))
        else:
            self.assertEqual((len(assets), targets[0]["owner"]), (4, "NEU") if written else (3, "甲"))
        start(self.root)  # and once more
        self.assertEqual(self.config_targets(), targets)
        return ledger

    def each_step(self, kind: str) -> None:
        saved = self.root.with_name("saved")
        shutil.copytree(self.root, saved)
        for state, written in (("prepared", False), ("monitor_saved", True), ("monitor_written", True), ("ledger_written", True), ("done", True)):
            with self.subTest(kind=kind, state=state):
                shutil.rmtree(self.root)
                shutil.copytree(saved, self.root)
                self.check(kind, state, written)
                self.assertLessEqual({state for (state,) in self.sql("SELECT state FROM op_log")}, {"done", "rolled_back"})

    def test_a_change_of_the_four_fields(self) -> None:
        self.each_step("patch")

    def test_a_new_asset_with_its_target(self) -> None:
        self.each_step("create")

    def test_an_asset_deleted_with_its_target(self) -> None:
        self.each_step("delete")

    def test_an_import_with_credentials(self) -> None:
        saved = self.root.with_name("saved")
        shutil.copytree(self.root, saved)
        ssh = [{"kind": "ssh", "host": "192.0.2.1", "port": 22}]
        for state, written in (("prepared", False), ("stage_sent", False), ("staged", False), ("monitor_saved", True), ("monitor_written", True),
                               ("ledger_written", True), ("activate_sent", True), ("activated", True), ("done", True)):
            with self.subTest(state=state):
                shutil.rmtree(self.root)
                shutil.copytree(saved, self.root)
                host = FakeSessionHost(self.runtime_dir)
                try:
                    host.rows["imp1"] = [row(2, "NEU", "192.0.2.98"), row(3, "核心", "192.0.2.1", endpoints=ssh, owner="NEU")]
                    ledger = self.check("import", state, written)
                    ledger.host = SessionHostClient(lambda: self.runtime_dir)
                    ledger.settle_host()
                    self.assertEqual(ledger.pending_operations(), 0)
                    self.assertEqual(set(host.ops.values()), {"active" if written else "discarded"})
                    self.assertLessEqual({state for (state,) in self.sql("SELECT state FROM op_log")}, {"done", "rolled_back"})
                finally:
                    host.close()

    def test_half_of_it_changed_elsewhere_is_left_to_the_user(self) -> None:
        self.kill_at("patch", "monitor_written")
        self.sql("UPDATE op_log SET state = 'prepared', plan_json = json_set(plan_json, '$.monitor.present', json_array('nobody'))")
        ledger = start(self.root).runtime.ledger
        self.assertEqual(self.sql("SELECT state FROM op_log"), [("conflict",)])
        self.assertEqual(len(ledger.list_assets()["warnings"]), 1)
        self.assertEqual(ledger.get_asset(SW)["owner"], "甲")


class LockOrderTests(LedgerApi):
    def test_a_wrong_order_fails_at_once(self) -> None:
        edit, ledger = OrderedLock(TARGETS_EDIT), OrderedLock(LEDGER_DB)
        with edit, ledger:
            pass
        with ledger, self.assertRaises(LockOrderError):
            edit.acquire()
        with edit, self.assertRaises(LockOrderError):
            edit.acquire()
        self.assertTrue(edit.acquire(timeout=1))
        edit.release()

    def test_the_host_is_never_called_with_a_lock(self) -> None:
        client = SessionHostClient(lambda: self.runtime_dir)
        with self.ledger.targets_edit_lock, self.assertRaises(LockOrderError):
            client.call("status", {})
        with self.ledger.db.write(), self.assertRaises(LockOrderError):
            client.call("status", {})
        with self.assertRaises(HostError):
            client.call("status", {})

    def test_the_monitoring_is_never_saved_inside_a_ledger_transaction(self) -> None:
        def save(_targets) -> None:
            self.assertFalse(self.ledger.db._write_lock.locked())
            raise PermissionError(13, "enough")

        with mock.patch.object(self.rt, "update_targets", side_effect=save), self.assertRaises(PermissionError):
            self.ledger.update_asset(SW, {"revision": 1, "owner": "乙"})

    def test_both_pages_at_once_do_not_hang(self) -> None:
        errors: list[str] = []

        def ledger_side() -> None:
            for number in range(12):
                revision = self.ledger.get_asset(SW)["revision"]
                try:
                    self.ledger.update_asset(SW, {"revision": revision, "owner": f"L{number}"})
                except Exception as error:
                    if getattr(error, "code", "") != "REVISION_CONFLICT":
                        errors.append(repr(error))

        def target_side() -> None:
            from urllib.parse import quote
            for number in range(12):
                response = self.client.patch(f"/api/local/targets/{quote('核心|192.0.2.1|snmp', safe='')}/quick-meta", json={"owner": f"T{number}"}, headers=self.hdrs)
                if response.status_code != 200:
                    errors.append(response.text)

        threads = [threading.Thread(target=side) for side in (ledger_side, target_side, ledger_side)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(30)
        self.assertEqual((errors, [thread.is_alive() for thread in threads]), ([], [False] * 3))
        asset = self.asset(SW)
        self.assertEqual((asset["conflict"], asset["owner"]), (None, self.config_targets()[0]["owner"]))


class TicketTests(LedgerApi):
    def ticket(self, status: int = 200) -> dict:
        response = self.client.post("/api/local/session-host/ticket", json={}, headers=self.hdrs)
        self.assertEqual(response.status_code, status, response.text)
        return response.json()

    def test_without_the_host_it_says_so_and_all_else_works(self) -> None:
        self.assertEqual(self.ticket(503)["code"], "HOST_NOT_RUNNING")
        self.assertEqual(self.client.get("/api/local/targets").status_code, 200)
        self.host().close()
        self.assertEqual(self.ticket(503)["code"], "HOST_NOT_RUNNING")

    def test_a_ticket_is_good_once_for_this_page_only(self) -> None:
        host = self.host()
        body = self.ticket()
        self.assertEqual((body["host_url"], body["reload_required"]), (f"http://127.0.0.1:{host.port}", True))
        self.assertNotIn(host.secret, json.dumps(body))
        origin, used = f"http://127.0.0.1:{self.PORT}", UsedNonces()
        verify_ticket(host.secret, body["ticket"], origin, used)
        for ticket, where, at in ((body["ticket"], origin, None), (self.ticket()["ticket"], "http://192.0.2.1", None),
                                  (issue_ticket(host.secret, origin)[0], origin, time.time() + 60), (issue_ticket("x" * 40, origin)[0], origin, None), ("", origin, None)):
            with self.assertRaises(ProtocolError):
                verify_ticket(host.secret, ticket, where, used, at)

    def test_the_page_may_reach_this_host_and_no_other(self) -> None:
        self.assertIn("connect-src 'self';", self.client.get("/").headers["Content-Security-Policy"])
        host = self.host()
        self.assertIn(f"connect-src 'self' http://127.0.0.1:{host.port} ws://127.0.0.1:{host.port};", self.client.get("/").headers["Content-Security-Policy"])
        self.assertFalse(self.ticket()["reload_required"])


class EntryPointTests(unittest.TestCase):
    def test_the_host_runs_in_its_own_process_without_the_monitoring(self) -> None:
        import app.main

        package, server = mock.MagicMock(), mock.MagicMock()
        server.run_session_host.return_value = 5
        with mock.patch.dict(sys.modules, {"app.session_host": package, "app.session_host.server": server}):
            self.assertEqual(app.main.run(["--session-host", "--x"]), 5)
        server.run_session_host.assert_called_once_with(["--session-host", "--x"])

    def test_without_the_component_it_ends_with_a_message(self) -> None:
        import app.main

        with mock.patch.dict(sys.modules, {"app.session_host.server": None}), mock.patch("sys.stderr", io.StringIO()) as err:
            self.assertEqual(app.main.run(["--session-host"]), 1)
        self.assertIn("session_host", err.getvalue())


if __name__ == "__main__":
    unittest.main()
