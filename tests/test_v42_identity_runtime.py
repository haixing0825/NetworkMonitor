"""A target with a new name or address stays the same one for everything that runs (V4.2 R4.1).

Real scheduler check path, alert engine, runtime and database; see ``MaintenanceLive``."""
from __future__ import annotations

import json
import logging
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
            with mock.patch.object(self.config, method, side_effect=[OSError("disk"), None]) as broken:
                broken.side_effect = lambda value, calls=iter((OSError("disk"),)): _once(calls, real, value)
                with self.assertRaises(OSError):
                    self.runtime.save_targets_and_settings([{**self.a, "name": NEW}, self.b], settings)
            self.assertEqual(self._targets(), [self.a, self.b])
            self.assertEqual(self.config.load_targets(), [self.a, self.b])
            known = self.db.load_identity()
            self.assertEqual({(x.check_id, x.triple) for x in known.aliases if x.valid_to is None},
                             {(x.check_id, x.triple) for x in before if x.valid_to is None})


def _once(errors: Any, real: Any, value: Any) -> Any:
    for error in errors:
        raise error
    return real(value)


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

    def test_database_not_available(self) -> None:
        with mock.patch.object(self.db, "apply_identity", side_effect=OSError("locked")), self.assertLogs("test", "ERROR"):
            targets, _ = identify_at_start(self.runtime.config, self.db, [dict(A)], {}, logging.getLogger("test"))
        self.assertEqual(targets, [A])
