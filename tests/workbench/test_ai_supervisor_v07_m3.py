"""M3 unit & fault-injection tests for autonomous CTP failover, config/symbol repair, cleanup & rollback."""

from __future__ import annotations

from datetime import date
import json
import os
from pathlib import Path
import tempfile
import time
import unittest

from strategy_core.market.ctp_market import SubprocessCtpMarketClient
from strategy_core.market.market_data import CtpFeedConfig
from workbench.services.ai_supervisor import (
    AISupervisor,
    AISupervisorConfig,
    ConfigBackupManager,
    LLMResponse,
    LLMToolCall,
    TRIAGE_SELF_HEALED,
    cleanup_stale_local_artifacts_safe,
    disable_invalid_or_expired_symbols_safe,
    repair_wh6_exe_path_safe,
    rollback_ai_config_change_safe,
    switch_ctp_front_safe,
)


class M3RemediatorsTests(unittest.TestCase):
    def test_switch_ctp_front_enforces_whitelist_probe_backup_and_rollback(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cfg_dir = root / "config"
            cfg_dir.mkdir()
            rt_path = cfg_dir / "runtime.json"
            original_doc = {
                "bridge": "wh6",
                "ctp_front": "tcp://182.254.243.31:30011",
                "ctp_front_fallbacks": [
                    "tcp://182.254.243.31:30011",
                    "tcp://182.254.243.31:30012",
                    "tcp://182.254.243.31:30013",
                ],
            }
            rt_path.write_text(json.dumps(original_doc, indent=2), encoding="utf-8")
            backup_mgr = ConfigBackupManager(root / ".local" / "ai_backups")

            def _mock_connect(addr, timeout):
                del timeout
                _, port = addr
                if port == 30012:
                    return None
                raise OSError("unreachable")

            # 1) Non-whitelisted front rejected
            res_bad = switch_ctp_front_safe(
                rt_path,
                original_doc,
                target_front="tcp://evil.example.com:9999",
                backup_manager=backup_mgr,
                connect_fn=_mock_connect,
            )
            self.assertFalse(res_bad["ok"])
            self.assertEqual(res_bad["code"], "E_FRONT_NOT_WHITELISTED")

            # 2) Unreachable whitelisted front rejected
            res_down = switch_ctp_front_safe(
                rt_path,
                original_doc,
                target_front="tcp://182.254.243.31:30013",
                backup_manager=backup_mgr,
                connect_fn=_mock_connect,
            )
            self.assertFalse(res_down["ok"])
            self.assertEqual(res_down["code"], "E_FRONT_UNREACHABLE")

            # 3) Reachable whitelisted front succeeds with backup
            res_ok = switch_ctp_front_safe(
                rt_path,
                original_doc,
                target_front="tcp://182.254.243.31:30012",
                backup_manager=backup_mgr,
                reason="primary unreachable",
                connect_fn=_mock_connect,
            )
            self.assertTrue(res_ok["ok"])
            updated = json.loads(rt_path.read_text(encoding="utf-8"))
            self.assertEqual(updated["ctp_front"], "tcp://182.254.243.31:30012")

            # 4) Rollback restores original front atomically
            rb = rollback_ai_config_change_safe(
                backup_mgr,
                backup_id=res_ok["backup_id"],
                allowed_roots=[cfg_dir],
            )
            self.assertTrue(rb["ok"])
            restored = json.loads(rt_path.read_text(encoding="utf-8"))
            self.assertEqual(restored["ctp_front"], "tcp://182.254.243.31:30011")

    def test_repair_wh6_exe_path_rejects_arbitrary_exe_and_repairs_valid_wh6(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cfg_dir = root / "config"
            cfg_dir.mkdir()
            rt_path = cfg_dir / "runtime.json"
            rt_path.write_text(json.dumps({"bridges": {"wh6": {"exe_path": ""}}}), encoding="utf-8")
            backup_mgr = ConfigBackupManager(root / ".local" / "ai_backups")

            fake_cmd = root / "cmd.exe"
            fake_cmd.write_bytes(b"MZ")
            bad = repair_wh6_exe_path_safe(rt_path, detected_path=str(fake_cmd), backup_manager=backup_mgr)
            self.assertFalse(bad["ok"])
            self.assertEqual(bad["code"], "E_INVALID_WH6_EXE")

            fake_wh6 = root / "mytrader_wh.exe"
            fake_wh6.write_bytes(b"MZ")
            good = repair_wh6_exe_path_safe(rt_path, detected_path=str(fake_wh6), backup_manager=backup_mgr)
            self.assertTrue(good["ok"])
            updated = json.loads(rt_path.read_text(encoding="utf-8"))
            self.assertTrue(updated["bridges"]["wh6"]["exe_path"].lower().endswith("mytrader_wh.exe"))

    def test_disable_expired_symbols_never_disables_valid_contracts(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cfg_dir = root / "config"
            cfg_dir.mkdir()
            sym_path = cfg_dir / "symbols.json"
            today = date(2026, 12, 28)
            symbols = [
                {"contract_id": "SHFE.rb2705", "enabled": True, "expiry_date": "2027-05-15"},
                {"contract_id": "SHFE.rb2501", "enabled": True, "expiry_date": "2025-01-15"},
                {"contract_id": "SHFE.rb2705", "enabled": True, "expiry_date": "2027-05-15"},  # duplicate
            ]
            sym_path.write_text(json.dumps(symbols, indent=2), encoding="utf-8")
            backup_mgr = ConfigBackupManager(root / ".local" / "ai_backups")

            # 1) Attempting to disable ONLY valid SHFE.rb2705 (no duplicate passed? duplicate IS second occurrence,
            #    so test with a clean non-duplicate file first!)
            clean_path = cfg_dir / "clean_symbols.json"
            clean_path.write_text(
                json.dumps([{"contract_id": "SHFE.rb2705", "enabled": True, "expiry_date": "2027-05-15"}]),
                encoding="utf-8",
            )
            refused = disable_invalid_or_expired_symbols_safe(
                clean_path,
                contracts=["SHFE.rb2705"],
                backup_manager=backup_mgr,
                reason="ai guess",
                today=today,
            )
            self.assertFalse(refused["ok"])
            self.assertEqual(refused["code"], "E_SYMBOL_STILL_VALID")
            self.assertEqual(refused["rejected_valid_contracts"], ["SHFE.rb2705"])
            self.assertTrue(json.loads(clean_path.read_text(encoding="utf-8"))[0]["enabled"])

            # 2) Scanning mixed symbols disables expired SHFE.rb2501 & duplicate entry, preserves valid first SHFE.rb2705
            res = disable_invalid_or_expired_symbols_safe(
                sym_path,
                contracts=[],
                backup_manager=backup_mgr,
                reason="cleanup expired",
                today=today,
            )
            self.assertTrue(res["ok"])
            self.assertIn("SHFE.rb2501", res["disabled_contracts"])
            after = json.loads(sym_path.read_text(encoding="utf-8"))
            self.assertTrue(after[0]["enabled"])  # valid contract preserved!
            self.assertFalse(after[1]["enabled"])  # expired contract disabled!
            self.assertFalse(after[2]["enabled"])  # duplicate disabled!

            # 3) Rollback restores symbols.json
            rb = rollback_ai_config_change_safe(
                backup_mgr,
                backup_id=res["backup_id"],
                allowed_roots=[cfg_dir],
            )
            self.assertTrue(rb["ok"])
            restored = json.loads(sym_path.read_text(encoding="utf-8"))
            self.assertTrue(restored[1]["enabled"])

    def test_cleanup_stale_local_artifacts_protects_state_and_credentials(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            local = Path(tmp) / ".local"
            diag = local / "diagnostics"
            insp = local / "wh6-inspector" / "old_run"
            diag.mkdir(parents=True)
            insp.mkdir(parents=True)

            now = time.time()
            old_ts = now - 15 * 86400.0
            fresh_ts = now - 3600.0

            # Protected files (even if old!)
            protected = [
                local / "state.json",
                local / "wh6_credentials.json",
                local / "ai_supervisor.json",
                local / "workbench_runtime.log",
            ]
            for p in protected:
                p.write_text("keep", encoding="utf-8")
                os.utime(p, (old_ts, old_ts))

            # Cleanable stale temp/bak files
            stale_bak = local / "old_export.bak"
            stale_bak.write_text("stale", encoding="utf-8")
            os.utime(stale_bak, (old_ts, old_ts))

            # 5 diagnostic zips: 3 fresh kept, 2 old deleted
            for i in range(5):
                zp = diag / f"diag_{i}.zip"
                zp.write_bytes(b"PK" * 100)
                ts = fresh_ts + i if i >= 2 else old_ts - i
                os.utime(zp, (ts, ts))

            (insp / "dump.json").write_text("{}", encoding="utf-8")
            os.utime(insp, (old_ts, old_ts))

            res = cleanup_stale_local_artifacts_safe(local, max_age_days=7, keep_recent_diagnostics=3, now_ts=now)
            self.assertTrue(res["ok"])
            self.assertGreaterEqual(res["removed_count"], 4)
            self.assertFalse(stale_bak.exists())
            self.assertFalse(insp.exists())
            self.assertEqual(len(list(diag.glob("*.zip"))), 3)
            for p in protected:
                self.assertTrue(p.is_file(), f"Protected file {p.name} must never be deleted")

    def test_ctp_client_restart_worker_switches_front_and_bumps_epoch(self) -> None:
        cfg = CtpFeedConfig(
            enabled=True,
            front_url="tcp://182.254.243.31:30011",
            broker_id="9999",
        )
        # Use a harmless command override that sleeps briefly, or override _spawn_worker_locked in unit test.
        client = SubprocessCtpMarketClient(
            cfg,
            boot_id="test-m3-boot",
            worker_command_override=["python", "-c", "import time; time.sleep(0.05)"],
        )
        spawned_fronts: list[str] = []

        def _fake_spawn():
            client._worker_epoch += 1
            spawned_fronts.append(client.config.front_url)
            return None

        client._spawn_worker_locked = _fake_spawn  # type: ignore[method-assign]
        res = client.restart_worker(clear_flow_cache=True, front_url="tcp://182.254.243.31:30012")
        self.assertTrue(res["ok"])
        self.assertEqual(res["front_url"], "tcp://182.254.243.31:30012")
        self.assertEqual(spawned_fronts, ["tcp://182.254.243.31:30012"])
        self.assertEqual(res["worker_epoch"], 1)


class M3SupervisorAutonomousFailoverTests(unittest.TestCase):
    def test_active_safe_blocks_switch_front_while_active_full_fails_over_and_verifies(self) -> None:
        class _FailoverHost:
            def __init__(self) -> None:
                self.feed_ok = False
                self.switched_to = ""

            def is_update_in_progress(self) -> bool:
                return False

            def is_shutting_down(self) -> bool:
                return False

            def is_user_stopped(self) -> bool:
                return False

            def is_write_send_in_flight(self) -> bool:
                return False

            def get_sanitized_health(self) -> dict[str, object]:
                return {
                    "bridge_name": "wh6",
                    "connected": True,
                    "engine_running": True,
                    "healthy": self.feed_ok,
                    "feed_state": "READY" if self.feed_ok else "DISCONNECTED",
                }

            def get_sanitized_dialogs(self):
                return []

            def switch_ctp_front(self, *, front_url: str, reason: str, backup_manager):
                del reason, backup_manager
                self.switched_to = front_url
                self.feed_ok = True
                return {"ok": True, "new_front": front_url, "backup_id": "bk_test_001"}

            def trigger_reconcile_now(self):
                return {"ok": True}

            def refresh_account_snapshot(self):
                return {"ok": True}

            def restart_ctp_worker(self, **kwargs):
                del kwargs
                return {"ok": True}

            def run_wh6_recovery_step(self):
                return {"ok": True}

            def restart_wh6_terminal(self, reason: str):
                return {"ok": True, "reason": reason}

            def request_workbench_restart(self, reason: str):
                return {"ok": True, "reason": reason}

            def request_workbench_shutdown(self, reason: str):
                return {"ok": True, "reason": reason}

            def notify_operator(self, severity: str, summary: str, advice: str):
                return {"ok": True}

        class _Client:
            def __init__(self, responses):
                self._responses = list(responses)

            def chat_with_tools(self, messages, tools, *, timeout=None, model=None):
                del messages, tools, timeout, model
                return self._responses.pop(0)

        with tempfile.TemporaryDirectory() as tmp:
            local_dir = Path(tmp)

            # 1) active_safe blocks switch_ctp_front
            host_safe = _FailoverHost()
            sup_safe = AISupervisor(
                config=AISupervisorConfig.parse(mode="active_safe", api_key="sk-safe1234567890abcdef"),
                host=host_safe,
                local_dir=local_dir,
                client=_Client(
                    [
                        LLMResponse(
                            content="切换前置",
                            tool_calls=(
                                LLMToolCall(
                                    "c1",
                                    "switch_ctp_front",
                                    {"front_url": "tcp://182.254.243.31:30012", "reason": "主前置超时"},
                                ),
                            ),
                        ),
                        LLMResponse(content="[TRIAGE:NEEDS_OPERATOR] 安全模式不允许自动切换配置。"),
                    ]
                ),
            )
            out_safe = sup_safe.diagnose_once(trigger_reason="CTP_FEED_ERROR")
            self.assertEqual(out_safe.actions[0]["result"]["code"], "E_REQUIRES_FULL_AUTONOMY")
            self.assertEqual(host_safe.switched_to, "")

            # 2) active_full switches front and verifies recovery -> SELF_HEALED
            host_full = _FailoverHost()
            sup_full = AISupervisor(
                config=AISupervisorConfig.parse(mode="active_full", api_key="sk-full1234567890abcdef"),
                host=host_full,
                local_dir=local_dir,
                client=_Client(
                    [
                        LLMResponse(
                            content="切换至可达备用前置",
                            tool_calls=(
                                LLMToolCall(
                                    "c1",
                                    "switch_ctp_front",
                                    {"front_url": "tcp://182.254.243.31:30012", "reason": "主前置不可达"},
                                ),
                            ),
                        ),
                        LLMResponse(content="[TRIAGE:SELF_HEALED] 已切换备用行情前置并恢复 READY。"),
                    ]
                ),
            )
            out_full = sup_full.diagnose_once(trigger_reason="CTP_FEED_ERROR")
            self.assertTrue(out_full.ok)
            self.assertEqual(host_full.switched_to, "tcp://182.254.243.31:30012")
            self.assertTrue(out_full.verified_resolved)
            self.assertEqual(out_full.triage, TRIAGE_SELF_HEALED)


if __name__ == "__main__":
    unittest.main()
