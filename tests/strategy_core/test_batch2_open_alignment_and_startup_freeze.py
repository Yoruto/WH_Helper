"""Regression tests for Batch 2: OPEN 2410 alignment guard & STARTUP_INFERRED live-ledger freeze."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path
import sys
import tempfile
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "src"))

from bridges.mock import MockBridge
from contracts import AccountSnapshot, Order, OrderStatus, Position, Trade
from strategy_core.execution.types import SendState
from strategy_core.runtime import MultiSymbolRunner, default_trade_settings, run_once
from strategy_core.state import (
    OPEN_2410_ALIGNMENT_GRACE_SECONDS,
    apply_order_fill_to_state,
    apply_startup_trade_inference,
    default_symbol_state,
    reconcile_symbol_state,
)
from workbench.reasons import format_warning_text

_BJ = timezone(timedelta(hours=8))

_AO_SPEC = {
    "contract_id": "SHFE.ao2702",
    "tick_size": "1",
    "multiplier": "20",
    "open_offset": "20",
    "stop_offset": "6",
    "profit_offset": "18",
    "half_close_ratio": "0.5",
    "order_volume": 0,
}

_AG_SPEC = {
    "contract_id": "SHFE.ag2702",
    "tick_size": "1",
    "multiplier": "15",
    "open_offset": "164",
    "stop_offset": "40",
    "profit_offset": "144",
    "half_close_ratio": "0.5",
    "order_volume": 0,
}


def _acct(
    *,
    positions: list[Position] | None = None,
    orders: list[Order] | None = None,
    trades: list[Trade] | None = None,
    positions_complete: bool = True,
    orders_complete: bool = True,
    trades_complete: bool = False,
    captured_mono: float = 100.0,
    extra: dict | None = None,
) -> AccountSnapshot:
    base_extra = {
        "positions_complete": positions_complete,
        "orders_complete": orders_complete,
        "trades_complete": trades_complete,
        "orders_filter_mode": "ALL",
        "captured_mono": captured_mono,
    }
    if extra:
        base_extra.update(extra)
    return AccountSnapshot(
        captured_at="2026-12-22T23:21:10+08:00",
        equity=Decimal("1000000"),
        available=Decimal("850000"),
        risk_ratio=Decimal("0.15"),
        positions=[] if positions is None else positions,
        orders=[] if orders is None else orders,
        trades=trades,
        extra=base_extra,
    )


class _ScriptedBridge(MockBridge):
    def __init__(self, snapshots: list[AccountSnapshot]) -> None:
        super().__init__(auto_fill=True)
        self._snaps = list(snapshots)
        self.sent_intents: list = []

    def get_account(self) -> AccountSnapshot:
        if len(self._snaps) > 1:
            return self._snaps.pop(0)
        return self._snaps[0]

    def submit_order(self, intent, **_kwargs):
        self.sent_intents.append(intent)
        return super().submit_order(intent)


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


class Batch2Open2410AlignmentGuardTests(unittest.TestCase):
    def test_ao2702_incident_open_filled_with_lagging_2410_does_not_shrink_or_converge(self) -> None:
        """Reproduce 2026-12-22 23:21 ao2702: OPEN(7) -> PARTIAL(3) -> FILLED(7) + 2410(3) -> 2410(7)."""
        cid = "SHFE.ao2702"
        day = "2026-12-23"
        t0 = datetime(2026, 12, 22, 23, 21, 10, tzinfo=_BJ)

        st = default_symbol_state()
        st["trading_day"] = day
        st["startup_inferred_day"] = day
        st["startup_inferred_source"] = "live_ledger"
        st["position"] = {
            "direction": "SHORT",
            "target_max_qty": 3,
            "actual_qty": 3,
            "theory": "2657",
            "stop": "6",
            "profit": "18",
            "peak": "0",
            "protected": False,
            "half_stage": 0,
            "exit_target": None,
            "entry_kind": "NORMAL_ENTRY",
        }
        st["pending_order"] = {
            "client_order_id": "cli-ao-7",
            "child_order_id": "cli-ao-7",
            "order_id": "2L3S247340",
            "native_id": "2L3S247340",
            "contract_id": cid,
            "effect": "OPEN",
            "direction": "SHORT",
            "original_qty": 7,
            "filled_qty": 3,
            "applied_fill_qty": 3,
            "status": OrderStatus.PARTIAL.value,
            "send_state": SendState.NATIVE_SEEN.value,
            "trading_day": day,
            "submitted_at": (t0 - timedelta(seconds=7)).timestamp(),
            "target": {"direction": "SHORT", "quantity": 7, "theory": "2657", "stop": "6", "profit": "18"},
        }

        order_filled_7 = Order(
            order_id="2L3S247340",
            contract=cid,
            side="SELL",
            offset="OPEN",
            quantity=7,
            filled_quantity=7,
            status=OrderStatus.FILLED,
            price=Decimal("2657"),
        )
        pos_lag_3 = Position(contract=cid, direction="SHORT", today_qty=3, yesterday_qty=0, total_qty=3)
        pos_caught_up_7 = Position(contract=cid, direction="SHORT", today_qty=7, yesterday_qty=0, total_qty=7)

        # Frame 1 (23:21:10): 2411 shows FILLED(7), 2410 still lags at 3 -> target_max advances to 7 and holds!
        snap1 = _acct(positions=[pos_lag_3], orders=[order_filled_7], captured_mono=100.0)
        # Frame 2 (23:21:11): pending_order is now None, 2410 STILL lags at 3 -> still guarded, NO TARGET_MAX_SHRUNK!
        snap2 = _acct(positions=[pos_lag_3], orders=[order_filled_7], captured_mono=101.0)
        # Frame 3 (23:21:11.5): 2410 catches up to 7 -> aligned, NO SAME_DIR_EXCESS!
        snap3 = _acct(positions=[pos_caught_up_7], orders=[order_filled_7], captured_mono=102.0)
        # Frame 4 (23:21:16): steady at 7 -> ZERO convergence closes!
        snap4 = _acct(positions=[pos_caught_up_7], orders=[order_filled_7], captured_mono=107.0)

        bridge = _ScriptedBridge([snap1, snap2, snap3, snap4])
        bridge.connect()
        with tempfile.TemporaryDirectory() as tmp:
            runner = MultiSymbolRunner(
                symbols=[_AO_SPEC],
                state_path=Path(tmp) / "state.json",
                ctp_front="",
                broker_id="9999",
                settings=default_trade_settings(),
                bridge=bridge,
                market_feed=_NoopFeed(),
            )
            runner.state_by_symbol[cid] = st
            runner._pending_reconcile_interval = 0.0

            ev1 = runner.step(now=t0)
            self.assertIsNone(st["pending_order"])
            self.assertEqual(st["position"]["target_max_qty"], 7)
            self.assertFalse(st["position"]["open_aligned_in_2410"])
            self.assertTrue(any("OPEN_POS_2410_LAG" in w for w in ev1[0]["outcome"]["decision"].get("warnings", [])))

            ev2 = runner.step(now=t0 + timedelta(seconds=1))
            self.assertEqual(st["position"]["target_max_qty"], 7)
            self.assertFalse(
                any(w.startswith("TARGET_MAX_SHRUNK:") for w in ev2[0]["outcome"]["decision"].get("warnings", []))
            )

            ev3 = runner.step(now=t0 + timedelta(seconds=2))
            self.assertEqual(st["position"]["target_max_qty"], 7)
            self.assertEqual(st["position"]["actual_qty"], 7)
            self.assertTrue(st["position"]["open_aligned_in_2410"])
            self.assertFalse(
                any(w.startswith("SAME_DIR_EXCESS:") for w in ev3[0]["outcome"]["decision"].get("warnings", []))
            )

            runner.step(now=t0 + timedelta(seconds=6))
            self.assertEqual(bridge.sent_intents, [])

    def test_open_terminal_while_position_is_none_and_2410_lags_preserves_confirmed_target_max(self) -> None:
        """RV-02 regression: position is still None when 2411 reaches FILLED(7) and 2410 already lags at 3."""
        cid = "SHFE.ao2702"
        day = "2026-12-23"
        base_ts = 1_700_000_000.0
        st = default_symbol_state()
        st["trading_day"] = day
        st["position"] = None
        st["last_open_target"] = {
            "direction": "SHORT",
            "quantity": 7,
            "theory": "2657",
            "stop": "6",
            "profit": "18",
            "entry_kind": "NORMAL_ENTRY",
        }
        st["pending_order"] = {
            "client_order_id": "cli-ao-rv02",
            "order_id": "ORD-RV02",
            "native_id": "ORD-RV02",
            "contract_id": cid,
            "effect": "OPEN",
            "direction": "SHORT",
            "original_qty": 7,
            "filled_qty": 3,
            "applied_fill_qty": 3,
            "status": OrderStatus.PARTIAL.value,
            "send_state": SendState.NATIVE_SEEN.value,
            "trading_day": day,
            "submitted_at": base_ts - 2.0,
            "target": dict(st["last_open_target"]),
        }
        order_filled_7 = Order(
            order_id="ORD-RV02",
            contract=cid,
            side="SELL",
            offset="OPEN",
            quantity=7,
            filled_quantity=7,
            status=OrderStatus.FILLED,
            client_order_id="cli-ao-rv02",
        )
        pos_lag_3 = Position(contract=cid, direction="SHORT", today_qty=3, yesterday_qty=0, total_qty=3)
        pos_7 = Position(contract=cid, direction="SHORT", today_qty=7, yesterday_qty=0, total_qty=7)

        # Frame 1: position was None, 2411 is FILLED(7), 2410 lags at 3 -> adopted target_max MUST be 7 (unaligned)!
        w1 = reconcile_symbol_state(
            st,
            cid,
            _acct(positions=[pos_lag_3], orders=[order_filled_7], captured_mono=500.0),
            trading_day=day,
            now_ts=base_ts,
        )
        self.assertIsNone(st["pending_order"])
        self.assertIsNotNone(st["position"])
        self.assertEqual(st["position"]["actual_qty"], 3)
        self.assertEqual(st["position"]["target_max_qty"], 7)
        self.assertFalse(st["position"]["open_aligned_in_2410"])
        self.assertFalse(any(w.startswith("TARGET_MAX_SHRUNK:") for w in w1), w1)

        # Frame 2 (+2s): 2410 still lags at 3 -> guarded, target_max stays 7!
        w2 = reconcile_symbol_state(
            st,
            cid,
            _acct(positions=[pos_lag_3], orders=[order_filled_7], captured_mono=502.0),
            trading_day=day,
            now_ts=base_ts + 2.0,
        )
        self.assertEqual(st["position"]["target_max_qty"], 7)
        self.assertTrue(any(w.startswith("OPEN_POS_2410_LAG:") for w in w2), w2)
        self.assertFalse(any(w.startswith("TARGET_MAX_SHRUNK:") for w in w2), w2)

        # Frame 3 (+4s): 2410 catches up to 7 -> cleanly aligned, zero SAME_DIR_EXCESS!
        w3 = reconcile_symbol_state(
            st,
            cid,
            _acct(positions=[pos_7], orders=[order_filled_7], captured_mono=504.0),
            trading_day=day,
            now_ts=base_ts + 4.0,
        )
        self.assertEqual(st["position"]["actual_qty"], 7)
        self.assertEqual(st["position"]["target_max_qty"], 7)
        self.assertTrue(st["position"]["open_aligned_in_2410"])
        self.assertFalse(any(w.startswith("SAME_DIR_EXCESS:") for w in w3), w3)

    def test_open_alignment_guard_covers_sync_fill_and_terminal_by_trades(self) -> None:
        cid = "SHFE.ao2702"
        day = "2026-12-23"
        base_ts = 1_700_000_000.0

        # A) Synchronous FILLED via apply_order_fill_to_state followed by lagging 2410(2)
        st_sync = default_symbol_state()
        st_sync["trading_day"] = day
        apply_order_fill_to_state(
            st_sync,
            contract_id=cid,
            side="SELL",
            offset="OPEN",
            filled_qty=5,
            trading_day=day,
            trade_key="ord-O1",
            target_meta={"direction": "SHORT", "quantity": 5, "theory": "2657", "stop": "6", "profit": "18"},
            update_position=True,
            order_id="O1",
            now_ts=base_ts,
        )
        self.assertFalse(st_sync["position"]["open_aligned_in_2410"])
        warns_lag = reconcile_symbol_state(
            st_sync,
            cid,
            _acct(
                positions=[Position(cid, "SHORT", today_qty=2, yesterday_qty=0, total_qty=2)],
                orders=[],
                captured_mono=200.0,
            ),
            trading_day=day,
            now_ts=base_ts + 2.0,
        )
        self.assertEqual(st_sync["position"]["target_max_qty"], 5)
        self.assertTrue(any(w.startswith("OPEN_POS_2410_LAG:") for w in warns_lag), warns_lag)
        self.assertFalse(any(w.startswith("TARGET_MAX_SHRUNK:") for w in warns_lag), warns_lag)

        # B) PENDING_TERMINAL_BY_TRADES raises target_max 2 -> 6 while 2410 still lags at 2
        st_trd = default_symbol_state()
        st_trd["trading_day"] = day
        st_trd["position"] = {
            "direction": "SHORT",
            "target_max_qty": 2,
            "actual_qty": 2,
            "theory": "2657",
            "stop": "6",
            "profit": "18",
            "peak": "0",
            "protected": False,
            "half_stage": 0,
            "exit_target": None,
        }
        st_trd["pending_order"] = {
            "client_order_id": "cli-trd",
            "order_id": "O2",
            "native_id": "O2",
            "contract_id": cid,
            "effect": "OPEN",
            "direction": "SHORT",
            "original_qty": 6,
            "filled_qty": 2,
            "applied_fill_qty": 2,
            "status": OrderStatus.PARTIAL.value,
            "send_state": SendState.NATIVE_SEEN.value,
            "trading_day": day,
            "submitted_at": base_ts - 5.0,
            "target": {"direction": "SHORT", "quantity": 6, "theory": "2657", "stop": "6", "profit": "18"},
        }
        warns_trd = reconcile_symbol_state(
            st_trd,
            cid,
            _acct(
                positions=[Position(cid, "SHORT", today_qty=2, yesterday_qty=0, total_qty=2)],
                orders=[],
                trades=[
                    Trade("T1", "O2", cid, "SELL", "OPEN", 2, Decimal("2657"), "23:21:05"),
                    Trade("T2", "O2", cid, "SELL", "OPEN", 4, Decimal("2657"), "23:21:08"),
                ],
                trades_complete=True,
                captured_mono=201.0,
            ),
            trading_day=day,
            now_ts=base_ts + 3.0,
        )
        self.assertIsNone(st_trd["pending_order"])
        self.assertEqual(st_trd["position"]["target_max_qty"], 6)
        self.assertFalse(st_trd["position"]["open_aligned_in_2410"])
        self.assertFalse(any(w.startswith("TARGET_MAX_SHRUNK:") for w in warns_trd), warns_trd)

    def test_verified_2412_external_close_releases_open_alignment_guard_immediately(self) -> None:
        cid = "SHFE.ao2702"
        day = "2026-12-23"
        base_ts = 1_700_000_000.0
        st = default_symbol_state()
        st["trading_day"] = day
        apply_order_fill_to_state(
            st,
            contract_id=cid,
            side="SELL",
            offset="OPEN",
            filled_qty=7,
            trading_day=day,
            trade_key="ord-O10",
            target_meta={"direction": "SHORT", "quantity": 7, "theory": "2657", "stop": "6", "profit": "18"},
            update_position=True,
            order_id="O10",
            now_ts=base_ts,
        )
        # Immediately (only +1s later), 2412 shows a genuine unmanaged manual BUY CLOSE_TODAY of 3 lots,
        # and 2410 shows 4 lots -> guard releases immediately and shrinks target_max_qty to 4.
        warns = reconcile_symbol_state(
            st,
            cid,
            _acct(
                positions=[Position(cid, "SHORT", today_qty=4, yesterday_qty=0, total_qty=4)],
                orders=[],
                trades=[Trade("T-EXT-1", "O-MANUAL", cid, "BUY", "CLOSE_TODAY", 3, Decimal("2655"), "23:21:11")],
                trades_complete=True,
                captured_mono=300.0,
            ),
            trading_day=day,
            now_ts=base_ts + 1.0,
        )
        self.assertTrue(st["position"]["open_aligned_in_2410"])
        self.assertEqual(st["position"]["target_max_qty"], 4)
        self.assertTrue(any("TARGET_MAX_SHRUNK:7->4" in w for w in warns), warns)

    def test_open_alignment_guard_bounded_timeout_requires_two_independent_snapshots(self) -> None:
        cid = "SHFE.ao2702"
        day = "2026-12-23"
        base_ts = 1_700_000_000.0
        st = default_symbol_state()
        st["trading_day"] = day
        apply_order_fill_to_state(
            st,
            contract_id=cid,
            side="SELL",
            offset="OPEN",
            filled_qty=7,
            trading_day=day,
            trade_key="ord-O20",
            target_meta={"direction": "SHORT", "quantity": 7, "theory": "2657", "stop": "6", "profit": "18"},
            update_position=True,
            order_id="O20",
            now_ts=base_ts,
        )
        pos_4 = [Position(cid, "SHORT", today_qty=4, yesterday_qty=0, total_qty=4)]

        # Within 15s grace -> never shrinks
        w_within = reconcile_symbol_state(
            st, cid, _acct(positions=pos_4, captured_mono=400.0), trading_day=day, now_ts=base_ts + 10.0
        )
        self.assertEqual(st["position"]["target_max_qty"], 7)
        self.assertTrue(any("OPEN_POS_2410_LAG" in w for w in w_within))

        # After 15s grace, 1st independent snapshot -> confirm 1/2, still does not shrink
        t_after = base_ts + OPEN_2410_ALIGNMENT_GRACE_SECONDS + 1.0
        w_c1 = reconcile_symbol_state(
            st, cid, _acct(positions=pos_4, captured_mono=401.0), trading_day=day, now_ts=t_after
        )
        self.assertEqual(st["position"]["target_max_qty"], 7)
        self.assertEqual(st.get("open_shrink_confirm_count"), 1)
        self.assertTrue(any("confirm=1/2" in w for w in w_c1), w_c1)

        # Incomplete snapshot resets confirmation counter
        reconcile_symbol_state(
            st,
            cid,
            _acct(positions=[], positions_complete=False, captured_mono=402.0),
            trading_day=day,
            now_ts=t_after + 1.0,
        )
        self.assertEqual(st.get("open_shrink_confirm_count"), 0)

        # Two fresh consecutive independent snapshots confirm real shrink 7 -> 4
        reconcile_symbol_state(
            st, cid, _acct(positions=pos_4, captured_mono=403.0), trading_day=day, now_ts=t_after + 2.0
        )
        self.assertEqual(st["position"]["target_max_qty"], 7)
        w_c2 = reconcile_symbol_state(
            st, cid, _acct(positions=pos_4, captured_mono=404.0), trading_day=day, now_ts=t_after + 3.0
        )
        self.assertTrue(st["position"]["open_aligned_in_2410"])
        self.assertEqual(st["position"]["target_max_qty"], 4)
        self.assertTrue(any("TARGET_MAX_SHRUNK:7->4" in w for w in w_c2), w_c2)

    def test_open_pos_2410_lag_warning_has_classified_code(self) -> None:
        disp, tip = format_warning_text("SHFE.ao2702", "OPEN_POS_2410_LAG:actual=3<expected=7")
        self.assertIn("[I108]", disp)
        self.assertNotIn("[W999]", disp)
        self.assertIn("OPEN_POS_2410_LAG", tip)


class Batch2StartupInferenceLiveFreezeTests(unittest.TestCase):
    def test_mid_session_2412_never_overwrites_live_ag2702_or_ao2702_risk_ledger(self) -> None:
        """Reproduce 2026-12-23 09:06:08: delayed 2412 arrival must NOT overwrite live net_loss/stop_streak."""
        day = "2026-12-23"
        settings = default_trade_settings()

        # Case A (ag2702): had cold-start orders_fill_fallback, then traded live (managed fills + stop_loss)
        st_ag = default_symbol_state()
        st_ag.update(
            trading_day=day,
            startup_inferred_day=day,
            startup_inferred_source="orders_fill_fallback",
            target_count=2,
            net_loss="40",
            stop_streak=1,
            fills=[
                {
                    "trading_day": day,
                    "trade_key": "trd:acc:2026-12-23:C1710772",
                    "managed": True,
                    "effect": "OPEN",
                },
                {
                    "trading_day": day,
                    "trade_key": "trd:acc:2026-12-23:C1776632",
                    "managed": True,
                    "effect": "REDUCE",
                },
            ],
        )
        ag_trades = [
            # Prior unmanaged long closed at +26 pts profit (would corrupt net_loss to 18 if re-inferred!)
            Trade("C1438836", "O1", "SHFE.ag2702", "BUY", "OPEN", 1, Decimal("9858"), "22:40:00"),
            Trade("C1624700", "O2", "SHFE.ag2702", "SELL", "CLOSE_TODAY", 1, Decimal("9884"), "23:06:31"),
            # Live strategy trade stopped at -44 pts
            Trade("C1710772", "O3", "SHFE.ag2702", "BUY", "OPEN", 2, Decimal("9857"), "00:22:05"),
            Trade("C1776632", "O4", "SHFE.ag2702", "SELL", "CLOSE_TODAY", 2, Decimal("9813"), "01:58:22"),
        ]
        warn_ag = apply_startup_trade_inference(
            st_ag,
            contract_id="SHFE.ag2702",
            account=_acct(trades=ag_trades, trades_complete=True),
            spec=_AG_SPEC,
            trade_settings=settings,
            trading_day=day,
        )
        self.assertIsNone(warn_ag)
        self.assertEqual(st_ag["startup_inferred_source"], "live_ledger")
        self.assertEqual(st_ag["net_loss"], "40")
        self.assertEqual(st_ag["stop_streak"], 1)
        self.assertEqual(st_ag["target_count"], 2)

        # Case B (ao2702): active open position when 2412 arrives -> live risk counters strictly preserved
        st_ao = default_symbol_state()
        st_ao.update(
            trading_day=day,
            startup_inferred_day=None,
            startup_inferred_source=None,
            target_count=2,
            net_loss="6",
            stop_streak=1,
            position={
                "direction": "SHORT",
                "target_max_qty": 15,
                "actual_qty": 15,
                "theory": "2660",
                "stop": "6",
                "profit": "18",
                "peak": "0",
                "protected": False,
                "half_stage": 0,
                "exit_target": None,
            },
        )
        ao_trades = [
            Trade("T1", "O1", "SHFE.ao2702", "SELL", "OPEN", 7, Decimal("2657"), "23:21:03"),
            Trade("T2", "O2", "SHFE.ao2702", "BUY", "CLOSE_TODAY", 7, Decimal("2655"), "00:58:36"),
            Trade("T3", "O3", "SHFE.ao2702", "SELL", "OPEN", 15, Decimal("2660"), "09:04:03"),
        ]
        warn_ao = apply_startup_trade_inference(
            st_ao,
            contract_id="SHFE.ao2702",
            account=_acct(trades=ao_trades, trades_complete=True),
            spec=_AO_SPEC,
            trade_settings=settings,
            trading_day=day,
        )
        self.assertIsNone(warn_ao)
        self.assertEqual(st_ao["startup_inferred_source"], "live_ledger")
        self.assertEqual(st_ao["net_loss"], "6")
        self.assertEqual(st_ao["stop_streak"], 1)
        self.assertEqual(st_ao["target_count"], 2)

    def test_cold_start_without_live_activity_still_upgrades_fallback_to_2412(self) -> None:
        """Preserve cold-start orders_fill_fallback -> trades upgrade when no local trading occurred."""
        day = "2026-12-23"
        st = default_symbol_state()
        t_partial = [
            Trade("ordfill-O1", "O1", "SHFE.ag2702", "BUY", "OPEN", 1, Decimal("9850"), "21:10:00"),
            Trade("ordfill-O2", "O2", "SHFE.ag2702", "SELL", "CLOSE_TODAY", 1, Decimal("9810"), "21:15:00"),
        ]
        w1 = apply_startup_trade_inference(
            st,
            contract_id="SHFE.ag2702",
            account=_acct(trades=None, trades_complete=False, extra={"order_fill_trades": t_partial}),
            spec=_AG_SPEC,
            trade_settings=default_trade_settings(),
            trading_day=day,
        )
        self.assertIsNotNone(w1)
        self.assertEqual(st["startup_inferred_source"], "orders_fill_fallback")
        self.assertEqual(st["net_loss"], "40")

        t_full = [
            Trade("C1", "O1", "SHFE.ag2702", "BUY", "OPEN", 1, Decimal("9850"), "21:10:00"),
            Trade("C2", "O2", "SHFE.ag2702", "SELL", "CLOSE_TODAY", 1, Decimal("9810"), "21:15:00"),
            Trade("C3", "O3", "SHFE.ag2702", "BUY", "OPEN", 1, Decimal("9860"), "21:20:00"),
            Trade("C4", "O4", "SHFE.ag2702", "SELL", "CLOSE_TODAY", 1, Decimal("9820"), "21:25:00"),
        ]
        w2 = apply_startup_trade_inference(
            st,
            contract_id="SHFE.ag2702",
            account=_acct(trades=t_full, trades_complete=True),
            spec=_AG_SPEC,
            trade_settings=default_trade_settings(),
            trading_day=day,
        )
        self.assertIsNotNone(w2)
        self.assertEqual(st["startup_inferred_source"], "trades")
        self.assertEqual(st["net_loss"], "80")
        self.assertEqual(st["stop_streak"], 2)
        self.assertTrue(st["day_stop"])


if __name__ == "__main__":
    unittest.main()
