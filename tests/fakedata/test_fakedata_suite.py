"""Unittest / pytest entry point for the WH_Helper fakedata replay & fault-recovery suite."""

from __future__ import annotations

from pathlib import Path
import unittest

from tests.fakedata.scenarios import run_all_scenarios

_REPO_ROOT = Path(__file__).resolve().parents[2]
_OT_FIXTURE = (
    _REPO_ROOT.parent
    / "online-trader"
    / "qa"
    / "fixtures"
    / "market"
    / "synthetic"
    / "2026-11-25-fullmarket-v1"
    / "market_fixture.sqlite3"
)


class FakeDataSuiteTests(unittest.TestCase):
    def test_all_fakedata_scenarios_pass_with_default_or_generated_fixture(self) -> None:
        fixture = _OT_FIXTURE if _OT_FIXTURE.is_file() else None
        results = run_all_scenarios(fixture, seed=20261219, minutes=15)
        self.assertEqual(len(results), 8)
        failures = [f"{r.scenario_id}: {r.error}" for r in results if r.status != "PASS"]
        self.assertEqual(failures, [], f"FakeData scenarios failed:\n" + "\n".join(failures))


if __name__ == "__main__":
    unittest.main()
