"""Win32 private-file security. Imported only on Windows."""
from __future__ import annotations

import ctypes as ct
import msvcrt
import os
import secrets
from contextlib import contextmanager
from ctypes.wintypes import BOOL, DWORD, HANDLE, LPCWSTR, LPVOID, LPWSTR
from pathlib import Path

_kernel = ct.WinDLL("kernel32", use_last_error=True)
_advapi = ct.WinDLL("advapi32", use_last_error=True)
_DACL = 0x00000004
_PROTECTED_DACL = 0x80000000
_ERROR_INSUFFICIENT_BUFFER = 122


def _bind(function, result, *args):
    function.argtypes = args
    function.restype = result
    return function


_close = _bind(_kernel.CloseHandle, BOOL, HANDLE)
_free = _bind(_kernel.LocalFree, LPVOID, LPVOID)
_open_token = _bind(_advapi.OpenProcessToken, BOOL, HANDLE, DWORD, ct.POINTER(HANDLE))
_get_token = _bind(_advapi.GetTokenInformation, BOOL, HANDLE, DWORD, LPVOID, DWORD, ct.POINTER(DWORD))
_sid_string = _bind(_advapi.ConvertSidToStringSidW, BOOL, LPVOID, ct.POINTER(LPWSTR))
_from_sddl = _bind(_advapi.ConvertStringSecurityDescriptorToSecurityDescriptorW, BOOL, LPCWSTR, DWORD, ct.POINTER(LPVOID), LPVOID)
_to_sddl = _bind(_advapi.ConvertSecurityDescriptorToStringSecurityDescriptorW, BOOL, LPVOID, DWORD, DWORD, ct.POINTER(LPWSTR), LPVOID)
_get_security = _bind(_advapi.GetFileSecurityW, BOOL, LPCWSTR, DWORD, LPVOID, DWORD, ct.POINTER(DWORD))
_set_security = _bind(_advapi.SetFileSecurityW, BOOL, LPCWSTR, DWORD, LPVOID)
_create = _bind(_kernel.CreateFileW, HANDLE, LPCWSTR, DWORD, DWORD, LPVOID, DWORD, DWORD, HANDLE)


class _SecurityAttributes(ct.Structure):
    _fields_ = [("length", DWORD), ("descriptor", LPVOID), ("inherit_handle", BOOL)]


def _check(ok):
    if not ok:
        raise ct.WinError(ct.get_last_error())


def _query(function, *args):
    size = DWORD()
    if function(*args, None, 0, ct.byref(size)) or ct.get_last_error() != _ERROR_INSUFFICIENT_BUFFER:
        raise ct.WinError(ct.get_last_error())
    buffer = ct.create_string_buffer(size.value)
    _check(function(*args, buffer, size, ct.byref(size)))
    return buffer


def _user_sid() -> str:
    token = HANDLE()
    _check(_open_token(HANDLE(-1), 0x0008, ct.byref(token)))  # current process, TOKEN_QUERY
    try:
        user = _query(_get_token, token, 1)  # TokenUser starts with SID_AND_ATTRIBUTES.Sid
        sid = LPWSTR()
        _check(_sid_string(LPVOID.from_buffer(user), ct.byref(sid)))
        try:
            return sid.value
        finally:
            _free(sid)
    finally:
        _close(token)


@contextmanager
def _private_descriptor():
    sddl = f"D:P(A;;FA;;;{_user_sid()})(A;;FA;;;SY)(A;;FA;;;BA)"
    descriptor = LPVOID()
    _check(_from_sddl(sddl, 1, ct.byref(descriptor), None))
    try:
        yield descriptor
    finally:
        _free(descriptor)


def _dacl(descriptor) -> str:
    # Convert BOTH descriptors through Win32: well-known SIDs may be abbreviated.
    text = LPWSTR()
    _check(_to_sddl(descriptor, 1, _DACL, ct.byref(text), None))
    try:
        return text.value
    finally:
        _free(text)


def ensure_permissions(path: Path) -> bool:
    with _private_descriptor() as descriptor:
        expected = _dacl(descriptor)
        if _dacl(_query(_get_security, str(path), _DACL)) == expected:
            return True
        _check(_set_security(str(path), _DACL | _PROTECTED_DACL, descriptor))
        return _dacl(_query(_get_security, str(path), _DACL)) == expected


def private_tempfile(directory: Path) -> tuple[int, Path]:
    """Create with a protected DACL and no sharing, even before the first write."""
    path = directory / (".tmp-" + secrets.token_hex(16))
    with _private_descriptor() as descriptor:
        attributes = _SecurityAttributes(ct.sizeof(_SecurityAttributes), descriptor, False)
        # GENERIC_WRITE, CREATE_NEW. Never open a pre-existing file or link.
        handle = _create(str(path), 0x40000000, 0, ct.byref(attributes), 1, 0, None)
        if handle == HANDLE(-1).value:
            raise ct.WinError(ct.get_last_error())
        try:
            if _dacl(_query(_get_security, str(path), _DACL)) != _dacl(descriptor):
                raise PermissionError("无法验证新文件的受保护 DACL")
            return msvcrt.open_osfhandle(handle, os.O_WRONLY | os.O_BINARY), path
        except BaseException:
            _close(handle)
            path.unlink(missing_ok=True)
            raise
