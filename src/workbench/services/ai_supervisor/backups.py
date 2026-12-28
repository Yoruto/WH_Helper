"""Atomic configuration backup and rollback manager for autonomous AI changes (zero Qt)."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
from typing import Any, Sequence

_BEIJING = timezone(timedelta(hours=8))
_SAFE_BACKUP_ID_RE = re.compile(r"^[A-Za-z0-9._-]{6,96}$")


class BackupError(RuntimeError):
    """Raised when a backup or rollback operation cannot be completed safely."""


@dataclass(frozen=True)
class BackupRecord:
    backup_id: str
    created_at: str
    target_path: str
    backup_file: str
    sha256: str
    tool_name: str
    reason: str

    def to_dict(self) -> dict[str, str]:
        return {
            "backup_id": self.backup_id,
            "created_at": self.created_at,
            "target_path": self.target_path,
            "backup_file": self.backup_file,
            "sha256": self.sha256,
            "tool_name": self.tool_name,
            "reason": self.reason,
        }


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _atomic_write_bytes(path: Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f"{path.name}.tmp.{os.getpid()}")
    tmp.write_bytes(data)
    tmp.replace(path)


class ConfigBackupManager:
    """Create, list, and atomically restore backups before any AI config/symbol mutation."""

    def __init__(self, backups_dir: Path, *, max_backups: int = 30) -> None:
        self.backups_dir = Path(backups_dir)
        self.max_backups = max(5, int(max_backups))

    def create_backup(
        self,
        target_path: Path,
        *,
        tool_name: str,
        reason: str = "",
    ) -> BackupRecord:
        resolved = Path(target_path).resolve(strict=False)
        if not resolved.is_file():
            raise BackupError(f"目标文件不存在，无法创建备份: {resolved.name}")

        raw = resolved.read_bytes()
        digest = _sha256_bytes(raw)
        now = datetime.now(_BEIJING)
        stamp = now.strftime("%Y%m%d_%H%M%S_%f")
        safe_stem = re.sub(r"[^A-Za-z0-9_-]+", "_", resolved.stem)[:24] or "file"
        backup_id = f"{stamp}_{safe_stem}_{digest[:8]}"

        entry_dir = self.backups_dir / backup_id
        entry_dir.mkdir(parents=True, exist_ok=True)
        copied_file = entry_dir / resolved.name
        _atomic_write_bytes(copied_file, raw)

        record = BackupRecord(
            backup_id=backup_id,
            created_at=now.isoformat(timespec="seconds"),
            target_path=str(resolved),
            backup_file=str(copied_file),
            sha256=digest,
            tool_name=str(tool_name or "unknown")[:64],
            reason=str(reason or "")[:240],
        )
        manifest_path = entry_dir / "manifest.json"
        _atomic_write_bytes(
            manifest_path,
            (json.dumps(record.to_dict(), ensure_ascii=False, indent=2) + "\n").encode("utf-8"),
        )
        self._prune_old_backups()
        return record

    def list_backups(self, limit: int = 20) -> list[BackupRecord]:
        if not self.backups_dir.is_dir():
            return []
        records: list[BackupRecord] = []
        for child in sorted(self.backups_dir.iterdir(), key=lambda p: p.name, reverse=True):
            if not child.is_dir():
                continue
            manifest_path = child / "manifest.json"
            if not manifest_path.is_file():
                continue
            rec = self._load_manifest(manifest_path)
            if rec is not None:
                records.append(rec)
                if len(records) >= max(1, int(limit)):
                    break
        return records

    def get_latest_backup(self, *, target_name: str | None = None) -> BackupRecord | None:
        for rec in self.list_backups(limit=self.max_backups):
            if target_name is None or Path(rec.target_path).name == target_name:
                return rec
        return None

    def restore_backup(
        self,
        backup_id: str,
        *,
        allowed_roots: Sequence[Path] | None = None,
    ) -> BackupRecord:
        clean_id = str(backup_id or "").strip()
        if not _SAFE_BACKUP_ID_RE.match(clean_id):
            raise BackupError(f"无效的备份编号: {clean_id!r}")

        entry_dir = (self.backups_dir / clean_id).resolve(strict=False)
        root_dir = self.backups_dir.resolve(strict=False)
        try:
            entry_dir.relative_to(root_dir)
        except ValueError as exc:
            raise BackupError("备份路径越界，已拒绝恢复") from exc

        manifest_path = entry_dir / "manifest.json"
        if not manifest_path.is_file():
            raise BackupError(f"未找到备份清单: {clean_id}")
        record = self._load_manifest(manifest_path)
        if record is None:
            raise BackupError(f"备份清单损坏: {clean_id}")

        backup_file = Path(record.backup_file).resolve(strict=False)
        try:
            backup_file.relative_to(entry_dir)
        except ValueError as exc:
            raise BackupError("备份文件路径非法，已拒绝恢复") from exc
        if not backup_file.is_file():
            raise BackupError(f"备份文件缺失: {clean_id}")

        raw = backup_file.read_bytes()
        if _sha256_bytes(raw) != record.sha256:
            raise BackupError(f"备份文件 SHA256 校验失败: {clean_id}")

        target_path = Path(record.target_path).resolve(strict=False)
        if allowed_roots:
            allowed = False
            for root in allowed_roots:
                try:
                    target_path.relative_to(Path(root).resolve(strict=False))
                    allowed = True
                    break
                except ValueError:
                    continue
            if not allowed:
                raise BackupError(f"恢复目标不在允许目录内: {target_path.name}")

        _atomic_write_bytes(target_path, raw)
        return record

    def _load_manifest(self, manifest_path: Path) -> BackupRecord | None:
        try:
            raw: dict[str, Any] = json.loads(manifest_path.read_text(encoding="utf-8-sig"))
            if not isinstance(raw, dict):
                return None
            return BackupRecord(
                backup_id=str(raw["backup_id"]),
                created_at=str(raw["created_at"]),
                target_path=str(raw["target_path"]),
                backup_file=str(raw["backup_file"]),
                sha256=str(raw["sha256"]),
                tool_name=str(raw.get("tool_name") or ""),
                reason=str(raw.get("reason") or ""),
            )
        except Exception:
            return None

    def _prune_old_backups(self) -> None:
        if not self.backups_dir.is_dir():
            return
        dirs = sorted(
            (p for p in self.backups_dir.iterdir() if p.is_dir()),
            key=lambda p: p.name,
            reverse=True,
        )
        for stale in dirs[self.max_backups :]:
            try:
                shutil.rmtree(stale, ignore_errors=True)
            except OSError:
                pass
