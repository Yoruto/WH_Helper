"""Launch the PySide6 WH_Helper trading workbench."""

from __future__ import annotations

import argparse
import os
from pathlib import Path
import sys

_SRC_DIR = str(Path(__file__).resolve().parents[1] / "src")
sys.path.insert(0, _SRC_DIR)
_existing_pp = os.environ.get("PYTHONPATH", "")
if _SRC_DIR not in _existing_pp.split(os.pathsep):
    os.environ["PYTHONPATH"] = f"{_SRC_DIR}{os.pathsep}{_existing_pp}" if _existing_pp else _SRC_DIR

from workbench import launch_workbench


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", default="config/symbols_sim.json", help="多品种配置文件路径")
    parser.add_argument("--bridge", default=None, help="覆盖配置中的 Bridge 类型 (wh6 | mock)")
    parser.add_argument("--pid", type=int, default=None, help="WH6 模拟版进程 PID")
    parser.add_argument("--auto-start", action="store_true", help="启动工作台后自动检测账户并启动策略引擎")
    args = parser.parse_args()
    return launch_workbench(
        config_path=args.config,
        bridge_name=args.bridge,
        pid=args.pid,
        auto_start=args.auto_start,
    )


if __name__ == "__main__":
    raise SystemExit(main())
