"""Offline regression tests for WH6 safe click guards, cancel pre-send backoff, and shell-focus hygiene."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from decimal import Decimal
from types import SimpleNamespace
import unittest
from unittest.mock import MagicMock, patch

from bridges.wh6 import reader, ui_input, watchlist
from bridges.wh6.executor import WH6Executor
from bridges.wh6.guard import WH6ProcessInfo, WH6SafetyError
from bridges.wh6.ui_tree import win32_adapter
from contracts import (
    AccountSnapshot,
    BridgeError,
    ExecutionResult,
    Order,
    OrderStatus,
    WatchlistSyncResult,
)
from strategy_core.execution.order_risk import CANCEL_RETRY_INTERVAL_SECONDS
from strategy_core.runtime import runner as runner_mod
from strategy_core.state.store import default_symbol_state
from workbench.services.account_service import AccountService

_BEIJING = timezone(timedelta(hours=8))


def _make_fake_uia(
    headers: list[str],
    rows: list[list[str]],
    rects: list[tuple[int, int, int, int]],
    *,
    offscreen: list[bool] | None = None,
    scroll_fn=None,
    select_fn=None,
    post_scroll_rows: list[list[str]] | None = None,
):
    off_flags = offscreen if offscreen is not None else [False] * len(rows)
    scrolled = {"done": False}

    class _FakeArray:
        def __init__(self, items):
            self._items = items
            self.Length = len(items)

        def GetElement(self, idx):
            return self._items[idx]

    class _FakeText:
        def __init__(self, text):
            self.CurrentName = text

    class _FakeItem:
        def __init__(self, idx):
            self._idx = idx

        @property
        def CurrentBoundingRectangle(self):
            l, t, r, b = rects[self._idx]
            return SimpleNamespace(left=l, top=t, right=r, bottom=b)

        @property
        def CurrentIsOffscreen(self):
            return False if scrolled["done"] and scroll_fn is not None else off_flags[self._idx]

        def FindAll(self, _scope, _cond):
            src = post_scroll_rows if (scrolled["done"] and post_scroll_rows is not None) else rows
            return _FakeArray([_FakeText(c) for c in src[self._idx]])

        def GetCurrentPattern(self, pat_id):
            item_idx = self._idx
            if pat_id == "SCROLL" and scroll_fn is not None:

                class _ScrollPat:
                    def QueryInterface(self, _iface):
                        def _do_scroll():
                            scrolled["done"] = True
                            scroll_fn(item_idx)

                        return SimpleNamespace(ScrollIntoView=_do_scroll)

                return _ScrollPat()
            if pat_id == "SELECT" and select_fn is not None:

                class _SelectPat:
                    def QueryInterface(self, _iface):
                        return SimpleNamespace(Select=lambda: select_fn(item_idx))

                return _SelectPat()
            return None

    class _FakeTable:
        def FindAll(self, _scope, cond):
            if cond == ("PROP", "CT", "LISTITEM"):
                return _FakeArray([_FakeItem(i) for i in range(len(rows))])
            if cond == ("PROP", "CT", "HEADERITEM"):
                return _FakeArray([_FakeText(h) for h in headers])
            return _FakeArray([])

    class _FakeRoot:
        def FindFirst(self, _scope, _cond):
            return _FakeTable()

    uia = SimpleNamespace(
        TreeScope_Descendants=1,
        TreeScope_Children=2,
        UIA_AutomationIdPropertyId="AID",
        UIA_ControlTypePropertyId="CT",
        UIA_ListItemControlTypeId="LISTITEM",
        UIA_HeaderItemControlTypeId="HEADERITEM",
        UIA_TextControlTypeId="TEXT",
        UIA_ScrollItemPatternId="SCROLL",
        IUIAutomationScrollItemPattern="ISCROLL",
        UIA_SelectionItemPatternId="SELECT",
        IUIAutomationSelectionItemPattern="ISELECT",
    )
    client = SimpleNamespace(
        ElementFromHandle=lambda _hwnd: _FakeRoot(),
        CreatePropertyCondition=lambda _prop, val: ("PROP", _prop, val),
    )
    return uia, client


class TestSelectListRowSafety(unittest.TestCase):
    def test_offscreen_row_never_clicks_taskbar_and_falls_back_to_uia_select(self) -> None:
        selected: list[int] = []
        rects = [(100, 720, 600, 745)]  # Below table viewport (on taskbar!)
        uia, client = _make_fake_uia(
            ["合同号", "状态"],
            [["2L3S309549", "已报"]],
            rects,
            offscreen=[True],
            scroll_fn=None,
            select_fn=lambda idx: selected.append(idx),
        )
        with (
            patch.object(ui_input, "_find_child_by_aid", return_value=2411),
            patch.object(ui_input, "_is_window_usable", return_value=True),
            patch.object(ui_input, "_get_uia", return_value=(uia, client)),
            patch.object(ui_input, "_get_listview_safe_client_rect", return_value=(100, 420, 600, 650)),
            patch.object(ui_input, "_send_message_timeout", return_value=0),  # mismatch count -> skip LVM_ENSUREVISIBLE
            patch.object(ui_input.win32api, "SetCursorPos") as mock_cursor,
            patch.object(ui_input.win32api, "mouse_event") as mock_mouse,
            patch.object(ui_input.time, "sleep"),
        ):
            ok = ui_input._select_list_row(1234, 200, 2411, lambda r: r.get("合同号") == "2L3S309549")

        self.assertTrue(ok)
        self.assertEqual(selected, [0])
        mock_cursor.assert_not_called()
        mock_mouse.assert_not_called()

    def test_offscreen_row_scrolls_into_view_and_clicks_clamped_safe_interior(self) -> None:
        rects = [(100, 730, 900, 755)]

        def _do_scroll(idx: int) -> None:
            rects[idx] = (100, 500, 900, 524)

        uia, client = _make_fake_uia(
            ["合同号", "状态"],
            [["2L3D449268", "已报"]],
            rects,
            offscreen=[True],
            scroll_fn=_do_scroll,
        )
        with (
            patch.object(ui_input, "_find_child_by_aid", return_value=2411),
            patch.object(ui_input, "_is_window_usable", return_value=True),
            patch.object(ui_input, "_get_uia", return_value=(uia, client)),
            patch.object(ui_input, "_get_listview_safe_client_rect", return_value=(100, 420, 600, 650)),
            patch.object(ui_input, "_is_point_inside_hwnd", return_value=True) as mock_inside,
            patch.object(ui_input.win32api, "SetCursorPos") as mock_cursor,
            patch.object(ui_input.win32api, "mouse_event") as mock_mouse,
            patch.object(ui_input.time, "sleep"),
        ):
            ok = ui_input._select_list_row(1234, 200, 2411, lambda r: r.get("合同号") == "2L3D449268")

        self.assertTrue(ok)
        # Clamped horizontally to [100, 600] -> cx=350 (NOT 500 from wide rect [100, 900])
        mock_inside.assert_called_once_with(350, 512, 2411, 1234)
        mock_cursor.assert_called_once_with((350, 512))
        self.assertEqual(mock_mouse.call_count, 2)

    def test_occluded_row_skips_mouse_click_and_uses_uia_select(self) -> None:
        selected: list[int] = []
        uia, client = _make_fake_uia(
            ["合同号"],
            [["ORD1"]],
            [(120, 500, 520, 524)],
            offscreen=[False],
            select_fn=lambda idx: selected.append(idx),
        )
        with (
            patch.object(ui_input, "_find_child_by_aid", return_value=2411),
            patch.object(ui_input, "_is_window_usable", return_value=True),
            patch.object(ui_input, "_get_uia", return_value=(uia, client)),
            patch.object(ui_input, "_get_listview_safe_client_rect", return_value=(100, 420, 600, 650)),
            patch.object(ui_input, "_is_point_inside_hwnd", return_value=False),
            patch.object(ui_input, "_send_message_timeout", return_value=0),
            patch.object(ui_input.win32api, "SetCursorPos") as mock_cursor,
            patch.object(ui_input.win32api, "mouse_event") as mock_mouse,
            patch.object(ui_input.time, "sleep"),
        ):
            ok = ui_input._select_list_row(1234, 200, 2411, lambda r: r.get("合同号") == "ORD1")

        self.assertTrue(ok)
        self.assertEqual(selected, [0])
        mock_cursor.assert_not_called()
        mock_mouse.assert_not_called()

    def test_row_identity_shift_after_scroll_aborts_without_clicking(self) -> None:
        rects = [(100, 730, 500, 755)]

        def _do_scroll(idx: int) -> None:
            rects[idx] = (100, 500, 500, 524)

        uia, client = _make_fake_uia(
            ["合同号"],
            [["ORD_TARGET"]],
            rects,
            offscreen=[True],
            scroll_fn=_do_scroll,
            post_scroll_rows=[["ORD_OTHER"]],
        )
        with (
            patch.object(ui_input, "_find_child_by_aid", return_value=2411),
            patch.object(ui_input, "_is_window_usable", return_value=True),
            patch.object(ui_input, "_get_uia", return_value=(uia, client)),
            patch.object(ui_input, "_get_listview_safe_client_rect", return_value=(100, 420, 600, 650)),
            patch.object(ui_input, "_is_point_inside_hwnd", return_value=True),
            patch.object(ui_input.win32api, "SetCursorPos") as mock_cursor,
            patch.object(ui_input.win32api, "mouse_event") as mock_mouse,
            patch.object(ui_input.time, "sleep"),
        ):
            ok = ui_input._select_list_row(1234, 200, 2411, lambda r: r.get("合同号") == "ORD_TARGET")

        self.assertFalse(ok)
        mock_cursor.assert_not_called()
        mock_mouse.assert_not_called()

    def test_lvm_ensurevisible_skipped_when_count_mismatches_and_used_when_matching(self) -> None:
        msgs: list[tuple[int, int, int]] = []
        rects = [(100, 730, 500, 755)]

        def _fake_smto(_hwnd, msg, wparam=0, lparam=0, **_kw):
            msgs.append((msg, wparam, lparam))
            if msg == 0x1004:  # LVM_GETITEMCOUNT
                return 1
            if msg == 0x1013:  # LVM_ENSUREVISIBLE
                rects[0] = (100, 500, 500, 524)
                return 1
            return 0

        uia, client = _make_fake_uia(
            ["合同号"],
            [["ORD1"]],
            rects,
            offscreen=[False],
            scroll_fn=None,
        )
        with (
            patch.object(ui_input, "_find_child_by_aid", return_value=2411),
            patch.object(ui_input, "_is_window_usable", return_value=True),
            patch.object(ui_input, "_get_uia", return_value=(uia, client)),
            patch.object(ui_input, "_get_listview_safe_client_rect", return_value=(100, 420, 600, 650)),
            patch.object(ui_input, "_send_message_timeout", side_effect=_fake_smto),
            patch.object(ui_input, "_is_point_inside_hwnd", return_value=True),
            patch.object(ui_input.win32api, "SetCursorPos") as mock_cursor,
            patch.object(ui_input.win32api, "mouse_event") as mock_mouse,
            patch.object(ui_input.time, "sleep"),
        ):
            ok = ui_input._select_list_row(1234, 200, 2411, lambda r: r.get("合同号") == "ORD1")

        self.assertTrue(ok)
        self.assertIn((0x1013, 0, 0), msgs)
        mock_cursor.assert_called_once_with((300, 512))
        self.assertEqual(mock_mouse.call_count, 2)

    def test_resolve_table_hwnd_prefers_uia_native_handle_and_find_child_prefers_visible(self) -> None:
        # Duplicate 2411 scenario observed live on WH6 6.8.977: hidden child appears first in EnumChildWindows.
        def _fake_enum(_parent, cb, _extra):
            for ch in (134878, 134798):
                if cb(ch, None) is False:
                    break

        with (
            patch.object(ui_input.win32gui, "EnumChildWindows", side_effect=_fake_enum),
            patch.object(ui_input.win32gui, "GetDlgCtrlID", return_value=2411),
            patch.object(ui_input.win32gui, "IsWindowVisible", side_effect=lambda h: h == 134798),
        ):
            self.assertEqual(ui_input._find_child_by_aid(200280, 2411), 134798)

        fake_table = SimpleNamespace(CurrentNativeWindowHandle=134798)
        with (
            patch.object(ui_input, "_is_window_usable", side_effect=lambda h: h == 134798),
            patch.object(ui_input.win32process, "GetWindowThreadProcessId", return_value=(1, 22588)),
            patch.object(ui_input, "_find_child_by_aid", return_value=134878) as mock_fallback,
        ):
            self.assertEqual(ui_input._resolve_table_hwnd(fake_table, 200280, 2411, 22588), 134798)
            mock_fallback.assert_not_called()


class TestOtherClickAndFocusGuards(unittest.TestCase):
    def test_focus_child_by_click_refuses_occluded_edit(self) -> None:
        with (
            patch.object(ui_input.win32gui, "GetWindowRect", return_value=(100, 100, 200, 130)),
            patch.object(ui_input.win32process, "GetWindowThreadProcessId", return_value=(1, 1234)),
            patch.object(ui_input, "_point_belongs_to_pid", return_value=False),
            patch.object(ui_input.win32gui, "GetAncestor", return_value=200),
            patch.object(ui_input, "restore_and_focus"),
            patch.object(ui_input.win32gui, "GetClassName", return_value="Edit"),
            patch.object(ui_input.win32api, "SetCursorPos") as mock_cursor,
            patch.object(ui_input.win32api, "mouse_event") as mock_mouse,
            patch.object(ui_input.time, "sleep"),
        ):
            ok = ui_input._focus_child_by_click(301)

        self.assertFalse(ok)
        mock_cursor.assert_not_called()
        mock_mouse.assert_not_called()

    def test_focus_child_by_click_posts_bm_click_for_occluded_button(self) -> None:
        with (
            patch.object(ui_input.win32gui, "GetWindowRect", return_value=(100, 100, 200, 130)),
            patch.object(ui_input.win32process, "GetWindowThreadProcessId", return_value=(1, 1234)),
            patch.object(ui_input, "_point_belongs_to_pid", return_value=False),
            patch.object(ui_input.win32gui, "GetAncestor", return_value=200),
            patch.object(ui_input, "restore_and_focus"),
            patch.object(ui_input.win32gui, "GetClassName", return_value="Button"),
            patch.object(ui_input, "_click_hwnd") as mock_bm_click,
            patch.object(ui_input.win32api, "SetCursorPos") as mock_cursor,
            patch.object(ui_input.time, "sleep"),
        ):
            ok = ui_input._focus_child_by_click(302)

        self.assertTrue(ok)
        mock_bm_click.assert_called_once_with(302)
        mock_cursor.assert_not_called()

    def test_set_limit_price_aborts_when_click_point_occluded(self) -> None:
        ex = WH6Executor()
        with (
            patch("bridges.wh6.executor._visible_price_edit", return_value=3431),
            patch("bridges.wh6.executor._read_control_text", return_value="对手价"),
            patch("bridges.wh6.executor._ensure_input_focus", return_value=True),
            patch("bridges.wh6.executor.win32gui.GetWindowRect", return_value=(100, 100, 180, 125)),
            patch("bridges.wh6.executor._is_point_inside_hwnd", return_value=False),
            patch("bridges.wh6.executor.win32api.SetCursorPos") as mock_cursor,
            patch("bridges.wh6.executor.win32api.mouse_event") as mock_mouse,
        ):
            with self.assertRaises(WH6SafetyError):
                ex.set_limit_price(200, "5000", pid=1234)

        mock_cursor.assert_not_called()
        mock_mouse.assert_not_called()

    def test_click_tab_by_name_refuses_occluded_fallback_click(self) -> None:
        class _FakeTab:
            CurrentName = "持仓"
            CurrentIsOffscreen = False
            CurrentBoundingRectangle = SimpleNamespace(left=120, top=120, right=200, bottom=145)

            def GetCurrentPattern(self, _pid):
                return None

        class _FakeTabs:
            Length = 1

            def GetElement(self, _i):
                return _FakeTab()

        class _FakeRoot:
            def FindAll(self, _scope, _cond):
                return _FakeTabs()

        uia = SimpleNamespace(
            UIA_ControlTypePropertyId="CT",
            UIA_TabItemControlTypeId="TAB",
            UIA_SelectionItemPatternId="SEL",
            TreeScope_Descendants=1,
        )
        client = SimpleNamespace(
            ElementFromHandle=lambda _hwnd: _FakeRoot(),
            CreatePropertyCondition=lambda _p, _v: "COND",
        )
        with (
            patch.object(win32_adapter, "get_bounded_uia", return_value=(uia, client)),
            patch.object(win32_adapter.win32gui, "GetWindowRect", return_value=(100, 100, 600, 500)),
            patch.object(
                win32_adapter.win32process,
                "GetWindowThreadProcessId",
                side_effect=lambda h: (1, 1234 if h == 200 else 9999),
            ),
            patch.object(win32_adapter.win32gui, "WindowFromPoint", return_value=777),
            patch.object(win32_adapter.win32api, "SetCursorPos") as mock_cursor,
            patch.object(win32_adapter.win32api, "mouse_event") as mock_mouse,
        ):
            ok = win32_adapter._click_tab_by_name(200, "持仓")

        self.assertFalse(ok)
        mock_cursor.assert_not_called()
        mock_mouse.assert_not_called()

    def test_restore_focus_skips_windows_widgets_and_shell_overlays(self) -> None:
        for cls, title in (
            ("WindowsWidgets", ""),
            ("Shell_TrayWnd", ""),
            ("TopLevelWindowForOverflowXamlIsland", ""),
            ("Windows.UI.Core.CoreWindow", "小组件"),
        ):
            with (
                patch.object(reader.win32gui, "IsWindow", return_value=True),
                patch.object(reader.win32gui, "IsWindowVisible", return_value=True),
                patch.object(reader.win32gui, "GetClassName", return_value=cls),
                patch.object(reader, "read_window_text", return_value=title),
                patch.object(reader.win32gui, "GetForegroundWindow", return_value=200),
                patch.object(reader, "restore_and_focus") as mock_restore,
                patch.object(reader.win32api, "SetCursorPos"),
            ):
                reader._restore_user_focus_and_cursor(555, None)
            mock_restore.assert_not_called()

        with (
            patch.object(reader.win32gui, "IsWindow", return_value=True),
            patch.object(reader.win32gui, "IsWindowVisible", return_value=True),
            patch.object(reader.win32gui, "GetClassName", return_value="Chrome_WidgetWin_1"),
            patch.object(reader.win32gui, "GetForegroundWindow", return_value=200),
            patch.object(reader, "restore_and_focus") as mock_restore,
        ):
            reader._restore_user_focus_and_cursor(555, None)
        mock_restore.assert_called_once_with(555)

    def test_ensure_orders_filter_all_aborts_click_when_menu_item_occluded(self) -> None:
        fake_rect = SimpleNamespace(left=110, top=110, right=200, bottom=130)

        def _fake_get_menu_item_rect(_hwnd, _hmenu, _idx, rect_ref):
            rect_ref._obj.left = fake_rect.left
            rect_ref._obj.top = fake_rect.top
            rect_ref._obj.right = fake_rect.right
            rect_ref._obj.bottom = fake_rect.bottom
            return True

        with (
            patch.object(reader, "_capture_user_focus_and_cursor", return_value=(None, None)),
            patch.object(reader, "_restore_user_focus_and_cursor"),
            patch.object(reader, "_open_orders_context_menu", return_value=(900, 1234)),
            patch.object(
                reader,
                "_read_popup_menu_entries",
                return_value=(111, [(0, "显示全部", False), (1, "仅显示可撤", True)]),
            ),
            patch.object(reader, "parse_orders_filter_menu_items", return_value="CANCELABLE"),
            patch.object(reader, "_is_verified_orders_filter_menu", return_value=0),
            patch.object(reader.win32gui, "GetWindowRect", return_value=(100, 100, 250, 200)),
            patch.object(reader, "_is_point_owned_by_pid", return_value=False),
            patch.object(reader, "_dismiss_verified_menu"),
            patch.object(reader.ctypes.windll.user32, "GetMenuItemRect", side_effect=_fake_get_menu_item_rect),
            patch.object(reader.win32api, "SetCursorPos") as mock_cursor,
            patch.object(reader.win32api, "mouse_event") as mock_mouse,
        ):
            mode, switched = reader.ensure_orders_filter_all(2411, acct_hwnd=200, expected_pid=1234)

        self.assertEqual(mode, "CANCELABLE")
        self.assertFalse(switched)
        self.assertEqual(reader.get_last_filter_probe_reason(), "OCCLUDED")
        mock_cursor.assert_not_called()
        mock_mouse.assert_not_called()

    def test_watchlist_aborts_without_sending_keys_when_focus_lost(self) -> None:
        proc = WH6ProcessInfo(
            pid=1234,
            exe_path="D:\\wh6\\mytrader_wh.exe",
            main_hwnd=100,
            caption="WH6 模拟",
            wh6_version="6.8.977",
            masked_account="151*****896",
        )
        with (
            patch.object(watchlist, "verify_simulation_process", return_value=proc),
            patch.object(watchlist, "find_account_window", return_value=None),
            patch.object(watchlist, "restore_and_focus"),
            patch.object(watchlist.win32gui, "PostMessage"),
            patch.object(watchlist, "_is_pid_foreground", return_value=False),
            patch.object(watchlist.win32api, "keybd_event") as mock_key,
            patch.object(watchlist, "_send_unicode_char") as mock_char,
            patch.object(watchlist.time, "sleep"),
        ):
            res = watchlist.sync_wh6_watchlist(["SHFE.ni2702"], to_wh6_code=lambda c: "ni2702")

        self.assertIsInstance(res, WatchlistSyncResult)
        self.assertFalse(res.ok)
        self.assertEqual(res.failed.get("SHFE.ni2702"), "FOCUS_LOST")
        mock_key.assert_not_called()
        mock_char.assert_not_called()


class TestCancelPreSendBackoffAndLaunchError(unittest.TestCase):
    def test_pending_order_pre_boundary_failure_applies_backoff_without_burning_attempts(self) -> None:
        now = datetime(2026, 12, 31, 9, 57, 0, tzinfo=_BEIJING)
        st = default_symbol_state()
        st["trading_day"] = "2026-12-31"
        st["pending_order"] = {
            "order_id": "2L3D449268",
            "client_order_id": "cid-1",
            "effect": "OPEN",
            "direction": "SHORT",
            "original_qty": 1,
            "quantity": 1,
            "filled_qty": 0,
            "reported_fill_qty": 0,
            "send_state": "NATIVE_SEEN",
            "native_id": "2L3D449268",
            "broker_state": "WORKING",
            "submitted_at": (now - timedelta(seconds=60)).timestamp(),
            "created_at": (now - timedelta(seconds=60)).isoformat(),
            "cancel_attempts": 0,
            "last_cancel_at": 0.0,
        }
        acct = AccountSnapshot(
            captured_at=now.isoformat(),
            equity=Decimal("100000"),
            available=Decimal("90000"),
            positions=[],
            orders=[
                Order(
                    order_id="2L3D449268",
                    contract="DCE.jd2702",
                    side="SELL",
                    offset="OPEN",
                    quantity=1,
                    filled_quantity=0,
                    price=Decimal("3000"),
                    status=OrderStatus.SUBMITTED,
                    cancelable_quantity=1,
                )
            ],
            extra={
                "positions_complete": True,
                "orders_complete": True,
                "orders_filter_mode": "ALL",
            },
        )
        bridge = MagicMock()
        bridge.cancel_order.return_value = ExecutionResult(
            ok=False,
            status=OrderStatus.REJECTED,
            reason="撤单目标行复核失败（期望 2L3D449268，实际 选中行不可读），已中止撤单",
            order_id="2L3D449268",
            contract="DCE.jd2702",
            raw_details={"definitely_not_sent": True, "send_possible": False},
        )
        spec = {
            "contract_id": "DCE.jd2702",
            "tick_size": "1",
            "multiplier": "10",
            "order_volume": 1,
            "open_offset": "20",
            "stop_offset": "5",
            "profit_offset": "18",
        }
        settings = {"pending_cancel_seconds": 30}
        snap = SimpleNamespace(
            contract_id="DCE.jd2702",
            source_time_utc=now.isoformat(),
            last="3000",
            bid1="2999",
            ask1="3001",
            day_high="3020",
            day_low="2980",
            tick_size="1",
            lower_limit="2800",
            upper_limit="3200",
            open="3000",
        )
        fake_now = {"t": now.timestamp()}
        with patch.object(runner_mod.time, "time", side_effect=lambda: fake_now["t"]):
            # 1st pre-boundary failure -> schedules 5s backoff, cancel_attempts remains 0
            runner_mod.run_once(
                state=st,
                snapshot=snap,
                account=acct,
                frame={"wall_time": now.isoformat()},
                spec=spec,
                settings=settings,
                bridge=bridge,
                clock=lambda: datetime.fromtimestamp(fake_now["t"], tz=_BEIJING),
            )
            self.assertEqual(bridge.cancel_order.call_count, 1)
            self.assertEqual(st["pending_order"]["cancel_attempts"], 0)
            self.assertEqual(st["pending_order"]["pre_cancel_failures"], 1)

            # 2s later -> still inside backoff, cancel_order NOT called again
            fake_now["t"] += 2.0
            dt2 = datetime.fromtimestamp(fake_now["t"], tz=_BEIJING)
            out2, _ = runner_mod.run_once(
                state=st,
                snapshot=snap,
                account=acct,
                frame={"wall_time": dt2.isoformat()},
                spec=spec,
                settings=settings,
                bridge=bridge,
                clock=lambda: dt2,
            )
            self.assertEqual(bridge.cancel_order.call_count, 1)
            self.assertIn("CANCEL_PRE_SEND_BACKOFF:2L3D449268", out2["decision"]["warnings"])

            # After 5s -> retries once more, backoff grows to 10s
            fake_now["t"] += CANCEL_RETRY_INTERVAL_SECONDS
            dt3 = datetime.fromtimestamp(fake_now["t"], tz=_BEIJING)
            runner_mod.run_once(
                state=st,
                snapshot=snap,
                account=acct,
                frame={"wall_time": dt3.isoformat()},
                spec=spec,
                settings=settings,
                bridge=bridge,
                clock=lambda: dt3,
            )
            self.assertEqual(bridge.cancel_order.call_count, 2)
            self.assertEqual(st["pending_order"]["pre_cancel_failures"], 2)
            self.assertAlmostEqual(
                st["pending_order"]["pre_cancel_next_retry_at"],
                fake_now["t"] + min(30.0, CANCEL_RETRY_INTERVAL_SECONDS * 2),
                places=2,
            )

    def test_unmatched_open_order_pre_boundary_failure_backs_off(self) -> None:
        st = default_symbol_state()
        acct = AccountSnapshot(
            captured_at="2026-12-31T09:57:00+08:00",
            equity=Decimal("100000"),
            available=Decimal("90000"),
            positions=[],
            orders=[
                Order(
                    order_id="EXT1",
                    contract="DCE.jd2702",
                    side="BUY",
                    offset="OPEN",
                    quantity=1,
                    filled_quantity=0,
                    price=Decimal("3000"),
                    status=OrderStatus.SUBMITTED,
                    cancelable_quantity=1,
                )
            ],
            extra={
                "positions_complete": True,
                "orders_complete": True,
                "orders_filter_mode": "ALL",
            },
        )
        bridge = MagicMock()
        bridge.cancel_order.return_value = ExecutionResult(
            ok=False,
            status=OrderStatus.REJECTED,
            reason="撤单目标行复核失败",
            order_id="EXT1",
            contract="DCE.jd2702",
            raw_details={"definitely_not_sent": True, "send_possible": False},
        )
        fake_now = {"t": 1000.0}
        warns: list[str] = []
        with patch.object(runner_mod.time, "time", side_effect=lambda: fake_now["t"]):
            runner_mod._auto_cancel_unmatched_open_orders(
                state=st,
                contract_id="DCE.jd2702",
                account=acct,
                bridge=bridge,
                store=None,
                all_states=None,
                check_execution_allowed=None,
                reconcile_warnings=warns,
            )
            self.assertEqual(bridge.cancel_order.call_count, 1)
            self.assertEqual(st["external_open_cancels"]["EXT1"]["attempts"], 0)
            self.assertEqual(st["external_open_cancels"]["EXT1"]["pre_cancel_failures"], 1)

            fake_now["t"] += 2.0
            res2 = runner_mod._auto_cancel_unmatched_open_orders(
                state=st,
                contract_id="DCE.jd2702",
                account=acct,
                bridge=bridge,
                store=None,
                all_states=None,
                check_execution_allowed=None,
                reconcile_warnings=warns,
            )
            self.assertIsNone(res2)
            self.assertEqual(bridge.cancel_order.call_count, 1)
            self.assertIn("CANCEL_PRE_SEND_BACKOFF:EXT1", warns)

    def test_account_service_launch_terminal_catches_reset_exhaustion_bridge_error(self) -> None:
        from contracts.bridge import LaunchableBridge

        class _BusyBridge(LaunchableBridge):
            def connect(self): ...
            def get_account(self): ...
            def submit_order(self, _intent): ...
            def cancel_order(self, _order_id): ...
            def reset_launch_exhaustion(self):
                raise BridgeError("WH6 界面繁忙 (reset_launch_exhaustion 等待超时 >2.0s)", code="E_WH6_LOCK_TIMEOUT")

            def launch_and_login(self):
                raise AssertionError("should not be called when reset_launch_exhaustion times out")

        svc = AccountService(bridge=_BusyBridge())
        res = svc.launch_terminal()
        self.assertFalse(res.ok)
        self.assertIn("reset_launch_exhaustion", res.message)


if __name__ == "__main__":
    unittest.main()
