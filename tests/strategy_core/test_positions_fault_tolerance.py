"""Offline regressions for L1–L4 positions snapshot fault tolerance."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace
import tempfile
import time
import unittest

from bridges.mock import MockBridge
from bridges.wh6.bridge import WH6Bridge
from bridges.wh6.guard import WH6ProcessInfo
from bridges.wh6.reader import AccountSnapshot as WH6RawSnapshot, _extract_table
from contracts import AccountSnapshot, MarketQuote, Order, OrderStatus, Position
from strategy_core.runtime.runner import MultiSymbolRunner, run_once
from strategy_core.scheduling.sessions import SessionWindow
from strategy_core.state import default_symbol_state, reconcile_symbol_state

_BEIJING = timezone(timedelta(hours=8))


class _FakeList(list):
    @property
    def Length(self) -> int:
        return len(self)

    def GetElement(self, idx: int):
        return self[idx]


class _FakeEl:
    def __init__(self, ctype: int, name: str = "", children: list[_FakeEl] | None = None) -> None:
        self.CachedControlType = ctype
        self.CachedName = name
        self._children = _FakeList(children or [])

    def GetCachedChildren(self):
        return self._children if self._children else None


class _FakeUIA:
    UIA_HeaderControlTypeId = 1
    UIA_HeaderItemControlTypeId = 2
    UIA_ListItemControlTypeId = 3
    UIA_TextControlTypeId = 4


def _fake_proc() -> WH6ProcessInfo:
    return WH6ProcessInfo(
        pid=1001,
        main_hwnd=1002,
        caption="WH6 模拟 账户:131*****959",
        exe_path="D:\\wh6模拟版\\mytrader_wh.exe",
        wh6_version="6.8.964",
        masked_account="131*****959",
    )


def _spec(cid: str, wh6_code: str) -> dict:
    return {
        "name": cid,
        "contract_id": cid,
        "wh6_code": wh6_code,
        "expiry_date": "2027-05-19",
        "tick_size": "1",
        "multiplier": "10",
        "open_offset": "20",
        "stop_offset": "5",
        "profit_offset": "16",
        "half_close_ratio": "0.5",
        "order_volume": 1,
    }


def _pos(cid: str, direction: str = "SHORT", qty: int = 1) -> Position:
    return Position(
        contract=cid,
        direction=direction,  # type: ignore[arg-type]
        today_qty=qty,
        yesterday_qty=0,
        total_qty=qty,
        avg_price=Decimal("3000"),
        margin=Decimal("3000"),
    )


def _state_with_pos(cid: str, direction: str = "SHORT", qty: int = 1, theory: str = "3000") -> dict:
    st = default_symbol_state()
    st["trading_day"] = "2026-12-23"
    st["position"] = {
        "direction": direction,
        "target_max_qty": qty,
        "actual_qty": qty,
        "theory": theory,
        "stop": "10",
        "profit": "50",
        "peak": "0",
        "protected": False,
        "half_stage": 0,
        "exit_target": None,
        "entry_kind": "NORMAL_ENTRY",
    }
    st["last_open_target"] = {"direction": direction, "quantity": qty, "theory": theory, "stop": "10", "profit": "50"}
    return st


class _EmptyFeed:
    def poll_supervision(self) -> None:
        pass

    def drain_snapshots(self) -> list[MarketQuote]:
        return []

    def close(self) -> None:
        pass


class _SequenceBridge(MockBridge):
    def __init__(self, snapshots: list[AccountSnapshot]) -> None:
        super().__init__(auto_fill=True)
        self._snaps = list(snapshots)
        self._idx = 0

    def get_account(self) -> AccountSnapshot:
        snap = self._snaps[min(self._idx, len(self._snaps) - 1)]
        self._idx += 1
        return snap


class PositionsFaultToleranceTests(unittest.TestCase):
    def test_extract_table_checks_lvm_count_and_rejects_empty_cells(self) -> None:
        uia = _FakeUIA()
        header = _FakeEl(
            uia.UIA_HeaderControlTypeId,
            children=[
                _FakeEl(uia.UIA_HeaderItemControlTypeId, "合约"),
                _FakeEl(uia.UIA_HeaderItemControlTypeId, "总仓"),
            ],
        )
        row_ok = _FakeEl(
            uia.UIA_ListItemControlTypeId,
            children=[_FakeEl(uia.UIA_TextControlTypeId, "y2705"), _FakeEl(uia.UIA_TextControlTypeId, "1")],
        )
        row_total = _FakeEl(
            uia.UIA_ListItemControlTypeId,
            children=[_FakeEl(uia.UIA_TextControlTypeId, "合计"), _FakeEl(uia.UIA_TextControlTypeId, "1")],
        )
        table_with_total = _FakeEl(0, children=[header, row_ok, row_total])

        # LVM count includes the 合计 row (2 items total) -> complete=True, 1 data row returned.
        rows, complete = _extract_table(uia, table_with_total, expected_item_count=2, table_label="2410")
        self.assertTrue(complete)
        self.assertEqual(rows, [{"合约": "y2705", "总仓": "1"}])

        # LVM count disagrees (e.g. 5 real items vs 2 UIA items read) -> complete=False.
        rows_trunc, complete_trunc = _extract_table(uia, table_with_total, expected_item_count=5, table_label="2410")
        self.assertFalse(complete_trunc)
        self.assertIsNone(rows_trunc)

        # Unpopulated ListItem cell text -> complete=False instead of silently skipping.
        row_empty = _FakeEl(uia.UIA_ListItemControlTypeId, name="", children=[])
        table_mid_refresh = _FakeEl(0, children=[header, row_ok, row_empty])
        rows_mid, complete_mid = _extract_table(uia, table_mid_refresh, expected_item_count=2, table_label="2410")
        self.assertFalse(complete_mid)
        self.assertIsNone(rows_mid)

    def test_bridge_flags_unexplained_empty_positions_with_margin_without_breaking_flat_contract(self) -> None:
        bridge = WH6Bridge(dry_run=True, auto_start_watchdog=False, contract_map={"SHFE.ru2705": "ru2705"})

        # Unexplained occupied margin with empty positions & no active OPEN order -> suspect=True,
        # while keeping margin_source="EMPTY_POSITIONS" backward compatible.
        raw_suspect = WH6RawSnapshot(
            captured_at="2026-12-23T14:22:58+08:00",
            process=_fake_proc(),
            account_hwnd=2001,
            account_window_minimized=False,
            current_contract="ru2705",
            funds={"equity": Decimal("100000"), "available": Decimal("82000"), "risk_ratio": Decimal("0.18")},
            positions=[],
            orders=[],
            trades=None,
            positions_complete=True,
            orders_complete=True,
            trades_complete=False,
        )
        snap_suspect = bridge._build_account_snapshot(raw_suspect, orders_filter_mode="ALL")
        self.assertEqual(snap_suspect.extra["margin_source"], "EMPTY_POSITIONS")
        self.assertTrue(snap_suspect.extra["positions_margin_suspect"])

        # Same empty positions, but active OPEN order explains frozen margin -> suspect=False.
        raw_with_open = WH6RawSnapshot(
            captured_at="2026-12-23T14:22:58+08:00",
            process=_fake_proc(),
            account_hwnd=2001,
            account_window_minimized=False,
            current_contract="ru2705",
            funds={"equity": Decimal("100000"), "available": Decimal("82000"), "risk_ratio": Decimal("0.18")},
            positions=[],
            orders=[
                {
                    "合同号": "O1",
                    "合约": "ru2705",
                    "买卖": "买",
                    "开平": "开仓",
                    "委托量": "1",
                    "已成": "0",
                    "状态": "已报",
                }
            ],
            trades=None,
            positions_complete=True,
            orders_complete=True,
            trades_complete=False,
        )
        snap_open = bridge._build_account_snapshot(raw_with_open, orders_filter_mode="ALL")
        self.assertFalse(snap_open.extra["positions_margin_suspect"])

    def test_reconcile_two_frame_confirm_dedups_same_mono_and_resets_on_unavailable(self) -> None:
        st = _state_with_pos("DCE.y2705", direction="SHORT", qty=1)
        empty_1 = AccountSnapshot(
            captured_at="2026-12-23T14:22:58+08:00",
            positions=[],
            orders=[],
            extra={"positions_complete": True, "orders_complete": True, "captured_mono": 10.0},
        )
        w1 = reconcile_symbol_state(st, "DCE.y2705", empty_1, trading_day="2026-12-23")
        self.assertIn("STATE_DRIFT_NO_POS_PENDING:DCE.y2705:SHORT:1/2", w1)
        self.assertIsNotNone(st["position"])
        self.assertIsNotNone(st["last_open_target"])

        # Same captured_mono must NOT count as a second independent snapshot.
        w1_dup = reconcile_symbol_state(st, "DCE.y2705", empty_1, trading_day="2026-12-23")
        self.assertIn("STATE_DRIFT_NO_POS_PENDING:DCE.y2705:SHORT:1/2", w1_dup)
        self.assertIsNotNone(st["position"])

        # POSITIONS_UNAVAILABLE resets confirmation counter.
        unavail = AccountSnapshot(
            captured_at="2026-12-23T14:22:59+08:00",
            positions=None,
            orders=[],
            extra={"positions_complete": False, "orders_complete": True, "captured_mono": 11.0},
        )
        reconcile_symbol_state(st, "DCE.y2705", unavail, trading_day="2026-12-23")
        self.assertEqual(st.get("pos_absent_confirm_count"), 0)

        # Next empty snapshot starts at 1/2 again.
        empty_2 = AccountSnapshot(
            captured_at="2026-12-23T14:23:00+08:00",
            positions=[],
            orders=[],
            extra={"positions_complete": True, "orders_complete": True, "captured_mono": 12.0},
        )
        w2 = reconcile_symbol_state(st, "DCE.y2705", empty_2, trading_day="2026-12-23")
        self.assertIn("STATE_DRIFT_NO_POS_PENDING:DCE.y2705:SHORT:1/2", w2)
        self.assertIsNotNone(st["position"])

        # Second consecutive independent snapshot confirms drift and clears.
        empty_3 = AccountSnapshot(
            captured_at="2026-12-23T14:23:02+08:00",
            positions=[],
            orders=[],
            extra={"positions_complete": True, "orders_complete": True, "captured_mono": 14.0},
        )
        w3 = reconcile_symbol_state(st, "DCE.y2705", empty_3, trading_day="2026-12-23")
        self.assertIn("STATE_DRIFT_NO_POS:DCE.y2705:SHORT", w3)
        self.assertIsNone(st["position"])
        self.assertIsNone(st["last_open_target"])

    def test_reconcile_mid_fill_shrunken_close_terminal_clears_position_cleanly(self) -> None:
        """Reproduce 14:14:01 jd2702: positions shows 3 lots while close order is already FILLED(14)."""
        st = _state_with_pos("DCE.jd2702", direction="SHORT", qty=14, theory="2898.0")
        st["position_cycle_id"] = "cyc-DCE.jd2702"
        st["pending_order"] = {
            "order_id": "2L3D677892",
            "direction": "SHORT",
            "effect": "REDUCE",
            "quantity": 14,
            "filled_qty": 0,
            "status": "PARTIAL",
            "trading_day": "2026-12-23",
            "submitted_at": 1700000000.0,
        }
        snap = AccountSnapshot(
            captured_at="2026-12-23T14:14:01+08:00",
            positions=[_pos("DCE.jd2702", direction="SHORT", qty=3)],
            orders=[
                Order(
                    order_id="2L3D677892",
                    contract="DCE.jd2702",
                    side="BUY",
                    offset="CLOSE",
                    quantity=14,
                    filled_quantity=14,
                    status=OrderStatus.FILLED,
                )
            ],
            extra={"positions_complete": True, "orders_complete": True, "captured_mono": 20.0},
        )
        warns = reconcile_symbol_state(st, "DCE.jd2702", snap, trading_day="2026-12-23")
        self.assertIsNone(st["position"])
        self.assertIsNone(st["pending_order"])
        self.assertIn("PENDING_TERMINAL:2L3D677892:FILLED", warns)
        self.assertFalse(any(w.startswith("TARGET_MAX_SHRUNK:") for w in warns), warns)

        # Follow-up empty snapshot produces zero false STATE_DRIFT_NO_POS warning.
        snap_flat = AccountSnapshot(
            captured_at="2026-12-23T14:14:02+08:00",
            positions=[],
            orders=[],
            extra={"positions_complete": True, "orders_complete": True, "captured_mono": 22.0},
        )
        warns_flat = reconcile_symbol_state(st, "DCE.jd2702", snap_flat, trading_day="2026-12-23")
        self.assertFalse(any(w.startswith("STATE_DRIFT_NO_POS") for w in warns_flat), warns_flat)

    def test_runner_mass_drop_guard_blocks_partial_truncation_and_recovers(self) -> None:
        """Reproduce 14:32:01: jd2702 & p2705 vanish while y2705 stays visible -> guarded, not wiped."""
        full_positions = [_pos("DCE.jd2702", "SHORT", 14), _pos("DCE.p2705", "SHORT", 1), _pos("DCE.y2705", "SHORT", 1)]
        truncated_positions = [_pos("DCE.y2705", "SHORT", 1)]

        snap_trunc = AccountSnapshot(
            captured_at="2026-12-23T14:32:01+08:00",
            equity=Decimal("1000000"),
            available=Decimal("900000"),
            positions=truncated_positions,
            orders=[],
            extra={"positions_complete": True, "orders_complete": True, "captured_mono": 50.0},
        )
        snap_full = AccountSnapshot(
            captured_at="2026-12-23T14:32:03+08:00",
            equity=Decimal("1000000"),
            available=Decimal("900000"),
            positions=full_positions,
            orders=[],
            extra={"positions_complete": True, "orders_complete": True, "captured_mono": 52.0},
        )
        bridge = _SequenceBridge([snap_trunc, snap_full])
        bridge.connect()
        wall_dt = datetime(2026, 12, 23, 14, 32, 1, tzinfo=_BEIJING)

        with tempfile.TemporaryDirectory() as tmp:
            runner = MultiSymbolRunner(
                symbols=[_spec("DCE.jd2702", "jd2702"), _spec("DCE.p2705", "p2705"), _spec("DCE.y2705", "y2705")],
                settings={"block_trading_breaks": False},
                bridge=bridge,
                market_feed=_EmptyFeed(),
                state_path=Path(tmp) / "state.json",
                check_execution_allowed=lambda: (True, "OK"),
            )
            runner.state_by_symbol["DCE.jd2702"] = _state_with_pos("DCE.jd2702", "SHORT", 14)
            runner.state_by_symbol["DCE.p2705"] = _state_with_pos("DCE.p2705", "SHORT", 1)
            runner.state_by_symbol["DCE.y2705"] = _state_with_pos("DCE.y2705", "SHORT", 1)

            # Frame 1 (truncated): mass drop guarded, all 3 local positions preserved, no close orders sent.
            runner._last_pending_reconcile_mono = -10.0
            runner.step(now=wall_dt)
            self.assertIsNotNone(runner.state_by_symbol["DCE.jd2702"]["position"])
            self.assertIsNotNone(runner.state_by_symbol["DCE.p2705"]["position"])
            self.assertIsNotNone(runner.state_by_symbol["DCE.y2705"]["position"])
            self.assertEqual(len(bridge.get_orders()), 0)

            # Frame 2 (recovered): guard cleared, still 3 healthy positions, zero drift or convergence closes.
            runner._last_pending_reconcile_mono = -10.0
            runner.step(now=wall_dt + timedelta(seconds=2))
            self.assertIsNone(runner._mass_drop_confirm)
            self.assertIsNotNone(runner.state_by_symbol["DCE.jd2702"]["position"])
            self.assertIsNotNone(runner.state_by_symbol["DCE.p2705"]["position"])
            self.assertEqual(len(bridge.get_orders()), 0)

    def test_runner_mass_drop_guard_releases_on_persistent_real_absence(self) -> None:
        """Even without 2411 close orders, persistent independent absent frames must eventually clear (no permanent freeze)."""
        snap_empty = [
            AccountSnapshot(
                captured_at=f"2026-12-23T14:40:0{i}+08:00",
                equity=Decimal("1000000"),
                available=Decimal("1000000"),
                positions=[],
                orders=[],
                extra={"positions_complete": True, "orders_complete": True, "captured_mono": 80.0 + i * 2},
            )
            for i in range(4)
        ]
        bridge = _SequenceBridge(snap_empty)
        bridge.connect()
        wall_dt = datetime(2026, 12, 23, 14, 40, 0, tzinfo=_BEIJING)

        with tempfile.TemporaryDirectory() as tmp:
            runner = MultiSymbolRunner(
                symbols=[_spec("DCE.jd2702", "jd2702"), _spec("DCE.p2705", "p2705")],
                settings={"block_trading_breaks": False},
                bridge=bridge,
                market_feed=_EmptyFeed(),
                state_path=Path(tmp) / "state.json",
                check_execution_allowed=lambda: (True, "OK"),
            )
            runner.state_by_symbol["DCE.jd2702"] = _state_with_pos("DCE.jd2702", "SHORT", 14)
            runner.state_by_symbol["DCE.p2705"] = _state_with_pos("DCE.p2705", "SHORT", 1)

            # Frame 1: L2 guarded (kept)
            runner._last_pending_reconcile_mono = -10.0
            runner.step(now=wall_dt)
            self.assertIsNotNone(runner.state_by_symbol["DCE.jd2702"]["position"])
            self.assertIsNotNone(runner.state_by_symbol["DCE.p2705"]["position"])

            # Frame 2: L2 released -> L3 pending 1/2 (kept)
            runner._last_pending_reconcile_mono = -10.0
            runner.step(now=wall_dt + timedelta(seconds=2))
            self.assertIsNotNone(runner.state_by_symbol["DCE.jd2702"]["position"])
            self.assertIsNotNone(runner.state_by_symbol["DCE.p2705"]["position"])

            # Frame 3: L3 confirms 2/2 -> cleared cleanly
            runner._last_pending_reconcile_mono = -10.0
            runner.step(now=wall_dt + timedelta(seconds=4))
            self.assertIsNone(runner.state_by_symbol["DCE.jd2702"]["position"])
            self.assertIsNone(runner.state_by_symbol["DCE.p2705"]["position"])

    def test_post_drift_untracked_position_requires_two_confirmations_before_convergence(self) -> None:
        st = default_symbol_state()
        st["last_drift_no_pos_mono"] = time.monotonic()
        spec = _spec("DCE.ag2702", "ag2702")
        bridge = MockBridge(auto_fill=True)
        bridge.connect()
        bridge.seed_position("DCE.ag2702", "SHORT", today_qty=2)
        quote = SimpleNamespace(
            contract_id="DCE.ag2702",
            last="9813",
            bid1="9812",
            ask1="9813",
            day_high="9850",
            day_low="9790",
            upper_limit="10500",
            lower_limit="9100",
            source_time_utc="2026-12-23T06:23:08Z",
            tick_size="1",
        )
        session = SessionWindow(
            trading_day="2026-12-23",
            session_open="2026-12-23T09:00:00+08:00",
            session_close="2026-12-23T15:00:00+08:00",
            is_opening_session=False,
            force_close_at_end=True,
            is_break=False,
        )
        acct1 = AccountSnapshot(
            captured_at="2026-12-23T14:23:08+08:00",
            positions=[_pos("DCE.ag2702", "SHORT", 2)],
            orders=[],
            extra={"positions_complete": True, "orders_complete": True, "captured_mono": 60.0},
        )
        out1, res1 = run_once(
            state=st,
            snapshot=quote,
            account=acct1,
            frame={"wall_time": "2026-12-23T14:23:08+08:00"},
            spec=spec,
            settings={"block_trading_breaks": False},
            bridge=bridge,
            session_window=session,
            contract_id="DCE.ag2702",
            allow_convergence=True,
            check_execution_allowed=lambda: (True, "OK"),
        )
        self.assertIsNone(res1)
        self.assertEqual(out1["decision"]["reason"], "HOLD_POST_DRIFT_UNTRACKED_CONFIRMING")

        acct2 = AccountSnapshot(
            captured_at="2026-12-23T14:23:10+08:00",
            positions=[_pos("DCE.ag2702", "SHORT", 2)],
            orders=[],
            extra={"positions_complete": True, "orders_complete": True, "captured_mono": 62.0},
        )
        out2, res2 = run_once(
            state=st,
            snapshot=quote,
            account=acct2,
            frame={"wall_time": "2026-12-23T14:23:10+08:00"},
            spec=spec,
            settings={"block_trading_breaks": False},
            bridge=bridge,
            session_window=session,
            contract_id="DCE.ag2702",
            allow_convergence=True,
            check_execution_allowed=lambda: (True, "OK"),
        )
        self.assertIsNotNone(res2)
        self.assertEqual(out2["decision"]["reason"], "CONVERGE_EXCESS_POS")


if __name__ == "__main__":
    unittest.main()
