"""Offline unit tests for Strategy Core with MockBridge (zero WH6 dependency)."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path
import sys
import tempfile
import time
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "src"))

from bridges.mock import MockBridge
from contracts import OrderStatus
from strategy_core.execution.close_routes import close_routes
from strategy_core.execution.order_risk import terminal
from strategy_core.execution.policy import select_price
from strategy_core.market.market_data import normalize_ctp_depth
from strategy_core.runtime import BarAggregator, MultiSymbolRunner, run_once
from strategy_core.state import StateStore, default_symbol_state, reconcile_symbol_state

_BJ = timezone(timedelta(hours=8))


def _make_ctp_snap(last: float, bid1: float, ask1: float, contract_id: str = "CFFEX.IF2612"):
    symbol = contract_id.split(".")[-1]
    exchange = contract_id.split(".")[0]
    return normalize_ctp_depth(
        {
            "InstrumentID": symbol,
            "ExchangeID": exchange,
            "ActionDay": "20261215",
            "TradingDay": "20261215",
            "UpdateTime": "09:35:00",
            "UpdateMillisec": 500,
            "LastPrice": last,
            "BidPrice1": bid1,
            "AskPrice1": ask1,
            "HighestPrice": last + 10.0,
            "LowestPrice": last - 10.0,
            "UpperLimitPrice": 4380.0,
            "LowerLimitPrice": 3580.0,
        },
        contract_id=contract_id,
        source_epoch=1,
        recv_seq=1,
        received_mono_ns=time.monotonic_ns(),
        tick_size="0.2",
    )


class _FakeMarketFeed:
    def __init__(self, batches: list[list]) -> None:
        self._batches = list(batches)
        self.started_contracts: list[str] = []
        self.closed = False

    def start(self, contracts) -> None:
        self.started_contracts = list(contracts)

    def poll_supervision(self) -> None:
        return None

    def drain_snapshots(self) -> list:
        return self._batches.pop(0) if self._batches else []

    def status(self) -> dict:
        return {"state": "CONNECTED" if not self.closed else "STOPPED"}

    def close(self) -> None:
        self.closed = True


class StrategyCoreTests(unittest.TestCase):
    def test_policy_select_price(self) -> None:
        market = {
            "last": "3980",
            "bid1": "3979.8",
            "ask1": "3980.2",
            "tick_size": "0.2",
            "lower_limit": "3580",
            "upper_limit": "4380",
            "complete": True,
            "fresh": True,
            "is_trading": True,
            "quality": "CONTIGUOUS",
        }
        prop = select_price("BUY", market)
        self.assertEqual(prop["price"], "3980.2")
        self.assertTrue(prop["allowed"])

    def test_close_routes_shfe_today_vs_yesterday(self) -> None:
        fills = [
            {
                "event_seq": 1,
                "contract_id": "SHFE.ag2702",
                "direction": "LONG",
                "trading_day": "2026-12-14",
                "quantity": 1,
                "effect": "OPEN",
                "trade_key": "t1",
            },
            {
                "event_seq": 2,
                "contract_id": "SHFE.ag2702",
                "direction": "LONG",
                "trading_day": "2026-12-15",
                "quantity": 2,
                "effect": "OPEN",
                "trade_key": "t2",
            },
        ]
        plan = close_routes(
            contract_id="SHFE.ag2702",
            direction="LONG",
            current_day="2026-12-15",
            fills=fills,
            native={"today": 2, "historical": 1, "total": 3},
            orders=[],
            target_quantity=2,
        )
        self.assertEqual(sum(r["quantity"] for r in plan["routes"]), 2)

    def test_order_risk_terminal(self) -> None:
        self.assertTrue(
            terminal(
                {
                    "terminal_confirmed": True,
                    "reported_fill_qty": 1,
                    "filled_qty": 1,
                    "send_state": "SENT",
                }
            )
        )
        self.assertFalse(
            terminal(
                {
                    "terminal_confirmed": True,
                    "reported_fill_qty": 1,
                    "filled_qty": 1,
                    "send_state": "UNKNOWN",
                }
            )
        )

    def test_state_store_and_reconciliation_with_mock_bridge(self) -> None:
        bridge = MockBridge(auto_fill=False)
        bridge.connect()
        bridge.seed_position("CFFEX.IF2612", "LONG", today_qty=1, yesterday_qty=0)
        order_res = bridge.submit_order(
            __import__("contracts").OrderIntent(
                contract="CFFEX.IF2612",
                side="BUY",
                offset="OPEN",
                quantity=1,
                price_type="LIMIT",
                price="4000",
                client_order_id="cid-sync",
            )
        )
        assert order_res.order_id is not None
        bridge.fill_order(order_res.order_id, fill_qty=1)

        with tempfile.TemporaryDirectory() as tmp:
            store = StateStore(Path(tmp) / "state.json")
            st = default_symbol_state()
            st["position"] = {"direction": "LONG", "owned": 3}
            st["pending_order"] = {
                "order_id": order_res.order_id,
                "client_order_id": "cid-sync",
                "submitted_at": time.time(),
            }
            store.save({"CFFEX.IF2612": st})
            loaded = store.load()

            acct = bridge.get_account()
            warnings = reconcile_symbol_state(loaded["CFFEX.IF2612"], "CFFEX.IF2612", acct)
            self.assertIn("QTY_SYNC:3->2", warnings)
            self.assertIsNone(loaded["CFFEX.IF2612"]["pending_order"])

    def test_runner_partial_protect_and_timeout_cancel_via_mock_bridge(self) -> None:
        bridge = MockBridge(auto_fill=False)
        bridge.connect()
        bridge.seed_position("CFFEX.IF2612", "LONG", today_qty=2)

        settings = {
            "protect_80_enabled": False,
            "protect_80_ratio": 0.8,
            "protect_keep_ratio": 0.5,
            "half_close_enabled": True,
            "half_stage2": False,
            "half_stage2_trigger_ratio": 0.8,
            "half_pullback_close": False,
            "trailing_activate_ratio": 0.0,
            "trailing_pullback_ratio": 0.5,
            "pending_cancel_seconds": 5.0,
        }
        spec = {"contract_id": "CFFEX.IF2612", "tick_size": "0.2", "half_close_ratio": "0.5"}
        st = default_symbol_state()
        st["position"] = {
            "direction": "LONG",
            "owned": 2,
            "theory": "3980.0",
            "stop": "10.0",
            "profit": "20.0",
            "peak": "0",
            "protected": False,
            "half_stage": 0,
            "exit_target": None,
        }
        acct = bridge.get_account()
        out, res = run_once(
            state=st,
            snapshot=_make_ctp_snap(3991.0, 3990.8, 3991.2),
            account=acct,
            frame={"wall_time": "2026-12-15T09:35:00+08:00"},
            spec=spec,
            settings=settings,
            session_open="2026-12-15T09:30:00+08:00",
            session_close="2026-12-15T15:00:00+08:00",
            multiplier="300",
            bridge=bridge,
        )
        self.assertEqual(out["decision"]["reason"], "PARTIAL_STAGE_1")
        self.assertEqual(bridge.submitted_intents[-1].side, "SELL")
        self.assertEqual(bridge.submitted_intents[-1].offset, "CLOSE")
        self.assertEqual(bridge.submitted_intents[-1].quantity, 1)
        self.assertIsNotNone(res)
        assert res is not None and res.order_id is not None

        # Simulate order resting past pending_cancel_seconds
        st["pending_order"]["submitted_at"] = time.time() - 30.0
        out_c, res_c = run_once(
            state=st,
            snapshot=_make_ctp_snap(3991.0, 3990.8, 3991.2),
            account=bridge.get_account(),
            frame={"wall_time": "2026-12-15T09:35:00+08:00"},
            spec=spec,
            settings=settings,
            session_open="2026-12-15T09:30:00+08:00",
            session_close="2026-12-15T15:00:00+08:00",
            multiplier="300",
            bridge=bridge,
        )
        self.assertEqual(out_c["decision"]["reason"], "PENDING_TIMEOUT_CANCEL")
        self.assertIsNotNone(res_c)
        assert res_c is not None
        self.assertEqual(res_c.status, OrderStatus.CANCELED)
        self.assertIsNone(st["pending_order"])

    def test_multi_symbol_runner_with_fake_feed_and_mock_bridge(self) -> None:
        import json

        cfg = json.loads(
            (Path(__file__).resolve().parents[2] / "config" / "symbols_sim.json").read_text(
                encoding="utf-8"
            )
        )
        bridge = MockBridge(auto_fill=True)
        feed = _FakeMarketFeed([[_make_ctp_snap(3980.0, 3979.8, 3980.2)]])
        with tempfile.TemporaryDirectory() as tmp:
            runner = MultiSymbolRunner(
                symbols=[
                    {
                        "name": "300股指",
                        "contract_id": "CFFEX.IF2612",
                        "tick_size": "0.2",
                        "multiplier": "300",
                        "open_offset": "20",
                        "stop_offset": "10",
                        "profit_offset": "30",
                        "half_close_ratio": "0.4",
                        "order_volume": 1,
                    }
                ],
                settings=cfg["trade"],
                bridge=bridge,
                market_feed=feed,
                state_path=str(Path(tmp) / "state.json"),
            )
            runner.start()
            events = runner.step(
                session_open="2026-12-15T09:00:00+08:00",
                session_close="2026-12-15T15:00:00+08:00",
            )
            runner.stop()
            self.assertEqual(len(events), 1)
            self.assertEqual(events[0]["contract_id"], "CFFEX.IF2612")
            self.assertTrue(feed.closed)

    def test_bar_aggregator(self) -> None:
        agg = BarAggregator()
        t1 = datetime(2026, 12, 15, 9, 30, 5, tzinfo=_BJ)
        t2 = datetime(2026, 12, 15, 9, 30, 45, tzinfo=_BJ)
        t3 = datetime(2026, 12, 15, 9, 31, 1, tzinfo=_BJ)
        self.assertIsNone(agg.update(100.0, t1))
        self.assertIsNone(agg.update(102.0, t2))
        closed = agg.update(101.0, t3)
        self.assertIsNotNone(closed)
        assert closed is not None
        self.assertEqual(closed.open, 100.0)
        self.assertEqual(closed.high, 102.0)


if __name__ == "__main__":
    unittest.main()
