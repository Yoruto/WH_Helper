"""Tests for DingTalk notifications (ref OnlineTrader) and sanitized diagnostics bundle export."""

from __future__ import annotations

import json
from pathlib import Path
import tempfile
import threading
import unittest
from urllib.error import HTTPError
from urllib.parse import parse_qs, urlsplit
import zipfile

from strategy_core.state import StateStore, default_symbol_state
from workbench.services.diagnostics_bundle import export_diagnostics_bundle
from workbench.services.dingtalk import (
    DingTalkNotifier,
    DingTalkSettings,
    DingTalkSettingsError,
    _signed_url,
    send_dingtalk,
)

_VALID_WEBHOOK = "https://oapi.dingtalk.com/robot/send?access_token=abc123def456"


class _FakeVault:
    def __init__(self) -> None:
        self.data: dict[str, dict[str, str]] = {}

    def put(self, target: str, username: str, password: str) -> None:
        self.data[target] = {"username": username, "password": password}

    def get(self, target: str) -> dict[str, str]:
        return dict(self.data.get(target, {}))

    def delete(self, target: str) -> None:
        self.data.pop(target, None)


class DingTalkServiceTests(unittest.TestCase):
    def test_settings_parse_validation(self) -> None:
        cfg = DingTalkSettings.parse(True, _VALID_WEBHOOK, "SEC_test", "13800138000, +8613900139000", 15)
        self.assertTrue(cfg.enabled)
        self.assertEqual(cfg.mobiles, ("13800138000", "+8613900139000"))
        self.assertEqual(cfg.throttle_seconds, 15)
        self.assertNotIn("abc123def456", repr(cfg))

        for bad_args in (
            (True, "", "", "", 10),
            (True, "http://oapi.dingtalk.com/robot/send?access_token=abc", "", "", 10),
            (True, "https://evil.example/robot/send?access_token=abc", "", "", 10),
            (True, "https://oapi.dingtalk.com/robot/send?access_token=abc&extra=1", "", "", 10),
            (True, _VALID_WEBHOOK, "", "not-a-phone", 10),
            (True, _VALID_WEBHOOK, "", "", -1),
        ):
            with self.assertRaises(DingTalkSettingsError):
                DingTalkSettings.parse(*bad_args)

    def test_signed_url_and_send_results_are_credential_free(self) -> None:
        cfg = DingTalkSettings.parse(True, _VALID_WEBHOOK, "SEC_secret", "13800138000", 5)
        signed = _signed_url(cfg, 1700000000000)
        parsed = parse_qs(urlsplit(signed).query)
        self.assertEqual(parsed["timestamp"], ["1700000000000"])
        self.assertTrue(parsed["sign"][0])

        captured: dict[str, object] = {}

        def _fake_ok(url: str, payload: dict[str, object], timeout: float) -> dict[str, object]:
            captured["url"] = url
            captured["payload"] = payload
            captured["timeout"] = timeout
            return {"errcode": 0, "errmsg": "ok"}

        ok, msg = send_dingtalk(cfg, "hello", post=_fake_ok, clock=lambda: 1700000000.0)
        self.assertTrue(ok)
        self.assertEqual(msg, "发送成功")
        self.assertEqual(captured["timeout"], 8)

        ok, msg = send_dingtalk(cfg, "hello", post=lambda *_: {"errcode": 310000}, clock=lambda: 1.0)
        self.assertFalse(ok)
        self.assertIn("310000", msg)

        def _raise_http(url: str, payload: dict[str, object], timeout: float) -> dict[str, object]:
            raise HTTPError(url, 403, "Forbidden", None, None)

        ok, msg = send_dingtalk(cfg, "hello", post=_raise_http, clock=lambda: 1.0)
        self.assertFalse(ok)
        self.assertEqual(msg, "HTTP 403")
        self.assertNotIn("abc123def456", msg)

    def test_notifier_throttle_vault_and_async_delivery(self) -> None:
        vault = _FakeVault()
        sent: list[str] = []
        done = threading.Event()
        now = [100.0]

        def _fake_sender(cfg: DingTalkSettings, message: str) -> tuple[bool, str]:
            sent.append(message)
            done.set()
            return True, "发送成功"

        notifier = DingTalkNotifier(
            vault=vault,
            sender=_fake_sender,
            monotonic=lambda: now[0],
        )
        cfg = DingTalkSettings.parse(True, _VALID_WEBHOOK, "", "", 30)
        ok, _ = notifier.save(cfg)
        self.assertTrue(ok)
        self.assertEqual(notifier.current().webhook, _VALID_WEBHOOK)

        self.assertTrue(notifier.notify("DAY_STOP", "rb2510", "日内止损"))
        self.assertTrue(done.wait(3.0))
        self.assertEqual(len(sent), 1)
        # Throttled within 30s
        now[0] = 110.0
        self.assertFalse(notifier.notify("DAY_STOP", "rb2510", "日内止损"))
        # Different event allowed
        done.clear()
        self.assertTrue(notifier.notify("UNTRACKED_POS", "rb2510", "未跟踪持仓"))
        self.assertTrue(done.wait(3.0))
        # After throttle window allowed again
        now[0] = 135.0
        done.clear()
        self.assertTrue(notifier.notify("DAY_STOP", "rb2510", "日内止损"))
        self.assertTrue(done.wait(3.0))
        self.assertEqual(len(sent), 3)


class DiagnosticsBundleTests(unittest.TestCase):
    def test_bundle_excludes_credentials_redacts_secrets_and_truncates_logs(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            local = root / ".local"
            local.mkdir(parents=True)
            (local / "wh6_credentials.json").write_text('{"password":"TOP_SECRET_CRED"}', encoding="utf-8")
            (local / "dingtalk.json").write_text(f'{{"webhook":"{_VALID_WEBHOOK}"}}', encoding="utf-8")

            log_path = local / "workbench_runtime.log"
            # Write > 5 MB log to verify tail truncation
            chunk = "2026-12-19 info password=LEAK_ME access_token=TOKEN_SECRET " + "A" * 200 + "\n"
            log_path.write_text(chunk * 25000, encoding="utf-8")
            self.assertGreater(log_path.stat().st_size, 5 * 1024 * 1024)

            state_path = local / "wh6-bridge" / "state.json"
            store = StateStore(state_path)
            st = default_symbol_state()
            st["pending_order"] = {"status": "UNKNOWN"}
            store.save({"rb2510": st})

            config = {
                "bridge": "wh6",
                "bridges": {
                    "wh6": {
                        "expected_account": "SIM987654",
                        "exe_path": r"C:\Users\Alice\wh6\wh6.exe",
                    }
                },
            }
            out_zip = root / "diag.zip"
            report = export_diagnostics_bundle(
                out_zip,
                base_dir=root,
                config=config,
                state_file=state_path,
                diagnostics_rows=[("token", "token=ROW_SECRET"), ("状态", "OK")],
                feed_status={"state": "LIVE"},
                log_file=log_path,
            )
            self.assertTrue(out_zip.is_file())
            self.assertGreater(report.total_bytes, 0)

            with zipfile.ZipFile(out_zip, "r") as zf:
                names = set(zf.namelist())
                self.assertIn("manifest.json", names)
                self.assertIn("config_sanitized.json", names)
                self.assertIn("state_summary.json", names)
                self.assertIn("diagnostics_snapshot.json", names)
                self.assertIn("logs/workbench_runtime.log", names)
                # Forbidden files must never appear
                for n in names:
                    self.assertNotIn("wh6_credentials", n)
                    self.assertNotIn("dingtalk.json", n)

                all_content = "\n".join(zf.read(n).decode("utf-8", errors="replace") for n in names)
                self.assertNotIn("TOP_SECRET_CRED", all_content)
                self.assertNotIn("LEAK_ME", all_content)
                self.assertNotIn("TOKEN_SECRET", all_content)
                self.assertNotIn("ROW_SECRET", all_content)
                self.assertNotIn("SIM987654", all_content)
                self.assertNotIn("Alice", all_content)
                self.assertIn("truncated to last", zf.read("logs/workbench_runtime.log").decode("utf-8"))

                state_summary = json.loads(zf.read("state_summary.json").decode("utf-8"))
                self.assertEqual(state_summary["symbols_with_pending_order"], 1)
                self.assertEqual(state_summary["pending_statuses"][0]["status"], "UNKNOWN")

    def test_b08_distinct_event_types_with_same_prefix_not_throttled(self) -> None:
        import os

        os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
        try:
            from PySide6.QtWidgets import QApplication
            from workbench import StrategyWorkbench
        except ImportError:
            self.skipTest("PySide6 is not installed")
            return

        from unittest.mock import patch
        from bridges.mock import MockBridge

        app = QApplication.instance() or QApplication([])
        cfg_path = Path(__file__).resolve().parents[1] / "config" / "runtime.json"
        win = StrategyWorkbench(config_path=cfg_path, bridge=MockBridge())
        try:
            sent: list[tuple[str, str, str]] = []
            with patch.object(
                win._dingtalk,
                "notify",
                side_effect=lambda ev, cid, msg: sent.append((ev, cid, msg)) or True,
            ):
                win._record_important_event(
                    "SHFE.ru2705",
                    "触发执行: 开多 -> SUBMITTED (ok)",
                    event_type="exec:OPEN_LONG:SUBMITTED",
                )
                win._record_important_event(
                    "SHFE.ru2705",
                    "触发执行: 止损平仓 -> FILLED (ok)",
                    event_type="exec:STOP_LOSS:FILLED",
                )
            self.assertEqual([x[0] for x in sent], ["exec:OPEN_LONG:SUBMITTED", "exec:STOP_LOSS:FILLED"])
        finally:
            win.close()
            app.processEvents()


if __name__ == "__main__":
    unittest.main()
