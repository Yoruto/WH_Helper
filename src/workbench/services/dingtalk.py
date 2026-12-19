"""DSV-compatible DingTalk robot notifications and Windows Credential Manager storage.

Ported from OnlineTrader (src/online_trader/desktop/dingtalk.py and WindowsVault in
src/online_trader/accounts.py) with zero PySide6 dependencies.
"""

from __future__ import annotations

import base64
import ctypes
from ctypes import wintypes
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
import hmac
import json
import os
from pathlib import Path
import re
from threading import BoundedSemaphore, Lock, Thread
import time
from typing import Any, Callable
from urllib.error import HTTPError, URLError
from urllib.parse import parse_qsl, quote_plus, urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener

_BEIJING = timezone(timedelta(hours=8))
_VAULT_TARGET = "WH_Helper/notifications/dingtalk"


class DingTalkSettingsError(ValueError):
    """Raised when DingTalk notification settings fail validation."""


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
        if not isinstance(password, str) or not password or len(password) > 1024:
            raise DingTalkSettingsError("凭据内容必须为非空字符串且不超过 1024 字符。")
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
            raise OSError(ctypes.get_last_error(), "无法将钉钉配置写入 Windows 凭据管理器")

    def get(self, target: str) -> dict[str, Any]:
        pointer = ctypes.POINTER(self._Credential)()
        if not self.api.CredReadW(target, 1, 0, ctypes.byref(pointer)):
            err = ctypes.get_last_error()
            if err == 1168:  # ERROR_NOT_FOUND
                return {}
            raise OSError(err, "无法从 Windows 凭据管理器读取钉钉配置")
        try:
            size = pointer.contents.CredentialBlobSize
            if not 1 <= size <= 8192:
                raise DingTalkSettingsError("已保存的钉钉凭据大小非法。")
            raw = ctypes.string_at(pointer.contents.CredentialBlob, size)
            data = json.loads(raw.decode("utf-8"))
            if not isinstance(data, dict):
                raise DingTalkSettingsError("已保存的钉钉凭据格式非法。")
            return data
        finally:
            self.api.CredFree(pointer)

    def delete(self, target: str) -> None:
        if not self.api.CredDeleteW(target, 1, 0) and ctypes.get_last_error() != 1168:
            raise OSError(ctypes.get_last_error(), "无法从 Windows 凭据管理器删除钉钉配置")


@dataclass(frozen=True, repr=False)
class DingTalkSettings:
    """Validated DingTalk custom robot configuration (secrets hidden from repr)."""

    enabled: bool = False
    webhook: str = ""
    secret: str = ""
    mobiles: tuple[str, ...] = ()
    throttle_seconds: int = 10

    @classmethod
    def parse(
        cls,
        enabled: bool,
        webhook: str,
        secret: str = "",
        mobiles: str | tuple[str, ...] | list[str] = "",
        throttle_seconds: int = 10,
    ) -> DingTalkSettings:
        webhook_s = str(webhook or "").strip()
        secret_s = str(secret or "").strip()
        try:
            url = urlsplit(webhook_s)
            query = parse_qsl(url.query, keep_blank_values=True, strict_parsing=True)
        except ValueError:
            raise DingTalkSettingsError("请填写完整的钉钉机器人 Webhook。") from None
        if webhook_s and (
            len(webhook_s) > 1024
            or any(ch.isspace() for ch in webhook_s)
            or url.scheme != "https"
            or url.netloc not in {"oapi.dingtalk.com", "oapi.dingtalk.com:443"}
            or url.path != "/robot/send"
            or url.fragment
            or len(query) != 1
            or query[0][0] != "access_token"
            or not query[0][1]
        ):
            raise DingTalkSettingsError("请填写完整的钉钉机器人 Webhook。")
        if type(enabled) is not bool or (enabled and not webhook_s):
            raise DingTalkSettingsError("启用前请填写钉钉机器人 Webhook。")
        if isinstance(mobiles, (tuple, list)):
            mobiles_text = ",".join(str(m) for m in mobiles)
        else:
            mobiles_text = str(mobiles or "")
        recipients = tuple(part.strip() for part in mobiles_text.split(",") if part.strip())
        if (
            len(secret_s.encode("utf-8")) > 256
            or len(mobiles_text) > 512
            or any(re.fullmatch(r"\+?[0-9]{1,18}", number) is None for number in recipients)
            or type(throttle_seconds) is not int
            or not 0 <= throttle_seconds <= 86400
        ):
            raise DingTalkSettingsError("请检查密钥、逗号分隔的手机号和节流秒数。")
        return cls(enabled, webhook_s, secret_s, recipients, throttle_seconds)

    def to_view_dict(self) -> dict[str, Any]:
        """Return fields safe to populate UI form controls (no logging)."""
        return {
            "enabled": self.enabled,
            "webhook": self.webhook,
            "secret": self.secret,
            "mobiles": ",".join(self.mobiles),
            "throttle_seconds": self.throttle_seconds,
        }


def _signed_url(config: DingTalkSettings, timestamp_ms: int) -> str:
    if not config.secret:
        return config.webhook
    secret = config.secret.encode("utf-8")
    message = str(timestamp_ms).encode("ascii") + b"\n" + secret
    sign = quote_plus(base64.b64encode(hmac.digest(secret, message, "sha256")))
    return f"{config.webhook}&timestamp={timestamp_ms}&sign={sign}"


class _NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def _post_robot(url: str, payload: dict[str, Any], timeout: float) -> Any:
    raw = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    request = Request(url, raw, {"Content-Type": "application/json; charset=utf-8"}, method="POST")
    with build_opener(_NoRedirect()).open(request, timeout=timeout) as response:
        body = response.read(8193)
        if len(body) > 8192:
            raise ValueError("DingTalk response exceeds capacity")
        return json.loads(body)


def send_dingtalk(
    config: DingTalkSettings,
    message: str,
    *,
    post: Callable[[str, dict[str, Any], float], Any] = _post_robot,
    clock: Callable[[], float] = time.time,
) -> tuple[bool, str]:
    """Send one DingTalk robot text message and return credential-free (ok, status_text)."""
    url = _signed_url(config, int(clock() * 1000))
    payload = {
        "msgtype": "text",
        "text": {"content": message},
        "at": {"atMobiles": list(config.mobiles), "isAtAll": False},
    }
    try:
        result = post(url, payload, 8)
    except HTTPError as error:
        return False, f"HTTP {error.code}"
    except (URLError, TimeoutError, OSError):
        return False, "连接钉钉失败或超时"
    except (ValueError, TypeError):
        return False, "钉钉响应格式无法识别"
    code = result.get("errcode") if isinstance(result, dict) else None
    if type(code) is int:
        return (True, "发送成功") if code == 0 else (False, f"钉钉返回错误码 {code}")
    return False, "钉钉响应格式无法识别"


class DingTalkNotifier:
    """Qt-free non-blocking DingTalk notification service with throttling and vault storage."""

    def __init__(
        self,
        *,
        vault: Any | None = None,
        vault_target: str = _VAULT_TARGET,
        sender: Callable[[DingTalkSettings, str], tuple[bool, str]] = send_dingtalk,
        monotonic: Callable[[], float] = time.monotonic,
        fallback_path: str | Path | None = None,
        on_result: Callable[[bool, str, bool], None] | None = None,
        initial_config: DingTalkSettings | None = None,
        allow_offscreen_send: bool = False,
    ) -> None:
        self._vault = vault
        self._vault_target = vault_target
        self._sender = sender
        self._monotonic = monotonic
        self._fallback_path = Path(fallback_path) if fallback_path is not None else None
        self._on_result = on_result
        self._allow_offscreen_send = allow_offscreen_send
        self._config: DingTalkSettings | None = initial_config
        self._last_sent: dict[tuple[str, str], float] = {}
        self._lock = Lock()
        self._slots = BoundedSemaphore(8)
        self._test_pending = False

    def _get_vault(self) -> Any | None:
        if self._vault is not None:
            return self._vault
        if os.name == "nt" and os.environ.get("QT_QPA_PLATFORM") != "offscreen":
            try:
                self._vault = WindowsVault()
                return self._vault
            except Exception:
                return None
        return None

    def _emit_result(self, ok: bool, info: str, test: bool) -> None:
        if self._on_result is not None:
            try:
                self._on_result(ok, info, test)
            except Exception:
                pass

    def current(self) -> DingTalkSettings:
        with self._lock:
            if self._config is not None:
                return self._config
        loaded = self._load_settings()
        with self._lock:
            if self._config is None:
                self._config = loaded
            return self._config

    def _load_settings(self) -> DingTalkSettings:
        vault = self._get_vault()
        if vault is not None:
            try:
                stored = vault.get(self._vault_target)
                if stored:
                    private = json.loads(stored["password"])
                    return DingTalkSettings.parse(
                        bool(private.get("enabled", False)),
                        str(stored.get("username", "")),
                        str(private.get("secret", "")),
                        str(private.get("mobiles", "")),
                        int(private.get("throttle_seconds", 10)),
                    )
            except Exception:
                self._emit_result(False, "读取钉钉设置失败，请重新保存。", False)
        if self._fallback_path is not None and self._fallback_path.is_file():
            try:
                data = json.loads(self._fallback_path.read_text(encoding="utf-8-sig"))
                if isinstance(data, dict):
                    return DingTalkSettings.parse(
                        bool(data.get("enabled", False)),
                        str(data.get("webhook", "")),
                        str(data.get("secret", "")),
                        data.get("mobiles", ""),
                        int(data.get("throttle_seconds", 10)),
                    )
            except Exception:
                self._emit_result(False, "读取本地钉钉配置失败，请重新保存。", False)
        return DingTalkSettings()

    def save(self, config: DingTalkSettings) -> tuple[bool, str]:
        vault = self._get_vault()
        try:
            if vault is not None:
                if config.webhook:
                    private = json.dumps(
                        {
                            "enabled": config.enabled,
                            "secret": config.secret,
                            "mobiles": ",".join(config.mobiles),
                            "throttle_seconds": config.throttle_seconds,
                        },
                        separators=(",", ":"),
                    )
                    vault.put(self._vault_target, config.webhook, private)
                else:
                    vault.delete(self._vault_target)
            elif self._fallback_path is not None:
                if config.webhook:
                    self._fallback_path.parent.mkdir(parents=True, exist_ok=True)
                    tmp = self._fallback_path.with_suffix(f".tmp.{os.getpid()}")
                    tmp.write_text(
                        json.dumps(config.to_view_dict(), ensure_ascii=False, indent=2),
                        encoding="utf-8",
                    )
                    os.replace(tmp, self._fallback_path)
                elif self._fallback_path.exists():
                    self._fallback_path.unlink(missing_ok=True)
            else:
                return False, "当前环境无法持久化钉钉设置。"
        except (DingTalkSettingsError, OSError):
            return False, "保存钉钉设置失败。"

        with self._lock:
            self._config = config
            self._last_sent.clear()
        return True, "钉钉通知设置已保存。"

    def notify(self, event: str, contract: str, message: str) -> bool:
        config = self.current()
        if not config.enabled or not config.webhook:
            return False
        key = (str(contract), str(event))
        now_mono = self._monotonic()
        with self._lock:
            previous = self._last_sent.get(key)
            if previous is not None and now_mono - previous < config.throttle_seconds:
                return False
        text = f"[WH_Helper] {datetime.now(_BEIJING):%H:%M:%S}\n{message}"
        if self._start(config, text, test=False):
            with self._lock:
                self._last_sent[key] = now_mono
            return True
        return False

    def send_test(self, config: DingTalkSettings) -> tuple[bool, str]:
        if not config.webhook:
            return False, "请先填写钉钉 Webhook。"
        message = (
            f"[测试] WH_Helper 钉钉通知测试\n"
            f"时间：{datetime.now(_BEIJING):%Y-%m-%d %H:%M:%S}\n"
            f"（收到这条说明 Webhook 可用）"
        )
        ok = self._start(config, message, test=True)
        return (True, "正在发送测试通知…") if ok else (False, "钉钉推送仍在进行或离屏模式已拦截。")

    def _start(self, config: DingTalkSettings, message: str, *, test: bool) -> bool:
        if (
            self._sender is send_dingtalk
            and not self._allow_offscreen_send
            and os.environ.get("QT_QPA_PLATFORM") == "offscreen"
        ):
            self._emit_result(False, "离屏工作台不发送钉钉推送。", test)
            return False
        with self._lock:
            if test and self._test_pending:
                return False
            if not self._slots.acquire(blocking=False):
                self._emit_result(False, "钉钉推送仍在进行，请稍后再试。", test)
                return False
            if test:
                self._test_pending = True

        def _deliver() -> None:
            try:
                ok, info = self._sender(config, message)
            except Exception:
                ok, info = False, "钉钉发送异常"
            finally:
                if test:
                    with self._lock:
                        self._test_pending = False
                self._slots.release()
            self._emit_result(ok, info, test)

        try:
            Thread(target=_deliver, daemon=True, name="dingtalk-notify").start()
        except RuntimeError:
            if test:
                with self._lock:
                    self._test_pending = False
            self._slots.release()
            self._emit_result(False, "无法启动钉钉推送。", test)
            return False
        return True
