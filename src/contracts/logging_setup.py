"""Unified rotating logging, secret redaction, and crash reporting hooks."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
import faulthandler
import logging
from logging.handlers import RotatingFileHandler
from pathlib import Path
import re
import sys
import threading
from typing import Any

_BEIJING = timezone(timedelta(hours=8))
_DEFAULT_MAX_BYTES = 10 * 1024 * 1024
_DEFAULT_BACKUP_COUNT = 5

_REDACTION_PATTERNS: tuple[tuple[re.Pattern[str], str], ...] = (
    (re.compile(r"(access_token=)[^&\s\"']+"), r"\1***"),
    (re.compile(r"(sign=)[^&\s\"']+"), r"\1***"),
    (re.compile(r"(Bearer\s+)[A-Za-z0-9._-]{10,}", re.IGNORECASE), r"\1***"),
    (re.compile(r"\bsk-[A-Za-z0-9_-]{16,}\b"), "sk-***"),
    (
        re.compile(
            r'(["\']?(?:password|passwd|pwd|secret|token|webhook|api_key|bundled_api_key)["\']?\s*[:=]\s*["\']?)([^"\'\s,;]+)',
            re.IGNORECASE,
        ),
        r"\1***",
    ),
)

_configured_lock = threading.Lock()
_configured_handlers: dict[str, RotatingFileHandler] = {}
_crash_file_handles: dict[str, Any] = {}
_hooks_installed = False
_orig_sys_excepthook = sys.excepthook
_orig_threading_excepthook = getattr(threading, "excepthook", None)


def redact_sensitive_text(text: str) -> str:
    """Mask common credential tokens, secrets, and webhook parameters from text."""
    result = text
    for pattern, replacement in _REDACTION_PATTERNS:
        result = pattern.sub(replacement, result)
    return result


class _BeijingFormatter(logging.Formatter):
    def formatTime(self, record: logging.LogRecord, datefmt: str | None = None) -> str:
        dt = datetime.fromtimestamp(record.created, tz=_BEIJING)
        if datefmt:
            return dt.strftime(datefmt)
        return dt.strftime("%Y-%m-%d %H:%M:%S")


class _RedactingFilter(logging.Filter):
    def filter(self, record: logging.LogRecord) -> bool:
        if isinstance(record.msg, str):
            try:
                rendered = record.getMessage()
            except Exception:
                rendered = record.msg
            redacted = redact_sensitive_text(rendered)
            if redacted != rendered:
                record.msg = redacted
                record.args = ()
        return True


def infer_log_level_from_message(msg: str) -> int:
    """Map legacy workbench bracket prefixes to standard logging levels."""
    stripped = msg.lstrip()
    if stripped.startswith(("[ERROR]", "[CRITICAL]", "[FATAL]")):
        return logging.ERROR
    if stripped.startswith("[WARN]") or stripped.startswith("[WARNING]"):
        return logging.WARNING
    if stripped.startswith("[DEBUG]"):
        return logging.DEBUG
    return logging.INFO


def _install_crash_hooks(logger: logging.Logger) -> None:
    global _hooks_installed
    if _hooks_installed:
        return
    _hooks_installed = True

    def _sys_hook(exc_type, exc_value, exc_tb) -> None:
        if issubclass(exc_type, KeyboardInterrupt):
            _orig_sys_excepthook(exc_type, exc_value, exc_tb)
            return
        try:
            logger.critical(
                "Unhandled exception in main thread",
                exc_info=(exc_type, exc_value, exc_tb),
            )
        except Exception:
            pass
        _orig_sys_excepthook(exc_type, exc_value, exc_tb)

    sys.excepthook = _sys_hook

    if _orig_threading_excepthook is not None:

        def _thread_hook(args: threading.ExceptHookArgs) -> None:
            if args.exc_type is SystemExit:
                return
            thread_name = args.thread.name if args.thread is not None else "unknown"
            try:
                exc_info = (args.exc_type, args.exc_value, args.exc_traceback) if args.exc_value is not None else None
                logger.critical(
                    "Unhandled exception in thread %s",
                    thread_name,
                    exc_info=exc_info,
                )
            except Exception:
                pass
            _orig_threading_excepthook(args)

        threading.excepthook = _thread_hook


def configure_runtime_logging(
    log_file: str | Path,
    *,
    level: str | int = "INFO",
    max_bytes: int = _DEFAULT_MAX_BYTES,
    backup_count: int = _DEFAULT_BACKUP_COUNT,
    crash_file: str | Path | None = None,
    logger_name: str = "wh_helper",
    install_hooks: bool = True,
) -> logging.Logger:
    """Configure a rotating UTF-8 file logger with redaction and optional crash hooks."""
    resolved_log = Path(log_file).expanduser().resolve(strict=False)
    resolved_log.parent.mkdir(parents=True, exist_ok=True)
    handler_key = f"{logger_name}:{resolved_log}"

    resolved_level = getattr(logging, str(level).upper(), logging.INFO) if isinstance(level, str) else int(level)

    logger = logging.getLogger(logger_name)
    logger.setLevel(resolved_level)

    with _configured_lock:
        existing = _configured_handlers.get(handler_key)
        if existing is None or existing not in logger.handlers:
            handler = RotatingFileHandler(
                resolved_log,
                maxBytes=max(1024, int(max_bytes)),
                backupCount=max(1, int(backup_count)),
                encoding="utf-8",
            )
            handler.setLevel(resolved_level)
            handler.setFormatter(
                _BeijingFormatter("[%(asctime)s] [%(levelname)s] [%(threadName)s] %(name)s: %(message)s")
            )
            handler.addFilter(_RedactingFilter())
            logger.addHandler(handler)
            _configured_handlers[handler_key] = handler
        else:
            existing.setLevel(resolved_level)

        if crash_file is not None:
            resolved_crash = Path(crash_file).expanduser().resolve(strict=False)
            crash_key = str(resolved_crash)
            if crash_key not in _crash_file_handles:
                try:
                    resolved_crash.parent.mkdir(parents=True, exist_ok=True)
                    fh = resolved_crash.open("a", encoding="utf-8")
                    faulthandler.enable(file=fh, all_threads=True)
                    _crash_file_handles[crash_key] = fh
                except Exception:
                    pass

        if install_hooks:
            _install_crash_hooks(logger)

    return logger


def close_runtime_logging(logger_name: str | None = None) -> None:
    """Flush and detach managed rotating handlers (primarily for tests/clean shutdown)."""
    with _configured_lock:
        keys = [k for k in _configured_handlers if logger_name is None or k.startswith(f"{logger_name}:")]
        for key in keys:
            name = key.split(":", 1)[0]
            handler = _configured_handlers.pop(key)
            logger = logging.getLogger(name)
            try:
                handler.flush()
                handler.close()
            except Exception:
                pass
            if handler in logger.handlers:
                logger.removeHandler(handler)
