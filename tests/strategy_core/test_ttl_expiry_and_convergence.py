"""Unit tests for OnlineTrader-aligned TTL expiry, late rebind, excess-position convergence, and tail-close priority."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path
import sys
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "src"))

from bridges.mock import MockBridge
from contracts import AccountSnapshot, MarketQuote, Order, OrderIntent, OrderStatus, Position
from strategy_core.runtime.order_dispatch import _build_pending_payload
from strategy_core.runtime.runner import MultiSymbolRunner, run_once
from strategy_core.scheduling.sessions import SessionWindow
from strategy_core.state import default_symbol_state, reconcile_symbol_state
from strategy_core.state.reconcile import (
    CALL_RETURNED_OPEN_TTL_SECONDS,
    TTL_OPEN_COOLDOWN_SECONDS,
    UNCONFIRMED_PENDING_TTL_SECONDS,
)

_BEIJING = timezone(timedelta(hours=8))


def _acct(
    *,
    positions: list[Position] | None = None,
    orders: list[Order] | None = None,
) -> AccountSnapshot:
    return AccountSnapshot(
        captured_at="2026-12-21T13:36:51+08:00",
        equity=Decimal("1000000"),
        available=Decimal("900000"),
        risk_ratio=Decimal("0.10"),
        positions=positions if positions is not None else [],
        orders=orders if orders is not None else [],
        trades=[],
    )


def _session(day: str = "2026-12-21") -> SessionWindow:
    return SessionWindow(
        trading_day=day,
        session_open=f"{day}T09:00:00+08:00",
        session_close=f"{day}T15:00:00+08:00",
        is_opening_session=True,
        force_close_at_end=True,
        from_calendar=True,
        is_break=False,
        calendar_status="COMPLETE",
        trading_day_confirmed=True,
    )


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


def _quote(contract_id: str, price: float, wall_iso: str, tick_size: str = "0.1") -> MarketQuote:
    return _SimpleQuote(
        contract_id=contract_id,
        source_time_utc=wall_iso,
        last=str(price),
        bid1=str(price),
        ask1=str(price),
        day_high=str(price + 1),
        day_low=str(price - 1),
        tick_size=tick_size,
        lower_limit=str(price - 50),
        upper_limit=str(price + 50),
    )


class TTLExpiryAndConvergenceTests(unittest.TestCase):
    def test_open_pending_payload_uses_open_native_offset(self) -> None:
        intent = OrderIntent(
            contract="SHFE.au2702",
            side="BUY",
            offset="OPEN",
            quantity=1,
            price_type="LIMIT",
            price="789.92",
            client_order_id="cli-open-1",
        )
        payload = _build_pending_payload(
            intent,
            trading_day="2026-12-21",
            send_state="UNKNOWN",
            broker_state="NOT_SEEN",
            status_val="UNKNOWN",
        )
        self.assertEqual(payload["effect"], "OPEN")
        self.assertEqual(payload["native_offset"], "OPEN")

    def test_unidentified_unknown_expires_after_ttl_with_cooldown_and_no_fake_not_sent(self) -> None:
        st = default_symbol_state()
        t0 = 1_797_823_825.0
        st["pending_order"] = {
            "client_order_id": "dc3872a251754f7f",
            "order_id": None,
            "contract_id": "SHFE.au2702",
            "effect": "OPEN",
            "direction": "LONG",
            "native_offset": "OPEN",
            "original_qty": 1,
            "price_type": "LIMIT",
            "limit_price": "789.92",
            "send_state": "UNKNOWN",
            "broker_state": "NOT_SEEN",
            "status": "UNKNOWN",
            "submitted_at": t0,
            "trading_day": "2026-12-21",
            "baseline_order_ids": ["ORD-OLD-1"],
            "target": {"direction": "LONG", "quantity": 1, "theory": "787.62", "stop": "0.3", "profit": "0.4"},
        }
        acct = _acct(positions=[], orders=[])

        # Before TTL: preserve UNKNOWN
        warns_early = reconcile_symbol_state(
            st, "SHFE.au2702", acct, trading_day="2026-12-21", now_ts=t0 + UNCONFIRMED_PENDING_TTL_SECONDS - 1.0
        )
        self.assertIsNotNone(st["pending_order"])
        self.assertTrue(any(w.startswith("PENDING_UNCONFIRMED:") for w in warns_early))

        # At/after TTL on complete snapshot: archive with local_ttl_expiry and set 60s open cooldown
        t_exp = t0 + UNCONFIRMED_PENDING_TTL_SECONDS + 1.0
        warns_exp = reconcile_symbol_state(st, "SHFE.au2702", acct, trading_day="2026-12-21", now_ts=t_exp)
        self.assertIsNone(st["pending_order"])
        self.assertTrue(any(w.startswith("PENDING_TTL_EXPIRED:") for w in warns_exp))
        self.assertEqual(len(st["expired_pending_orders"]), 1)
        archived = st["expired_pending_orders"][0]
        self.assertTrue(archived["local_ttl_expiry"])
        self.assertEqual(archived["send_state"], "UNKNOWN")
        self.assertNotIn("definitely_not_sent", archived)
        self.assertAlmostEqual(st["ttl_open_cooldown_until"], t_exp + TTL_OPEN_COOLDOWN_SECONDS, places=3)

    def test_late_order_fill_rebinds_expired_pending_and_blocks_extra_opens(self) -> None:
        st = default_symbol_state()
        t0 = 1_797_823_825.0
        st["pending_order"] = {
            "client_order_id": "cli-late-1",
            "order_id": None,
            "contract_id": "SHFE.au2702",
            "effect": "OPEN",
            "direction": "LONG",
            "native_offset": "OPEN",
            "original_qty": 1,
            "price_type": "LIMIT",
            "limit_price": "789.92",
            "send_state": "UNKNOWN",
            "broker_state": "NOT_SEEN",
            "status": "UNKNOWN",
            "submitted_at": t0,
            "trading_day": "2026-12-21",
            "baseline_order_ids": ["ORD-OLD-1"],
            "target": {"direction": "LONG", "quantity": 1, "theory": "787.62", "stop": "0.3", "profit": "0.4"},
        }
        reconcile_symbol_state(
            st, "SHFE.au2702", _acct(), trading_day="2026-12-21", now_ts=t0 + UNCONFIRMED_PENDING_TTL_SECONDS + 1.0
        )
        # M5: requires 2 consecutive complete snapshots before TTL expiry
        self.assertIsNotNone(st["pending_order"])
        reconcile_symbol_state(
            st, "SHFE.au2702", _acct(), trading_day="2026-12-21", now_ts=t0 + UNCONFIRMED_PENDING_TTL_SECONDS + 2.0
        )
        self.assertIsNone(st["pending_order"])

        late_order = Order(
            order_id="ORD-LATE-99",
            client_order_id="cli-late-1",
            contract="SHFE.au2702",
            side="BUY",
            offset="OPEN",
            quantity=1,
            filled_quantity=1,
            price=Decimal("789.92"),
            status=OrderStatus.FILLED,
        )
        acct_late = _acct(
            positions=[Position(contract="SHFE.au2702", direction="LONG", today_qty=1, yesterday_qty=0, total_qty=1)],
            orders=[late_order],
        )
        warns = reconcile_symbol_state(st, "SHFE.au2702", acct_late, trading_day="2026-12-21", now_ts=t0 + 25.0)
        self.assertTrue(any("PENDING_LATE_REBOUND:ORD-LATE-99:FILLED" in w for w in warns))
        self.assertEqual(st["expired_pending_orders"], [])
        self.assertIsNotNone(st["position"])
        self.assertEqual(st["position"]["direction"], "LONG")
        self.assertEqual(st["position"]["actual_qty"], 1)
        self.assertEqual(st["position"]["target_max_qty"], 1)
        self.assertTrue(st["day_stop"])

    def test_bound_order_id_call_returned_does_not_ttl_expire(self) -> None:
        st = default_symbol_state()
        t0 = 1_797_823_825.0
        st["pending_order"] = {
            "client_order_id": "cli-bound-1",
            "order_id": "ORD-BOUND-1",
            "native_id": "ORD-BOUND-1",
            "contract_id": "SHFE.rb2701",
            "effect": "OPEN",
            "direction": "LONG",
            "original_qty": 1,
            "send_state": "CALL_RETURNED",
            "status": "SUBMITTED",
            "submitted_at": t0,
            "trading_day": "2026-12-21",
        }
        warns = reconcile_symbol_state(
            st,
            "SHFE.rb2701",
            _acct(positions=[], orders=[]),
            trading_day="2026-12-21",
            now_ts=t0 + CALL_RETURNED_OPEN_TTL_SECONDS + 120.0,
        )
        self.assertIsNotNone(st["pending_order"])
        self.assertFalse(any(w.startswith("PENDING_TTL_EXPIRED:") for w in warns))

    def test_converge_excess_position_when_active_and_skip_when_stopped(self) -> None:
        spec = {
            "contract_id": "INE.sc2702",
            "open_offset": "4.0",
            "stop_offset": "0.5",
            "profit_offset": "0.6",
            "tick_size": "0.1",
            "multiplier": "1000",
            "order_volume": 1,
        }
        wall_iso = "2026-12-21T14:30:00+08:00"
        acct_excess = _acct(
            positions=[Position(contract="INE.sc2702", direction="LONG", today_qty=1, yesterday_qty=0, total_qty=1)],
            orders=[],
        )

        # Stopped -> MUST NOT dispatch convergence close
        st_stopped = default_symbol_state()
        b_stopped = MockBridge(auto_fill=True)
        b_stopped.connect()
        b_stopped.seed_position("INE.sc2702", "LONG", today_qty=1)
        out_stopped, res_stopped = run_once(
            state=st_stopped,
            snapshot=_quote("INE.sc2702", 576.9, wall_iso),
            account=acct_excess,
            frame={"wall_time": wall_iso},
            spec=spec,
            settings={"block_trading_breaks": False},
            bridge=b_stopped,
            session_window=_session(),
            contract_id="INE.sc2702",
            allow_convergence=True,
            check_execution_allowed=lambda: (False, "USER_STOPPED"),
        )
        self.assertIsNone(res_stopped)
        self.assertNotEqual(out_stopped["decision"].get("reason"), "CONVERGE_EXCESS_POS")

        # Active -> converges excess LONG x 1 back to desired flat
        st_active = default_symbol_state()
        b_active = MockBridge(auto_fill=True)
        b_active.connect()
        b_active.seed_position("INE.sc2702", "LONG", today_qty=1)
        out_active, res_active = run_once(
            state=st_active,
            snapshot=_quote("INE.sc2702", 576.9, wall_iso),
            account=acct_excess,
            frame={"wall_time": wall_iso},
            spec=spec,
            settings={"block_trading_breaks": False},
            bridge=b_active,
            session_window=_session(),
            contract_id="INE.sc2702",
            allow_convergence=True,
            check_execution_allowed=lambda: (True, "OK"),
        )
        self.assertEqual(out_active["decision"]["reason"], "CONVERGE_EXCESS_POS")
        self.assertEqual(out_active["decision"]["direction"], "LONG")
        self.assertEqual(out_active["decision"]["lots"], 1)
        self.assertIsNotNone(res_active)
        self.assertTrue(res_active.ok)

    def test_scheduled_close_runs_even_without_fresh_tick_and_prioritized(self) -> None:
        class _EmptyFeed:
            def poll_supervision(self) -> None:
                return None

            def drain_snapshots(self) -> list[MarketQuote]:
                return []

        spec = {
            "contract_id": "SHFE.al2702",
            "open_offset": "60",
            "stop_offset": "20",
            "profit_offset": "25",
            "tick_size": "5",
            "multiplier": "5",
            "order_volume": 1,
        }
        bridge = MockBridge(auto_fill=True)
        bridge.connect()
        bridge.seed_position("SHFE.al2702", "LONG", today_qty=2)
        import tempfile

        with tempfile.TemporaryDirectory() as tmp:
            runner = MultiSymbolRunner(
                symbols=[spec],
                settings={"close_before_seconds": 90},
                bridge=bridge,
                market_feed=_EmptyFeed(),
                state_path=Path(tmp) / "state.json",
            )
            runner.state_by_symbol["SHFE.al2702"]["position"] = {
                "direction": "LONG",
                "owned": 2,
                "theory": "19160.0",
                "stop": "200.0",
                "profit": "200.0",
                "peak": "0",
                "protected": False,
                "half_stage": 0,
                "exit_target": None,
                "entry_kind": "NORMAL_ENTRY",
            }
            events = runner.step(now=datetime(2026, 12, 21, 14, 59, 0, tzinfo=_BEIJING))
            self.assertEqual(len(events), 1)
            self.assertEqual(events[0]["outcome"]["decision"]["reason"], "SCHEDULED_CLOSE")
            self.assertIsNotNone(events[0]["exec_result"])
            self.assertTrue(events[0]["exec_result"].ok)

    def test_m5_ttl_requires_two_consecutive_complete_snapshots_and_checks_available_trades(self) -> None:
        from contracts import Trade

        t0 = 1_797_823_825.0

        def _make_pending() -> dict:
            return {
                "client_order_id": "cli-m5-1",
                "order_id": None,
                "contract_id": "SHFE.au2702",
                "effect": "OPEN",
                "direction": "LONG",
                "native_offset": "OPEN",
                "original_qty": 1,
                "price_type": "LIMIT",
                "limit_price": "789.92",
                "send_state": "UNKNOWN",
                "broker_state": "NOT_SEEN",
                "status": "UNKNOWN",
                "submitted_at": t0,
                "trading_day": "2026-12-21",
                "baseline_order_ids": ["ORD-OLD-1"],
            }

        # 1) Single snapshot past TTL does NOT expire; incomplete snapshot resets counter; 2 consecutive expire
        st = default_symbol_state()
        st["pending_order"] = _make_pending()
        complete_no_trades = AccountSnapshot(
            captured_at="2026-12-21T13:37:00+08:00",
            equity=Decimal("1000000"),
            available=Decimal("900000"),
            risk_ratio=Decimal("0.10"),
            positions=[],
            orders=[],
            trades=None,
            extra={"positions_complete": True, "orders_complete": True, "trades_complete": False, "stale": False},
        )
        incomplete = AccountSnapshot(
            captured_at="2026-12-21T13:37:02+08:00",
            equity=Decimal("1000000"),
            available=Decimal("900000"),
            risk_ratio=Decimal("0.10"),
            positions=[],
            orders=[],
            trades=None,
            extra={"positions_complete": True, "orders_complete": False, "trades_complete": False, "stale": False},
        )
        reconcile_symbol_state(st, "SHFE.au2702", complete_no_trades, trading_day="2026-12-21", now_ts=t0 + 20.0)
        self.assertIsNotNone(st["pending_order"])
        self.assertEqual(st["pending_order"]["ttl_absent_confirm_count"], 1)

        reconcile_symbol_state(st, "SHFE.au2702", incomplete, trading_day="2026-12-21", now_ts=t0 + 21.0)
        self.assertEqual(st["pending_order"]["ttl_absent_confirm_count"], 0)

        # Hidden trades (WH6 positions tab) must NOT permanently block TTL expiry across 2 complete snapshots
        reconcile_symbol_state(st, "SHFE.au2702", complete_no_trades, trading_day="2026-12-21", now_ts=t0 + 22.0)
        self.assertIsNotNone(st["pending_order"])
        self.assertEqual(st["pending_order"]["ttl_absent_confirm_count"], 1)
        warns = reconcile_symbol_state(
            st, "SHFE.au2702", complete_no_trades, trading_day="2026-12-21", now_ts=t0 + 24.0
        )
        self.assertIsNone(st["pending_order"])
        self.assertTrue(any(w.startswith("PENDING_TTL_EXPIRED:") for w in warns))

        # 2) When trades IS complete and shows a new matching trade (not in baseline_order_ids), block TTL expiry
        st2 = default_symbol_state()
        st2["pending_order"] = _make_pending()
        acct_with_new_trade = AccountSnapshot(
            captured_at="2026-12-21T13:37:05+08:00",
            equity=Decimal("1000000"),
            available=Decimal("900000"),
            risk_ratio=Decimal("0.10"),
            positions=[],
            orders=[],
            trades=[
                Trade(
                    trade_id="C999999",
                    order_id="ORD-NEW-99",
                    contract="SHFE.au2702",
                    side="BUY",
                    offset="OPEN",
                    quantity=1,
                    price=Decimal("789.92"),
                )
            ],
            extra={"positions_complete": True, "orders_complete": True, "trades_complete": True, "stale": False},
        )
        reconcile_symbol_state(st2, "SHFE.au2702", acct_with_new_trade, trading_day="2026-12-21", now_ts=t0 + 20.0)
        warns_t2 = reconcile_symbol_state(
            st2, "SHFE.au2702", acct_with_new_trade, trading_day="2026-12-21", now_ts=t0 + 24.0
        )
        self.assertIsNotNone(st2["pending_order"])
        self.assertEqual(st2["pending_order"]["ttl_absent_confirm_count"], 0)
        self.assertTrue(any(w.startswith("PENDING_TRADE_SEEN_BLOCK_TTL:") for w in warns_t2))


if __name__ == "__main__":
    unittest.main()
