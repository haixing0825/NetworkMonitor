"""The asset ledger: what there is, how one logs in, and how it stays in step with the monitoring (V4.4).

targets.json stays the truth for monitoring, data/ledger.db is the truth for assets. They share four fields
(``LEDGER_FIELDS``). A change of these in the ledger is written to targets.json in one save; a change on the
target pages is followed. If they differ at the start, something else (V4.3, an editor) changed targets.json:
that is a conflict which the user decides, and nothing is overwritten until then.

A change of several files goes by the steps of ``op_log``, so that a killed program can finish or undo it:

    prepared -> staged (credentials at the host) -> monitor_written -> ledger_written -> activated -> done

At the next start it is looked up in targets.json whether step 3 was reached: if so, the ledger follows, if not,
all is undone; if only a part is there, someone else changed it, and the user is told (``conflict``). The same
goes for an operation whose last step the host refuses for good.
Locks: see ``app.utils.lock_order``. The host is called without any.
"""
from __future__ import annotations

import base64
import binascii
import json
import logging
import re
import sqlite3
import threading
from collections.abc import Callable
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

from app.core.assets import warranty_days_left
from app.core.identity import LEDGER_FIELDS, new_id
from app.core.ledger_model import (
    InputError,
    clean_asset,
    clean_endpoints,
    derived,
    digest,
    endpoint_url,
    four_fields,
    infer_endpoints,
)
from app.core.session_host_client import HostError, SessionHostClient
from app.core.target_schema import DEFAULT_GROUP, normalize_target, validate_target
from app.utils import ledger_backup
from app.utils.address import has_login
from app.utils.ledger_db import LEDGER_NAME, LedgerDatabase, LedgerUnavailable
from app.utils.lock_order import LEDGER_DB, TARGETS_EDIT, OrderedLock, require_not_held
from app.utils.redaction import redact_text, safe_address

Row = dict[str, Any]
ASSET_COLUMNS = ("name", "group_name", "device_type", "mgmt_ip", *LEDGER_FIELDS, "notes", "frequent", "archived")
ENDPOINT_COLUMNS = ("endpoint_id", "label", "kind", "scheme", "host", "port", "path", "username_hint", "is_primary", "allow_http_autofill",
                    "adapter_id", "sort_order", "auto_submit")
MAX_PAGE, DEFAULT_PAGE = 1000, 100
UNDECIDED = ("prepared", "staged", "monitor_written")
AT_HOST = ("ledger_written", "discarding")  # what is left to do at the host
CONFLICT_ACTIONS = ("use_ledger", "use_monitor")
TARGET_FIELDS = frozenset(normalize_target({}))
KEEP_LOG_DAYS = 30
MAX_GROUP_ASSETS = 1000
MAX_ROUND_GROUPS = 100


def _adapters() -> Any:
    """The rules for templates of login pages are the session host's, and are not said twice. They are plain checks: nothing of
    the vault comes with them. A build without the host has no templates."""
    try:
        from app.session_host import autofill_policy
    except ImportError:
        raise LedgerError(503, "HOST_NOT_AVAILABLE", "此安装不包含登录会话组件，登录模板不可用。") from None
    return autofill_policy


def _only(body: Row, *names: str) -> None:
    if set(body) - set(names):
        raise LedgerError(400, "INVALID_INPUT", "请求中有不支持的字段。")


def _asset_ids(value: Any) -> list[str]:
    if not isinstance(value, list) or len(value) > MAX_GROUP_ASSETS or not all(isinstance(item, str) and 0 < len(item) <= 80 for item in value):
        raise LedgerError(400, "INVALID_INPUT", f"资产列表格式不正确，或超过 {MAX_GROUP_ASSETS} 个。")
    return list(dict.fromkeys(value))


class LedgerError(Exception):
    """``message`` can be shown; ``extra`` goes with it."""

    def __init__(self, status: int, code: str, message: str, **extra: Any) -> None:
        super().__init__(message)
        self.status, self.code, self.message, self.extra = status, code, message, extra


def now_text() -> str:
    return datetime.now().isoformat(timespec="seconds")


def not_found() -> LedgerError:
    return LedgerError(404, "ASSET_NOT_FOUND", "资产不存在或已被删除，请刷新后重试。")


def _groups(targets: list[Row]) -> dict[str, list[Row]]:
    found: dict[str, list[Row]] = {}
    for target in targets:
        if target.get("asset_id"):
            found.setdefault(str(target["asset_id"]), []).append(target)
    return found


def _linked(asset: Any, checks: list[Row] | None) -> Row | None:
    """Of the checks of an asset, the one it is compared with: wherever a conflict is shown, seen, decided or followed, it
    must be this one. The first, if the linked one is gone; None: the asset is not monitored."""
    if not checks:
        return None
    return next((check for check in checks if str(check.get("check_id") or "") == asset["monitor_check_id"]), checks[0])


class LedgerService:
    def __init__(self, root: Path, logger: logging.Logger, host: SessionHostClient | None = None) -> None:
        from app.core.ledger_import import LedgerImports

        self.db = LedgerDatabase(root / "data" / LEDGER_NAME)
        self.logger = logger
        self.host = host or SessionHostClient()
        self.runtime: Any = None
        self.targets_edit_lock = OrderedLock(TARGETS_EDIT)  # L1, shared with every page that rewrites the targets
        self.problem = "台账尚未就绪。"
        self.imports = LedgerImports(self)
        self._own = threading.local()  # set while this service itself saves the targets

    # ------------------------------------------------------------------ start
    def start(self, targets: list[Row], known_assets: Callable[[], list[Row]]) -> None:
        """Before the monitoring runs. Never raises: without the ledger the monitoring goes on."""
        try:
            self.db.initialize(
                now_text(), lambda: ledger_backup.create_backup(self.db, ledger_backup.UPGRADE, self.logger), self.logger)
            self._recover(targets)
            self._sync(targets, known_assets())
            self.problem = ""
        except (LedgerUnavailable, ledger_backup.BackupError) as error:
            self.problem = str(error)
            self.logger.error("%s", error)
            return
        except Exception:
            self.problem = "台账启动失败，台账功能已停用，监控不受影响。详情见日志。"
            self.logger.exception("台账启动失败")
            return
        ledger_backup.daily_backup(self.db, self.logger)

    def attach(self, runtime: Any) -> None:
        self.runtime = runtime
        runtime.ledger = self
        runtime.on_targets_saved = self.targets_saved

    def ready(self) -> None:
        if self.problem:
            raise LedgerError(503, "LEDGER_UNAVAILABLE", self.problem)

    def targets(self) -> list[Row]:
        """Of the runtime (L3), so never within a ledger transaction."""
        require_not_held(LEDGER_DB, "targets read")
        return self.runtime.get_state_snapshot()["targets"]

    # ------------------------------------------------------------------ in step with the targets
    def _insert_from(self, connection: sqlite3.Connection, asset_id: str, checks: list[Row]) -> None:
        first = checks[0]
        self._insert(connection, asset_id, {**derived(first), **four_fields(first)}, infer_endpoints(checks),
                     str(first.get("check_id") or ""), digest(first))

    def _sync(self, targets: list[Row], known_assets: list[Row]) -> None:
        """New devices come in, and links are corrected; the same again changes nothing. No field of an asset that
        is there already is changed."""
        own, now = _groups(targets), now_text()
        with self.db.write() as connection:
            present = {row["asset_id"]: row for row in connection.execute("SELECT * FROM asset")}
            for asset_id, checks in own.items():
                if (asset := present.get(asset_id)) is None:
                    self._insert_from(connection, asset_id, checks)
                    continue
                primary = _linked(asset, checks)
                link = str(primary.get("check_id") or "")
                same = digest(primary) if digest(primary) == digest(dict(asset)) else asset["sync_digest"]
                if (link, same) != (asset["monitor_check_id"], asset["sync_digest"]):
                    connection.execute("UPDATE asset SET monitor_check_id = ?, sync_digest = ? WHERE asset_id = ?", (link, same, asset_id))
            for asset_id, asset in present.items():
                if asset["monitor_check_id"] and asset_id not in own:
                    connection.execute("UPDATE asset SET monitor_check_id = '' WHERE asset_id = ?", (asset_id,))
            for known in known_assets:  # devices that were removed or replaced before there was a ledger
                if known.get("retired_at") and known["asset_id"] not in present and known["asset_id"] not in own:
                    self._insert(connection, known["asset_id"], {**derived(known), **four_fields(known), "archived": 1}, [], "", "",
                                 str(known.get("created_at") or now))

    def targets_saved(self, before: list[Row], after: list[Row]) -> None:
        """After any save of the targets, outside the lock of the runtime. What was the same on both sides follows."""
        if getattr(self._own, "saving", False) or self.problem:
            return
        try:
            old, new = _groups(before), _groups(after)
            changed = {asset_id for asset_id in old.keys() | new.keys() if old.get(asset_id) != new.get(asset_id)}
            if not changed:
                return
            with self.db.write() as connection:
                for asset_id in changed:
                    asset = connection.execute("SELECT * FROM asset WHERE asset_id = ?", (asset_id,)).fetchone()
                    checks, earlier = new.get(asset_id), old.get(asset_id)
                    if asset is None:
                        if checks:
                            self._insert_from(connection, asset_id, checks)
                        continue
                    if not checks:
                        connection.execute("UPDATE asset SET monitor_check_id = '' WHERE asset_id = ?", (asset_id,))
                        continue
                    primary, previous = _linked(asset, checks), _linked(asset, earlier)
                    values: Row = {"monitor_check_id": str(primary.get("check_id") or "")}
                    if digest(primary) == digest(dict(asset)):
                        values["sync_digest"] = digest(dict(asset))
                    elif previous is None or digest(previous) == asset["sync_digest"]:
                        # Only what changed: the rest is the same, or was left different by ``acknowledge_conflicts``.
                        was = four_fields(previous) if previous else {}
                        values.update({name: value for name, value in four_fields(primary).items() if was.get(name) != value}, sync_digest=digest(primary))
                    if previous:
                        was, now = derived(previous), derived(primary)
                        values.update({name: now[name] for name in was if was[name] != now[name] and asset[name] == was[name]})
                    self._update(connection, asset, values)
        except Exception:
            self.logger.exception("台账未能跟随监控目标的修改，下次启动时重新核对")

    def _save_targets(self, targets: list[Row], settings: Row | None = None) -> None:
        """The only place that changes targets.json for the ledger; L1 is held, L2 is not."""
        require_not_held(LEDGER_DB, "targets save")
        self._own.saving = True
        try:
            if settings is None:
                self.runtime.update_targets(targets)
            else:
                self.runtime.save_targets_and_settings(targets, settings)
        finally:
            self._own.saving = False

    # ------------------------------------------------------------------ rows
    def _insert(self, connection: sqlite3.Connection, asset_id: str, fields: Row, endpoints: list[Row], check_id: str, synced: str,
                created: str = "") -> None:
        now = now_text()
        row = {"asset_id": asset_id, **{name: fields[name] for name in ASSET_COLUMNS if name in fields}, "monitor_check_id": check_id,
               "sync_digest": synced, "created_at": created or now, "updated_at": now}
        connection.execute(f"INSERT INTO asset ({', '.join(row)}) VALUES ({', '.join('?' * len(row))})", list(row.values()))
        self._set_endpoints(connection, asset_id, endpoints)

    @staticmethod
    def _update(connection: sqlite3.Connection, asset: Any, values: Row) -> None:
        """A new revision, if anything that is shown changes."""
        values = {name: value for name, value in values.items() if asset[name] != value}
        if not values:
            return
        if set(values) - {"sync_digest"}:
            values = {**values, "revision": asset["revision"] + 1, "updated_at": now_text()}
        connection.execute(f"UPDATE asset SET {', '.join(f'{name} = ?' for name in values)} WHERE asset_id = ?",
                           [*values.values(), asset["asset_id"]])

    @staticmethod
    def _set_endpoints(connection: sqlite3.Connection, asset_id: str, endpoints: list[Row]) -> None:
        now = now_text()
        created = dict(connection.execute("SELECT endpoint_id, created_at FROM login_endpoint WHERE asset_id = ?", (asset_id,)).fetchall())
        connection.execute("DELETE FROM login_endpoint WHERE asset_id = ?", (asset_id,))
        connection.executemany(
            f"INSERT INTO login_endpoint (asset_id, {', '.join(ENDPOINT_COLUMNS)}, created_at, updated_at) VALUES (?{', ?' * (len(ENDPOINT_COLUMNS) + 2)})",
            [(asset_id, *({"auto_submit": 0, **endpoint}[name] for name in ENDPOINT_COLUMNS), created.get(endpoint["endpoint_id"], now), now) for endpoint in endpoints])

    def _apply(self, connection: sqlite3.Connection, plan: Row) -> None:
        """The ledger's part of an operation; also from the log, after a crash."""
        for item in plan["assets"]:
            asset = connection.execute("SELECT * FROM asset WHERE asset_id = ?", (item["asset_id"],)).fetchone()
            if asset is None:
                self._insert(connection, item["asset_id"], item["fields"], item.get("endpoints") or [], item.get("check_id", ""), item.get("digest", ""))
                continue
            values = dict(item["fields"])
            if "digest" in item:
                values["sync_digest"] = item["digest"]
            if "check_id" in item:
                values["monitor_check_id"] = item["check_id"]
            if item.get("endpoints") is not None:
                self._set_endpoints(connection, item["asset_id"], item["endpoints"])
                connection.execute("UPDATE asset SET updated_at = ?, revision = revision + 1 WHERE asset_id = ?", (now_text(), item["asset_id"]))
                asset = connection.execute("SELECT * FROM asset WHERE asset_id = ?", (item["asset_id"],)).fetchone()
            self._update(connection, asset, values)
        if batch := plan.get("batch"):
            connection.execute(f"INSERT INTO import_batch ({', '.join(batch)}) VALUES ({', '.join('?' * len(batch))})", list(batch.values()))

    # ------------------------------------------------------------------ operations
    def _reached(self, state: str) -> None:
        """For the tests, which kill the program here."""

    def begin(self, kind: str, plan: Row) -> str:
        op_id, now = new_id(), now_text()
        with self.db.write() as connection:
            connection.execute("INSERT INTO op_log VALUES (?, ?, 'prepared', ?, ?, ?)", (op_id, kind, json.dumps(plan, ensure_ascii=False), now, now))
        self._reached("prepared")
        return op_id

    def set_state(self, op_id: str, state: str, plan: Row | None = None) -> None:
        with self.db.write() as connection:
            self._mark(connection, op_id, state, plan)
        self._reached(state)

    @staticmethod
    def _mark(connection: sqlite3.Connection, op_id: str, state: str, plan: Row | None = None) -> None:
        connection.execute("UPDATE op_log SET state = ?, updated_at = ? WHERE op_id = ?", (state, now_text(), op_id))
        if plan is not None:
            connection.execute("UPDATE op_log SET plan_json = ? WHERE op_id = ?", (json.dumps(plan, ensure_ascii=False), op_id))

    def undo(self, op_id: str, plan: Row) -> None:
        """Nothing but the log was written (and perhaps the host)."""
        try:
            self.set_state(op_id, "discarding" if plan.get("host") else "rolled_back")
        except sqlite3.Error:
            self.logger.exception("台账操作未能标记为撤销，下次启动时处理")

    def write_both(self, op_id: str, plan: Row, before: list[Row], after: list[Row] | None, settings: Row | None = None,
                   settings_before: Row | None = None) -> None:
        """Steps 3 and 4, with L1 held. If one cannot be done, neither is."""
        if after is not None:
            try:
                self._save_targets(after, settings)
            except BaseException:
                self.undo(op_id, plan)
                raise
            self._reached("monitor_saved")
        try:
            if after is not None:
                self.set_state(op_id, "monitor_written")
            with self.db.write() as connection:
                self._apply(connection, plan)
                self._mark(connection, op_id, "ledger_written")
        except BaseException:
            if after is not None:
                try:
                    self._save_targets(before, settings_before)
                except Exception:
                    self.logger.exception("台账写入失败，且监控目标未能还原，下次启动时处理")
                    raise
            self.undo(op_id, plan)
            raise
        self._reached("ledger_written")

    def _recover(self, targets: list[Row]) -> None:
        """After a crash: finish or undo what was begun. Changes the ledger only."""
        with self.db.write() as connection:
            connection.execute("DELETE FROM op_log WHERE state IN ('done', 'rolled_back') AND updated_at < ?",
                               ((datetime.now() - timedelta(days=KEEP_LOG_DAYS)).isoformat(timespec="seconds"),))
        with self.db.read() as connection:
            rows = connection.execute(
                f"SELECT * FROM op_log WHERE state IN ({', '.join('?' * len(UNDECIDED))}) OR state IN ('ledger_written', 'activated') ORDER BY rowid", UNDECIDED).fetchall()
        for row in rows:
            plan, op_id = json.loads(row["plan_json"]), row["op_id"]
            if row["state"] in ("ledger_written", "activated"):
                if row["state"] == "activated" or not plan.get("host"):
                    self.set_state(op_id, "done")
                continue
            there = self._found(plan["monitor"], targets)
            if there and all(there):
                with self.db.write() as connection:
                    self._apply(connection, plan)
                    self._mark(connection, op_id, "ledger_written" if plan.get("host") else "done")
                self.logger.warning("上次未完成的台账操作已补完（%s）", row["kind"])
            elif any(there):
                self.set_state(op_id, "conflict")
                self.logger.error("上次未完成的台账操作与监控目标只有部分一致，需要人工核对（%s）", row["kind"])
            else:
                self.undo(op_id, plan)
                self.logger.warning("上次未完成的台账操作已撤销（%s）", row["kind"])

    @staticmethod
    def _found(planned: Row, targets: list[Row]) -> list[bool]:
        """For each thing that step 3 was to change: is it as planned?"""
        ids, own = {str(target.get("check_id") or "") for target in targets}, _groups(targets)
        return [*(check in ids for check in planned.get("present", [])), *(check not in ids for check in planned.get("absent", [])),
                *(all(four_fields(check)[name] == value for check in own.get(asset_id, [{}]) for name, value in fields.items())
                  for asset_id, fields in planned.get("fields", {}).items())]

    def pending_operations(self) -> int:
        with self.db.read() as connection:
            return self._pending(connection)

    @staticmethod
    def _pending(connection: sqlite3.Connection) -> int:
        return connection.execute("SELECT COUNT(*) FROM op_log WHERE state IN (?, ?)", AT_HOST).fetchone()[0]

    def settle_host(self) -> None:
        """What the host could not be told before. Without locks; if the host is not to be had, the next time. What it
        refuses for good is left to the user, and holds up nothing else."""
        with self.db.read() as connection:
            rows = connection.execute("SELECT op_id, state, plan_json FROM op_log WHERE state IN (?, ?) ORDER BY rowid", AT_HOST).fetchall()
        for row in rows:
            plan = json.loads(row["plan_json"])
            if not plan.get("host"):  # is being written right now
                continue
            try:
                self.finish_at_host(row["op_id"], plan, row["state"])
            except HostError as error:
                if error.final:
                    self._refused(row["op_id"], plan, row["state"], error.code)
                    continue
                self.logger.warning("登录会话组件暂时无法完成上次的操作（%s），稍后重试", error.code)
                if error.later:
                    return

    def _refused(self, op_id: str, plan: Row, state: str, code: str) -> None:
        self.logger.error("登录会话组件拒绝了上次的操作（%s），需要人工核对", code)
        # One that was being undone has not happened: without its key the same import can be sent again.
        kept = {name: plan[name] for name in ("key", "request", "result") if name in plan} if state == "ledger_written" else {}
        self.set_state(op_id, "conflict", {**kept, "refused": code, "refused_in": state})

    def finish_at_host(self, op_id: str, plan: Row, state: str) -> None:
        if state == "discarding":
            self.host.call("discard", {"op_id": op_id})
            self.set_state(op_id, "rolled_back")
            return
        self.host.call("activate", {"op_id": op_id})
        self._reached("activate_sent")
        if "result" in plan:
            plan = {"key": plan["key"], "request": plan["request"], "result": {**plan["result"], "credentials": "active"}}
        self.set_state(op_id, "activated", plan)
        self.set_state(op_id, "done")

    # ------------------------------------------------------------------ reading
    def _view(self, asset: Any, endpoints: list[Any], primary: Row | None, live: Row | None, sends: set[str], *, detail: bool = False) -> Row:
        shown = {name: asset[name] for name in ("asset_id", *ASSET_COLUMNS, "revision", "created_at", "updated_at") if name != "notes"}
        shown.update(frequent=bool(asset["frequent"]), archived=bool(asset["archived"]), warranty_days_left=warranty_days_left(asset["warranty_until"]))
        shown["endpoints"] = [
            {**{name: row[name] for name in ENDPOINT_COLUMNS}, "is_primary": bool(row["is_primary"]),
             "allow_http_autofill": bool(row["allow_http_autofill"]), "auto_submit": bool(row["auto_submit"]),
             "auto_submit_eligible": row["endpoint_id"] in sends, "url": endpoint_url(row)} for row in endpoints]
        main = next((row for row in endpoints if row["is_primary"]), None)
        shown["address"] = endpoint_url(main) if main is not None else asset["mgmt_ip"]
        shown["monitor"], shown["conflict"] = None, None
        if primary is not None:
            live, real = live or {}, primary.get("address")
            shown["monitor"] = {
                "check_id": str(primary.get("check_id") or ""), "name": redact_text(str(primary.get("name") or ""), real),
                "address": safe_address(real), "check_type": str(primary.get("check_type") or ""), "enabled": bool(primary.get("enabled", True)),
                "status": str(live.get("status") or "unknown") if primary.get("enabled", True) else "disabled",
                "stale": bool(live.get("stale", True)), "latency": live.get("latency"), "check_time": live.get("check_time"),
                "credential_url": has_login(str(real or ""))}
            if digest(primary) != asset["sync_digest"]:
                there = four_fields(primary)
                shown["conflict"] = {"fields": [
                    {"field": name, "ledger": asset[name], "monitor": there[name]} for name in LEDGER_FIELDS if asset[name] != there[name]]}
        if detail:
            shown["notes"] = asset["notes"]
        return shown

    def _live(self, targets: list[Row]) -> dict[str, Row]:
        database, now, found = self.runtime.database, datetime.now(), {}
        for key, result in database.latest_results(targets).items():
            found[key] = result
        for target in targets:
            key = database.target_key(target)
            result = self.runtime.get_live_result(key) or found.get(key)
            if result is not None:
                found[key] = {**result, "stale": database.is_result_stale(target, str(result.get("check_time") or ""), now)}
        return found

    def _shown(self, assets: list[Any], endpoints: dict[str, list[Any]], *, detail: bool = False) -> list[Row]:
        own = _groups(self.targets())
        primaries = {row["asset_id"]: primary for row in assets if (primary := _linked(row, own.get(row["asset_id"]))) is not None}
        live, key = self._live(list(primaries.values())), self.runtime.database.target_key
        sends = self._auto_submit_eligible([row for own_ones in endpoints.values() for row in own_ones])
        return [self._view(row, endpoints.get(row["asset_id"], []), (primary := primaries.get(row["asset_id"])),
                           live.get(key(primary)) if primary else None, sends, detail=detail) for row in assets]

    @staticmethod
    def endpoints_of(connection: sqlite3.Connection, asset_ids: list[str] | None = None) -> dict[str, list[Any]]:
        """By asset; None: all."""
        where = "" if asset_ids is None else "WHERE asset_id IN (SELECT value FROM json_each(?))"
        found: dict[str, list[Any]] = {}
        for row in connection.execute(f"SELECT * FROM login_endpoint {where} ORDER BY asset_id, sort_order",
                                      () if asset_ids is None else (json.dumps(asset_ids),)):
            found.setdefault(row["asset_id"], []).append(row)
        return found

    def list_assets(self, q: str = "", group: str | None = None, frequent: bool | None = None, cursor: str = "", limit: int = DEFAULT_PAGE,
                    archived: bool | None = False) -> Row:
        self.ready()
        where, values = ["1 = 1"], []
        if archived is not None:
            where, values = ["archived = ?"], [int(archived)]
        if group is not None:
            where.append("group_name = ?")
            values.append("" if group == DEFAULT_GROUP else group)
        if frequent is not None:
            where.append("frequent = ?")
            values.append(int(frequent))
        if q.strip():
            text = "%" + "".join(f"\\{c}" if c in "%_\\" else c for c in q.strip()) + "%"
            fields = ("name", "group_name", "mgmt_ip", "asset_tag", "location", "owner", "notes")
            where.append("(" + " OR ".join(f"{name} LIKE ? ESCAPE '\\'" for name in fields)
                         + " OR asset_id IN (SELECT asset_id FROM login_endpoint WHERE host LIKE ? ESCAPE '\\' OR label LIKE ? ESCAPE '\\'))")
            values += [text] * (len(fields) + 2)
        limit = max(1, min(MAX_PAGE, limit))
        with self.db.read() as connection:
            total = connection.execute(f"SELECT COUNT(*) FROM asset WHERE {' AND '.join(where)}", values).fetchone()[0]
            if cursor:
                where.append("(name, asset_id) > (?, ?)")
                values += self._cursor(cursor)
            rows = connection.execute(f"SELECT * FROM asset WHERE {' AND '.join(where)} ORDER BY name, asset_id LIMIT ?", [*values, limit + 1]).fetchall()
            more, rows = len(rows) > limit, rows[:limit]
            endpoints = self.endpoints_of(connection, [row["asset_id"] for row in rows])
            groups = [row[0] for row in connection.execute("SELECT DISTINCT group_name FROM asset WHERE archived = 0 AND group_name <> '' ORDER BY group_name")]
            conflicts = connection.execute(
                "SELECT created_at, json_extract(plan_json, '$.refused_in') AS refused_in FROM op_log WHERE state = 'conflict' ORDER BY rowid").fetchall()
        last = json.dumps([rows[-1]["name"], rows[-1]["asset_id"]]) if more else ""
        return {"items": self._shown(rows, endpoints), "total": total, "groups": groups,
                "next_cursor": base64.urlsafe_b64encode(last.encode()).decode().rstrip("=") if more else None,
                "warnings": [f"{row['created_at'].replace('T', ' ')} 的" + (
                    "导入已写入台账，但保险箱拒绝启用其中的登录凭据，请核对相关设备的密码。" if row["refused_in"] == "ledger_written"
                    else "台账操作未能完整恢复，请核对相关资产与监控目标。") for row in conflicts]}

    @staticmethod
    def _cursor(cursor: str) -> list[str]:
        try:
            name, asset_id = json.loads(base64.urlsafe_b64decode(cursor + "=" * (-len(cursor) % 4)))
            if isinstance(name, str) and isinstance(asset_id, str):
                return [name, asset_id]
        except (binascii.Error, ValueError, TypeError):
            pass
        raise LedgerError(400, "BAD_CURSOR", "翻页位置无效，请从第一页重新开始。")

    def _load(self, asset_id: str) -> tuple[Any, list[Any]]:
        with self.db.read() as connection:
            asset = connection.execute("SELECT * FROM asset WHERE asset_id = ?", (asset_id,)).fetchone()
            if asset is None:
                raise not_found()
            return asset, self.endpoints_of(connection, [asset_id]).get(asset_id, [])

    def get_asset(self, asset_id: str) -> Row:
        self.ready()
        asset, endpoints = self._load(asset_id)
        return self._shown([asset], {asset_id: endpoints}, detail=True)[0]

    def find_endpoint(self, endpoint_id: str, asset_id: str | None = None) -> tuple[Row, Row]:
        """The endpoint and its asset, as shown. For the launcher."""
        self.ready()
        with self.db.read() as connection:
            row = connection.execute("SELECT * FROM login_endpoint WHERE endpoint_id = ?", (endpoint_id,)).fetchone()
        if row is None or asset_id is not None and row["asset_id"] != asset_id:
            raise LedgerError(404, "ENDPOINT_NOT_FOUND", "登录入口不存在或已被删除，请刷新后重试。")
        return dict(row), self.get_asset(row["asset_id"])

    # ------------------------------------------------------------------ writing
    def _input(self, check: Callable[..., Any], *values: Any, **options: Any) -> Any:
        try:
            return check(*values, **options)
        except InputError as error:
            raise LedgerError(400, "INVALID_INPUT", str(error)) from None

    def _endpoints_input(self, raw: Any, own: set[str] | frozenset[str] = frozenset()) -> list[Row]:
        """``clean_endpoints``, and ``auto_submit``, which it does not know. ``auto_submit_eligible`` is only shown: a page may send it
        back, and it is not looked at."""
        shown = ("auto_submit", "auto_submit_eligible")
        plain = [{name: value for name, value in item.items() if name not in shown} if isinstance(item, dict) else item for item in raw] if isinstance(raw, list) else raw
        found = self._input(clean_endpoints, plain, own)
        for item, endpoint in zip(raw, found, strict=True):
            if type(wanted := item.get("auto_submit", False)) is not bool:
                raise LedgerError(400, "INVALID_INPUT", "自动提交只能是 true 或 false。")
            endpoint["auto_submit"] = int(wanted)
        return found

    def create_asset(self, body: Row) -> Row:
        self.ready()
        body = dict(body)
        monitor, raw_endpoints = body.pop("monitor", None), body.pop("endpoints", None)
        fields = self._input(clean_asset, body)
        endpoints = self._endpoints_input(raw_endpoints or [])
        asset_id, item = new_id(), {"fields": fields, "endpoints": endpoints}
        with self.targets_edit_lock:
            before = self.targets()
            target = self.new_target(monitor, asset_id, fields, before) if monitor else None
            if target is not None:
                item.update(check_id=target["check_id"], digest=digest(target))
            plan = {"monitor": {"present": [target["check_id"]] if target else []}, "assets": [{"asset_id": asset_id, **item}]}
            op_id = self.begin("asset_create", plan)
            self.write_both(op_id, plan, before, [*before, target] if target else None)
            self.set_state(op_id, "done", {})
        return self.get_asset(asset_id)

    def new_target(self, monitor: Any, asset_id: str, fields: Row, targets: list[Row]) -> Row:
        """A monitoring target for a new asset. ``monitor``: what the target form would send."""
        if not isinstance(monitor, dict):
            raise LedgerError(400, "INVALID_INPUT", "监控目标格式不正确。")
        draft = {"name": fields["name"], "address": fields.get("mgmt_ip", ""), "check_type": "ping", "group": fields.get("group_name", ""),
                 "device_role": fields.get("device_type", "other"), **{name: value for name, value in monitor.items() if name in TARGET_FIELDS},
                 **{name: fields.get(name, "") for name in LEDGER_FIELDS}, "asset_id": asset_id, "check_id": new_id()}
        try:
            return validate_target(draft, existing_names={str(target.get("name", "")) for target in targets})
        except ValueError as error:
            raise LedgerError(400, "INVALID_MONITOR", str(error)) from None

    def update_asset(self, asset_id: str, body: Row) -> Row:
        """``revision``: of the asset that the page shows. ``conflict_action``: what to do about a conflict."""
        self.ready()
        body = dict(body)
        revision, action, raw_endpoints = body.pop("revision", None), body.pop("conflict_action", None), body.pop("endpoints", None)
        if type(revision) is not int:
            raise LedgerError(400, "REVISION_REQUIRED", "缺少版本号，请刷新后重试。")
        if action not in (None, *CONFLICT_ACTIONS):
            raise LedgerError(400, "INVALID_INPUT", "不支持的冲突处理方式。")
        changes = self._input(clean_asset, {name: value for name, value in body.items() if name != "asset_id"}, partial=True)
        with self.targets_edit_lock:
            asset, own = self._load(asset_id)
            if asset["revision"] != revision:
                raise LedgerError(409, "REVISION_CONFLICT", "这个资产刚被修改过，请刷新后重试。", revision=asset["revision"])
            item: Row = {"asset_id": asset_id, "fields": changes}
            if raw_endpoints is not None:
                item["endpoints"] = self._endpoints_input(raw_endpoints, {row["endpoint_id"] for row in own})
            before = self.targets()
            after, planned = self.write_back(item, asset, before, action)
            plan = {"monitor": {"fields": planned}, "assets": [item]}
            if after is None:
                with self.db.write() as connection:
                    self._apply(connection, plan)
            else:
                op_id = self.begin("asset_update", plan)
                self.write_both(op_id, plan, before, after)
                self.set_state(op_id, "done", {})
        return self.get_asset(asset_id)

    def write_back(self, item: Row, asset: Any, targets: list[Row], action: str | None = None) -> tuple[list[Row] | None, Row]:
        """The targets with the four fields that ``item`` changes (None: no change), and these fields by asset.
        Completes ``item``. Raises for a conflict that nobody decided."""
        asset_id, checks = asset["asset_id"], _groups(targets).get(asset["asset_id"])
        if not checks:
            return None, {}
        primary, changes = _linked(asset, checks), item["fields"]
        there = four_fields(primary)
        four = {name: changes[name] for name in LEDGER_FIELDS if name in changes}
        if digest(primary) != asset["sync_digest"]:
            if action is None:
                if four:
                    raise LedgerError(409, "SYNC_CONFLICT", "资产编号、位置、负责人或维保日期在监控目标中被另外修改过，请先选择以哪一边为准。",
                                      asset_ids=[asset_id])
                return None, {}
            four = {**(there if action == "use_monitor" else {name: asset[name] for name in LEDGER_FIELDS}), **four}
        elif not four:
            return None, {}
        wanted = {**there, **four}  # what was left different by ``acknowledge_conflicts`` stays so
        changes.update(four)
        item["digest"] = digest(wanted)
        if all(four_fields(check) == wanted for check in checks):
            return None, {}
        differs = {name: value for name, value in wanted.items() if any(four_fields(check)[name] != value for check in checks)}
        return [{**target, **wanted} if target.get("asset_id") == asset_id else target for target in targets], {asset_id: differs}

    def delete_asset(self, asset_id: str, *, delete_monitor: bool = False, delete_credentials: bool = False) -> Row:
        """Archived, so that it can come back. Credentials are the host's: the page must ask it itself."""
        from app.web.routers.maintenance import moved_windows

        self.ready()
        with self.targets_edit_lock:
            self._load(asset_id)
            before, after, settings, old_settings = self.targets(), None, None, None
            gone = [target for target in before if target.get("asset_id") == asset_id] if delete_monitor else []
            item: Row = {"asset_id": asset_id, "fields": {"archived": 1}}
            if gone:
                after = [target for target in before if target.get("asset_id") != asset_id]
                item.update(check_id="", digest="")
                old_settings = self.runtime.get_state_snapshot()["settings"]
                for target in gone:
                    settings = moved_windows(settings or old_settings, self.runtime.database.target_key(target), None) or settings
            plan = {"monitor": {"absent": [target["check_id"] for target in gone]}, "assets": [item]}
            op_id = self.begin("asset_delete", plan)
            self.write_both(op_id, plan, before, after, settings, old_settings if settings else None)
            self.set_state(op_id, "done", {})
        return {"asset_id": asset_id, "archived": True, "monitors_deleted": len(gone),
                "credentials": "HOST_ACTION_REQUIRED" if delete_credentials else "KEPT"}

    def acknowledge_conflicts(self, body: Row) -> int:
        """The user has seen that the two sides differ, and leaves it so: neither is changed. The next difference is told again.
        Without ``asset_ids``: all that the list of assets shows."""
        self.ready()
        _only(body, "asset_ids")
        chosen, count = _asset_ids(body["asset_ids"]) if "asset_ids" in body else None, 0
        with self.targets_edit_lock:
            own = _groups(self.targets())
            with self.db.write() as connection:
                for asset in connection.execute("SELECT * FROM asset").fetchall():
                    primary = _linked(asset, own.get(asset["asset_id"]))
                    if primary is None or digest(primary) == asset["sync_digest"] or (asset["archived"] if chosen is None else asset["asset_id"] not in chosen):
                        continue
                    self._update(connection, asset, {"sync_digest": digest(primary)})
                    count += 1
        return count

    # ------------------------------------------------------------------ groups of assets for the daily round
    @staticmethod
    def _round_group(row: Any) -> Row:
        return {"group_id": row["group_id"], "name": row["name"], "asset_ids": json.loads(row["asset_ids_json"]), "created_at": row["created_at"], "updated_at": row["updated_at"]}

    def _round_group_input(self, body: Row) -> Row:
        _only(body, "name", "asset_ids")
        values: Row = {}
        if "name" in body:
            if not isinstance(body["name"], str) or len(body["name"].strip()) > 100:
                raise LedgerError(400, "INVALID_INPUT", "巡检组名称格式不正确，或超过 100 个字符。")
            values["name"] = self._input(clean_asset, {"name": body["name"]})["name"]
        if "asset_ids" in body:
            values["asset_ids_json"] = json.dumps(_asset_ids(body["asset_ids"]))
        return values

    def list_round_groups(self) -> list[Row]:
        self.ready()
        with self.db.read() as connection:
            return [self._round_group(row) for row in connection.execute("SELECT * FROM round_group ORDER BY created_at, rowid")]

    def create_round_group(self, body: Row) -> Row:
        self.ready()
        values, now = self._round_group_input(body), now_text()
        if len(values) != 2:
            raise LedgerError(400, "INVALID_INPUT", "请填写巡检组名称并选择资产。")
        row = {"group_id": new_id(), **values, "created_at": now, "updated_at": now}
        with self.db.write() as connection:
            if connection.execute("SELECT COUNT(*) FROM round_group").fetchone()[0] >= MAX_ROUND_GROUPS:
                raise LedgerError(400, "INVALID_INPUT", f"巡检组最多 {MAX_ROUND_GROUPS} 个，请先删除不用的巡检组。")
            connection.execute("INSERT INTO round_group (group_id, name, asset_ids_json, created_at, updated_at) VALUES (:group_id, :name, :asset_ids_json, :created_at, :updated_at)", row)
        return self._round_group(row)

    def update_round_group(self, group_id: str, body: Row) -> Row:
        self.ready()
        values = self._round_group_input(body)
        if not values:
            raise LedgerError(400, "INVALID_INPUT", "没有要修改的内容。")
        with self.db.write() as connection:
            row = connection.execute("SELECT * FROM round_group WHERE group_id = ?", (group_id,)).fetchone()
            if row is None:
                raise LedgerError(404, "ROUND_GROUP_NOT_FOUND", "巡检组不存在或已被删除，请刷新后重试。")
            changed = {**dict(row), **values, "updated_at": now_text()}
            connection.execute("UPDATE round_group SET name = :name, asset_ids_json = :asset_ids_json, updated_at = :updated_at WHERE group_id = :group_id", changed)
        return self._round_group(changed)

    def delete_round_group(self, group_id: str) -> None:
        self.ready()
        with self.db.write() as connection:
            if not connection.execute("DELETE FROM round_group WHERE group_id = ?", (group_id,)).rowcount:
                raise LedgerError(404, "ROUND_GROUP_NOT_FOUND", "巡检组不存在或已被删除，请刷新后重试。")

    # ------------------------------------------------------------------ templates for login pages
    @staticmethod
    def _adapter_view(row: Any) -> Row:
        """What something else has spoilt is shown empty, so that it can be put right or deleted; the host refuses it."""
        try:
            config = _adapters().validate_adapter_config(json.loads(row["config_json"]))
        except (ValueError, RecursionError):
            config = {}
        return {"adapter_id": row["adapter_id"], "vendor": row["vendor"], "model_pattern": row["model_pattern"], "builtin": False, "config": config, "updated_at": row["updated_at"]}

    def list_adapters(self) -> list[Row]:
        """The built-in ones, or what the user has put in their place, and then the user's own."""
        self.ready()
        with self.db.read() as connection:
            own = {row["adapter_id"]: self._adapter_view(row) for row in connection.execute("SELECT * FROM login_adapter ORDER BY vendor, adapter_id")}
        built_in = {adapter_id: {"adapter_id": adapter_id, "vendor": config["name"], "model_pattern": "", "builtin": True, "config": config, "updated_at": ""}
                    for adapter_id, config in _adapters().BUILTIN_ADAPTERS.items()}
        return list({**built_in, **own}.values())

    def adapter_of(self, endpoint: Row) -> Row:
        """The template for a login endpoint, found as the session host finds it (``BrowserServices``)."""
        found = {item["adapter_id"]: item["config"] for item in self.list_adapters()}
        return found.get(endpoint["adapter_id"] or "", found["generic_password"])

    def _auto_submit_eligible(self, endpoints: list[Any]) -> set[str]:
        """The ids of those whose form the session host would send without a click. It goes by the ledger itself and not by this."""
        wanted = [row for row in endpoints if row["auto_submit"]]
        if not wanted:
            return set()
        try:
            from app.session_host.ledger_view import auto_submit_allowed

            configs = {item["adapter_id"]: item["config"] for item in self.list_adapters()}
        except (ImportError, LedgerError):  # a build without the host
            return set()
        return {row["endpoint_id"] for row in wanted if auto_submit_allowed(row, configs.get(row["adapter_id"] or "", {}))}

    def put_adapter(self, adapter_id: str, body: Row) -> Row:
        self.ready()
        rules, wrong = _adapters(), "INVALID_ADAPTER"
        # At most 64 characters: that is what a login endpoint can name.
        if not re.fullmatch(r"[A-Za-z0-9_.\-]{1,64}", adapter_id):
            raise LedgerError(400, wrong, "模板编号只能包含字母、数字、点、横线和下划线，且不超过 64 个字符。")
        if set(body) != {"vendor", "model_pattern", "config"}:
            raise LedgerError(400, wrong, "请填写厂商、型号匹配规则和模板内容；不支持其他字段。")
        vendor, pattern, config = body["vendor"], body["model_pattern"], body["config"]
        if not isinstance(vendor, str) or not 0 < len(vendor := vendor.strip()) <= 100 or re.search(r"[<>\x00-\x1f\x7f]", vendor):
            raise LedgerError(400, wrong, "厂商名称为空、过长或含有不能使用的字符。")
        try:
            if not isinstance(pattern, str) or len(pattern) > 200 or re.search(r"[\x00-\x1f\x7f]", pattern):
                raise ValueError
            re.compile(pattern)
        except (ValueError, OverflowError, RecursionError, re.error):
            raise LedgerError(400, wrong, "型号匹配规则过长，或不是有效的正则表达式。") from None
        try:
            clean = rules.validate_adapter_config({"id": adapter_id, **config} if isinstance(config, dict) else config)
        except rules.AdapterError as error:
            raise LedgerError(400, wrong, str(error)) from None
        if clean["id"] != adapter_id:
            raise LedgerError(400, wrong, "模板内容中的编号与请求的编号不一致。")
        row = {"adapter_id": adapter_id, "vendor": vendor, "model_pattern": pattern, "config_json": json.dumps(clean, ensure_ascii=False), "updated_at": now_text()}
        with self.db.write() as connection:
            connection.execute("INSERT OR REPLACE INTO login_adapter (adapter_id, vendor, model_pattern, config_json, updated_at) "
                               "VALUES (:adapter_id, :vendor, :model_pattern, :config_json, :updated_at)", row)
        return self._adapter_view(row)

    def delete_adapter(self, adapter_id: str) -> None:
        """One that has taken the place of a built-in one: that one is back."""
        self.ready()
        with self.db.write() as connection:
            if connection.execute("DELETE FROM login_adapter WHERE adapter_id = ?", (adapter_id,)).rowcount:
                return
        if adapter_id in _adapters().BUILTIN_ADAPTERS:
            raise LedgerError(409, "ADAPTER_BUILTIN", "内置登录模板不能删除。")
        raise LedgerError(404, "ADAPTER_NOT_FOUND", "登录模板不存在或已被删除，请刷新后重试。")
