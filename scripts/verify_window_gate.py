"""Run the window gate self-test from a source checkout (see app/window_gate.py).

    python scripts/verify_window_gate.py            # pywebview window, browser fallback on exit 42
    python scripts/verify_window_gate.py --browser  # system browser --app= window only
"""
from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.window_gate import run_window_gate  # noqa: E402

if __name__ == "__main__":
    sys.exit(run_window_gate(browser_mode="--browser" in sys.argv[1:]))
