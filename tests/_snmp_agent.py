"""A small SNMP v1/v2c device on a real UDP port of 127.0.0.1, for tests that must go through pysnmp.

Faking nextCmd/getCmd hides what the library really returns: with such fakes every table walk
passed its tests and failed on every device.

It also is the witness that nothing is ever written: it keeps every request it gets, and a test that
sent it a SET, or anything else that is not a read, fails when the agent is closed.
"""
from __future__ import annotations

import contextlib
import socket
import threading
from bisect import bisect_right
from typing import Any

from pyasn1.codec.ber import decoder, encoder
from pyasn1.error import PyAsn1Error
from pysnmp.proto import api

_PROTO = api.protoModules[api.protoVersion2c]


def integer(value: int) -> Any:
    return _PROTO.Integer(value)


def text(value: str | bytes) -> Any:
    return _PROTO.OctetString(value)


def gauge(value: int) -> Any:
    return _PROTO.Gauge32(value)


def counter(value: int) -> Any:
    return _PROTO.Counter32(value)


def counter64(value: int) -> Any:
    return _PROTO.Counter64(value)


def ticks(value: int) -> Any:
    return _PROTO.TimeTicks(value)


def oid(value: str) -> Any:
    return _PROTO.ObjectIdentifier(value)


_READS = (("GET", _PROTO.GetRequestPDU), ("GETNEXT", _PROTO.GetNextRequestPDU), ("GETBULK", _PROTO.GetBulkRequestPDU))
_OTHERS = (("SET", _PROTO.SetRequestPDU), ("INFORM", _PROTO.InformRequestPDU), ("TRAP", _PROTO.TrapPDU),
           ("RESPONSE", _PROTO.ResponsePDU), ("REPORT", _PROTO.ReportPDU))
AUTHORIZATION_ERROR = 16


class Device:
    """The values of a device, how it answers, and what it was asked."""

    def __init__(self, values: dict[str, Any], *, bulk: str = "yes", denied: tuple[str, ...] = ()) -> None:
        """bulk: "yes", "error" (refused) or "silent"; denied: subtrees that this account may not read."""
        self.bulk = bulk
        self.denied = tuple(tuple(int(part) for part in base.split(".")) for base in denied)
        self.values = {tuple(int(part) for part in key.split(".")): value for key, value in values.items()}
        self.order = sorted(self.values)
        self.recorded_pdus: list[tuple[str, list[str]]] = []
        self.bulk_requests = 0

    @property
    def violations(self) -> list[tuple[str, list[str]]]:
        reads = {name for name, _kind in _READS}
        return [entry for entry in self.recorded_pdus if entry[0] not in reads]

    def assert_only_read(self) -> None:
        if self.violations:
            raise AssertionError(f"the device was sent something else than a read: {self.violations}")

    def _next(self, name: tuple[int, ...]) -> tuple[tuple[int, ...], Any]:
        at = bisect_right(self.order, name)
        if at == len(self.order):
            return name, _PROTO.EndOfMibView("")
        return self.order[at], self.values[self.order[at]]

    def respond(self, pdu: Any) -> tuple[int, list[tuple[tuple[int, ...], Any]]] | None:
        """(error status, rows), or None for no answer."""
        kind = next((name for name, form in (*_READS, *_OTHERS) if pdu.isSameTypeWith(form())), "UNKNOWN")
        names = [tuple(name) for name, _value in _PROTO.apiPDU.getVarBinds(pdu)]
        self.recorded_pdus.append((kind, [".".join(map(str, name)) for name in names]))
        if kind == "GETBULK":
            self.bulk_requests += 1
        if any(name[:len(base)] == base for base in self.denied for name in names):
            return AUTHORIZATION_ERROR, [(name, _PROTO.Null("")) for name in names]
        if kind == "GET":
            return 0, [(name, self.values.get(name, _PROTO.NoSuchObject(""))) for name in names]
        if kind == "GETNEXT":
            return 0, [self._next(name) for name in names]
        if kind != "GETBULK" or self.bulk == "silent":
            return None
        if self.bulk == "error":
            return 5, []  # genErr
        rows: list[tuple[tuple[int, ...], Any]] = []
        for _ in range(int(_PROTO.apiBulkPDU.getMaxRepetitions(pdu))):
            step = [self._next(name) for name in names]
            rows += step
            names = [name for name, _value in step]
        return 0, rows


class SnmpAgent:
    """`with SnmpAgent({"1.3.6.1.2.1.1.1.0": text("Linux")}) as agent:` answers on agent.port."""

    def __init__(self, values: dict[str, Any], *, bulk: str = "yes", answers: int | None = None,
                 denied: tuple[str, ...] = ()) -> None:
        """bulk and denied: see Device; answers: falls silent after that many."""
        self._device = Device(values, bulk=bulk, denied=denied)
        self._answers = answers
        self._socket = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self._socket.bind(("127.0.0.1", 0))
        self._socket.settimeout(0.2)
        self.port: int = self._socket.getsockname()[1]
        self.requests = 0
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._serve, daemon=True)

    @property
    def recorded_pdus(self) -> list[tuple[str, list[str]]]:
        """Every request, as (GET, GETNEXT, GETBULK, SET, ..., [OIDs])."""
        return self._device.recorded_pdus

    @property
    def violations(self) -> list[tuple[str, list[str]]]:
        """Those that were no reads."""
        return self._device.violations

    @property
    def bulk_requests(self) -> int:
        return self._device.bulk_requests

    def __enter__(self) -> SnmpAgent:
        self._thread.start()
        return self

    def __exit__(self, kind: object, *_exc: object) -> None:
        self._stop.set()
        self._thread.join(5)
        self._socket.close()
        if kind is None:  # else it would hide why the test failed
            self._device.assert_only_read()

    def _serve(self) -> None:
        while not self._stop.is_set():
            with contextlib.suppress(TimeoutError, ConnectionError):
                data, peer = self._socket.recvfrom(65535)
                answer = self._answer(data)
                if answer is not None:
                    self._socket.sendto(answer, peer)

    def _answer(self, data: bytes) -> bytes | None:
        self.requests += 1
        try:
            request, _rest = decoder.decode(data, asn1Spec=_PROTO.Message())
            pdu = _PROTO.apiMessage.getPDU(request)
        except PyAsn1Error:
            self._device.recorded_pdus.append(("UNKNOWN", []))
            return None
        answer = self._device.respond(pdu)
        if answer is None or (self._answers is not None and self.requests > self._answers):
            return None
        error, rows = answer
        if int(request["version"]) == 0 and any(value.isSameTypeWith(missing("")) for _name, value in rows
                                                for missing in (_PROTO.EndOfMibView, _PROTO.NoSuchObject)):
            # v1 has no such markers, but noSuchName
            error, rows = 2, [(tuple(name), _PROTO.Null("")) for name, _value in _PROTO.apiPDU.getVarBinds(pdu)]
        response = _PROTO.apiMessage.getResponse(request)
        response["version"] = request["version"]
        _PROTO.apiPDU.setErrorStatus(_PROTO.apiMessage.getPDU(response), error)
        _PROTO.apiPDU.setVarBinds(_PROTO.apiMessage.getPDU(response), rows)
        return encoder.encode(response)
