"""Shared process exit codes, lifecycle markers, and one-time recovery resume tokens."""

from __future__ import annotations

import json
import os
from pathlib import Path
import time
from typing import Any, Callable

EXIT_OK = 0
EXIT_ERROR = 2
EXIT_INSTANCE_CONFLICT = 3

# Managed bootstrap exit codes (ref OnlineTrader RESTART_FOR_UPDATE = 36)
RESTART_FOR_UPDATE = 36
RESTART_FOR_RECOVERY = 37
SHUTDOWN_FOR_RECOVERY = 38

MANAGED_RESTART_CODES = frozenset({RESTART_FOR_UPDATE, RESTART_FOR_RECOVERY})

ENV_UPDATE_READY = "WH_HELPER_UPDATE_READY"
ENV_UPDATE_DEFERRED = "WH_HELPER_UPDATE_DEFERRED"
ENV_UPDATE_DEFERRED_REASON = "WH_HELPER_UPDATE_DEFERRED_REASON"
ENV_VERSION_DIR = "WH_HELPER_VERSION_DIR"
ENV_RECOVERY_RESTARTED = "WH_HELPER_RECOVERY_RESTARTED"
ENV_RECOVERY_RESTART_HISTORY = "WH_HELPER_RECOVERY_RESTART_HISTORY"

RECOVERY_RESUME_TOKEN_FILENAME = "recovery_resume_token.json"
RECOVERY_RESUME_SCHEMA = "WH_HELPER_RECOVERY_RESUME/1"
DEFAULT_RECOVERY_RESUME_TTL_SECONDS = 120.0


def write_recovery_resume_token(
    local_dir: Path,
    *,
    bridge_name: str,
    reason: str = "",
    ttl_seconds: float = DEFAULT_RECOVERY_RESUME_TTL_SECONDS,
    clock: Callable[[], float] | None = None,
) -> Path:
    """Atomically issue a short-TTL one-time token authorizing post-recovery strategy auto-resume."""
    now = float((clock or time.time)())
    ttl = max(10.0, min(300.0, float(ttl_seconds)))
    target = Path(local_dir) / RECOVERY_RESUME_TOKEN_FILENAME
    target.parent.mkdir(parents=True, exist_ok=True)
    payload = {
        "schema": RECOVERY_RESUME_SCHEMA,
        "created_at": now,
        "expires_at": now + ttl,
        "bridge_name": str(bridge_name or "wh6").strip().lower(),
        "source_pid": os.getpid(),
        "reason": str(reason or "")[:200],
    }
    tmp = target.with_name(f"{target.name}.tmp.{os.getpid()}")
    tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    tmp.replace(target)
    return target


def clear_recovery_resume_token(local_dir: Path) -> None:
    """Revoke any pending recovery resume token (e.g. on manual stop or normal exit)."""
    target = Path(local_dir) / RECOVERY_RESUME_TOKEN_FILENAME
    try:
        if target.exists():
            target.unlink()
    except OSError:
        pass


def consume_recovery_resume_token(
    local_dir: Path,
    *,
    expected_bridge: str,
    clock: Callable[[], float] | None = None,
) -> dict[str, Any] | None:
    """Atomically consume (read and immediately delete) a one-time recovery resume token.

    Returns the token payload ONLY if it matches the schema, matches ``expected_bridge``,
    and has not expired. Always deletes the file on read so stale tokens never linger.
    """
    target = Path(local_dir) / RECOVERY_RESUME_TOKEN_FILENAME
    if not target.is_file():
        return None
    raw_text = ""
    try:
        raw_text = target.read_text(encoding="utf-8-sig")
    except OSError:
        return None
    finally:
        try:
            target.unlink()
        except OSError:
            pass

    try:
        parsed = json.loads(raw_text)
    except ValueError:
        return None
    if not isinstance(parsed, dict):
        return None
    if parsed.get("schema") != RECOVERY_RESUME_SCHEMA:
        return None

    now = float((clock or time.time)())
    try:
        expires_at = float(parsed.get("expires_at", 0.0))
    except (TypeError, ValueError):
        return None
    if now > expires_at:
        return None

    token_bridge = str(parsed.get("bridge_name") or "").strip().lower()
    if token_bridge != str(expected_bridge or "").strip().lower():
        return None

    return parsed
