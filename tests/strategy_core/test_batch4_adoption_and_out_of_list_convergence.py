"""Regression tests for Batch 4: startup strategy-compliant position adoption & out-of-list auto-convergence."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path
import sys
import tempfile
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "src"))

from bridges.mock import MockBridge
from contracts import AccountSnapshot, Position
from strategy_core.runtime import MultiSymbolRunner, default_trade_settings, run_once
from strategy_core.scheduling import SessionWindow
from strategy_core.state import UNTRACKED_ADOPT_QUOTE_WAIT_SECONDS, default_symbol_state
from workbench.reasons import format_reason_text, format_warning_text

_BJ = timezone(timedelta(hours=8))

_AG_SPEC = {
    "contract_id": "SHFE.ag2702",
    "tick_size": "1",
    "multiplier": "15",
    "open_offset": "164",
    "stop_offset": "40",
    "profit_offset": "144",
    "half_close_ratio": "0.5",
    "order_volume": 0,
    "enabled": True,
}


@dataclass(frozen=True)
class _Quote:
    contract_id: str
    last: str
    bid1: str
    ask1: str
    day_high: str
    day_low: str
    upper_limit: str
    lower_limit: str
    tick_size: str
    source_time_utc: str
    trading_day: str
    quality: str = "VALID"


def _quote(
    cid: str,
    *,
    last: float,
    day_high: float,
    day_low: float,
    ts_utc: str = "2026-12-22T15:06:30Z",
    trading_day: str = "2026-12-23",
) -> _Quote:
    return _Quote(
        contract_id=cid,
        last=str(last),
        bid1=str(last),
        ask1=str(last),
        day_high=str(day_high),
        day_low=str(day_low),
        upper_limit=str(day_high + 10000),
        lower_limit=str(max(1.0, day_low - 10000)),
        tick_size="1",
        source_time_utc=ts_utc,
        trading_day=trading_day,
    )


def _acct(positions: list[Position]) -> AccountSnapshot:
    return AccountSnapshot(
        captured_at="2026-12-22T23:06:30+08:00",
        equity=Decimal("1000000"),
        available=Decimal("850000"),
        risk_ratio=Decimal("0.15"),
        positions=positions,
        orders=[],
        trades=[],
        extra={
            "positions_complete": True,
            "orders_complete": True,
            "trades_complete": True,
            "orders_filter_mode": "ALL",
        },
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


class Batch4AdoptionAndOutOfListConvergenceTests(unittest.TestCase):
    def _night_sess(self) -> SessionWindow:
        return SessionWindow("2026-12-23", "2026-12-22T21:00:00+08:00", "2026-12-23T02:30:00+08:00", True, True)

    def test_compliant_in_list_untracked_position_is_adopted_and_held(self) -> None:
        """ag2702 LONG x1 at avg 9858 when day_low=9693 -> LONG=9857 (diff=1 <= stop=40) -> adopted!"""
        bridge = MockBridge(auto_fill=True)
        bridge.connect()
        bridge.seed_position("SHFE.ag2702", "LONG", today_qty=1, avg_price="9858")
        st = default_symbol_state()
        st["trading_day"] = "2026-12-23"

        out, res = run_once(
            state=st,
            snapshot=_quote("SHFE.ag2702", last=9884.0, day_high=9900.0, day_low=9693.0),
            account=_acct(
                [Position("SHFE.ag2702", "LONG", today_qty=1, yesterday_qty=0, total_qty=1, avg_price=Decimal("9858"))]
            ),
            frame={"wall_time": "2026-12-22T23:06:30+08:00"},
            spec=_AG_SPEC,
            settings=default_trade_settings(),
            bridge=bridge,
            contract_id="SHFE.ag2702",
            session_window=self._night_sess(),
            allow_convergence=True,
            check_execution_allowed=lambda: (True, "OK"),
        )
        self.assertIsNone(res)
        self.assertEqual(bridge.submitted_intents, [])
        self.assertEqual(out["decision"]["reason"], "HOLD_PROTECT")
        self.assertIsNotNone(st["position"])
        self.assertEqual(st["position"]["direction"], "LONG")
        self.assertEqual(st["position"]["theory"], "9857")
        self.assertEqual(st["position"]["target_max_qty"], 1)
        self.assertEqual(st["position"]["entry_kind"], "ADOPTED_UNTRACKED")
        self.assertTrue(any(w.startswith("UNTRACKED_POS_ADOPTED:") for w in out["decision"]["warnings"]))

    def test_compliant_position_adopted_and_immediately_triggers_stop_loss_if_breached(self) -> None:
        bridge = MockBridge(auto_fill=True)
        bridge.connect()
        bridge.seed_position("SHFE.ag2702", "LONG", today_qty=1, avg_price="9858")
        st = default_symbol_state()
        st["trading_day"] = "2026-12-23"

        # LONG theory=9857, stop=40 -> last=9815 <= 9817 -> adopted AND immediately STOP_LOSS on same tick!
        out, res = run_once(
            state=st,
            snapshot=_quote("SHFE.ag2702", last=9815.0, day_high=9900.0, day_low=9693.0),
            account=_acct(
                [Position("SHFE.ag2702", "LONG", today_qty=1, yesterday_qty=0, total_qty=1, avg_price=Decimal("9858"))]
            ),
            frame={"wall_time": "2026-12-22T23:06:30+08:00"},
            spec=_AG_SPEC,
            settings=default_trade_settings(),
            bridge=bridge,
            contract_id="SHFE.ag2702",
            session_window=self._night_sess(),
            allow_convergence=True,
            check_execution_allowed=lambda: (True, "OK"),
        )
        self.assertIsNotNone(res)
        self.assertEqual(out["decision"]["reason"], "STOP_LOSS")
        self.assertEqual(len(bridge.submitted_intents), 1)
        self.assertEqual(bridge.submitted_intents[0].side, "SELL")

    def test_non_compliant_in_list_positions_auto_converge_close(self) -> None:
        # Case A: Overnight yesterday_qty > 0 -> immediate CONVERGE_EXCESS_POS
        b_hist = MockBridge(auto_fill=True)
        b_hist.connect()
        b_hist.seed_position("SHFE.ag2702", "LONG", today_qty=0, yesterday_qty=1, avg_price="9858")
        st_hist = default_symbol_state()
        out_hist, res_hist = run_once(
            state=st_hist,
            snapshot=_quote("SHFE.ag2702", last=9884.0, day_high=9900.0, day_low=9693.0),
            account=_acct(
                [Position("SHFE.ag2702", "LONG", today_qty=0, yesterday_qty=1, total_qty=1, avg_price=Decimal("9858"))]
            ),
            frame={"wall_time": "2026-12-22T23:06:30+08:00"},
            spec=_AG_SPEC,
            settings=default_trade_settings(),
            bridge=b_hist,
            contract_id="SHFE.ag2702",
            session_window=self._night_sess(),
            allow_convergence=True,
            check_execution_allowed=lambda: (True, "OK"),
        )
        self.assertIsNotNone(res_hist)
        self.assertEqual(out_hist["decision"]["reason"], "CONVERGE_EXCESS_POS")
        self.assertIsNone(st_hist["position"])

        # Case B: avg_price deviates > stop_offset (40) from trigger line (9857 vs 9950) -> CONVERGE_EXCESS_POS
        b_dev = MockBridge(auto_fill=True)
        b_dev.connect()
        b_dev.seed_position("SHFE.ag2702", "LONG", today_qty=1, avg_price="9950")
        st_dev = default_symbol_state()
        out_dev, res_dev = run_once(
            state=st_dev,
            snapshot=_quote("SHFE.ag2702", last=9960.0, day_high=9970.0, day_low=9693.0),
            account=_acct(
                [Position("SHFE.ag2702", "LONG", today_qty=1, yesterday_qty=0, total_qty=1, avg_price=Decimal("9950"))]
            ),
            frame={"wall_time": "2026-12-22T23:06:30+08:00"},
            spec=_AG_SPEC,
            settings=default_trade_settings(),
            bridge=b_dev,
            contract_id="SHFE.ag2702",
            session_window=self._night_sess(),
            allow_convergence=True,
            check_execution_allowed=lambda: (True, "OK"),
        )
        self.assertIsNotNone(res_dev)
        self.assertEqual(out_dev["decision"]["reason"], "CONVERGE_EXCESS_POS")

        # Case C: Trigger line NOT reached today (day_low=9800 -> LONG=9964, day_high=9900 < 9964) -> CONVERGE_EXCESS_POS
        b_untrig = MockBridge(auto_fill=True)
        b_untrig.connect()
        b_untrig.seed_position("SHFE.ag2702", "LONG", today_qty=1, avg_price="9950")
        st_untrig = default_symbol_state()
        out_u, res_u = run_once(
            state=st_untrig,
            snapshot=_quote("SHFE.ag2702", last=9890.0, day_high=9900.0, day_low=9800.0),
            account=_acct(
                [Position("SHFE.ag2702", "LONG", today_qty=1, yesterday_qty=0, total_qty=1, avg_price=Decimal("9950"))]
            ),
            frame={"wall_time": "2026-12-22T23:06:30+08:00"},
            spec=_AG_SPEC,
            settings=default_trade_settings(),
            bridge=b_untrig,
            contract_id="SHFE.ag2702",
            session_window=self._night_sess(),
            allow_convergence=True,
            check_execution_allowed=lambda: (True, "OK"),
        )
        self.assertIsNotNone(res_u)
        self.assertEqual(out_u["decision"]["reason"], "CONVERGE_EXCESS_POS")

    def test_startup_quote_wait_prevents_premature_flatten_and_times_out_to_converge(self) -> None:
        bridge = MockBridge(auto_fill=True)
        bridge.connect()
        bridge.seed_position("SHFE.ag2702", "LONG", today_qty=1, avg_price="9858")
        st = default_symbol_state()
        acct = _acct(
            [Position("SHFE.ag2702", "LONG", today_qty=1, yesterday_qty=0, total_qty=1, avg_price=Decimal("9858"))]
        )

        # t=0 without tick -> HOLD_ADOPT_WAITING_QUOTE (does NOT prematurely flatten)
        out1, res1 = run_once(
            state=st,
            snapshot=None,
            account=acct,
            frame={"wall_time": "2026-12-22T23:06:30+08:00"},
            spec=_AG_SPEC,
            settings=default_trade_settings(),
            bridge=bridge,
            contract_id="SHFE.ag2702",
            session_window=self._night_sess(),
            allow_convergence=True,
            check_execution_allowed=lambda: (True, "OK"),
        )
        self.assertIsNone(res1)
        self.assertEqual(out1["decision"]["reason"], "HOLD_ADOPT_WAITING_QUOTE")

        # After timeout (>10s) still no tick -> falls through to CONVERGE_EXCESS_POS
        t_exp = datetime(2026, 12, 22, 23, 6, 30, tzinfo=_BJ) + timedelta(
            seconds=UNTRACKED_ADOPT_QUOTE_WAIT_SECONDS + 1
        )
        out2, res2 = run_once(
            state=st,
            snapshot=None,
            account=acct,
            frame={"wall_time": t_exp.isoformat()},
            spec=_AG_SPEC,
            settings=default_trade_settings(),
            bridge=bridge,
            contract_id="SHFE.ag2702",
            session_window=self._night_sess(),
            allow_convergence=True,
            check_execution_allowed=lambda: (True, "OK"),
        )
        self.assertIsNotNone(res2)
        self.assertEqual(out2["decision"]["reason"], "CONVERGE_EXCESS_POS")

    def test_out_of_list_position_auto_closes_when_running_and_holds_when_stopped(self) -> None:
        """Non-monitored broker position (CFFEX.IF2701) auto-closes when running, zero orders when stopped."""
        now_dt = datetime(2026, 12, 23, 10, 0, 0, tzinfo=_BJ)

        # Stopped -> ZERO orders
        b_stop = MockBridge(auto_fill=True)
        b_stop.connect()
        b_stop.seed_position("CFFEX.IF2701", "LONG", today_qty=2, avg_price="4000")
        with tempfile.TemporaryDirectory() as tmp:
            r_stop = MultiSymbolRunner(
                symbols=[_AG_SPEC],
                state_path=Path(tmp) / "state.json",
                ctp_front="",
                broker_id="9999",
                settings=default_trade_settings(),
                bridge=b_stop,
                market_feed=_NoopFeed(),
                check_execution_allowed=lambda: (False, "USER_STOPPED"),
            )
            r_stop._pending_reconcile_interval = 0.0
            r_stop.step(now=now_dt)
            self.assertEqual(b_stop.submitted_intents, [])

        # Running -> automatically flattens CFFEX.IF2701 using OPPONENT close without needing CTP quotes
        b_run = MockBridge(auto_fill=True)
        b_run.connect()
        b_run.seed_position("CFFEX.IF2701", "LONG", today_qty=2, avg_price="4000")
        with tempfile.TemporaryDirectory() as tmp:
            r_run = MultiSymbolRunner(
                symbols=[_AG_SPEC],
                state_path=Path(tmp) / "state.json",
                ctp_front="",
                broker_id="9999",
                settings=default_trade_settings(),
                bridge=b_run,
                market_feed=_NoopFeed(),
                check_execution_allowed=lambda: (True, "OK"),
            )
            r_run._pending_reconcile_interval = 0.0
            evs = r_run.step(now=now_dt)
            self.assertEqual(len(b_run.submitted_intents), 1)
            intent = b_run.submitted_intents[0]
            self.assertEqual(intent.contract, "CFFEX.IF2701")
            self.assertEqual(intent.side, "SELL")
            self.assertEqual(intent.quantity, 2)
            self.assertEqual(intent.price_type, "OPPONENT")
            self.assertEqual(b_run.get_positions(), [])
            self.assertTrue(any(ev["contract_id"] == "CFFEX.IF2701" for ev in evs))
            # Next step sees empty broker position and cleans up temporary unconfigured state
            r_run.step(now=now_dt + timedelta(seconds=3))
            self.assertNotIn("CFFEX.IF2701", r_run.state_by_symbol)

    def test_new_reason_and_warning_codes_translated_cleanly(self) -> None:
        self.assertIn("实时行情", format_reason_text("HOLD_ADOPT_WAITING_QUOTE"))
        disp, tip = format_warning_text("SHFE.ag2702", "UNTRACKED_POS_ADOPTED:SHFE.ag2702:LONG:1:theory=9857")
        self.assertIn("[I109]", disp)
        self.assertNotIn("[W999]", disp)
        self.assertIn("UNTRACKED_POS_ADOPTED", tip)


if __name__ == "__main__":
    unittest.main()
