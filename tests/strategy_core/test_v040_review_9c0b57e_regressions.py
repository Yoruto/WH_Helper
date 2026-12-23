"""Permanent regressions from WH_Helper v0.4.0 (9c0b57e) engineering review (portable, non-Win32)."""

from __future__ import annotations

from dataclasses import replace
from datetime import datetime, timedelta
from decimal import Decimal
import json
from pathlib import Path
import queue
from tempfile import TemporaryDirectory
import time
from types import SimpleNamespace
import unittest
from unittest.mock import MagicMock, patch

from bridges.mock import MockBridge
from contracts import AccountSnapshot, BridgeError, Order, OrderIntent, OrderStatus, Position
from strategy_core.market import ctp_worker
from strategy_core.market.ctp_market import SubprocessCtpMarketClient
from strategy_core.market.market_data import CtpFeedConfig, normalize_ctp_depth
from strategy_core.runtime import MultiSymbolRunner
from strategy_core.runtime.context_helpers import evaluate_quote_admissibility
from strategy_core.state import StateStore, StateStoreError, reconcile_symbol_state

DAY = "2026-12-23"
CID = "SHFE.ru2705"
_REPO_ROOT = Path(__file__).resolve().parents[2]
_CONFIG = json.loads((_REPO_ROOT / "config/trade.json").read_text(encoding="utf-8-sig"))
_SPECS = json.loads((_REPO_ROOT / "config/symbols.json").read_text(encoding="utf-8-sig"))["symbols"]
_SYMS = {s["contract_id"]: s for s in _SPECS}


def _clock(hms: str, day: str = DAY) -> datetime:
    return datetime.fromisoformat(f"{day}T{hms}+08:00")


T = _clock("09:51:10")


def _quote(dt: datetime, price: int = 20085, *, day: str | None = None):
    raw = {
        "InstrumentID": "ru2705",
        "ExchangeID": "SHFE",
        "ActionDay": dt.strftime("%Y%m%d"),
        "TradingDay": (day or dt.date().isoformat()).replace("-", ""),
        "UpdateTime": dt.strftime("%H:%M:%S"),
        "UpdateMillisec": 0,
        "LastPrice": price,
        "BidPrice1": price - 5,
        "AskPrice1": price,
        "OpenPrice": 20200,
        "HighestPrice": 20245,
        "LowestPrice": 20050,
        "LowerLimitPrice": 18000,
        "UpperLimitPrice": 22000,
    }
    return normalize_ctp_depth(
        raw,
        contract_id=CID,
        source_epoch=1,
        recv_seq=1,
        received_mono_ns=time.monotonic_ns(),
        tick_size="5",
    )


def _position(qty: int) -> dict:
    return {
        "direction": "LONG",
        "actual_qty": qty,
        "target_max_qty": qty,
        "theory": "20150",
        "stop": "40",
        "profit": "145",
        "peak": "0",
        "protected": False,
        "half_stage": 0,
        "exit_target": None,
    }


class _Feed:
    def __init__(self) -> None:
        self.batch: list = []

    def drain_snapshots(self) -> list:
        batch, self.batch = self.batch, []
        return batch

    def poll_supervision(self) -> None:
        pass

    def close(self) -> None:
        pass

    def status(self) -> dict:
        return {"state": "READY"}


class V040Review9c0b57eRegressionTests(unittest.TestCase):
    def setUp(self) -> None:
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.folder = Path(temp.name)

    def _start(self, qty: int = 1, *, other: tuple[str, ...] = (), settings: dict | None = None) -> None:
        self.b = MockBridge(auto_fill=False)
        self.b.connect()
        if qty:
            self.b.seed_position(CID, "LONG", today_qty=qty, avg_price="20150")
        self.feed = _Feed()
        self.r = MultiSymbolRunner(
            symbols=[dict(_SYMS[c]) for c in (CID, *other)],
            settings=_CONFIG | (settings or {}),
            bridge=self.b,
            market_feed=self.feed,
            state_path=self.folder / "state.json",
        )
        self.s = self.r.state_by_symbol[CID]
        self.s.update(trading_day=DAY, position=_position(qty) if qty else None)

    def _step(self, when: datetime, snap=None) -> list[str]:
        self.feed.batch = [] if snap is None else [snap]
        self.r._last_pending_reconcile_mono = -10.0
        with patch("time.time", return_value=when.timestamp()):
            events = self.r.step(now=when)
        return [e["outcome"]["decision"]["reason"] for e in events if e["contract_id"] == CID]

    def _orders(self) -> list[tuple[str, str, int]]:
        return [(i.side, i.offset, i.quantity) for i in self.b.submitted_intents]

    def _qty(self) -> int | None:
        return (self.s.get("position") or {}).get("actual_qty")

    def _close_in_parts(self, parts: list[int]) -> None:
        self._start(3, settings={"half_close_enabled": True})
        self._step(T, _quote(T, 20225))
        self.assertEqual(self.s["position"]["exit_target"], 1)
        self.assertEqual([i.quantity for i in self.b.submitted_intents], [2])
        oid = self.b.get_orders()[0].order_id
        for idx, fill_qty in enumerate(parts, 1):
            dt = T + timedelta(seconds=2 * idx)
            self.b.fill_order(oid, fill_qty=fill_qty, fill_price="20225")
            self._step(dt, _quote(dt, 20225))
        self.assertEqual(self.b.get_positions()[0].total_qty, 1)
        self.assertEqual((self._qty(), [i.quantity for i in self.b.submitted_intents]), (1, [2]))

    def test_01_single_fill_partial_close_keeps_remainder(self) -> None:
        self._close_in_parts([2])

    def test_02_split_fill_partial_close_keeps_remainder(self) -> None:
        self._close_in_parts([1, 1])

    def test_02b_legacy_pending_without_base_qty_resumes_split_fill_safely(self) -> None:
        st = {
            "trading_day": DAY,
            "position": {
                "direction": "LONG",
                "actual_qty": 2,
                "target_max_qty": 3,
                "exit_target": 1,
                "theory": "20150",
                "stop": "40",
                "profit": "145",
            },
            "position_cycle_id": "cyc-legacy",
            "fills": [],
            "pending_order": {
                "order_id": "ORD-LEGACY-1",
                "direction": "LONG",
                "effect": "REDUCE",
                "quantity": 2,
                "filled_qty": 1,
                "applied_fill_qty": 0,
                "status": "PARTIAL",
                "trading_day": DAY,
                "submitted_at": T.timestamp(),
            },
        }
        snap = AccountSnapshot(
            captured_at=T.isoformat(),
            positions=[
                Position(
                    contract=CID,
                    direction="LONG",
                    today_qty=1,
                    yesterday_qty=0,
                    total_qty=1,
                    available_qty=1,
                    today_available_qty=1,
                )
            ],
            orders=[
                Order(
                    order_id="ORD-LEGACY-1",
                    contract=CID,
                    side="SELL",
                    offset="CLOSE_TODAY",
                    quantity=2,
                    filled_quantity=2,
                    status=OrderStatus.FILLED,
                )
            ],
            extra={"positions_complete": True, "orders_complete": True, "captured_mono": 50.0},
        )
        reconcile_symbol_state(st, CID, snap, trading_day=DAY)
        self.assertIsNotNone(st["position"])
        self.assertEqual(st["position"]["actual_qty"], 1)
        self.assertIsNone(st["pending_order"])

    def test_03_stale_residual_after_full_close_defers_then_clears(self) -> None:
        self._start(14)
        self._step(T, _quote(T))
        self.assertEqual([i.quantity for i in self.b.submitted_intents], [14])
        old = self.b.get_positions()[0]
        self.b.fill_order(self.b.get_orders()[0].order_id, fill_price="20085")
        self.assertFalse(self.b.get_positions())
        residual = replace(old, total_qty=3, today_qty=3, available_qty=3, today_available_qty=3)
        bad = replace(self.b.get_account(), positions=[residual])
        with patch.object(self.b, "get_account", return_value=bad):
            reasons = self._step(T + timedelta(seconds=2), _quote(T + timedelta(seconds=2)))
        self.assertEqual(reasons, ["HOLD_CLOSE_RESIDUAL_CONFLICT"])
        self._step(T + timedelta(seconds=4))
        self.assertEqual([i.quantity for i in self.b.submitted_intents], [14])

    def test_03b_stale_residual_repeat_without_new_evidence_stays_held(self) -> None:
        self._start(14)
        self._step(T, _quote(T))
        old = self.b.get_positions()[0]
        self.b.fill_order(self.b.get_orders()[0].order_id, fill_price="20085")
        residual = replace(old, total_qty=3, today_qty=3, available_qty=3, today_available_qty=3)
        bad = replace(self.b.get_account(), positions=[residual])
        with patch.object(self.b, "get_account", return_value=bad):
            reasons1 = self._step(T + timedelta(seconds=2), _quote(T + timedelta(seconds=2)))
        self.assertEqual(reasons1, ["HOLD_CLOSE_RESIDUAL_CONFLICT"])
        self.assertEqual([i.quantity for i in self.b.submitted_intents], [14])
        # Repeated stale 2410 residual (never aligned to 0, no new open trade) must stay held, not over-close.
        repeated_stale = replace(self.b.get_account(), positions=[residual])
        with patch.object(self.b, "get_account", return_value=repeated_stale):
            reasons2 = self._step(T + timedelta(seconds=8))
        self.assertEqual(reasons2, ["HOLD_CLOSE_RESIDUAL_CONFLICT"])
        self.assertEqual([i.quantity for i in self.b.submitted_intents], [14])

    def test_03c_verified_new_position_after_alignment_converges_net_excess(self) -> None:
        self._start(14)
        self._step(T, _quote(T))
        old = self.b.get_positions()[0]
        self.b.fill_order(self.b.get_orders()[0].order_id, fill_price="20085")
        residual = replace(old, total_qty=3, today_qty=3, available_qty=3, today_available_qty=3)
        # First observe alignment to 0 (full close confirmed reflected on 2410), then a genuine new 3-lot position appears.
        aligned_empty = replace(self.b.get_account(), positions=[])
        with patch.object(self.b, "get_account", return_value=aligned_empty):
            self._step(T + timedelta(seconds=2))
        self.assertIsNone(self.s.get("close_plan"))
        genuine_new = replace(self.b.get_account(), positions=[residual])
        with patch.object(self.b, "get_account", return_value=genuine_new):
            reasons = self._step(T + timedelta(seconds=8))
        self.assertEqual(reasons, ["CONVERGE_EXCESS_POS"])
        self.assertEqual([i.quantity for i in self.b.submitted_intents], [14, 3])

    def _read_sequence(self, values: list[int]) -> None:
        self._start()
        real = self.b.get_positions()
        for idx, n in enumerate(values):
            current = replace(self.b.get_account(), positions=real if n else [])
            with patch.object(self.b, "get_account", return_value=current):
                self._step(T + timedelta(seconds=2 * idx))
        self.assertEqual((self._qty(), self._orders()), (1, []))

    def test_04_single_gap_without_tick_keeps_position(self) -> None:
        self._read_sequence([0, 1, 1])

    def test_05_nonconsecutive_gaps_reset_counter_without_tick(self) -> None:
        self._read_sequence([0, 1, 0, 1, 1])

    def _run_identity_conflict(self, filled: bool) -> None:
        self._start(0)
        yesterday = _clock("09:51:10", "2026-12-22")
        self.s["trading_day"] = "2026-12-22"
        self._step(yesterday, _quote(yesterday))
        old_oid = self.s["pending_order"]["order_id"]
        other = MockBridge(auto_fill=filled)
        other.connect()
        res = other.submit_order(
            OrderIntent(
                contract="DCE.y2705",
                side="BUY",
                offset="OPEN",
                quantity=2,
                price_type="OPPONENT",
                price=None,
                client_order_id="unrelated",
            )
        )
        self.assertEqual(old_oid, res.order_id)
        self.r.bridge = other
        with patch.object(other, "cancel_order", wraps=other.cancel_order) as cancel:
            self._step(T, _quote(T))
        self.assertEqual(cancel.call_count, 0)
        self.assertEqual((self.s.get("pending_order") or {}).get("order_id"), old_oid)
        self.assertTrue((self.s.get("pending_order") or {}).get("identity_conflict"))
        self.assertIsNone(self._qty())
        self.assertEqual(len(self.s["fills"]), 0)
        self.assertEqual(other.get_orders()[0].status, OrderStatus.FILLED if filled else OrderStatus.SUBMITTED)

    def test_07_identity_conflict_open_does_not_cancel(self) -> None:
        self._run_identity_conflict(False)

    def test_08_identity_conflict_filled_does_not_book_fill(self) -> None:
        self._run_identity_conflict(True)

    def test_09_fresh_stop_dispatches(self) -> None:
        self._start(settings={"max_quote_age_seconds": "3"})
        self.assertEqual(self._step(T, _quote(T)), ["STOP_LOSS"])
        self.assertEqual([i.quantity for i in self.b.submitted_intents], [1])

    def test_10_stale_quote_blocks_stop_when_age_limit_enabled(self) -> None:
        self._start(settings={"max_quote_age_seconds": "3"})
        self._step(T, _quote(T - timedelta(seconds=10)))
        self.assertNotIn(CID, self.r._last_snapshots)
        self.assertEqual(self._orders(), [])
        self.assertEqual(Decimal(self.s["net_loss"]), 0)

    def test_11_night_action_day_conflict_rejected(self) -> None:
        self._start()
        dt = _clock("21:05:00")
        self._step(dt, _quote(dt - timedelta(days=1), day="2026-12-24"))
        self.assertNotIn(CID, self.r._last_snapshots)
        self.assertEqual(self._orders(), [])

    def test_11b_friday_night_spanning_weekend_is_accepted(self) -> None:
        fri_night = _clock("21:05:00", "2026-12-25")
        snap = _quote(fri_night, 20150, day="2026-12-28")
        ok, reason = evaluate_quote_admissibility(
            snap,
            session_trading_day="2026-12-28",
            now_dt=fri_night,
            max_quote_age_seconds=5.0,
            contract_id=CID,
        )
        self.assertTrue(ok, reason)
        self.assertIsNone(reason)

    def test_12_scheduled_close_without_quote(self) -> None:
        self._start()
        self.assertEqual(self._step(_clock("14:59:10")), ["SCHEDULED_CLOSE"])
        self.assertEqual((len(self._orders()), Decimal(self.s["net_loss"])), (1, 0))

    def test_13_scheduled_close_invalid_quote_does_not_mutate_stats(self) -> None:
        self._start()
        dt = _clock("14:59:10")
        self._step(dt, _quote(dt - timedelta(days=1)))
        self.assertEqual((len(self._orders()), Decimal(self.s["net_loss"]), self.s["stop_streak"]), (1, 0, 0))

    def test_14_mass_drop_guard_retains_exit_target_and_exits_after_recovery(self) -> None:
        ids = ("DCE.p2705", "DCE.y2705")
        self._start(other=ids)
        for cid in ids:
            self.r.state_by_symbol[cid].update(trading_day=DAY, position=_position(1))
        reasons_t0 = self._step(T, _quote(T))
        self.assertEqual(reasons_t0, ["HOLD_POSITIONS_SUSPECT"])
        self.assertEqual(self._orders(), [])
        self.assertEqual((self.s.get("position") or {}).get("exit_target"), 0)
        dt = T + timedelta(seconds=2)
        self._step(dt, _quote(dt, 20150))
        self.assertEqual(len(self._orders()), 1)

    def test_15_account_read_error_defers_close_and_dispatches_on_recovery(self) -> None:
        self._start()
        self._step(T, _quote(T, 20150))
        dt = T + timedelta(seconds=2)
        with patch.object(self.b, "get_account", side_effect=BridgeError("offline read error")):
            reasons = self._step(dt, _quote(dt))
        self.assertEqual(reasons, ["HOLD_ACCOUNT_STALE"])
        self.assertEqual(len(self._orders()), 0)
        self.assertEqual((self.s.get("position") or {}).get("exit_target"), 0)
        self.r._account_sync_next_retry_mono = 0
        self._step(dt + timedelta(seconds=3))
        self.assertEqual(len(self._orders()), 1)

    def test_16_bad_versioned_state_shapes_rejected_without_overwrite(self) -> None:
        cases = [
            json.dumps({"schema_version": 1, "symbols": []}),
            json.dumps({"schema_version": 1, "symbols": {CID: None}}),
            json.dumps({"schema_version": True, "symbols": {}}),
        ]
        for idx, content in enumerate(cases):
            path = self.folder / f"broken_{idx}.json"
            path.write_text(content, encoding="utf-8")
            with self.assertRaises(StateStoreError):
                StateStore(path).load()
            self.assertEqual(path.read_text(encoding="utf-8"), content)

    def test_17_worker_partial_sub_failure_retries_only_failed_instrument(self) -> None:
        messages: list[dict] = []
        api = MagicMock()
        api.SubscribeMarketData.return_value = 0
        md = SimpleNamespace(CThostFtdcMdSpi=object)
        flow = self.folder / "offline_flow"
        with patch.object(ctp_worker, "_create_ascii_flow_dir", return_value=(flow, str(flow))):
            driver = ctp_worker.OpenCtpMdDriver(
                mdapi_module=md,
                boot_id="offline",
                worker_epoch=1,
                front_url="offline",
                emit_fn=messages.append,
            )
        self.addCleanup(driver.close)
        driver._api = api
        driver.update_subscriptions(["SHFE.ru2705", "DCE.y2705"])
        driver._on_rsp_user_login(None, None)
        self.assertEqual(api.SubscribeMarketData.call_count, 1)
        driver._build_spi().OnRspSubMarketData(
            SimpleNamespace(InstrumentID="y2705"),
            SimpleNamespace(ErrorID=9999, ErrorMsg="synthetic transient error"),
            1,
            True,
        )
        driver.update_subscriptions(["SHFE.ru2705", "DCE.y2705"])
        self.assertEqual(api.SubscribeMarketData.call_count, 2)
        retry_encoded = api.SubscribeMarketData.call_args_list[1].args[0]
        self.assertEqual(retry_encoded, [b"y2705"])
        self.assertTrue(any("y2705" in str(m.get("reason") or "") for m in messages if m.get("state") == "DEGRADED"))

    def test_17b_parent_feed_retries_recoverable_sub_failure_and_stops_on_invalid_contract(self) -> None:
        now_ns = [1_000_000_000]
        cfg = CtpFeedConfig(enabled=True, front_url="tcp://127.0.0.1:0", reconnect_backoff_seconds=(2.0, 5.0))
        feed = SubprocessCtpMarketClient(cfg, boot_id="boot-1", clock_mono_ns=lambda: now_ns[0])
        proc = MagicMock()
        proc.poll.return_value = None
        feed._proc = proc
        feed._ctrl_queue = queue.Queue(maxsize=8)
        feed._worker_epoch = 1
        feed._contracts = {"SHFE.ru2705", "DCE.y2705"}
        feed._state = "WAITING_FIRST_QUOTE"

        # 1) Recoverable failure schedules backed-off SUBSCRIBE and recovers to READY on valid quote.
        feed._handle_worker_line(
            json.dumps(
                {
                    "protocol": "CTP_MD_WORKER/1",
                    "kind": "STATE",
                    "boot_id": "boot-1",
                    "worker_epoch": 1,
                    "state": "DEGRADED",
                    "reason": "CTP_MD_SUB_FAILED:9999:y2705:temporary busy",
                }
            ),
            1,
        )
        self.assertEqual(feed.status()["state"], "DEGRADED")
        feed.poll_supervision(now_ns[0] + 1_000_000_000)
        self.assertTrue(feed._ctrl_queue.empty())
        feed.poll_supervision(now_ns[0] + 2_000_000_000)
        cmd = feed._ctrl_queue.get_nowait()
        self.assertEqual(cmd["kind"], "SUBSCRIBE")
        self.assertEqual(cmd["contracts"], ["DCE.y2705", "SHFE.ru2705"])
        feed._handle_worker_line(
            json.dumps(
                {
                    "protocol": "CTP_MD_WORKER/1",
                    "kind": "QUOTE",
                    "boot_id": "boot-1",
                    "worker_epoch": 1,
                    "contract_id": "DCE.y2705",
                    "source_time_utc": "2026-12-23T01:51:10Z",
                    "raw": {
                        "InstrumentID": "y2705",
                        "ExchangeID": "DCE",
                        "ActionDay": "20261223",
                        "TradingDay": "20261223",
                        "UpdateTime": "09:51:10",
                        "UpdateMillisec": 0,
                        "LastPrice": 8000,
                        "BidPrice1": 7998,
                        "AskPrice1": 8000,
                        "OpenPrice": 8000,
                        "HighestPrice": 8050,
                        "LowestPrice": 7950,
                        "LowerLimitPrice": 7000,
                        "UpperLimitPrice": 9000,
                    },
                }
            ),
            1,
        )
        self.assertEqual(feed.status()["state"], "READY")

        # 2) Non-retryable invalid instrument error MUST NOT enqueue endless retries.
        feed._handle_worker_line(
            json.dumps(
                {
                    "protocol": "CTP_MD_WORKER/1",
                    "kind": "STATE",
                    "boot_id": "boot-1",
                    "worker_epoch": 1,
                    "state": "DEGRADED",
                    "reason": "CTP_MD_SUB_FAILED:15:bad9999:合约不存在",
                }
            ),
            1,
        )
        self.assertTrue(str(feed.status()["reason"]).startswith("CTP_MD_SUB_INVALID_CONTRACT:"))
        feed.poll_supervision(now_ns[0] + 60_000_000_000)
        self.assertTrue(feed._ctrl_queue.empty())

    def test_18_stopped_strategy_never_submits_order(self) -> None:
        self._start()
        self.r.check_execution_allowed = lambda: (False, "STRATEGY_STOPPED")
        self._step(T, _quote(T))
        self.assertEqual(self._orders(), [])


if __name__ == "__main__":
    unittest.main()
