"""A small SNMP v2c device on a real UDP port of 127.0.0.1, for tests that must go through pysnmp.

Faking nextCmd/getCmd hides what the library really returns: with such fakes every table walk
passed its tests and failed on every device.
"""
from __future__ import annotations

import contextlib
import socket
import threading
from bisect import bisect_right
from typing import Any

from pyasn1.codec.ber import decoder, encoder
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


def ticks(value: int) -> Any:
    return _PROTO.TimeTicks(value)


def oid(value: str) -> Any:
    return _PROTO.ObjectIdentifier(value)


class SnmpAgent:
    """`with SnmpAgent({"1.3.6.1.2.1.1.1.0": text("Linux")}) as agent:` answers on agent.port."""

    def __init__(self, values: dict[str, Any], *, bulk: str = "yes", answers: int | None = None) -> None:
        """bulk: "yes", "error" (refused) or "silent"; answers: falls silent after that many."""
        self._bulk = bulk
        self._answers = answers
        self._values = {tuple(int(part) for part in key.split(".")): value for key, value in values.items()}
        self._order = sorted(self._values)
        self._socket = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self._socket.bind(("127.0.0.1", 0))
        self._socket.settimeout(0.2)
        self.port: int = self._socket.getsockname()[1]
        self.requests = 0
        self.bulk_requests = 0
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._serve, daemon=True)

    def __enter__(self) -> SnmpAgent:
        self._thread.start()
        return self

    def __exit__(self, *_exc: object) -> None:
        self._stop.set()
        self._thread.join(5)
        self._socket.close()

    def _serve(self) -> None:
        while not self._stop.is_set():
            with contextlib.suppress(TimeoutError, ConnectionError):
                data, peer = self._socket.recvfrom(65535)
                answer = self._answer(data)
                if answer is not None:
                    self._socket.sendto(answer, peer)

    def _next(self, name: tuple[int, ...]) -> tuple[tuple[int, ...], Any]:
        at = bisect_right(self._order, name)
        if at == len(self._order):
            return name, _PROTO.EndOfMibView("")
        return self._order[at], self._values[self._order[at]]

    def _answer(self, data: bytes) -> bytes | None:
        request, _rest = decoder.decode(data, asn1Spec=_PROTO.Message())
        self.requests += 1
        if self._answers is not None and self.requests > self._answers:
            return None
        pdu = _PROTO.apiMessage.getPDU(request)
        names = [tuple(name) for name, _value in _PROTO.apiPDU.getVarBinds(pdu)]
        rows: list[tuple[tuple[int, ...], Any]] = []
        error = 0
        if pdu.isSameTypeWith(_PROTO.GetRequestPDU()):
            rows = [(name, self._values.get(name, _PROTO.NoSuchObject(""))) for name in names]
        elif pdu.isSameTypeWith(_PROTO.GetNextRequestPDU()):
            rows = [self._next(name) for name in names]
        elif pdu.isSameTypeWith(_PROTO.GetBulkRequestPDU()):
            self.bulk_requests += 1
            if self._bulk == "silent":
                return None
            if self._bulk == "error":
                error, names = 5, []  # genErr
            for _ in range(int(_PROTO.apiBulkPDU.getMaxRepetitions(pdu))):
                step = [self._next(name) for name in names]
                rows += step
                names = [name for name, _value in step]
        if int(request["version"]) == 0 and any(value.isSameTypeWith(_PROTO.EndOfMibView("")) for _n, value in rows):
            error, rows = 2, [(name, _PROTO.Null("")) for name in names]  # v1 has no end marker, but noSuchName
        response = _PROTO.apiMessage.getResponse(request)
        response["version"] = request["version"]
        _PROTO.apiPDU.setErrorStatus(_PROTO.apiMessage.getPDU(response), error)
        _PROTO.apiPDU.setVarBinds(_PROTO.apiMessage.getPDU(response), rows)
        return encoder.encode(response)
