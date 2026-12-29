"""Taking devices from an Excel file into the ledger (V4.4).

The host reads the file, keeps the passwords and gives the daemon the other columns (``rows``). Here each row is
compared with the ledger, the user decides, and ``commit`` writes the targets, the ledger and, at the host, the
credentials, by the steps of ``app.core.ledger_service``.

Levels of a conflict, the surest first: the same login address, asset tag, management IP, name, or none.
"""
from __future__ import annotations

import hashlib
import json
from typing import TYPE_CHECKING, Any

from app.core.identity import LEDGER_FIELDS, new_id
from app.core.ledger_model import InputError, clean_asset, clean_endpoints, digest, same_door
from app.core.session_host_client import HostError
from app.core.session_host_protocol import ROW_FIELDS
from app.utils import ledger_backup
from app.utils.lock_order import require_none_held

if TYPE_CHECKING:
    from app.core.ledger_service import LedgerService

Row = dict[str, Any]
MAX_ROWS = 5000
ROWS_AT_ONCE = 500
LEVELS = ("same_endpoint", "same_asset_tag", "same_mgmt_ip", "same_name", "none")
ACTIONS = ("create", "update", "skip")
_MAX_KEY = 128


def _hash(value: Any) -> str:
    return hashlib.sha256(json.dumps(value, ensure_ascii=False, sort_keys=True).encode("utf-8", "surrogatepass")).hexdigest()


def _clean(raw: Any, number: int) -> Row:
    """A row of the file as it can be shown and stored, with what is wrong with it."""
    raw = {name: raw.get(name) for name in ROW_FIELDS} if isinstance(raw, dict) else {}
    row_no = raw.get("row_no")
    slots = raw["credential"].get("slots") if isinstance(raw.get("credential"), dict) else None
    row: Row = {"row_no": row_no if type(row_no) is int else number, "fields": {}, "endpoints": [], "errors": [],
                "slots": [slot for slot in ("A", "B") if isinstance(slots, list) and slot in slots]}
    row["errors"] += [str(code)[:100] for code in raw.get("errors") or [] if isinstance(code, str)][:10]
    try:
        row["fields"] = clean_asset({name: raw[name] for name in ("name", "group_name", "device_type", "mgmt_ip", *LEDGER_FIELDS, "notes") if raw.get(name)})
        row["endpoints"] = clean_endpoints(raw.get("endpoints") or [])
    except InputError as error:
        row["errors"].append(str(error))
    return row


class _Index:
    """The assets by what can be the same."""

    def __init__(self) -> None:
        self._by: dict[tuple[str, Any], list[Row]] = {}

    def add(self, entry: Row, fields: Row, endpoints: list[Row]) -> None:
        for key in self._keys(fields, endpoints):
            own = self._by.setdefault(key, [])
            if entry not in own:
                own.append(entry)

    @staticmethod
    def _keys(fields: Any, endpoints: list[Any]) -> list[tuple[str, Any]]:
        return [*(("same_endpoint", same_door(endpoint)) for endpoint in endpoints),
                *((level, str(fields[name]).lower()) for level, name in (("same_asset_tag", "asset_tag"), ("same_mgmt_ip", "mgmt_ip"), ("same_name", "name"))
                  if name in fields and fields[name])]

    def find(self, row: Row) -> tuple[str, list[Row]]:
        for level in LEVELS[:-1]:
            found: list[Row] = []
            for key in self._keys(row["fields"], row["endpoints"]):
                found += [entry for entry in self._by.get(key, []) if key[0] == level and entry not in found]
            if found:
                return level, found
        return "none", []


def judge(rows: list[Row], assets: list[Any], endpoints: dict[str, list[Any]]) -> list[Row]:
    """What each row would do, and whether the user has to say so."""
    known, seen, judged = _Index(), _Index(), []
    for asset in assets:
        known.add({"asset_id": asset["asset_id"], "name": asset["name"], "revision": asset["revision"]},
                  {name: asset[name] for name in ("asset_tag", "mgmt_ip", "name")}, endpoints.get(asset["asset_id"], []))
    for row in rows:
        item: Row = {"row_no": row["row_no"], "name": row["fields"].get("name", ""), "mgmt_ip": row["fields"].get("mgmt_ip", ""), "status": "new",
                     "level": "none", "matches": [], "duplicate_of_row": None, "suggested_action": "create", "decision_required": False,
                     "credential_slots": row["slots"], "errors": row["errors"]}
        judged.append(item)
        if row["errors"]:
            item.update(status="error", suggested_action="skip")
            continue
        level, earlier = seen.find(row)
        if earlier:
            item.update(status="conflict", level=level, duplicate_of_row=earlier[0]["row_no"], suggested_action="skip", decision_required=True)
            item["matches"] = known.find(row)[1]
        else:
            level, matches = known.find(row)
            if matches:
                sure = len(matches) == 1 and level != "same_name" and matches[0]["name"] == item["name"]
                item.update(status="conflict", level=level, matches=matches, decision_required=not sure,
                            suggested_action="skip" if level == "same_name" else "update")
        seen.add({"row_no": row["row_no"]}, row["fields"], row["endpoints"])
    return judged


class LedgerImports:
    def __init__(self, ledger: LedgerService) -> None:
        self.ledger = ledger

    # ---- host ----------------------------------------------------------------
    def _host(self, action: str, body: Row) -> Row:
        from app.core.ledger_service import LedgerError

        try:
            return self.ledger.host.call(action, body)
        except HostError as error:
            status = 404 if error.code == "IMPORT_NOT_FOUND" else error.http_status
            raise LedgerError(status, error.code, "导入文件已过期，请重新选择文件。" if status == 404 else error.message) from None

    def _rows(self, import_id: str) -> tuple[str, list[Row]]:
        from app.core.ledger_service import LedgerError

        rows: list[Any] = []
        while True:
            answer = self._host("rows", {"import_id": import_id, "offset": len(rows), "limit": ROWS_AT_ONCE})
            part, total = answer.get("rows"), answer.get("total")
            if not isinstance(part, list) or type(total) is not int:
                raise LedgerError(502, "HOST_CONTRACT_VIOLATION", "登录会话组件的回复格式不正确，请确认各组件版本一致。")
            if total > MAX_ROWS:
                raise LedgerError(413, "IMPORT_TOO_LARGE", f"一次最多导入 {MAX_ROWS} 行，请拆分文件。")
            rows += part
            if len(rows) >= total or not part:
                break
        if len(rows) != total:
            raise LedgerError(502, "HOST_CONTRACT_VIOLATION", "登录会话组件没有给出全部行，请重新选择文件。")
        cleaned = [_clean(row, number) for number, row in enumerate(rows, 1)]
        if len({row["row_no"] for row in cleaned}) != len(cleaned):
            raise LedgerError(502, "HOST_CONTRACT_VIOLATION", "登录会话组件给出的行号有重复。")
        return str(answer.get("filename") or "")[:255], cleaned

    # ---- precheck ------------------------------------------------------------
    def _judged(self, rows: list[Row]) -> tuple[list[Row], str]:
        with self.ledger.db.read() as connection:
            assets = connection.execute("SELECT * FROM asset WHERE archived = 0 ORDER BY rowid").fetchall()
            judged = judge(rows, assets, self.ledger.endpoints_of(connection))
        content = [{**row, "endpoints": [{**endpoint, "endpoint_id": ""} for endpoint in row["endpoints"]]} for row in rows]
        return judged, _hash([content, judged])

    def precheck(self, import_id: str) -> Row:
        self.ledger.ready()
        self.ledger.settle_host()
        filename, rows = self._rows(import_id)
        judged, seal = self._judged(rows)
        return {"import_id": import_id, "filename": filename, "total": len(rows), "rows": judged, "precheck_digest": seal,
                "counts": {status: sum(item["status"] == status for item in judged) for status in ("new", "conflict", "error")},
                "pending_operations": self.ledger.pending_operations()}

    # ---- commit --------------------------------------------------------------
    def commit(self, import_id: str, body: Row) -> Row:
        from app.core.ledger_service import LedgerError

        ledger = self.ledger
        ledger.ready()
        require_none_held("import")
        key, seal, decisions = body.get("idempotency_key"), body.get("precheck_digest"), body.get("decisions")
        if not isinstance(key, str) or not 0 < len(key) <= _MAX_KEY or not isinstance(seal, str) or not isinstance(decisions, list):
            raise LedgerError(400, "INVALID_INPUT", "导入请求不完整，请重新预检。")
        request = _hash([import_id, seal, decisions, bool(body.get("create_monitors"))])
        ledger.settle_host()
        if (earlier := self._earlier(key, request)) is not None:
            return earlier
        filename, rows = self._rows(import_id)
        with ledger.targets_edit_lock:
            before = ledger.targets()
            plan, after = self._plan(rows, seal, decisions, bool(body.get("create_monitors")), before, filename)
            if (earlier := self._earlier(key, request)) is not None:
                return earlier
            plan = {"key": key, "request": request, **plan}
            try:
                # Before anything is in the log: whoever restores this backup must not get the import back at the next start.
                ledger_backup.create_backup(ledger.db, ledger_backup.IMPORT, ledger.logger)
            except ledger_backup.BackupError as error:
                raise LedgerError(507, "LEDGER_BACKUP_FAILED", f"{error}没有导入任何内容。") from None
            op_id = ledger.begin("import", plan)
        try:
            if plan["host"]:
                self._host("stage", {"op_id": op_id, "import_id": import_id, "items": plan["host"]})
                ledger._reached("stage_sent")
                ledger.set_state(op_id, "staged")
        except BaseException:
            ledger.undo(op_id, plan)
            self._settle_quietly()
            raise
        writing = False
        try:
            with ledger.targets_edit_lock:
                now = ledger.targets()
                # Nothing was locked while the host was asked.
                if now != before or self._judged(rows)[1] != seal:
                    raise self._stale()
                writing = True  # from here on it undoes itself, or leaves it to the next start
                ledger.write_both(op_id, plan, before, after)
        except BaseException:
            if not writing:
                ledger.undo(op_id, plan)
            self._settle_quietly()
            raise
        result = plan["result"]
        if plan["host"]:
            try:
                ledger.finish_at_host(op_id, plan, "ledger_written")
                return {**result, "credentials": "active"}
            except HostError as error:
                ledger.logger.warning("导入已完成，但登录会话组件尚未启用凭据（%s），稍后重试", error.code)
                return {**result, "credentials": "pending"}
        ledger.set_state(op_id, "done", {"key": key, "request": request, "result": result})
        return result

    @staticmethod
    def _stale() -> Exception:
        from app.core.ledger_service import LedgerError

        return LedgerError(409, "PRECHECK_STALE", "预检之后台账或文件有变化，请重新预检后再提交。没有导入任何内容。")

    def _settle_quietly(self) -> None:
        try:
            self.ledger.settle_host()
        except Exception:
            self.ledger.logger.exception("登录会话组件的收尾未完成，稍后重试")

    def _earlier(self, key: str, request: str) -> Row | None:
        """The answer to the same request, if it came before. One that was undone does not count."""
        from app.core.ledger_service import LedgerError

        with self.ledger.db.read() as connection:
            row = connection.execute(
                """SELECT state, plan_json FROM op_log WHERE kind = 'import' AND state NOT IN ('rolled_back', 'discarding')
                AND json_extract(plan_json, '$.key') = ? ORDER BY rowid DESC LIMIT 1""", (key,)).fetchone()
        if row is None:
            return None
        plan = json.loads(row["plan_json"])
        if plan["request"] != request:
            raise LedgerError(409, "IDEMPOTENCY_KEY_REUSED", "这个提交编号已用于另一次导入，请重新预检。")
        if row["state"] not in ("ledger_written", "activated", "done"):
            raise LedgerError(409, "OPERATION_IN_PROGRESS", "这次导入正在进行或等待人工核对，请稍后刷新。")
        return plan["result"]

    def _decided(self, judged: list[Row], decisions: list[Any]) -> dict[int, tuple[str, str]]:
        """Action and asset for each row."""
        from app.core.ledger_service import LedgerError

        wrong = LedgerError(400, "INVALID_DECISION", "导入的处理方式与预检结果不符，请重新预检。")
        chosen: dict[Any, Row] = {}
        for decision in decisions:
            if not isinstance(decision, dict) or decision.get("action") not in ACTIONS or decision.get("row_no") in chosen:
                raise wrong
            chosen[decision["row_no"]] = decision
        if set(chosen) - {item["row_no"] for item in judged}:
            raise wrong
        if missing := [item["row_no"] for item in judged if item["decision_required"] and item["row_no"] not in chosen]:
            raise LedgerError(409, "DECISION_REQUIRED", "有与现有资产冲突的行还没有选择处理方式。", rows=missing)
        found, used = {}, set()
        for item in judged:
            decision = chosen.get(item["row_no"], {"action": item["suggested_action"]})
            action, matches = decision["action"], [match["asset_id"] for match in item["matches"]]
            asset_id = str(decision.get("asset_id") or (matches[0] if len(matches) == 1 else "")) if action == "update" else ""
            if item["status"] == "error" and action != "skip" or action == "update" and (asset_id not in matches or asset_id in used):
                raise wrong
            used.add(asset_id or None)
            found[item["row_no"]] = action, asset_id
        return found

    def _plan(self, rows: list[Row], seal: str, decisions: list[Any], monitors: bool, before: list[Row], filename: str) -> tuple[Row, list[Row] | None]:
        """All that will be written, worked out before anything is."""
        from app.core.ledger_service import LedgerError, now_text

        ledger = self.ledger
        judged, actual = self._judged(rows)
        if actual != seal:
            raise self._stale()
        decided = self._decided(judged, decisions)
        with ledger.db.read() as connection:
            assets = {row["asset_id"]: row for row in connection.execute("SELECT * FROM asset")}
            endpoints = ledger.endpoints_of(connection)
        items, done, credentials, present, fields = [], [], [], [], {}
        after, conflicts, unmonitored = before, [], []
        for row in rows:
            action, asset_id = decided[row["row_no"]]
            item: Row = {"fields": dict(row["fields"])}
            if action == "create":
                asset_id = item["asset_id"] = new_id()
                item["endpoints"] = row["endpoints"]
                if monitors:
                    try:
                        target = ledger.new_target({}, asset_id, item["fields"], after)
                    except LedgerError:  # no address, or the name is taken: the asset comes in without
                        unmonitored.append(row["row_no"])
                    else:
                        after = [*after, target]
                        present.append(target["check_id"])
                        item.update(check_id=target["check_id"], digest=digest(target))
            elif action == "update":
                item["asset_id"], own = asset_id, [dict(endpoint) for endpoint in endpoints.get(asset_id, [])]
                doors = {same_door(endpoint) for endpoint in own}
                if added := [endpoint for endpoint in row["endpoints"] if same_door(endpoint) not in doors]:
                    item["endpoints"] = [{**endpoint, "sort_order": order, "is_primary": int(endpoint["is_primary"] if order < len(own) else not own and order == 0)}
                                         for order, endpoint in enumerate([*own, *added])]
                try:
                    changed, planned = ledger.write_back(item, assets[asset_id], after)
                except LedgerError:
                    conflicts.append(row["row_no"])
                    continue
                after = after if changed is None else changed
                fields.update(planned)
            done.append({"row_no": row["row_no"], "action": action, "asset_id": asset_id or None})
            if action != "skip":
                items.append(item)
                if row["slots"]:
                    credentials.append({"row_no": row["row_no"], "asset_id": asset_id})
        if conflicts:
            raise LedgerError(409, "SYNC_CONFLICT", "有资产与监控目标不一致，请先在台账中处理，或跳过这些行。", rows=conflicts)
        errors = sum(item["status"] == "error" for item in judged)
        counts = {action: sum(item["action"] == action for item in done) for action in ACTIONS}
        batch = {"batch_id": new_id(), "filename": filename, "total_rows": len(rows), "created_count": counts["create"], "updated_count": counts["update"],
                 "skipped_count": counts["skip"] - errors, "error_count": errors, "created_at": now_text()}
        result = {"batch_id": batch["batch_id"], "created": counts["create"], "updated": counts["update"], "skipped": batch["skipped_count"], "errors": errors,
                  "monitors_created": len(present), "not_monitored_rows": unmonitored, "credentials": "pending" if credentials else "none", "items": done}
        return {"monitor": {"present": present, "fields": fields}, "assets": items, "batch": batch, "host": credentials, "result": result}, \
            after if after is not before else None
