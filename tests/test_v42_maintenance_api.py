"""The routes for maintenance windows, and what the LAN page shows of them (V4.2 R3.1)."""
from __future__ import annotations

import json
import threading
from datetime import datetime, timedelta, timezone
from typing import Any
from unittest import mock

from fastapi.testclient import TestClient

from app.core.maintenance import to_utc_text
from app.web.readonly_app import create_readonly_app
from tests.test_local_targets_api import LocalApiHarness

CORE, PORTAL = "核心SW|10.0.0.1|snmp", "门户|https://portal.example.test/login|http"
URL = "/api/local/maintenance-windows"


def body(start: float = -1, end: float = 1, **more: Any) -> dict[str, Any]:
    """Start and end in hours from now."""
    now = datetime.now(timezone.utc)
    return {"scope": "global", "ref": "", "repeat": "once", "days": [], "until_utc": None, "note": "",
            "start_utc": to_utc_text(now + timedelta(hours=start)), "end_utc": to_utc_text(now + timedelta(hours=end)), **more}


class WindowApiTests(LocalApiHarness):
    def _add(self, **more: Any) -> dict[str, Any]:
        answer = self.client.post(URL, json=body(**more), headers=self.hdrs)
        self.assertEqual(answer.status_code, 200, answer.text)
        return answer.json()["windows"][-1]

    def _row(self, name: str = "核心SW") -> dict[str, Any]:
        return next(row for row in self.client.get("/api/local/targets").json() if row["name"] == name)

    def _stored(self) -> list[dict[str, Any]]:
        on_disk = json.loads(self.cfg.settings_path.read_text("utf-8"))["maintenance_windows"]
        self.assertEqual(on_disk, self.rt.get_state_snapshot()["settings"]["maintenance_windows"])
        return on_disk

    def test_add_change_delete(self) -> None:
        added = self._add(note=" 割接 ")
        self.assertEqual((added["active"], added["matched"], added["note"], added["next_start"]), (True, 2, "割接", None))
        self.assertEqual(self._row()["maintenance"], {"until": added["end_utc"], "scope": "global", "label": "全局"})
        changed = self.client.put(f"{URL}/{added['id']}", json=body(1, 2, scope="group", ref="默认"), headers=self.hdrs).json()["windows"]
        self.assertEqual([(w["id"], w["scope"], w["active"], w["ref_label"], w["matched"]) for w in changed],
                         [(added["id"], "group", False, "默认", 2)])
        self.assertEqual(changed[0]["next_start"], changed[0]["start_utc"])
        self.assertIsNone(self._row()["maintenance"])
        self.assertEqual(self.client.delete(f"{URL}/{added['id']}", headers=self.hdrs).json()["windows"], [])
        self.assertEqual(self._stored(), [])
        for call in (self.client.delete(f"{URL}/{added['id']}", headers=self.hdrs),
                     self.client.put(f"{URL}/{added['id']}", json=body(), headers=self.hdrs)):
            self.assertEqual(call.status_code, 404)

    def test_errors_are_for_the_user(self) -> None:
        for draft in (body(1, 0), body(-2, -1), body(scope="target", ref="gone|x|ping"), body(repeat="weekly"),
                      body(start_utc="2026-12-23T10:00"), body(scope="site"), {}):
            answer = self.client.post(URL, json=draft, headers=self.hdrs)
            self.assertEqual(answer.status_code, 400, draft)
            self.assertRegex(answer.json()["detail"], "[\u4e00-\u9fff]")
        self.assertEqual(self._stored(), [])

    def test_too_many(self) -> None:
        with mock.patch("app.web.routers.maintenance.MAX_WINDOWS", 1):
            self._add()
            self.assertEqual(self.client.post(URL, json=body(), headers=self.hdrs).status_code, 400)

    def test_quick_mutes_do_not_use_up_the_limit(self) -> None:
        with mock.patch("app.web.routers.maintenance.MAX_WINDOWS", 1):
            for key in (CORE, PORTAL):
                self.client.post(f"/api/local/targets/{key}/mute", json={"minutes": 30}, headers=self.hdrs)
            self._add()

    def test_what_is_accepted_can_be_read_again(self) -> None:
        for more in ({"end_utc": "2100-12-31T23:59:59-01:00"}, {"note": "\ud800"}):
            answer = self.client.post(URL, content=json.dumps(body(**more)), headers={**self.hdrs, "Content-Type": "application/json"})
            self.assertEqual(answer.status_code, 400, more)
        for draft in ('{"minutes": 1e999}', '{"until_iso": "9999-12-31T23:59:59"}', '{"until_iso": "0001-01-01T00:00:00"}'):
            answer = self.client.post(f"/api/local/targets/{CORE}/mute", content=draft, headers={**self.hdrs, "Content-Type": "application/json"})
            self.assertEqual(answer.status_code, 400, draft)
        self.assertEqual(self._stored(), [])

    def test_repeating_window(self) -> None:
        window = self._add(start=-25, end=-23, repeat="daily")
        self.assertTrue(window["active"])
        self.assertGreater(window["next_start"], to_utc_text(datetime.now(timezone.utc)))

    def test_unmute_reports_the_remaining_window(self) -> None:
        self._add(scope="group", ref="默认", end=5)
        mute = f"/api/local/targets/{CORE}/mute"
        row = self.client.post(mute, json={"minutes": 30}, headers=self.hdrs).json()["target"]
        self.assertEqual((row["muted"], row["maintenance"]["label"]), (True, "分组「默认」"))
        row = self.client.post(mute, json={"minutes": 0}, headers=self.hdrs).json()["target"]
        self.assertEqual((row["muted"], row["maintenance"]["label"]), (True, "分组「默认」"))
        self.assertEqual([w["scope"] for w in self._stored()], ["group"])

    def test_mute_replaces_the_last_mute_only(self) -> None:
        self._add(scope="target", ref=CORE, start=10, end=11)
        mute = f"/api/local/targets/{CORE}/mute"
        for minutes in (30, 120):
            self.client.post(mute, json={"minutes": minutes}, headers=self.hdrs)
        self.assertEqual([w["quick"] for w in self._stored()], [False, True])
        until = datetime.fromisoformat(self._row()["maintenance"]["until"]) - datetime.now(timezone.utc)
        self.assertAlmostEqual(until.total_seconds(), 7200, delta=30)

    def test_mute_until_a_local_time(self) -> None:
        until = (datetime.now() + timedelta(hours=3)).replace(microsecond=0)
        self.client.post(f"/api/local/targets/{CORE}/mute", json={"until_iso": until.isoformat()}, headers=self.hdrs)
        self.assertEqual(self._row()["maintenance"]["until"], to_utc_text(until.astimezone()))

    def test_rename_moves_the_window(self) -> None:
        self._add(scope="target", ref=CORE)
        self._add(scope="target", ref=PORTAL)
        saved = self.client.put(f"/api/local/targets/{CORE}", json={"name": "核心-新"}, headers=self.hdrs)
        self.assertEqual((saved.status_code, saved.json()["target"]["muted"]), (200, True))
        self.assertEqual([w["ref"] for w in self._stored()], ["核心-新|10.0.0.1|snmp", PORTAL])

    def test_delete_target_removes_its_windows(self) -> None:
        self._add(scope="target", ref=CORE)
        self._add(scope="target", ref=PORTAL)
        self.client.delete(f"/api/local/targets/{CORE}", headers=self.hdrs)
        self.assertEqual([w["ref"] for w in self._stored()], [PORTAL])

    def test_a_copy_has_no_window(self) -> None:
        self._add(scope="target", ref=CORE)
        copy = self.client.post(f"/api/local/targets/{CORE}/duplicate", headers=self.hdrs).json()["target"]
        self.assertFalse(copy["muted"])

    def test_settings_draft_cannot_overwrite_windows(self) -> None:
        draft = self.client.get("/api/local/settings").json()
        self._add()
        saved = self.client.put("/api/local/settings", json={**draft, "maintenance_grace_seconds": 300}, headers=self.hdrs)
        self.assertEqual(saved.status_code, 200)
        self.assertEqual(len(self._stored()), 1)
        self.assertEqual(self.client.get(URL).json()["grace_seconds"], 300)
        bad = self.client.put("/api/local/settings", json={"maintenance_grace_seconds": 4000}, headers=self.hdrs)
        self.assertIn("宽限", bad.json()["detail"])

    def test_changes_at_once_lose_nothing(self) -> None:
        threads = [threading.Thread(target=self._add) for _ in range(6)] + [threading.Thread(
            target=lambda: self.client.put("/api/local/settings", json={"ping_count": 2}, headers=self.hdrs)) for _ in range(6)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(20)
        self.assertEqual(len(self._stored()), 6)

    def test_what_is_over_goes(self) -> None:
        old = {**body(-24 * 40, -24 * 39), "id": "old", "quick": False}
        quick = {**body(-3, -2, scope="target", ref=CORE), "id": "quick", "quick": True}
        recent = {**body(-30, -29), "id": "recent", "quick": False}
        self.rt.update_settings({**self.rt.get_state_snapshot()["settings"], "maintenance_windows": [old, quick, recent, {"id": "x"}]})
        listed = self.client.get(URL).json()
        self.assertEqual(([w["id"] for w in listed["windows"]], len(listed["problems"])), (["recent"], 1))
        self._add()
        self.assertEqual(len(self._stored()), 2)

    def test_login_is_needed(self) -> None:
        self.client.cookies.clear()
        self.assertEqual(self.client.get(URL).status_code, 401)


class LanTests(LocalApiHarness):
    def _lan(self) -> TestClient:
        return TestClient(create_readonly_app(self.rt.build_legacy_web_state, password="", static_dir=None), client=("127.0.0.1", 52000),
                          base_url="http://127.0.0.1")

    def test_lan_shows_no_note_and_no_address(self) -> None:
        self.rt.update_settings({**self.rt.get_state_snapshot()["settings"], "maintenance_windows": [
            {**body(note="张三割接"), "id": "w"}]})
        self.db.open_platform_event(
            mock.Mock(rule_key=f"unknown:{PORTAL}", title="门户 持续无法采集", affected=("门户",)), "2026-12-23T01:00:00Z")
        rows = self._lan().get("/api/targets")
        self.assertEqual({row["maintenance"]["label"] for row in rows.json()}, {"全局"})
        self.assertNotIn("张三", rows.text)
        events = self._lan().get("/api/platform-events")
        self.assertEqual([(e["title"], e["affected"]) for e in events.json()["open"]], [("门户 持续无法采集", ["门户"])])
        self.assertNotIn("portal.example.test", events.text)

    def test_login_is_needed(self) -> None:
        client = TestClient(create_readonly_app(self.rt.build_legacy_web_state, password="2468", static_dir=None),
                            client=("192.168.1.30", 52000))
        self.assertEqual(client.get("/api/platform-events").status_code, 401)
