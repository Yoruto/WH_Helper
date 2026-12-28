"""Pure-stdlib autonomous remediators for config, CTP front failover, expired symbols, and cleanup (zero Qt)."""

from __future__ import annotations

from datetime import date
import json
import os
from pathlib import Path
import shutil
import time
from typing import Any, Callable, Mapping, Sequence

from contracts.instruments import validate_symbol_metadata
from workbench.instrument_identity import validate_configured_contract
from workbench.services.ai_supervisor.backups import BackupError, ConfigBackupManager
from workbench.services.ai_supervisor.observers import probe_ctp_endpoints

_PROTECTED_LOCAL_NAMES = frozenset(
    {
        "state.json",
        "wh6_credentials.json",
        "wh6_credentials_release.json",
        "dingtalk.json",
        "alerts.json",
        "ai_supervisor.json",
        "ai_supervisor_release.json",
        "ai_remediation_state.json",
        "ai_remediation.log",
        "workbench_runtime.log",
        "ctp_worker.log",
        "crash.log",
    }
)


def _atomic_write_json(path: Path, payload: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f"{path.name}.tmp.{os.getpid()}")
    tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    tmp.replace(path)


def switch_ctp_front_safe(
    config_path: Path,
    config: Mapping[str, Any],
    *,
    target_front: str,
    backup_manager: ConfigBackupManager,
    reason: str = "",
    connect_fn: Callable[..., Any] | None = None,
) -> dict[str, Any]:
    """Switch `ctp_front` strictly within the configured `ctp_front_fallbacks` whitelist after TCP probe."""
    clean_target = str(target_front or "").strip()
    raw_fb = config.get("ctp_front_fallbacks")
    whitelist = [str(x).strip() for x in raw_fb if str(x).strip()] if isinstance(raw_fb, list) else []
    if not clean_target or clean_target not in whitelist:
        return {
            "ok": False,
            "code": "E_FRONT_NOT_WHITELISTED",
            "allowed_fallbacks": whitelist,
            "message": f"目标行情前置 {clean_target!r} 不在 config/runtime.json 预置的 ctp_front_fallbacks 白名单内",
        }

    probe = probe_ctp_endpoints(clean_target, (), timeout=1.5, connect_fn=connect_fn)
    if not probe.get("primary_reachable"):
        return {
            "ok": False,
            "code": "E_FRONT_UNREACHABLE",
            "probe": probe,
            "message": f"目标备用行情前置 {clean_target} TCP 探测不可达，已取消切换",
        }

    cfg_file = Path(config_path)
    if not cfg_file.is_file():
        return {"ok": False, "code": "E_TOOL_ERROR", "message": "runtime.json 不存在，无法切换前置"}

    raw_doc = json.loads(cfg_file.read_text(encoding="utf-8-sig"))
    if not isinstance(raw_doc, dict):
        return {"ok": False, "code": "E_SCHEMA", "message": "runtime.json 格式无效"}

    old_front = str(raw_doc.get("ctp_front") or "")
    backup = backup_manager.create_backup(cfg_file, tool_name="switch_ctp_front", reason=reason or clean_target)
    raw_doc["ctp_front"] = clean_target
    _atomic_write_json(cfg_file, raw_doc)
    return {
        "ok": True,
        "action": "switch_ctp_front",
        "backup_id": backup.backup_id,
        "old_front": old_front,
        "new_front": clean_target,
        "message": f"已备份并切换 CTP 行情前置：{old_front} -> {clean_target}（备份 {backup.backup_id}）",
    }


def repair_wh6_exe_path_safe(
    config_path: Path,
    *,
    detected_path: str = "",
    backup_manager: ConfigBackupManager,
    discover_fn: Callable[[], list[Path]] | None = None,
) -> dict[str, Any]:
    """Validate and update `bridges.wh6.exe_path` strictly to an existing local `mytrader_wh.exe`."""
    candidate_str = str(detected_path or "").strip()
    candidate: Path | None = Path(candidate_str) if candidate_str else None
    if candidate is None and discover_fn is not None:
        found = discover_fn()
        if found:
            candidate = Path(found[0])

    if candidate is None or not candidate.is_file() or candidate.name.lower() != "mytrader_wh.exe":
        return {
            "ok": False,
            "code": "E_INVALID_WH6_EXE",
            "message": "未检测到合法的本机 mytrader_wh.exe 可执行文件，已拒绝修改配置",
        }

    cfg_file = Path(config_path)
    if not cfg_file.is_file():
        return {"ok": False, "code": "E_TOOL_ERROR", "message": "runtime.json 不存在"}

    raw_doc = json.loads(cfg_file.read_text(encoding="utf-8-sig"))
    if not isinstance(raw_doc, dict):
        return {"ok": False, "code": "E_SCHEMA", "message": "runtime.json 格式无效"}

    bridges = raw_doc.setdefault("bridges", {})
    if not isinstance(bridges, dict):
        bridges = {}
        raw_doc["bridges"] = bridges
    wh6_sec = bridges.setdefault("wh6", {})
    if not isinstance(wh6_sec, dict):
        wh6_sec = {}
        bridges["wh6"] = wh6_sec

    old_path = str(wh6_sec.get("exe_path") or "")
    resolved_exe = str(candidate.resolve(strict=False))
    backup = backup_manager.create_backup(cfg_file, tool_name="repair_wh6_exe_path", reason="repair wh6 exe_path")
    wh6_sec["exe_path"] = resolved_exe
    _atomic_write_json(cfg_file, raw_doc)
    return {
        "ok": True,
        "action": "repair_wh6_exe_path",
        "backup_id": backup.backup_id,
        "old_path_set": bool(old_path),
        "new_exe_name": candidate.name,
        "message": f"已备份并修复 WH6 路径配置（备份 {backup.backup_id}）",
    }


def _symbol_invalid_reason(
    spec: Mapping[str, Any],
    *,
    seen_ids: set[str],
    today: date | None = None,
) -> str | None:
    cid = str(spec.get("contract_id") or "").strip()
    if not cid:
        return "EMPTY_CONTRACT_ID"
    if cid in seen_ids:
        return "DUPLICATE_CONTRACT"
    try:
        validate_configured_contract(cid, today=today)
    except Exception as exc:
        return f"EXPIRED_OR_INVALID:{exc}"
    issues = validate_symbol_metadata(spec)
    for item in issues:
        if str(item.get("severity") or "").upper() == "ERROR":
            return f"METADATA_ERROR:{item.get('message') or item.get('code') or 'ERROR'}"
    return None


def disable_invalid_or_expired_symbols_safe(
    symbols_path: Path,
    *,
    contracts: Sequence[str] = (),
    backup_manager: ConfigBackupManager,
    reason: str = "",
    today: date | None = None,
) -> dict[str, Any]:
    """Deterministically disable ONLY expired, malformed, or duplicate contracts in symbols.json.

    Strictly refuses to disable any valid, non-expired contract regardless of LLM request.
    """
    sym_file = Path(symbols_path)
    if not sym_file.is_file():
        return {"ok": False, "code": "E_TOOL_ERROR", "message": "symbols.json 不存在"}

    raw_doc = json.loads(sym_file.read_text(encoding="utf-8-sig"))
    if isinstance(raw_doc, list):
        items = raw_doc
        wrapper = None
    elif isinstance(raw_doc, dict) and isinstance(raw_doc.get("symbols"), list):
        items = raw_doc["symbols"]
        wrapper = raw_doc
    else:
        return {"ok": False, "code": "E_SCHEMA", "message": "symbols.json 结构无效"}

    requested = {str(c).strip() for c in contracts if str(c).strip()}
    seen_ids: set[str] = set()
    to_disable_indices: list[tuple[int, str, str]] = []
    rejected_valid: list[str] = []

    for idx, entry in enumerate(items):
        if not isinstance(entry, dict):
            continue
        cid = str(entry.get("contract_id") or "").strip()
        inv_reason = _symbol_invalid_reason(entry, seen_ids=seen_ids, today=today)
        if cid:
            seen_ids.add(cid)
        if requested and cid not in requested:
            continue
        if inv_reason is None:
            if requested:
                rejected_valid.append(cid)
            continue
        if bool(entry.get("enabled", True)):
            to_disable_indices.append((idx, cid, inv_reason))

    if not to_disable_indices:
        if rejected_valid:
            return {
                "ok": False,
                "code": "E_SYMBOL_STILL_VALID",
                "rejected_valid_contracts": rejected_valid,
                "message": f"合约 {rejected_valid} 经确定性校验仍有效且未过期，禁止 AI 自动停用",
            }
        return {
            "ok": True,
            "action": "disable_invalid_or_expired_symbols",
            "disabled_contracts": [],
            "rejected_valid_contracts": rejected_valid,
            "message": "未发现处于启用状态的已过期或无效合约",
        }

    backup = backup_manager.create_backup(
        sym_file,
        tool_name="disable_invalid_or_expired_symbols",
        reason=reason or ",".join(c for _, c, _ in to_disable_indices),
    )
    disabled_details: list[dict[str, str]] = []
    for idx, cid, inv_reason in to_disable_indices:
        items[idx]["enabled"] = False
        disabled_details.append({"contract_id": cid, "reason": inv_reason})

    _atomic_write_json(sym_file, wrapper if wrapper is not None else items)
    return {
        "ok": True,
        "action": "disable_invalid_or_expired_symbols",
        "backup_id": backup.backup_id,
        "disabled_contracts": [d["contract_id"] for d in disabled_details],
        "disabled_details": disabled_details,
        "rejected_valid_contracts": rejected_valid,
        "message": f"已备份并停用 {len(disabled_details)} 个确定性过期/无效合约（备份 {backup.backup_id}）",
    }


def cleanup_stale_local_artifacts_safe(
    local_dir: Path,
    *,
    max_age_days: int = 7,
    keep_recent_diagnostics: int = 3,
    now_ts: float | None = None,
) -> dict[str, Any]:
    """Clean expired diagnostic ZIPs, temp files, and old inspector dumps while protecting state/credentials."""
    root = Path(local_dir)
    if not root.is_dir():
        return {"ok": True, "removed_count": 0, "freed_bytes": 0, "removed_names": [], "message": "本地目录不存在"}

    now = float(time.time() if now_ts is None else now_ts)
    cutoff = now - max(1, int(max_age_days)) * 86400.0
    removed_names: list[str] = []
    freed_bytes = 0

    # 1. Stale diagnostic bundles (always keep newest N)
    diag_dir = root / "diagnostics"
    if diag_dir.is_dir():
        zips = sorted(
            (p for p in diag_dir.iterdir() if p.is_file() and p.suffix.lower() == ".zip"),
            key=lambda p: p.stat().st_mtime,
            reverse=True,
        )
        for p in zips[max(1, int(keep_recent_diagnostics)) :]:
            try:
                st = p.stat()
                if st.st_mtime < cutoff:
                    p.unlink()
                    freed_bytes += st.st_size
                    removed_names.append(f"diagnostics/{p.name}")
            except OSError:
                pass

    # 2. Stale .bak / .tmp.* files directly under .local/
    for p in root.iterdir():
        if not p.is_file():
            continue
        lower = p.name.lower()
        if lower in _PROTECTED_LOCAL_NAMES or "credential" in lower or "state" in lower:
            continue
        if not (lower.endswith(".bak") or ".tmp." in lower):
            continue
        try:
            st = p.stat()
            if st.st_mtime < cutoff:
                p.unlink()
                freed_bytes += st.st_size
                removed_names.append(p.name)
        except OSError:
            pass

    # 3. Stale wh6-inspector snapshot folders
    insp_dir = root / "wh6-inspector"
    if insp_dir.is_dir():
        for child in insp_dir.iterdir():
            if not child.is_dir():
                continue
            try:
                st = child.stat()
                if st.st_mtime < cutoff:
                    dir_bytes = sum(f.stat().st_size for f in child.rglob("*") if f.is_file())
                    shutil.rmtree(child, ignore_errors=True)
                    freed_bytes += dir_bytes
                    removed_names.append(f"wh6-inspector/{child.name}")
            except OSError:
                pass

    return {
        "ok": True,
        "action": "cleanup_stale_local_artifacts",
        "removed_count": len(removed_names),
        "freed_bytes": freed_bytes,
        "removed_names": removed_names[:30],
        "message": f"已清理 {len(removed_names)} 个过期本地临时/诊断文件，释放 {freed_bytes // 1024} KB",
    }


def rollback_ai_config_change_safe(
    backup_manager: ConfigBackupManager,
    *,
    backup_id: str = "",
    allowed_roots: Sequence[Path],
) -> dict[str, Any]:
    """Atomically restore a previous AI config backup within allowed config roots."""
    clean_id = str(backup_id or "").strip()
    if not clean_id:
        latest = backup_manager.get_latest_backup()
        if latest is None:
            return {"ok": False, "code": "E_BACKUP_NOT_FOUND", "message": "暂无可回滚的 AI 配置备份记录"}
        clean_id = latest.backup_id
    try:
        rec = backup_manager.restore_backup(clean_id, allowed_roots=allowed_roots)
    except BackupError as exc:
        return {"ok": False, "code": "E_BACKUP_RESTORE_FAILED", "message": str(exc)}
    return {
        "ok": True,
        "action": "rollback_last_ai_config_change",
        "backup_id": rec.backup_id,
        "restored_file": Path(rec.target_path).name,
        "tool_name": rec.tool_name,
        "message": f"已回滚配置 {Path(rec.target_path).name}（备份 {rec.backup_id}）",
    }
