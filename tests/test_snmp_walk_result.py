"""Walks and reads that say how they ended, against real agents (Task 3)."""
from __future__ import annotations

import asyncio
import socket
import time
import unittest
from unittest import mock

from pysnmp.hlapi.asyncio import ContextData, UdpTransportTarget
from pysnmp.proto import api

from app.core import snmp_check
from app.core.snmp_check import (
    GetResult,
    WalkResult,
    extend_engine_deadline,
    get_one_detailed,
    walk_column_detailed,
)
from tests._snmp_agent import SnmpAgent, counter64, integer, text
from tests._snmp_v3_agent import MockSnmpV3Agent

IF_DESCR = snmp_check.IF_DESCR_BASE
SYS_NAME = snmp_check.SYS_NAME_OID
AFTER = "1.3.6.1.2.1.2.2.1.8.1"  # so that a walk of IF_DESCR ends at another column


def ports(count: int) -> dict[str, object]:
    return {SYS_NAME: text("SW"), AFTER: integer(1), **{f"{IF_DESCR}.{index}": text(f"GE1/0/{index}") for index in range(1, count + 1)}}


def run(port: int, *steps, timeout: float = 1.0, **auth):
    """Each step is called with (engine, auth, transport, context), one after the other."""
    async def go():
        engine = snmp_check.new_engine()
        try:
            arguments = (engine, snmp_check.build_snmp_auth(**auth), UdpTransportTarget(("127.0.0.1", port), timeout=timeout, retries=0),
                         ContextData())
            return [await step(*arguments) for step in steps]
        finally:
            engine.closeDispatcher()
    return asyncio.run(go())


def walk(base: str = IF_DESCR, **options):
    return lambda *arguments: walk_column_detailed(*arguments, base, **options)


def get(name: str = SYS_NAME):
    return lambda *arguments: get_one_detailed(*arguments, name)


def kinds(agent) -> set[str]:
    return {kind for kind, _oids in agent.recorded_pdus}


class WalkResultTests(unittest.TestCase):
    def test_walk_result_marks_truncated_at_512_rows(self):
        with SnmpAgent(ports(600)) as agent:
            result, small = run(agent.port, walk(), walk(max_rows=30))
        self.assertEqual((len(result.rows), result.status), (512, "truncated"))
        self.assertEqual((len(small.rows), small.status), (30, "truncated"))
        self.assertEqual(result.rows[-1][0][-1], 512)

    def test_a_table_that_ends_is_complete(self):
        with SnmpAgent(ports(60)) as agent:
            [result] = run(agent.port, walk())
        self.assertEqual((len(result.rows), result.status, result.error_msg), (60, "complete", ""))
        self.assertEqual(str(result.rows[0][1]), "GE1/0/1")

    def test_a_table_at_the_end_of_the_device_is_complete_too(self):
        for version in ("v1", "v2c"):
            with self.subTest(version), SnmpAgent({f"{IF_DESCR}.1": text("a"), f"{IF_DESCR}.2": text("b")}) as agent:
                [result] = run(agent.port, walk(), version=version)
                self.assertEqual((len(result.rows), result.status), (2, "complete"))

    def test_walk_result_distinguishes_no_such_timeout_error_not_asked(self):
        for version in ("v1", "v2c"):
            with self.subTest(version), SnmpAgent(ports(3), denied=("1.3.6.1.4.1.9",)) as agent:
                empty, end, denied, after = run(agent.port, walk("1.3.6.1.2.1.1.9"), walk("1.3.6.1.5"), walk("1.3.6.1.4.1.9.1.1"), walk(),
                                                version=version)
                self.assertEqual((empty.rows, empty.status), ([], "no_such"))
                self.assertEqual((end.rows, end.status), ([], "no_such"))
                self.assertEqual((denied.rows, denied.status), ([], "error"))
                self.assertTrue(denied.error_msg)
                self.assertEqual(after.status, "complete")  # an error is no silence
        with SnmpAgent(ports(3), answers=0) as agent:
            first, second, third = run(agent.port, walk(), walk(), get(), timeout=0.2)
            asked = len(agent.recorded_pdus)
        self.assertEqual((first.rows, first.status), ([], "timeout"))
        self.assertEqual((second.rows, second.status), ([], "not_asked"))
        self.assertEqual((third.value, third.status), (None, "not_asked"))
        self.assertLessEqual(asked, 2)  # GETBULK, and once more as GETNEXT

    def test_a_device_that_falls_silent_half_way(self):
        with SnmpAgent(ports(100), answers=2) as agent:
            [result] = run(agent.port, walk(), timeout=0.2)
        self.assertEqual((len(result.rows), result.status), (50, "timeout"))

    def test_a_device_that_goes_in_circles_is_an_error_and_not_a_complete_table(self):
        with SnmpAgent(ports(3)) as agent, mock.patch.object(
                agent._device, "_next", return_value=((*map(int, IF_DESCR.split(".")), 1), text("again"))):
            [result] = run(agent.port, walk())
        self.assertEqual((len(result.rows), result.status), (1, "error"))

    def test_an_exception_of_the_library_is_an_error(self):
        with SnmpAgent(ports(1)) as agent, mock.patch.object(snmp_check, "bulkCmd", side_effect=RuntimeError("community hush")), \
                mock.patch.object(snmp_check, "getCmd", side_effect=RuntimeError("community hush")):
            walked, got = run(agent.port, walk(), get(), community="hush")
        for result in (walked, got):
            self.assertEqual(result.status, "error")
            self.assertNotIn("hush", result.error_msg)

    def test_bulk_failures_fall_back_to_getnext(self):
        for bulk in ("error", "silent"):
            with self.subTest(bulk), SnmpAgent(ports(5), bulk=bulk) as agent:
                first, second = run(agent.port, walk(), walk(), timeout=0.3)
                self.assertEqual([(len(r.rows), r.status) for r in (first, second)], [(5, "complete")] * 2)
                self.assertEqual(agent.bulk_requests, 1)

    def test_bulk_can_be_left_out(self):
        with SnmpAgent(ports(5)) as agent:
            [result] = run(agent.port, walk(allow_bulk=False))
        self.assertEqual((len(result.rows), kinds(agent)), (5, {"GETNEXT"}))

    def test_the_old_walk_returns_the_same_rows(self):
        with SnmpAgent(ports(40)) as agent:
            old, new = run(agent.port, lambda *arguments: snmp_check._walk_column(*arguments, IF_DESCR), walk())
        self.assertIsInstance(old, list)
        self.assertEqual(old, new.rows)


class DeadlineTests(unittest.TestCase):
    def test_a_walk_beyond_the_time_for_all_tables(self):
        with SnmpAgent(ports(60)) as agent, mock.patch.object(snmp_check, "_WALK_SECONDS", -1.0):
            walked, got = run(agent.port, walk(), get())
        self.assertEqual((walked.status, got.status, agent.recorded_pdus), ("not_asked", "not_asked", []))

    def test_extend_engine_deadline_gives_back_the_time_of_a_pause(self):
        async def pause(engine, *_rest):
            await asyncio.sleep(0.4)

        async def extend(engine, *_rest):
            extend_engine_deadline(engine, 0.4)

        with SnmpAgent(ports(3)) as agent, mock.patch.object(snmp_check, "_WALK_SECONDS", 0.3):
            self.assertEqual(run(agent.port, walk(), pause, walk())[2].status, "not_asked")
            self.assertEqual(run(agent.port, walk(), extend, pause, walk())[3].status, "complete")

    def test_before_the_first_walk_there_is_nothing_to_extend(self):
        engine = snmp_check.new_engine()
        self.addCleanup(engine.closeDispatcher)
        extend_engine_deadline(engine, 5)
        self.assertIsNone(engine.getUserContext(snmp_check._DEADLINE))
        engine.setUserContext(**{snmp_check._DEADLINE: time.monotonic()})
        before = engine.getUserContext(snmp_check._DEADLINE)
        extend_engine_deadline(engine, -5)
        self.assertEqual(engine.getUserContext(snmp_check._DEADLINE), before)


class GetResultTests(unittest.TestCase):
    def test_how_a_single_read_ends(self):
        with SnmpAgent({SYS_NAME: text("SW"), "1.3.6.1.2.1.31.1.1.1.6.1": counter64(2**40)}, denied=("1.3.6.1.4.1",)) as agent:
            for version in ("v1", "v2c"):
                with self.subTest(version):
                    found, missing, denied = run(agent.port, get(), get(IF_DESCR + ".9"), get("1.3.6.1.4.1.9.1.1.0"), version=version)
                    self.assertEqual((str(found.value), found.status, found.error_msg), ("SW", "ok", ""))
                    self.assertEqual((missing.value, missing.status), (None, "no_such"))
                    self.assertEqual((denied.value, denied.status), (None, "error"))
            [big] = run(agent.port, get("1.3.6.1.2.1.31.1.1.1.6.1"))
            self.assertEqual(int(big.value), 2**40)

    def test_silence(self):
        with SnmpAgent(ports(1), answers=0) as agent:
            first, second = run(agent.port, get(), get(), timeout=0.2)
        self.assertEqual((first, second.status), (GetResult(None, "timeout", first.error_msg), "not_asked"))

    def test_the_results_cannot_be_changed(self):
        for result in (WalkResult([], "complete"), GetResult(None, "ok")):
            with self.assertRaises(AttributeError):
                result.status = "error"


class ReadOnlyTests(unittest.TestCase):
    V3 = {"version": "v3", "v3_user": "reader", "v3_auth_key": "auth-secret-1", "v3_priv_key": "priv-secret-1"}

    def agent(self, **options) -> MockSnmpV3Agent:
        return MockSnmpV3Agent("reader", "auth-secret-1", "priv-secret-1", ports(60), **options)

    def test_v1_never_sends_getbulk_and_v3_agent_records_zero_set(self):
        with SnmpAgent(ports(30)) as agent:
            [result, got] = run(agent.port, walk(allow_bulk=True), get(), version="v1")
        self.assertEqual((len(result.rows), result.status, got.status), (30, "complete", "ok"))
        self.assertEqual(kinds(agent), {"GET", "GETNEXT"})

        with self.agent() as agent:
            result, got = run(agent.port, walk(), get(), **self.V3)
        self.assertEqual((len(result.rows), result.status, str(got.value)), (60, "complete", "SW"))
        self.assertEqual((kinds(agent), agent.security_levels), ({"GET", "GETBULK"}, {3}))
        self.assertEqual([kind for kind, _oids in agent.recorded_pdus].count("SET"), 0)

    def test_v3_with_wrong_keys_or_an_unknown_user_reads_nothing(self):
        for change, counter in (({"v3_auth_key": "wrong-secret"}, "usmStatsWrongDigests"),
                                ({"v3_user": "nobody"}, "usmStatsUnknownUserNames"),
                                ({"v3_priv_key": ""}, None)):
            with self.subTest(change=change), self.agent() as agent:
                walked, got = run(agent.port, walk(), get(), **{**self.V3, **change})
                self.assertEqual((walked.rows, walked.status, got.value, got.status), ([], "error", None, "error"))
                for secret in ("wrong-secret", "auth-secret-1", "priv-secret-1"):
                    self.assertNotIn(secret, walked.error_msg + got.error_msg)
            self.assertGreater(agent.packets, 0)
            if counter:
                self.assertEqual(agent.recorded_pdus, [])
                self.assertGreater(agent.refused[counter], 0)

    def test_v3_falls_back_to_getnext_and_is_refused_what_the_account_may_not_read(self):
        with self.agent(bulk="error", denied=("1.3.6.1.4.1",)) as agent:
            walked, denied = run(agent.port, walk(), walk("1.3.6.1.4.1.9.1.1"), **self.V3)
        self.assertEqual((len(walked.rows), walked.status, denied.status), (60, "complete", "error"))

    def test_the_agents_fail_a_test_that_writes(self):
        proto = api.protoModules[api.protoVersion2c]
        pdu = proto.SetRequestPDU()
        proto.apiPDU.setDefaults(pdu)
        proto.apiPDU.setVarBinds(pdu, [(tuple(map(int, SYS_NAME.split("."))), proto.OctetString("x"))])
        message = proto.Message()
        proto.apiMessage.setDefaults(message)
        proto.apiMessage.setCommunity(message, "public")
        proto.apiMessage.setPDU(message, pdu)
        from pyasn1.codec.ber import encoder

        for data, expected in ((encoder.encode(message), ("SET", [SYS_NAME])), (b"\x30\x03abc", ("UNKNOWN", []))):
            with self.subTest(expected), socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sender:
                agent = SnmpAgent(ports(1))
                with self.assertRaisesRegex(AssertionError, expected[0]), agent:
                    sender.sendto(data, ("127.0.0.1", agent.port))
                    limit = time.monotonic() + 5
                    while not agent.recorded_pdus and time.monotonic() < limit:
                        time.sleep(0.01)
                self.assertEqual(agent.violations, [expected])

    def test_the_v3_agent_fails_a_test_that_writes(self):
        from pysnmp.hlapi.asyncio import (  # the only place that may: a test of the witness
            ObjectIdentity,
            ObjectType,
            setCmd,
        )

        def write(engine, auth, transport, context):
            return setCmd(engine, auth, transport, context, ObjectType(ObjectIdentity(SYS_NAME), text("x")), lookupMib=False)

        agent = self.agent()
        with self.assertRaisesRegex(AssertionError, "SET"), agent:
            run(agent.port, write, timeout=0.3, **self.V3)
        self.assertEqual(agent.violations, [("SET", [SYS_NAME])])


if __name__ == "__main__":
    unittest.main()
