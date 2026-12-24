"""A target with a new name or address stays the same one for everything that runs (V4.2 R4.1).

Real scheduler check path, alert engine, runtime and database; see ``MaintenanceLive``."""
from __future__ import annotations

import contextlib
import json
import logging
import sqlite3
from typing import Any
from unittest import mock

from app.core.identity import without_ids
from app.core.identity_sync import identify_at_start
from tests.test_v42_maintenance_alerts import FOLLOW_UP, MaintenanceLive
from tests.test_v42_stale_results import ALERT, RECOVERY, A, B

NEW = "核心交换机"


class RenameTests(MaintenanceLive):
    def setUp(self) -> None:
        super().setUp()
        self.config = self.runtime.config
        self.runtime.update_targets([dict(A), dict(B)])
        self.a, self.b = self._targets()

    def _targets(self) -> list[dict[str, Any]]:
        return self.runtime.get_state_snapshot()["targets"]

    def _change(self, **fields: Any) -> dict[str, Any]:
        """Give the first target other fields, as the page does."""
        self.runtime.update_targets([{**self._targets()[0], **fields}, *self._targets()[1:]])
        return self._targets()[0]

    def test_alert_state_follows(self) -> None:
        for _ in range(3):
            self._check("timeout", self.a)
        self.assertEqual((self._told(ALERT), self.beep.call_count), (1, 1))
        renamed = self._change(name=NEW)
        self._set(cooldown_minutes=60)
        for _ in range(4):
            self._check("timeout", renamed)
        self.assertEqual((self._told(ALERT), self.beep.call_count), (1, 1))
        moved = self._change(address="https://other.example.com/")
        self._check("ok", moved)
        self.assertEqual((self._told(RECOVERY), len(self.channel.sent)), (1, 2))
        self.assertIn(NEW, self.channel.sent[-1])
        self.assertEqual(self.runtime.get_state_snapshot()["active_alerts"], {})
        self.assertEqual({key for key in self.db.load_alert_states() if key.startswith((A["name"] + "|", NEW))},
                         {f"{NEW}|https://other.example.com/|http"})

    def test_failures_in_a_row_go_on(self) -> None:
        for _ in range(2):
            self._check("timeout", self.a)
        self._check("timeout", self._change(name=NEW))
        self.assertEqual(self._told(ALERT), 1)

    def test_renamed_while_the_alert_is_being_sent(self) -> None:
        for _ in range(2):
            self._check("timeout", self.a)
        send = self.channel.send_markdown

        def slowly(text: str, *args: Any, **kwargs: Any) -> Any:
            if ALERT in text:
                self._change(name=NEW)
            return send(text, *args, **kwargs)
        with mock.patch.object(self.channel, "send_markdown", side_effect=slowly):
            self._check("timeout", self.a)
        self._check("ok", self._targets()[0])
        self.assertEqual((self._told(ALERT), self._told(RECOVERY)), (1, 1))

    def test_result_of_a_check_that_was_running(self) -> None:
        self._check("ok", self.a)
        end = self._begin("timeout", self.a)
        renamed = self._change(name=NEW)
        end()
        self._drain()
        self.assertEqual([row["status"] for row in self.db.get_target_history(renamed)], ["up"])

    def test_swapped_while_checks_run(self) -> None:
        end = self._begin("timeout", self.a)
        a, b = self._targets()
        self.runtime.update_targets([{**a, "name": b["name"], "address": b["address"]}, {**b, "name": a["name"], "address": a["address"]}])
        end()
        self.assertEqual(self._rows(), 0)

    def test_maintenance_follows(self) -> None:
        self._windows((0, 60), scope="target", ref=self.db.target_key(self.a))
        self._at(1, "timeout", self.a)
        settings = self.runtime.get_state_snapshot()["settings"]
        renamed = {**self.a, "name": NEW}
        windows = [{**w, "ref": self.db.target_key(renamed)} for w in settings["maintenance_windows"]]
        self.runtime.save_targets_and_settings([renamed, self.b], {**settings, "maintenance_windows": windows})
        renamed = self._targets()[0]
        for minute in (2, 3, 4, 5):
            self._at(minute, "timeout", renamed)
        self.assertEqual(self._counts(), (0, 0, 0))
        for minute in (60, 62, 63):
            self._at(minute, "timeout", renamed)
        self.assertEqual((self._told(FOLLOW_UP), len(self.channel.sent)), (1, 1))
        spans = self.db.load_maintenance_spans("2026-01-01T00:00:00Z", "2027-01-01T00:00:00Z")
        self.assertEqual({key: len(rows) for key, rows in spans.items()}, {self.db.target_key(renamed): 1})
        self.assertEqual(self.db.load_running_maintenance(), {})

    def test_follow_up_follows(self) -> None:
        self._windows((0, 60))
        for minute in (1, 60):
            self._at(minute, "timeout", self.a)
        renamed = self._change(name=NEW)
        self._to(60.5)
        self.assertIn(self.db.target_key(renamed), self.db.load_maintenance_follow_ups())
        self._at(62, "timeout", renamed)
        self.assertEqual(self._told(FOLLOW_UP), 1)

    def test_children_map_and_backups(self) -> None:
        self.runtime.update_targets([self.a, {**self.b, "parent": A["name"]}])
        self.runtime.save_topology_positions({A["name"]: {"x": 1, "y": 2}, B["name"]: {"x": 3, "y": 4}})
        folder = self.config.config_backups_dir / A["name"]
        folder.mkdir(parents=True)
        (folder / "index.json").write_text("[]", encoding="utf-8")
        self._change(name=NEW)
        self.assertEqual(self._targets()[1]["parent"], NEW)
        positions = {NEW: {"x": 1.0, "y": 2.0}, B["name"]: {"x": 3.0, "y": 4.0}}
        self.assertEqual((self.runtime.get_state_snapshot()["topology_positions"], self.config.load_topology_layout()), (positions, positions))
        self.assertEqual([p.name for p in self.config.config_backups_dir.iterdir()], [NEW])
        # A failure of the child is still put down to its parent
        self.assertIsNone(self.engine.process(self._targets()[1], {**self._down(), "status": "down"}))

    @staticmethod
    def _down() -> dict[str, Any]:
        return {"status": "down", "error_msg": "x", "latency": None, "check_time": "2026-12-23T15:00:00", "detail": ""}

    def test_swapped_names(self) -> None:
        for name in ("一", "二"):
            (self.config.config_backups_dir / name).mkdir(parents=True)
            (self.config.config_backups_dir / name / "x.txt").write_text(name, encoding="utf-8")
        self.runtime.update_targets([{**self.a, "name": "一"}, {**self.b, "name": "二"}, {**A, "name": "三", "parent": "一"}])
        a, b, child = self._targets()
        self.runtime.update_targets([{**a, "name": "二"}, {**b, "name": "一"}, child])
        self.assertEqual(self._targets()[2]["parent"], "二")
        self.assertEqual((self.config.config_backups_dir / "二" / "x.txt").read_text(encoding="utf-8"), "一")

    def test_files_that_cannot_be_written(self) -> None:
        settings = self.runtime.get_state_snapshot()["settings"]
        before = self.db.load_identity().aliases
        for method in ("save_targets", "save_settings"):
            real = getattr(self.config, method)
            with mock.patch.object(self.config, method, side_effect=_fails_once(real)):
                with self.assertRaises(OSError):
                    self.runtime.save_targets_and_settings([{**self.a, "name": NEW}, self.b], settings)
            self.assertEqual(self._targets(), [self.a, self.b])
            self.assertEqual(self.config.load_targets(), [self.a, self.b])
            known = self.db.load_identity()
            self.assertEqual({(x.check_id, x.triple) for x in known.aliases if x.valid_to is None},
                             {(x.check_id, x.triple) for x in before if x.valid_to is None})


    def _kept(self) -> dict[str, tuple[int, list[str]]]:
        """By name: spans that count, and notes."""
        spans = self.db.load_maintenance_spans("2026-01-01T00:00:00Z", "2027-01-01T00:00:00Z")
        notes = self.db.load_incident_notes()
        return {t["name"]: (len(spans.get(self.db.target_key(t), [])), [text for key, text in notes.items() if key.startswith(self.db.target_key(t))])
                for t in self._targets()}

    def _leave(self, target: dict[str, Any], text: str) -> None:
        key = self.db.target_key(target)
        self.db.save_maintenance([(key, "2026-12-01T01:00:00Z", "2026-12-01T02:00:00Z", False)], [], [])
        self.db.save_incident_note(f"{key}|2026-12-01T09:10:00", text)

    def test_what_is_kept_follows_every_rename(self) -> None:
        self._leave(self.a, "fix")
        for name in ("X", "Y", A["name"], "Z"):
            self._change(name=name)
            self.assertEqual(self._kept()[name], (1, ["fix"]))

    def test_nothing_moves_when_the_files_cannot_be_written(self) -> None:
        self._leave(self.a, "a")
        self._leave(self.b, "b")
        self.db.save_alert_state(self.db.target_key(self.b), {"failures": 3, "alerted": True, "last_alert": None})
        settings, assets = self.runtime.get_state_snapshot()["settings"], self.db.list_assets()
        before, states = self._kept(), self.db.load_alert_states()
        for targets in ([{**self.a, "name": NEW}, self.b], [{**self.a, "name": B["name"], "address": B["address"], "check_type": B["check_type"]}],
                        [self.a, self.b, {**A, "name": "neu"}]):
            for method in ("save_targets", "save_settings"):
                with mock.patch.object(self.config, method, side_effect=_fails_once(getattr(self.config, method))), self.assertRaises(OSError):
                    self.runtime.save_targets_and_settings(targets, settings)
                self.assertEqual((self._kept(), self.db.load_alert_states(), self.db.list_assets()), (before, states, assets))
                self.assertEqual(self.config.load_targets(), [self.a, self.b])

    def test_database_that_cannot_be_written(self) -> None:
        settings = self.runtime.get_state_snapshot()["settings"]
        saved = self.config.load_settings()
        real = self.db.identity_change

        @contextlib.contextmanager
        def broken(plan: Any) -> Any:
            with real(plan):
                yield
                raise sqlite3.OperationalError("disk I/O error")
        with mock.patch.object(self.db, "identity_change", broken), self.assertRaises(sqlite3.OperationalError):
            self.runtime.save_targets_and_settings([{**self.a, "name": NEW}, self.b], {**settings, "timeout": 9})
        self.assertEqual((self._targets(), self.config.load_targets(), self.config.load_settings()), ([self.a, self.b], [self.a, self.b], saved))

    def test_the_key_of_a_deleted_target(self) -> None:
        self._leave(self.b, "of b")
        self.db.save_maintenance([(self.db.target_key(self.b), "2026-12-02T01:00:00Z", "9999-12-31T23:59:59Z", True)], [], [])
        folder = self.config.config_backups_dir
        for name in (A["name"], B["name"]):
            (folder / name).mkdir(parents=True)
            (folder / name / "x.txt").write_text(name, encoding="utf-8")
        self.runtime.update_targets([self.a])
        self.runtime.update_targets([{**self.a, **{name: B[name] for name in ("name", "address", "check_type")}}])
        self.assertEqual(self._kept(), {B["name"]: (0, [])})
        self.assertEqual(self.db.load_running_maintenance(), {})
        self.assertEqual((folder / B["name"] / "x.txt").read_text(encoding="utf-8"), A["name"])
        self.assertEqual(sorted((p / "x.txt").read_text(encoding="utf-8") for p in folder.iterdir()), sorted([A["name"], B["name"]]))


def _fails_once(real: Any) -> Any:
    errors = [OSError("disk")]

    def save(value: Any) -> Any:
        if errors:
            raise errors.pop()
        return real(value)

    return save


class StartTests(MaintenanceLive):
    def _start(self) -> list[dict[str, Any]]:
        config = self.runtime.config
        targets, self.started_settings = identify_at_start(
            config, self.db, config.load_targets(), config.load_settings(), logging.getLogger("test"))
        self.assertEqual(config.load_targets(), targets)
        return targets

    def test_first_start_and_next(self) -> None:
        config = self.runtime.config
        config.save_targets([dict(A), dict(B)])
        first = self._start()
        self.assertEqual([without_ids(t) for t in first], [A, B])
        self.assertEqual(self._start(), first)

    def test_cut_between_database_and_file(self) -> None:
        config = self.runtime.config
        config.save_targets([dict(A), dict(B)])
        with mock.patch.object(config, "save_targets", side_effect=OSError("disk")), self.assertLogs("test", "WARNING"):
            targets, _ = identify_at_start(config, self.db, [dict(A), dict(B)], config.load_settings(), logging.getLogger("test"))
        self.assertEqual(self._start(), targets)
        # and the other way round, with a new name in the database only
        self.runtime.update_targets(targets)
        self.runtime.update_targets([{**targets[0], "name": NEW}, targets[1]])
        config.save_targets(targets)
        self.assertEqual(self._start(), targets)
        self.assertEqual(sum(alias.valid_to is None for alias in self.db.load_identity().aliases), 2)

    def test_renamed_by_an_older_version(self) -> None:
        config = self.runtime.config
        config.save_targets([dict(A), {**B, "parent": A["name"]}])
        a, b = self._start()
        config.save_topology_layout({A["name"]: {"x": 1.0, "y": 2.0}})
        settings = {**config.load_settings(), "maintenance_windows": [
            {"id": "w", "scope": "target", "ref": self.db.target_key(a), "repeat": "once",
             "start_utc": "2027-01-01T00:00:00Z", "end_utc": "2027-01-01T01:00:00Z"}]}
        config.save_settings(settings)
        config.save_targets([{**a, "name": NEW}, b])
        renamed, child = self._start()
        self.assertEqual((renamed["check_id"], child["parent"]), (a["check_id"], NEW))
        self.assertEqual(config.load_topology_layout(), {NEW: {"x": 1.0, "y": 2.0}})
        self.assertEqual(self.started_settings["maintenance_windows"][0]["ref"], self.db.target_key(renamed))
        self.assertEqual(json.loads(config.settings_path.read_text(encoding="utf-8"))["maintenance_windows"][0]["ref"],
                         self.db.target_key(renamed))

    def test_kept_by_an_older_version_under_the_new_name(self) -> None:
        config = self.runtime.config
        config.save_targets([dict(A)])
        (a,) = self._start()
        self.db.save_result(a, {"status": "up", "check_time": "2026-12-20T10:00:00", "latency": 1.0, "error_msg": ""})
        renamed = {**a, "name": NEW}
        config.save_targets([renamed])
        key = self.db.target_key(renamed)
        self.db.save_incident_note(f"{key}|2026-12-20T11:00:00", "seen by the older version")
        self.db.save_alert_state(key, {"failures": 3, "alerted": True, "last_alert": None})
        self._start()
        self.assertEqual(list(self.db.load_incident_notes()), [f"{key}|2026-12-20T11:00:00"])
        self.assertEqual(self.db.load_alert_states()[key]["failures"], 3)

    def test_database_not_available(self) -> None:
        with mock.patch.object(self.db, "apply_identity", side_effect=OSError("locked")), self.assertLogs("test", "ERROR"):
            targets, _ = identify_at_start(self.runtime.config, self.db, [dict(A)], {}, logging.getLogger("test"))
        self.assertEqual(targets, [A])
