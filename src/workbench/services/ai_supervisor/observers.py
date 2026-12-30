"""Pure-stdlib read-only observers and popup suggestion recorder for AI supervisor (zero Qt)."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
import json
import os
from pathlib import Path
import re
import shutil
import socket
import subprocess
import sys
import time
from typing import Any, Mapping, Sequence
from urllib.parse import urlsplit

from contracts.logging_setup import redact_sensitive_text
from contracts.paths import resolve_app_path

_BEIJING = timezone(timedelta(hours=8))
_USER_HOME_PATH_RE = re.compile(r"([A-Za-z]:[\\/])?Users[\\/][^\\/]+", re.IGNORECASE)
_ACCOUNT_INLINE_RE = re.compile(
    r"(?i)(\baccount\s*=\s*|已连接用户账户\s*[:：]?\s*|预期账号\s*[:：]?\s*|模拟账号\s*[:：]?\s*)([0-9A-Za-z*_-]{4,})"
)

_LOG_SOURCE_FILES: dict[str, str] = {
    "workbench": "workbench_runtime.log",
    "ctp_worker": "ctp_worker.log",
    "crash": "crash.log",
    "ai_remediation": "ai_remediation.log",
}


def sanitize_observer_text(text: str) -> str:
    """Redact credentials, API keys, user home paths, and inline account IDs."""
    out = redact_sensitive_text(str(text or ""))
    out = _USER_HOME_PATH_RE.sub("<USER_HOME>", out)
    out = _ACCOUNT_INLINE_RE.sub(
        lambda m: m.group(0) if "*" in m.group(2) else f"{m.group(1)}{m.group(2)[:2]}***{m.group(2)[-2:]}",
        out,
    )
    return out


def read_sanitized_logs(
    local_dir: Path,
    *,
    source: str = "workbench",
    level: str = "",
    keyword: str = "",
    limit: int = 80,
    max_tail_bytes: int = 256 * 1024,
) -> dict[str, Any]:
    """Read and filter the sanitized tail of a whitelisted local runtime log file."""
    clean_source = str(source or "workbench").strip().lower()
    filename = _LOG_SOURCE_FILES.get(clean_source)
    if filename is None:
        return {
            "ok": False,
            "code": "E_LOG_SOURCE_INVALID",
            "message": f"不支持的日志来源 {source!r}，仅允许 {sorted(_LOG_SOURCE_FILES)}",
        }
    log_path = Path(local_dir) / filename
    if not log_path.is_file():
        return {
            "ok": True,
            "source": clean_source,
            "exists": False,
            "total_matched": 0,
            "lines": [],
            "message": f"日志文件 {filename} 尚未生成",
        }

    clamped_limit = max(1, min(200, int(limit or 80)))
    clean_level = str(level or "").strip().upper()
    clean_kw = str(keyword or "").strip().lower()

    try:
        size = log_path.stat().st_size
        with log_path.open("rb") as fh:
            if size > max_tail_bytes:
                fh.seek(size - max_tail_bytes)
            raw_bytes = fh.read()
        text = raw_bytes.decode("utf-8", errors="replace")
    except OSError as exc:
        return {
            "ok": False,
            "code": "E_TOOL_ERROR",
            "message": sanitize_observer_text(f"读取日志失败: {exc}"),
        }

    all_lines = text.splitlines()
    matched: list[str] = []
    for line in all_lines:
        if clean_level and f"[{clean_level}]" not in line.upper() and f" {clean_level} " not in line.upper():
            continue
        if clean_kw and clean_kw not in line.lower():
            continue
        matched.append(sanitize_observer_text(line)[:320])

    tail = matched[-clamped_limit:]
    return {
        "ok": True,
        "source": clean_source,
        "exists": True,
        "file_size_bytes": size,
        "total_matched": len(matched),
        "returned": len(tail),
        "lines": tail,
    }


def _parse_tcp_front(url: str) -> tuple[str, int] | None:
    raw = str(url or "").strip()
    if not raw:
        return None
    if "://" not in raw:
        raw = f"tcp://{raw}"
    parsed = urlsplit(raw)
    if parsed.scheme.lower() not in {"tcp", "ssl"} or not parsed.hostname or not parsed.port:
        return None
    return parsed.hostname, int(parsed.port)


def probe_ctp_endpoints(
    primary_front: str,
    fallback_fronts: Sequence[str] = (),
    *,
    flow_dir: Path | None = None,
    timeout: float = 1.5,
    connect_fn: Any | None = None,
) -> dict[str, Any]:
    """Read-only TCP reachability probe for configured primary and fallback CTP MD fronts."""
    ordered: list[str] = []
    for candidate in (primary_front, *fallback_fronts):
        s = str(candidate or "").strip()
        if s and s not in ordered:
            ordered.append(s)

    endpoints: list[dict[str, Any]] = []
    clamped_timeout = max(0.2, min(5.0, float(timeout)))
    for url in ordered:
        parsed = _parse_tcp_front(url)
        if parsed is None:
            endpoints.append(
                {
                    "url": url,
                    "is_primary": url == primary_front,
                    "reachable": False,
                    "error": "INVALID_URL",
                }
            )
            continue
        host, port = parsed
        t0 = time.monotonic()
        try:
            if connect_fn is not None:
                connect_fn((host, port), clamped_timeout)
            else:
                with socket.create_connection((host, port), timeout=clamped_timeout):
                    pass
            endpoints.append(
                {
                    "url": url,
                    "host": host,
                    "port": port,
                    "is_primary": url == primary_front,
                    "reachable": True,
                    "latency_ms": int((time.monotonic() - t0) * 1000),
                }
            )
        except OSError as exc:
            endpoints.append(
                {
                    "url": url,
                    "host": host,
                    "port": port,
                    "is_primary": url == primary_front,
                    "reachable": False,
                    "latency_ms": int((time.monotonic() - t0) * 1000),
                    "error": type(exc).__name__,
                }
            )

    flow_info: dict[str, Any] = {"checked": False}
    if flow_dir is not None:
        fp = Path(flow_dir)
        is_ascii = all(ord(ch) < 128 for ch in str(fp))
        flow_info = {
            "checked": True,
            "exists": fp.is_dir(),
            "ascii_path": is_ascii,
            "writable": os.access(fp if fp.exists() else fp.parent, os.W_OK),
        }

    any_reachable = any(bool(ep.get("reachable")) for ep in endpoints)
    primary_reachable = any(bool(ep.get("is_primary") and ep.get("reachable")) for ep in endpoints)
    return {
        "ok": True,
        "primary_front": primary_front,
        "primary_reachable": primary_reachable,
        "any_reachable": any_reachable,
        "reachable_fallbacks": [ep["url"] for ep in endpoints if not ep.get("is_primary") and ep.get("reachable")],
        "endpoints": endpoints,
        "flow_dir": flow_info,
    }


def _check_json_file(path: Path) -> dict[str, Any]:
    info: dict[str, Any] = {
        "name": path.name,
        "exists": path.is_file(),
        "valid_json": False,
    }
    if not path.is_file():
        return info
    try:
        parsed = json.loads(path.read_text(encoding="utf-8-sig"))
        info["valid_json"] = isinstance(parsed, (dict, list))
        info["size_bytes"] = path.stat().st_size
    except Exception as exc:
        info["error"] = type(exc).__name__
    return info


def inspect_config_files(
    *,
    base_dir: Path,
    config_path: Path,
    config: Mapping[str, Any],
) -> dict[str, Any]:
    """Read-only structural health check of local config files, paths, and disk space (zero secrets)."""
    runtime_info = _check_json_file(Path(config_path))
    trade_rel = str(config.get("trade_file") or "config/trade.json")
    symbols_rel = str(config.get("symbols_file") or "config/symbols.json")
    trade_path = resolve_app_path(trade_rel, base=base_dir)
    symbols_path = resolve_app_path(symbols_rel, base=base_dir)

    wh6_cfg = (config.get("bridges") or {}).get("wh6") if isinstance(config.get("bridges"), Mapping) else {}
    wh6_cfg = wh6_cfg if isinstance(wh6_cfg, Mapping) else {}
    exe_raw = str(wh6_cfg.get("exe_path") or "").strip()
    exe_exists = bool(exe_raw and Path(exe_raw).is_file())
    cred_rel = str(wh6_cfg.get("credentials_file") or ".local/wh6_credentials.json")
    cred_path = resolve_app_path(cred_rel, base=base_dir)
    state_rel = str(config.get("state_file") or ".local/wh6-bridge/state.json")
    state_path = resolve_app_path(state_rel, base=base_dir)

    disk_free_mb: int | None = None
    try:
        usage = shutil.disk_usage(Path(base_dir))
        disk_free_mb = int(usage.free // (1024 * 1024))
    except OSError:
        disk_free_mb = None

    fallbacks = config.get("ctp_front_fallbacks")
    fallback_count = len(fallbacks) if isinstance(fallbacks, list) else 0

    return {
        "ok": True,
        "bridge": str(config.get("bridge") or "wh6"),
        "ctp_front_configured": bool(str(config.get("ctp_front") or "").strip()),
        "ctp_front": str(config.get("ctp_front") or ""),
        "ctp_front_fallbacks_count": fallback_count,
        "files": {
            "runtime": runtime_info,
            "trade": _check_json_file(trade_path),
            "symbols": _check_json_file(symbols_path),
        },
        "wh6": {
            "exe_path_configured": bool(exe_raw),
            "exe_path_exists": exe_exists,
            "credentials_file_exists": cred_path.is_file(),
            "expected_account_configured": bool(str(wh6_cfg.get("expected_account") or "").strip()),
        },
        "state_file_exists": state_path.is_file(),
        "disk_free_mb": disk_free_mb,
        "disk_low_warning": bool(disk_free_mb is not None and disk_free_mb < 512),
    }


def append_popup_rule_suggestion(
    local_dir: Path,
    *,
    dialog_summary: Mapping[str, Any],
    method: str,
    button_text: str,
    reason: str,
    suggested_rule: str = "",
) -> Path | None:
    """Append a sanitized candidate PopupRule draft to `.local/ai_popup_suggestions.jsonl`."""
    out_path = Path(local_dir) / "ai_popup_suggestions.jsonl"
    title = sanitize_observer_text(str(dialog_summary.get("title") or ""))[:64]
    body_texts = [
        sanitize_observer_text(str(t))[:160] for t in (dialog_summary.get("body_texts") or []) if str(t or "").strip()
    ][:6]
    entry = {
        "at": datetime.now(_BEIJING).isoformat(timespec="seconds"),
        "class_name": str(dialog_summary.get("class_name") or ""),
        "title": title,
        "body_texts": body_texts,
        "button_labels": list(dialog_summary.get("button_labels") or []),
        "dismiss_method": str(method or ""),
        "dismiss_button": str(button_text or ""),
        "reason": sanitize_observer_text(reason)[:240],
        "suggested_rule_name": sanitize_observer_text(suggested_rule)[:64],
        "draft_popup_rule": {
            "category": "SAFE_DISMISS",
            "title_keywords": [title] if title else [],
            "body_keywords": body_texts[:2],
            "dismiss_buttons": [button_text] if button_text else [],
            "allow_wm_close": method == "wm_close",
        },
    }
    try:
        out_path.parent.mkdir(parents=True, exist_ok=True)
        with out_path.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(entry, ensure_ascii=False) + "\n")
        return out_path
    except OSError:
        return None


def inspect_wh6_crash_events(
    *,
    lookback_hours: int = 24,
    limit: int = 10,
    runner: Any | None = None,
) -> dict[str, Any]:
    """Read-only lookup of Windows Application Error 1000 events for mytrader_wh.exe / WH_Helper.exe."""
    clamped_hours = max(1, min(168, int(lookback_hours or 24)))
    clamped_limit = max(1, min(30, int(limit or 10)))
    if runner is None and sys.platform != "win32":
        return {
            "ok": True,
            "supported": False,
            "events": [],
            "message": "非 Windows 环境，跳过应用程序事件日志查询",
        }

    ps_script = (
        f"$since = (Get-Date).AddHours(-{clamped_hours}); "
        "$rows = @(Get-EventLog -LogName Application -EntryType Error -After $since -Newest 200 "
        "-ErrorAction SilentlyContinue | Where-Object { "
        "$_.EventID -eq 1000 -and ($_.Message -match 'mytrader_wh\\.exe|WH_Helper\\.exe') "
        f"}} | Select-Object -First {clamped_limit} | ForEach-Object {{ "
        "$msg = [string]$_.Message; "
        "$app = if ($msg -match 'Faulting application name:\\s*([^,\\r\\n]+)') { $Matches[1].Trim() } else { '' }; "
        "$mod = if ($msg -match 'Faulting module name:\\s*([^,\\r\\n]+)') { $Matches[1].Trim() } else { '' }; "
        "$exc = if ($msg -match 'Exception code:\\s*(0x[0-9a-fA-F]+)') { $Matches[1].Trim() } else { '' }; "
        "$off = if ($msg -match 'Fault offset:\\s*(0x[0-9a-fA-F]+)') { $Matches[1].Trim() } else { '' }; "
        "$pidh = if ($msg -match 'Faulting process id:\\s*(0x[0-9a-fA-F]+)') { $Matches[1].Trim() } else { '' }; "
        "[PSCustomObject]@{ time=$_.TimeGenerated.ToString('s'); app=$app; fault_module=$mod; "
        "exception_code=$exc; fault_offset=$off; pid_hex=$pidh } }); "
        "$rows | ConvertTo-Json -Compress"
    )
    try:
        if runner is not None:
            raw_out = runner(ps_script)
        else:
            proc = subprocess.run(
                ["powershell", "-NoProfile", "-NonInteractive", "-Command", ps_script],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=6.0,
                check=False,
            )
            if proc.returncode != 0:
                return {
                    "ok": False,
                    "code": "E_CRASH_LOG_UNAVAILABLE",
                    "events": [],
                    "message": sanitize_observer_text(f"读取事件日志失败 (rc={proc.returncode})"),
                }
            raw_out = proc.stdout or ""
    except subprocess.TimeoutExpired:
        return {
            "ok": False,
            "code": "E_CRASH_LOG_TIMEOUT",
            "events": [],
            "message": "查询 Windows 应用程序事件日志超时 (>6.0s)",
        }
    except Exception as exc:
        return {
            "ok": False,
            "code": "E_CRASH_LOG_UNAVAILABLE",
            "events": [],
            "message": sanitize_observer_text(f"查询事件日志异常: {type(exc).__name__}"),
        }

    text = str(raw_out or "").strip()
    if not text:
        return {"ok": True, "supported": True, "count": 0, "lookback_hours": clamped_hours, "events": []}
    try:
        parsed = json.loads(text)
    except Exception:
        return {
            "ok": False,
            "code": "E_CRASH_LOG_PARSE",
            "events": [],
            "message": "事件日志 JSON 解析失败",
        }
    items = parsed if isinstance(parsed, list) else ([parsed] if isinstance(parsed, dict) else [])
    events: list[dict[str, str]] = []
    for item in items[:clamped_limit]:
        if not isinstance(item, Mapping):
            continue
        events.append(
            {
                "time": sanitize_observer_text(str(item.get("time") or ""))[:32],
                "app": sanitize_observer_text(str(item.get("app") or ""))[:64],
                "fault_module": sanitize_observer_text(str(item.get("fault_module") or ""))[:64],
                "exception_code": sanitize_observer_text(str(item.get("exception_code") or ""))[:24],
                "fault_offset": sanitize_observer_text(str(item.get("fault_offset") or ""))[:24],
                "pid_hex": sanitize_observer_text(str(item.get("pid_hex") or ""))[:24],
            }
        )
    return {
        "ok": True,
        "supported": True,
        "lookback_hours": clamped_hours,
        "count": len(events),
        "events": events,
    }
