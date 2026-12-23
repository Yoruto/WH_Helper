"""Formal regression tests for the v0.4.0 execution-consistency root-cause fixes."""

from __future__ import annotations

from dataclasses import replace
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
import json
from pathlib import Path
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "src"))

from bridges.mock import MockBridge
from contracts import ExecutionResult, Order, OrderStatus, Trade
from strategy_core.market import ctp_worker
from strategy_core.market.market_data import derive_ctp_source_time_utc, normalize_ctp_depth
from strategy_core.runtime import MultiSymbolRunner, run_once
from strategy_core.runtime.order_dispatch import _plan_close_offsets
from strategy_core.state import StateStore, default_symbol_state, reconcile_symbol_state
from strategy_core.state.reconcile import sync_account_trades

_BJ = timezone(timedelta(hours=8))
_REPO_ROOT = Path(__file__).resolve().parents[2]
_CID = "SHFE.ru2705"
_DAY = "2026-12-23"
_CONFIG = json.loads((_REPO_ROOT / "config" / "trade.json").read_text(encoding="utf-8-sig"))
_SYMBOLS = json.loads((_REPO_ROOT / "config" / "symbols.json").read_text(encoding="utf-8-sig"))["symbols"]
_SPEC = next(item for item in _SYMBOLS if item["contract_id"] == _CID)


def _clock(hms: str, day: str = _DAY) -> datetime:
    return datetime.fromisoformat(f"{day}T{hms}+08:00")


def _quote(dt: datetime, *, trading_day: str | None = None, last: int = 20085, **overrides):
    raw = dict(
        InstrumentID="ru2705",
        ExchangeID="SHFE",
        ActionDay=dt.strftime("%Y%m%d"),
        TradingDay=(trading_day or dt.date().isoformat()).replace("-", ""),
        UpdateTime=dt.strftime("%H:%M:%S"),
        UpdateMillisec=0,
        LastPrice=last,
        BidPrice1=last - 5,
        AskPrice1=last,
        OpenPrice=20200,
        HighestPrice=20245,
        LowestPrice=20050,
        LowerLimitPrice=18000,
        UpperLimitPrice=22000,
    )
    raw.update(overrides)
    return normalize_ctp_depth(
        raw,
        contract_id=_CID,
        source_epoch=1,
        recv_seq=1,
        received_mono_ns=time.monotonic_ns(),
        tick_size="5",
    )


class _Feed:
    def __init__(self, batches):
        self.batches = iter(batches)

    def drain_snapshots(self):
        return next(self.batches, [])

    def poll_supervision(self):
        pass

    def status(self):
        return {"state": "CONNECTED"}

    def start(self, contracts):
        pass

    def close(self):
        pass


class _AsyncCancelBridge(MockBridge):
    def cancel_order(self, order_id, *, before_cancel_boundary=None, check_execution_allowed=None):
        if before_cancel_boundary:
            before_cancel_boundary()
        self.awaiting = order_id
        return ExecutionResult(
            ok=False,
            status=OrderStatus.UNKNOWN,
            reason="CANCEL_REQUESTED",
            order_id=order_id,
            raw_details={"cancel_state": "CANCEL_REQUESTED"},
        )

    def settle(self):
        return super().cancel_order(self.awaiting)


class _PrepFailBridge(MockBridge):
    def submit_order(self, intent, *, before_send_boundary=None, check_execution_allowed=None):
        return ExecutionResult(
            ok=False,
            status=OrderStatus.REJECTED,
            reason="RECOVERY_EXHAUSTED:S01_PREPARE:当前未处于持仓页，无法确认持仓与按钮映射",
            client_order_id=intent.client_order_id,
            contract=intent.contract,
            raw_details={"dry_run": False, "definitely_not_sent": True, "send_possible": False},
        )


def _connected(cls=MockBridge):
    b = cls(auto_fill=False)
    b.connect()
    return b


def _eval(bridge, state, *, when=None, snap=None, account=None, spec=_SPEC, **options):
    dt = when or _clock("09:51:10")
    with patch("time.time", return_value=dt.timestamp()):
        return run_once(
            state=state,
            snapshot=snap or _quote(dt),
            account=account or bridge.get_account(),
            frame={"wall_time": dt.isoformat()},
            spec=dict(spec),
            settings=dict(_CONFIG),
            bridge=bridge,
            candle_id=dt.strftime("%Y-%m-%d %H:%M"),
            **options,
        )


class V040RootCauseFixTests(unittest.TestCase):
    def _runner(self, bridge, quotes):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        return MultiSymbolRunner(
            symbols=[dict(_SPEC)],
            settings=dict(_CONFIG),
            bridge=bridge,
            market_feed=_Feed([[q] for q in quotes]),
            state_path=Path(tmp.name) / "state.json",
        )

    def _morning_continuation(self, *, asynchronous: bool, day: str = _DAY, steps: int = 4):
        prev = (date.fromisoformat(day) - timedelta(days=1)).isoformat()
        points = [
            (_clock("22:59:55", prev), 20200),
            (_clock("09:00:05", day), 20160),
            (_clock("09:00:36", day), 20160),
            (_clock("09:00:38", day), 20160),
        ][:steps]
        quotes = [
            _quote(dt, trading_day=day, last=price, HighestPrice=20230, LowestPrice=20000, OpenPrice=20160)
            for dt, price in points
        ]
        bridge = _connected(_AsyncCancelBridge if asynchronous else MockBridge)
        runner = self._runner(bridge, quotes)
        trace = []
        for dt, _ in points:
            with patch("time.time", return_value=dt.timestamp()):
                ev = runner.step(now=dt)[0]
                reason = ev["outcome"]["decision"]["reason"]
                trace.append((dt.strftime("%H:%M:%S"), reason, len(bridge.submitted_intents)))
                if reason == "PENDING_TIMEOUT_CANCEL" and asynchronous:
                    self.assertEqual(bridge.settle().status, OrderStatus.CANCELED)
        return trace, runner.state_by_symbol[_CID], bridge

    def test_batch1_pre_send_recovery_exhausted_rolls_back_atomically_and_never_stops_day(self) -> None:
        st = default_symbol_state()
        with tempfile.TemporaryDirectory() as tmp:
            store = StateStore(Path(tmp) / "state.json")
            for hms in ("09:51:10", "09:52:20", "09:53:30", "09:55:40", "09:59:50"):
                _, res = _eval(_connected(_PrepFailBridge), st, when=_clock(hms), store=store, all_states={_CID: st})
                self.assertEqual((res.raw_details or {}).get("dispatch_disposition"), "PRE_SEND_RECOVERABLE")
            on_disk = store.load().get(_CID, default_symbol_state())
            self.assertEqual(st.get("daily_orders_count", 0), 0)
            self.assertEqual(st.get("target_count", 0), 0)
            self.assertEqual(st.get("consecutive_rejects", 0), 0)
            self.assertFalse(st.get("day_stop", False))
            self.assertIsNone(on_disk.get("last_signal_bar"))
            ok_bridge = _connected()
            out, res_ok = _eval(ok_bridge, on_disk.copy(), when=_clock("10:06:01"))
            self.assertEqual(out["decision"]["reason"], "NORMAL_ENTRY")
            self.assertIsNotNone(res_ok)
            self.assertEqual(len(ok_bridge.submitted_intents), 1)

    def test_batch1_boundary_crossed_failure_is_never_rolled_back_as_pre_send(self) -> None:
        class _PostBoundaryRejectBridge(MockBridge):
            def submit_order(self, intent, *, before_send_boundary=None, check_execution_allowed=None):
                if before_send_boundary:
                    before_send_boundary()
                return ExecutionResult(
                    ok=False,
                    status=OrderStatus.REJECTED,
                    reason="PRE_SEND_REJECTED:资金不足",
                    client_order_id=intent.client_order_id,
                    contract=intent.contract,
                    raw_details={"definitely_not_sent": True, "send_possible": True},
                )

        st = default_symbol_state()
        _, res = _eval(_connected(_PostBoundaryRejectBridge), st)
        self.assertEqual((res.raw_details or {}).get("dispatch_disposition"), "BROKER_TERMINAL_FAIL")
        self.assertEqual(st.get("consecutive_rejects", 0), 1)
        self.assertEqual(st.get("target_count", 0), 1)

    def test_batch2_previous_day_future_and_missing_source_time_are_blocked_by_single_gate(self) -> None:
        # Previous day quote (default max_quote_age_seconds=0)
        b_prev = _connected()
        r_prev = self._runner(b_prev, [_quote(_clock("09:51:10", "2026-12-22"))])
        ev_prev = r_prev.step(now=_clock("09:51:10"))[0]
        self.assertFalse(b_prev.submitted_intents)
        self.assertNotIn(_CID, r_prev._last_snapshots)
        self.assertIsNone(r_prev.aggregators[_CID].current)
        self.assertEqual(ev_prev["outcome"]["decision"]["reason"], "QUOTE_INVALID")

        # Missing source_time_utc with quality=VALID must not trigger protect() or update cache
        b_miss = _connected()
        b_miss.seed_position(_CID, "LONG", today_qty=1, avg_price=20150)
        dt = _clock("21:05:00")
        q_miss = replace(_quote(dt, trading_day="2026-12-24"), source_time_utc=None, source_time_raw=None)
        r_miss = self._runner(b_miss, [q_miss])
        st = r_miss.state_by_symbol[_CID]
        st["position"] = dict(
            direction="LONG",
            actual_qty=1,
            target_max_qty=1,
            theory="20150",
            stop="40",
            profit="145",
            peak="0",
            protected=False,
            half_stage=0,
            exit_target=None,
        )
        r_miss.step(now=dt)
        self.assertEqual(
            (len(b_miss.submitted_intents), _CID in r_miss._last_snapshots, st["net_loss"]), (0, False, "0")
        )

        # Single clock-free CTP timestamp derivation (weekday & Friday->Monday night session)
        stamps = []
        for fake_day in (22, 23):

            class _FakeDT(datetime):
                @classmethod
                def now(cls, tz=None, day=fake_day):
                    return cls(2026, 12, day, 21, 1, 20, tzinfo=tz)

            with patch.object(ctp_worker, "datetime", _FakeDT):
                stamps.append(ctp_worker.ctp_time_to_utc_z("", "20261223", "21:01:10", 0))
        self.assertEqual(stamps, ["2026-12-22T13:01:10Z", "2026-12-22T13:01:10Z"])
        # Friday night for Monday trading day 20261228; Saturday post-midnight 01:05 -> Saturday 2026-12-26
        self.assertEqual(derive_ctp_source_time_utc("", "20261228", "21:05:00", 0), "2026-12-25T13:05:00Z")
        self.assertEqual(derive_ctp_source_time_utc("", "20261228", "01:05:00", 0), "2026-12-25T17:05:00Z")

    def test_batch3_close_routes_spills_from_unavailable_today_to_free_historical(self) -> None:
        b, st = _connected(), default_symbol_state()
        b.seed_position(_CID, "LONG", today_qty=1, yesterday_qty=1, available_qty=1, today_available_qty=0)
        for i, d in enumerate(("2026-12-22", _DAY), 1):
            st["fills"].append(
                dict(
                    event_seq=i,
                    contract_id=_CID,
                    direction="LONG",
                    trade_key=f"t{i}",
                    trading_day=d,
                    quantity=1,
                    effect="OPEN",
                )
            )
        routes = _plan_close_offsets(
            state=st, contract_id=_CID, direction="LONG", trading_day=_DAY, account=b.get_account(), close_lots=1
        )
        self.assertEqual(routes, [("CLOSE", 1)])

    def test_batch3_zero_cancelable_skips_unmatched_order_and_cancels_next_eligible(self) -> None:
        b = _connected()
        _eval(b, default_symbol_state())
        first_order = replace(b.get_account().orders[0], cancelable_quantity=0)
        second_order = replace(first_order, order_id="MOCK-ORD-000002", cancelable_quantity=1)
        acct = replace(b.get_account(), orders=[first_order, second_order])
        canceled: list[str] = []

        def _spy(oid, **kwargs):
            canceled.append(oid)
            return ExecutionResult(ok=False, status=OrderStatus.CANCELED, reason="CANCELED", order_id=oid)

        with patch.object(b, "cancel_order", side_effect=_spy):
            _eval(b, default_symbol_state(), account=acct)
        self.assertEqual(canceled, ["MOCK-ORD-000002"])

    def test_batch3_unknown_fill_not_counted_as_reject_and_conflicting_order_id_rejected(self) -> None:
        # Unknown fill quantity on partial-cancel
        b, st = _connected(), default_symbol_state()
        _, res = _eval(b, st, spec=_SPEC | {"order_volume": 2})
        self.assertEqual(res.status, OrderStatus.SUBMITTED)
        b.seed_position(_CID, "SHORT", today_qty=1, avg_price=20085)
        acct = b.get_account()
        order = replace(
            acct.orders[0],
            status=OrderStatus.CANCELED,
            raw_status="部成已撤",
            filled_quantity_known=False,
            filled_quantity=0,
            canceled_quantity=1,
            cancelable_quantity=0,
        )
        warnings = reconcile_symbol_state(
            st,
            _CID,
            replace(acct, orders=[order], trades=None, extra=acct.extra | {"trades_complete": False}),
            trading_day=_DAY,
        )
        self.assertEqual(st.get("consecutive_rejects", 0), 0, warnings)
        self.assertTrue(any(w.startswith("PENDING_TERMINAL_FILL_UNKNOWN:") for w in warnings), warnings)

        # Conflicting bound order_id from another contract
        b2, st2 = _connected(), default_symbol_state()
        _, res2 = _eval(b2, st2, when=_clock("09:51:10", "2026-12-22"))
        other = Order(
            order_id=res2.order_id,
            contract="DCE.y2705",
            side="BUY",
            offset="OPEN",
            quantity=2,
            filled_quantity=2,
            status=OrderStatus.FILLED,
            submitted_at=_clock("09:51:10").isoformat(),
        )
        warnings2 = reconcile_symbol_state(st2, _CID, replace(b2.get_account(), orders=[other]), trading_day=_DAY)
        self.assertTrue(st2["pending_order"] is not None)
        self.assertIsNone(st2["position"])
        self.assertEqual(len(st2["fills"]), 0)
        self.assertTrue(any(w.startswith("ORDER_ID_IDENTITY_CONFLICT:") for w in warnings2), warnings2)

    def test_batch3_night_trade_idempotence_across_days(self) -> None:
        b, st = _connected(), default_symbol_state()
        tr = Trade(
            trade_id="T47",
            order_id="O147",
            contract=_CID,
            side="SELL",
            offset="OPEN",
            quantity=1,
            price=Decimal("20085"),
            traded_at="2026-12-21T21:10:00+08:00",
        )
        acct = replace(b.get_account(), trades=[tr])
        for d in ("2026-12-22", "2026-12-23"):
            sync_account_trades(st, _CID, acct, trading_day=d)
        self.assertEqual([x["trading_day"] for x in st["fills"]], ["2026-12-22"])

        # Same trade_id on a different trading day stays distinct
        tr2 = replace(tr, traded_at="2026-12-22T21:10:00+08:00")
        sync_account_trades(st, _CID, replace(b.get_account(), trades=[tr2]), trading_day="2026-12-23")
        self.assertEqual([x["trading_day"] for x in st["fills"]], ["2026-12-22", "2026-12-23"])

    def test_batch4_continuation_shares_minute_bar_and_expiry_gate(self) -> None:
        for asynchronous in (True, False):
            with self.subTest(asynchronous=asynchronous):
                trace, st, b = self._morning_continuation(asynchronous=asynchronous)
                self.assertEqual(sum(x.offset == "OPEN" for x in b.submitted_intents), 1, trace)
                self.assertEqual(st.get("consecutive_rejects", 0), 0, trace)
                self.assertEqual(st.get("last_signal_bar"), f"{_DAY} 09:00")

        # Expiry gate applies to continuation_entry at <= 5 days and allows at 6 days
        trace_blk, _, b_blk = self._morning_continuation(asynchronous=True, day="2027-05-12", steps=2)
        self.assertFalse(b_blk.submitted_intents, trace_blk)
        trace_ok, _, b_ok = self._morning_continuation(asynchronous=True, day="2027-05-11", steps=2)
        self.assertEqual(len(b_ok.submitted_intents), 1, trace_ok)


if __name__ == "__main__":
    unittest.main()
