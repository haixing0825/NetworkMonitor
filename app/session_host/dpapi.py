"""Windows keeps the key of the vault for this Windows user, if they switch that on (quick unlock)."""
from __future__ import annotations

import sys

UI_FORBIDDEN = 0x1


def available() -> bool:
    return sys.platform == "win32"


def _call(name: str, data: bytes, entropy: bytes) -> bytes:
    import ctypes
    from ctypes import wintypes

    class Blob(ctypes.Structure):
        _fields_ = [("size", wintypes.DWORD), ("data", ctypes.POINTER(ctypes.c_char))]

    def blob(content: bytes) -> Blob:
        return Blob(len(content), ctypes.cast(ctypes.create_string_buffer(content, len(content)), ctypes.POINTER(ctypes.c_char)))

    crypt32 = ctypes.WinDLL("crypt32", use_last_error=True)  # type: ignore[attr-defined]
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)  # type: ignore[attr-defined]
    kernel32.LocalFree.argtypes = [ctypes.c_void_p]
    function = getattr(crypt32, name)
    function.argtypes = [ctypes.POINTER(Blob), ctypes.c_void_p, ctypes.POINTER(Blob), ctypes.c_void_p, ctypes.c_void_p, wintypes.DWORD,
                         ctypes.POINTER(Blob)]
    function.restype = wintypes.BOOL
    given, extra, found = blob(data), blob(entropy), Blob()
    if not function(ctypes.byref(given), None, ctypes.byref(extra), None, None, UI_FORBIDDEN, ctypes.byref(found)):
        raise OSError(ctypes.get_last_error(), name)  # type: ignore[attr-defined]
    try:
        return ctypes.string_at(found.data, found.size)
    finally:
        ctypes.memset(found.data, 0, found.size)
        kernel32.LocalFree(ctypes.cast(found.data, ctypes.c_void_p))


def protect(data: bytes, entropy: bytes) -> bytes:
    return _call("CryptProtectData", data, entropy)


def unprotect(blob: bytes, entropy: bytes) -> bytes:
    return _call("CryptUnprotectData", blob, entropy)
