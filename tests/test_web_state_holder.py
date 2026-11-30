"""Web threads read a published copy of GUI state, never the live objects (B5)."""
from __future__ import annotations

import threading
import unittest

from app.core.web_server import WebStateHolder


class WebStateHolderTests(unittest.TestCase):
    def test_nothing_published_reads_none(self) -> None:
        self.assertIsNone(WebStateHolder().read())

    def test_published_state_is_isolated_from_later_gui_mutations(self) -> None:
        holder = WebStateHolder()
        targets = [{"name": "core", "address": "10.0.0.1", "check_type": "ping"}]
        settings = {"slow_warning_threshold_ms": 200}
        positions = {"core|10.0.0.1|ping": {"x": 1.0, "y": 2.0}}
        holder.publish(targets=targets, settings=settings, topology_positions=positions)

        # The Tk thread keeps editing its own objects afterwards.
        targets.append({"name": "new"})
        targets[0]["name"] = "renamed"
        settings["slow_warning_threshold_ms"] = 999
        positions["core|10.0.0.1|ping"]["x"] = 50.0

        state = holder.read()
        assert state is not None
        self.assertEqual([t["name"] for t in state["targets"]], ["core"])
        self.assertEqual(state["settings"]["slow_warning_threshold_ms"], 200)
        self.assertEqual(state["topology_positions"]["core|10.0.0.1|ping"]["x"], 1.0)

    def test_concurrent_reads_always_see_a_complete_publication(self) -> None:
        holder = WebStateHolder()
        errors: list[str] = []
        stop = threading.Event()

        def reader() -> None:
            while not stop.is_set():
                state = holder.read()
                if state is not None and len(state["targets"]) != state["settings"]["n"]:
                    errors.append("torn read")

        threads = [threading.Thread(target=reader) for _ in range(4)]
        for thread in threads:
            thread.start()
        for n in range(1, 300):
            holder.publish(targets=[{"i": i} for i in range(n)], settings={"n": n}, topology_positions={})
        stop.set()
        for thread in threads:
            thread.join()
        self.assertEqual(errors, [])


if __name__ == "__main__":
    unittest.main()
