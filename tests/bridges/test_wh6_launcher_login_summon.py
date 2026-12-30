"""Regression tests for reliable WH6 trading login dialog summoning during one-click login."""

from __future__ import annotations

import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import win32con

from bridges.wh6 import launcher


class WH6LauncherLoginSummonTests(unittest.TestCase):
    def test_open_login_dialog_never_sends_keys_when_unresponsive_or_not_foreground(self) -> None:
        sent: list[tuple[int | None, int]] = []
        with (
            patch.object(launcher, "is_window_responsive", return_value=False),
            patch.object(launcher, "_send_key_combo", side_effect=lambda m, k: sent.append((m, k))),
        ):
            self.assertFalse(launcher._open_trading_login_dialog(1001, attempt=0))
            self.assertEqual(sent, [])

        with (
            patch.object(launcher, "is_window_responsive", return_value=True),
            patch.object(launcher, "restore_and_focus"),
            patch.object(launcher, "_is_hwnd_pid_foreground", return_value=False),
            patch.object(launcher, "_send_key_combo", side_effect=lambda m, k: sent.append((m, k))),
            patch.object(launcher.time, "sleep"),
        ):
            self.assertFalse(launcher._open_trading_login_dialog(1001, attempt=0))
            self.assertEqual(sent, [])

    def test_open_login_dialog_uses_ctrl_tilde_without_alt_1_fallback(self) -> None:
        sent: list[tuple[int | None, int]] = []
        with (
            patch.object(launcher, "_ensure_main_window_foreground", return_value=True),
            patch.object(launcher, "_is_hwnd_pid_foreground", return_value=True),
            patch.object(launcher, "_release_stale_modifiers"),
            patch.object(launcher, "_send_key_combo", side_effect=lambda m, k: sent.append((m, k))),
            patch.object(launcher.time, "sleep"),
        ):
            # Attempt 0: direct Ctrl+~
            self.assertTrue(launcher._open_trading_login_dialog(1001, attempt=0))
            self.assertEqual(sent, [(win32con.VK_CONTROL, 0xC0)])

            # Attempt 1: ESC clear + Ctrl+~
            sent.clear()
            self.assertTrue(launcher._open_trading_login_dialog(1001, attempt=1))
            self.assertEqual(sent, [(None, win32con.VK_ESCAPE), (win32con.VK_CONTROL, 0xC0)])

            # Attempt 3: still ESC clear + Ctrl+~ (never sends Alt+1 / ORDER_SMALL_WINDOW)
            sent.clear()
            self.assertTrue(launcher._open_trading_login_dialog(1001, attempt=3))
            self.assertEqual(sent, [(None, win32con.VK_ESCAPE), (win32con.VK_CONTROL, 0xC0)])

    def test_launch_waits_after_prompt_dismiss_and_retries_promptly_on_focus_miss(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cred = Path(tmp) / "cred.json"
            cred.write_text(json.dumps({"wh6_account": "13140000959", "wh6_password": "secret"}), encoding="utf-8")

            from bridges.wh6.guard import WH6ProcessInfo, WH6SafetyError

            clock = [100.0]

            def _fake_mono() -> float:
                return clock[0]

            def _fake_sleep(sec: float) -> None:
                clock[0] += sec

            # Sequence of loop iterations:
            # iter 0: startup prompt dismissed -> MUST NOT send hotkey yet
            # iter 1: _open_trading_login_dialog fails focus (returns False) -> retries in 0.8s (not 4.0s!)
            # iter 2: _open_trading_login_dialog succeeds (attempt=0) -> login succeeds on iter 3
            prompt_results = [True, False, False, False]
            open_calls: list[int] = []
            open_results = [False, True]
            verify_count = [0]

            def _fake_verify(pid=None, expected_account=None):
                verify_count[0] += 1
                if verify_count[0] >= 6:
                    return WH6ProcessInfo(
                        pid=4242,
                        exe_path="D:\\wh6\\mytrader_wh.exe",
                        main_hwnd=1001,
                        wh6_version="6.8.964",
                        masked_account="13***0959",
                        caption="WH6模拟交易 13***0959",
                    )
                raise WH6SafetyError("not logged in yet")

            def _fake_open(main_hwnd: int, *, attempt: int = 0) -> bool:
                open_calls.append(attempt)
                return open_results.pop(0) if open_results else True

            with (
                patch.object(launcher, "verify_simulation_process", side_effect=_fake_verify),
                patch.object(launcher, "_find_wh6_pids", return_value=[4242]),
                patch.object(launcher, "_enum_visible_windows", return_value=[(1001, "Afx:00400000", "WH6模拟")]),
                patch.object(
                    launcher,
                    "_handle_prompt_dialogs",
                    side_effect=lambda wins: prompt_results.pop(0) if prompt_results else False,
                ),
                patch.object(launcher, "_find_trading_login_dialog", return_value=(None, {})),
                patch.object(launcher, "_open_trading_login_dialog", side_effect=_fake_open),
                patch.object(launcher, "_ensure_post_login_account_window") as mock_post,
                patch.object(launcher.time, "monotonic", side_effect=_fake_mono),
                patch.object(launcher.time, "sleep", side_effect=_fake_sleep),
            ):
                info = launcher.launch_and_login_wh6(credentials_file=cred, pid=4242, timeout=15.0)
                self.assertEqual(info.pid, 4242)
                mock_post.assert_called_once_with(info)
                # Focus-miss call did NOT increment attempt, so both calls used attempt=0, and elapsed was fast (< 3s)
                self.assertEqual(open_calls, [0, 0])
                self.assertLess(clock[0] - 100.0, 3.5)

    def test_post_login_closes_order_small_window_and_ensures_account_window(self) -> None:
        from bridges.wh6.guard import WH6ProcessInfo

        info = WH6ProcessInfo(
            pid=4242,
            exe_path="D:\\wh6\\mytrader_wh.exe",
            main_hwnd=1001,
            wh6_version="6.8.964",
            masked_account="13***0959",
            caption="WH6模拟交易 13***0959",
        )
        calls: list[str] = []
        with (
            patch.object(
                launcher,
                "close_order_small_windows",
                side_effect=lambda pid, wait_timeout=0.6: calls.append(f"close:{pid}") or 1,
            ),
            patch.object(
                launcher,
                "ensure_account_window",
                side_effect=lambda pid, open_if_missing=True, timeout=4.0: (
                    calls.append(f"ensure:{pid}:{open_if_missing}") or 2002
                ),
            ),
        ):
            launcher._ensure_post_login_account_window(info)
            self.assertEqual(calls, ["close:4242", "ensure:4242:True"])

    def test_launch_closes_stray_order_small_window_before_sending_hotkey(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cred = Path(tmp) / "cred.json"
            cred.write_text(json.dumps({"wh6_account": "13140000959", "wh6_password": "secret"}), encoding="utf-8")

            from bridges.wh6.guard import WH6ProcessInfo, WH6SafetyError

            events: list[str] = []
            win_seq = [
                [(1001, "Afx:00400000", "WH6模拟"), (3003, "#32770", "下单小窗口")],
                [(1001, "Afx:00400000", "WH6模拟")],
            ]
            verify_count = [0]

            def _fake_verify(pid=None, expected_account=None):
                verify_count[0] += 1
                if verify_count[0] >= 4:
                    return WH6ProcessInfo(
                        pid=4242,
                        exe_path="D:\\wh6\\mytrader_wh.exe",
                        main_hwnd=1001,
                        wh6_version="6.8.964",
                        masked_account="13***0959",
                        caption="WH6模拟交易 13***0959",
                    )
                raise WH6SafetyError("not logged in yet")

            with (
                patch.object(launcher, "verify_simulation_process", side_effect=_fake_verify),
                patch.object(launcher, "_find_wh6_pids", return_value=[4242]),
                patch.object(
                    launcher,
                    "_enum_visible_windows",
                    side_effect=lambda _pids: win_seq.pop(0) if win_seq else [(1001, "Afx:00400000", "WH6模拟")],
                ),
                patch.object(launcher, "_handle_prompt_dialogs", return_value=False),
                patch.object(launcher, "is_trading_login_dialog_hwnd", return_value=False),
                patch.object(
                    launcher,
                    "close_order_small_windows",
                    side_effect=lambda pid, wait_timeout=0.3: events.append(f"close:{pid}") or 1,
                ),
                patch.object(launcher, "_find_trading_login_dialog", return_value=(None, {})),
                patch.object(
                    launcher,
                    "_open_trading_login_dialog",
                    side_effect=lambda _hwnd, attempt=0: events.append(f"hotkey:{attempt}") or True,
                ),
                patch.object(launcher, "_ensure_post_login_account_window"),
                patch.object(launcher.time, "sleep"),
            ):
                info = launcher.launch_and_login_wh6(credentials_file=cred, pid=4242, timeout=15.0)
                self.assertEqual(info.pid, 4242)
                self.assertEqual(events, ["close:4242", "hotkey:0"])

    def test_collapse_wh6_child_pids_filters_in_tree_helper_and_keeps_independent_roots(self) -> None:
        from types import SimpleNamespace

        from bridges.wh6 import guard

        parent_map = {3124: 16700, 4464: 3124, 9001: 1}
        with patch.object(guard.psutil, "Process", side_effect=lambda p: SimpleNamespace(ppid=lambda: parent_map[p])):
            self.assertEqual(guard.collapse_wh6_child_pids([3124, 4464]), [3124])
            self.assertEqual(guard.collapse_wh6_child_pids([3124, 4464, 9001]), [3124, 9001])

    def test_launch_tracks_spawned_pid_and_debounces_transient_multi_roots(self) -> None:
        from types import SimpleNamespace

        from bridges.wh6.guard import WH6ProcessInfo, WH6SafetyError
        from contracts import BridgeError

        with tempfile.TemporaryDirectory() as tmp:
            exe = Path(tmp) / "mytrader_wh.exe"
            exe.write_bytes(b"MZ")
            cred = Path(tmp) / "cred.json"
            cred.write_text(json.dumps({"wh6_account": "13140000959", "wh6_password": "secret"}), encoding="utf-8")

            clock = [100.0]

            def _mono() -> float:
                return clock[0]

            def _sleep(sec: float) -> None:
                clock[0] += sec

            # Case 1: spawned root PID 3124 survives transient extra root 5555 within debounce -> succeeds.
            pid_seq = [[], [3124], [3124, 5555], [3124]]
            verify_n = [0]

            def _verify_ok(pid=None, expected_account=None):
                verify_n[0] += 1
                if pid == 3124 and verify_n[0] >= 3:
                    return WH6ProcessInfo(
                        pid=3124,
                        exe_path=str(exe),
                        main_hwnd=1001,
                        wh6_version="6.8.977",
                        masked_account="131*****959",
                        caption="WH6模拟 131*****959",
                    )
                raise WH6SafetyError("not ready")

            with (
                patch.object(launcher, "verify_simulation_process", side_effect=_verify_ok),
                patch.object(
                    launcher,
                    "_find_wh6_pids",
                    side_effect=lambda: pid_seq.pop(0) if pid_seq else [3124],
                ),
                patch.object(launcher, "collapse_wh6_child_pids", side_effect=lambda xs: list(xs)),
                patch.object(launcher.subprocess, "Popen", return_value=SimpleNamespace(pid=3124)),
                patch.object(launcher, "_enum_visible_windows", return_value=[]),
                patch.object(launcher, "_handle_prompt_dialogs", return_value=False),
                patch.object(launcher, "_find_trading_login_dialog", return_value=(None, {})),
                patch.object(launcher, "_ensure_post_login_account_window"),
                patch.object(launcher.time, "monotonic", side_effect=_mono),
                patch.object(launcher.time, "sleep", side_effect=_sleep),
            ):
                info = launcher.launch_and_login_wh6(exe_path=exe, credentials_file=cred, timeout=10.0)
                self.assertEqual(info.pid, 3124)

            # Case 2: spawned PID exits and two independent roots persist >= 2.5s -> E_WH6_AMBIGUOUS_PROCESS.
            clock[0] = 100.0
            pid_seq2 = [[], [3124], [6001, 6002]]
            with (
                patch.object(launcher, "verify_simulation_process", side_effect=WH6SafetyError("not ready")),
                patch.object(
                    launcher,
                    "_find_wh6_pids",
                    side_effect=lambda: pid_seq2.pop(0) if pid_seq2 else [6001, 6002],
                ),
                patch.object(launcher, "collapse_wh6_child_pids", side_effect=lambda xs: list(xs)),
                patch.object(launcher.subprocess, "Popen", return_value=SimpleNamespace(pid=3124)),
                patch.object(launcher, "_enum_visible_windows", return_value=[]),
                patch.object(launcher.time, "monotonic", side_effect=_mono),
                patch.object(launcher.time, "sleep", side_effect=_sleep),
            ):
                with self.assertRaises(BridgeError) as ctx:
                    launcher.launch_and_login_wh6(exe_path=exe, credentials_file=cred, timeout=10.0)
                self.assertEqual(ctx.exception.code, "E_WH6_AMBIGUOUS_PROCESS")
                self.assertGreaterEqual(clock[0] - 100.0, 2.5)

    def test_launch_relaunches_on_startup_crash_up_to_limit(self) -> None:
        from types import SimpleNamespace

        from bridges.wh6.guard import WH6ProcessInfo, WH6SafetyError
        from contracts import BridgeError

        with tempfile.TemporaryDirectory() as tmp:
            exe = Path(tmp) / "mytrader_wh.exe"
            exe.write_bytes(b"MZ")
            cred = Path(tmp) / "cred.json"
            cred.write_text(json.dumps({"wh6_account": "13140000959", "wh6_password": "secret"}), encoding="utf-8")

            # Case 1: first two spawned processes crash with 0xC0000374 / 0xC0000005, third succeeds.
            spawned_procs = [
                SimpleNamespace(pid=101, poll=lambda: 0xC0000374),
                SimpleNamespace(pid=102, poll=lambda: 0xC0000005),
                SimpleNamespace(pid=103, poll=lambda: None),
            ]
            popen_calls = [0]

            def _fake_popen(*_args, **_kwargs):
                p = spawned_procs[popen_calls[0]]
                popen_calls[0] += 1
                return p

            pid_seq = [[], [], [], [103]]

            def _verify(pid=None, expected_account=None):
                if pid == 103:
                    return WH6ProcessInfo(
                        pid=103,
                        exe_path=str(exe),
                        main_hwnd=1001,
                        wh6_version="6.8.977",
                        masked_account="131*****959",
                        caption="WH6模拟 131*****959",
                    )
                raise WH6SafetyError("not ready")

            with (
                patch.object(launcher, "verify_simulation_process", side_effect=_verify),
                patch.object(launcher, "_find_wh6_pids", side_effect=lambda: pid_seq.pop(0) if pid_seq else [103]),
                patch.object(launcher, "collapse_wh6_child_pids", side_effect=lambda xs: list(xs)),
                patch.object(launcher.subprocess, "Popen", side_effect=_fake_popen),
                patch.object(launcher, "_enum_visible_windows", return_value=[]),
                patch.object(launcher, "_handle_prompt_dialogs", return_value=False),
                patch.object(launcher, "_find_trading_login_dialog", return_value=(None, {})),
                patch.object(launcher, "_ensure_post_login_account_window"),
                patch.object(launcher.time, "sleep"),
            ):
                info = launcher.launch_and_login_wh6(exe_path=exe, credentials_file=cred, timeout=15.0)
                self.assertEqual(info.pid, 103)
                self.assertEqual(popen_calls[0], 3)

            # Case 2: crashes continuously -> caps at 1 initial + 3 relaunches = 4 total Popen calls.
            clock = [100.0]
            all_crash_calls = [0]

            def _fake_crash_popen(*_args, **_kwargs):
                all_crash_calls[0] += 1
                return SimpleNamespace(pid=200 + all_crash_calls[0], poll=lambda: 0xC0000374)

            with (
                patch.object(launcher, "verify_simulation_process", side_effect=WH6SafetyError("not ready")),
                patch.object(launcher, "_find_wh6_pids", return_value=[]),
                patch.object(launcher, "collapse_wh6_child_pids", side_effect=lambda xs: list(xs)),
                patch.object(launcher.subprocess, "Popen", side_effect=_fake_crash_popen),
                patch.object(launcher, "_enum_visible_windows", return_value=[]),
                patch.object(launcher, "_handle_prompt_dialogs", return_value=False),
                patch.object(launcher, "_find_trading_login_dialog", return_value=(None, {})),
                patch.object(launcher.time, "monotonic", side_effect=lambda: clock[0]),
                patch.object(launcher.time, "sleep", side_effect=lambda s: clock.__setitem__(0, clock[0] + s)),
            ):
                with self.assertRaises(BridgeError) as ctx:
                    launcher.launch_and_login_wh6(exe_path=exe, credentials_file=cred, timeout=10.0)
                self.assertEqual(ctx.exception.code, "E_WH6_LOGIN_TIMEOUT")
                self.assertEqual(all_crash_calls[0], 4)

            # Case 3: exit code 0 (normal upgrade restart) does NOT trigger immediate relaunch.
            clock[0] = 100.0
            zero_calls = [0]

            def _fake_zero_popen(*_args, **_kwargs):
                zero_calls[0] += 1
                return SimpleNamespace(pid=300 + zero_calls[0], poll=lambda: 0)

            with (
                patch.object(launcher, "verify_simulation_process", side_effect=WH6SafetyError("not ready")),
                patch.object(launcher, "_find_wh6_pids", return_value=[]),
                patch.object(launcher, "collapse_wh6_child_pids", side_effect=lambda xs: list(xs)),
                patch.object(launcher.subprocess, "Popen", side_effect=_fake_zero_popen),
                patch.object(launcher, "_enum_visible_windows", return_value=[]),
                patch.object(launcher, "_handle_prompt_dialogs", return_value=False),
                patch.object(launcher, "_find_trading_login_dialog", return_value=(None, {})),
                patch.object(launcher.time, "monotonic", side_effect=lambda: clock[0]),
                patch.object(launcher.time, "sleep", side_effect=lambda s: clock.__setitem__(0, clock[0] + s)),
            ):
                with self.assertRaises(BridgeError) as ctx:
                    launcher.launch_and_login_wh6(exe_path=exe, credentials_file=cred, timeout=8.0)
                self.assertEqual(ctx.exception.code, "E_WH6_LOGIN_TIMEOUT")
                self.assertEqual(zero_calls[0], 1)

    def test_open_login_dialog_prefers_account_menu_over_ctrl_tilde(self) -> None:
        sent: list[tuple[int | None, int]] = []
        menu_calls: list[int] = []
        with (
            patch.object(launcher, "_ensure_main_window_foreground", return_value=True),
            patch.object(launcher, "_is_hwnd_pid_foreground", return_value=True),
            patch.object(launcher, "_release_stale_modifiers"),
            patch.object(
                launcher,
                "_summon_login_dialog_via_account_menu",
                side_effect=lambda hwnd: menu_calls.append(hwnd) or True,
            ),
            patch.object(launcher, "_send_key_combo", side_effect=lambda m, k: sent.append((m, k))),
            patch.object(launcher.time, "sleep"),
        ):
            self.assertTrue(launcher._open_trading_login_dialog(1001, attempt=0))
            self.assertEqual(menu_calls, [1001])
            self.assertEqual(sent, [])

    def test_summon_via_account_menu_uses_dynamic_command_id_and_dismisses_popup(self) -> None:
        from bridges.wh6.ui_tree import win32_adapter

        posted: list[tuple[int, int, int, int]] = []
        dismissed: list[tuple[int, int | None]] = []
        with (
            patch.object(win32_adapter.win32process, "GetWindowThreadProcessId", return_value=(1, 4242)),
            patch.object(win32_adapter, "find_toolbar_button_rect", return_value=(2002, (1327, 0, 1372, 36))),
            patch.object(
                win32_adapter.win32gui,
                "PostMessage",
                side_effect=lambda h, m, w, lp: posted.append((h, m, w, lp)),
            ),
            patch.object(win32_adapter, "find_popup_menu_hwnd", return_value=3003),
            patch.object(win32_adapter, "read_menu_command_id", return_value=36083),
            patch.object(
                win32_adapter,
                "dismiss_popup_menu",
                side_effect=lambda main_h, menu_h: dismissed.append((main_h, menu_h)),
            ),
            patch.object(win32_adapter.time, "sleep"),
        ):
            self.assertTrue(launcher._summon_login_dialog_via_account_menu(1001))
            self.assertEqual(dismissed, [(1001, 3003)])
            wm_cmds = [p for p in posted if p[1] == win32con.WM_COMMAND]
            self.assertEqual(wm_cmds, [(1001, win32con.WM_COMMAND, 36083, 0)])
            tb_clicks = [p for p in posted if p[0] == 2002 and p[1] in (win32con.WM_LBUTTONDOWN, win32con.WM_LBUTTONUP)]
            self.assertEqual(len(tb_clicks), 2)

    def test_summon_via_account_menu_returns_false_when_item_missing_or_disabled(self) -> None:
        from bridges.wh6.ui_tree import win32_adapter

        posted: list[tuple[int, int, int, int]] = []
        dismissed: list[tuple[int, int | None]] = []
        with (
            patch.object(win32_adapter.win32process, "GetWindowThreadProcessId", return_value=(1, 4242)),
            patch.object(win32_adapter, "find_toolbar_button_rect", return_value=(2002, (1327, 0, 1372, 36))),
            patch.object(
                win32_adapter.win32gui,
                "PostMessage",
                side_effect=lambda h, m, w, lp: posted.append((h, m, w, lp)),
            ),
            patch.object(win32_adapter, "find_popup_menu_hwnd", return_value=3003),
            patch.object(win32_adapter, "read_menu_command_id", return_value=None),
            patch.object(
                win32_adapter,
                "dismiss_popup_menu",
                side_effect=lambda main_h, menu_h: dismissed.append((main_h, menu_h)),
            ),
            patch.object(win32_adapter.time, "sleep"),
        ):
            self.assertFalse(launcher._summon_login_dialog_via_account_menu(1001))
            self.assertEqual(dismissed, [(1001, 3003)])
            self.assertEqual([p for p in posted if p[1] == win32con.WM_COMMAND], [])


if __name__ == "__main__":
    unittest.main()
