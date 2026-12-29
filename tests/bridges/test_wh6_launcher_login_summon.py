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

    def test_open_login_dialog_escalates_from_ctrl_tilde_to_esc_and_alt_1(self) -> None:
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

            # Attempt 3: ESC clear + Alt+1 (IME-immune fallback)
            sent.clear()
            self.assertTrue(launcher._open_trading_login_dialog(1001, attempt=3))
            self.assertEqual(sent, [(None, win32con.VK_ESCAPE), (win32con.VK_MENU, ord("1"))])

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


if __name__ == "__main__":
    unittest.main()
