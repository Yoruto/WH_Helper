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

    def test_force_close_releases_locks_even_when_worker_is_blocked(self) -> None:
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
            th.start()
            self.assertTrue(th.started_evt.wait(timeout=1.0))
            try:
                win.force_close()
                app.processEvents()
                self.assertFalse(lock1.is_acquired)
                self.assertTrue(win._force_closing)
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
                return_value=HolderProcessStatus(pid=43211, alive=True, is_wh_helper=True, visible_hwnd=None),
            ),
            mock.patch("workbench.app.QMessageBox", _FakeBox),
            mock.patch("workbench.app.terminate_stale_holder_process", return_value=True) as mock_term,
        ):
            reacquired = _handle_instance_lock_conflict(exc, lock_mock, None)
            self.assertTrue(reacquired)
            mock_term.assert_called_once_with(43211, timeout=3.0)
            lock_mock.acquire.assert_called_once()


if __name__ == "__main__":
    unittest.main()
