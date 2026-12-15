"""Launch the PySide6 WH_Helper trading workbench."""

from __future__ import annotations

import argparse
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'src'))

from wh6_bridge.workbench import launch_workbench


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--config', default='config/symbols_sim.json', help='多品种配置文件路径')
    parser.add_argument('--pid', type=int, default=None, help='WH6 模拟版进程 PID')
    args = parser.parse_args()
    return launch_workbench(config_path=args.config, pid=args.pid)


if __name__ == '__main__':
    raise SystemExit(main())
