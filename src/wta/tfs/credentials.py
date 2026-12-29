"""Keeps the TFS token in Windows Credential Manager, under the user's own Windows account.

The credential also records the collection address it was entered for, and `load` gives the token back only for
that address, so a changed address never receives the old token.
"""

import ctypes
import sys
from ctypes import wintypes

from wta.tfs.client import VERSIONS, TfsClient

TARGET = "Web Testing Assistant: TFS token"
_GENERIC = 1
_PERSIST_LOCAL_MACHINE = 2  # this user on this computer, kept after sign-out, never roamed
_NOT_FOUND = 1168


class CredentialError(Exception):
    """The token could not be read from or written to Windows Credential Manager."""


class _Credential(ctypes.Structure):
    _fields_ = [("Flags", wintypes.DWORD), ("Type", wintypes.DWORD), ("TargetName", wintypes.LPWSTR),
                ("Comment", wintypes.LPWSTR), ("LastWritten", wintypes.FILETIME),
                ("CredentialBlobSize", wintypes.DWORD), ("CredentialBlob", ctypes.POINTER(ctypes.c_ubyte)),
                ("Persist", wintypes.DWORD), ("AttributeCount", wintypes.DWORD), ("Attributes", ctypes.c_void_p),
                ("TargetAlias", wintypes.LPWSTR), ("UserName", wintypes.LPWSTR)]


def _api():
    if sys.platform != "win32":
        raise CredentialError("Saving the token needs Windows Credential Manager.")
    api = ctypes.WinDLL("advapi32", use_last_error=True)
    api.CredWriteW.argtypes = [ctypes.POINTER(_Credential), wintypes.DWORD]
    api.CredReadW.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD,
                              ctypes.POINTER(ctypes.POINTER(_Credential))]
    api.CredDeleteW.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD]
    api.CredFree.argtypes = [ctypes.c_void_p]
    api.CredFree.restype = None
    for function in (api.CredWriteW, api.CredReadW, api.CredDeleteW):
        function.restype = wintypes.BOOL
    return api


def _failed(action: str) -> CredentialError:
    code = ctypes.get_last_error()
    return CredentialError(f"Windows Credential Manager could not {action} the token: {ctypes.FormatError(code).strip()}")


class TokenVault:
    def __init__(self, target: str = TARGET) -> None:
        self.target = target

    def save(self, collection: str, token: str) -> None:
        api = _api()
        blob = token.encode("utf-8")
        buffer = (ctypes.c_ubyte * len(blob)).from_buffer_copy(blob)
        credential = _Credential(Type=_GENERIC, TargetName=self.target, UserName=collection,
                                 CredentialBlobSize=len(blob),
                                 CredentialBlob=ctypes.cast(buffer, ctypes.POINTER(ctypes.c_ubyte)),
                                 Persist=_PERSIST_LOCAL_MACHINE)
        if not api.CredWriteW(ctypes.byref(credential), 0):
            raise _failed("save")

    def load(self, collection: str) -> str | None:
        """The saved token, or None when there is none for this collection address."""
        api = _api()
        found = ctypes.POINTER(_Credential)()
        if not api.CredReadW(self.target, _GENERIC, 0, ctypes.byref(found)):
            if ctypes.get_last_error() == _NOT_FOUND:
                return None
            raise _failed("read")
        try:
            credential = found.contents
            if credential.UserName != collection:
                return None
            return ctypes.string_at(credential.CredentialBlob, credential.CredentialBlobSize).decode("utf-8")
        finally:
            api.CredFree(found)

    def remove(self) -> None:
        if not _api().CredDeleteW(self.target, _GENERIC, 0) and ctypes.get_last_error() != _NOT_FOUND:
            raise _failed("remove")


def client_for(connection, vault: TokenVault) -> tuple[TfsClient | None, str]:
    """A client for the saved connection (a TfsConnection or None), or None and why there is none."""
    if connection is None:
        return None, "There is no TFS connection. Open Tools → TFS connection."
    try:
        token = vault.load(connection.collection_url)
    except CredentialError as error:
        return None, str(error)
    if not token:
        return None, "No saved token. Open Tools → TFS connection and paste one."
    return TfsClient(connection.collection_url, connection.project, token, connection.api_version or VERSIONS[-1]), ""
