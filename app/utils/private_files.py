"""Private files for local sessions, runtime discovery and SNMP confirmations."""
from __future__ import annotations

import os
import stat
import tempfile
from pathlib import Path


def ensure_private_file_permissions(path: Path) -> bool:
    """Tighten and verify a regular file. Never trust an unverifiable key."""
    try:
        info = path.lstat()
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
            return False
        if os.name == "nt":
            from app.utils.windows_private_files import ensure_permissions

            return ensure_permissions(path)
        if stat.S_IMODE(info.st_mode) != 0o600:
            path.chmod(0o600)
        return stat.S_IMODE(path.lstat().st_mode) == 0o600
    except OSError:
        return False


def write_private_file(path: Path, content: str) -> Path:
    """Flush a private temporary file before atomically replacing its destination."""
    path.parent.mkdir(parents=True, exist_ok=True)
    if os.name == "nt":
        from app.utils.windows_private_files import private_tempfile

        fd, tmp = private_tempfile(path.parent)
    else:
        fd, name = tempfile.mkstemp(prefix=".tmp-", dir=str(path.parent))
        tmp = Path(name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            if os.name != "nt":
                os.fchmod(fd, 0o600)
            handle.write(content)
            handle.flush()
            os.fsync(fd)
        os.replace(tmp, path)
    except BaseException:
        try:
            tmp.unlink()
        except OSError:
            pass
        raise
    return path
