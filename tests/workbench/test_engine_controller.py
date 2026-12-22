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

    def test_rr09_bridge_only_disconnect_timeout_retries_bounded_and_handles_recovery_or_exhaustion(self) -> None:
        os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
        try:
            from PySide6.QtWidgets import QApplication
        except ImportError:
            self.skipTest("PySide6 is not installed")
            return

        import time

        app = QApplication.instance() or QApplication([])

        class _FlakyDisconnectBridge(MockBridge):
            def __init__(self, fail_times: int) -> None:
                super().__init__(auto_fill=True)
                self.fail_times = fail_times
                self.calls = 0

            def disconnect(self) -> bool:
                self.calls += 1
                if self.calls <= self.fail_times:
                    return False
                super().disconnect()
                return True

        with tempfile.TemporaryDirectory() as tmp:
            # (a) Workers already exited; bridge.disconnect fails twice then succeeds -> emits deferred_close_ready
            ctrl = WorkbenchEngineController({}, Path(tmp) / "cfg.json")
            ctrl.close_bridge_retry_interval_ms = 20
            ctrl.close_bridge_max_retries = 5
            bridge_ok = _FlakyDisconnectBridge(fail_times=2)
            ready = []
            ctrl.deferred_close_ready.connect(lambda: ready.append(True))

            res1 = ctrl.request_shutdown(bridge_ok)
            self.assertFalse(res1.completed)
            self.assertTrue(ctrl.closing_pending)
            self.assertIn("Bridge/Watchdog", res1.pending_parts)
            # While closing_pending, start_engine MUST be refused
            self.assertFalse(ctrl.start_engine({"symbols": [], "trade": {}}, bridge=bridge_ok))

            deadline = time.monotonic() + 1.5
            while time.monotonic() < deadline and not ready:
                app.processEvents()
                time.sleep(0.01)
            self.assertTrue(ready)
            self.assertGreaterEqual(bridge_ok.calls, 3)

            # (b) Persistent disconnect failure exhausts bounded retries -> emits deferred_close_failed, never pretends exited
            ctrl2 = WorkbenchEngineController({}, Path(tmp) / "cfg2.json")
            ctrl2.close_bridge_retry_interval_ms = 15
            ctrl2.close_bridge_max_retries = 3
            bridge_stuck = _FlakyDisconnectBridge(fail_times=99)
            failed_msgs: list[str] = []
            ready2: list[bool] = []
            ctrl2.deferred_close_failed.connect(lambda m: failed_msgs.append(m))
            ctrl2.deferred_close_ready.connect(lambda: ready2.append(True))

            res_stuck = ctrl2.request_shutdown(bridge_stuck)
            self.assertFalse(res_stuck.completed)
            deadline2 = time.monotonic() + 1.5
            while time.monotonic() < deadline2 and not failed_msgs:
                app.processEvents()
                time.sleep(0.01)
            self.assertTrue(failed_msgs)
            self.assertFalse(ready2)
            self.assertTrue(ctrl2.closing_pending)
            self.assertFalse(ctrl2.start_engine({"symbols": [], "trade": {}}, bridge=bridge_stuck))
            self.assertEqual(bridge_stuck.calls, 1 + 3)

    def test_b04_engine_auto_restart_respects_desired_running_and_stop(self) -> None:
        os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
        try:
            from PySide6.QtCore import QThread
            from PySide6.QtWidgets import QApplication
        except ImportError:
            self.skipTest("PySide6 is not installed")
            return

        import time
        from unittest.mock import patch

        app = QApplication.instance() or QApplication([])

        class _BoomWorker(QThread):
            def __init__(self, fail: bool) -> None:
                super().__init__()
                self.fail = fail
                self.stop_requested = False

            def request_stop(self) -> None:
                self.stop_requested = True

            def run(self) -> None:
                pass

        with tempfile.TemporaryDirectory() as tmp:
            ctrl = WorkbenchEngineController({}, Path(tmp) / "cfg.json")
            ctrl.restart_backoff_seconds = (0.02, 0.04)
            bridge = MockBridge(auto_fill=True)

            spawned: list[object] = []
            crashed: list[str] = []
            restarting: list[tuple[int, float, str]] = []
            ctrl.engine_crashed.connect(crashed.append)
            ctrl.engine_restarting.connect(lambda n, d, r: restarting.append((n, d, r)))

            def _fake_spawn(cfg, *, bridge):
                w = _BoomWorker(fail=len(spawned) == 0)
                spawned.append(w)
                ctrl.engine_worker = w  # type: ignore[assignment]
                return w

            with patch.object(ctrl, "_spawn_worker", side_effect=_fake_spawn):
                self.assertTrue(ctrl.start_engine({"symbols": [], "trade": {}}, bridge=bridge))
                self.assertTrue(ctrl.desired_running)
                self.assertEqual(len(spawned), 1)

                # Simulate unexpected worker crash -> schedules auto restart
                ctrl._on_worker_exited_unexpectedly("boom", False)
                self.assertEqual(crashed, ["boom"])
                self.assertTrue(ctrl.desired_running)

                deadline = time.monotonic() + 1.0
                while time.monotonic() < deadline and len(spawned) < 2:
                    app.processEvents()
                    time.sleep(0.01)
                self.assertEqual(len(spawned), 2)
                self.assertEqual(len(restarting), 1)
                self.assertEqual(restarting[0][0], 1)

                # Explicit stop while crash-restart pending cancels recovery immediately
                ctrl._on_worker_exited_unexpectedly("boom2", False)
                self.assertTrue(ctrl.stop_engine())
                self.assertFalse(ctrl.desired_running)
                time.sleep(0.08)
                app.processEvents()
                self.assertEqual(len(spawned), 2)

                # Fatal state error clears desired_running and does NOT schedule auto restart
                self.assertTrue(ctrl.start_engine({"symbols": [], "trade": {}}, bridge=bridge))
                ctrl._on_worker_exited_unexpectedly("corrupt state", True)
                self.assertFalse(ctrl.desired_running)
                time.sleep(0.08)
                app.processEvents()
                self.assertEqual(len(spawned), 3)

    def test_start_stop_and_shutdown_toggle_bridge_auto_relaunch(self) -> None:
        from unittest.mock import patch
        from workbench.services.engine_controller import WorkbenchEngineController

        class _RelaunchSpyBridge(MockBridge):
            def __init__(self) -> None:
                super().__init__(auto_fill=True)
                self.relaunch_calls: list[bool] = []

            def set_auto_relaunch_enabled(self, enabled: bool) -> None:
                self.relaunch_calls.append(bool(enabled))

        class _IdleWorker:
            def isRunning(self) -> bool:
                return False

            def request_stop(self) -> None:
                pass

            def wait(self, _ms: int = 0) -> bool:
                return True

        with tempfile.TemporaryDirectory() as tmp:
            ctrl = WorkbenchEngineController({}, Path(tmp) / "cfg.json")
            bridge = _RelaunchSpyBridge()

            def _fake_spawn(_cfg, *, bridge):
                w = _IdleWorker()
                ctrl.engine_worker = w  # type: ignore[assignment]
                return w

            with patch.object(ctrl, "_spawn_worker", side_effect=_fake_spawn):
                self.assertTrue(ctrl.start_engine({"symbols": [], "trade": {}}, bridge=bridge))
                self.assertEqual(bridge.relaunch_calls, [True])

                # Stop disables auto-relaunch
                self.assertTrue(ctrl.stop_engine())
                self.assertEqual(bridge.relaunch_calls, [True, False])

                # Restart and shutdown also disables auto-relaunch
                self.assertTrue(ctrl.start_engine({"symbols": [], "trade": {}}, bridge=bridge))
                res = ctrl.request_shutdown(bridge)
                self.assertTrue(res.completed)
                self.assertEqual(bridge.relaunch_calls, [True, False, True, False])


if __name__ == "__main__":
    unittest.main()
