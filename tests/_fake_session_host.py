"""A session host for tests: the real protocol over real HTTP, without a vault. It shows 05 what the daemon expects."""
from __future__ import annotations

import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

from app.core.session_host_protocol import CONTRACT_VERSION, DISCOVERY_FILE, INTERNAL_PREFIX, ProtocolError, UsedNonces, verify_request
from app.utils.private_files import write_private_file


class FakeSessionHost:
    def __init__(self, directory: Path, secret: str = "s" * 40) -> None:
        self.directory, self.secret = directory, secret
        self.rows: dict[str, list[dict[str, Any]]] = {}
        self.ops: dict[str, str] = {}
        self.staged: dict[str, list[dict[str, Any]]] = {}
        self.calls: list[tuple[str, dict[str, Any]]] = []
        self.refuse: set[str] = set()  # actions, answered with ``refusal``
        self.refusal = (423, "VAULT_LOCKED")
        self.refuse_op: dict[str, tuple[int, str]] = {}
        self.on_call = lambda action, body: None
        self.used = UsedNonces()
        host = self

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self) -> None:
                action = self.path.removeprefix(INTERNAL_PREFIX)
                body = self.rfile.read(int(self.headers["Content-Length"]))
                try:
                    verify_request(host.secret, action, body, self.headers, host.used)
                    status, answer = host.answer(action, json.loads(body))
                except ProtocolError:
                    status, answer = 403, {"code": "FORBIDDEN"}
                data = json.dumps(answer).encode()
                self.send_response(status)
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def log_message(self, *_args: Any) -> None:
                pass

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.port = self.server.server_address[1]
        threading.Thread(target=self.server.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True).start()
        write_private_file(directory / DISCOVERY_FILE, json.dumps(
            {"contract_version": CONTRACT_VERSION, "port": self.port, "secret": secret, "pid": 0}))

    def answer(self, action: str, body: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        self.calls.append((action, body))
        self.on_call(action, body)
        status, code = self.refusal if action in self.refuse else self.refuse_op.get(str(body.get("op_id")), (0, ""))
        if status:
            return status, {"code": code}
        if action == "status":
            return 200, {"state": self.ops.get(body["op_id"], "unknown") if body.get("op_id") else "ready"}
        if action == "rows":
            rows = self.rows.get(body["import_id"])
            if rows is None:
                return 404, {"code": "IMPORT_NOT_FOUND"}
            return 200, {"filename": "设备.xlsx", "total": len(rows), "rows": rows[body["offset"]:body["offset"] + body["limit"]]}
        self.ops[body["op_id"]] = {"stage": "staged", "activate": "active", "discard": "discarded"}[action]
        if action == "stage":
            self.staged[body["op_id"]] = body["items"]
        return 200, {"state": self.ops[body["op_id"]]}

    def close(self) -> None:
        self.server.shutdown()
        self.server.server_close()
        (self.directory / DISCOVERY_FILE).unlink(missing_ok=True)
