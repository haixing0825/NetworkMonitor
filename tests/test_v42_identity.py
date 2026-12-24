"""Who is who: ids that stay when a target gets another name or address (V4.2 R4.1)."""
from __future__ import annotations

import itertools
import sqlite3
import tempfile
import unittest
from pathlib import Path
from typing import Any

from app.core.identity import ALWAYS, Known, Plan, reconcile, triple_of, without_ids
from app.utils.database import MonitorDatabase

SW = {"name": "SW1", "address": "10.0.0.1", "check_type": "ping", "location": "三楼"}
WEB = {"name": "官网", "address": "http://10.0.0.1/", "check_type": "http"}


class IdentityCase(unittest.TestCase):
    def setUp(self) -> None:
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.path = Path(folder.name) / "monitor.db"
        self.db = MonitorDatabase(self.path)
        self.minutes = itertools.count()

    def _now(self) -> str:
        return f"2026-12-23T10:{next(self.minutes):02d}:00"

    def _save(self, *targets: dict[str, Any], start: bool = False) -> Plan:
        plan = reconcile(list(targets), self.db.load_identity(), self._now(), last_seen=self.db.last_seen if start else None)
        self.db.apply_identity(plan)
        self.assertEqual(len(plan.targets), len(targets))
        again = reconcile(plan.targets, self.db.load_identity(), self._now())
        self.assertTrue(again.is_empty, again)
        self.assertEqual(again.targets, plan.targets)
        self.assertEqual(len({t["check_id"] for t in plan.targets}), len(targets))
        return plan

    def _aliases(self, check: str) -> list[tuple[str, str, str | None]]:
        return [(a.triple[0] + "@" + a.triple[1], a.valid_from[11:16], a.valid_to and a.valid_to[11:16])
                for a in self.db.load_identity().aliases if a.check_id == check]

    def _sql(self, sql: str, *params: Any) -> list[tuple[Any, ...]]:
        connection = sqlite3.connect(self.path)
        try:
            with connection:
                return connection.execute(sql, params).fetchall()
        finally:
            connection.close()


class ReconcileTests(IdentityCase):
    def test_first_time(self) -> None:
        same_address = {**SW, "name": "SW1-snmp", "check_type": "snmp"}
        first = self._save(SW, WEB, same_address)
        self.assertEqual(len({t["asset_id"] for t in first.targets}), 3)  # never one device by itself
        self.assertEqual({a.valid_from for a in self.db.load_identity().aliases}, {ALWAYS})
        self.assertEqual([without_ids(t) for t in first.targets], [SW, WEB, same_address])

    def test_new_name_and_new_address(self) -> None:
        sw, web = self._save(SW, WEB).targets
        plan = self._save({**sw, "name": "核心"}, web)
        self.assertEqual(plan.targets[0]["check_id"], sw["check_id"])
        self.assertEqual(plan.renames, {"SW1|10.0.0.1|ping": "核心|10.0.0.1|ping"})
        plan = self._save({**plan.targets[0], "address": "10.0.0.2"}, web)
        self.assertEqual((plan.targets[0]["asset_id"], plan.targets[0]["check_id"]), (sw["asset_id"], sw["check_id"]))
        aliases = self._aliases(sw["check_id"])
        self.assertEqual([name for name, _from, _to in aliases], ["SW1@10.0.0.1", "核心@10.0.0.1", "核心@10.0.0.2"])
        self.assertEqual([aliases[0][2], aliases[1][2], aliases[2][2]], [aliases[1][1], aliases[2][1], None])
        self.assertEqual(len(self.db.list_assets()), 2)

    def test_swap(self) -> None:
        one, two = self._save(SW, {**SW, "name": "SW2", "address": "10.0.0.2"}).targets
        plan = self._save({**one, "name": "SW2", "address": "10.0.0.2"}, {**two, "name": "SW1", "address": "10.0.0.1"})
        self.assertEqual([t["check_id"] for t in plan.targets], [one["check_id"], two["check_id"]])
        self.assertEqual(plan.renames, {"SW1|10.0.0.1|ping": "SW2|10.0.0.2|ping", "SW2|10.0.0.2|ping": "SW1|10.0.0.1|ping"})

    def test_another_check_type_is_a_new_check_of_the_same_device(self) -> None:
        (sw,) = self._save(SW).targets
        plan = self._save({**sw, "check_type": "tcp"})
        self.assertEqual(plan.targets[0]["asset_id"], sw["asset_id"])
        self.assertNotEqual(plan.targets[0]["check_id"], sw["check_id"])
        self.assertEqual((plan.renames, plan.retired_checks, plan.retired_assets), ({}, [sw["check_id"]], {}))

    def test_copied_ids(self) -> None:
        (sw,) = self._save(SW).targets
        copy = {**sw, "name": "SW1 - 副本"}
        for order in ([copy, sw], [sw, copy]):
            plan = self._save(*order, start=True)
            by_name = {t["name"]: t for t in plan.targets}
            self.assertEqual(by_name["SW1"], sw)
            self.assertNotEqual(by_name["SW1 - 副本"]["asset_id"], sw["asset_id"])
            self.assertEqual(plan.renames, {})

    def test_lost_ids_are_found_by_the_whole_key_only(self) -> None:
        sw, web = self._save(SW, WEB).targets
        plan = self._save(SW, WEB, start=True)
        self.assertEqual(plan.targets, [sw, web])
        plan = self._save({**SW, "address": "10.0.0.9"}, web)
        self.assertNotEqual(plan.targets[0]["asset_id"], sw["asset_id"])

    def test_foreign_and_odd_ids(self) -> None:
        plan = self._save({**SW, "asset_id": "a1", "check_id": "c1"}, {**WEB, "asset_id": 5, "check_id": ["x"]})
        self.assertEqual((plan.targets[0]["asset_id"], plan.targets[0]["check_id"]), ("a1", "c1"))
        self.assertTrue(all(isinstance(plan.targets[1][name], str) for name in ("asset_id", "check_id")))

    def test_deleted_and_added_again_is_another_device(self) -> None:
        sw, web = self._save(SW, WEB).targets
        plan = self._save(web)
        self.assertEqual((plan.retired_checks, plan.retired_assets), ([sw["check_id"]], {sw["asset_id"]: None}))
        plan = self._save(web, SW)
        new = plan.targets[1]
        self.assertNotIn(new["asset_id"], {sw["asset_id"], web["asset_id"]})
        self.assertNotEqual(self._aliases(new["check_id"])[0][1], ALWAYS)
        # but with its ids, as from an exported file, it is the old one
        plan = self._save(web, sw)
        self.assertEqual(plan.targets[1], sw)
        self.assertEqual(plan.retired_assets, {new["asset_id"]: sw["asset_id"]})
        self.assertEqual({a["asset_id"] for a in self.db.list_assets() if a["retired_at"] is None}, {sw["asset_id"], web["asset_id"]})

    def test_replaced_hardware(self) -> None:
        (sw,) = self._save(SW).targets
        plan = self._save({**sw, "asset_id": "new", "check_id": "newcheck"})
        self.assertEqual((plan.renames, plan.retired_assets), ({}, {sw["asset_id"]: "new"}))
        old, new = self.db.list_assets()
        self.assertEqual((old["replaced_by"], old["location"], new["retired_at"]), ("new", "三楼", None))
        self.assertIsNotNone(old["retired_at"])

    def test_checks_of_one_device(self) -> None:
        sw, web = self._save(SW, WEB).targets
        plan = self._save(sw, {**web, "asset_id": sw["asset_id"]})
        self.assertEqual(plan.retired_assets, {web["asset_id"]: None})
        plan = self._save(plan.targets[1])
        self.assertEqual((plan.retired_checks, plan.retired_assets), ([sw["check_id"]], {}))

    def test_changed_by_an_older_version_meanwhile(self) -> None:
        sw, web = self._save(SW, WEB).targets
        for when, name in (("2026-12-23T11:00:00", "SW1"), ("2026-12-23T11:30:00", "核心")):
            self._sql("INSERT INTO check_history (target_name, target_addr, check_type, status, check_time) VALUES (?, ?, ?, 'up', ?)",
                      name, "10.0.0.1", "ping", when)
        self._save({**sw, "name": "核心"}, web, start=True)
        self.assertEqual(self._aliases(sw["check_id"]), [("SW1@10.0.0.1", "", "11:00"), ("核心@10.0.0.1", "11:00", None)])


class MovedStateTests(IdentityCase):
    TABLES = ("alert_states", "maintenance_spans", "maintenance_follow_ups", "incident_notes", "inspection_items")

    def _fill(self, target: dict[str, Any], mark: str) -> None:
        key = MonitorDatabase.target_key(target)
        self._sql("INSERT INTO alert_states VALUES (?, 3, 1, ?, '')", key, mark)
        self._sql("INSERT INTO maintenance_spans VALUES (?, '2026-12-23T01:00:00Z', ?, 0)", key, mark)
        self._sql("INSERT INTO maintenance_follow_ups VALUES (?, ?, '')", key, mark)
        self._sql("INSERT INTO incident_notes VALUES (?, ?, '')", f"{key}|2026-12-23T09:00:00", mark)
        self._sql("INSERT OR IGNORE INTO inspection_runs VALUES ('r', 'website', datetime('now', 'localtime'), NULL, 'running', 2)")
        self._sql("UPDATE inspection_runs SET started_at = replace(started_at, ' ', 'T')")
        self._sql("INSERT INTO inspection_items (run_id, target_key, target_name, target_addr, check_type, status, detail) "
                  "VALUES ('r', ?, ?, ?, ?, 'pending', ?)", key, *triple_of(target), mark)

    def _state(self) -> list[set[tuple[Any, ...]]]:
        return [set(self._sql(sql)) for sql in (
            "SELECT target_key, last_alert FROM alert_states", "SELECT target_key, end_utc FROM maintenance_spans",
            "SELECT target_key, ended_utc FROM maintenance_follow_ups",
            "SELECT substr(incident_id, 1, length(incident_id) - 20), resolution FROM incident_notes",
            "SELECT target_name || '|' || target_addr || '|' || check_type, detail FROM inspection_items",
            "SELECT target_key, detail FROM inspection_items")]

    def test_everything_kept_by_key_follows(self) -> None:
        sw, web = self._save(SW, WEB).targets
        self._fill(sw, "A")
        self._fill(web, "B")
        self._save({**sw, "name": "核心|1"}, web)
        self.assertEqual(self._state(), [{("核心|1|10.0.0.1|ping", "A"), ("官网|http://10.0.0.1/|http", "B")}] * 6)

    def test_swapped(self) -> None:
        one, two = self._save(SW, {**SW, "name": "SW2", "address": "10.0.0.2"}).targets
        self._fill(one, "A")
        self._fill(two, "B")
        self._save({**one, "name": "SW2", "address": "10.0.0.2"}, {**two, "name": "SW1", "address": "10.0.0.1"})
        self.assertEqual(self._state(), [{("SW2|10.0.0.2|ping", "A"), ("SW1|10.0.0.1|ping", "B")}] * 6)

    def test_all_or_nothing(self) -> None:
        (sw,) = self._save(SW).targets
        self._fill(sw, "A")
        before = self._state(), self.db.load_identity()
        self._sql("CREATE TRIGGER broken BEFORE UPDATE ON incident_notes BEGIN SELECT RAISE(ABORT, 'disk'); END")
        with self.assertRaises(sqlite3.Error):
            self.db.apply_identity(reconcile([{**sw, "name": "X"}], self.db.load_identity(), self._now()))
        self.assertEqual((self._state(), self.db.load_identity()), before)


class SchemaTests(unittest.TestCase):
    def test_known_starts_empty(self) -> None:
        self.assertEqual(Known(), Known({}, {}, []))


if __name__ == "__main__":
    unittest.main()
