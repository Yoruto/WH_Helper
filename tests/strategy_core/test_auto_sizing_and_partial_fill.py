"""Unit and end-to-end tests for auto lot sizing (order_volume=0) and 6-lot -> 2-filled / 4-unfilled partial fills."""

from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal
from pathlib import Path
import sys
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "src"))

from contracts import AccountSnapshot, MarketQuote, Order, OrderStatus, Position
from strategy_core.dsv.sizing_rules import auto_lots, margin_lots
from strategy_core.dsv.transition import _lots
from strategy_core.runtime.runner import MultiSymbolRunner, run_once
from strategy_core.scheduling.sessions import SessionWindow
from strategy_core.state import default_symbol_state, reconcile_symbol_state
from tests.fakedata.fault_mock_bridge import FaultMockBridge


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


def _quote(
    contract_id: str, price: float, wall_iso: str, *, day_high: float | None = None, day_low: float | None = None
) -> MarketQuote:
    hi = price if day_high is None else day_high
    lo = price - 25.0 if day_low is None else day_low
    return _SimpleQuote(
        contract_id=contract_id,
        source_time_utc=wall_iso,
        last=str(price),
        bid1=str(price),
        ask1=str(price),
        day_high=str(hi),
        day_low=str(lo),
        tick_size="1",
        lower_limit=str(price - 200),
        upper_limit=str(price + 200),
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


def _base_settings(**overrides) -> dict:
    s = {
        "aggressive_mode": False,
        "passive_entry_first": False,
        "max_risk_ratio": "0.85",
        "total_margin_cap": "0.7",
        "risk_per_trade_ratio": "0.0012",
        "max_volume": 30,
        "min_one_lot_fallback": True,
        "block_trading_breaks": False,
        "geometry_filter_enabled": False,
        "morning_open_gap_block_enabled": False,
        "protect_80_enabled": False,
        "pending_cancel_seconds": 30.0,
    }
    s.update(overrides)
    return s


def _base_spec(**overrides) -> dict:
    sp = {
        "contract_id": "SHFE.rb2705",
        "open_offset": "20",
        "stop_offset": "20",
        "profit_offset": "40",
        "tick_size": "1",
        "multiplier": "10",
        "order_volume": 0,
    }
    sp.update(overrides)
    return sp


def _base_market(**overrides) -> dict:
    m = {
        "available": 900_000.0,
        "equity": 1_000_000.0,
        "risk_ratio": 0.10,
        "margin": 0.0,
        "frozen_margin": 0.0,
        "pending_margin": 0.0,
        "symbol_margin": 0.0,
        "margin_per_lot": 5_000.0,
        "multiplier": 10.0,
        "tick": {"last": 3500.0},
    }
    m.update(overrides)
    return m


class AutoSizingTests(unittest.TestCase):
    def test_auto_lots_risk_per_trade_caps_at_six_lots(self) -> None:
        # equity=1_000_000, risk_per_trade_ratio=0.0012 -> risk budget 1200
        # stop_offset=20 * multiplier=10 = 200 per lot -> risk_quantity = 6
        # symbol_budget = 1_000_000 * (0.7 / 2) = 350_000 -> margin_lots = 70 -> max_volume = 30
        qty = _lots(_base_market(), _base_settings(), _base_spec(), active_symbols=2)
        self.assertEqual(qty, 6)

    def test_auto_lots_equal_weight_and_aggressive_mode(self) -> None:
        # all_budget = 1_000_000 * 0.7 - 690_000 = 10_000 -> 2 lots
        # symbol_budget = 1_000_000 * (0.7 / 2) - 0 = 350_000 -> 70 lots
        market = _base_market(margin=690_000.0, available=300_000.0)
        settings_normal = _base_settings(aggressive_mode=False, risk_per_trade_ratio="0")
        self.assertEqual(_lots(market, settings_normal, _base_spec(), active_symbols=2), 2)

        # aggressive_mode ignores all_budget and risk_quantity, capped by min(symbol_budget, available, max_volume)
        settings_aggr = _base_settings(aggressive_mode=True, risk_per_trade_ratio="0.0012")
        self.assertEqual(_lots(market, settings_aggr, _base_spec(), active_symbols=2), 30)

    def test_auto_lots_respects_risk_cap_and_max_volume(self) -> None:
        # risk_ratio >= min(max_risk_ratio=0.85, total_margin_cap=0.7) -> 0 (no fallback!)
        self.assertEqual(
            _lots(
                _base_market(risk_ratio=0.70), _base_settings(min_one_lot_fallback=True), _base_spec(), active_symbols=1
            ),
            0,
        )
        # max_volume caps even when margin and risk allow more
        self.assertEqual(
            _lots(_base_market(), _base_settings(max_volume=4), _base_spec(), active_symbols=1),
            4,
        )

    def test_auto_lots_min_one_lot_fallback_toggle(self) -> None:
        # symbol_margin exhausts per-symbol budget -> allowed=0, available & all_budget cover 1 lot
        market = _base_market(symbol_margin=350_000.0, available=50_000.0, margin=50_000.0)
        self.assertEqual(
            _lots(market, _base_settings(min_one_lot_fallback=True), _base_spec(), active_symbols=2),
            1,
        )
        self.assertEqual(
            _lots(market, _base_settings(min_one_lot_fallback=False), _base_spec(), active_symbols=2),
            0,
        )

    def test_auto_lots_estimates_margin_per_lot_when_missing(self) -> None:
        # last=3500 * multiplier=10 * 0.15 = 5250 per lot; symbol_budget = 100_000 * 0.7 / 10 = 7000 -> 1 lot
        market = _base_market(
            equity=100_000.0,
            available=90_000.0,
            margin_per_lot=None,
            tick={"last": 3500.0},
        )
        self.assertEqual(
            _lots(
                market,
                _base_settings(risk_per_trade_ratio="0", min_one_lot_fallback=False),
                _base_spec(),
                active_symbols=10,
            ),
            1,
        )

    def test_auto_lots_documents_zero_risk_quantity_fallthrough(self) -> None:
        # When equity * risk_per_trade_ratio < stop_offset * multiplier, risk_quantity == 0.
        # Current sizing_rules.auto_lots checks `0 < risk_quantity < quantity`, so it does NOT clamp to 0.
        self.assertEqual(margin_lots(100_000, 5_000), 20)
        self.assertEqual(
            auto_lots(20, 30, aggressive=False, risk_enabled=True, risk_quantity=0),
            20,
        )


class AutoSizingPartialFillE2ETests(unittest.TestCase):
    def _build_env(self) -> tuple[FaultMockBridge, dict, dict, dict]:
        bridge = FaultMockBridge(auto_fill=True)
        bridge.connect()
        bridge.equity = Decimal("1000000")
        bridge.available = Decimal("900000")
        bridge.partial_fill_qty = 2
        spec = _base_spec()
        settings = _base_settings(risk_per_trade_ratio="0.0012", pending_cancel_seconds=30.0)
        st = default_symbol_state()
        return bridge, spec, settings, st

    def _acct_with_margin(self, bridge: FaultMockBridge, *, margin_per_lot: str = "5000") -> AccountSnapshot:
        snap = bridge.get_account()
        return AccountSnapshot(
            captured_at=snap.captured_at,
            equity=Decimal("1000000"),
            available=Decimal("900000"),
            margin=Decimal("0"),
            frozen_margin=Decimal("0"),
            risk_ratio=Decimal("0.10"),
            positions=snap.positions,
            orders=snap.orders,
            trades=snap.trades,
            extra={
                **dict(snap.extra or {}),
                "stale": False,
                "positions_complete": True,
                "orders_complete": True,
                "trades_complete": True,
                "margin_per_lot": {"SHFE.rb2705": margin_per_lot},
            },
        )

    def test_e2e_target_six_auto_lots_partial_fill_two_then_cancel_remaining_four(self) -> None:
        bridge, spec, settings, st = self._build_env()
        # Step 1: Break above open trigger (3500 + 20 = 3520) -> auto-sizes 6 lots, partially fills 2 (4 resting)
        wall_t0 = "2026-12-21T10:00:00+08:00"
        out1, res1 = run_once(
            state=st,
            snapshot=_quote("SHFE.rb2705", 3521.0, wall_t0, day_high=3521.0, day_low=3500.0),
            account=self._acct_with_margin(bridge),
            frame={"wall_time": wall_t0},
            spec=spec,
            settings=settings,
            bridge=bridge,
            session_window=_session(),
            contract_id="SHFE.rb2705",
            active_symbols=2,
            check_execution_allowed=lambda: (True, "OK"),
        )
        self.assertIsNotNone(res1)
        assert res1 is not None
        self.assertEqual(res1.status, OrderStatus.PARTIAL)
        self.assertEqual(bridge.submitted_intents[0].quantity, 6)
        self.assertEqual(bridge.submitted_intents[0].offset, "OPEN")
        self.assertEqual((bridge.get_account().orders or [])[0].filled_quantity, 2)

        # Step 2: Reconcile partial fill -> 2 filled protected, 4 remaining reserve margin (4 * 5000 = 20000)
        acct_partial = self._acct_with_margin(bridge)
        reconcile_symbol_state(st, "SHFE.rb2705", acct_partial, trading_day="2026-12-21")
        pending = st["pending_order"]
        self.assertIsNotNone(pending)
        assert pending is not None
        self.assertEqual(int(pending.get("original_qty") or pending.get("quantity")), 6)
        self.assertEqual(int(pending.get("filled_qty") or 0), 2)
        self.assertEqual(len(acct_partial.positions or []), 1)
        self.assertEqual(acct_partial.positions[0].total_qty, 2)

        # When the partial order IS visible in account.orders, it is already covered by broker
        # frozen_margin so _compute_unconfirmed_open_occupancy deduplicates it (0 extra margin).
        pending_margin_seen, extra_syms, indet = MultiSymbolRunner._compute_unconfirmed_open_occupancy(
            {"SHFE.rb2705": st},
            acct_partial,
            {"SHFE.rb2705": {"multiplier": 10, "margin_per_lot": 5000}},
        )
        self.assertFalse(indet)
        self.assertEqual(extra_syms, 0)
        self.assertEqual(pending_margin_seen, Decimal("0"))

        # When the same 6-lot/2-filled order is temporarily missing from account.orders,
        # worst-case occupancy reserves ONLY the remaining 4 unfilled lots (4 * 5000 = 20000).
        acct_without_order = AccountSnapshot(
            captured_at=acct_partial.captured_at,
            equity=acct_partial.equity,
            available=acct_partial.available,
            margin=acct_partial.margin,
            frozen_margin=acct_partial.frozen_margin,
            risk_ratio=acct_partial.risk_ratio,
            positions=acct_partial.positions,
            orders=[],
            trades=acct_partial.trades,
            extra=acct_partial.extra,
        )
        pending_margin_unseen, extra_syms_unseen, indet_unseen = MultiSymbolRunner._compute_unconfirmed_open_occupancy(
            {"SHFE.rb2705": st},
            acct_without_order,
            {"SHFE.rb2705": {"multiplier": 10, "margin_per_lot": 5000}},
        )
        self.assertFalse(indet_unseen)
        self.assertEqual(extra_syms_unseen, 0)
        self.assertEqual(pending_margin_unseen, Decimal("20000"))

        # Step 3: After pending_cancel_seconds (35s elapsed since submitted_at) -> cancel remaining 4,
        # keep 2 filled, do NOT re-open 4
        pending["submitted_at"] = float(pending["submitted_at"]) - 35.0
        wall_t1 = "2026-12-21T10:00:35+08:00"
        out2, res2 = run_once(
            state=st,
            snapshot=_quote("SHFE.rb2705", 3526.0, wall_t1, day_high=3526.0, day_low=3500.0),
            account=self._acct_with_margin(bridge),
            frame={"wall_time": wall_t1},
            spec=spec,
            settings=settings,
            bridge=bridge,
            session_window=_session(),
            contract_id="SHFE.rb2705",
            active_symbols=2,
            check_execution_allowed=lambda: (True, "OK"),
        )
        self.assertIsNotNone(res2)
        assert res2 is not None
        self.assertEqual(res2.status, OrderStatus.CANCELED)
        self.assertIsNone(st["pending_order"])
        acct_after_cancel = self._acct_with_margin(bridge)
        self.assertEqual(len(acct_after_cancel.positions or []), 1)
        self.assertEqual(acct_after_cancel.positions[0].total_qty, 2)

        # Next tick must NOT re-submit a 4-lot top-up open order
        wall_t2 = "2026-12-21T10:00:40+08:00"
        _out3, res3 = run_once(
            state=st,
            snapshot=_quote("SHFE.rb2705", 3527.0, wall_t2, day_high=3527.0, day_low=3500.0),
            account=self._acct_with_margin(bridge),
            frame={"wall_time": wall_t2},
            spec=spec,
            settings=settings,
            bridge=bridge,
            session_window=_session(),
            contract_id="SHFE.rb2705",
            active_symbols=2,
            check_execution_allowed=lambda: (True, "OK"),
        )
        self.assertIsNone(res3)
        self.assertEqual(len(bridge.submitted_intents), 1)
        self.assertEqual(int(st["position"]["actual_qty"]), 2)

    def test_e2e_target_six_partial_two_then_stop_loss_cancels_four_and_closes_only_two(self) -> None:
        bridge, spec, settings, st = self._build_env()
        wall_t0 = "2026-12-21T10:00:00+08:00"
        _out1, res1 = run_once(
            state=st,
            snapshot=_quote("SHFE.rb2705", 3521.0, wall_t0, day_high=3521.0, day_low=3500.0),
            account=self._acct_with_margin(bridge),
            frame={"wall_time": wall_t0},
            spec=spec,
            settings=settings,
            bridge=bridge,
            session_window=_session(),
            contract_id="SHFE.rb2705",
            active_symbols=2,
            check_execution_allowed=lambda: (True, "OK"),
        )
        assert res1 is not None
        self.assertEqual(bridge.submitted_intents[0].quantity, 6)
        self.assertEqual(res1.status, OrderStatus.PARTIAL)
        self.assertEqual((bridge.get_account().orders or [])[0].filled_quantity, 2)

        # Reconcile so position holds the 2 filled lots before adverse move
        reconcile_symbol_state(st, "SHFE.rb2705", self._acct_with_margin(bridge), trading_day="2026-12-21")
        self.assertEqual(int(st["position"]["actual_qty"]), 2)

        # Price crashes below stop (entry ~3525 - 20 = 3505 -> test 3495) before timeout
        wall_t1 = "2026-12-21T10:00:05+08:00"
        out2, res2 = run_once(
            state=st,
            snapshot=_quote("SHFE.rb2705", 3495.0, wall_t1, day_high=3525.0, day_low=3495.0),
            account=self._acct_with_margin(bridge),
            frame={"wall_time": wall_t1},
            spec=spec,
            settings=settings,
            bridge=bridge,
            session_window=_session(),
            contract_id="SHFE.rb2705",
            active_symbols=2,
            check_execution_allowed=lambda: (True, "OK"),
        )
        self.assertEqual(out2["decision"]["reason"], "PENDING_EXIT_CANCEL_OPEN")
        self.assertIsNotNone(res2)
        assert res2 is not None
        self.assertEqual(res2.status, OrderStatus.CANCELED)
        self.assertIsNone(st["pending_order"])

        # Next tick closes ONLY the 2 filled lots (never 6!)
        wall_t2 = "2026-12-21T10:00:06+08:00"
        out3, res3 = run_once(
            state=st,
            snapshot=_quote("SHFE.rb2705", 3495.0, wall_t2, day_high=3525.0, day_low=3495.0),
            account=self._acct_with_margin(bridge),
            frame={"wall_time": wall_t2},
            spec=spec,
            settings=settings,
            bridge=bridge,
            session_window=_session(),
            contract_id="SHFE.rb2705",
            active_symbols=2,
            check_execution_allowed=lambda: (True, "OK"),
        )
        self.assertEqual(out3["decision"]["reason"], "EXIT_RETRY")
        self.assertIsNotNone(res3)
        self.assertEqual(len(bridge.submitted_intents), 2)
        close_intent = bridge.submitted_intents[1]
        self.assertEqual(close_intent.quantity, 2)
        self.assertEqual(close_intent.side, "SELL")

    def test_partial_open_one_of_two_then_filled_does_not_trigger_excess_close(self) -> None:
        """Exact regression for SHFE.zn2702 (2L3S249494): 1/2 PARTIAL -> 2/2 FILLED must NOT trim 1 lot."""
        st = default_symbol_state()
        st["last_open_target"] = {
            "direction": "LONG",
            "quantity": 2,
            "theory": "23800.0",
            "stop": "10.0",
            "profit": "15.0",
            "entry_kind": "NORMAL_ENTRY",
        }
        st["pending_order"] = {
            "contract_id": "SHFE.zn2702",
            "direction": "LONG",
            "effect": "OPEN",
            "quantity": 2,
            "original_qty": 2,
            "filled_qty": 0,
            "applied_fill_qty": 0,
            "order_id": "2L3S249494",
            "native_id": "2L3S249494",
            "status": OrderStatus.PARTIAL.value,
            "send_state": "NATIVE_SEEN",
            "target": dict(st["last_open_target"]),
        }

        def _snap(pos_qty: int, filled_qty: int, status: OrderStatus) -> AccountSnapshot:
            return AccountSnapshot(
                captured_at="2026-12-21T23:49:10+08:00",
                equity=Decimal("988000"),
                available=Decimal("960000"),
                margin=Decimal("10000"),
                frozen_margin=Decimal("0"),
                risk_ratio=Decimal("0.01"),
                positions=[
                    Position(
                        contract="SHFE.zn2702",
                        direction="LONG",
                        today_qty=pos_qty,
                        yesterday_qty=0,
                        total_qty=pos_qty,
                        avg_price=Decimal("23800"),
                    )
                ],
                orders=[
                    Order(
                        order_id="2L3S249494",
                        contract="SHFE.zn2702",
                        side="BUY",
                        offset="OPEN",
                        quantity=2,
                        filled_quantity=filled_qty,
                        status=status,
                        price=Decimal("23809"),
                        price_type="LIMIT",
                    )
                ],
                trades=[],
                extra={"positions_complete": True, "orders_complete": True, "trades_complete": False, "stale": False},
            )

        # Snapshot 1: PARTIAL 1/2
        w1 = reconcile_symbol_state(st, "SHFE.zn2702", _snap(1, 1, OrderStatus.PARTIAL), trading_day="2026-12-22")
        self.assertEqual(int(st["position"]["actual_qty"]), 1)
        self.assertEqual(int(st["position"]["target_max_qty"]), 1)
        self.assertFalse(any(w.startswith("SAME_DIR_EXCESS:") for w in w1))

        # Snapshot 2: FILLED 2/2 -> target_max_qty advances to 2, NO SAME_DIR_EXCESS
        w2 = reconcile_symbol_state(st, "SHFE.zn2702", _snap(2, 2, OrderStatus.FILLED), trading_day="2026-12-22")
        self.assertIsNone(st["pending_order"])
        self.assertEqual(int(st["position"]["actual_qty"]), 2)
        self.assertEqual(int(st["position"]["target_max_qty"]), 2)
        self.assertEqual(int(st.get("same_dir_excess_confirm_count") or 0), 0)
        self.assertFalse(any(w.startswith("SAME_DIR_EXCESS:") for w in w2))

        # Snapshot 3: steady state after terminal -> still no SAME_DIR_EXCESS
        w3 = reconcile_symbol_state(st, "SHFE.zn2702", _snap(2, 2, OrderStatus.FILLED), trading_day="2026-12-22")
        self.assertEqual(int(st["position"]["actual_qty"]), 2)
        self.assertEqual(int(st["position"]["target_max_qty"]), 2)
        self.assertEqual(int(st.get("same_dir_excess_confirm_count") or 0), 0)
        self.assertFalse(any(w.startswith("SAME_DIR_EXCESS:") for w in w3))

    def test_partial_open_multi_step_two_five_seven_tracks_target_max_and_catches_real_excess(self) -> None:
        """Exact regression for SHFE.ao2702 (2L3S126077): 2/7 -> 5/7 -> 7/7 never trims; 8/7 STILL trims."""
        st = default_symbol_state()
        st["last_open_target"] = {
            "direction": "LONG",
            "quantity": 7,
            "theory": "2684.0",
            "stop": "6.0",
            "profit": "18.0",
            "entry_kind": "NORMAL_ENTRY",
        }
        st["pending_order"] = {
            "contract_id": "SHFE.ao2702",
            "direction": "LONG",
            "effect": "OPEN",
            "quantity": 7,
            "original_qty": 7,
            "filled_qty": 0,
            "applied_fill_qty": 0,
            "order_id": "2L3S126077",
            "native_id": "2L3S126077",
            "status": OrderStatus.PARTIAL.value,
            "send_state": "NATIVE_SEEN",
            "target": dict(st["last_open_target"]),
        }

        def _snap(pos_qty: int, filled_qty: int, status: OrderStatus) -> AccountSnapshot:
            return AccountSnapshot(
                captured_at="2026-12-21T21:55:35+08:00",
                equity=Decimal("988000"),
                available=Decimal("960000"),
                margin=Decimal("10000"),
                frozen_margin=Decimal("0"),
                risk_ratio=Decimal("0.01"),
                positions=[
                    Position(
                        contract="SHFE.ao2702",
                        direction="LONG",
                        today_qty=pos_qty,
                        yesterday_qty=0,
                        total_qty=pos_qty,
                        avg_price=Decimal("2684"),
                    )
                ],
                orders=[
                    Order(
                        order_id="2L3S126077",
                        contract="SHFE.ao2702",
                        side="BUY",
                        offset="OPEN",
                        quantity=7,
                        filled_quantity=filled_qty,
                        status=status,
                        price=Decimal("2694"),
                        price_type="LIMIT",
                    )
                ],
                trades=[],
                extra={"positions_complete": True, "orders_complete": True, "trades_complete": False, "stale": False},
            )

        reconcile_symbol_state(st, "SHFE.ao2702", _snap(2, 2, OrderStatus.PARTIAL), trading_day="2026-12-22")
        self.assertEqual(int(st["position"]["target_max_qty"]), 2)

        w_mid = reconcile_symbol_state(st, "SHFE.ao2702", _snap(5, 5, OrderStatus.PARTIAL), trading_day="2026-12-22")
        self.assertEqual(int(st["position"]["actual_qty"]), 5)
        self.assertEqual(int(st["position"]["target_max_qty"]), 5)
        self.assertFalse(any(w.startswith("SAME_DIR_EXCESS:") for w in w_mid))

        w_fin = reconcile_symbol_state(st, "SHFE.ao2702", _snap(7, 7, OrderStatus.FILLED), trading_day="2026-12-22")
        self.assertEqual(int(st["position"]["actual_qty"]), 7)
        self.assertEqual(int(st["position"]["target_max_qty"]), 7)
        self.assertFalse(any(w.startswith("SAME_DIR_EXCESS:") for w in w_fin))

        # Genuine excess above the strategy's intended 7 lots MUST still trigger SAME_DIR_EXCESS
        w_excess = reconcile_symbol_state(st, "SHFE.ao2702", _snap(8, 7, OrderStatus.FILLED), trading_day="2026-12-22")
        self.assertEqual(int(st["position"]["target_max_qty"]), 7)
        self.assertEqual(int(st["position"]["actual_qty"]), 8)
        self.assertTrue(any("SAME_DIR_EXCESS:actual=8>target_max=7" in w for w in w_excess))
        self.assertEqual(int(st.get("same_dir_excess_confirm_count") or 0), 1)


if __name__ == "__main__":
    unittest.main()
