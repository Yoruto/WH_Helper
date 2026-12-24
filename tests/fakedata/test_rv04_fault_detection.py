"""Regression tests for v0.5.0 Batch 6 (acceptance §4): RV-04 replay fault-detection strength."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import patch

from tests.fakedata.real_config_matrix import (
    _ManualFeed,
    rv04_full_night_to_day_fixture_replay,
)

_BJ = timezone(timedelta(hours=8))


def _create_mini_fixture_db(
    path: Path,
    *,
    include_night: bool = True,
    include_day: bool = True,
    symbols: tuple[str, ...] = ("SHFE.ag2702", "DCE.p2701", "CZCE.OI701"),
    trigger_signal: bool = False,
) -> Path:
    """Create a minimal synthetic SQLite fixture matching OnlineTrader schema for fast offline RV-04 tests."""
    conn = sqlite3.connect(str(path))
    try:
        conn.executescript(
            """
            CREATE TABLE instruments (
                symbol TEXT PRIMARY KEY,
                exchange_id TEXT,
                instrument_id TEXT,
                price_tick TEXT,
                volume_multiple TEXT,
                upper_limit REAL,
                lower_limit REAL,
                trading_day TEXT
            );
            CREATE TABLE market_ticks (
                symbol TEXT,
                source_timestamp_ns INTEGER,
                sequence INTEGER,
                last_price REAL,
                highest REAL,
                lowest REAL,
                bid_price1 REAL,
                ask_price1 REAL,
                lower_limit REAL,
                upper_limit REAL,
                open_price REAL,
                volume INTEGER
            );
            """
        )
        inst_rows = [
            ("SHFE.ag2702", "SHFE", "ag2702", "1", "15", 12000.0, 8000.0, "2026-11-25"),
            ("DCE.p2701", "DCE", "p2701", "2", "10", 9000.0, 7000.0, "2026-11-25"),
            ("CZCE.OI701", "CZCE", "OI701", "1", "10", 10000.0, 8000.0, "2026-11-25"),
        ]
        conn.executemany("INSERT INTO instruments VALUES (?, ?, ?, ?, ?, ?, ?, ?)", inst_rows)

        # Base prices chosen with narrow day_high/day_low range so trigger_signal=False produces 0 legal entries
        bases = {
            "SHFE.ag2702": (9800.0, 9805.0, 9795.0, 8000.0, 12000.0),
            "DCE.p2701": (8000.0, 8004.0, 7996.0, 7000.0, 9000.0),
            "CZCE.OI701": (9000.0, 9004.0, 8996.0, 8000.0, 10000.0),
        }
        times: list[datetime] = []
        if include_night:
            # 2026-11-24 21:05..21:08 Beijing (trading_day 2026-11-25 night)
            t_n = datetime(2026, 11, 24, 21, 5, 0, tzinfo=_BJ)
            times.extend([t_n + timedelta(minutes=i) for i in range(4)])
        if include_day:
            # 2026-11-25 09:10..09:13 Beijing (trading_day 2026-11-25 day)
            t_d = datetime(2026, 11, 25, 9, 10, 0, tzinfo=_BJ)
            times.extend([t_d + timedelta(minutes=i) for i in range(4)])

        tick_rows = []
        seq = 0
        for idx, dt in enumerate(times):
            ts_ns = int(dt.astimezone(timezone.utc).timestamp() * 1_000_000_000)
            for sym in symbols:
                seq += 1
                base, hi, lo, lim_lo, lim_hi = bases[sym]
                px = base + (200.0 if (trigger_signal and idx == len(times) - 1) else 0.0)
                cur_hi = max(hi, px)
                tick_rows.append((sym, ts_ns, seq, px, cur_hi, lo, px, px, lim_lo, lim_hi, base, 100 + idx))
        conn.executemany("INSERT INTO market_ticks VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)", tick_rows)
        conn.commit()
    finally:
        conn.close()
    return path


class TestRv04FaultDetection(unittest.TestCase):
    def test_rv04_fails_when_drain_snapshots_drops_all_quotes(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db = _create_mini_fixture_db(Path(tmp) / "mini.sqlite3", include_night=True, include_day=True)
            with patch.object(_ManualFeed, "drain_snapshots", return_value=[]):
                res = rv04_full_night_to_day_fixture_replay(db)
            self.assertEqual(
                res.status,
                "FAIL",
                f"RV-04 must FAIL when all quotes are dropped, got {res.status} ({res.details})",
            )
            self.assertEqual(res.details.get("quotes_consumed"), 0)

    def test_rv04_fails_when_only_one_session_is_covered(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db_day_only = _create_mini_fixture_db(Path(tmp) / "day.sqlite3", include_night=False, include_day=True)
            res_day = rv04_full_night_to_day_fixture_replay(db_day_only)
            self.assertEqual(res_day.status, "FAIL", "Day-only replay missing NIGHT session must FAIL")

            db_night_only = _create_mini_fixture_db(Path(tmp) / "night.sqlite3", include_night=True, include_day=False)
            res_night = rv04_full_night_to_day_fixture_replay(db_night_only)
            self.assertEqual(res_night.status, "FAIL", "Night-only replay missing DAY session must FAIL")

    def test_rv04_fails_when_a_mapped_symbol_never_receives_decisions(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db_partial = _create_mini_fixture_db(
                Path(tmp) / "partial.sqlite3",
                include_night=True,
                include_day=True,
                symbols=("SHFE.ag2702", "DCE.p2701"),  # missing CZCE.OI701
            )
            res = rv04_full_night_to_day_fixture_replay(db_partial)
            self.assertEqual(res.status, "FAIL", "Missing decision coverage for CZCE.OI701 must FAIL")

    def test_rv04_passes_valid_no_signal_night_and_day_fixture_with_zero_orders(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db_ok = _create_mini_fixture_db(
                Path(tmp) / "nosig.sqlite3",
                include_night=True,
                include_day=True,
                trigger_signal=False,
            )
            res = rv04_full_night_to_day_fixture_replay(db_ok)
            self.assertEqual(
                res.status, "PASS", f"Valid night+day no-signal fixture should PASS: {res.failure_summary}"
            )
            self.assertEqual(res.details.get("orders_submitted"), 0)
            self.assertGreater(res.details.get("quotes_consumed", 0), 0)
            self.assertGreater(res.details.get("valid_quotes_consumed", 0), 0)
            self.assertEqual(set(res.details.get("sessions_covered", [])), {"NIGHT", "DAY"})
            self.assertEqual(res.details.get("fixture"), "nosig.sqlite3")


if __name__ == "__main__":
    unittest.main()
