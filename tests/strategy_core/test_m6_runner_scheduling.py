"""Regression tests for M6: tick-decoupled periodic account sync, read-failure backoff, and scheduling order."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "src"))

from bridges.mock import MockBridge
from contracts import BridgeError, MarketQuote, Order, OrderStatus
from strategy_core.runtime.runner import MultiSymbolRunner

_BEIJING = timezone(timedelta(hours=8))


@dataclass(frozen=True)
class _SimpleQuote:
    contract_id: str
    source_time_utc: str | None
    last: str | None
    day_high: str | None
    day_low: str | None
    bid1: str | None
    ask1: str | None
    tick_size: str | None
    lower_limit: str | None
    upper_limit: str | None


def _quote(contract_id: str, price: float, wall_iso: str, tick_size: str = "1") -> MarketQuote:
    return _SimpleQuote(
        contract_id=contract_id,
        source_time_utc=wall_iso,
        last=str(price),
        bid1=str(price),
        ask1=str(price),
        day_high=str(price + 5),
        day_low=str(price - 5),
        tick_size=tick_size,
        lower_limit=str(price - 200),
        upper_limit=str(price + 200),
    )


class _Feed:
    def __init__(self, quotes: list[MarketQuote] | None = None) -> None:
        self._quotes = list(quotes or [])

    def set_quotes(self, quotes: list[MarketQuote]) -> None:
        self._quotes = list(quotes)

    def poll_supervision(self) -> None:
        return None

    def drain_snapshots(self) -> list[MarketQuote]:
        q, self._quotes = self._quotes, []
        return q


def _spec(cid: str) -> dict:
    return {
        "contract_id": cid,
        "open_offset": "20",
        "stop_offset": "10",
        "profit_offset": "20",
        "tick_size": "1",
        "multiplier": "10",
        "order_volume": 1,
    }


class M6RunnerSchedulingTests(unittest.TestCase):
    def test_periodic_sync_runs_without_ticks_when_flat_and_handles_orphan_and_unmatched_open(self) -> None:
        bridge = MockBridge(auto_fill=True)
        bridge.connect()
        bridge.seed_position("SHFE.rb2701", "LONG", today_qty=1)
        bridge._orders["ORD-EXT-1"] = Order(
            order_id="ORD-EXT-1",
            contract="SHFE.al2702",
            side="BUY",
            offset="OPEN",
            quantity=1,
            filled_quantity=0,
            price=Decimal("19000"),
            status=OrderStatus.SUBMITTED,
        )
        feed = _Feed()
        wall_dt = datetime(2026, 12, 21, 14, 30, 0, tzinfo=_BEIJING)

        with tempfile.TemporaryDirectory() as tmp:
            runner = MultiSymbolRunner(
                symbols=[_spec("SHFE.rb2701"), _spec("SHFE.al2702")],
                settings={"block_trading_breaks": False},
                bridge=bridge,
                market_feed=feed,
                state_path=Path(tmp) / "state.json",
                check_execution_allowed=lambda: (True, "OK"),
            )
            runner._last_pending_reconcile_mono = -10.0  # force periodic sync due
            events = runner.step(now=wall_dt)
            by_cid = {e["contract_id"]: e["outcome"]["decision"]["reason"] for e in events}
            self.assertEqual(by_cid.get("SHFE.rb2701"), "CONVERGE_EXCESS_POS")
            self.assertEqual(by_cid.get("SHFE.al2702"), "UNMATCHED_OPEN_CANCEL")

    def test_account_read_failure_backs_off_keeps_stale_blocks_entry_and_recovers(self) -> None:
        class _FlakyBridge(MockBridge):
            def __init__(self) -> None:
                super().__init__(auto_fill=True)
                self.fail_next: BridgeError | None = None
                self.read_calls = 0

            def get_account(self):
                self.read_calls += 1
                if self.fail_next is not None:
                    raise self.fail_next
                return super().get_account()

        bridge = _FlakyBridge()
        bridge.connect()
        wall_dt = datetime(2026, 12, 21, 14, 30, 0, tzinfo=_BEIJING)
        feed = _Feed([_quote("SHFE.rb2701", 3500.0, wall_dt.isoformat())])

        with tempfile.TemporaryDirectory() as tmp:
            runner = MultiSymbolRunner(
                symbols=[_spec("SHFE.rb2701")],
                settings={"block_trading_breaks": False},
                bridge=bridge,
                market_feed=feed,
                state_path=Path(tmp) / "state.json",
                check_execution_allowed=lambda: (True, "OK"),
            )
            # First read succeeds to populate _last_valid_account
            runner.step(now=wall_dt)
            self.assertIsNotNone(runner._last_valid_account)
            calls_after_ok = bridge.read_calls

            # Transient read failure -> step does NOT crash, marks stale, blocks new entry, sets backoff
            bridge.fail_next = BridgeError("window busy", code="E_WH6_READ_TIMEOUT")
            feed.set_quotes([_quote("SHFE.rb2701", 3500.0, wall_dt.isoformat())])
            events_fail = runner.step(now=wall_dt)
            self.assertEqual(len(events_fail), 1)
            self.assertEqual(events_fail[0]["outcome"]["decision"]["reason"], "ACCOUNT_NOT_READY")
            self.assertTrue(any("ACCOUNT_READ_FAILED:" in w for w in events_fail[0]["outcome"]["warnings"]))
            self.assertEqual(runner._account_sync_failures, 1)
            self.assertEqual(bridge.read_calls, calls_after_ok + 1)

            # During backoff window, another non-urgent tick reuses stale ref without hammering bridge
            feed.set_quotes([_quote("SHFE.rb2701", 3501.0, wall_dt.isoformat())])
            runner.step(now=wall_dt)
            self.assertEqual(bridge.read_calls, calls_after_ok + 1)

            # Once backoff expires and bridge recovers, error state resets cleanly
            runner._account_sync_next_retry_mono = 0.0
            bridge.fail_next = None
            feed.set_quotes([_quote("SHFE.rb2701", 3502.0, wall_dt.isoformat())])
            runner.step(now=wall_dt)
            self.assertEqual(runner._account_sync_failures, 0)
            self.assertIsNone(runner._last_account_sync_error)

            # Hard account mismatch MUST propagate
            bridge.fail_next = BridgeError("wrong account", code="E_WH6_ACCOUNT_MISMATCH")
            runner._account_sync_next_retry_mono = 0.0
            feed.set_quotes([_quote("SHFE.rb2701", 3502.0, wall_dt.isoformat())])
            with self.assertRaises(BridgeError) as ctx:
                runner.step(now=wall_dt)
            self.assertEqual(ctx.exception.code, "E_WH6_ACCOUNT_MISMATCH")

    def test_scheduling_order_puts_due_contracts_before_flat_snaps(self) -> None:
        bridge = MockBridge(auto_fill=True)
        bridge.connect()
        bridge.seed_position("SHFE.rb2701", "LONG", today_qty=1)  # urgent tail-close (no tick)
        bridge._orders["ORD-DUE-OPEN"] = Order(
            order_id="ORD-DUE-OPEN",
            contract="SHFE.al2702",
            side="BUY",
            offset="OPEN",
            quantity=1,
            filled_quantity=0,
            price=Decimal("19000"),
            status=OrderStatus.SUBMITTED,
        )
        wall_dt = datetime(2026, 12, 21, 14, 59, 0, tzinfo=_BEIJING)
        feed = _Feed(
            [
                _quote("SHFE.cu2702", 75000.0, wall_dt.isoformat()),  # flat snap
                _quote("SHFE.au2702", 620.0, wall_dt.isoformat()),  # priority snap (has position)
            ]
        )

        with tempfile.TemporaryDirectory() as tmp:
            runner = MultiSymbolRunner(
                symbols=[_spec("SHFE.rb2701"), _spec("SHFE.al2702"), _spec("SHFE.cu2702"), _spec("SHFE.au2702")],
                settings={"close_before_seconds": 90, "block_trading_breaks": False},
                bridge=bridge,
                market_feed=feed,
                state_path=Path(tmp) / "state.json",
                check_execution_allowed=lambda: (True, "OK"),
            )
            runner.state_by_symbol["SHFE.rb2701"]["position"] = {
                "direction": "LONG",
                "target_max_qty": 1,
                "actual_qty": 1,
                "theory": "3500",
                "stop": "50",
                "profit": "50",
                "peak": "0",
                "protected": False,
                "half_stage": 0,
                "exit_target": None,
                "entry_kind": "NORMAL_ENTRY",
            }
            runner.state_by_symbol["SHFE.au2702"]["position"] = {
                "direction": "LONG",
                "target_max_qty": 1,
                "actual_qty": 1,
                "theory": "620",
                "stop": "50",
                "profit": "50",
                "peak": "0",
                "protected": False,
                "half_stage": 0,
                "exit_target": None,
                "entry_kind": "NORMAL_ENTRY",
            }
            events = runner.step(now=wall_dt)
            order = [e["contract_id"] for e in events]
            # 1) rb2701 (no-tick tail-close), 2) au2702 (tick tail-close),
            # 3) al2702 (due unmatched OPEN), 4) cu2702 (flat snap)
            self.assertEqual(order, ["SHFE.rb2701", "SHFE.au2702", "SHFE.al2702", "SHFE.cu2702"])

    def test_reconcile_now_surfaces_save_failure_and_scans_broker_occupied(self) -> None:
        bridge = MockBridge(auto_fill=True)
        bridge.connect()
        bridge.seed_position("SHFE.rb2701", "LONG", today_qty=1)
        wall_dt = datetime(2026, 12, 21, 14, 30, 0, tzinfo=_BEIJING)

        with tempfile.TemporaryDirectory() as tmp:
            runner = MultiSymbolRunner(
                symbols=[_spec("SHFE.rb2701")],
                settings={"block_trading_breaks": False},
                bridge=bridge,
                market_feed=_Feed(),
                state_path=Path(tmp) / "state.json",
            )
            with patch.object(runner.store, "save", side_effect=OSError("disk full")):
                events = runner.reconcile_now(now=wall_dt)
            self.assertEqual(len(events), 1)
            self.assertEqual(events[0]["contract_id"], "SHFE.rb2701")
            self.assertIn("persist_error", runner.state_by_symbol["SHFE.rb2701"])
            self.assertTrue(any(w.startswith("STATE_PERSIST_FAILED:") for w in events[0]["outcome"]["warnings"]))


if __name__ == "__main__":
    unittest.main()
