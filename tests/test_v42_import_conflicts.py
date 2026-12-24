"""Imports show what may be the same device, and never decide it (V4.2 R4.2)."""
from __future__ import annotations

import csv
import io
import json
import time
import unittest
import zipfile
from typing import Any

from app.core.identity import without_ids
from app.core.import_conflicts import MAX_HINTS, find_conflicts, host_of, mark_shared_addresses, match_configuration, merge
from app.core.target_schema import normalize_target
from tests.test_local_targets_api import LocalApiHarness

T = {"name": "SW1", "address": "10.0.0.1", "check_type": "ping"}


class ConflictTests(unittest.TestCase):
    def test_kinds(self) -> None:
        for new, kind in (
            ({"address": "10.0.0.9"}, "same_name"), ({"name": "X"}, "same_address"), ({"name": "X", "check_type": "tcp"}, "other_protocol"),
            ({"name": "X", "check_type": "http", "address": "https://10.0.0.1:8443/login"}, "other_protocol"),
            ({"name": "X", "address": "10.0.0.9", "asset_tag": "A-1"}, "other_address"), ({"name": "X", "address": "10.0.0.9"}, None),
        ):
            with self.subTest(new=new):
                (found,) = find_conflicts([{**T, **new}], [{**T, "asset_tag": "A-1"}])
                self.assertEqual([item.kind for item in found], [kind] if kind else [])

    def test_hosts(self) -> None:
        for address, host in (("HTTP://Portal.Example/x", "portal.example"), ("10.0.0.1:443", "10.0.0.1"), ("fe80::1", "fe80::1"),
                              (" SW1 ", "sw1"), ("http://[::1", "http://[::1")):
            self.assertEqual(host_of({"address": address}), host)

    def test_many_checks_of_one_server(self) -> None:
        pages = [{"name": f"页面{i}", "address": f"https://p.example/{i}", "check_type": "http"} for i in range(6000)]
        began = time.process_time()
        marked = mark_shared_addresses(pages)
        merged = merge(pages, [], {}, lambda target, names: target)
        matched = match_configuration(pages, marked, {})
        self.assertLess(time.process_time() - began, 8)
        self.assertEqual({len(t["unclaimed"]) for t in marked[MAX_HINTS:]}, {MAX_HINTS})
        self.assertEqual((len(merged.created), len(merged.unclaimed), matched.kept), (6000, 5999, 6000))

    def test_first_ids(self) -> None:
        marked = mark_shared_addresses([dict(T), {**T, "name": "SW1 网页", "check_type": "http", "address": "http://10.0.0.1"}, {**T, "name": "B", "address": "b"}])
        self.assertEqual([len(t.get("unclaimed", [])) for t in marked], [0, 1, 0])


class ApiCase(LocalApiHarness):
    def setUp(self) -> None:
        super().setUp()
        self.rt.update_targets([{**T, "group": "机房", "interval": 30, "asset_tag": "A-1"}, {"name": "门户", "address": "https://p.example/", "check_type": "http"}])

    def _targets(self) -> list[dict[str, Any]]:
        return self.rt.get_state_snapshot()["targets"]

    def _post(self, path: str, body: dict[str, Any], status: int = 200) -> dict[str, Any]:
        answer = self.client.post(f"/api/local{path}", json=body, headers=self.hdrs)
        self.assertEqual(answer.status_code, status, answer.text)
        return answer.json()

    def _import(self, text: str, **decisions: dict[str, Any]) -> dict[str, Any]:
        return self._post("/targets/batch-import", {"text": text, "decisions": {key[1:]: value for key, value in decisions.items()}})

    def _rows(self) -> dict[str, dict[str, Any]]:
        return {row["name"]: row for row in self.client.get("/api/local/targets").json()}


KEY = "SW1|10.0.0.1|ping"


class BatchImportTests(ApiCase):
    def test_preview(self) -> None:
        text = "SW1,10.0.0.1\nSW1,10.0.0.9\n新,10.0.0.1,tcp\n别的,10.0.7.7\n坏,x,telnet\n别的,10.0.7.7"
        before = self._targets()
        answer = self._post("/targets/batch-import/preview", {"text": text})
        self.assertEqual([(i["index"], i["name"], i["exists"], [c["kind"] for c in i["conflicts"]]) for i in answer["items"]], [
            (0, "SW1", True, []), (1, "SW1", False, ["same_name", "same_name"]), (2, "新", False, ["other_protocol", "other_protocol"]),
            (3, "别的", False, [])])
        self.assertEqual(answer["repeated"], 1)
        self.assertEqual(answer["items"][1]["conflicts"][0]["actions"], ["update", "same_asset", "separate", "unclaimed", "skip"])
        self.assertEqual(answer["items"][2]["conflicts"][0]["actions"], ["same_asset", "separate", "unclaimed", "skip"])
        self.assertEqual((len(answer["errors"]), self._targets()), (1, before))

    def test_undecided_is_taken_in_and_marked(self) -> None:
        text = "SW1,10.0.0.9\n新,10.0.0.1,tcp"
        answer = self._import(text)
        self.assertEqual((answer["created"], answer["unclaimed"], answer["skipped"]), (["SW1 (10.0.0.9)", "新"], ["SW1 (10.0.0.9)", "新"], []))
        rows = self._rows()
        self.assertEqual([m["label"] for m in rows["新"]["unclaimed"]], ["主机相同，检测方式不同"])
        self.assertEqual(len({row["asset_id"] for row in rows.values()}), 4)
        before = self._targets()
        again = self._import(text)  # the same file once more adds nothing
        self.assertEqual((again["created"], again["skipped"], self._targets()), ([], ["SW1", "新"], before))

    def test_every_decision(self) -> None:
        old = normalize_target(self._targets()[0])
        answer = self._import("SW1,10.0.0.9", _0={"action": "update", "with": KEY})
        self.assertEqual((answer["updated"], answer["created"]), (["SW1"], []))
        self.assertEqual(self._targets()[0], {**old, "address": "10.0.0.9"})
        key = "SW1|10.0.0.9|ping"
        self._import("SW1-web,http://10.0.0.9,http\n备,10.0.0.9\n别,10.0.0.9\n空,10.0.0.9", _0={"action": "same_asset", "with": key},
                     _1={"action": "separate"}, _2={"action": "skip"})
        rows = self._rows()
        self.assertEqual(rows["SW1-web"]["asset_id"], old["asset_id"])
        self.assertEqual([c["name"] for c in rows["SW1"]["asset_checks"]], ["SW1-web"])
        self.assertEqual(rows["SW1-web"]["asset_tag"], "A-1")
        self.assertEqual((rows["备"]["unclaimed"], "别" in rows, len(rows["空"]["unclaimed"])), ([], False, 3))
        self.assertNotEqual(rows["备"]["asset_id"], old["asset_id"])

    def test_the_other_name_is_taken_over(self) -> None:
        old = normalize_target(self._targets()[0])
        self._import("核心,10.0.0.1", _0={"action": "update", "with": KEY})
        self.assertEqual(self._targets()[0], {**old, "name": "核心"})

    def test_the_old_address_is_free_after_an_update(self) -> None:
        answer = self._import("SW1,10.0.0.9\nSW1,10.0.0.1", _0={"action": "update", "with": KEY})
        self.assertEqual((answer["updated"], answer["created"], answer["skipped"]), (["SW1"], ["SW1 (10.0.0.1)"], []))

    def test_another_port_or_page_of_the_same_host(self) -> None:
        self.rt.update_targets([{"name": "web", "address": "10.0.0.1:80", "check_type": "tcp"}, {"name": "页1", "address": "https://p.example/1", "check_type": "http"}])
        text = "web,10.0.0.1:8080,tcp\n页3,https://p.example/3,http"
        preview = self._post("/targets/batch-import/preview", {"text": text})
        self.assertEqual([i["conflicts"][0]["kind"] for i in preview["items"]], ["same_name", "same_host"])
        with_web, with_page = ({"action": "update", "with": i["conflicts"][0]["key"]} for i in preview["items"])
        self._import(text, _0=with_web, _1=with_page)
        self.assertEqual([(t["name"], t["address"]) for t in self._targets()], [("web", "10.0.0.1:8080"), ("页3", "https://p.example/3")])
        self.assertEqual(self._import(text)["skipped"], ["web", "页3"])

    def test_the_same_line_many_times(self) -> None:
        began = time.process_time()
        answer = self._import("\n".join(["10.0.0.0-255"] * 400))
        self.assertLess(time.process_time() - began, 8)
        self.assertEqual((len(answer["created"]), len(answer["skipped"])), (256, 399 * 256))

    def test_two_lines_cannot_be_the_same_one(self) -> None:
        both = {"action": "update", "with": KEY}
        answer = self._import("SW1,10.0.0.8\nSW1,10.0.0.9", _0=both, _1=both)
        self.assertEqual((answer["updated"], len(answer["errors"]), self._targets()[0]["address"]), (["SW1"], 1, "10.0.0.8"))

    def test_decisions_that_do_not_fit(self) -> None:
        for text, decision in (("SW1,10.0.0.9", {"action": "update", "with": "gone|x|ping"}), ("SW1,10.0.0.9", {"action": "same_asset"}),
                               ("新,10.0.0.1,tcp", {"action": "update", "with": KEY}), ("自由,10.9.9.9", {"action": "update", "with": KEY})):
            before = self._targets()
            answer = self._import(text, _0=decision)
            self.assertEqual((len(answer["errors"]), self._targets()), (1, before), decision)

    def test_maintenance_follows_an_update(self) -> None:
        self._post(f"/targets/{KEY}/mute", {"minutes": 30})
        self._import("SW1,10.0.0.9", _0={"action": "update", "with": KEY})
        self.assertTrue(self._rows()["SW1"]["muted"])


class ResolveTests(ApiCase):
    def _marked(self, line: str) -> dict[str, Any]:
        name = self._import(line)["unclaimed"][0]
        return self._rows()[name]

    def _resolve(self, row: dict[str, Any], action: str, status: int = 200) -> dict[str, Any]:
        return self._post("/targets/unclaimed/resolve", {"items": [
            {"key": row["key"], "action": action, "check_id": row["unclaimed"][0]["check_id"]}]}, status)

    def test_separate(self) -> None:
        row = self._marked("SW1,10.0.0.9")
        self._resolve(row, "separate")
        self.assertEqual((self._rows()[row["name"]]["unclaimed"], len(self._targets())), ([], 3))
        self._resolve(row, "separate", 400)

    def test_same_asset(self) -> None:
        row = self._marked("新,10.0.0.1,tcp")
        self._resolve(row, "update", 400)
        self._resolve(row, "same_asset")
        rows = self._rows()
        self.assertEqual((rows["新"]["asset_id"], rows["新"]["asset_tag"], rows["新"]["unclaimed"]), (rows["SW1"]["asset_id"], "A-1", []))

    def test_it_was_the_same_check(self) -> None:
        old = self._targets()[0]
        row = self._marked("SW1,10.0.0.9")
        self._resolve(row, "update")
        self.assertEqual(self._targets()[0], {**old, "address": "10.0.0.9"})
        self.assertEqual(len(self._targets()), 2)
        row = self._marked("核心,10.0.0.9")
        self.rt.update_targets([*self._targets(), {"name": "子", "address": "c", "check_type": "ping", "parent": "核心"}])
        self._resolve(row, "update")
        self.assertEqual((self._targets()[0]["name"], self._targets()[0]["check_id"], self._targets()[-1]["parent"]), ("核心", old["check_id"], "核心"))

    def test_two_cannot_be_the_same_one(self) -> None:
        rows = [self._marked("SW1,10.0.0.8"), self._marked("SW1,10.0.0.9")]
        before = self._targets()
        check = before[0]["check_id"]
        self._post("/targets/unclaimed/resolve", {"items": [{"key": r["key"], "action": "update", "check_id": check} for r in rows]}, 400)
        self.assertEqual(self._targets(), before)

    def test_another_port_claimed_later(self) -> None:
        self.rt.update_targets([{"name": "web", "address": "10.0.0.1:80", "check_type": "tcp"}])
        self._resolve(self._marked("web,10.0.0.1:8080,tcp"), "update")
        self.assertEqual([(t["name"], t["address"]) for t in self._targets()], [("web", "10.0.0.1:8080")])

    def test_marks_follow_a_check_that_was_claimed(self) -> None:
        x = self._marked("X,10.0.0.1")
        y = self._marked("Y,10.0.0.1,tcp")
        self.assertIn(x["check_id"], [m["check_id"] for m in y["unclaimed"]])
        self._resolve(x, "update")
        y = self._rows()["Y"]
        self.assertEqual([(m["check_id"], m["name"]) for m in y["unclaimed"]], [(self._targets()[0]["check_id"], "X")])
        self._resolve(y, "same_asset")
        self.assertEqual(self._rows()["Y"]["asset_id"], self._targets()[0]["asset_id"])

    def test_marks_about_oneself_or_in_a_circle(self) -> None:
        a, b = self._targets()
        mark = {"kind": "same_name", "name": "?", "address": "?", "check_type": "ping"}
        about = {t["check_id"]: {**mark, "check_id": t["check_id"], "asset_id": t["asset_id"]} for t in (a, b)}
        self.rt.config.save_targets([{**a, "unclaimed": [about[a["check_id"]], about[b["check_id"]]]}, {**b, "unclaimed": [about[a["check_id"]]]}])
        self.rt._targets = self.rt.config.load_targets()
        rows = {row["check_id"]: row for row in self._rows().values()}
        self.assertEqual([m["check_id"] for m in rows[a["check_id"]]["unclaimed"]], [b["check_id"]])

        def item(target: dict[str, Any], other: dict[str, Any]) -> dict[str, Any]:
            return {"key": rows[target["check_id"]]["key"], "action": "update", "check_id": other["check_id"]}
        for items in ([item(a, a)], [item(a, a), item(b, a)], [item(a, b), item(b, a)]):
            self._post("/targets/unclaimed/resolve", {"items": items}, 400)
            self.assertEqual(len(self._targets()), 2)

    def test_marks_follow_replaced_hardware(self) -> None:
        self._marked("X,10.0.0.1")
        new = self._post(f"/targets/{KEY}/replace-hardware", {})["target"]
        self._resolve(self._rows()["X"], "same_asset")
        self.assertEqual(self._rows()["X"]["asset_id"], new["asset_id"])

    def test_the_order_of_claims_does_not_matter(self) -> None:
        x = self._marked("X,10.0.0.1")
        y = self._marked("Y,10.0.0.1,ping")
        items = [{"key": y["key"], "action": "update", "check_id": x["check_id"]}, {"key": x["key"], "action": "separate"}]
        before = self._targets(), self.rt.get_state_snapshot()["settings"]
        for order in (items, items[::-1]):
            self.rt.save_targets_and_settings(*before)
            self._post("/targets/unclaimed/resolve", {"items": order})
            self.assertEqual([(t["name"], t["check_id"], "unclaimed" in t) for t in self._targets()][2:], [("Y", x["check_id"], False)])

    def test_marks_that_are_damaged(self) -> None:
        for marks in ([{"kind": []}], [{"kind": "same_name"}], ["x"], {"a": 1}, [{"kind": "same_name", "check_id": [1], "asset_id": {}}]):
            self.rt.update_targets([{**T, "unclaimed": marks}])
            self.assertEqual(self._rows()["SW1"]["unclaimed"], [])
            self._post("/targets/unclaimed/resolve", {"items": [{"key": KEY, "action": "same_asset"}]}, 400)

    def test_joined_by_hand(self) -> None:
        row = self._marked("新,10.0.0.1,tcp")
        self.client.put(f"/api/local/targets/{KEY}/asset", json={"with": row["key"]}, headers=self.hdrs)
        rows = self._rows()
        self.assertEqual((rows["新"]["asset_id"], rows["新"]["unclaimed"]), (rows["SW1"]["asset_id"], []))

    def test_same_device_as_a_deleted_one(self) -> None:
        old = self._targets()[0]
        row = self._marked("新,10.0.0.1,tcp")
        self.client.delete(f"/api/local/targets/{KEY}", headers=self.hdrs)
        self._resolve(row, "same_asset")
        self.assertEqual(self._rows()["新"]["asset_id"], old["asset_id"])
        (asset,) = [a for a in self.rt.database.list_assets() if a["asset_id"] == old["asset_id"]]
        self.assertIsNone(asset["retired_at"])

    def test_the_other_one_was_deleted_meanwhile(self) -> None:
        old = self._targets()[0]
        row = self._marked("SW1,10.0.0.9")
        self.client.delete(f"/api/local/targets/{KEY}", headers=self.hdrs)
        self._resolve(row, "update")
        now = next(t for t in self._targets() if t["name"] == row["name"])
        self.assertEqual((now["check_id"], now["asset_id"]), (old["check_id"], old["asset_id"]))


class BundleTests(ApiCase):
    def _bundle(self, targets: list[dict[str, Any]], *, dry_run: bool = False, status: int = 200, **decisions: Any) -> dict[str, Any]:
        data = io.BytesIO()
        with zipfile.ZipFile(data, "w") as archive:
            archive.writestr("targets.json", json.dumps(targets))
            archive.writestr("settings.json", json.dumps({"config_version": 3}))
        answer = self.client.post(f"/api/local/data/config-bundle/import?dry_run={str(dry_run).lower()}", headers=self.hdrs,
                                  files={"file": ("b.zip", data.getvalue(), "application/zip")},
                                  data={"decisions": json.dumps({key[1:]: value for key, value in decisions.items()})})
        self.assertEqual(answer.status_code, status, answer.text)
        return answer.json()

    def test_own_export_changes_nobody(self) -> None:
        before = self._targets()
        for targets in (before, [without_ids(t) for t in before]):  # the second one: from v4.1.1
            answer = self._bundle(targets)
            self.assertEqual((answer["kept"], answer["added"], answer["gone"], answer["conflicts"]), (2, 0, [], []))
            self.assertEqual([(t["check_id"], t["asset_id"]) for t in self._targets()], [(t["check_id"], t["asset_id"]) for t in before])

    def test_conflicts(self) -> None:
        old = self._targets()[0]
        new = [{**T, "address": "10.0.0.9"}, {"name": "网页", "address": "http://10.0.0.9", "check_type": "http"}]
        preview = self._bundle(new, dry_run=True)
        self.assertEqual([(c["index"], [x["kind"] for x in c["conflicts"]]) for c in preview["conflicts"]], [(0, ["same_name"]), (1, ["other_protocol"])])
        self.assertIn("update", preview["conflicts"][0]["conflicts"][0]["actions"])
        self.assertEqual((preview["kept"], preview["added"], preview["gone"]), (0, 2, ["SW1", "门户"]))
        self.assertEqual(self._targets()[0], old)
        answer = self._bundle(new, _0={"action": "update", "with": KEY}, _1={"action": "same_asset", "with": "SW1|10.0.0.9|ping"})
        self.assertEqual((answer["kept"], answer["gone"]), (1, ["门户"]))
        sw, web = self._targets()
        self.assertEqual((sw["check_id"], sw["asset_id"], web["asset_id"]), (old["check_id"], old["asset_id"], old["asset_id"]))

    def test_undecided(self) -> None:
        old = self._targets()[0]
        self._bundle([{**T, "address": "10.0.0.9"}])
        (row,) = self._rows().values()
        self.assertNotEqual(row["check_id"], old["check_id"])
        self._post("/targets/unclaimed/resolve", {"items": [{"key": row["key"], "action": "update", "check_id": row["unclaimed"][0]["check_id"]}]})
        self.assertEqual(self._targets()[0]["check_id"], old["check_id"])

    def _ledger(self) -> list[tuple[str, str, str]]:
        return [(t["name"], t.get("asset_tag", ""), t.get("owner", "")) for t in self._targets()]

    def test_joined_in_a_bundle_shares_the_ledger(self) -> None:
        new = [{**T, "asset_tag": "A-1", "owner": "zhang"}, {**T, "name": "P2", "check_type": "tcp"}]
        self._bundle(new, _1={"action": "same_asset", "with": KEY})
        self.assertEqual(self._ledger(), [("SW1", "A-1", "zhang"), ("P2", "A-1", "zhang")])

    def test_a_backup_brings_its_grouping_back(self) -> None:
        self.rt.update_targets([{**T, "asset_tag": "A-1"}, {**T, "name": "S", "address": "s", "asset_tag": "B-2"}])
        apart = self._targets()
        self.client.put(f"/api/local/targets/{KEY}/asset", json={"with": "S|s|ping"}, headers=self.hdrs)
        joined = self._targets()
        self._bundle(apart)
        self.assertEqual([(t["asset_id"], t["asset_tag"]) for t in self._targets()], [(t["asset_id"], t["asset_tag"]) for t in apart])
        self._bundle(joined)
        self.assertEqual(len({t["asset_id"] for t in self._targets()}), 1)
        # From v4.1.1 there is no grouping: the present one stays, and different ledgers are pointed out.
        answer = self._bundle([without_ids(t) for t in apart])
        self.assertEqual([tag for _name, tag, _owner in self._ledger()], ["A-1", "A-1"])
        self.assertTrue(any("「S」" in warning for warning in answer["warnings"]), answer)

    def test_a_bundle_from_another_installation(self) -> None:
        mine = self._targets()[0]
        foreign = [{**T, "asset_id": "F", "check_id": "f1"}, {**T, "name": "SW1-snmp", "check_type": "snmp", "asset_id": "F", "check_id": "f2"},
                   {**T, "name": "Z", "address": "z", "asset_id": "G", "check_id": "f3", "unclaimed": [
                       {"kind": "same_name", "check_id": "f1", "asset_id": "F", "name": "SW1", "address": "10.0.0.1", "check_type": "ping"}]}]
        self._bundle(foreign)
        self.assertEqual([t["asset_id"] for t in self._targets()], [mine["asset_id"], mine["asset_id"], "G"])
        self._post("/targets/unclaimed/resolve", {"items": [{"key": "Z|z|ping", "action": "same_asset", "check_id": mine["check_id"]}]})
        self.assertEqual({t["asset_id"] for t in self._targets()}, {mine["asset_id"]})

    def test_damaged_bundles(self) -> None:
        self._bundle([{**T, "unclaimed": [{"kind": []}], "asset_id": [1], "check_id": {}}])
        self.assertEqual(self._rows()["SW1"]["unclaimed"], [])
        data = io.BytesIO()
        with zipfile.ZipFile(data, "w") as archive:
            archive.writestr("targets.json", "[]")
            archive.writestr("settings.json", "{}")
        answer = self.client.post("/api/local/data/config-bundle/import", headers=self.hdrs, data={"decisions": "[" * 100000},
                                  files={"file": ("b.zip", data.getvalue(), "application/zip")})
        self.assertEqual(answer.status_code, 400)

    def test_two_cannot_be_the_same_one(self) -> None:
        both = {"action": "update", "with": KEY}
        self._bundle([{**T, "address": "10.0.0.8"}, {**T, "name": "核心"}], status=400, _0=both, _1=both)
        self.assertEqual(self._targets()[0]["address"], "10.0.0.1")


class AssetTests(ApiCase):
    def _put(self, path: str, body: dict[str, Any], status: int = 200) -> dict[str, Any]:
        answer = self.client.put(f"/api/local{path}", json=body, headers=self.hdrs)
        self.assertEqual(answer.status_code, status, answer.text)
        return answer.json()

    def test_checks_of_one_device_share_the_ledger(self) -> None:
        web = "门户|https://p.example/|http"
        row = self._put(f"/targets/{web}/asset", {"with": KEY})["target"]
        self.assertEqual((row["asset_tag"], [c["name"] for c in row["asset_checks"]]), ("A-1", ["SW1"]))
        self.client.patch(f"/api/local/targets/{web}/quick-meta", json={"owner": "值班", "notes": "只在这里"}, headers=self.hdrs)
        self.assertEqual([(t["owner"], t.get("notes") or "") for t in self._targets()], [("值班", ""), ("值班", "只在这里")])
        self._put(f"/targets/{KEY}", {"location": "三楼"})
        self.assertEqual({t["location"] for t in self._targets()}, {"三楼"})
        row = self._put(f"/targets/{web}/asset", {"with": None})["target"]
        self.assertEqual((row["asset_checks"], row["location"]), ([], "三楼"))
        self._put(f"/targets/{web}/asset", {"with": web}, 400)
        self._put(f"/targets/{web}/asset", {"with": "x|y|ping"}, 404)

    def test_ids_come_from_nobody_else(self) -> None:
        old = self._targets()[0]
        self._put(f"/targets/{KEY}", {"check_id": "mine", "asset_id": "mine", "unclaimed": [1], "name": "核心"})
        self.assertEqual((self._targets()[0]["check_id"], self._targets()[0]["asset_id"], "unclaimed" in self._targets()[0]),
                         (old["check_id"], old["asset_id"], False))
        copy = self._post("/targets/核心|10.0.0.1|ping/duplicate", {})["target"]
        self.assertNotIn(copy["check_id"], ("", old["check_id"]))
        self.assertNotEqual(copy["asset_id"], old["asset_id"])
        new = self._post("/targets", {"name": "N", "address": "n", "check_type": "ping", "check_id": old["check_id"]})["target"]
        self.assertNotEqual(new["check_id"], old["check_id"])

    def test_replaced_hardware(self) -> None:
        web = "门户|https://p.example/|http"
        self._put(f"/targets/{web}/asset", {"with": KEY})
        old = self._targets()
        self._post(f"/targets/{KEY}/replace-hardware", {"asset_tag": "A-2", "warranty_until": "x"}, 400)
        row = self._post(f"/targets/{KEY}/replace-hardware", {"asset_tag": "A-2", "warranty_until": "2030-01-01"})["target"]
        now = self._targets()
        self.assertEqual({t["asset_id"] for t in now}, {row["asset_id"]})
        self.assertFalse({t["check_id"] for t in now} & {t["check_id"] for t in old})
        self.assertEqual({t["asset_tag"] for t in now}, {"A-2"})
        detail = self.client.get(f"/api/local/targets/{KEY}/detail").json()
        self.assertEqual([(a["asset_tag"], a["asset_id"]) for a in detail["replaces"]], [("A-1", old[0]["asset_id"])])
        text = self.client.get("/api/local/data/export-assets.csv").text.lstrip("\ufeff")
        rows = list(csv.DictReader(io.StringIO(text)))
        self.assertEqual([(r["名称"], r["当前状态"] == "已更换", r["更换为（设备标识）"]) for r in rows],
                         [("SW1", False, ""), ("门户", False, ""), ("SW1", True, row["asset_id"])])


if __name__ == "__main__":
    unittest.main()
