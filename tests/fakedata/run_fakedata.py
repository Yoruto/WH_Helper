"""CLI entry point for WH_Helper fakedata replay & fault-recovery testing."""

from __future__ import annotations

import argparse
from datetime import datetime, timezone
import hashlib
import json
from pathlib import Path
import subprocess
import sys

_REPO_ROOT = Path(__file__).resolve().parents[2]
_SRC_DIR = _REPO_ROOT / "src"
for _p in (str(_REPO_ROOT), str(_SRC_DIR)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from tests.fakedata.scenarios import run_all_scenarios

DEFAULT_OT_FIXTURE = (
    _REPO_ROOT.parent
    / "online-trader"
    / "qa"
    / "fixtures"
    / "market"
    / "synthetic"
    / "2026-11-25-fullmarket-v1"
    / "market_fixture.sqlite3"
)


def _git_head() -> str:
    proc = subprocess.run(
        ["git", "-C", str(_REPO_ROOT), "rev-parse", "HEAD"],
        capture_output=True,
        text=True,
        check=False,
    )
    return proc.stdout.strip() if proc.returncode == 0 else "unknown"


def _sha256_file(path: Path) -> str | None:
    if not path.is_file():
        return None
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--fixture",
        default=None,
        help="外部 MARKET_REPLAY_FIXTURE/1 SQLite 文件路径（默认优先使用 sibling online-trader fixture）",
    )
    parser.add_argument("--generate", action="store_true", help="强制使用本地生成器生成 fakedata（忽略外部 fixture）")
    parser.add_argument("--seed", type=int, default=20261219, help="本地生成器确定性随机种子")
    parser.add_argument("--minutes", type=int, default=15, help="本地生成器模拟时长（分钟）")
    parser.add_argument("--no-report", action="store_true", help="不写入 .local/fakedata-reports/ 报告文件")
    args = parser.parse_args(argv)

    fixture_path: Path | None = None
    fixture_source = "local_generator"
    if not args.generate:
        if args.fixture:
            candidate = Path(args.fixture).resolve()
            if not candidate.is_file():
                print(f"ERROR: 未找到指定的 fixture: {candidate}", file=sys.stderr)
                return 2
            fixture_path = candidate
            fixture_source = "explicit_fixture"
        elif DEFAULT_OT_FIXTURE.is_file():
            fixture_path = DEFAULT_OT_FIXTURE
            fixture_source = "online_trader_default"

    results = run_all_scenarios(fixture_path, seed=args.seed, minutes=args.minutes)
    passed = sum(1 for r in results if r.status == "PASS")
    failed = sum(1 for r in results if r.status == "FAIL")

    summary = {
        "schema": "WH_HELPER_FAKEDATA_REPORT/1",
        "generated_at_utc": datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"),
        "git_sha": _git_head(),
        "fixture_source": fixture_source,
        "fixture_path": str(fixture_path) if fixture_path else None,
        "fixture_sha256": _sha256_file(fixture_path) if fixture_path else None,
        "seed": args.seed,
        "minutes": args.minutes,
        "counts": {"PASS": passed, "FAIL": failed, "TOTAL": len(results)},
        "scenarios": [r.to_dict() for r in results],
    }

    for r in results:
        mark = "PASS" if r.status == "PASS" else "FAIL"
        line = f"[{mark}] {r.scenario_id} {r.title} (steps={r.duration_steps}, orders={r.orders_submitted}, trades={r.trades_recorded})"
        if r.error:
            line += f" -> {r.error}"
        print(line)
    print(f"\nSummary: PASS={passed} FAIL={failed} TOTAL={len(results)} source={fixture_source}")

    if not args.no_report:
        ts = datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S")
        out_dir = _REPO_ROOT / ".local" / "fakedata-reports" / ts
        out_dir.mkdir(parents=True, exist_ok=True)
        report_file = out_dir / "summary.json"
        report_file.write_text(json.dumps(summary, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        print(f"Report written: {report_file}")

    return 0 if failed == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
