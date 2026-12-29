"""Schema v5: the tables of the SNMP inspection, their claims, and the cleanup (Task 1)."""
from __future__ import annotations

import sqlite3
import tempfile
import threading
import unittest
from contextlib import closing
from pathlib import Path
from unittest import mock

from app.utils import database as database_module
from app.utils.database import SCHEMA_VERSION, MonitorDatabase, apply_schema

TABLES = {
    "snmp_readonly_confirmations", "snmp_inspection_plans", "snmp_inspection_runs",
    "snmp_inspection_items", "snmp_inspection_reports", "snmp_inspection_deliveries",
}
INDEXES = {
    "uq_snmp_runs_claim", "idx_snmp_runs_plan_time", "idx_snmp_runs_purge",
    "uq_snmp_deliveries_seg", "idx_snmp_deliveries_run", "idx_snmp_deliveries_retry",
}
NOW = "2026-12-28T12:00:00"


def run_row(run_id: str, **changes):
    return {
        "run_id": run_id, "plan_id": "p1", "plan_name": "早班巡检", "trigger_kind": "scheduled",
        "plan_date": "2026-12-28", "slot_time": "08:00", "started_at": "2026-12-28T08:00:00",
        "cutoff_at": "2026-12-28T08:05:00", "purge_after": "2027-01-27T08:00:00",
        "collection_status": "running", "report_mode": "summary", **changes,
    }


def item_row(target_ref: str = "t1", **changes):
    return {
        "target_ref": target_ref, "target_key": f"{target_ref}|192.0.2.1|snmp", "target_name": target_ref,
        "display_name": target_ref, "target_addr": "192.0.2.1", "collection_status": "valid", **changes,
    }


def report_row(channel: str = "wechat", index: int = 1, **changes):
    return {
        "report_mode": "summary", "channel": channel, "segment_index": index, "segment_total": 1,
        "title": "标题", "content_markdown": "正文", "created_at": NOW, **changes,
    }


def delivery_row(delivery_id: str, **changes):
    return {
        "delivery_id": delivery_id, "send_batch_id": f"batch-{delivery_id}", "channel": "wechat",
        "report_mode": "summary", "segment_index": 1, "segment_total": 1, "status": "pending",
        "expires_at": "2026-12-28T09:00:00", "updated_at": NOW, **changes,
    }


def plan_row(plan_id: str = "p1", **changes):
    return {
        "plan_id": plan_id, "name": "早班巡检", "enabled": 1, "effective_from": "2026-12-01T00:00:00",
        "schedule_times_json": ["08:00", "17:30"], "scope_type": "all", "scope_refs_json": [],
        "metrics_json": ["identity", "uptime"], "created_at": "2026-12-01T00:00:00",
        "updated_at": "2026-12-01T00:00:00", **changes,
    }


class DatabaseCase(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.path = Path(folder.name) / "monitor.db"
        self.db = MonitorDatabase(self.path)

    def sql(self, statement: str, params=()):
        with closing(sqlite3.connect(self.path)) as connection, connection:
            return connection.execute(statement, params).fetchall()

    def ids(self, table: str) -> set[str]:
        return {row[0] for row in self.sql(f"SELECT run_id FROM {table}")}


class SchemaTests(unittest.TestCase):
    def test_schema_v5_upgrade_from_v4_preserves_existing_rows(self):
        with closing(sqlite3.connect(":memory:")) as connection:
            apply_schema(connection)
            for table in TABLES:  # what is left is the schema of v4.2.0
                connection.execute(f"DROP TABLE {table}")
            connection.execute("PRAGMA user_version = 4")
            connection.execute(
                "INSERT INTO check_history (target_name, target_addr, check_type, status, check_time) "
                "VALUES ('甲', '192.0.2.1', 'snmp', 'up', '2026-12-01T00:00:00')")
            connection.execute("INSERT INTO inspection_runs VALUES ('r1', 'website', '2026-12-01', NULL, 'running', 1)")
            connection.commit()

            apply_schema(connection)

            self.assertEqual(SCHEMA_VERSION, 5)
            self.assertEqual(connection.execute("PRAGMA user_version").fetchone()[0], 5)
            names = {row[0] for row in connection.execute("SELECT name FROM sqlite_master")}
            self.assertLessEqual(TABLES | INDEXES, names)
            self.assertEqual(connection.execute("SELECT target_name, status FROM check_history").fetchall(), [("甲", "up")])
            self.assertEqual(connection.execute("SELECT run_id FROM inspection_runs").fetchall(), [("r1",)])
            self.assertEqual(connection.execute("PRAGMA foreign_keys").fetchone()[0], 0)

    def test_new_tables_do_not_rely_on_foreign_keys(self):
        with closing(sqlite3.connect(":memory:")) as connection:
            apply_schema(connection)
            for table in TABLES:
                self.assertEqual(connection.execute(f"PRAGMA foreign_key_list({table})").fetchall(), [], table)


class ClaimRunTests(DatabaseCase):
    def test_claim_snmp_run_uniqueness_and_exclusion(self):
        self.assertTrue(self.db.claim_snmp_run(run_row("r1")))
        self.assertFalse(self.db.claim_snmp_run(run_row("r2")))
        self.assertFalse(self.db.claim_snmp_run(run_row("r2", trigger_kind="catchup")))
        for number, status in enumerate(("aborted_crash", "skipped_paused")):
            with self.subTest(status=status):
                self.sql("UPDATE snmp_inspection_runs SET collection_status = ?", (status,))
                self.assertTrue(self.db.claim_snmp_run(run_row(f"again{number}")))
                self.assertFalse(self.db.claim_snmp_run(run_row(f"third{number}")))

    def test_claim_with_a_missing_column_is_an_error_and_not_a_lost_claim(self):
        for column in ("run_id", "purge_after", "cutoff_at"):
            with self.subTest(column=column):
                row = run_row("r1")
                del row[column]
                with self.assertRaises(sqlite3.IntegrityError):
                    self.db.claim_snmp_run(row)
        self.assertEqual(self.ids("snmp_inspection_runs"), set())

    def test_manual_runs_do_not_take_a_slot(self):
        manual = {"trigger_kind": "manual", "slot_time": ""}
        self.assertTrue(self.db.claim_snmp_run(run_row("m1", **manual)))
        self.assertTrue(self.db.claim_snmp_run(run_row("m2", **manual)))
        self.assertTrue(self.db.claim_snmp_run(run_row("r1")))

    def test_only_one_of_many_simultaneous_claims_wins(self):
        won: list[bool] = []
        start = threading.Barrier(6)

        def claim(number: int) -> None:
            start.wait()
            won.append(self.db.claim_snmp_run(run_row(f"r{number}")))

        threads = [threading.Thread(target=claim, args=(number,)) for number in range(6)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        self.assertEqual(sorted(won), [False] * 5 + [True])


class FinalizeAndCleanupTests(DatabaseCase):
    def test_finalize_stores_everything_and_the_detail_returns_it(self):
        self.db.claim_snmp_run(run_row("r1"))
        self.db.finalize_snmp_run_atomic(
            "r1", {"collection_status": "completed", "delivery_status": "pending", "finished_at": NOW,
                   "summary_counts_json": {"planned": 1}},
            [item_row(metrics_json={"uptime": {"value": 5, "state": "ok"}}, tags_json=["x"], uptime_ticks=2**32 - 1)],
            [report_row()], [delivery_row("d1")])

        detail = self.db.get_snmp_run_detail("r1")
        self.assertEqual((detail["collection_status"], detail["delivery_status"]), ("completed", "pending"))
        self.assertEqual(detail["summary_counts_json"], {"planned": 1})
        self.assertEqual(detail["items"][0]["metrics_json"], {"uptime": {"value": 5, "state": "ok"}})
        self.assertEqual((detail["items"][0]["tags_json"], detail["items"][0]["uptime_ticks"]), (["x"], 2**32 - 1))
        self.assertEqual(detail["reports"][0]["content_markdown"], "正文")
        self.assertEqual((detail["deliveries"][0]["delivery_id"], detail["deliveries"][0]["run_id"]), ("d1", "r1"))
        self.assertIsNone(self.db.get_snmp_run_detail("nope"))

    def test_finalize_is_all_or_nothing(self):
        self.db.claim_snmp_run(run_row("r1"))
        with self.assertRaises(sqlite3.IntegrityError):
            self.db.finalize_snmp_run_atomic(
                "r1", {"collection_status": "completed"}, [item_row()], [report_row()],
                [delivery_row("d1"), delivery_row("d1")])
        detail = self.db.get_snmp_run_detail("r1")
        self.assertEqual(detail["collection_status"], "running")
        self.assertEqual((detail["items"], detail["reports"], detail["deliveries"]), ([], [], []))

    def test_finalize_of_an_unknown_run_leaves_no_orphans(self):
        with self.assertRaises(ValueError):
            self.db.finalize_snmp_run_atomic("nope", {}, [item_row()], [], [])
        self.assertEqual(self.ids("snmp_inspection_items"), set())

    def test_an_unknown_column_is_refused(self):
        with self.assertRaises(ValueError):
            self.db.claim_snmp_run(run_row("r1", **{"x = 1; --": 1}))
        self.db.claim_snmp_run(run_row("r1"))
        with self.assertRaises(ValueError):
            self.db.finalize_snmp_run_atomic("r1", {"run_id": "r2"}, [], [], [])

    def _finished(self, run_id: str, purge_after: str, delivery: str = "sent", **changes) -> None:
        row = run_row(run_id, trigger_kind="manual", slot_time="", purge_after=purge_after)
        self.assertTrue(self.db.claim_snmp_run(row))
        self.db.finalize_snmp_run_atomic(run_id, {"collection_status": "completed", **changes}, [item_row()],
                                         [report_row()], [delivery_row(f"d-{run_id}", status=delivery)])

    def test_finalize_atomic_and_explicit_cleanup_leaves_no_orphans(self):
        old, later = "2026-12-01T00:00:00", "2027-01-01T00:00:00"
        self.db.save_snmp_plan(plan_row())
        self._finished("old", old)
        self._finished("kept", later)
        self._finished("running", old, collection_status="running")
        self._finished("pending", old, delivery="pending")
        self._finished("sending", old, delivery="sending")
        self.sql("INSERT INTO snmp_inspection_items (run_id, target_ref, target_key, target_name, display_name, "
                 "target_addr, collection_status) VALUES ('ghost', 't', 'k', 'n', 'n', 'a', 'valid')")
        self.assertTrue(self.db.delete_snmp_plan("p1"))
        self.assertEqual(len(self.ids("snmp_inspection_runs")), 5)  # history outlives its plan

        self.assertEqual(self.db.cleanup_snmp_inspections(NOW), 1)

        for table in ("runs", "items", "reports", "deliveries"):
            self.assertEqual(self.ids(f"snmp_inspection_{table}"), {"kept", "running", "pending", "sending"}, table)

    def test_cleanup_goes_in_batches_and_stops_when_told(self):
        for number in range(5):
            self._finished(f"old{number}", f"2026-12-0{number + 1}T00:00:00")
        asked: list[int] = []

        def stop() -> bool:
            asked.append(1)
            return len(asked) > 1

        self.assertEqual(self.db.cleanup_snmp_inspections(NOW, batch_limit=2, stop=stop), 2)
        self.assertEqual(self.ids("snmp_inspection_runs"), {"old2", "old3", "old4"})
        self.assertEqual(self.db.cleanup_snmp_inspections(NOW, batch_limit=2), 3)
        self.assertEqual(self.ids("snmp_inspection_deliveries"), set())

    def test_module_cleanup_holds_the_given_turn_for_each_transaction(self):
        self._finished("old", "2026-12-01T00:00:00")
        turn = mock.MagicMock()
        with closing(sqlite3.connect(self.path)) as connection:
            removed = database_module.cleanup_snmp_inspections(connection, NOW, turn=turn)
            self.assertFalse(connection.in_transaction)
        self.assertEqual(removed, 1)
        self.assertGreaterEqual(turn.__enter__.call_count, 1)
        self.assertEqual(turn.__enter__.call_count, turn.__exit__.call_count)


class DeliveryTests(DatabaseCase):
    def setUp(self):
        super().setUp()
        self.db.claim_snmp_run(run_row("r1"))
        self.db.finalize_snmp_run_atomic("r1", {"collection_status": "completed"}, [], [], [delivery_row("d1")])

    def delivery(self):
        return self.db.get_snmp_run_detail("r1")["deliveries"][0]

    def test_claim_snmp_delivery_prevents_double_send(self):
        won: list[bool] = []
        threads = [threading.Thread(target=lambda: won.append(self.db.claim_snmp_delivery("d1", NOW))) for _ in range(4)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        self.assertEqual(sorted(won), [False, False, False, True])
        self.assertEqual((self.delivery()["status"], self.delivery()["attempts"]), ("sending", 1))
        with self.assertRaises(sqlite3.IntegrityError):
            self.db.finalize_snmp_run_atomic("r1", {}, [], [], [delivery_row("d2", send_batch_id="batch-d1")])

    def test_only_a_pending_or_failed_delivery_can_be_claimed(self):
        for status, expected in (("failed", True), ("unknown", False), ("sent", False), ("sending", False)):
            with self.subTest(status=status):
                self.db.update_snmp_delivery("d1", {"status": status})
                self.assertIs(self.db.claim_snmp_delivery("d1", NOW), expected)
        self.assertFalse(self.db.claim_snmp_delivery("nope", NOW))

    def test_update_changes_only_what_it_is_given(self):
        self.db.update_snmp_delivery("d1", {"status": "failed", "last_error": "超时", "retryable": 0})
        row = self.delivery()
        self.assertEqual((row["status"], row["last_error"], row["retryable"], row["max_attempts"]), ("failed", "超时", 0, 3))
        with self.assertRaises(ValueError):
            self.db.update_snmp_delivery("nope", {"status": "sent"})
        with self.assertRaises(ValueError):
            self.db.update_snmp_delivery("d1", {"delivery_id": "d2"})


class PlanAndConfirmationTests(DatabaseCase):
    def test_a_plan_is_saved_changed_and_deleted(self):
        self.db.save_snmp_plan(plan_row())
        self.db.save_snmp_plan(plan_row(name="晚班", created_at="2030-01-01T00:00:00", max_segments_per_batch=4))
        plan = self.db.get_snmp_plan("p1")
        self.assertEqual((plan["name"], plan["max_segments_per_batch"]), ("晚班", 4))
        self.assertEqual(plan["created_at"], "2026-12-01T00:00:00")
        self.assertEqual(plan["schedule_times_json"], ["08:00", "17:30"])
        self.assertEqual((plan["channels_json"], plan["hide_address"], plan["cutoff_minutes"]), ([], 1, 5))
        row = plan_row(name="早班")  # says nothing about the number of segments
        self.db.save_snmp_plan(row)
        self.assertEqual(self.db.get_snmp_plan("p1")["max_segments_per_batch"], 4)
        self.assertEqual([plan["plan_id"] for plan in self.db.list_snmp_plans()], ["p1"])
        self.assertTrue(self.db.delete_snmp_plan("p1"))
        self.assertFalse(self.db.delete_snmp_plan("p1"))
        self.assertIsNone(self.db.get_snmp_plan("p1"))

    def test_confirmations_are_replaced_listed_and_removed(self):
        row = {"target_ref": "a/1", "target_key": "甲|192.0.2.1|snmp", "credential_fingerprint": "f1", "confirmed_at": NOW,
               "approved_custom_profiles_json": {"x": "digest"}, "device_role": "switch"}
        self.db.upsert_readonly_confirmation(row)
        self.db.upsert_readonly_confirmation({**row, "target_ref": "b"})
        self.db.upsert_readonly_confirmation({**row, "credential_fingerprint": "f2"})
        stored = self.db.list_readonly_confirmations()
        self.assertEqual(set(stored), {"a/1", "b"})
        self.assertEqual(stored["a/1"]["credential_fingerprint"], "f2")
        self.assertEqual(stored["a/1"]["approved_custom_profiles_json"], {"x": "digest"})
        self.assertEqual(self.db.delete_readonly_confirmations(["a/1", "nope"]), 1)
        self.assertEqual(self.db.delete_readonly_confirmations([]), 0)
        self.assertEqual(set(self.db.list_readonly_confirmations()), {"b"})

    def test_damaged_json_approves_nothing(self):
        self.db.upsert_readonly_confirmation(
            {"target_ref": "a", "target_key": "k", "credential_fingerprint": "f", "confirmed_at": NOW})
        for damaged in ("{not json", "[1]", "null"):
            self.sql("UPDATE snmp_readonly_confirmations SET approved_custom_profiles_json = ?", (damaged,))
            self.assertEqual(self.db.list_readonly_confirmations()["a"]["approved_custom_profiles_json"], {}, damaged)


class QueryTests(DatabaseCase):
    def test_runs_are_filtered_and_paged_newest_first(self):
        for day in range(1, 6):
            self.db.claim_snmp_run(run_row(f"r{day}", plan_date=f"2026-12-0{day}", started_at=f"2026-12-0{day}T08:00:00",
                                           collection_status="missed" if day == 3 else "completed"))
        self.db.claim_snmp_run(run_row("other", plan_id="p2", started_at="2026-11-01T08:00:00"))

        def found(**filters):
            return [run["run_id"] for run in self.db.list_snmp_runs(filters)]

        self.assertEqual(found(), ["r5", "r4", "r3", "r2", "r1", "other"])
        self.assertEqual(found(plan_id="p1", limit=2, offset=1), ["r4", "r3"])
        self.assertEqual(found(date_from="2026-12-02", date_to="2026-12-03", plan_id="p1"), ["r3", "r2"])
        self.assertEqual(found(collection_status="missed", delivery_status="not_sent"), ["r3"])
        with self.assertRaises(ValueError):
            found(plan="p1")

    def test_runs_with_an_unsettled_delivery_state_are_all_found_if_they_have_deliveries(self):
        def add(run_id: str, collection: str, delivery: str, deliveries: int = 1) -> None:
            self.assertTrue(self.db.claim_snmp_run(run_row(run_id, trigger_kind="manual", slot_time="")))
            self.db.finalize_snmp_run_atomic(run_id, {"collection_status": collection, "delivery_status": delivery}, [], [],
                                             [delivery_row(f"{run_id}-{n}", segment_index=n) for n in range(deliveries)])

        for number in range(60):  # more than a page of list_snmp_runs
            add(f"pending{number:02}", "completed", "pending", deliveries=2)
        add("partial", "partial", "partial")
        add("unknown", "failed", "unknown")
        add("running", "running", "pending")
        add("nothing-to-send", "completed", "pending", deliveries=0)
        for settled in ("sent", "failed", "not_sent"):
            add(settled, "completed", settled)
        self.assertEqual(self.db.list_unsettled_snmp_runs(), {
            **{f"pending{number:02}": "pending" for number in range(60)}, "partial": "partial", "unknown": "unknown"})

    def test_the_latest_valid_run_is_the_newest_finished_one_with_devices(self):
        def add(run_id: str, hour: int, *items, collection: str = "completed", **changes) -> None:
            self.assertTrue(self.db.claim_snmp_run(run_row(run_id, trigger_kind="manual", slot_time="", started_at=f"2026-12-28T{hour:02}:00:00", **changes)))
            self.db.finalize_snmp_run_atomic(run_id, {"collection_status": collection}, list(items), [], [])

        self.assertIsNone(self.db.get_latest_valid_snmp_run_id("p1"))
        add("empty", 9)
        self.assertIsNone(self.db.get_latest_valid_snmp_run_id("p1"))
        add("older", 6, item_row())
        add("newer", 7, item_row(collection_status="failed"), collection="partial")
        add("running", 10, item_row(), collection="running")
        add("other-plan", 11, item_row(), plan_id="p2")
        self.assertEqual(self.db.get_latest_valid_snmp_run_id("p1"), "newer")
        self.assertEqual(self.db.get_latest_valid_snmp_run_id("p2"), "other-plan")

    def test_find_previous_day_valid_items_takes_the_same_slot_only(self):
        def add(run_id: str, latency: float, **changes) -> None:
            self.assertTrue(self.db.claim_snmp_run(run_row(run_id, plan_date="2026-12-27", **changes)))
            self.db.finalize_snmp_run_atomic(
                run_id, {"collection_status": "partial"},
                [item_row("t1", latency_ms=latency), item_row("t2", collection_status="failed")], [], [])

        add("right", 1.0)
        add("evening", 2.0, slot_time="17:30")
        add("plan2", 3.0, plan_id="p2")
        add("manual", 4.0, trigger_kind="manual", slot_time="")
        found = self.db.find_previous_day_valid_items("p1", "08:00", "2026-12-27")
        self.assertEqual({ref: item["latency_ms"] for ref, item in found.items()}, {"t1": 1.0})
        self.assertEqual(self.db.find_previous_day_valid_items("p1", "", "2026-12-27"), {})
        self.assertEqual(self.db.find_previous_day_valid_items("p1", "08:00", "2026-12-26"), {})


if __name__ == "__main__":
    unittest.main()
