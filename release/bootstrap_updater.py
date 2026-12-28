"""Stdlib-only managed green-package bootstrap, atomic version switch, and rollback.

This module is shipped inside ``runtime/bootstrap_updater.py`` and intentionally has ZERO
imports from ``src/`` so that a broken or syntax-invalid update payload can always be
verified, rejected, or rolled back safely to the previous version.
"""

from __future__ import annotations

from contextlib import contextmanager
import ctypes
from ctypes import wintypes
from datetime import datetime, timezone
import hashlib
import json
import ntpath
import os
from pathlib import Path
import re
import shutil
import stat
import subprocess
import sys
import tempfile
import time
from typing import Any, Callable
import zipfile

EXIT_OK = 0
EXIT_ERROR = 2
EXIT_INSTANCE_CONFLICT = 3
RESTART_FOR_UPDATE = 36
RESTART_FOR_RECOVERY = 37
SHUTDOWN_FOR_RECOVERY = 38

PAYLOAD_MARKER = "update-payload.json"
PAYLOAD_SCHEMA = "WH_HELPER_UPDATE_PAYLOAD/1"
STATUS_SCHEMA = "WH_HELPER_UPDATE_STATUS/1"
RUNTIME_MANIFEST_NAME = "runtime_manifest.json"
MAX_BUNDLE = 512 * 1024 * 1024
MAX_ARCHIVE_ENTRIES = 12_000

VERSION_RE = re.compile(
    r"(0|[1-9]\d{0,8})\.(0|[1-9]\d{0,8})\.(0|[1-9]\d{0,8})(?:\.(dev|rc)(0|[1-9]\d{0,8}))?",
    re.ASCII,
)
SHA256_RE = re.compile(r"[0-9a-f]{64}")

_FORBIDDEN_TOP_DIRS = frozenset({".local", "config", "runtime", "updates", "versions", ".git", ".venv"})
_FORBIDDEN_MEMBER_NAMES = frozenset(
    {
        "wh6_credentials.json",
        "wh6_credentials_release.json",
        "wh6_local.json",
        "dingtalk.json",
        "alerts.json",
        "ai_supervisor.json",
        "ai_remediation_state.json",
        "ai_remediation.log",
        "state.json",
        "workbench_runtime.log",
        "ctp_worker.log",
        "ctp_worker_crash.log",
        "crash.log",
        "green_launch_error.log",
        "update-source.json",
        "active.json",
        "runtime.lock",
        "runtime.json",
        "trade.json",
        "symbols.json",
        "symbols_night.json",
        "wh_helper.exe",
    }
)


class BootstrapUpdateError(RuntimeError):
    """Raised when update payload verification, installation, or version switch fails."""


def version_key(value: Any) -> tuple[int, int, int, int, int]:
    match = VERSION_RE.fullmatch(value) if isinstance(value, str) else None
    if not match:
        raise BootstrapUpdateError("更新版本号无效")
    major, minor, patch, stage, number = match.groups()
    return int(major), int(minor), int(patch), {"dev": 0, "rc": 1, None: 2}[stage], int(number or 0)


def atomic_json(path: Path, value: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(
        dir=path.parent,
        delete=False,
        mode="w",
        encoding="utf-8",
        prefix=f".{path.name}.",
        suffix=".tmp",
    ) as output:
        temporary = Path(output.name)
        json.dump(value, output, ensure_ascii=False, indent=2)
        output.write("\n")
    try:
        temporary.replace(path)
    finally:
        temporary.unlink(missing_ok=True)


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def write_update_status(
    root: Path,
    stage: str,
    message: str,
    *,
    current: str | None = None,
    channel: str | None = None,
    candidate: str | None = None,
    observed_at_utc: str | None = None,
) -> dict[str, Any]:
    observed = observed_at_utc or datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")
    payload = {
        "schema_version": STATUS_SCHEMA,
        "stage": stage,
        "message": message,
        "current": current,
        "channel": channel,
        "candidate": candidate,
        "observed_at_utc": observed,
    }
    try:
        cache = Path(root) / "updates"
        cache.mkdir(parents=True, exist_ok=True)
        atomic_json(cache / "status.json", payload)
    except OSError:
        pass
    return payload


@contextmanager
def runtime_lease(root: Path, *, exclusive: bool = False):
    """Hold an OS lease on ``root/runtime.lock``; exclusive fails while any child uses this root."""
    lock_path = Path(root) / "runtime.lock"
    if os.name == "nt":
        kernel = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel.CreateFileW.argtypes = [
            wintypes.LPCWSTR,
            wintypes.DWORD,
            wintypes.DWORD,
            ctypes.c_void_p,
            wintypes.DWORD,
            wintypes.DWORD,
            wintypes.HANDLE,
        ]
        kernel.CreateFileW.restype = wintypes.HANDLE
        kernel.CloseHandle.argtypes = [wintypes.HANDLE]
        kernel.CloseHandle.restype = wintypes.BOOL
        handle = kernel.CreateFileW(
            str(lock_path),
            0x80000000,  # GENERIC_READ
            0 if exclusive else 1,  # 0=exclusive, FILE_SHARE_READ=1
            None,
            4,  # OPEN_ALWAYS
            0x80,  # FILE_ATTRIBUTE_NORMAL
            None,
        )
        if handle == ctypes.c_void_p(-1).value:
            raise BootstrapUpdateError("程序仍在运行或更新锁不可用")
        try:
            yield
        finally:
            kernel.CloseHandle(handle)
        return

    import fcntl

    lock_path.parent.mkdir(parents=True, exist_ok=True)
    with lock_path.open("a+b") as fh:
        mode = (fcntl.LOCK_EX if exclusive else fcntl.LOCK_SH) | fcntl.LOCK_NB  # type: ignore[attr-defined]
        try:
            fcntl.flock(fh.fileno(), mode)  # type: ignore[attr-defined]
        except BlockingIOError as exc:
            raise BootstrapUpdateError("程序仍在运行或更新锁不可用") from exc
        try:
            yield
        finally:
            fcntl.flock(fh.fileno(), fcntl.LOCK_UN)  # type: ignore[attr-defined]


def read_runtime_manifest(root: Path) -> dict[str, Any] | None:
    manifest_path = Path(root) / "runtime" / RUNTIME_MANIFEST_NAME
    if not manifest_path.is_file():
        return None
    try:
        raw = json.loads(manifest_path.read_text(encoding="utf-8-sig"))
    except (OSError, ValueError) as exc:
        raise BootstrapUpdateError("本地运行时清单损坏") from exc
    if not isinstance(raw, dict):
        raise BootstrapUpdateError("本地运行时清单格式无效")
    return raw


def verify_payload_marker(
    directory: Path,
    *,
    expected_version: str | None = None,
    runtime_manifest: dict[str, Any] | None = None,
) -> dict[str, Any]:
    marker = Path(directory) / PAYLOAD_MARKER
    if not marker.is_file():
        raise BootstrapUpdateError("更新载荷缺少 update-payload.json 标记")
    try:
        with marker.open("rb") as stream:
            raw = stream.read(8193)
        if len(raw) > 8192:
            raise ValueError("marker too large")
        doc = json.loads(raw.decode("utf-8-sig"))
    except (OSError, UnicodeError, ValueError) as exc:
        raise BootstrapUpdateError("更新载荷标记无效") from exc
    if not isinstance(doc, dict):
        raise BootstrapUpdateError("更新载荷标记格式无效")

    version = doc.get("version")
    version_key(version)
    if (
        doc.get("schema_version") != PAYLOAD_SCHEMA
        or doc.get("standalone") is not False
        or doc.get("requires_managed_root") is not True
    ):
        raise BootstrapUpdateError("更新载荷未声明为受控非独立载荷")
    if expected_version is not None and version != expected_version:
        raise BootstrapUpdateError("更新载荷版本与候选版本不符")

    if runtime_manifest is not None:
        req_py = str(doc.get("python_major_minor") or "").strip()
        cur_py = str(runtime_manifest.get("python_major_minor") or "").strip()
        if req_py and cur_py and req_py != cur_py:
            raise BootstrapUpdateError(
                f"新版本需要 Python {req_py}（当前为 {cur_py}），请下载新版完整绿色包更新"
            )
        req_lock = str(doc.get("requirements_sha256") or "").strip().lower()
        cur_lock = str(runtime_manifest.get("requirements_sha256") or "").strip().lower()
        if req_lock and cur_lock and req_lock != cur_lock:
            raise BootstrapUpdateError("新版本运行依赖已升级，请下载新版完整绿色包更新")
    return doc


_WINDOWS_RESERVED_RE = re.compile(r"^(?:CON|PRN|AUX|NUL|COM[1-9]|LPT[1-9])(?:\..*)?$", re.IGNORECASE)


def _is_windows_reserved_name(part: str) -> bool:
    checker = getattr(ntpath, "isreserved", None)
    if callable(checker):
        return bool(checker(part))
    return bool(_WINDOWS_RESERVED_RE.fullmatch(part.strip()))


def extract_and_audit_payload(
    archive: Path,
    destination: Path,
    *,
    expected_version: str | None = None,
    runtime_manifest: dict[str, Any] | None = None,
) -> dict[str, Any]:
    paths: set[str] = set()
    total = 0
    forbidden_chars = '<>:"\\|?*'
    max_uncompressed = 2 * MAX_BUNDLE

    with zipfile.ZipFile(archive) as bundle:
        entries = bundle.infolist()
        for entry in entries:
            parts = entry.filename.removesuffix("/").split("/")
            if (
                any(
                    not part
                    or part in {".", ".."}
                    or part.endswith((".", " "))
                    or any(ch in forbidden_chars or ord(ch) < 32 for ch in part)
                    or _is_windows_reserved_name(part)
                    for part in parts
                )
                or stat.S_IFMT(entry.external_attr >> 16) not in {0, stat.S_IFDIR, stat.S_IFREG}
                or entry.orig_filename != entry.filename
            ):
                raise BootstrapUpdateError("更新 ZIP 包含不安全路径")

            key = entry.filename.rstrip("/").casefold()
            segments = key.split("/")
            if segments[0] in _FORBIDDEN_TOP_DIRS:
                raise BootstrapUpdateError("更新载荷不能包含运行配置、凭证、缓存或版本目录")
            for seg in segments:
                if (
                    seg in _FORBIDDEN_MEMBER_NAMES
                    or seg == "__pycache__"
                    or seg.endswith((".pyc", ".pyo", ".bak", ".egg-info"))
                    or ".bak." in seg
                    or (seg.startswith("wh6_credentials") and seg.endswith(".json"))
                ):
                    raise BootstrapUpdateError(f"更新载荷包含禁止文件: {entry.filename}")

            total += entry.file_size
            if key in paths or len(paths) >= MAX_ARCHIVE_ENTRIES or total > max_uncompressed:
                raise BootstrapUpdateError("更新 ZIP 文件重复或超出大小限制")
            paths.add(key)

        actual_total = 0
        for entry in entries:
            parts = entry.filename.removesuffix("/").split("/")
            target = destination.joinpath(*parts)
            if entry.is_dir():
                target.mkdir(parents=True, exist_ok=True)
            else:
                target.parent.mkdir(parents=True, exist_ok=True)
                with bundle.open(entry) as source, target.open("xb") as output:
                    while chunk := source.read(65536):
                        actual_total += len(chunk)
                        if actual_total > max_uncompressed:
                            raise BootstrapUpdateError("更新 ZIP 实际解压体积超出限制")
                        output.write(chunk)

    required = (
        destination / "scripts" / "run_wh6_workbench.py",
        destination / "src" / "bridges" / "wh6" / "ui_tree" / "wh6_ui_map.json",
        destination / "build_info.json",
        destination / PAYLOAD_MARKER,
    )
    for req in required:
        if not req.is_file():
            raise BootstrapUpdateError(f"更新载荷缺少必需文件: {req.relative_to(destination)}")

    return verify_payload_marker(
        destination,
        expected_version=expected_version,
        runtime_manifest=runtime_manifest,
    )


def active_version(root: Path) -> str:
    active_path = Path(root) / "active.json"
    try:
        doc = json.loads(active_path.read_text(encoding="utf-8-sig"))
    except (OSError, ValueError) as exc:
        raise BootstrapUpdateError("无法读取当前激活版本信息 active.json") from exc
    if not isinstance(doc, dict) or not isinstance(doc.get("version"), str):
        raise BootstrapUpdateError("active.json 格式无效")
    version_key(doc["version"])
    return doc["version"]


def _read_active_state(root: Path) -> dict[str, Any]:
    doc = json.loads((Path(root) / "active.json").read_text(encoding="utf-8-sig"))
    if not isinstance(doc, dict) or not isinstance(doc.get("version"), str):
        raise BootstrapUpdateError("active.json 格式无效")
    version_key(doc["version"])
    prev = doc.get("previous")
    if prev is not None:
        version_key(prev)
    return doc


def _quarantine_corrupt_pending(root: Path, pending: Path, *, current: str | None = None) -> None:
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S%fZ")
    try:
        pending.replace(pending.with_name(f"pending.json.corrupt-{stamp}"))
    except OSError:
        pass
    write_update_status(
        root,
        "FAILED",
        "检测到损坏的待安装更新元数据，已隔离并继续使用当前版本",
        current=current,
    )


def pending_candidate(root: Path, current: str, *, quarantine_corrupt: bool = False) -> dict[str, Any] | None:
    root_path = Path(root)
    cache = root_path / "updates"
    pending = cache / "pending.json"
    if not pending.exists():
        return None
    try:
        with pending.open("rb") as stream:
            raw = stream.read(65_537)
        if len(raw) > 65_536:
            raise ValueError("pending metadata too large")
        payload = json.loads(raw.decode("utf-8-sig"))
        if not isinstance(payload, dict):
            raise ValueError("pending metadata not dict")
        allowed_keys = {"version", "size", "sha256", "file_name"}
        required_keys = {"version", "size", "sha256"}
        if not required_keys.issubset(payload.keys()) or not set(payload.keys()).issubset(allowed_keys):
            raise ValueError("unexpected pending metadata keys")
        ver = payload["version"]
        size = payload["size"]
        digest = payload["sha256"]
        version_key(ver)
        if type(size) is not int or not 0 < size <= MAX_BUNDLE:
            raise BootstrapUpdateError("待安装更新大小无效")
        if not isinstance(digest, str) or not SHA256_RE.fullmatch(digest):
            raise BootstrapUpdateError("待安装更新 SHA256 无效")
    except (OSError, UnicodeError, ValueError, TypeError, KeyError, BootstrapUpdateError):
        if quarantine_corrupt:
            _quarantine_corrupt_pending(root_path, pending, current=current)
            return None
        raise BootstrapUpdateError("待安装更新信息无效") from None

    if version_key(ver) <= version_key(current) or (cache / f"{ver}.failed").exists():
        return None
    return {"version": ver, "size": size, "sha256": digest, "file_name": payload.get("file_name")}


def _tree_hashes(directory: Path) -> dict[Path, bytes]:
    files: dict[Path, bytes] = {}
    for path in directory.rglob("*"):
        if path.is_symlink() or (hasattr(path, "is_junction") and path.is_junction()):
            raise BootstrapUpdateError("版本目录包含符号链接")
        if path.is_file():
            with path.open("rb") as stream:
                files[path.relative_to(directory)] = hashlib.file_digest(stream, "sha256").digest()
    return files


def offline_verify_version(
    root: Path,
    staged_dir: Path,
    expected_version: str,
    *,
    python_exe: Path | None = None,
    timeout: float = 30.0,
) -> None:
    """Run an offline import/config/ui-map/version check against the staged version."""
    exe = python_exe or (Path(root) / "runtime" / "python.exe")
    if not exe.is_file():
        exe = Path(sys.executable)
    check_code = (
        "import importlib, json, os, sys\n"
        "from pathlib import Path\n"
        "ver_dir = os.environ.get('WH_HELPER_VERSION_DIR', '').strip()\n"
        "if ver_dir:\n"
        "    ver_src = str((Path(ver_dir) / 'src').resolve())\n"
        "    if ver_src not in sys.path:\n"
        "        sys.path.insert(0, ver_src)\n"
        "for mod in ('contracts', 'strategy_core', 'bridges.wh6', 'workbench'):\n"
        "    importlib.import_module(mod)\n"
        "from bridges.wh6.ui_tree import load_ui_map\n"
        "from contracts import default_config_path, load_app_config, load_build_info\n"
        "ui = load_ui_map()\n"
        "cfg = load_app_config(default_config_path())\n"
        "info = load_build_info()\n"
        "assert info.get('version') == "
        + repr(expected_version)
        + ", f'version mismatch: {info}'\n"
        "assert len(ui.nodes) > 0\n"
        "print(json.dumps({'ok': True, 'version': info.get('version'), 'nodes': len(ui.nodes)}))\n"
    )
    env = dict(os.environ)
    env["WH_HELPER_ROOT"] = str(Path(root).resolve())
    env["WH_HELPER_VERSION_DIR"] = str(Path(staged_dir).resolve())
    env["PYTHONPATH"] = str((Path(staged_dir) / "src").resolve())
    env["QT_QPA_PLATFORM"] = "offscreen"
    creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0) if os.name == "nt" else 0
    proc = subprocess.run(
        [str(exe), "-B", "-X", "utf8", "-c", check_code],
        cwd=str(Path(root).resolve()),
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=timeout,
        creationflags=creationflags,
        check=False,
    )
    if proc.returncode != 0:
        detail = (proc.stderr or proc.stdout or "").strip()[-400:]
        raise BootstrapUpdateError(f"新版离线运行自检失败 (rc={proc.returncode}): {detail}")


def apply_pending(
    root: Path,
    current: str,
    *,
    offline_check_fn: Callable[[Path, Path, str], None] | None = None,
) -> str:
    """Install a staged pending update atomically under an exclusive runtime lease."""
    root_path = Path(root).resolve()
    candidate = pending_candidate(root_path, current, quarantine_corrupt=True)
    if candidate is None:
        return current

    ver = str(candidate["version"])
    expected_size = int(candidate["size"])
    expected_sha = str(candidate["sha256"])
    cache = root_path / "updates"
    archive = cache / f"{ver}-{expected_sha}.zip"

    with runtime_lease(root_path, exclusive=True):
        try:
            if not archive.is_file():
                raise BootstrapUpdateError("待安装的更新文件不存在")
            if archive.stat().st_size != expected_size or sha256_file(archive) != expected_sha:
                raise BootstrapUpdateError("安装前的更新文件校验失败")

            manifest = read_runtime_manifest(root_path)
            versions_dir = root_path / "versions"
            versions_dir.mkdir(parents=True, exist_ok=True)
            target = versions_dir / ver

            with tempfile.TemporaryDirectory(dir=versions_dir, prefix=".staging-") as scratch:
                staged = Path(scratch) / "bundle"
                staged.mkdir()
                extract_and_audit_payload(
                    archive,
                    staged,
                    expected_version=ver,
                    runtime_manifest=manifest,
                )
                checker = offline_check_fn or offline_verify_version
                checker(root_path, staged, ver)
                if target.exists():
                    if (
                        target.is_symlink()
                        or (hasattr(target, "is_junction") and target.is_junction())
                        or _tree_hashes(target) != _tree_hashes(staged)
                    ):
                        raise BootstrapUpdateError("目标版本目录已有不一致的制品")
                else:
                    staged.rename(target)

            atomic_json(root_path / "active.json", {"version": ver, "previous": current})
            write_update_status(
                root_path,
                "APPLIED",
                f"已切换至新版本 {ver}，正在验证启动健康状态",
                current=ver,
                candidate=ver,
            )
            return ver
        except Exception as exc:
            try:
                (cache / f"{ver}.failed").touch()
            except OSError:
                pass
            write_update_status(
                root_path,
                "FAILED",
                f"安装 {ver} 失败，已继续使用当前版本 {current}: {exc}",
                current=current,
                candidate=ver,
            )
            raise


def _resolve_launcher_python(root: Path, python_exe: Path | None) -> Path:
    if python_exe is not None:
        return Path(python_exe).resolve()
    pyw = Path(root) / "runtime" / "pythonw.exe"
    if pyw.is_file():
        return pyw
    py = Path(root) / "runtime" / "python.exe"
    if py.is_file():
        return py
    return Path(sys.executable).resolve()


def _wait_for_lease_available(root: Path, timeout_seconds: float = 10.0) -> None:
    deadline = time.monotonic() + max(0.0, timeout_seconds)
    while True:
        try:
            with runtime_lease(root, exclusive=True):
                return
        except BootstrapUpdateError:
            if time.monotonic() >= deadline:
                raise
            time.sleep(0.2)


def _run_default_startup_update_check(root: Path, python_exe: Path, current: str) -> None:
    """Invoke the isolated startup update progress dialog subprocess (best-effort, non-blocking on error)."""
    if os.environ.get("WH_HELPER_SKIP_STARTUP_UPDATE") == "1":
        return
    if not (root / "update-source.json").is_file():
        return
    if _pending_candidate_exists(root, current):
        return
    ver_dir = (root / "versions" / current).resolve()
    startup_script = ver_dir / "src" / "workbench" / "startup_update.py"
    if not startup_script.is_file():
        return
    env = dict(os.environ)
    env["WH_HELPER_ROOT"] = str(root)
    env["WH_HELPER_VERSION_DIR"] = str(ver_dir)
    env["PYTHONPATH"] = str((ver_dir / "src").resolve())
    try:
        subprocess.run(
            [
                str(python_exe),
                "-X",
                "utf8",
                "-m",
                "workbench.startup_update",
                "--root",
                str(root),
                "--version",
                str(current),
            ],
            cwd=str(root),
            env=env,
            timeout=120,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return


def _pending_candidate_exists(root: Path, current: str) -> bool:
    try:
        return pending_candidate(root, current, quarantine_corrupt=True) is not None
    except Exception:
        return False


def launch_managed(
    root: Path,
    argv: list[str] | None = None,
    *,
    python_exe: Path | None = None,
    ready_timeout: float = 120.0,
    max_recovery_restarts: int = 3,
    recovery_window_seconds: float = 1800.0,
    popen_fn: Callable[..., Any] = subprocess.Popen,
    offline_check_fn: Callable[[Path, Path, str], None] | None = None,
    check_on_launch: bool = True,
    startup_check_fn: Callable[[Path, str], None] | None = None,
) -> int:
    """Supervise managed version selection, update application, rollback, and recovery restarts."""
    root_path = Path(root).resolve()
    extra_args = list(argv or ())
    exe = _resolve_launcher_python(root_path, python_exe)
    recovery_timestamps: list[float] = []
    recovery_restarted = False
    first_launch = True

    while True:
        current = active_version(root_path)
        deferred = False
        deferred_reason = ""

        # OnlineTrader-style startup update check & download before applying pending updates.
        if (
            first_launch
            and check_on_launch
            and not recovery_restarted
            and (root_path / "update-source.json").is_file()
            and not _pending_candidate_exists(root_path, current)
        ):
            try:
                if startup_check_fn is not None:
                    startup_check_fn(root_path, current)
                else:
                    _run_default_startup_update_check(root_path, exe, current)
            except Exception:
                pass
        first_launch = False

        # Update always takes priority over recovery restarts.
        try:
            selected = apply_pending(root_path, current, offline_check_fn=offline_check_fn)
        except Exception as exc:
            selected = current
            deferred = True
            deferred_reason = str(exc).strip()[:512] or "安装前检查或版本切换失败，已继续使用当前版本"

        state = _read_active_state(root_path)
        selected = state["version"]
        previous = state.get("previous")
        ver_dir = (root_path / "versions" / selected).resolve()
        entry_script = ver_dir / "scripts" / "run_wh6_workbench.py"
        if not entry_script.is_file():
            if previous:
                with runtime_lease(root_path, exclusive=True):
                    atomic_json(root_path / "active.json", {"version": previous})
                    (root_path / "updates").mkdir(parents=True, exist_ok=True)
                    (root_path / "updates" / f"{selected}.failed").touch()
                continue
            raise BootstrapUpdateError(f"当前版本缺少启动入口: {entry_script}")

        with tempfile.TemporaryDirectory(dir=root_path, prefix=".launch-") as session:
            ready_file = Path(session) / "ready"
            env = dict(os.environ)
            env["WH_HELPER_ROOT"] = str(root_path)
            env["WH_HELPER_VERSION_DIR"] = str(ver_dir)
            env["WH_HELPER_UPDATE_READY"] = str(ready_file)
            env["PYTHONPATH"] = str((ver_dir / "src").resolve())
            if deferred:
                env["WH_HELPER_UPDATE_DEFERRED"] = "1"
                env["WH_HELPER_UPDATE_DEFERRED_REASON"] = deferred_reason
            else:
                env.pop("WH_HELPER_UPDATE_DEFERRED", None)
                env.pop("WH_HELPER_UPDATE_DEFERRED_REASON", None)
            if recovery_restarted:
                env["WH_HELPER_RECOVERY_RESTARTED"] = "1"
            else:
                env.pop("WH_HELPER_RECOVERY_RESTARTED", None)

            with runtime_lease(root_path, exclusive=False):
                try:
                    proc = popen_fn(
                        [str(exe), "-X", "utf8", str(entry_script), *extra_args],
                        cwd=str(root_path),
                        env=env,
                    )
                except OSError:
                    result = EXIT_ERROR
                else:
                    if previous:
                        deadline = time.monotonic() + max(1.0, float(ready_timeout))
                        while not ready_file.exists() and proc.poll() is None and time.monotonic() < deadline:
                            time.sleep(0.1)
                        if ready_file.exists():
                            atomic_json(root_path / "active.json", {"version": selected})
                            write_update_status(
                                root_path,
                                "CURRENT",
                                f"已成功更新并运行版本 {selected}",
                                current=selected,
                            )
                            previous = None
                        elif proc.poll() is None:
                            proc.terminate()
                    result = int(proc.wait())

            if previous and not ready_file.exists():
                version_key(previous)
                _wait_for_lease_available(root_path, timeout_seconds=10.0)
                with runtime_lease(root_path, exclusive=True):
                    atomic_json(root_path / "active.json", {"version": previous})
                    (root_path / "updates").mkdir(parents=True, exist_ok=True)
                    (root_path / "updates" / f"{selected}.failed").touch()
                    write_update_status(
                        root_path,
                        "FAILED",
                        f"新版本 {selected} 启动未就绪，已自动回滚至 {previous}",
                        current=previous,
                        candidate=selected,
                    )
                recovery_restarted = False
                continue

        if result == RESTART_FOR_UPDATE:
            extra_args = [a for a in extra_args if a != "--auto-start"]
            recovery_restarted = False
            _wait_for_lease_available(root_path, timeout_seconds=15.0)
            continue

        if result == RESTART_FOR_RECOVERY:
            extra_args = [a for a in extra_args if a != "--auto-start"]
            now = time.monotonic()
            recovery_timestamps = [ts for ts in recovery_timestamps if now - ts <= recovery_window_seconds]
            if len(recovery_timestamps) >= max(0, int(max_recovery_restarts)):
                write_update_status(
                    root_path,
                    "FAILED",
                    f"故障恢复重启已达到窗口上限（{max_recovery_restarts} 次），已停止自动重启",
                    current=selected,
                )
                return result
            recovery_timestamps.append(now)
            recovery_restarted = True
            _wait_for_lease_available(root_path, timeout_seconds=15.0)
            continue

        return result


def is_managed_green_root(root: Path) -> bool:
    root_path = Path(root)
    return (root_path / "active.json").is_file() and (root_path / "versions").is_dir()
