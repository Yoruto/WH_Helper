"""Regression tests for v0.3.1 M1 P0 fixes (R04, R08, R10, R13, R14, R15, R16, R17)."""

from __future__ import annotations

from dataclasses import replace
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path
import sys
import tempfile
import time
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "src"))

from bridges.mock import MockBridge
from contracts import AccountSnapshot, Order, OrderIntent, OrderStatus, Position, Trade
from strategy_core.market.market_data import normalize_ctp_depth
from strategy_core.runtime import MultiSymbolRunner, default_trade_settings, run_once
from strategy_core.runtime.context_helpers import _roll_day_if_needed
from strategy_core.runtime.order_dispatch import _dispatch_close, _plan_close_offsets
from strategy_core.state import (
    StateStore,
    apply_startup_trade_inference,
    default_symbol_state,
    summarize_today_trades,
)

_BJ = timezone(timedelta(hours=8))

_RU_SPEC = {
    "name": "橡胶(上期所)",
    "contract_id": "SHFE.ru2705",
    "wh6_code": "ru2705",
    "tick_size": "5",
    "multiplier": "10",
    "open_offset": "160",
    "stop_offset": "40",
    "profit_offset": "145",
    "half_close_ratio": "0.4",
    "order_volume": 1,
}


def _ru_quote(
    *,
    last: float = 20020.0,
    bid1: float = 20015.0,
    ask1: float = 20020.0,
    day_high: float = 20070.0,
    day_low: float = 19860.0,
    upper: float = 21510.0,
    lower: float = 18695.0,
    update_time: str = "10:00:01",
    trading_day: str = "20261222",
) -> object:
    return normalize_ctp_depth(
        {
            "InstrumentID": "ru2705",
            "ExchangeID": "SHFE",
            "ActionDay": trading_day,
            "TradingDay": trading_day,
            "UpdateTime": update_time,
            "UpdateMillisec": 0,
            "LastPrice": last,
            "BidPrice1": bid1,
            "AskPrice1": ask1,
            "HighestPrice": day_high,
            "LowestPrice": day_low,
            "UpperLimitPrice": upper,
            "LowerLimitPrice": lower,
        },
        contract_id="SHFE.ru2705",
        source_epoch=1,
        recv_seq=1,
        received_mono_ns=time.monotonic_ns(),
        tick_size="5",
    )


def _two_loss_trades() -> list[Trade]:
    return [
        Trade("t1", "o1", "SHFE.ru2705", "BUY", "OPEN", 1, Decimal("20020"), "09:10:00"),
        Trade("t2", "o2", "SHFE.ru2705", "SELL", "CLOSE_TODAY", 1, Decimal("19980"), "09:11:00"),
        Trade("t3", "o3", "SHFE.ru2705", "BUY", "OPEN", 1, Decimal("20020"), "09:12:00"),
        Trade("t4", "o4", "SHFE.ru2705", "SELL", "CLOSE_TODAY", 1, Decimal("19980"), "09:13:00"),
    ]


def _make_account(
    *,
    trades: list[Trade] | None = None,
    trades_complete: bool = True,
    orders: list[Order] | None = None,
    orders_complete: bool = True,
    positions: list[Position] | None = None,
    positions_complete: bool = True,
    extra: dict | None = None,
) -> AccountSnapshot:
    ex: dict = {
        "positions_complete": positions_complete,
        "orders_complete": orders_complete,
        "trades_complete": trades_complete,
    }
    if extra:
        ex.update(extra)
    return AccountSnapshot(
        captured_at="2026-12-22T10:00:01+08:00",
        equity=Decimal("900000"),
        available=Decimal("850000"),
        risk_ratio=Decimal("0.05"),
        margin=Decimal("50000"),
        frozen_margin=Decimal("0"),
        positions=positions if positions is not None else [],
        orders=orders if orders is not None else [],
        trades=trades,
        extra=ex,
    )


class _RecordingBridge(MockBridge):
    def __init__(self, *, auto_fill: bool = False) -> None:
        super().__init__(auto_fill=auto_fill)
        self.sent_intents: list[OrderIntent] = []

    def submit_order(self, intent: OrderIntent, *, before_send_boundary=None, check_execution_allowed=None):
        self.sent_intents.append(intent)
        return super().submit_order(
            intent,
            before_send_boundary=before_send_boundary,
            check_execution_allowed=check_execution_allowed,
        )


class _NoopFeed:
    def start(self, contracts) -> None:
        return None

    def poll_supervision(self) -> None:
        return None

    def drain_snapshots(self) -> list:
        return []

    def status(self) -> dict:
        return {"state": "CONNECTED"}

    def close(self) -> None:
        return None


class V031M1P0StartupInferenceTests(unittest.TestCase):
    """R08, R13, R14: cold start roll, split-fill close equivalence, fallback replacement."""

    def test_r08_cold_start_with_yesterday_empty_state_infers_day_stop(self) -> None:
        trades = _two_loss_trades()
        acct = _make_account(trades=trades, trades_complete=True)
        quote = _ru_quote()
        frame = {"wall_time": "2026-12-22T10:00:01+08:00"}

        # Case 1: brand-new empty state
        st_empty = default_symbol_state()
        b1 = _RecordingBridge(auto_fill=False)
        b1.connect()
        out1, res1 = run_once(
            state=st_empty,
            snapshot=quote,
            account=acct,
            frame=frame,
            spec=_RU_SPEC,
            settings=default_trade_settings(),
            bridge=b1,
            contract_id="SHFE.ru2705",
        )

        # Case 2: cold start loading yesterday's empty state
        st_yday = default_symbol_state()
        st_yday["trading_day"] = "2026-12-21"
        b2 = _RecordingBridge(auto_fill=False)
        b2.connect()
        out2, res2 = run_once(
            state=st_yday,
            snapshot=quote,
            account=acct,
            frame=frame,
            spec=_RU_SPEC,
            settings=default_trade_settings(),
            bridge=b2,
            contract_id="SHFE.ru2705",
        )

        self.assertIsNone(res1)
        self.assertEqual(out1["decision"]["reason"], "DAY_STOP")
        self.assertIsNone(res2)
        self.assertEqual(out2["decision"]["reason"], "DAY_STOP")
        self.assertEqual(st_yday["net_loss"], "80")
        self.assertEqual(st_yday["stop_streak"], 2)
        self.assertTrue(st_yday["day_stop"])
        self.assertEqual(len(b2.sent_intents), 0)

    def test_r08_live_roll_still_prevents_stale_trade_backfill(self) -> None:
        st = default_symbol_state()
        st["trading_day"] = "2026-12-21"
        _roll_day_if_needed(st, "2026-12-22", allow_reset=True, is_live_roll=True)
        self.assertEqual(st["startup_inferred_day"], "2026-12-22")

    def test_r13_split_close_fills_same_order_are_equivalent_to_single_row(self) -> None:
        settings = default_trade_settings()
        single_row = [
            Trade("t1", "o1", "SHFE.ru2705", "BUY", "OPEN", 2, Decimal("20020"), "09:10:00"),
            Trade("t2", "o2", "SHFE.ru2705", "SELL", "CLOSE_TODAY", 2, Decimal("19980"), "09:11:00"),
        ]
        split_rows = [
            Trade("t1", "o1", "SHFE.ru2705", "BUY", "OPEN", 2, Decimal("20020"), "09:10:00"),
            Trade("t2a", "o2", "SHFE.ru2705", "SELL", "CLOSE_TODAY", 1, Decimal("19980"), "09:11:00"),
            Trade("t2b", "o2", "SHFE.ru2705", "SELL", "CLOSE_TODAY", 1, Decimal("19980"), "09:11:00"),
        ]
        dup_unordered = [
            Trade("t2b", "o2", "SHFE.ru2705", "SELL", "CLOSE_TODAY", 1, Decimal("19980"), "09:11:00"),
            Trade("t2a", "o2", "SHFE.ru2705", "SELL", "CLOSE_TODAY", 1, Decimal("19980"), "09:11:00"),
            Trade("t2a", "o2", "SHFE.ru2705", "SELL", "CLOSE_TODAY", 1, Decimal("19980"), "09:11:00"),
            Trade("t1", "o1", "SHFE.ru2705", "BUY", "OPEN", 2, Decimal("20020"), "09:10:00"),
        ]
        weighted_split = [
            Trade("t1", "o1", "SHFE.ru2705", "BUY", "OPEN", 2, Decimal("20020"), "09:10:00"),
            Trade("t2a", "o2", "SHFE.ru2705", "SELL", "CLOSE_TODAY", 1, Decimal("19990"), "09:11:00"),
            Trade("t2b", "o2", "SHFE.ru2705", "SELL", "CLOSE_TODAY", 1, Decimal("19970"), "09:11:00"),
        ]
        for label, trades in (
            ("single", single_row),
            ("split", split_rows),
            ("dup_unordered", dup_unordered),
            ("weighted", weighted_split),
        ):
            with self.subTest(label=label):
                summary = summarize_today_trades(
                    contract_id="SHFE.ru2705",
                    spec=_RU_SPEC,
                    trade_settings=settings,
                    trading_day="2026-12-22",
                    today_trades=trades,
                )
                self.assertEqual(summary["target_count"], 1)
                self.assertEqual(summary["net_loss"], "40")
                self.assertEqual(summary["stop_streak"], 1)
                self.assertFalse(summary["day_stop"])

        # Two distinct close orders must still count as 2 exits and trigger day stop.
        two_exits = [
            Trade("t1", "o1", "SHFE.ru2705", "BUY", "OPEN", 2, Decimal("20020"), "09:10:00"),
            Trade("t2", "o2", "SHFE.ru2705", "SELL", "CLOSE_TODAY", 1, Decimal("19980"), "09:11:00"),
            Trade("t3", "o3", "SHFE.ru2705", "SELL", "CLOSE_TODAY", 1, Decimal("19980"), "09:12:00"),
        ]
        s_two = summarize_today_trades(
            contract_id="SHFE.ru2705",
            spec=_RU_SPEC,
            trade_settings=settings,
            trading_day="2026-12-22",
            today_trades=two_exits,
        )
        self.assertEqual(s_two["net_loss"], "80")
        self.assertEqual(s_two["stop_streak"], 2)
        self.assertTrue(s_two["day_stop"])

    def test_r14_empty_fallback_does_not_lock_day_and_complete_2412_replaces_partial_fallback(self) -> None:
        settings = default_trade_settings()
        st = default_symbol_state()

        # Empty 2411 fallback when 2412 is unavailable must NOT write final startup_inferred_day.
        acct_empty_fb = _make_account(
            trades=None,
            trades_complete=False,
            extra={"order_fill_trades": []},
        )
        w1 = apply_startup_trade_inference(
            st,
            contract_id="SHFE.ru2705",
            account=acct_empty_fb,
            spec=_RU_SPEC,
            trade_settings=settings,
            trading_day="2026-12-22",
        )
        self.assertIsNone(w1)
        self.assertIsNone(st.get("startup_inferred_day"))

        # Non-empty partial 2411 fallback hydrates 1 loss temporarily.
        partial_fb = _two_loss_trades()[:2]
        acct_partial_fb = _make_account(
            trades=None,
            trades_complete=False,
            extra={"order_fill_trades": partial_fb},
        )
        w2 = apply_startup_trade_inference(
            st,
            contract_id="SHFE.ru2705",
            account=acct_partial_fb,
            spec=_RU_SPEC,
            trade_settings=settings,
            trading_day="2026-12-22",
        )
        self.assertIsNotNone(w2)
        self.assertEqual(st["net_loss"], "40")
        self.assertFalse(st["day_stop"])

        # Complete 2412 arrives later with both losses -> replaces temporary fallback cleanly (no double-add).
        acct_full = _make_account(trades=_two_loss_trades(), trades_complete=True)
        w3 = apply_startup_trade_inference(
            st,
            contract_id="SHFE.ru2705",
            account=acct_full,
            spec=_RU_SPEC,
            trade_settings=settings,
            trading_day="2026-12-22",
        )
        self.assertIsNotNone(w3)
        self.assertEqual(st["net_loss"], "80")
        self.assertEqual(st["stop_streak"], 2)
        self.assertTrue(st["day_stop"])

    def test_r08_reconcile_now_after_cold_start_yesterday_state(self) -> None:
        class _FixedBridge(MockBridge):
            def __init__(self, snap: AccountSnapshot) -> None:
                super().__init__(auto_fill=False)
                self._snap = snap

            def get_account(self) -> AccountSnapshot:
                return self._snap

        with tempfile.TemporaryDirectory() as tmp:
            state_path = Path(tmp) / "state.json"
            old_st = default_symbol_state()
            old_st["trading_day"] = "2026-12-21"
            StateStore(state_path).save({"SHFE.ru2705": old_st})

            bridge = _FixedBridge(_make_account(trades=_two_loss_trades(), trades_complete=True))
            bridge.connect()
            runner = MultiSymbolRunner(
                symbols=[_RU_SPEC],
                state_path=state_path,
                ctp_front="",
                broker_id="9999",
                settings=default_trade_settings(),
                bridge=bridge,
                market_feed=_NoopFeed(),
            )
            runner.reconcile_now(now=datetime(2026, 12, 22, 10, 0, 1, tzinfo=_BJ))
            st = runner.state_by_symbol["SHFE.ru2705"]
            self.assertEqual(st["trading_day"], "2026-12-22")
            self.assertEqual(st["net_loss"], "80")
            self.assertEqual(st["stop_streak"], 2)
            self.assertTrue(st["day_stop"])


class V031M1P0EntryPricingTests(unittest.TestCase):
    """R10, R15: entry price context passing (CAP/PASSIVE/ACTIVE) and no silent fallback."""

    def test_r10_cap_buy_entry_clamps_to_aligned_cap(self) -> None:
        settings = default_trade_settings()
        settings["entry_slip_ratio"] = "0.03"
        # Benchmark R10: day_low=19860 + open_offset=160 => theory=20020
        # cap_distance = round(160 * 0.03) = 5 => band = 20025; ask1=20040 > band, last=20020 <= theory
        quote = _ru_quote(last=20020.0, bid1=20015.0, ask1=20040.0, day_high=20070.0, day_low=19860.0)
        st = default_symbol_state()
        bridge = _RecordingBridge(auto_fill=False)
        bridge.connect()
        out, res = run_once(
            state=st,
            snapshot=quote,
            account=_make_account(trades=[]),
            frame={"wall_time": "2026-12-22T10:00:01+08:00"},
            spec=_RU_SPEC,
            settings=settings,
            bridge=bridge,
            contract_id="SHFE.ru2705",
        )
        self.assertIsNotNone(res)
        self.assertEqual(len(bridge.sent_intents), 1)
        intent = bridge.sent_intents[0]
        self.assertEqual(intent.side, "BUY")
        self.assertEqual(intent.offset, "OPEN")
        self.assertEqual(intent.price_type, "LIMIT")
        self.assertEqual(Decimal(str(intent.price)), Decimal("20025"))
        self.assertEqual(out["price_proposal"]["mode"], "CAP")

    def test_r10_cap_sell_entry_clamps_to_aligned_cap(self) -> None:
        settings = default_trade_settings()
        settings["entry_slip_ratio"] = "0.03"
        # Mirror R10: day_high=20180 - open_offset=160 => theory=20020; band = 20015; bid1=20000 < band
        quote = _ru_quote(last=20020.0, bid1=20000.0, ask1=20025.0, day_high=20180.0, day_low=19970.0)
        st = default_symbol_state()
        bridge = _RecordingBridge(auto_fill=False)
        bridge.connect()
        out, res = run_once(
            state=st,
            snapshot=quote,
            account=_make_account(trades=[]),
            frame={"wall_time": "2026-12-22T10:00:01+08:00"},
            spec=_RU_SPEC,
            settings=settings,
            bridge=bridge,
            contract_id="SHFE.ru2705",
        )
        self.assertIsNotNone(res)
        self.assertEqual(len(bridge.sent_intents), 1)
        intent = bridge.sent_intents[0]
        self.assertEqual(intent.side, "SELL")
        self.assertEqual(intent.price_type, "LIMIT")
        self.assertEqual(Decimal(str(intent.price)), Decimal("20015"))
        self.assertEqual(out["price_proposal"]["mode"], "CAP")

    def test_r15_passive_entry_uses_aligned_theory_price(self) -> None:
        settings = default_trade_settings()
        settings["passive_entry_first"] = True
        # theory = 19860 + 160 = 20020; ask1 = 20040; PASSIVE BUY must use theory=20020, NOT ask1=20040
        quote = _ru_quote(last=20020.0, bid1=20015.0, ask1=20040.0, day_high=20070.0, day_low=19860.0)
        st = default_symbol_state()
        bridge = _RecordingBridge(auto_fill=False)
        bridge.connect()
        out, res = run_once(
            state=st,
            snapshot=quote,
            account=_make_account(trades=[]),
            frame={"wall_time": "2026-12-22T10:00:01+08:00"},
            spec=_RU_SPEC,
            settings=settings,
            bridge=bridge,
            contract_id="SHFE.ru2705",
        )
        self.assertIsNotNone(res)
        self.assertEqual(len(bridge.sent_intents), 1)
        intent = bridge.sent_intents[0]
        self.assertEqual(intent.price_type, "LIMIT")
        self.assertEqual(Decimal(str(intent.price)), Decimal("20020"))
        self.assertEqual(out["price_proposal"]["mode"], "PASSIVE")

    def test_r15_invalid_limits_block_entry_without_fallback_or_quota_mutation(self) -> None:
        settings = default_trade_settings()
        # Missing exchange limits -> must NOT fallback to OPPONENT and must NOT increment target_count
        quote = _ru_quote(
            last=20020.0,
            bid1=20015.0,
            ask1=20040.0,
            day_high=20070.0,
            day_low=19860.0,
            upper=0.0,
            lower=0.0,
        )
        st = default_symbol_state()
        bridge = _RecordingBridge(auto_fill=False)
        bridge.connect()
        out, res = run_once(
            state=st,
            snapshot=quote,
            account=_make_account(trades=[]),
            frame={"wall_time": "2026-12-22T10:00:01+08:00"},
            spec=_RU_SPEC,
            settings=settings,
            bridge=bridge,
            contract_id="SHFE.ru2705",
        )
        self.assertIsNone(res)
        self.assertEqual(len(bridge.sent_intents), 0)
        self.assertEqual(st.get("target_count", 0), 0)
        self.assertIsNone(st.get("last_order_ms"))
        self.assertIn("BLOCKED", out["decision"]["reason"])


class V031M1P0CloseSafetyTests(unittest.TestCase):
    """R04, R16, R17: reservation double-deduction, cooldown gate, consistent timebase."""

    def test_r16_plan_close_offsets_without_fills_respects_uncovered_quantity(self) -> None:
        cid = "SHFE.ru2705"
        bridge = MockBridge(auto_fill=False)
        bridge.connect()
        bridge.seed_position(cid, "LONG", today_qty=3)
        planned = []
        for reserved in (0, 1, 2):
            orders = (
                [Order("test-1", cid, "SELL", "CLOSE_TODAY", reserved, 0, OrderStatus.SUBMITTED)] if reserved else []
            )
            routes = _plan_close_offsets(
                state=default_symbol_state(),
                contract_id=cid,
                direction="LONG",
                trading_day="2026-12-22",
                account=replace(bridge.get_account(), orders=orders),
                close_lots=2,
            )
            planned.append(sum(qty for _, qty in routes))
        bridge.disconnect()
        self.assertEqual(planned, [2, 1, 0])

    def test_r16_missing_position_returns_empty_routes(self) -> None:
        routes = _plan_close_offsets(
            state=default_symbol_state(),
            contract_id="SHFE.ru2705",
            direction="LONG",
            trading_day="2026-12-22",
            account=_make_account(positions=[], orders=[]),
            close_lots=2,
        )
        self.assertEqual(routes, [])

    def test_r16_converge_excess_pos_does_not_double_deduct_reservation(self) -> None:
        # Local target_max_qty=1, account LONG=3 (excess=2), active CLOSE_TODAY reserved=1.
        # Only 1 extra lot should be sent (gross=2 - reserved=1 = 1), NOT 0!
        cid = "SHFE.ru2705"
        st = default_symbol_state()
        st["trading_day"] = "2026-12-22"
        st["startup_inferred_day"] = "2026-12-22"
        st["startup_inferred_source"] = "trades"
        st["same_dir_excess_confirm_count"] = 2
        st["position"] = {
            "direction": "LONG",
            "actual_qty": 3,
            "target_max_qty": 1,
            "owned": 3,
            "exit_target": None,
            "theory": "20020",
            "stop": "40",
            "profit": "145",
            "peak": "0",
            "protected": False,
            "half_stage": 0,
        }
        acct = _make_account(
            positions=[Position(contract=cid, direction="LONG", today_qty=3, yesterday_qty=0, total_qty=3)],
            orders=[Order("c1", cid, "SELL", "CLOSE_TODAY", 1, 0, OrderStatus.SUBMITTED)],
            trades=[],
        )
        bridge = _RecordingBridge(auto_fill=False)
        bridge.connect()
        out, _res = run_once(
            state=st,
            snapshot=_ru_quote(),
            account=acct,
            frame={"wall_time": "2026-12-22T10:00:01+08:00"},
            spec=_RU_SPEC,
            settings=default_trade_settings(),
            bridge=bridge,
            contract_id=cid,
            allow_convergence=True,
        )
        self.assertEqual(out["decision"]["reason"], "CONVERGE_EXCESS_POS")
        self.assertEqual(len(bridge.sent_intents), 1)
        self.assertEqual(bridge.sent_intents[0].quantity, 1)

    def test_r04_r17_scheduled_close_respects_ttl_reduce_cooldown(self) -> None:
        cid = "SHFE.ru2705"
        cooldown_until = datetime(2026, 12, 22, 14, 59, 10, tzinfo=_BJ).timestamp()
        st = default_symbol_state()
        st["trading_day"] = "2026-12-22"
        st["startup_inferred_day"] = "2026-12-22"
        st["startup_inferred_source"] = "trades"
        st["ttl_reduce_cooldown_until"] = cooldown_until
        st["position"] = {
            "direction": "LONG",
            "actual_qty": 1,
            "target_max_qty": 1,
            "owned": 1,
            "exit_target": 0,
            "theory": "20020",
            "stop": "40",
            "profit": "145",
        }
        acct = _make_account(
            positions=[Position(contract=cid, direction="LONG", today_qty=1, yesterday_qty=0, total_qty=1)],
            trades=[],
        )
        bridge = _RecordingBridge(auto_fill=False)
        bridge.connect()
        # At 14:59:02 (inside 8s cooldown until 14:59:10): zero close orders, no close_started/loss mutation
        out1, res1 = run_once(
            state=st,
            snapshot=_ru_quote(update_time="14:59:02"),
            account=acct,
            frame={"wall_time": "2026-12-22T14:59:02+08:00"},
            spec=_RU_SPEC,
            settings=default_trade_settings(),
            bridge=bridge,
            contract_id=cid,
        )
        self.assertIsNone(res1)
        self.assertEqual(len(bridge.sent_intents), 0)
        self.assertNotIn("close_started", st["position"])
        self.assertEqual(st["net_loss"], "0")
        self.assertIn("COOLDOWN", out1["decision"]["reason"])

        # At 14:59:10 (cooldown elapsed): allowed once
        _out2, res2 = run_once(
            state=st,
            snapshot=_ru_quote(update_time="14:59:10"),
            account=acct,
            frame={"wall_time": "2026-12-22T14:59:10+08:00"},
            spec=_RU_SPEC,
            settings=default_trade_settings(),
            bridge=bridge,
            contract_id=cid,
        )
        self.assertIsNotNone(res2)
        self.assertEqual(len(bridge.sent_intents), 1)

    def test_r17_dispatch_close_blocks_during_ttl_reduce_cooldown(self) -> None:
        cid = "SHFE.ru2705"
        st = default_symbol_state()
        st["ttl_reduce_cooldown_until"] = 1000.0
        acct = _make_account(
            positions=[Position(contract=cid, direction="LONG", today_qty=1, yesterday_qty=0, total_qty=1)],
            trades=[],
        )
        bridge = _RecordingBridge(auto_fill=False)
        bridge.connect()
        intents, res = _dispatch_close(
            state=st,
            contract_id=cid,
            direction="LONG",
            close_lots=1,
            trading_day="2026-12-22",
            account=acct,
            tick={"last": "20020", "bid1": "20015", "ask1": "20020", "tick_size": "5"},
            bridge=bridge,
            urgent=True,
            now_ts=999.9,
        )
        self.assertEqual(intents, [])
        self.assertIsNone(res)
        self.assertEqual(len(bridge.sent_intents), 0)

    def test_r17_exit_retry_respects_ttl_reduce_cooldown_on_wall_timebase(self) -> None:
        cid = "SHFE.ru2705"
        cooldown_until = datetime(2026, 12, 22, 10, 0, 10, tzinfo=_BJ).timestamp()
        st = default_symbol_state()
        st["trading_day"] = "2026-12-22"
        st["startup_inferred_day"] = "2026-12-22"
        st["startup_inferred_source"] = "trades"
        st["ttl_reduce_cooldown_until"] = cooldown_until
        st["position"] = {
            "direction": "LONG",
            "actual_qty": 1,
            "target_max_qty": 1,
            "owned": 1,
            "exit_target": 0,
            "theory": "20020",
            "stop": "40",
            "profit": "145",
        }
        acct = _make_account(
            positions=[Position(contract=cid, direction="LONG", today_qty=1, yesterday_qty=0, total_qty=1)],
            trades=[],
        )
        bridge = _RecordingBridge(auto_fill=False)
        bridge.connect()
        out, res = run_once(
            state=st,
            snapshot=_ru_quote(update_time="10:00:05"),
            account=acct,
            frame={"wall_time": "2026-12-22T10:00:05+08:00"},
            spec=_RU_SPEC,
            settings=default_trade_settings(),
            bridge=bridge,
            contract_id=cid,
        )
        self.assertIsNone(res)
        self.assertEqual(len(bridge.sent_intents), 0)
        self.assertIsNone(st.get("last_exit_retry_at"))
        self.assertIn("COOLDOWN", out["decision"]["reason"])


if __name__ == "__main__":
    unittest.main()
