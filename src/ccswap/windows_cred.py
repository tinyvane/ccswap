"""Windows generic credentials compatible with Antigravity's Go keyring client.

Importing this module does not load Windows libraries or access credentials.
Secrets are UTF-8 blobs; the target is ``service:account``.
"""

from __future__ import annotations

import ctypes
import sys
from ctypes import wintypes

CRED_TYPE_GENERIC = 1
CRED_PERSIST_LOCAL_MACHINE = 2
ERROR_NOT_FOUND = 1168
CRED_MAX_CREDENTIAL_BLOB_SIZE = 2560


class WindowsCredError(OSError):
    """A Credential Manager operation failed without exposing its secret."""


CRED_ERRORS = (WindowsCredError, OSError)


class CREDENTIALW(ctypes.Structure):
    _fields_ = [
        ("Flags", wintypes.DWORD),
        ("Type", wintypes.DWORD),
        ("TargetName", wintypes.LPWSTR),
        ("Comment", wintypes.LPWSTR),
        ("LastWritten", wintypes.FILETIME),
        ("CredentialBlobSize", wintypes.DWORD),
        ("CredentialBlob", ctypes.POINTER(ctypes.c_ubyte)),
        ("Persist", wintypes.DWORD),
        ("AttributeCount", wintypes.DWORD),
        ("Attributes", ctypes.c_void_p),
        ("TargetAlias", wintypes.LPWSTR),
        ("UserName", wintypes.LPWSTR),
    ]


def _require_windows() -> None:
    if sys.platform != "win32":
        raise WindowsCredError("Windows Credential Manager is only available on Windows")


def _advapi32():
    _require_windows()
    api = ctypes.WinDLL("advapi32", use_last_error=True)
    api.CredReadW.argtypes = [
        wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, ctypes.POINTER(ctypes.c_void_p),
    ]
    api.CredReadW.restype = wintypes.BOOL
    api.CredWriteW.argtypes = [ctypes.POINTER(CREDENTIALW), wintypes.DWORD]
    api.CredWriteW.restype = wintypes.BOOL
    api.CredDeleteW.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD]
    api.CredDeleteW.restype = wintypes.BOOL
    api.CredFree.argtypes = [ctypes.c_void_p]
    api.CredFree.restype = None
    return api


def get_password(service: str, account: str) -> str | None:
    _require_windows()
    api = _advapi32()
    pointer = ctypes.c_void_p()
    if not api.CredReadW(f"{service}:{account}", CRED_TYPE_GENERIC, 0, ctypes.byref(pointer)):
        error = ctypes.get_last_error()
        if error == ERROR_NOT_FOUND:
            return None
        raise WindowsCredError(error, "Cannot read Windows credential")
    try:
        credential = ctypes.cast(pointer, ctypes.POINTER(CREDENTIALW)).contents
        blob = ctypes.string_at(credential.CredentialBlob, credential.CredentialBlobSize)
        try:
            return blob.decode("utf-8")
        except UnicodeDecodeError:
            raise WindowsCredError("Windows credential is not valid UTF-8") from None
    finally:
        api.CredFree(pointer)


def set_password(service: str, account: str, secret: str) -> None:
    _require_windows()
    blob = secret.encode("utf-8")
    if len(blob) > CRED_MAX_CREDENTIAL_BLOB_SIZE:
        raise WindowsCredError("Windows credential exceeds the maximum blob size")
    buffer = (ctypes.c_ubyte * len(blob)).from_buffer_copy(blob)
    credential = CREDENTIALW()
    credential.Type = CRED_TYPE_GENERIC
    credential.TargetName = f"{service}:{account}"
    credential.UserName = account
    credential.Persist = CRED_PERSIST_LOCAL_MACHINE
    credential.CredentialBlobSize = len(blob)
    credential.CredentialBlob = ctypes.cast(buffer, ctypes.POINTER(ctypes.c_ubyte))
    if not _advapi32().CredWriteW(ctypes.byref(credential), 0):
        raise WindowsCredError(ctypes.get_last_error(), "Cannot write Windows credential")


def delete_password(service: str, account: str) -> bool:
    _require_windows()
    if _advapi32().CredDeleteW(f"{service}:{account}", CRED_TYPE_GENERIC, 0):
        return True
    error = ctypes.get_last_error()
    if error == ERROR_NOT_FOUND:
        return False
    raise WindowsCredError(error, "Cannot delete Windows credential")
