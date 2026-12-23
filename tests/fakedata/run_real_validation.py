"""CLI runner for the production-config real validation matrix (RV-01..RV-05)."""

from __future__ import annotations

import argparse
from datetime import datetime, timezone
import json
from pathlib import Path
import subprocess
import sys

_REPO_ROOT = Path(__file__).resolve().parents[2]
_SRC_DIR = _REPO_ROOT / "src"
for _p in (str(_REPO_ROOT), str(_SRC_DIR)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from tests.fakedata.real_config_matrix import run_real_validation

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


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--fixture", default=None, help="SQLite MARKET_REPLAY_FIXTURE/1 路径")
    parser.add_argument("--no-report", action="store_true", help="不写入 .local/fakedata-reports/ 报告")
    args = parser.parse_args(argv)

    fixture_path: Path | None = None
    if args.fixture:
        cand = Path(args.fixture).resolve()
        if not cand.is_file():
            print(f"ERROR: 未找到指定的 fixture: {cand}", file=sys.stderr)
            return 2
        fixture_path = cand
    elif DEFAULT_OT_FIXTURE.is_file():
        fixture_path = DEFAULT_OT_FIXTURE

    results = run_real_validation(fixture_path)
    passed = sum(1 for r in results if r.status == "PASS")
    failed = sum(1 for r in results if r.status == "FAIL")
    warned = sum(1 for r in results if r.status == "WARN")

    for r in results:
        line = f"[{r.status}] {r.case_id} {r.title}"
        if r.failure_summary:
            line += f"\n       -> {r.failure_summary}"
        print(line)
    print(f"\nSummary: PASS={passed} FAIL={failed} WARN={warned} TOTAL={len(results)} commit={_git_head()[:7]}")

    if not args.no_report:
        ts = datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S")
        out_dir = _REPO_ROOT / ".local" / "fakedata-reports" / f"real-validation-{ts}"
        out_dir.mkdir(parents=True, exist_ok=True)
        out_file = out_dir / "summary.json"
        payload = {
            "schema": "WH_HELPER_REAL_VALIDATION/1",
            "generated_at_utc": datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"),
            "git_sha": _git_head(),
            "counts": {"PASS": passed, "FAIL": failed, "WARN": warned, "TOTAL": len(results)},
            "results": [r.to_dict() for r in results],
        }
        out_file.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        print(f"Report written: {out_file}")

    return 1 if failed > 0 else 0


if __name__ == "__main__":
    raise SystemExit(main())
