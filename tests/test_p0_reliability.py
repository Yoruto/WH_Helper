"""Tests for P0 reliability primitives: InstanceLock, hardened StateStore, and rotating logging."""

from __future__ import annotations

import json
import logging
from pathlib import Path
import tempfile
import threading
import unittest

from contracts import (
    InstanceAlreadyRunningError,
    InstanceLock,
    close_runtime_logging,
    configure_runtime_logging,
    infer_log_level_from_message,
    redact_sensitive_text,
)
from strategy_core.state import (
    CURRENT_STATE_SCHEMA_VERSION,
    StateStore,
    StateStoreError,
    default_symbol_state,
)


class InstanceLockTests(unittest.TestCase):
    def test_same_target_blocks_second_lock_and_allows_reacquire(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            state = root / ".local" / "wh6-bridge" / "state.json"
            lock1 = InstanceLock(state, app_root_dir=root)
            lock2 = InstanceLock(state, app_root_dir=root)
            lock1.acquire()
            try:
                self.assertTrue(lock1.is_acquired)
                self.assertTrue(lock1.identity.meta_path.is_file())
                with self.assertRaises(InstanceAlreadyRunningError) as ctx:
                    lock2.acquire()
                self.assertIn("state.json", str(ctx.exception))
            finally:
                lock1.release()
            self.assertFalse(lock1.identity.meta_path.exists())
            with lock2:
                self.assertTrue(lock2.is_acquired)

    def test_isolated_state_files_can_run_in_parallel(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            wh6_state = root / ".local" / "wh6-bridge" / "state.json"
            mock_state = root / ".local" / "mock-bridge" / "state.json"
            with InstanceLock(wh6_state, app_root_dir=root) as l1, InstanceLock(mock_state, app_root_dir=root) as l2:
                self.assertTrue(l1.is_acquired)
                self.assertTrue(l2.is_acquired)
                self.assertNotEqual(l1.identity.key, l2.identity.key)


class StateStoreHardeningTests(unittest.TestCase):
    def test_save_writes_versioned_envelope_and_rotates_backups(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "state.json"
            store = StateStore(path, backup_count=3)
            for i in range(4):
                st = default_symbol_state()
                st["daily_orders_count"] = i
                store.save({"rb2510": st})

            raw = json.loads(path.read_text(encoding="utf-8"))
            self.assertEqual(raw["schema_version"], CURRENT_STATE_SCHEMA_VERSION)
            self.assertIn("updated_at", raw)
            self.assertEqual(raw["symbols"]["rb2510"]["daily_orders_count"], 3)

            backups = store.available_backups()
            self.assertEqual(len(backups), 3)
            bak0 = json.loads(backups[0].read_text(encoding="utf-8"))
            self.assertEqual(bak0["symbols"]["rb2510"]["daily_orders_count"], 2)

            meta = store.read_metadata()
            self.assertEqual(meta["schema_version"], CURRENT_STATE_SCHEMA_VERSION)
            self.assertEqual(meta["backup_count"], 3)
            self.assertEqual(meta["symbol_count"], 1)
            self.assertFalse(meta["corrupted"])

    def test_loads_legacy_v0_format_and_upgrades_on_save(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "state.json"
            legacy = {"rb2510": {"trading_day": "2026-12-19", "daily_orders_count": 2}}
            path.write_text(json.dumps(legacy), encoding="utf-8")

            store = StateStore(path)
            loaded = store.load()
            self.assertEqual(loaded["rb2510"]["daily_orders_count"], 2)
            self.assertIsNone(loaded["rb2510"]["pending_order"])

            store.save(loaded)
            upgraded = json.loads(path.read_text(encoding="utf-8"))
            self.assertEqual(upgraded["schema_version"], CURRENT_STATE_SCHEMA_VERSION)
            self.assertEqual(upgraded["symbols"]["rb2510"]["daily_orders_count"], 2)
            self.assertEqual(len(store.available_backups()), 1)

    def test_corrupted_file_raises_without_overwriting_and_reports_backups(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "state.json"
            store = StateStore(path)
            store.save({"rb2510": default_symbol_state()})
            store.save({"rb2510": default_symbol_state() | {"daily_orders_count": 5}})

            path.write_text("{corrupt-json", encoding="utf-8")
            with self.assertRaises(StateStoreError) as ctx:
                store.load()
            self.assertGreaterEqual(len(ctx.exception.backup_paths), 1)
            self.assertEqual(path.read_text(encoding="utf-8"), "{corrupt-json")
            self.assertTrue(store.read_metadata()["corrupted"])

    def test_future_schema_version_is_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "state.json"
            path.write_text(
                json.dumps({"schema_version": CURRENT_STATE_SCHEMA_VERSION + 99, "symbols": {}}),
                encoding="utf-8",
            )
            store = StateStore(path)
            with self.assertRaises(StateStoreError):
                store.load()


class LoggingSetupTests(unittest.TestCase):
    def test_rotation_redaction_and_no_duplicate_handlers(self) -> None:
        logger_name = "wh_helper.test_rotation"
        with tempfile.TemporaryDirectory() as tmp:
            log_path = Path(tmp) / "app.log"
            try:
                logger1 = configure_runtime_logging(
                    log_path,
                    max_bytes=1200,
                    backup_count=2,
                    logger_name=logger_name,
                    install_hooks=False,
                )
                logger2 = configure_runtime_logging(
                    log_path,
                    max_bytes=1200,
                    backup_count=2,
                    logger_name=logger_name,
                    install_hooks=False,
                )
                self.assertIs(logger1, logger2)
                self.assertEqual(len(logger1.handlers), 1)

                logger1.info(
                    "webhook=https://oapi.dingtalk.com/robot/send?access_token=SECRET123&sign=SIG456 password=MyPass"
                )
                for idx in range(40):
                    logger1.info("payload-%03d %s", idx, "x" * 80)
                for h in logger1.handlers:
                    h.flush()

                rotated = sorted(Path(tmp).glob("app.log*"))
                self.assertGreaterEqual(len(rotated), 2)
                self.assertLessEqual(len(rotated), 3)

                all_text = "\n".join(p.read_text(encoding="utf-8") for p in rotated)
                self.assertNotIn("SECRET123", all_text)
                self.assertNotIn("SIG456", all_text)
                self.assertNotIn("MyPass", all_text)
            finally:
                close_runtime_logging(logger_name)

    def test_level_inference_and_redaction_helper(self) -> None:
        self.assertEqual(infer_log_level_from_message("[ERROR] boom"), logging.ERROR)
        self.assertEqual(infer_log_level_from_message("[WARN] care"), logging.WARNING)
        self.assertEqual(infer_log_level_from_message("normal line"), logging.INFO)
        masked = redact_sensitive_text("token=abc123&access_token=xyz789")
        self.assertNotIn("abc123", masked)
        self.assertNotIn("xyz789", masked)

    def test_thread_safety_of_state_store_save(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "state.json"
            store = StateStore(path)
            errors: list[Exception] = []

            def worker(idx: int) -> None:
                try:
                    for j in range(5):
                        store.save({"rb2510": default_symbol_state() | {"daily_orders_count": idx * 10 + j}})
                except Exception as exc:
                    errors.append(exc)

            threads = [threading.Thread(target=worker, args=(i,)) for i in range(2)]
            for t in threads:
                t.start()
            for t in threads:
                t.join()
            self.assertEqual(errors, [])
            loaded = store.load()
            self.assertIn("rb2510", loaded)

    def test_b05_wh6_terminal_fixed_lock_blocks_copied_dir(self) -> None:
        from contracts import build_wh6_terminal_lock_identity

        with tempfile.TemporaryDirectory() as tmp1, tempfile.TemporaryDirectory() as tmp2:
            lock_dir = Path(tmp1) / "shared_locks"
            id1 = build_wh6_terminal_lock_identity(lock_dir=lock_dir)
            id2 = build_wh6_terminal_lock_identity(lock_dir=lock_dir)
            self.assertEqual(id1.mutex_name, id2.mutex_name)

            # Even from two completely different app roots/state files, WH6 fixed lock prevents dual writers
            l1 = InstanceLock(Path(tmp1) / "state.json", identity=id1)
            l2 = InstanceLock(Path(tmp2) / "state.json", identity=id2)
            l1.acquire()
            try:
                with self.assertRaises(InstanceAlreadyRunningError):
                    l2.acquire()
                # Isolated mock lock is unaffected
                mock_lock = InstanceLock(Path(tmp2) / "mock_state.json", app_root_dir=tmp2)
                mock_lock.acquire()
                mock_lock.release()
            finally:
                l1.release()

            l2.acquire()
            l2.release()

    def test_b06_dirty_skip_backup_interval_and_backup_failure_non_blocking(self) -> None:
        from unittest.mock import patch

        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "state.json"
            store = StateStore(path, backup_count=3, backup_interval_seconds=300.0)
            st = default_symbol_state()
            st["daily_orders_count"] = 1

            self.assertTrue(store.save_if_dirty({"rb2510": st}))
            # Unchanged payload must skip disk write when calling save_if_dirty
            self.assertFalse(store.save_if_dirty({"rb2510": dict(st)}))

            # Changing state writes primary file, but throttles backup rotation within 300s
            st["daily_orders_count"] = 2
            self.assertTrue(store.save_if_dirty({"rb2510": st}))
            self.assertEqual(len(store.available_backups()), 1)

            # force_backup=True rotates backup immediately
            st["daily_orders_count"] = 3
            self.assertTrue(store.save({"rb2510": st}, force_backup=True))
            self.assertEqual(len(store.available_backups()), 2)

            # Backup rotation failure must NOT prevent saving primary state file
            st["daily_orders_count"] = 4
            with patch("strategy_core.state.store._rotate_backup", side_effect=OSError("disk locked")):
                self.assertTrue(store.save({"rb2510": st}, force=True, force_backup=True))
            self.assertEqual(store.load()["rb2510"]["daily_orders_count"], 4)


if __name__ == "__main__":
    unittest.main()
