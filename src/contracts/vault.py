"""Generic per-user Windows Credential Manager storage (zero external dependencies)."""

from __future__ import annotations

import ctypes
from ctypes import wintypes
import json
import os
from typing import Any


class VaultError(ValueError):
    """Raised when credential vault inputs or stored records are invalid."""


class WindowsVault:
    """Generic per-user Windows Credential Manager storage (zero external dependencies)."""

    def __repr__(self) -> str:
        return "WindowsVault(<masked>)"

    class _Credential(ctypes.Structure):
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

    def __init__(self) -> None:
        if os.name != "nt":
            raise OSError("WindowsVault is only supported on Windows")
        self.api = ctypes.WinDLL("advapi32", use_last_error=True)
        self.api.CredWriteW.argtypes = [ctypes.POINTER(self._Credential), wintypes.DWORD]
        self.api.CredWriteW.restype = wintypes.BOOL
        self.api.CredReadW.argtypes = [
            wintypes.LPCWSTR,
            wintypes.DWORD,
            wintypes.DWORD,
            ctypes.POINTER(ctypes.POINTER(self._Credential)),
        ]
        self.api.CredReadW.restype = wintypes.BOOL
        self.api.CredDeleteW.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD]
        self.api.CredDeleteW.restype = wintypes.BOOL
        self.api.CredFree.argtypes = [ctypes.c_void_p]

    def put(self, target: str, username: str, password: str) -> None:
        if not isinstance(password, str) or not password or len(password) > 2048:
            raise VaultError("凭据内容必须为非空字符串且不超过 2048 字符。")
        raw = json.dumps(
            {"username": username, "password": password},
            ensure_ascii=False,
            separators=(",", ":"),
        ).encode("utf-8")
        blob = (ctypes.c_ubyte * len(raw)).from_buffer_copy(raw)
        item = self._Credential()
        item.Type = 1  # CRED_TYPE_GENERIC
        item.TargetName = target
        item.UserName = "WH_Helper"
        item.CredentialBlobSize = len(raw)
        item.CredentialBlob = blob
        item.Persist = 2  # CRED_PERSIST_LOCAL_MACHINE (per-user roaming disabled)
        if not self.api.CredWriteW(ctypes.byref(item), 0):
            raise OSError(ctypes.get_last_error(), "无法将凭据写入 Windows 凭据管理器")

    def get(self, target: str) -> dict[str, Any]:
        pointer = ctypes.POINTER(self._Credential)()
        if not self.api.CredReadW(target, 1, 0, ctypes.byref(pointer)):
            err = ctypes.get_last_error()
            if err == 1168:  # ERROR_NOT_FOUND
                return {}
            raise OSError(err, "无法从 Windows 凭据管理器读取凭据")
        try:
            size = pointer.contents.CredentialBlobSize
            if not 1 <= size <= 8192:
                raise VaultError("已保存的凭据大小非法。")
            raw = ctypes.string_at(pointer.contents.CredentialBlob, size)
            data = json.loads(raw.decode("utf-8"))
            if not isinstance(data, dict):
                raise VaultError("已保存的凭据格式非法。")
            return data
        finally:
            self.api.CredFree(pointer)

    def delete(self, target: str) -> None:
        if not self.api.CredDeleteW(target, 1, 0) and ctypes.get_last_error() != 1168:
            raise OSError(ctypes.get_last_error(), "无法从 Windows 凭据管理器删除凭据")
