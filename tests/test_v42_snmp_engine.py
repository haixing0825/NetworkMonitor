"""An SNMP check must not cost more than it has to: with many devices the checks wait for each other
(V4.2 R5.3)."""
from __future__ import annotations

import re
import unittest
from pathlib import Path
from unittest import mock

from pysnmp.smi import compiler, error, view
from pysnmp.smi.builder import MibBuilder
from pysnmp.smi.rfc1902 import ObjectIdentity

from app.core import snmp_check


class EngineTests(unittest.TestCase):
    def test_no_mib_compiler_for_numbers(self) -> None:
        """pysnmp sets up a compiler for MIB files with each engine, which takes longer than the check."""
        engine = snmp_check.new_engine()
        with mock.patch.object(compiler, "MibCompiler", side_effect=AssertionError("not needed")), \
                mock.patch.object(compiler, "parserFactory", side_effect=AssertionError("not needed")):
            found = ObjectIdentity("1.3.6.1.2.1.1.3.0").resolveWithMib(view.MibViewController(engine.getMibBuilder()))
        self.assertEqual(tuple(found.getOid()), (1, 3, 6, 1, 2, 1, 1, 3, 0))

    def test_the_rest_is_as_before(self) -> None:
        def folders(builder: MibBuilder) -> list[str]:
            return [source.fullPath() for source in builder.getMibSources()]
        engine = snmp_check.new_engine()
        # Compare directly with the default search path. Building another raw engine
        # loads the hostname-dependent MIB, which fails on non-ASCII computer names.
        self.assertEqual(folders(engine.getMibBuilder()), folders(MibBuilder()))
        with self.assertRaises(error.MibNotFoundError):
            engine.getMibBuilder().loadModules("NO-SUCH-MIB")

    def test_modules_are_compiled_once(self) -> None:
        snmp_check.new_engine()
        with mock.patch("builtins.compile", side_effect=AssertionError("again")):
            one, two = snmp_check.new_engine(), snmp_check.new_engine()
        # The code is shared, what it makes is not: each check has its own keys and tables.
        self.assertIsNot(one.getMibBuilder().mibSymbols["SNMPv2-MIB"]["sysDescr"], two.getMibBuilder().mibSymbols["SNMPv2-MIB"]["sysDescr"])

    def test_no_other_way_to_an_engine(self) -> None:
        app = Path(snmp_check.__file__).resolve().parents[1]
        found = {path.name: len(re.findall(r"= SnmpEngine\(", path.read_text(encoding="utf-8"))) for path in app.rglob("*.py")}
        self.assertEqual({name: count for name, count in found.items() if count}, {"snmp_check.py": 1})


if __name__ == "__main__":
    unittest.main()
