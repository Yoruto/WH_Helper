"""Regression tests for safe shutdown, deferred-close timeout, and stale instance-lock recovery."""

from __future__ import annotations

import os
from pathlib import Path
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "src"))

from bridges.mock import MockBridge
from contracts import (
    HolderProcessStatus,
    InstanceAlreadyRunningError,
    InstanceLock,
    inspect_holder_process,
    terminate_stale_holder_process,
)
from workbench.services.engine_controller import WorkbenchEngineController


class ShutdownAndInstanceLockTests(unittest.TestCase):
    def test_deferred_close_timeout_emits_failed_when_thread_stays_blocked(self) -> None:
        os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
        from PySide6.QtCore import QThread
        from PySide6.QtWidgets import QApplication

        app = QApplication.instance() or QApplication([])

        class _BlockedThread(QThread):
            def __init__(self) -> None:
                super().__init__()
                self.started_evt = threading.Event()
                self.release_evt = threading.Event()

            def run(self) -> None:
                self.started_evt.set()
                self.release_evt.wait(timeout=3.0)

        with tempfile.TemporaryDirectory() as tmp:
            ctrl = WorkbenchEngineController({}, Path(tmp) / "cfg.json")
            ctrl.close_account_wait_ms = 20
            ctrl.close_deferred_timeout_ms = 60
            bridge = MockBridge(auto_fill=True)

            failed_msgs: list[str] = []
            ctrl.deferred_close_failed.connect(failed_msgs.append)

            th = _BlockedThread()
            ctrl.account_worker = th  # type: ignore[assignment]
            th.start()
            self.assertTrue(th.started_evt.wait(timeout=1.0))
            try:
                res = ctrl.request_shutdown(bridge)
                self.assertFalse(res.completed)
                self.assertTrue(ctrl.closing_pending)

                deadline = time.monotonic() + 1.5
                while time.monotonic() < deadline and not failed_msgs:
                    app.processEvents()
                    time.sleep(0.01)

                self.assertTrue(failed_msgs)
                self.assertIn("账户刷新线程", failed_msgs[0])
            finally:
                th.release_evt.set()
                th.wait(2000)

    def test_close_event_releases_instance_locks_immediately_on_clean_shutdown(self) -> None:
        os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
        from PySide6.QtWidgets import QApplication
        from workbench.app import StrategyWorkbench

        app = QApplication.instance() or QApplication([])

        with tempfile.TemporaryDirectory() as tmp:
            state_path = Path(tmp) / "state.json"
            lock1 = InstanceLock(state_path, lock_dir=Path(tmp) / ".locks")
            lock1.acquire()
            self.assertTrue(lock1.is_acquired)

            cfg_path = Path(tmp) / "runtime.json"
            cfg_path.write_text('{"bridge": "mock", "symbols": []}', encoding="utf-8")
            win = StrategyWorkbench(
                config_path=cfg_path,
                bridge=MockBridge(auto_fill=True),
                auto_refresh_ms=0,
            )
            win._instance_lock = lock1
            try:
                win.close()
                app.processEvents()
                self.assertFalse(lock1.is_acquired)
            finally:
                lock1.release()

    def test_force_close_keeps_locks_until_process_exit_when_worker_is_blocked(self) -> None:
        os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
        from PySide6.QtCore import QThread
        from PySide6.QtWidgets import QApplication
        from workbench.app import StrategyWorkbench

        app = QApplication.instance() or QApplication([])

        class _BlockedThread(QThread):
            def __init__(self) -> None:
                super().__init__()
                self.started_evt = threading.Event()
                self.release_evt = threading.Event()

            def run(self) -> None:
                self.started_evt.set()
                self.release_evt.wait(timeout=3.0)

        with tempfile.TemporaryDirectory() as tmp:
            state_path = Path(tmp) / "state.json"
            lock1 = InstanceLock(state_path, lock_dir=Path(tmp) / ".locks")
            lock1.acquire()

            cfg_path = Path(tmp) / "runtime.json"
            cfg_path.write_text('{"bridge": "mock", "symbols": []}', encoding="utf-8")
            win = StrategyWorkbench(
                config_path=cfg_path,
                bridge=MockBridge(auto_fill=True),
                auto_refresh_ms=0,
            )
            win._instance_lock = lock1
            th = _BlockedThread()
            win._engine_ctrl.account_worker = th  # type: ignore[assignment]
            win._engine_ctrl._deferred_close_timeout_timer.start(5000)
            th.start()
            self.assertTrue(th.started_evt.wait(timeout=1.0))
            try:
                win.force_close()
                app.processEvents()
                # OS locks must remain held until the process itself exits so a new instance
                # cannot race against the still-blocked worker/COM thread.
                self.assertTrue(lock1.is_acquired)
                self.assertTrue(win._keep_locks_until_exit)
                self.assertTrue(win._force_closing)
                self.assertFalse(win._engine_ctrl._deferred_close_timeout_timer.isActive())
            finally:
                th.release_evt.set()
                th.wait(2000)
                lock1.release()

    def test_inspect_and_terminate_safety_guards(self) -> None:
        # Never treat current PID or empty metadata as a stale external holder.
        self.assertFalse(inspect_holder_process(None).alive)
        self.assertFalse(inspect_holder_process({"pid": os.getpid()}).alive)

        # Never terminate a process that still has a visible window or is not WH_Helper.
        with mock.patch(
            "contracts.instance_lock.inspect_holder_process",
            return_value=HolderProcessStatus(pid=99999, alive=True, is_wh_helper=True, visible_hwnd=12345),
        ):
            self.assertFalse(terminate_stale_holder_process(99999))

        with mock.patch(
            "contracts.instance_lock.inspect_holder_process",
            return_value=HolderProcessStatus(pid=99999, alive=True, is_wh_helper=False, visible_hwnd=None),
        ):
            self.assertFalse(terminate_stale_holder_process(99999))

    def test_handle_instance_lock_conflict_activates_visible_window(self) -> None:
        from workbench.app import _handle_instance_lock_conflict

        exc = InstanceAlreadyRunningError("busy", holder_info={"pid": 43210})
        lock_mock = mock.MagicMock()
        with (
            mock.patch.dict(os.environ, {"QT_QPA_PLATFORM": "windows"}),
            mock.patch(
                "workbench.app.inspect_holder_process",
                return_value=HolderProcessStatus(
                    pid=43210, alive=True, is_wh_helper=True, visible_hwnd=7788, window_title="WH_Helper"
                ),
            ),
            mock.patch("workbench.app.activate_holder_window") as mock_activate,
            mock.patch("workbench.app.QMessageBox.information") as mock_info,
        ):
            reacquired = _handle_instance_lock_conflict(exc, lock_mock, None)
            self.assertFalse(reacquired)
            mock_activate.assert_called_once_with(7788)
            mock_info.assert_called_once()

    def test_handle_instance_lock_conflict_cleans_headless_zombie_and_reacquires(self) -> None:
        from workbench.app import _handle_instance_lock_conflict

        exc = InstanceAlreadyRunningError("busy", holder_info={"pid": 43211})
        lock_mock = mock.MagicMock()

        class _FakeBox:
            class Icon:
                Warning = 2

            class ButtonRole:
                AcceptRole = 0
                RejectRole = 1

            def __init__(self) -> None:
                self._buttons: list[tuple[str, object]] = []

            def setIcon(self, _icon) -> None:
                pass

            def setWindowTitle(self, _title: str) -> None:
                pass

            def setText(self, _text: str) -> None:
                pass

            def addButton(self, text: str, _role) -> object:
                btn = object()
                self._buttons.append((text, btn))
                return btn

            def setDefaultButton(self, _btn) -> None:
                pass

            def exec(self) -> int:
                return 0

            def clickedButton(self) -> object:
                return self._buttons[0][1]

        with (
            mock.patch.dict(os.environ, {"QT_QPA_PLATFORM": "windows"}),
            mock.patch(
                "workbench.app.inspect_holder_process",
                return_value=HolderProcessStatus(
                    pid=43211, alive=True, is_wh_helper=True, visible_hwnd=None, create_time=1234.5
                ),
            ),
            mock.patch("workbench.app.QMessageBox", _FakeBox),
            mock.patch("workbench.app.terminate_stale_holder_process", return_value=True) as mock_term,
        ):
            reacquired = _handle_instance_lock_conflict(exc, lock_mock, None)
            self.assertTrue(reacquired)
            mock_term.assert_called_once_with(
                43211,
                timeout=3.0,
                holder_info={"pid": 43211},
                expected_create_time=1234.5,
            )
            lock_mock.acquire.assert_called_once()

    def test_is_wh_helper_process_info_strict_matching(self) -> None:
        from contracts.instance_lock import _is_wh_helper_process_info

        # Valid WH_Helper entries.
        self.assertTrue(_is_wh_helper_process_info("WH_Helper.exe", [r"D:\app\WH_Helper.exe"]))
        self.assertTrue(
            _is_wh_helper_process_info(
                "pythonw.exe", [r"D:\app\runtime\pythonw.exe", "-X", "utf8", r"D:\app\runtime\launch_green.py"]
            )
        )
        self.assertTrue(
            _is_wh_helper_process_info(
                "python.exe", ["python.exe", "-X", "utf8", r"E:\WH_Helper\scripts\run_wh6_workbench.py"]
            )
        )
        self.assertTrue(_is_wh_helper_process_info("python3", ["python3", "-m", "workbench"]))

        # Unrelated processes that previously triggered false positives.
        self.assertFalse(_is_wh_helper_process_info("notepad.exe", ["notepad.exe", r"E:\WH_Helper\README.md"]))
        self.assertFalse(_is_wh_helper_process_info("python.exe", ["python.exe", "my_workbench.py"]))
        self.assertFalse(_is_wh_helper_process_info("python.exe", ["python.exe", "-m", "unittest", "tests/workbench"]))
        self.assertFalse(
            _is_wh_helper_process_info(
                "python.exe", ["python.exe", r"E:\WH_Helper\src\strategy_core\market\ctp_worker.py"]
            )
        )
        self.assertFalse(_is_wh_helper_process_info("WH_Helper_Setup.exe", [r"D:\WH_Helper_Setup.exe"]))

    def test_inspect_holder_rejects_recycled_pid_by_started_at(self) -> None:
        from datetime import datetime, timedelta, timezone

        beijing = timezone(timedelta(hours=8))
        lock_time = datetime(2026, 12, 24, 10, 0, 0, tzinfo=beijing)
        fake_proc = mock.MagicMock()
        fake_proc.is_running.return_value = True
        fake_proc.status.return_value = "running"
        fake_proc.create_time.return_value = lock_time.timestamp() + 120.0
        fake_proc.name.return_value = "pythonw.exe"
        fake_proc.cmdline.return_value = ["pythonw.exe", r"D:\app\scripts\run_wh6_workbench.py"]

        with mock.patch("psutil.Process", return_value=fake_proc):
            status = inspect_holder_process({"pid": 54321, "started_at": lock_time.isoformat(timespec="seconds")})
        self.assertFalse(status.alive)
        self.assertFalse(status.is_wh_helper)

    def test_terminate_handles_access_denied_no_such_process_and_create_time_mismatch(self) -> None:
        import psutil

        verified = HolderProcessStatus(pid=55555, alive=True, is_wh_helper=True, visible_hwnd=None, create_time=1000.0)
        with (
            mock.patch("contracts.instance_lock.inspect_holder_process", return_value=verified),
            mock.patch("psutil.Process", side_effect=psutil.AccessDenied(55555)),
        ):
            self.assertFalse(terminate_stale_holder_process(55555, expected_create_time=1000.0))

        with (
            mock.patch("contracts.instance_lock.inspect_holder_process", return_value=verified),
            mock.patch("psutil.Process", side_effect=psutil.NoSuchProcess(55555)),
        ):
            self.assertTrue(terminate_stale_holder_process(55555, expected_create_time=1000.0))

        mismatch_proc = mock.MagicMock()
        mismatch_proc.create_time.return_value = 2000.0
        with (
            mock.patch("contracts.instance_lock.inspect_holder_process", return_value=verified),
            mock.patch("psutil.Process", return_value=mismatch_proc),
        ):
            self.assertFalse(terminate_stale_holder_process(55555, expected_create_time=1000.0))
        mismatch_proc.terminate.assert_not_called()

    def test_user32_window_api_declares_hwnd_argtypes(self) -> None:
        from ctypes import wintypes
        from contracts.instance_lock import _configure_user32_window_api

        fake_user32 = mock.MagicMock()
        _configure_user32_window_api(fake_user32)
        self.assertEqual(fake_user32.IsWindowVisible.argtypes, [wintypes.HWND])
        self.assertEqual(fake_user32.IsIconic.argtypes, [wintypes.HWND])
        self.assertEqual(fake_user32.SetForegroundWindow.argtypes, [wintypes.HWND])
        self.assertEqual(fake_user32.GetWindowTextLengthW.argtypes, [wintypes.HWND])

    def test_exit_watchdog_exits_even_if_logging_shutdown_blocks(self) -> None:
        from contracts.instance_lock import arm_process_exit_watchdog

        release_log = threading.Event()
        exited = threading.Event()
        exit_codes: list[int] = []

        def _stuck_shutdown() -> None:
            release_log.wait(timeout=5.0)

        def _fake_exit(code: int) -> None:
            exit_codes.append(code)
            exited.set()

        with (
            mock.patch("logging.shutdown", side_effect=_stuck_shutdown),
            mock.patch("os._exit", side_effect=_fake_exit),
        ):
            arm_process_exit_watchdog(7, timeout_seconds=0.2)
            self.assertTrue(exited.wait(timeout=1.5))
            self.assertEqual(exit_codes, [7])
            release_log.set()

    def test_deferred_close_failed_updates_title_when_waiting_and_skips_reentry(self) -> None:
        os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
        from PySide6.QtWidgets import QApplication
        from workbench.app import StrategyWorkbench

        QApplication.instance() or QApplication([])
        with tempfile.TemporaryDirectory() as tmp:
            cfg_path = Path(tmp) / "runtime.json"
            cfg_path.write_text('{"bridge": "mock", "symbols": []}', encoding="utf-8")
            win = StrategyWorkbench(
                config_path=cfg_path,
                bridge=MockBridge(auto_fill=True),
                auto_refresh_ms=0,
            )
            win._engine_ctrl.closing_pending = True

            class _WaitBox:
                class Icon:
                    Warning = 2

                class ButtonRole:
                    DestructiveRole = 2
                    RejectRole = 1

                calls = 0

                def __init__(self, _parent=None) -> None:
                    self._buttons: list[object] = []

                def setIcon(self, _icon) -> None:
                    pass

                def setWindowTitle(self, _title: str) -> None:
                    pass

                def setText(self, _text: str) -> None:
                    pass

                def addButton(self, _text: str, _role) -> object:
                    btn = object()
                    self._buttons.append(btn)
                    return btn

                def exec(self) -> int:
                    _WaitBox.calls += 1
                    # Simulate re-entrant notification while dialog is open.
                    win._on_deferred_close_failed("duplicate")
                    return 0

                def clickedButton(self) -> object:
                    return self._buttons[1]

            with (
                mock.patch.object(win, "_is_interactive_ui", return_value=True),
                mock.patch("workbench.app.QMessageBox", _WaitBox),
            ):
                win._on_deferred_close_failed("blocked")

            self.assertEqual(_WaitBox.calls, 1)
            self.assertIn("退出受阻", win.windowTitle())
            self.assertFalse(win._deferred_close_dialog_open)
            self.assertFalse(win._force_closing)


if __name__ == "__main__":
    unittest.main()
