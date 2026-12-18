"""Unit tests for WorkbenchEngineController (calendar fail-closed, hot-update, safe shutdown)."""

from __future__ import annotations

import os
from pathlib import Path
import sys
import tempfile
import threading
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "src"))

from bridges.mock import MockBridge
from workbench.services.engine_controller import (
    WorkbenchEngineController,
    load_trading_calendar,
)


class EngineControllerTests(unittest.TestCase):
    def test_load_trading_calendar_fail_closed_on_missing_file(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg_path = Path(tmp) / "symbols.json"
            cal, diag, failed = load_trading_calendar(
                {"calendar_file": "does_not_exist.json"},
                cfg_path,
            )
            self.assertTrue(failed)
            self.assertIn("加载失败", diag)
            self.assertIsNotNone(cal)
            assert cal is not None
            self.assertFalse(cal.is_complete)

            cal_none, diag_none, failed_none = load_trading_calendar({}, cfg_path)
            self.assertIsNone(cal_none)
            self.assertFalse(failed_none)
            self.assertIn("未配置", diag_none)

    def test_request_shutdown_defers_when_thread_blocks_and_emits_ready_on_unblock(self) -> None:
        os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
        try:
            from PySide6.QtCore import QThread
            from PySide6.QtWidgets import QApplication
        except ImportError:
            self.skipTest("PySide6 is not installed")
            return

        app = QApplication.instance() or QApplication([])

        class _BlockingThread(QThread):
            def __init__(self) -> None:
                super().__init__()
                self.started_evt = threading.Event()
                self.release_evt = threading.Event()

            def run(self) -> None:
                self.started_evt.set()
                self.release_evt.wait(timeout=3.0)

        class _TrackedBridge(MockBridge):
            def __init__(self) -> None:
                super().__init__(auto_fill=True)
                self.disconnect_calls = 0
                self.watchdog_calls = 0

            def disconnect(self) -> bool:
                self.disconnect_calls += 1
                super().disconnect()
                return True

            def stop_watchdog(self) -> bool:
                self.watchdog_calls += 1
                return True

        with tempfile.TemporaryDirectory() as tmp:
            ctrl = WorkbenchEngineController({}, Path(tmp) / "cfg.json")
            ctrl.close_account_wait_ms = 40
            bridge = _TrackedBridge()

            ready_fired = []
            ctrl.deferred_close_ready.connect(lambda: ready_fired.append(True))

            th = _BlockingThread()
            ctrl.account_worker = th  # type: ignore[assignment]
            th.start()
            self.assertTrue(th.started_evt.wait(timeout=1.0))
            try:
                res1 = ctrl.request_shutdown(bridge)
                self.assertFalse(res1.completed)
                self.assertTrue(ctrl.closing_pending)
                self.assertEqual(bridge.disconnect_calls, 0)
                self.assertEqual(bridge.watchdog_calls, 1)
                self.assertIn("账户刷新线程", res1.pending_parts)
            finally:
                th.release_evt.set()
                th.wait(2000)

            app.processEvents()
            self.assertTrue(ready_fired)

            res2 = ctrl.request_shutdown(bridge)
            self.assertTrue(res2.completed)
            self.assertFalse(ctrl.closing_pending)
            self.assertEqual(bridge.disconnect_calls, 1)


if __name__ == "__main__":
    unittest.main()
