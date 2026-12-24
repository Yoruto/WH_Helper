"""Regression suite covering all 10 review acceptance items (P1-01..P1-06, P2-01..P2-04)."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from decimal import Decimal
import json
import os
from pathlib import Path
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from bridges.mock import MockBridge
from bridges.wh6.bridge import WH6Bridge
from bridges.wh6.executor import ExecutionResult as WH6ExecResult, WH6Executor
from bridges.wh6.guard import WH6ProcessInfo, WH6SafetyError
from bridges.wh6.reader import AccountSnapshot as WH6RawSnapshot
from bridges.wh6.recovery import RecoveryConfig
from contracts import AccountSnapshot, ExecutionResult, Order, OrderStatus
from strategy_core.market.market_data import normalize_ctp_depth
from strategy_core.runtime import (
    MultiSymbolRunner,
    default_symbol_spec,
    resolve_contract_id,
    run_once,
)
from strategy_core.scheduling import (
    SessionWindow,
    TradingCalendar,
    resolve_session_window,
)
from strategy_core.state import default_symbol_state

_BJ = timezone(timedelta(hours=8))


class _FakeFeed:
    def __init__(self, batches: list[list]) -> None:
        self._batches = list(batches)

    def start(self, contracts) -> None:
        return None

    def poll_supervision(self) -> None:
        return None

    def drain_snapshots(self) -> list:
        return self._batches.pop(0) if self._batches else []

    def status(self) -> dict:
        return {"state": "CONNECTED"}

    def close(self) -> None:
        return None


def _make_quote(
    contract_id: str,
    last: float,
    *,
    time_str: str = "14:59:50",
    day: str = "20261215",
    trading_day: str | None = None,
):
    exch, sym = contract_id.split(".", 1)
    return normalize_ctp_depth(
        {
            "InstrumentID": sym,
            "ExchangeID": exch,
            "ActionDay": day,
            "TradingDay": trading_day or day,
            "UpdateTime": time_str,
            "UpdateMillisec": 0,
            "LastPrice": last,
            "BidPrice1": last - 1.0,
            "AskPrice1": last + 1.0,
            "HighestPrice": last + 20.0,
            "LowestPrice": last - 20.0,
            "UpperLimitPrice": last + 500.0,
            "LowerLimitPrice": last - 500.0,
        },
        contract_id=contract_id,
        source_epoch=1,
        recv_seq=1,
        received_mono_ns=time.monotonic_ns(),
        tick_size="1",
    )


def _fake_proc(pid: int) -> WH6ProcessInfo:
    return WH6ProcessInfo(
        pid=pid,
        exe_path=r"D:\wh6模拟版\mytrader_wh.exe",
        main_hwnd=1000 + pid,
        wh6_version="6.7.8",
        masked_account="1234****78",
        caption="文华财经wh6(模拟版) 1234****78",
    )


class ReviewAcceptanceRegressionTests(unittest.TestCase):
    # 1. A 合约断流、B 合约正常推送，A 仍能定时平仓
    def test_01_contract_a_stale_while_contract_b_streams_still_executes_scheduled_close(self) -> None:
        bridge = MockBridge(auto_fill=True)
        bridge.connect()
        bridge.seed_position("CFFEX.IF2701", "LONG", today_qty=1, avg_price="4000")

        # Only contract B receives a tick in this batch; contract A has no tick at all.
        snap_b = _make_quote("SHFE.rb2701", 3500.0, time_str="14:59:50")
        feed = _FakeFeed([[snap_b]])
        symbols = [
            {
                "name": "股指IF",
                "contract_id": "CFFEX.IF2701",
                "tick_size": "0.2",
                "multiplier": "300",
                "open_offset": "20",
                "stop_offset": "10",
                "profit_offset": "30",
                "order_volume": 1,
                "enabled": True,
            },
            {
                "name": "螺纹钢",
                "contract_id": "SHFE.rb2701",
                "tick_size": "1",
                "multiplier": "10",
                "open_offset": "30",
                "stop_offset": "15",
                "profit_offset": "40",
                "order_volume": 1,
                "enabled": True,
            },
        ]
        with tempfile.TemporaryDirectory() as tmp:
            runner = MultiSymbolRunner(
                ctp_front="tcp://127.0.0.1:1",
                symbols=symbols,
                settings={"close_before_seconds": 20, "block_trading_breaks": True},
                bridge=bridge,
                market_feed=feed,
                state_path=Path(tmp) / "state.json",
            )
            # Pre-seed A's position in runner state
            runner.state_by_symbol["CFFEX.IF2701"]["position"] = {
                "direction": "LONG",
                "owned": 1,
                "theory": "4000",
                "stop": "3990",
                "profit": "4030",
            }
            now_bj = datetime(2026, 12, 15, 14, 59, 50, tzinfo=_BJ)
            events = runner.step(now=now_bj)

            ev_by_cid = {ev["contract_id"]: ev for ev in events}
            self.assertIn("SHFE.rb2701", ev_by_cid)
            self.assertIn("CFFEX.IF2701", ev_by_cid)
            self.assertEqual(ev_by_cid["CFFEX.IF2701"]["outcome"]["decision"]["reason"], "SCHEDULED_CLOSE")
            self.assertIsNotNone(ev_by_cid["CFFEX.IF2701"]["exec_result"])
            # Position A should now be closed on the bridge
            pos_a = [p for p in (bridge.get_account().positions or []) if p.contract == "CFFEX.IF2701"]
            self.assertEqual(pos_a, [])

    # 2. 部分成交后撤单失败，不丢失本地委托状态；终态才清除并计入部分成交
    def test_02_partial_fill_cancel_failure_preserves_pending_order_and_only_clears_on_terminal(self) -> None:
        bridge = WH6Bridge(pid=111, dry_run=False, auto_start_watchdog=False)
        bridge._bind_process(_fake_proc(111))

        # Bridge mapping: CANCEL_REQUESTED (not yet canceled) -> non-terminal, filled_quantity propagated
        class _StubExecutor:
            def __init__(self, result: WH6ExecResult) -> None:
                self.pid = 111
                self._result = result

            def cancel_order(
                self,
                order_id: str,
                *,
                dry_run: bool = True,
                before_cancel_boundary=None,
                check_execution_allowed=None,
            ) -> WH6ExecResult:
                del order_id, check_execution_allowed
                if before_cancel_boundary is not None and not dry_run:
                    before_cancel_boundary()
                return self._result

        bridge._executor = _StubExecutor(  # type: ignore[assignment]
            WH6ExecResult(
                ok=False,
                dry_run=False,
                reason="CANCEL_REQUESTED",
                dialog_texts=["确认撤单"],
                reconciled_status="部成",
                filled_quantity=1,
            )
        )
        res_pending = bridge.cancel_order("ORD-99")
        self.assertFalse(res_pending.ok)
        self.assertEqual(res_pending.status, OrderStatus.PARTIAL)
        self.assertEqual(res_pending.raw_details["filled_quantity"], 1)
        self.assertEqual(res_pending.raw_details["cancel_state"], "CANCEL_REQUESTED")

        # Runner receives non-terminal cancel result -> MUST preserve pending_order
        st = default_symbol_state()
        st["pending_order"] = {
            "order_id": "ORD-99",
            "native_id": "ORD-99",
            "client_order_id": "cli-99",
            "effect": "OPEN",
            "direction": "LONG",
            "original_qty": 2,
            "filled_qty": 1,
            "submitted_at": time.time() - 120.0,
            "send_state": "NATIVE_SEEN",
            "broker_state": "ALIVE",
        }
        acct = AccountSnapshot(
            captured_at="2026-12-15T10:00:00+08:00",
            equity=Decimal("1000000"),
            available=Decimal("800000"),
            risk_ratio=Decimal("0.2"),
            positions=[],
            orders=[
                Order(
                    order_id="ORD-99",
                    contract="SHFE.rb2701",
                    side="BUY",
                    offset="OPEN",
                    quantity=2,
                    filled_quantity=1,
                    status=OrderStatus.PARTIAL,
                )
            ],
            trades=[],
        )
        session = SessionWindow(
            trading_day="2026-12-15",
            session_open="2026-12-15T09:00:00+08:00",
            session_close="2026-12-15T15:00:00+08:00",
            is_opening_session=True,
            force_close_at_end=True,
        )
        spec = {
            "contract_id": "SHFE.rb2701",
            "tick_size": "1",
            "multiplier": "10",
            "open_offset": "20",
            "stop_offset": "10",
            "profit_offset": "30",
            "order_volume": 2,
        }
        out, exec_res = run_once(
            state=st,
            snapshot=_make_quote("SHFE.rb2701", 3500.0, time_str="10:00:00"),
            account=acct,
            frame={"wall_time": "2026-12-15T10:00:00+08:00"},
            spec=spec,
            settings={"pending_cancel_seconds": 60, "block_trading_breaks": False},
            bridge=bridge,
            session_open=session.session_open,
            session_close=session.session_close,
            multiplier="10",
            contract_id="SHFE.rb2701",
            session_window=session,
        )
        self.assertEqual(out["decision"]["reason"], "PENDING_TIMEOUT_CANCEL")
        self.assertIsNotNone(exec_res)
        self.assertIsNotNone(st["pending_order"], "Non-terminal cancel must NOT drop pending_order")

        # Now WH6 confirms terminal CANCELED with 1 lot filled -> clears pending_order and records fill
        bridge._executor = _StubExecutor(  # type: ignore[assignment]
            WH6ExecResult(
                ok=True,
                dry_run=False,
                reason="CANCELED",
                dialog_texts=["确认撤单"],
                reconciled_status="部成已撤",
                filled_quantity=1,
            )
        )
        st["pending_order"]["last_cancel_at"] = 0.0
        _, exec_res2 = run_once(
            state=st,
            snapshot=_make_quote("SHFE.rb2701", 3500.0, time_str="10:01:00"),
            account=acct,
            frame={"wall_time": "2026-12-15T10:01:00+08:00"},
            spec=spec,
            settings={"pending_cancel_seconds": 60, "block_trading_breaks": False},
            bridge=bridge,
            session_open=session.session_open,
            session_close=session.session_close,
            multiplier="10",
            contract_id="SHFE.rb2701",
            session_window=session,
        )
        self.assertIsNotNone(exec_res2)
        assert exec_res2 is not None
        self.assertEqual(exec_res2.status, OrderStatus.CANCELED)
        self.assertEqual(exec_res2.raw_details["filled_quantity"], 1)
        self.assertIsNone(st["pending_order"])

    # 3. 文华6进程退出并重新启动，Bridge 正确绑定新 PID 和新 Executor
    def test_03_wh6_relaunch_rebinds_bridge_executor_and_recovery_pid(self) -> None:
        bridge = WH6Bridge(
            pid=1001,
            dry_run=True,
            recovery_config=RecoveryConfig(enabled=True, non_trading_silent=False, retry_cooldown_seconds=0.0),
            auto_start_watchdog=False,
        )
        bridge._bind_process(_fake_proc(1001))
        old_executor = bridge._executor

        # Simulate process crash -> launch returns new PID 2002
        bridge._recovery._verify = lambda _pid: (_ for _ in ()).throw(WH6SafetyError("process exited"))
        bridge._recovery._launch = lambda **_kw: _fake_proc(2002)
        bridge._recovery._verify_account = lambda _pid: True

        outcome = bridge._recovery.recover_step()
        self.assertEqual(outcome, "RECOVERED")
        self.assertEqual(bridge.pid, 2002)
        self.assertEqual(bridge._recovery.pid, 2002)
        self.assertIsNotNone(bridge._process)
        assert bridge._process is not None
        self.assertEqual(bridge._process.pid, 2002)
        self.assertIsNotNone(bridge._executor)
        assert bridge._executor is not None
        self.assertEqual(bridge._executor.pid, 2002)
        self.assertIsNot(bridge._executor, old_executor)

        status = bridge.get_status()
        self.assertTrue(status.connected)
        self.assertTrue(status.ready)

    # 4. 下单线程持有 UI 锁并卡死，Watchdog 能够有效处理且不死锁
    def test_04_watchdog_handles_hung_order_thread_holding_ui_lock_without_deadlock(self) -> None:
        bridge = WH6Bridge(
            pid=3003,
            dry_run=True,
            recovery_config=RecoveryConfig(
                enabled=True,
                operation_timeout_seconds=0.05,
                non_trading_silent=False,
            ),
            auto_start_watchdog=False,
        )
        bridge._bind_process(_fake_proc(3003))
        bridge._watchdog._lock_acquire_timeout = 0.05
        bridge._watchdog._verify = lambda _pid: _fake_proc(3003)
        bridge._watchdog._collect_dialogs = lambda _pid: []

        lock_acquired = threading.Event()
        release_lock = threading.Event()

        def _hung_order_thread() -> None:
            with bridge._ui_lock:
                bridge._watchdog.mark_operation_start("submit_order:SHFE.rb2701")
                lock_acquired.set()
                release_lock.wait(timeout=3.0)
                bridge._watchdog.mark_operation_end()

        t = threading.Thread(target=_hung_order_thread, daemon=True)
        t.start()
        self.assertTrue(lock_acquired.wait(timeout=1.0))
        try:
            time.sleep(0.08)
            t0 = time.monotonic()
            res = bridge._watchdog.probe_once()
            elapsed = time.monotonic() - t0
            self.assertLess(elapsed, 0.5, "Watchdog must not deadlock waiting on WH6_UI_LOCK")
            self.assertEqual(res, "OPERATION_TIMEOUT_RECONCILING")
            self.assertFalse(bridge._recovery.state.healthy)
            self.assertTrue(bridge._recovery.state.reconcile_required)
            self.assertTrue(bridge._recovery.state.in_flight_uncertain)
            self.assertFalse(bridge.get_status().ready)
        finally:
            release_lock.set()
            t.join(timeout=2.0)

    # 5. 连续三个交易日运行，夜盘参考数据正确更新，拒单计数重置
    def test_05_three_trading_days_night_reference_rolls_over_and_resets_rejects(self) -> None:
        bridge = MockBridge(auto_fill=True)
        bridge.connect()
        st = default_symbol_state()
        spec = {
            "contract_id": "SHFE.rb2701",
            "tick_size": "1",
            "multiplier": "10",
            "open_offset": "500",
            "stop_offset": "100",
            "profit_offset": "200",
            "order_volume": 1,
        }
        settings = {"block_trading_breaks": False}

        def _step(wall_iso: str, price: float, session: SessionWindow) -> None:
            dt = datetime.fromisoformat(wall_iso)
            q = _make_quote(
                "SHFE.rb2701",
                price,
                time_str=dt.strftime("%H:%M:%S"),
                day=dt.strftime("%Y%m%d"),
                trading_day=session.trading_day.replace("-", ""),
            )
            run_once(
                state=st,
                snapshot=q,
                account=bridge.get_account(),
                frame={"wall_time": wall_iso},
                spec=spec,
                settings=settings,
                bridge=bridge,
                session_open=session.session_open,
                session_close=session.session_close,
                multiplier="10",
                contract_id="SHFE.rb2701",
                session_window=session,
            )

        # Day 1 night -> trading_day 2026-12-16
        d1_night = SessionWindow("2026-12-16", "2026-12-15T21:00:00+08:00", "2026-12-15T23:00:00+08:00", True, False)
        _step("2026-12-15T21:10:00+08:00", 3500.0, d1_night)
        st["consecutive_rejects"] = 3
        st["reject_cooldown_until"] = time.time() + 300
        self.assertEqual(Decimal(st["night_reference"]["last"]), Decimal("3500"))
        self.assertEqual(st["night_reference"]["trading_day"], "2026-12-16")
        self.assertFalse(st["night_reference"]["complete"])

        # Day 2 day -> trading_day 2026-12-16 marks night_reference complete
        d2_day = SessionWindow("2026-12-16", "2026-12-16T09:00:00+08:00", "2026-12-16T15:00:00+08:00", True, True)
        _step("2026-12-16T09:05:00+08:00", 3510.0, d2_day)
        self.assertTrue(st["night_reference"]["complete"])

        # Day 2 night -> trading_day 2026-12-17 MUST replace stale Day 1 night_reference and reset rejects
        d2_night = SessionWindow("2026-12-17", "2026-12-16T21:00:00+08:00", "2026-12-16T23:00:00+08:00", True, False)
        _step("2026-12-16T21:10:00+08:00", 3620.0, d2_night)
        self.assertEqual(st["consecutive_rejects"], 0)
        self.assertIsNone(st["reject_cooldown_until"])
        self.assertEqual(st["night_reference"]["trading_day"], "2026-12-17")
        self.assertEqual(Decimal(st["night_reference"]["last"]), Decimal("3620"))
        self.assertFalse(st["night_reference"]["complete"])

        # Day 3 day -> uses Day 2 night_reference (3620), not Day 1 (3500)
        d3_day = SessionWindow("2026-12-17", "2026-12-17T09:00:00+08:00", "2026-12-17T15:00:00+08:00", True, True)
        _step("2026-12-17T09:05:00+08:00", 3625.0, d3_day)
        self.assertEqual(st["night_reference"]["trading_day"], "2026-12-17")
        self.assertEqual(Decimal(st["night_reference"]["last"]), Decimal("3620"))
        self.assertTrue(st["night_reference"]["complete"])

    # 6. 周五夜盘、节假日和跨午夜交易日及权威日历休市拦截测试
    def test_06_friday_night_holidays_midnight_and_calendar_break_resolution(self) -> None:
        # 2026-12-18 is Friday; Friday night 21:30 -> Monday 2026-12-21
        fri_night = datetime(2026, 12, 18, 21, 30, tzinfo=_BJ)
        s_fri = resolve_session_window("SHFE.au2702", fri_night)
        self.assertEqual(s_fri.trading_day, "2026-12-21")
        self.assertTrue(s_fri.session_close.startswith("2026-12-19T02:30:00"))

        # Post-midnight Saturday 01:30 still belongs to Monday 2026-12-21
        sat_early = datetime(2026, 12, 19, 1, 30, tzinfo=_BJ)
        s_sat = resolve_session_window("SHFE.au2702", sat_early)
        self.assertEqual(s_sat.trading_day, "2026-12-21")

        # Holiday on Monday 2026-12-21 -> skips to Tuesday 2026-12-22
        s_hol = resolve_session_window("SHFE.au2702", fri_night, holidays={"2026-12-21"})
        self.assertEqual(s_hol.trading_day, "2026-12-22")

        # Authoritative TradingCalendar returns is_break=True during intraday break (12:00 BJ)
        cal = TradingCalendar.from_record(
            {
                "schema_version": "TRADING_CALENDAR/1",
                "calendar_id": "test-cal",
                "calendar_version": "v1",
                "complete": True,
                "coverage_from_utc": "2026-12-15T00:00:00Z",
                "coverage_to_utc": "2026-12-16T00:00:00Z",
                "contracts": [
                    {
                        "contract_id": "SHFE.rb2701",
                        "sessions": [
                            {
                                "session_id": "s1",
                                "trading_day": "2026-12-15",
                                "open_utc": "2026-12-15T01:00:00Z",
                                "close_utc": "2026-12-15T03:30:00Z",
                                "is_opening_session": True,
                                "force_close_at_end": False,
                            },
                            {
                                "session_id": "s2",
                                "trading_day": "2026-12-15",
                                "open_utc": "2026-12-15T05:30:00Z",
                                "close_utc": "2026-12-15T07:00:00Z",
                                "is_opening_session": False,
                                "force_close_at_end": True,
                            },
                        ],
                    }
                ],
            }
        )
        noon_bj = datetime(2026, 12, 15, 12, 0, tzinfo=_BJ)
        s_break = resolve_session_window("SHFE.rb2701", noon_bj, calendar=cal)
        self.assertTrue(s_break.from_calendar)
        self.assertTrue(s_break.is_break)

        # Runner respects calendar break and blocks trading
        bridge = MockBridge(auto_fill=True)
        bridge.connect()
        out, exec_res = run_once(
            state=default_symbol_state(),
            snapshot=_make_quote("SHFE.rb2701", 3500.0, time_str="12:00:00"),
            account=bridge.get_account(),
            frame={"wall_time": noon_bj.isoformat()},
            spec={
                "contract_id": "SHFE.rb2701",
                "tick_size": "1",
                "multiplier": "10",
                "open_offset": "10",
                "stop_offset": "5",
                "profit_offset": "20",
                "order_volume": 1,
            },
            settings={"block_trading_breaks": True},
            bridge=bridge,
            calendar=cal,
            contract_id="SHFE.rb2701",
        )
        self.assertEqual(out["decision"]["reason"], "TRADING_BREAK")
        self.assertIsNone(exec_res)

    # 7. 合约输入框正确，但交易面板未切换时拒绝操作
    def test_07_set_contract_rejects_when_edit_matches_but_panel_not_switched(self) -> None:
        executor = WH6Executor(pid=1234)
        stale_snap = WH6RawSnapshot(
            captured_at="2026-12-15T10:00:00+08:00",
            process=_fake_proc(1234),
            account_hwnd=2000,
            account_window_minimized=False,
            current_contract="rb2701",
            funds={},
            positions=[],
            orders=[],
            trades=[],
        )
        # Edit box shows "au2702", but panel current_contract stays "rb2701" (or None)
        with (
            patch("bridges.wh6.executor.read_account_snapshot", return_value=stale_snap),
            patch("bridges.wh6.executor._find_child_by_aid", return_value=9999),
            patch("bridges.wh6.executor.ensure_english_ime"),
            patch("bridges.wh6.executor._set_text_fast", return_value="UIA_VALUE"),
            patch("bridges.wh6.executor._read_control_text", return_value="au2702"),
            patch("bridges.wh6.executor.time.sleep"),
            patch(
                "bridges.wh6.executor.time.monotonic",
                side_effect=[0.0, 0.5, 3.0],
            ),
        ):
            with self.assertRaises(WH6SafetyError) as ctx:
                executor.set_contract(1234, 2000, "au2702")
            self.assertIn("合约切换校验失败", str(ctx.exception))
            self.assertIn("面板='rb2701'", str(ctx.exception))

    # 8. 单源默认参数一致性校验（与全功能 OnlineTrader 对照互补）
    def test_08_default_symbol_spec_single_source_of_truth(self) -> None:
        defaults = default_symbol_spec()
        self.assertEqual(defaults["half_close_ratio"], "0.5")
        self.assertEqual(defaults["order_volume"], 0)
        self.assertEqual(defaults["hysteresis_points"], "0")

    # 9. 运行中修改全局参数，不出现中间空配置状态
    def test_09_concurrent_trade_settings_update_never_exposes_empty_intermediate_state(self) -> None:
        bridge = MockBridge(auto_fill=True)
        bridge.connect()
        with tempfile.TemporaryDirectory() as tmp:
            runner = MultiSymbolRunner(
                ctp_front="tcp://127.0.0.1:1",
                symbols=[
                    {
                        "name": "螺纹钢",
                        "contract_id": "SHFE.rb2701",
                        "tick_size": "1",
                        "multiplier": "10",
                        "open_offset": "20",
                        "stop_offset": "10",
                        "profit_offset": "30",
                        "order_volume": 1,
                    }
                ],
                settings={"close_before_seconds": 20, "max_daily_orders": 100},
                bridge=bridge,
                market_feed=_FakeFeed([]),
                state_path=Path(tmp) / "state.json",
            )
            saw_missing_key = False
            stop_evt = threading.Event()

            def _writer() -> None:
                for i in range(200):
                    runner.update_settings({"close_before_seconds": 20 + (i % 10), "max_daily_orders": 100 + i})
                stop_evt.set()

            def _reader() -> None:
                nonlocal saw_missing_key
                while not stop_evt.is_set():
                    runner._consume_pending_settings()
                    snap = runner.settings
                    if "close_before_seconds" not in snap or "max_daily_orders" not in snap:
                        saw_missing_key = True

            t_w = threading.Thread(target=_writer)
            t_r = threading.Thread(target=_reader)
            t_w.start()
            t_r.start()
            t_w.join(timeout=3.0)
            t_r.join(timeout=3.0)
            self.assertFalse(saw_missing_key, "Runner observed partial/empty settings snapshot")
            runner._consume_pending_settings()
            self.assertEqual(runner.settings["max_daily_orders"], 299)

    # 10. 工作台关闭时正确结束 Worker 和 Watchdog，且热更新/默认参数一致
    def test_10_workbench_close_stops_worker_and_watchdog_and_unified_defaults(self) -> None:
        os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
        try:
            from PySide6.QtWidgets import QApplication
            from workbench import StrategyWorkbench
        except ImportError:
            self.skipTest("PySide6 is not installed")
            return

        from contracts import load_app_config

        app = QApplication.instance() or QApplication([])
        base_cfg = load_app_config(Path(__file__).resolve().parents[1] / "config" / "runtime.json").config

        class _TrackedBridge(MockBridge):
            def __init__(self) -> None:
                super().__init__(auto_fill=True)
                self.disconnected = False
                self.watchdog_stopped = False

            def disconnect(self) -> None:
                self.disconnected = True
                super().disconnect()

            def stop_watchdog(self) -> None:
                self.watchdog_stopped = True

        with tempfile.TemporaryDirectory() as tmp:
            tmp_cfg = Path(tmp) / "symbols_sim.json"
            tmp_cfg.write_text(json.dumps(base_cfg, ensure_ascii=False), encoding="utf-8")
            bridge = _TrackedBridge()
            win = StrategyWorkbench(config_path=tmp_cfg, bridge=bridge, auto_refresh_ms=0)

            # Verify duplicate contract already in default symbols is rejected
            existing_cid = resolve_contract_id(win.config["symbols"][0])
            self.assertFalse(
                win.add_symbol(
                    {
                        "name": "重复",
                        "contract_id": existing_cid,
                        "tick_size": "1",
                        "multiplier": "15",
                        "open_offset": "20",
                        "stop_offset": "10",
                        "profit_offset": "30",
                    }
                )
            )
            # Verify add_symbol uses single-source defaults (half_close_ratio=0.5, order_volume=0)
            self.assertTrue(
                win.add_symbol(
                    {
                        "name": "塑料",
                        "contract_id": "DCE.l2701",
                        "tick_size": "1",
                        "multiplier": "5",
                        "open_offset": "20",
                        "stop_offset": "10",
                        "profit_offset": "30",
                    }
                )
            )
            added = next(s for s in win.config["symbols"] if resolve_contract_id(s) == "DCE.l2701")
            self.assertEqual(added["half_close_ratio"], "0.5")
            self.assertEqual(added["order_volume"], 0)

            # Verify _on_trade_params_saved replaces dict reference atomically (no in-place clear)
            old_trade_ref = win.config["trade"]
            win._on_trade_params_saved({"close_before_seconds": 35, "max_daily_orders": 50})
            self.assertIsNot(win.config["trade"], old_trade_ref)
            self.assertEqual(win.config["trade"]["close_before_seconds"], 35)

            # Case A: worker fails to exit in time -> do NOT disconnect bridge abruptly, stop watchdog instead
            class _StuckWorker:
                def __init__(self) -> None:
                    self.stop_requested = False

                def isRunning(self) -> bool:
                    return True

                def request_stop(self) -> None:
                    self.stop_requested = True

                def wait(self, _ms: int) -> bool:
                    return False

            stuck = _StuckWorker()
            win._worker = stuck  # type: ignore[assignment]
            win.close()
            app.processEvents()
            self.assertTrue(stuck.stop_requested)
            self.assertFalse(bridge.disconnected)
            self.assertTrue(bridge.watchdog_stopped)

            # Case B: clean worker exit -> bridge.disconnect() IS called
            bridge2 = _TrackedBridge()
            win2 = StrategyWorkbench(config_path=tmp_cfg, bridge=bridge2, auto_refresh_ms=0)

            class _CleanWorker:
                def __init__(self) -> None:
                    self.running = True

                def isRunning(self) -> bool:
                    return self.running

                def request_stop(self) -> None:
                    self.running = False

                def wait(self, _ms: int) -> bool:
                    return True

            win2._worker = _CleanWorker()  # type: ignore[assignment]
            win2.close()
            app.processEvents()
            self.assertTrue(bridge2.disconnected)


if __name__ == "__main__":
    unittest.main()
