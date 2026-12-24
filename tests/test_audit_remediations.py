"""Targeted regression tests for independent code audit remediations (A + approved B + C)."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from decimal import Decimal
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import MagicMock, patch
import zipfile

from bridges.mock import MockBridge
from bridges.wh6.bridge import WH6Bridge, normalize_wh6_orders, normalize_wh6_trades
from bridges.wh6.confirm_parser import verify_cancel_confirm_dialog
from bridges.wh6.executor import WH6Executor, _is_clear_local_pre_send_reject
from bridges.wh6.guard import WH6ProcessInfo, WH6SafetyError
from bridges.wh6.reader import AccountSnapshot as WH6RawSnapshot
from bridges.wh6.recovery import RecoveryConfig, WH6RecoveryManager, is_china_futures_trading_time
from bridges.wh6.ui_tree import DialogObservation, PopupCategory, PopupGuard, load_ui_map
from contracts import (
    AccountSnapshot,
    ExecutionResult,
    Order,
    OrderStatus,
    Position,
)
from strategy_core.market.ctp_market import CtpFeedConfig, SubprocessCtpMarketClient, _IPC_PROTOCOL_VERSION
from strategy_core.market.ctp_worker import OpenCtpMdDriver
from strategy_core.market.market_data import derive_ctp_source_time_utc, normalize_ctp_depth
from strategy_core.runtime.context_helpers import evaluate_quote_admissibility
from strategy_core.runtime.order_dispatch import _URGENT_CLOSE_REASONS, _dispatch_close
from strategy_core.runtime.runner import MultiSymbolRunner, run_once
from strategy_core.state import (
    OPEN_2410_ALIGNMENT_GRACE_SECONDS,
    default_symbol_state,
    ensure_or_tighten_close_plan,
    plan_effective_remaining,
    reconcile_symbol_state,
)
from workbench.services.config_service import WorkbenchConfigService
from workbench.services.diagnostics_bundle import export_diagnostics_bundle
from workbench.services.symbol_io import SymbolIoError, _parse_bool

_BJ = timezone(timedelta(hours=8))
_REPO_ROOT = Path(__file__).resolve().parents[1]


def _fake_proc(pid: int = 5001, acct: str = "131*****959") -> WH6ProcessInfo:
    return WH6ProcessInfo(
        pid=pid,
        exe_path=r"C:\WH6\mytrader_wh.exe",
        main_hwnd=1001,
        wh6_version="6.8.964",
        masked_account=acct,
        caption=f"文华财经 WH6 Ver6.8.964 模拟 {acct}",
    )


class StrategyCoreAuditRemediationTests(unittest.TestCase):
    def test_c1_close_plan_preserves_open_expected_qty_when_2410_unaligned(self) -> None:
        st = default_symbol_state()
        st["position_cycle_id"] = "cyc-c1"
        st["position"] = {
            "direction": "LONG",
            "actual_qty": 5,
            "target_max_qty": 10,
            "owned": 5,
            "open_expected_qty": 10,
            "open_aligned_in_2410": False,
            "open_filled_at": 1000.0,
            "theory": 3500.0,
            "stop": 30.0,
            "profit": 40.0,
            "peak": 0.0,
            "protected": False,
            "half_stage": 0,
            "exit_target": None,
        }

        plan = ensure_or_tighten_close_plan(
            st,
            direction="LONG",
            target_qty=0,
            reason="STOP_LOSS",
            observed_pos_qty=5,
            cycle_id="cyc-c1",
        )
        self.assertEqual(plan["base_qty"], 10)
        self.assertEqual(plan["ceiling_qty"], 10)
        self.assertEqual(plan_effective_remaining(plan), 10)

        # Dispatch close for the currently visible 5 lots: child dispatch_pos_qty must stay None while unaligned
        # so plan_effective_remaining does NOT collapse to 0 when the first 5 lots fill.
        bridge = MockBridge(equity=Decimal("1000000"))
        bridge.connect()
        snap = AccountSnapshot(
            captured_at="2026-12-23T10:05:00+08:00",
            equity=Decimal("1000000"),
            available=Decimal("900000"),
            risk_ratio=Decimal("0.1"),
            positions=[
                Position(
                    contract="SHFE.rb2705",
                    direction="LONG",
                    today_qty=5,
                    yesterday_qty=0,
                    total_qty=5,
                    available_qty=5,
                    today_available_qty=5,
                )
            ],
            orders=[],
            trades=[],
            extra={"positions_complete": True, "orders_complete": True, "trades_complete": True},
        )
        tick = {
            "last": 3460.0,
            "bid1": 3460.0,
            "ask1": 3461.0,
            "upper_limit": 3700.0,
            "lower_limit": 3200.0,
            "tick_size": 1.0,
        }
        intents, res = _dispatch_close(
            state=st,
            contract_id="SHFE.rb2705",
            direction="LONG",
            close_lots=5,
            max_new_lots=5,
            plan_id=plan["plan_id"],
            trading_day="2026-12-23",
            account=snap,
            tick=tick,
            bridge=bridge,
            urgent=True,
            now_ts=1002.0,
        )
        self.assertEqual(len(intents), 1)
        self.assertIsNotNone(res)
        child = next(iter(plan["child_orders"].values()))
        self.assertIsNone(child.get("dispatch_pos_qty"))
        # Remaining 5 lots must still be demanded after first 5 lots fill
        self.assertEqual(plan_effective_remaining(plan), 5)
        self.assertEqual(plan["status"], "ACTIVE")

    def test_h1_absent_2410_row_honors_open_alignment_grace_window(self) -> None:
        st = default_symbol_state()
        st["trading_day"] = "2026-12-23"
        st["position"] = {
            "direction": "LONG",
            "actual_qty": 3,
            "target_max_qty": 3,
            "owned": 3,
            "open_expected_qty": 3,
            "open_aligned_in_2410": False,
            "open_filled_at": 1000.0,
            "theory": 3500.0,
            "stop": 30.0,
            "profit": 40.0,
            "peak": 0.0,
            "protected": False,
            "half_stage": 0,
            "exit_target": None,
        }

        for idx, (ts, mono) in enumerate(((1002.0, 10.0), (1004.0, 12.0), (1006.0, 14.0)), start=1):
            snap = AccountSnapshot(
                captured_at=f"2026-12-23T10:00:0{idx}+08:00",
                equity=Decimal("100000"),
                available=Decimal("90000"),
                risk_ratio=Decimal("0.1"),
                positions=[],
                orders=[],
                trades=[],
                extra={
                    "positions_complete": True,
                    "orders_complete": True,
                    "trades_complete": True,
                    "captured_mono": mono,
                },
            )
            warns = reconcile_symbol_state(st, "SHFE.rb2705", snap, trading_day="2026-12-23", now_ts=ts)
            self.assertIsNotNone(st["position"], f"position wiped prematurely on tick {idx}: {warns}")
            self.assertEqual(st.get("pos_absent_confirm_count", 0), 0)
            self.assertTrue(any(w.startswith("OPEN_POS_2410_LAG:absent:") for w in warns))

        # After grace window expires (> 15s), two independent empty snapshots confirm drift normally.
        after_grace = 1000.0 + OPEN_2410_ALIGNMENT_GRACE_SECONDS + 2.0
        for mono in (30.0, 32.0):
            snap = AccountSnapshot(
                captured_at="2026-12-23T10:00:20+08:00",
                equity=Decimal("100000"),
                available=Decimal("90000"),
                risk_ratio=Decimal("0.1"),
                positions=[],
                orders=[],
                trades=[],
                extra={
                    "positions_complete": True,
                    "orders_complete": True,
                    "trades_complete": True,
                    "captured_mono": mono,
                },
            )
            reconcile_symbol_state(st, "SHFE.rb2705", snap, trading_day="2026-12-23", now_ts=after_grace)
        self.assertIsNone(st["position"])

    def test_h3_cancel_response_additional_open_fills_booked_and_target_max_synced(self) -> None:
        class _CancelExtraFillBridge(MockBridge):
            def cancel_order(self, order_id: str, **kwargs) -> ExecutionResult:  # type: ignore[override]
                return ExecutionResult(
                    ok=True,
                    status=OrderStatus.CANCELED,
                    reason="CANCELED",
                    order_id=order_id,
                    contract="SHFE.rb2705",
                    raw_details={"filled_quantity": 7},
                )

        bridge = _CancelExtraFillBridge(equity=Decimal("1000000"))
        bridge.connect()
        wall_dt = datetime(2026, 12, 23, 10, 5, 0, tzinfo=_BJ)
        st = default_symbol_state()
        st["trading_day"] = "2026-12-23"
        st["fills"] = [
            {
                "trade_key": "ord-OID-H3",
                "order_id": "OID-H3",
                "contract_id": "SHFE.rb2705",
                "direction": "LONG",
                "effect": "OPEN",
                "side": "BUY",
                "offset": "OPEN",
                "quantity": 3,
                "trading_day": "2026-12-23",
            }
        ]
        st["position"] = {
            "direction": "LONG",
            "actual_qty": 3,
            "target_max_qty": 3,
            "owned": 3,
            "theory": 3500.0,
            "stop": 30.0,
            "profit": 40.0,
            "peak": 0.0,
            "protected": False,
            "half_stage": 0,
            "exit_target": None,
        }
        st["pending_order"] = {
            "client_order_id": "CID-H3",
            "order_id": "OID-H3",
            "native_id": "OID-H3",
            "contract": "SHFE.rb2705",
            "effect": "OPEN",
            "direction": "LONG",
            "side": "BUY",
            "offset": "OPEN",
            "original_qty": 10,
            "quantity": 10,
            "filled_qty": 3,
            "applied_fill_qty": 3,
            "status": "PARTIAL",
            "send_state": "NATIVE_SEEN",
            "broker_state": "PARTIAL",
            "trading_day": "2026-12-23",
            "submitted_at": (wall_dt - timedelta(seconds=60)).timestamp(),
        }
        snap_acct = AccountSnapshot(
            captured_at=wall_dt.isoformat(),
            equity=Decimal("1000000"),
            available=Decimal("900000"),
            risk_ratio=Decimal("0.1"),
            positions=[
                Position(
                    contract="SHFE.rb2705",
                    direction="LONG",
                    today_qty=3,
                    yesterday_qty=0,
                    total_qty=3,
                    available_qty=3,
                    today_available_qty=3,
                )
            ],
            orders=[
                Order(
                    order_id="OID-H3",
                    contract="SHFE.rb2705",
                    side="BUY",
                    offset="OPEN",
                    quantity=10,
                    filled_quantity=3,
                    status=OrderStatus.PARTIAL,
                    cancelable_quantity=7,
                )
            ],
            trades=[],
            extra={"positions_complete": True, "orders_complete": True, "trades_complete": True},
        )
        quote = normalize_ctp_depth(
            {
                "InstrumentID": "rb2705",
                "ExchangeID": "SHFE",
                "ActionDay": "20261223",
                "TradingDay": "20261223",
                "UpdateTime": "10:05:00",
                "UpdateMillisec": 0,
                "LastPrice": 3500.0,
                "OpenPrice": 3500.0,
                "HighestPrice": 3510.0,
                "LowestPrice": 3490.0,
                "BidPrice1": 3500.0,
                "AskPrice1": 3501.0,
                "UpperLimitPrice": 3700.0,
                "LowerLimitPrice": 3200.0,
            },
            contract_id="SHFE.rb2705",
            source_epoch=1,
            recv_seq=1,
            received_mono_ns=1_000,
        )
        spec = {
            "contract_id": "SHFE.rb2705",
            "wh6_code": "rb2705",
            "tick_size": "1",
            "multiplier": "10",
            "open_offset": "50",
            "stop_offset": "30",
            "profit_offset": "40",
            "order_volume": 10,
        }
        settings = {"pending_timeout_seconds": 30, "close_before_seconds": 20}
        run_once(
            state=st,
            spec=spec,
            settings=settings,
            snapshot=quote,
            account=snap_acct,
            frame={"wall_time": wall_dt.isoformat()},
            bridge=bridge,
            clock=lambda: wall_dt,
        )
        self.assertIsNone(st["pending_order"])
        self.assertEqual(sum(int(f["quantity"]) for f in st["fills"]), 7)
        self.assertEqual(st["position"]["target_max_qty"], 7)
        self.assertIs(st["position"]["open_aligned_in_2410"], False)

    def test_h4_dce_night_action_day_equals_trading_day_derived_and_stale_rejected(self) -> None:
        # 1) Weekday night 21:05 with DCE ActionDay == TradingDay (next day)
        utc_weekday = derive_ctp_source_time_utc("20261224", "20261224", "21:05:00", 0)
        self.assertEqual(utc_weekday, "2026-12-23T13:05:00Z")
        snap_dce = normalize_ctp_depth(
            {
                "InstrumentID": "y2705",
                "ExchangeID": "DCE",
                "ActionDay": "20261224",
                "TradingDay": "20261224",
                "UpdateTime": "21:05:00",
                "UpdateMillisec": 0,
                "LastPrice": 7800.0,
                "OpenPrice": 7790.0,
                "HighestPrice": 7810.0,
                "LowestPrice": 7780.0,
                "BidPrice1": 7800.0,
                "AskPrice1": 7802.0,
                "UpperLimitPrice": 8200.0,
                "LowerLimitPrice": 7300.0,
            },
            contract_id="DCE.y2705",
            source_epoch=1,
            recv_seq=1,
            received_mono_ns=1_000,
        )
        ok, reason = evaluate_quote_admissibility(
            snap_dce,
            session_trading_day="2026-12-24",
            now_dt=datetime(2026, 12, 23, 21, 5, 1, tzinfo=_BJ),
            max_quote_age_seconds=5.0,
            contract_id="DCE.y2705",
        )
        self.assertTrue(ok, reason)

        # 2) Friday night 21:05 & Saturday 01:05 with ActionDay == Monday TradingDay
        self.assertEqual(derive_ctp_source_time_utc("20261228", "20261228", "21:05:00", 0), "2026-12-25T13:05:00Z")
        self.assertEqual(derive_ctp_source_time_utc("20261228", "20261228", "01:05:00", 0), "2026-12-25T17:05:00Z")

        # 3) Stale yesterday night tick (ActionDay=20261222 != TradingDay=20261224) must STILL be rejected
        snap_stale = normalize_ctp_depth(
            {
                "InstrumentID": "y2705",
                "ExchangeID": "DCE",
                "ActionDay": "20261222",
                "TradingDay": "20261224",
                "UpdateTime": "21:05:00",
                "UpdateMillisec": 0,
                "LastPrice": 7800.0,
            },
            contract_id="DCE.y2705",
            source_epoch=1,
            recv_seq=2,
            received_mono_ns=2_000,
        )
        ok_stale, reason_stale = evaluate_quote_admissibility(
            snap_stale,
            session_trading_day="2026-12-24",
            now_dt=datetime(2026, 12, 23, 21, 5, 1, tzinfo=_BJ),
            max_quote_age_seconds=5.0,
            contract_id="DCE.y2705",
        )
        self.assertFalse(ok_stale)
        self.assertEqual(reason_stale, "QUOTE_TRADING_DAY_MISMATCH")

        # 4) MultiSymbolRunner rate-limited warning on rejected quote
        with tempfile.TemporaryDirectory() as tmp:
            bridge = MockBridge(equity=Decimal("1000000"))
            bridge.connect()
            feed = MagicMock()
            feed.drain_snapshots.return_value = [snap_stale]
            runner = MultiSymbolRunner(
                symbols=[
                    {
                        "contract_id": "DCE.y2705",
                        "wh6_code": "y2705",
                        "tick_size": "2",
                        "multiplier": "10",
                        "open_offset": "54",
                        "stop_offset": "11",
                        "profit_offset": "49",
                        "order_volume": 1,
                    }
                ],
                settings={"max_quote_age_seconds": 5.0},
                bridge=bridge,
                market_feed=feed,
                state_path=Path(tmp) / "state.json",
                clock=lambda: datetime(2026, 12, 23, 21, 5, 1, tzinfo=_BJ),
            )
            with self.assertLogs("wh_helper.strategy_runner", level="WARNING") as cm:
                runner.step()
            self.assertTrue(any("QUOTE_TRADING_DAY_MISMATCH" in line for line in cm.output))

    def test_m1_protected_floor_is_urgent_close_reason(self) -> None:
        self.assertIn("PROTECTED_FLOOR", _URGENT_CLOSE_REASONS)

    def test_m5_ctp_login_failed_schedules_reconnect_and_batch_sub_clears(self) -> None:
        now_ns = [1_000_000_000]
        client = SubprocessCtpMarketClient(
            CtpFeedConfig(front_url="tcp://127.0.0.1:1", reconnect_backoff_seconds=(1.0, 2.0)),
            boot_id="boot-m5",
            clock_mono_ns=lambda: now_ns[0],
        )
        client._worker_epoch = 1
        client._contracts = {"DCE.y2705"}
        login_fail_line = json.dumps(
            {
                "protocol": _IPC_PROTOCOL_VERSION,
                "kind": "STATE",
                "boot_id": client.boot_id,
                "worker_epoch": 1,
                "state": "DEGRADED",
                "reason": "CTP_MD_LOGIN_FAILED:7:CTP:还没有初始化",
            }
        )
        client._handle_worker_line(login_fail_line, epoch=1)
        self.assertEqual(client.status()["state"], "RECONNECTING")
        self.assertIsNotNone(client._next_reconnect_mono_ns)

        # Batch sub failure (empty InstrumentID) sets _batch_sub_failed and clears to READY on valid quote
        client._state = "WAITING_FIRST_QUOTE"
        sub_fail_line = json.dumps(
            {
                "protocol": _IPC_PROTOCOL_VERSION,
                "kind": "STATE",
                "boot_id": client.boot_id,
                "worker_epoch": 1,
                "state": "DEGRADED",
                "reason": "CTP_MD_SUB_FAILED:99:temporary busy",
            }
        )
        client._handle_worker_line(sub_fail_line, epoch=1)
        self.assertTrue(client._batch_sub_failed)
        quote_line = json.dumps(
            {
                "protocol": _IPC_PROTOCOL_VERSION,
                "kind": "QUOTE",
                "boot_id": client.boot_id,
                "worker_epoch": 1,
                "contract_id": "DCE.y2705",
                "source_time_utc": "2026-12-23T02:00:00Z",
                "raw": {
                    "InstrumentID": "y2705",
                    "ActionDay": "20261223",
                    "TradingDay": "20261223",
                    "UpdateTime": "10:00:00",
                    "UpdateMillisec": 0,
                    "LastPrice": 7800.0,
                },
            }
        )
        client._handle_worker_line(quote_line, epoch=1)
        self.assertEqual(client.status()["state"], "READY")
        self.assertFalse(client._batch_sub_failed)

        # Worker clears _subscribed_insts on empty InstrumentID sub failure
        emitted: list[dict] = []
        worker = OpenCtpMdDriver(
            mdapi_module=object(),
            boot_id="b",
            worker_epoch=1,
            front_url="tcp://127.0.0.1:1",
            broker_id="9999",
            emit_fn=emitted.append,
        )
        try:
            worker._subscribed_insts = {"y2705", "p2705"}
            worker._on_rsp_sub_market_data(None, type("Rsp", (), {"ErrorID": 99, "ErrorMsg": "busy"})())
            self.assertEqual(worker._subscribed_insts, set())
        finally:
            worker.close()


class WH6BridgeAuditRemediationTests(unittest.TestCase):
    def test_h5_cancel_dialog_mismatch_active_order_returns_definitely_not_sent(self) -> None:
        executor = WH6Executor(pid=5001)
        target_row = {"合同号": "ORD-H5", "合约": "rb2705", "状态": "已报", "已成交": "0"}
        snap_before = WH6RawSnapshot(
            captured_at="2026-12-23T10:00:00+08:00",
            process=_fake_proc(),
            account_hwnd=2001,
            account_window_minimized=False,
            current_contract="rb2705",
            funds={},
            positions=[],
            orders=[target_row],
            trades=[],
            positions_complete=True,
            orders_complete=True,
            trades_complete=True,
        )
        fake_dlg = DialogObservation(
            hwnd=9991,
            title="平仓确认",
            class_name="#32770",
            body_texts=("rb2705, 3520, 卖, 平, 1手",),
            buttons={"确定": 901, "取消": 902},
        )
        with (
            patch.object(executor, "_prepare", return_value=(5001, 2001, snap_before)),
            patch("bridges.wh6.executor.read_account_snapshot", return_value=snap_before),
            patch("bridges.wh6.executor._select_list_row", return_value=True),
            patch("bridges.wh6.executor._read_selected_list_row", return_value=target_row),
            patch("bridges.wh6.executor._find_child_by_aid", return_value=3521),
            patch("bridges.wh6.executor._foreground_belongs_to_pid", return_value=True),
            patch("bridges.wh6.executor._click_hwnd"),
            patch("bridges.wh6.executor.collect_dialogs", return_value=[fake_dlg]),
            patch.object(
                executor,
                "_read_and_verify_cancel_confirm_dialog",
                return_value=(
                    ["平仓确认", "rb2705, 3520, 卖, 平, 1手"],
                    {"确定": 901, "取消": 902},
                    False,
                    "CANCEL_DIALOG_WRONG_TITLE:平仓确认",
                ),
            ),
            patch("bridges.wh6.executor.win32gui.IsWindow", return_value=False),
        ):
            res = executor._cancel_order_locked("ORD-H5", dry_run=False)
        self.assertFalse(res.ok)
        self.assertTrue(res.definitely_not_sent)
        self.assertIn("CANCEL_DIALOG_MISMATCH", res.reason)

    def test_h6_verify_cancel_confirm_dialog_rejects_close_and_modify_dialogs(self) -> None:
        ok_close, reason_close = verify_cancel_confirm_dialog(
            ["平仓确认", "rb2605, 3520, 卖, 平, 1手", "确定", "取消"],
            "ORD-100",
        )
        self.assertFalse(ok_close)
        self.assertIn("WRONG_TITLE", reason_close)

        ok_mod, reason_mod = verify_cancel_confirm_dialog(["改单确认", "是否改价", "确定", "取消"], "ORD-100")
        self.assertFalse(ok_mod)
        self.assertIn("WRONG_TITLE", reason_mod)

        ok_plain_close, reason_plain = verify_cancel_confirm_dialog(
            ["操作确认", "rb2605, 3520, 卖, 平, 1手", "确定", "取消"],
            "ORD-100",
        )
        self.assertFalse(ok_plain_close)
        self.assertEqual(reason_plain, "CANCEL_DIALOG_IS_CLOSE_ORDER")

        ok_valid, reason_valid = verify_cancel_confirm_dialog(
            ["撤单确认", "确定要撤销选中委托吗？", "确定", "取消"],
            "ORD-100",
        )
        self.assertTrue(ok_valid, reason_valid)

    def test_h7_h8_popup_guard_blocks_stale_confirm_and_tightens_safe_dismiss(self) -> None:
        ui_map = load_ui_map()
        dismissed: list[tuple[int, str | None]] = []
        guard = PopupGuard(ui_map, dismiss_fn=lambda d, b: dismissed.append((d.hwnd, b)) or True)

        # H7: allow_expected_confirm=False MUST block stale EXPECTED_CONFIRM
        confirm_dlg = DialogObservation(
            hwnd=101,
            title="操作确认",
            class_name="#32770",
            body_texts=("买入开仓 rb2705 1手",),
            buttons={"确定": 1, "取消": 2},
        )
        decs_blocked = guard.sweep([confirm_dlg], allow_expected_confirm=False)
        self.assertIsNotNone(guard.has_blocking_alert(decs_blocked))
        self.assertEqual(decs_blocked[0].action, "BLOCK_AND_ALERT")

        # RecoveryManager handles stale EXPECTED_CONFIRM as ALERT_LOGGED + unhealthy
        mgr = WH6RecoveryManager(
            config=RecoveryConfig(enabled=True, non_trading_silent=False),
            verify_fn=lambda _pid: _fake_proc(),
            collect_dialogs_fn=lambda _pid: [confirm_dlg],
            now_fn=lambda: datetime(2026, 12, 23, 10, 0, tzinfo=_BJ),
        )
        self.assertEqual(mgr.recover_step(), "ALERT_LOGGED")
        self.assertFalse(mgr.state.healthy)
        self.assertEqual(mgr.state.last_action, "UNEXPECTED_CONFIRM_OBSERVED")

        # H8-1: bare "提示" / "不再提示" / "确定"-only notice must NEVER be auto-clicked
        bare_tip = DialogObservation(
            hwnd=102,
            title="提示",
            class_name="#32770",
            body_texts=("确认执行特殊仓位调整？", "不再提示"),
            buttons={"确定": 10},
        )
        decs_tip = guard.sweep([bare_tip], allow_expected_confirm=False)
        self.assertEqual(decs_tip[0].category, PopupCategory.UNKNOWN)
        self.assertEqual(dismissed, [])

        ok_only_notice = DialogObservation(
            hwnd=103,
            title="通知",
            class_name="#32770",
            body_texts=("某项需要确认的操作",),
            buttons={"确定": 11},
        )
        decs_ok_only = guard.sweep([ok_only_notice], allow_expected_confirm=False)
        self.assertEqual(decs_ok_only[0].category, PopupCategory.UNKNOWN)
        self.assertEqual(dismissed, [])

    def test_h9_post_send_disconnect_alert_not_classified_as_rejected(self) -> None:
        disc_dlg = DialogObservation(
            hwnd=201,
            title="连接断开",
            class_name="#32770",
            body_texts=("网络连接断开",),
            buttons={"确定": 1},
        )
        funds_dlg = DialogObservation(
            hwnd=202,
            title="提示",
            class_name="#32770",
            body_texts=("可用资金不足",),
            buttons={"确定": 2},
        )
        self.assertFalse(_is_clear_local_pre_send_reject(disc_dlg))
        self.assertTrue(_is_clear_local_pre_send_reject(funds_dlg))

        executor = WH6Executor(pid=5001)
        with (
            patch("bridges.wh6.executor.collect_dialogs", return_value=[disc_dlg]),
            patch("bridges.wh6.executor.dismiss_dialog", return_value=True),
        ):
            status = executor.reconcile_after_submit(5001, 2001, "rb2705", [], timeout=0.2)
        self.assertTrue(status.startswith("UNKNOWN_ALERT:"), status)

    def test_h10_dead_unbound_pid_rediscovers_and_h11_bom_credentials_enforced(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cred = Path(tmp) / "wh6_credentials.json"
            # Write with UTF-8 BOM
            cred.write_text(
                json.dumps({"wh6_account": "13100009959", "wh6_password": "secret"}),
                encoding="utf-8-sig",
            )
            bridge = WH6Bridge(pid=None, credentials_file=str(cred), auto_start_watchdog=False)
            self.assertEqual(bridge._resolve_explicit_expected_account(), "13100009959")

            # Bind to PID 1111, then simulate PID 1111 dying and new WH6 PID 2222 starting
            bridge._bind_process(_fake_proc(pid=1111))
            self.assertEqual(bridge.pid, 1111)

            def _fake_verify(pid=None, *, expected_account=None):
                if pid == 1111:
                    raise WH6SafetyError("无法访问进程 1111", code="E_WH6_SAFETY")
                return _fake_proc(pid=2222)

            with patch("bridges.wh6.bridge.verify_simulation_process", side_effect=_fake_verify):
                bridge.connect()
            self.assertEqual(bridge.pid, 2222)

    def test_m8_blank_order_trade_cells_rejected_and_m10_cffex_afternoon_window(self) -> None:
        bad_orders = normalize_wh6_orders(
            [{"合同号": "O1", "合约": "rb2705", "买卖": "", "开平": "开", "委托量": "1", "状态": "已报"}]
        )
        self.assertIsNone(bad_orders)
        bad_trades = normalize_wh6_trades(
            [{"合同号": "O1", "合约": "rb2705", "买卖": "买", "开平": "", "成交手数": "1", "成交价": "3500"}]
        )
        self.assertIsNone(bad_trades)

        # CFFEX afternoon active windows (13:00-13:24 and 15:06-15:15)
        self.assertTrue(is_china_futures_trading_time(datetime(2026, 12, 23, 13, 5, tzinfo=_BJ)))
        self.assertTrue(is_china_futures_trading_time(datetime(2026, 12, 23, 15, 10, tzinfo=_BJ)))
        self.assertFalse(is_china_futures_trading_time(datetime(2026, 12, 23, 15, 30, tzinfo=_BJ)))


class WorkbenchAndPackagingAuditRemediationTests(unittest.TestCase):
    def test_h13_shutdown_handles_account_worker_exiting_during_engine_wait_and_blocks_refresh(self) -> None:
        from workbench.services.engine_controller import WorkbenchEngineController

        class _FakeSignal:
            def __init__(self) -> None:
                self.slots: list = []

            def connect(self, fn) -> None:
                self.slots.append(fn)

        class _FakeWorker:
            def __init__(self, *, exit_on_other_wait: bool = False) -> None:
                self.running = True
                self.finished = _FakeSignal()
                self.exit_on_other_wait = exit_on_other_wait
                self.stop_requested = False

            def isRunning(self) -> bool:
                return self.running

            def request_stop(self) -> None:
                self.stop_requested = True

            def wait(self, _ms: int) -> bool:
                if not self.exit_on_other_wait:
                    self.running = False
                    return True
                return False

        ctrl = WorkbenchEngineController.__new__(WorkbenchEngineController)
        ctrl.desired_running = True
        ctrl._restart_timer = MagicMock()
        ctrl._close_retry_timer = MagicMock()
        ctrl._active_config = {}
        ctrl._active_bridge = None
        ctrl.closing_pending = False
        ctrl._closing_bridge = None
        ctrl._close_bridge_retries = 0
        ctrl._deferred_close_connected = set()
        ctrl.close_account_wait_ms = 10
        ctrl.close_worker_wait_ms = 10
        ctrl.close_bridge_retry_interval_ms = 50

        acct_w = _FakeWorker(exit_on_other_wait=True)
        eng_w = _FakeWorker(exit_on_other_wait=False)

        def _eng_wait(_ms: int) -> bool:
            # Account worker exits during engine_worker.wait()!
            acct_w.running = False
            eng_w.running = False
            return True

        eng_w.wait = _eng_wait  # type: ignore[method-assign]
        ctrl.account_worker = acct_w  # type: ignore[assignment]
        ctrl.engine_worker = eng_w  # type: ignore[assignment]

        bridge = MagicMock()
        bridge.disconnect.return_value = True
        res = ctrl.request_shutdown(bridge)
        self.assertTrue(res.completed)
        self.assertFalse(ctrl.closing_pending)
        bridge.disconnect.assert_called_once()

        ctrl.closing_pending = True
        self.assertFalse(ctrl.schedule_account_refresh(bridge))

    def test_h14_diagnostics_bundle_masks_accounts_paths_and_sensitive_substrings(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            local_dir = base / ".local"
            local_dir.mkdir(parents=True, exist_ok=True)
            log_file = local_dir / "workbench_runtime.log"
            log_file.write_text(
                "[INFO] account=13199998888 path=C:\\Users\\alice\\Documents\\wh6 已连接用户账户: 13199998888\n",
                encoding="utf-8",
            )
            out_zip = base / "diag.zip"
            export_diagnostics_bundle(
                out_zip,
                base_dir=base,
                config={"wh6_password": "topsecret_pw", "api_key": "k-999", "exe_path": r"C:\Users\alice\wh6.exe"},
                state_file=local_dir / "state.json",
                diagnostics_rows=[
                    ("当前登录账号", "13199998888"),
                    ("账户检测说明", "已连接用户账户 13199998888"),
                    ("状态文件 (state_file)", r"C:\Users\alice\WH_Helper\.local\state.json"),
                ],
                log_file=log_file,
            )
            with zipfile.ZipFile(out_zip) as zf:
                all_text = "\n".join(zf.read(n).decode("utf-8", errors="replace") for n in zf.namelist())
            self.assertNotIn("13199998888", all_text)
            self.assertNotIn("topsecret_pw", all_text)
            self.assertNotIn("k-999", all_text)
            self.assertNotIn("alice", all_text.lower())

    def test_m15_save_trade_skips_bridge_map_and_crud_preserves_memory_on_disk_error(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            cfg_dir = base / "config"
            cfg_dir.mkdir()
            (cfg_dir / "runtime.json").write_text(
                json.dumps(
                    {
                        "bridge": "mock",
                        "trade_file": str(cfg_dir / "trade.json"),
                        "symbols_file": str(cfg_dir / "symbols.json"),
                    }
                ),
                encoding="utf-8",
            )
            (cfg_dir / "trade.json").write_text(json.dumps({"max_open_symbols": 3}), encoding="utf-8")
            (cfg_dir / "symbols.json").write_text(
                json.dumps({"symbols": [{"contract_id": "SHFE.rb2705", "wh6_code": "rb2705"}]}),
                encoding="utf-8",
            )
            svc = WorkbenchConfigService(config_path=cfg_dir / "runtime.json")
            bridge = MagicMock()

            svc.save_trade_settings({"max_open_symbols": 5}, bridge=bridge)
            bridge.refresh_contract_map.assert_not_called()

            with patch("workbench.services.config_service.save_symbols_config", side_effect=PermissionError("disk ro")):
                res = svc.add_symbol({"contract_id": "DCE.y2705", "wh6_code": "y2705"}, engine_running=False)
            self.assertFalse(res.ok)
            self.assertEqual([s["contract_id"] for s in svc.symbols], ["SHFE.rb2705"])

    def test_m16_parse_bool_handles_chinese_false_and_rejects_typos(self) -> None:
        for tok in ("否", "禁用", "关闭", "停止", "false", "0"):
            self.assertFalse(_parse_bool(tok, default=True))
        for tok in ("是", "启用", "true", "1"):
            self.assertTrue(_parse_bool(tok, default=False))
        with self.assertRaises(SymbolIoError):
            _parse_bool("flase", default=True, line=3)

    def test_h15_and_h17_packaging_audits_catch_json_escaped_paths_egg_info_and_crash_logs(self) -> None:
        release_dir = str(_REPO_ROOT / "release")
        if release_dir not in sys.path:
            sys.path.insert(0, release_dir)
        import build_green
        import build_portable

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            # H15: portable audit catches JSON-escaped dev path and ctp_worker_crash.log
            pkg = root / "portable"
            (pkg / "config").mkdir(parents=True)
            (pkg / "_internal" / "bridges" / "wh6" / "ui_tree").mkdir(parents=True)
            (pkg / "_internal" / "bridges" / "wh6" / "ui_tree" / "wh6_ui_map.json").write_text("{}", encoding="utf-8")
            (pkg / "_internal" / "build_info.json").write_text("{}", encoding="utf-8")
            for fname in build_portable.ALLOWED_CONFIG_FILES:
                (pkg / "config" / fname).write_text("{}", encoding="utf-8")
            (pkg / "config" / "runtime.json").write_text(
                json.dumps({"bridges": {"wh6": {"exe_path": r"D:\wh6模拟版\mytrader_wh.exe"}}}),
                encoding="utf-8",
            )
            with self.assertRaises(RuntimeError) as ctx_esc:
                build_portable._audit_portable_tree(pkg)
            self.assertIn("硬编码路径", str(ctx_esc.exception))
            self.assertTrue(build_portable._is_forbidden_packaged_name("ctp_worker_crash.log"))

            # H17: green _copy_clean_tree skips *.egg-info and .bak.1; _audit_green_tree rejects them
            src_dir = root / "src_in"
            (src_dir / "wh_helper.egg-info").mkdir(parents=True)
            (src_dir / "wh_helper.egg-info" / "PKG-INFO").write_text("Version: 0.1.0", encoding="utf-8")
            (src_dir / "state.json.bak.1").write_text("{}", encoding="utf-8")
            (src_dir / "keep.py").write_text("x = 1\n", encoding="utf-8")
            dst_dir = root / "src_out"
            build_green._copy_clean_tree(src_dir, dst_dir)
            self.assertTrue((dst_dir / "keep.py").is_file())
            self.assertFalse((dst_dir / "wh_helper.egg-info").exists())
            self.assertFalse((dst_dir / "state.json.bak.1").exists())
            self.assertIn("ctp_worker_crash.log", build_green._DISALLOWED_STATE_AND_LOG_NAMES)


if __name__ == "__main__":
    unittest.main()
