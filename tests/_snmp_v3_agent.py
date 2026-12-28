"""An SNMPv3 device on a real UDP port of 127.0.0.1: authenticated and encrypted (USM, authPriv).

pysnmp's own engine does the discovery, checks the digest and decrypts, as on a device; what is asked
within is kept and answered by the same ``Device`` as in ``_snmp_agent``. Nobody gets an answer with
less than authPriv, and a test that sent it a SET, or anything else that is no read, fails.
"""
from __future__ import annotations

import asyncio
import socket
import threading
from typing import Any

from pysnmp.carrier.asyncio.dgram import udp
from pysnmp.entity import config, engine
from pysnmp.proto import api, rfc3411

from app.core.snmp_check import _safe_engine_construction
from tests._snmp_agent import AUTHORIZATION_ERROR, Device

_PROTO = api.protoModules[api.protoVersion2c]
_AUTH_PRIV = 3
_USM_COUNTERS = ("usmStatsUnsupportedSecLevels", "usmStatsUnknownUserNames", "usmStatsWrongDigests", "usmStatsDecryptionErrors")


class MockSnmpV3Agent:
    """`with MockSnmpV3Agent("reader", "auth-secret", "priv-secret", {...}) as agent:` answers on agent.port."""

    def __init__(self, user: str, auth_key: str, priv_key: str, oids: dict[str, Any], *,
                 auth_protocol: Any = config.usmHMACSHAAuthProtocol, priv_protocol: Any = config.usmAesCfb128Protocol,
                 bulk: str = "yes", denied: tuple[str, ...] = ()) -> None:
        self._account = (user, auth_protocol, auth_key, priv_protocol, priv_key)
        self._device = Device(oids, bulk=bulk, denied=denied)
        self._socket = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self._socket.bind(("127.0.0.1", 0))
        self.port: int = self._socket.getsockname()[1]
        self.packets = 0  # all that arrived, also what was refused before anyone could read it
        self.refused: dict[str, int] = {}  # by the USM, once the agent is closed
        self.security_levels: set[int] = set()  # of the requests that were let in
        self._loop = asyncio.new_event_loop()
        self._ready = threading.Event()
        self._error: BaseException | None = None
        self._thread = threading.Thread(target=self._serve, daemon=True)

    @property
    def recorded_pdus(self) -> list[tuple[str, list[str]]]:
        """Every request that passed authentication, as (GET, GETNEXT, GETBULK, SET, ..., [OIDs])."""
        return self._device.recorded_pdus

    @property
    def violations(self) -> list[tuple[str, list[str]]]:
        return self._device.violations

    def __enter__(self) -> MockSnmpV3Agent:
        self._thread.start()
        if not self._ready.wait(20) or self._error is not None:
            raise RuntimeError("the SNMPv3 agent did not start") from self._error
        return self

    def __exit__(self, kind: object, *_exc: object) -> None:
        self._loop.call_soon_threadsafe(self._loop.stop)
        self._thread.join(5)
        self._socket.close()
        if kind is None:
            self._device.assert_only_read()

    def _serve(self) -> None:
        asyncio.set_event_loop(self._loop)
        snmp = None
        try:
            with _safe_engine_construction():  # pysnmp cannot do with a computer name that is not ASCII
                snmp = engine.SnmpEngine(snmpEngineID=_PROTO.OctetString(hexValue="8000000001020304"))
            config.addV3User(snmp, *self._account)
            dispatcher = snmp.msgAndPduDsp
            kinds = (*rfc3411.readClassPDUs, *rfc3411.writeClassPDUs, *rfc3411.notificationClassPDUs)
            dispatcher.registerContextEngineId(snmp.snmpEngineID, tuple(dict.fromkeys(kinds)), self._process)
            receive = dispatcher.receiveMessage

            def counted(*args: Any) -> Any:
                self.packets += 1
                return receive(*args)

            dispatcher.receiveMessage = counted
            transport = udp.UdpAsyncioTransport(loop=self._loop).openServerMode(sock=self._socket)
            config.addTransport(snmp, udp.domainName, transport)
            self._loop.run_until_complete(transport._lport)
            self._ready.set()
            self._loop.run_forever()
            symbols = dispatcher.mibInstrumController.mibBuilder.importSymbols("__SNMP-USER-BASED-SM-MIB", *_USM_COUNTERS)
            self.refused = {name: int(symbol.syntax) for name, symbol in zip(_USM_COUNTERS, symbols, strict=True)}
        except BaseException as error:  # noqa: BLE001 - shown by __enter__
            self._error = error
            self._ready.set()
        finally:
            if snmp is not None and snmp.transportDispatcher is not None:
                snmp.transportDispatcher.closeDispatcher()
            self._loop.run_until_complete(asyncio.sleep(0))
            self._loop.close()

    def _process(self, snmp: Any, processing: Any, model: Any, name: Any, level: Any, engine_id: Any, context: Any,
                 version: Any, pdu: Any, size: Any, state: Any) -> None:
        self.security_levels.add(int(level))
        answer = self._device.respond(pdu)
        if int(level) != _AUTH_PRIV:
            answer = (AUTHORIZATION_ERROR, [])
        if answer is None:
            return
        error, rows = answer
        response = _PROTO.apiPDU.getResponse(pdu)
        _PROTO.apiPDU.setErrorStatus(response, error)
        _PROTO.apiPDU.setVarBinds(response, rows)
        snmp.msgAndPduDsp.returnResponsePdu(
            snmp, processing, model, name, level, engine_id, context, version, response, size, state, {})
