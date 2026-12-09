"""Files only the current user may read (bootstrap page, runtime discovery)."""
from __future__ import annotations

import os
import tempfile
from pathlib import Path


def write_private_file(path: Path, content: str) -> Path:
    """Atomically write ``content`` to ``path`` readable by the current user only.

    ``mkstemp`` creates the temp file ``0600`` and never follows a planted
    symlink; ``os.replace`` then swaps it in.  On Windows the file lands in the
    per-user profile directory, whose ACL already excludes other users.
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=".tmp-", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(content)
        os.chmod(tmp_name, 0o600)
        os.replace(tmp_name, path)
    except BaseException:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise
    return path
