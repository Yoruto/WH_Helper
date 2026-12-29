"""Atomic, fsync-backed JSON state persistence with schema versioning and backups."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
import hashlib
import json
import logging
import os
from pathlib import Path
import threading
import time
from typing import Any, Callable

from strategy_core.state.close_plan import migrate_symbol_state_v1_to_v2

_LOGGER = logging.getLogger(__name__)

_BEIJING = timezone(timedelta(hours=8))
CURRENT_STATE_SCHEMA_VERSION = 2
_BACKUP_COUNT = 3
_ENVELOPE_MARKER_KEYS = frozenset({"schema_version", "symbols"})


class StateStoreError(RuntimeError):
    """Raised when strategy state cannot be safely loaded without risking data loss."""

    def __init__(
        self,
        message: str,
        *,
        path: Path | None = None,
        backup_paths: tuple[Path, ...] = (),
    ) -> None:
        super().__init__(message)
        self.path = path
        self.backup_paths = backup_paths


MigrationFn = Callable[[dict[str, dict[str, Any]]], dict[str, dict[str, Any]]]


def _migrate_v0_to_v1(symbols: dict[str, dict[str, Any]]) -> dict[str, dict[str, Any]]:
    """Upgrade legacy bare {contract_id: state} payloads to v1 symbol dict."""
    return {str(k): (default_symbol_state() | v) for k, v in symbols.items() if isinstance(v, dict)}


def _migrate_v1_to_v2(symbols: dict[str, dict[str, Any]]) -> dict[str, dict[str, Any]]:
    """Upgrade v1 symbol states to v2 with persistent close_plan support."""
    return {
        str(k): migrate_symbol_state_v1_to_v2(default_symbol_state() | v)
        for k, v in symbols.items()
        if isinstance(v, dict)
    }


_MIGRATIONS: dict[int, MigrationFn] = {
    0: _migrate_v0_to_v1,
    1: _migrate_v1_to_v2,
}

_PATH_LOCKS_GUARD = threading.Lock()
_PATH_LOCKS: dict[str, threading.Lock] = {}


def _get_path_lock(path: Path) -> threading.Lock:
    key = os.path.normcase(str(path.expanduser().resolve(strict=False)))
    with _PATH_LOCKS_GUARD:
        lock = _PATH_LOCKS.get(key)
        if lock is None:
            lock = threading.Lock()
            _PATH_LOCKS[key] = lock
        return lock


def default_symbol_state() -> dict[str, Any]:
    """Return a clean initial per-contract DSV strategy state."""
    return {
        "trading_day": None,
        "position": None,
        "last_signal_bar": None,
        "last_order_ms": None,
        "last_order_direction": None,
        "target_count": 0,
        "net_loss": "0",
        "day_stop": False,
        "day_stop_reason": None,
        "last_stop": None,
        "stop_streak": 0,
        "month_stop": None,
        "stop_days": [],
        "continuation_attempted": False,
        "continuation_stopped": False,
        "night_reference": None,
        "night_had_open_fill": False,
        "expiry_days_checked": None,
        "opening_observation_start": None,
        "open_half_reached": False,
        "need_hyst": False,
        "hyst_armed": False,
        "pending_order": None,
        "fills": [],
        "fill_seq": 0,
        "seen_trade_keys": [],
        "external_open_cancels": {},
        "same_dir_excess_confirm_count": 0,
        "daily_orders_date": None,
        "daily_orders_count": 0,
        "position_cycle_id": None,
        "close_plan": None,
        "startup_inferred_day": None,
        "learned_min_open_qty": None,
    }


def _fsync_file(fh: Any) -> None:
    fh.flush()
    os.fsync(fh.fileno())


def _is_valid_json_dict(path: Path) -> bool:
    try:
        data = json.loads(path.read_text(encoding="utf-8-sig"))
        return isinstance(data, dict)
    except Exception:
        return False


def _available_backups(path: Path) -> tuple[Path, ...]:
    candidates = [path.with_name(f"{path.name}.bak")]
    for idx in range(1, _BACKUP_COUNT):
        candidates.append(path.with_name(f"{path.name}.bak.{idx}"))
    return tuple(p for p in candidates if p.is_file())


def _rotate_backup(path: Path, *, backup_count: int = _BACKUP_COUNT) -> None:
    if backup_count <= 0 or not path.is_file():
        return
    if not _is_valid_json_dict(path):
        return
    raw_bytes = path.read_bytes()
    for idx in range(backup_count - 1, 0, -1):
        src = path.with_name(f"{path.name}.bak" if idx == 1 else f"{path.name}.bak.{idx - 1}")
        dst = path.with_name(f"{path.name}.bak.{idx}")
        if src.is_file():
            os.replace(src, dst)
    primary_bak = path.with_name(f"{path.name}.bak")
    tmp_bak = path.with_name(f"{path.name}.bak.tmp.{os.getpid()}.{threading.get_ident()}")
    try:
        with tmp_bak.open("wb") as fh:
            fh.write(raw_bytes)
            _fsync_file(fh)
        os.replace(tmp_bak, primary_bak)
    finally:
        if tmp_bak.exists():
            try:
                tmp_bak.unlink()
            except OSError:
                pass


def _is_envelope(raw: dict[str, Any]) -> bool:
    return (
        _ENVELOPE_MARKER_KEYS.issubset(raw.keys())
        and isinstance(raw.get("schema_version"), int)
        and not isinstance(raw.get("schema_version"), bool)
        and isinstance(raw.get("symbols"), dict)
    )


def migrate_state_payload(
    raw: dict[str, Any],
    *,
    path: Path | None = None,
) -> tuple[int, dict[str, dict[str, Any]]]:
    """Extract and migrate raw state JSON (legacy v0 or versioned envelope) to current schema."""
    backups = _available_backups(path) if path else ()
    if "schema_version" in raw:
        raw_version = raw.get("schema_version")
        if not isinstance(raw_version, int) or isinstance(raw_version, bool):
            raise StateStoreError(
                f"状态文件 schema_version 类型非法 ({type(raw_version).__name__}): {path}",
                path=path,
                backup_paths=backups,
            )
        symbols_raw = raw.get("symbols")
        if not isinstance(symbols_raw, dict):
            raise StateStoreError(
                f"状态文件 symbols 结构非法 (期望 object，实际 {type(symbols_raw).__name__}): {path}",
                path=path,
                backup_paths=backups,
            )
        bad_keys = [str(k) for k, v in symbols_raw.items() if not isinstance(v, dict)]
        if bad_keys:
            raise StateStoreError(
                f"状态文件合约条目类型非法 ({', '.join(bad_keys[:5])}): {path}",
                path=path,
                backup_paths=backups,
            )
        version = int(raw_version)
    else:
        version = 0
        symbols_raw = raw

    if version < 0:
        raise StateStoreError(
            f"状态文件 schema_version 非法 ({version}): {path}",
            path=path,
            backup_paths=backups,
        )
    if version > CURRENT_STATE_SCHEMA_VERSION:
        raise StateStoreError(
            f"状态文件版本 ({version}) 高于当前程序支持版本 ({CURRENT_STATE_SCHEMA_VERSION}): {path}",
            path=path,
            backup_paths=backups,
        )

    symbols: dict[str, dict[str, Any]] = {str(k): v for k, v in symbols_raw.items() if isinstance(v, dict)}
    while version < CURRENT_STATE_SCHEMA_VERSION:
        migrator = _MIGRATIONS.get(version)
        if migrator is None:
            raise StateStoreError(
                f"缺少从状态版本 {version} 迁移到 {version + 1} 的迁移器: {path}",
                path=path,
                backup_paths=_available_backups(path) if path else (),
            )
        symbols = migrator(symbols)
        version += 1

    normalized = {str(k): (default_symbol_state() | v) for k, v in symbols.items() if isinstance(v, dict)}
    for st in normalized.values():
        pos = st.get("position")
        if isinstance(pos, dict) and ("owned" in pos or "target_max_qty" not in pos or "actual_qty" not in pos):
            actual = (
                int(pos["actual_qty"])
                if pos.get("actual_qty") is not None
                else int(pos.get("owned", pos.get("target_max_qty", 0)) or 0)
            )
            target_max = (
                int(pos["target_max_qty"])
                if pos.get("target_max_qty") is not None
                else int(pos.get("owned", actual) or 0)
            )
            pos["target_max_qty"] = max(0, target_max)
            pos["actual_qty"] = max(0, actual)
            pos.pop("owned", None)
    return version, normalized


class StateStore:
    """Persist per-contract DSV strategy and pending-order state safely on disk."""

    def __init__(
        self,
        path: str | Path,
        *,
        backup_count: int = _BACKUP_COUNT,
        backup_interval_seconds: float = 0.0,
    ) -> None:
        self.path = Path(path)
        self.backup_count = max(0, int(backup_count))
        self.backup_interval_seconds = max(0.0, float(backup_interval_seconds))
        self._last_saved_digest: str | None = None
        self._last_backup_mono: float = 0.0

    def available_backups(self) -> tuple[Path, ...]:
        return _available_backups(self.path)

    def read_metadata(self) -> dict[str, Any]:
        """Return non-sensitive file metadata (schema_version, updated_at, backup count)."""
        backups = self.available_backups()
        if not self.path.exists():
            return {
                "exists": False,
                "schema_version": None,
                "updated_at": None,
                "backup_count": len(backups),
                "symbol_count": 0,
                "corrupted": False,
            }
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8-sig"))
            if not isinstance(raw, dict):
                return {
                    "exists": True,
                    "schema_version": None,
                    "updated_at": None,
                    "backup_count": len(backups),
                    "symbol_count": 0,
                    "corrupted": True,
                }
            if _is_envelope(raw):
                return {
                    "exists": True,
                    "schema_version": raw["schema_version"],
                    "updated_at": raw.get("updated_at"),
                    "backup_count": len(backups),
                    "symbol_count": len(raw["symbols"]),
                    "corrupted": False,
                }
            return {
                "exists": True,
                "schema_version": 0,
                "updated_at": None,
                "backup_count": len(backups),
                "symbol_count": sum(1 for v in raw.values() if isinstance(v, dict)),
                "corrupted": False,
            }
        except Exception:
            return {
                "exists": True,
                "schema_version": None,
                "updated_at": None,
                "backup_count": len(backups),
                "symbol_count": 0,
                "corrupted": True,
            }

    def load(self) -> dict[str, dict[str, Any]]:
        if not self.path.exists():
            return {}
        try:
            text = self.path.read_text(encoding="utf-8-sig")
            raw = json.loads(text)
        except Exception as exc:
            backups = self.available_backups()
            bak_hint = (
                f"；检测到可用备份 {len(backups)} 份（请人工核对，严禁自动覆盖）" if backups else "；未检测到备份文件"
            )
            raise StateStoreError(
                f"状态文件损坏或无法解析: {self.path} ({type(exc).__name__}: {exc}){bak_hint}",
                path=self.path,
                backup_paths=backups,
            ) from exc
        if not isinstance(raw, dict):
            backups = self.available_backups()
            raise StateStoreError(
                f"状态文件顶层必须为 JSON 对象: {self.path}",
                path=self.path,
                backup_paths=backups,
            )
        _ver, normalized = migrate_state_payload(raw, path=self.path)
        return normalized

    def save_if_dirty(self, state_by_symbol: dict[str, dict[str, Any]]) -> bool:
        """Persist state only when ``state_by_symbol`` content differs from the last saved digest."""
        return self.save(state_by_symbol, force=False)

    def save(
        self,
        state_by_symbol: dict[str, dict[str, Any]],
        *,
        force: bool = True,
        force_backup: bool = False,
    ) -> bool:
        symbols_encoded = json.dumps(state_by_symbol, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
        digest = hashlib.sha256(symbols_encoded.encode("utf-8")).hexdigest()
        with _get_path_lock(self.path):
            if not force and not force_backup and digest == self._last_saved_digest and self.path.is_file():
                return False
            self.path.parent.mkdir(parents=True, exist_ok=True)
            payload = {
                "schema_version": CURRENT_STATE_SCHEMA_VERSION,
                "updated_at": datetime.now(_BEIJING).isoformat(timespec="seconds"),
                "symbols": state_by_symbol,
            }
            encoded = json.dumps(payload, ensure_ascii=False, indent=2)
            tmp = self.path.with_name(f"{self.path.name}.tmp.{os.getpid()}.{threading.get_ident()}")
            try:
                with tmp.open("w", encoding="utf-8") as fh:
                    fh.write(encoded)
                    _fsync_file(fh)
                now_mono = time.monotonic()
                should_backup = (
                    force_backup
                    or self.backup_interval_seconds <= 0.0
                    or self._last_backup_mono == 0.0
                    or (now_mono - self._last_backup_mono) >= self.backup_interval_seconds
                )
                if should_backup and self.backup_count > 0 and self.path.is_file():
                    try:
                        _rotate_backup(self.path, backup_count=self.backup_count)
                        self._last_backup_mono = now_mono
                    except Exception as exc:
                        _LOGGER.warning("State backup rotation failed for %s: %s", self.path, exc)
                os.replace(tmp, self.path)
                self._last_saved_digest = digest
                return True
            finally:
                if tmp.exists():
                    try:
                        tmp.unlink()
                    except OSError:
                        pass
