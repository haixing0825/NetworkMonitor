"""Start external programs with a clean environment.

A PyInstaller build on Linux points ``LD_LIBRARY_PATH`` at its own unpacked
libraries. A browser, SSH terminal, ``paplay`` or WebKit helper started with
that environment can load the bundled ``libstdc++``/``libgio``/``libz`` instead
of the system ones and crash. PyInstaller keeps the original value in
``LD_LIBRARY_PATH_ORIG``; every external program is started through
:func:`spawn_clean`, which restores it. Only a frozen build does this: from
source, ``LD_LIBRARY_PATH`` is the developer's own setting and is passed on.
"""
from __future__ import annotations

import os
import subprocess
import sys
from collections.abc import Mapping, Sequence
from typing import Any


def clean_subprocess_env(base_env: Mapping[str, str] | None = None) -> dict[str, str]:
    """Return a copy of ``base_env`` (default ``os.environ``) safe for system programs."""
    env = dict(os.environ if base_env is None else base_env)
    if sys.platform.startswith("linux") and getattr(sys, "frozen", False):
        original = env.pop("LD_LIBRARY_PATH_ORIG", None)
        if original:
            env["LD_LIBRARY_PATH"] = original
        else:
            env.pop("LD_LIBRARY_PATH", None)
    return env


def spawn_clean(args: Sequence[str], **kwargs: Any) -> subprocess.Popen:
    """``subprocess.Popen`` with :func:`clean_subprocess_env` and ``close_fds=True``.

    ``close_fds=True`` is already the default (and Python 3.4+ descriptors are
    non-inheritable, PEP 446); it is stated explicitly as a defensive convention.
    """
    kwargs["env"] = clean_subprocess_env(kwargs.get("env"))
    kwargs["close_fds"] = True
    return subprocess.Popen(list(args), **kwargs)
