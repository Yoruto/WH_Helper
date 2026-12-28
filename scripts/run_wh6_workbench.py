"""Launch the PySide6 WH_Helper trading workbench."""

from __future__ import annotations

import argparse
import os
from pathlib import Path
import subprocess
import sys
import time

_SRC_DIR = str(Path(__file__).resolve().parents[1] / "src")
sys.path.insert(0, _SRC_DIR)
_existing_pp = os.environ.get("PYTHONPATH", "")
if _SRC_DIR not in _existing_pp.split(os.pathsep):
    os.environ["PYTHONPATH"] = f"{_SRC_DIR}{os.pathsep}{_existing_pp}" if _existing_pp else _SRC_DIR

from contracts import (
    ENV_RECOVERY_RESTART_HISTORY,
    ENV_RECOVERY_RESTARTED,
    ENV_VERSION_DIR,
    RESTART_FOR_RECOVERY,
)
from workbench import launch_workbench

_UNMANAGED_RECOVERY_WINDOW_SECONDS = 1800.0
_UNMANAGED_RECOVERY_MAX_RESTARTS = 3


def _spawn_unmanaged_recovery_relaunch(args: argparse.Namespace) -> bool:
    """Relaunch workbench after RESTART_FOR_RECOVERY when not hosted by bootstrap_updater."""
    now = time.time()
    raw_hist = os.environ.get(ENV_RECOVERY_RESTART_HISTORY, "")
    recent: list[float] = []
    for tok in raw_hist.split(","):
        tok = tok.strip()
        if not tok:
            continue
        try:
            ts = float(tok)
        except ValueError:
            continue
        if now - ts <= _UNMANAGED_RECOVERY_WINDOW_SECONDS:
            recent.append(ts)

    if len(recent) >= _UNMANAGED_RECOVERY_MAX_RESTARTS:
        return False
    recent.append(now)

    cmd: list[str] = [sys.executable, "-X", "utf8", str(Path(__file__).resolve())]
    if args.config:
        cmd.extend(["--config", str(args.config)])
    if args.symbols:
        cmd.extend(["--symbols", str(args.symbols)])
    if args.bridge:
        cmd.extend(["--bridge", str(args.bridge)])
    if args.pid is not None:
        cmd.extend(["--pid", str(args.pid)])
    # Explicitly omit --auto-start; post-recovery resume is governed solely by the one-time token.

    child_env = dict(os.environ)
    child_env[ENV_RECOVERY_RESTARTED] = "1"
    child_env[ENV_RECOVERY_RESTART_HISTORY] = ",".join(f"{ts:.3f}" for ts in recent)

    popen_kwargs: dict[str, object] = {
        "cwd": str(Path(__file__).resolve().parents[1]),
        "env": child_env,
    }
    if os.name == "nt":
        popen_kwargs["creationflags"] = getattr(subprocess, "DETACHED_PROCESS", 0) | getattr(
            subprocess, "CREATE_NEW_PROCESS_GROUP", 0
        )
    subprocess.Popen(cmd, **popen_kwargs)  # type: ignore[arg-type]
    return True


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", default=None, help="运行配置路径（默认 config/runtime.json，兼容旧单文件配置）")
    parser.add_argument("--symbols", default=None, help="覆盖合约清单配置路径（如 config/symbols_night.json）")
    parser.add_argument("--bridge", default=None, help="覆盖配置中的 Bridge 类型 (wh6 | mock)")
    parser.add_argument("--pid", type=int, default=None, help="WH6 模拟版进程 PID")
    parser.add_argument("--auto-start", action="store_true", help="启动工作台后自动检测账户并启动策略引擎")
    args = parser.parse_args(argv)
    code = launch_workbench(
        config_path=args.config,
        symbols_path=args.symbols,
        bridge_name=args.bridge,
        pid=args.pid,
        auto_start=args.auto_start,
    )
    if (
        code == RESTART_FOR_RECOVERY
        and not os.environ.get(ENV_VERSION_DIR)
        and os.environ.get("QT_QPA_PLATFORM") != "offscreen"
    ):
        try:
            _spawn_unmanaged_recovery_relaunch(args)
        except Exception:
            pass
    if os.environ.get("QT_QPA_PLATFORM") != "offscreen":
        from contracts import arm_process_exit_watchdog

        arm_process_exit_watchdog(code, timeout_seconds=3.0)
    return code


if __name__ == "__main__":
    raise SystemExit(main())
