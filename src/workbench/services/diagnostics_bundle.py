"""One-click sanitized diagnostics bundle exporter (zero Qt dependencies)."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
import hashlib
import json
import os
from pathlib import Path
import platform
import re
import sys
from typing import Any, Mapping, Sequence
import zipfile

from contracts import load_build_info, redact_sensitive_text, resolve_app_path
from strategy_core.state import StateStore

_BEIJING = timezone(timedelta(hours=8))
_MAX_LOG_TAIL_BYTES = 5 * 1024 * 1024
_FORBIDDEN_FILE_PATTERNS = (
    re.compile(r"wh6_credentials.*\.json$", re.IGNORECASE),
    re.compile(r"dingtalk\.(?:json|tmp.*)$", re.IGNORECASE),
    re.compile(r"alerts\.json$", re.IGNORECASE),
    re.compile(r"ai_supervisor(?:_release)?\.(?:json|tmp.*)$", re.IGNORECASE),
    re.compile(r"ai_remediation_state\.(?:json|tmp.*)$", re.IGNORECASE),
    re.compile(r"recovery_resume_token\.(?:json|tmp.*)$", re.IGNORECASE),
    re.compile(r"\.(?:key|pem|pfx|p12)$", re.IGNORECASE),
)
_SENSITIVE_KEY_SUBSTRINGS = (
    "password",
    "passwd",
    "pwd",
    "secret",
    "token",
    "webhook",
    "api_key",
    "account",
    "investor_id",
    "user_id",
)
_USER_HOME_PATH_RE = re.compile(r"([A-Za-z]:[\\/])?Users[\\/][^\\/]+", re.IGNORECASE)
_INLINE_ACCOUNT_RE = re.compile(
    r"(?i)(\baccount\s*=\s*|已连接用户账户\s*[:：]?\s*|预期账号\s*[:：]?\s*|模拟账号\s*[:：]?\s*)([0-9A-Za-z*_-]{4,})"
)
_DIAG_ACCOUNT_LABEL_KEYWORDS = ("账号", "account", "账户检测说明")


@dataclass(frozen=True)
class BundleReport:
    """Summary returned after writing a diagnostics ZIP archive."""

    output_path: Path
    included_files: tuple[str, ...]
    redacted_fields: tuple[str, ...]
    total_bytes: int


def _is_forbidden_name(name: str) -> bool:
    return any(p.search(name) for p in _FORBIDDEN_FILE_PATTERNS)


def _mask_account_like(value: str) -> str:
    s = value.strip()
    if not s:
        return ""
    if len(s) <= 4:
        return "***"
    return f"{s[:2]}***{s[-2:]}"


def _is_sensitive_key(key: str) -> bool:
    k_lower = key.lower()
    return any(tok in k_lower for tok in _SENSITIVE_KEY_SUBSTRINGS)


def _sanitize_free_text(text: str, redacted: set[str] | None = None, *, label: str = "text") -> str:
    out = redact_sensitive_text(text)
    if out != text and redacted is not None:
        redacted.add(label)
    if "users\\" in out.lower() or "users/" in out.lower():
        replaced = _USER_HOME_PATH_RE.sub("<USER_HOME>", out)
        if replaced != out:
            out = replaced
            if redacted is not None:
                redacted.add("local_user_path")

    def _mask_inline_acct(m: re.Match[str]) -> str:
        prefix, val = m.group(1), m.group(2)
        if "*" in val:
            return m.group(0)
        if redacted is not None:
            redacted.add("account_id")
        return f"{prefix}{_mask_account_like(val)}"

    return _INLINE_ACCOUNT_RE.sub(_mask_inline_acct, out)


def _sanitize_value(key: str, value: Any, redacted: set[str]) -> Any:
    k_lower = key.lower()
    if _is_sensitive_key(k_lower) and isinstance(value, str) and value.strip():
        redacted.add(key)
        return _mask_account_like(value) if ("account" in k_lower or "id" in k_lower) else "***"
    if isinstance(value, dict):
        return {str(k): _sanitize_value(str(k), v, redacted) for k, v in value.items()}
    if isinstance(value, list):
        return [_sanitize_value(key, item, redacted) for item in value]
    if isinstance(value, str):
        return _sanitize_free_text(value, redacted, label=key)
    return value


def _read_sanitized_log_tail(path: Path, max_bytes: int = _MAX_LOG_TAIL_BYTES) -> str:
    size = path.stat().st_size
    truncated = False
    with path.open("rb") as fh:
        if size > max_bytes:
            fh.seek(size - max_bytes)
            truncated = True
        raw = fh.read()
    text = raw.decode("utf-8", errors="replace")
    if truncated:
        first_nl = text.find("\n")
        if first_nl != -1:
            text = text[first_nl + 1 :]
        text = f"[... truncated to last {max_bytes} bytes of {size} bytes ...]\n{text}"
    return _sanitize_free_text(text)


def _summarize_state(state_path: Path) -> dict[str, Any]:
    store = StateStore(state_path)
    meta = store.read_metadata()
    summary: dict[str, Any] = {
        "file_name": state_path.name,
        **meta,
        "symbols_with_position": 0,
        "symbols_with_pending_order": 0,
        "symbols_with_day_stop": 0,
        "total_fills": 0,
        "pending_statuses": [],
        "day_stop_details": {},
        "symbol_summaries": {},
    }
    if meta["exists"] and not meta["corrupted"]:
        try:
            symbols = store.load()
            summary["symbol_count"] = len(symbols)
            pending_statuses: list[dict[str, str]] = []
            day_stop_details: dict[str, str] = {}
            symbol_summaries: dict[str, dict[str, Any]] = {}
            for cid, st in symbols.items():
                if not isinstance(st, dict):
                    continue
                pos = st.get("position")
                has_pos = isinstance(pos, dict)
                if has_pos:
                    summary["symbols_with_position"] += 1
                pending = st.get("pending_order")
                has_pending = isinstance(pending, dict)
                if has_pending:
                    summary["symbols_with_pending_order"] += 1
                    pending_statuses.append(
                        {
                            "contract": cid,
                            "status": str(pending.get("status") or "UNKNOWN"),
                        }
                    )
                is_day_stop = bool(st.get("day_stop"))
                day_stop_reason = st.get("day_stop_reason")
                if is_day_stop:
                    summary["symbols_with_day_stop"] += 1
                    day_stop_details[cid] = redact_sensitive_text(str(day_stop_reason or "DAY_STOP"))
                fills = st.get("fills")
                fill_count = len(fills) if isinstance(fills, list) else 0
                summary["total_fills"] += fill_count
                cp = st.get("close_plan")
                cp_status = str(cp.get("status")) if isinstance(cp, dict) and cp.get("status") is not None else None
                symbol_summaries[cid] = {
                    "trading_day": st.get("trading_day"),
                    "day_stop": is_day_stop,
                    "day_stop_reason": redact_sensitive_text(str(day_stop_reason)) if day_stop_reason else None,
                    "net_loss": str(st.get("net_loss") or "0"),
                    "stop_streak": int(st.get("stop_streak") or 0),
                    "target_count": int(st.get("target_count") or 0),
                    "daily_orders_count": int(st.get("daily_orders_count") or 0),
                    "last_signal_bar": st.get("last_signal_bar"),
                    "opening_observation_start": st.get("opening_observation_start"),
                    "has_position": has_pos,
                    "position_direction": pos.get("direction") if has_pos else None,
                    "position_actual_qty": pos.get("actual_qty", pos.get("owned")) if has_pos else None,
                    "position_target_max_qty": pos.get("target_max_qty", pos.get("owned")) if has_pos else None,
                    "has_pending_order": has_pending,
                    "pending_status": str(pending.get("status") or "UNKNOWN") if has_pending else None,
                    "pending_order_id": str(pending.get("order_id") or pending.get("native_id") or "").strip() or None
                    if has_pending
                    else None,
                    "pending_send_state": pending.get("send_state") if has_pending else None,
                    "pending_cancel_status": pending.get("cancel_status") if has_pending else None,
                    "pending_sync_missing": bool(pending.get("sync_missing", False)) if has_pending else False,
                    "pending_ttl_absent_confirm_count": int(pending.get("ttl_absent_confirm_count") or 0)
                    if has_pending
                    else 0,
                    "pending_cancel_attempts": int(pending.get("cancel_attempts") or 0) if has_pending else 0,
                    "close_plan_status": cp_status,
                    "startup_inferred_day": st.get("startup_inferred_day"),
                    "startup_inferred_source": st.get("startup_inferred_source"),
                    "fill_count": fill_count,
                }
            summary["pending_statuses"] = pending_statuses
            summary["day_stop_details"] = day_stop_details
            summary["symbol_summaries"] = symbol_summaries
        except Exception as exc:
            summary["load_error"] = _sanitize_free_text(f"{type(exc).__name__}: {exc}")
    return summary


def _ui_map_meta(base_dir: Path) -> dict[str, Any]:
    candidates = [
        resolve_app_path("src/bridges/wh6/ui_tree/wh6_ui_map.json", base=base_dir),
        resolve_app_path("_internal/bridges/wh6/ui_tree/wh6_ui_map.json", base=base_dir),
    ]
    for p in candidates:
        if p.is_file():
            raw = p.read_bytes()
            try:
                parsed = json.loads(raw.decode("utf-8-sig"))
                nodes = parsed.get("nodes") if isinstance(parsed, dict) else None
                node_count = len(nodes) if isinstance(nodes, (list, dict)) else None
            except Exception:
                node_count = None
            return {
                "found": True,
                "sha256": hashlib.sha256(raw).hexdigest(),
                "bytes": len(raw),
                "node_count": node_count,
            }
    return {"found": False}


def export_diagnostics_bundle(
    output_path: str | Path,
    *,
    base_dir: Path,
    config: Mapping[str, Any],
    state_file: Path,
    diagnostics_rows: Sequence[tuple[str, str]] = (),
    feed_status: Mapping[str, Any] | None = None,
    log_file: Path | None = None,
    extra_meta: Mapping[str, Any] | None = None,
    extra_text_files: Mapping[str, str] | None = None,
) -> BundleReport:
    """Export a sanitized ZIP diagnostics bundle excluding credentials and secrets."""
    dest = Path(output_path).expanduser().resolve(strict=False)
    dest.parent.mkdir(parents=True, exist_ok=True)
    redacted_fields: set[str] = set()
    included: list[str] = []

    sanitized_config = _sanitize_value("config", dict(config), redacted_fields)
    sanitized_diag_rows: list[list[str]] = []
    for k, v in diagnostics_rows:
        label_str = str(k)
        val_str = str(v)
        label_lower = label_str.lower()
        if any(tok in label_lower for tok in ("当前登录账号", "预期账号")) and val_str.strip() and "*" not in val_str:
            redacted_fields.add("account_id")
            clean_val = _mask_account_like(val_str)
        else:
            clean_val = _sanitize_free_text(val_str, redacted_fields, label=label_str)
        sanitized_diag_rows.append([label_str, clean_val])
    state_summary = _summarize_state(state_file)
    ui_map_info = _ui_map_meta(base_dir)
    build_info = load_build_info()

    with zipfile.ZipFile(dest, mode="w", compression=zipfile.ZIP_DEFLATED) as zf:

        def _write_json(arcname: str, obj: Any) -> None:
            zf.writestr(arcname, json.dumps(obj, ensure_ascii=False, indent=2) + "\n")
            included.append(arcname)

        _write_json(
            "diagnostics_snapshot.json",
            {
                "rows": sanitized_diag_rows,
                "feed_status": _sanitize_value("feed_status", dict(feed_status or {}), redacted_fields),
                "extra_meta": _sanitize_value("extra_meta", dict(extra_meta or {}), redacted_fields),
            },
        )
        _write_json("config_sanitized.json", sanitized_config)
        _write_json("state_summary.json", state_summary)
        _write_json("wh6_ui_map_meta.json", ui_map_info)

        # Collect log files safely from .local/ and explicit log_file directory
        candidate_logs: dict[str, Path] = {}
        log_dirs = [base_dir / ".local"]
        if log_file is not None:
            log_dirs.append(log_file.parent)
        for d in log_dirs:
            if not d.is_dir():
                continue
            for p in sorted(d.glob("*.log*")):
                if not p.is_file() or _is_forbidden_name(p.name):
                    continue
                if any(
                    p.name.startswith(prefix)
                    for prefix in ("workbench_runtime.log", "ctp_worker.log", "crash.log", "ctp_worker_crash.log")
                ) or (log_file is not None and p.name.startswith(log_file.name)):
                    candidate_logs[p.name] = p

        for name, p in sorted(candidate_logs.items()):
            arcname = f"logs/{name}"
            zf.writestr(arcname, _read_sanitized_log_tail(p))
            included.append(arcname)

        if extra_text_files:
            for arcname, raw_text in sorted(extra_text_files.items()):
                clean_arc = str(arcname).lstrip("/\\").replace("\\", "/")
                if not clean_arc or ".." in clean_arc.split("/") or _is_forbidden_name(Path(clean_arc).name):
                    continue
                zf.writestr(clean_arc, _sanitize_free_text(str(raw_text or ""), redacted_fields, label=clean_arc))
                included.append(clean_arc)

        manifest = {
            "exported_at": datetime.now(_BEIJING).isoformat(timespec="seconds"),
            "build": build_info,
            "python": sys.version,
            "platform": platform.platform(),
            "frozen": bool(getattr(sys, "frozen", False)),
            "redacted_fields": sorted(redacted_fields),
            "excluded_patterns": [p.pattern for p in _FORBIDDEN_FILE_PATTERNS],
            "included_files": [*included, "manifest.json"],
        }
        _write_json("manifest.json", manifest)

    return BundleReport(
        output_path=dest,
        included_files=tuple(included),
        redacted_fields=tuple(sorted(redacted_fields)),
        total_bytes=dest.stat().st_size,
    )
