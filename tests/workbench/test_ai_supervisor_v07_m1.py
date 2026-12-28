"""M1 unit tests for WH_Helper v0.7 DeepSeek autonomous ops foundation."""

from __future__ import annotations

import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from contracts.logging_setup import redact_sensitive_text
from workbench.services.ai_supervisor import (
    AISupervisor,
    AISupervisorConfig,
    AISupervisorConfigStore,
    BackupError,
    ConfigBackupManager,
    DeepSeekClient,
    LLMClientError,
    LLMResponse,
    LLMToolCall,
    RemediationGuardrails,
    SupervisorEvent,
    TRIAGE_DEGRADED,
    TRIAGE_NEEDS_CODE_FIX,
    TRIAGE_NEEDS_OPERATOR,
    TRIAGE_SELF_HEALED,
)


class _FakeVault:
    def __init__(self) -> None:
        self.items: dict[str, dict[str, str]] = {}

    def put(self, target: str, username: str, password: str) -> None:
        self.items[target] = {"username": username, "password": password}

    def get(self, target: str) -> dict[str, str]:
        return dict(self.items.get(target, {}))

    def delete(self, target: str) -> None:
        self.items.pop(target, None)


class _MutableFakeHost:
    def __init__(self, *, resolve_on_action: bool = False) -> None:
        self.update_in_progress = False
        self.shutting_down = False
        self.user_stopped = False
        self.write_send_in_flight = False
        self.resolve_on_action = resolve_on_action
        self.health: dict[str, object] = {
            "bridge_name": "wh6",
            "connected": False,
            "engine_running": True,
            "healthy": False,
            "operation_timed_out": True,
            "last_action": "OPERATION_TIMEOUT",
            "last_error": "[E208] 操作超时",
        }
        self.calls: list[tuple[str, object]] = []

    def is_update_in_progress(self) -> bool:
        return self.update_in_progress

    def is_shutting_down(self) -> bool:
        return self.shutting_down

    def is_user_stopped(self) -> bool:
        return self.user_stopped

    def is_write_send_in_flight(self) -> bool:
        return self.write_send_in_flight

    def get_sanitized_health(self) -> dict[str, object]:
        return dict(self.health)

    def get_sanitized_dialogs(self) -> list[dict[str, object]]:
        return []

    def _maybe_resolve(self) -> None:
        if self.resolve_on_action:
            self.health["connected"] = True
            self.health["healthy"] = True
            self.health["operation_timed_out"] = False
            self.health["last_error"] = ""

    def trigger_reconcile_now(self) -> dict[str, object]:
        self.calls.append(("trigger_reconcile_now", None))
        self._maybe_resolve()
        return {"ok": True}

    def refresh_account_snapshot(self) -> dict[str, object]:
        self.calls.append(("refresh_account_snapshot", None))
        self._maybe_resolve()
        return {"ok": True}

    def restart_ctp_worker(self) -> dict[str, object]:
        self.calls.append(("restart_ctp_worker", None))
        self._maybe_resolve()
        return {"ok": True}

    def run_wh6_recovery_step(self) -> dict[str, object]:
        self.calls.append(("run_wh6_recovery_step", None))
        self._maybe_resolve()
        return {"ok": True}

    def restart_wh6_terminal(self, reason: str) -> dict[str, object]:
        self.calls.append(("restart_wh6_terminal", reason))
        self._maybe_resolve()
        return {"ok": True}

    def request_workbench_restart(self, reason: str) -> dict[str, object]:
        self.calls.append(("request_workbench_restart", reason))
        return {"ok": True}

    def request_workbench_shutdown(self, reason: str) -> dict[str, object]:
        self.calls.append(("request_workbench_shutdown", reason))
        return {"ok": True}

    def notify_operator(self, severity: str, summary: str, advice: str) -> dict[str, object]:
        self.calls.append(("notify_operator", (severity, summary, advice)))
        return {"ok": True}


class _TieredScriptedClient:
    def __init__(
        self,
        responses: list[LLMResponse | Exception],
        plan_responses: list[LLMResponse] | None = None,
    ) -> None:
        self._responses = list(responses)
        self._plan_responses = list(plan_responses or [])
        self.called_models: list[str] = []
        self.seen_messages: list[list[dict[str, object]]] = []
        self.plan_calls: int = 0

    def chat_with_tools(self, messages, tools, *, timeout=None, model=None) -> LLMResponse:
        del tools, timeout
        self.called_models.append(str(model or ""))
        self.seen_messages.append(list(messages))
        nxt = self._responses.pop(0)
        if isinstance(nxt, Exception):
            raise nxt
        return nxt

    def reason_plan(self, messages, *, timeout=None) -> LLMResponse:
        del messages, timeout
        self.plan_calls += 1
        return self._plan_responses.pop(0)


class M1ConfigKeyAndRedactionTests(unittest.TestCase):
    def test_key_precedence_and_bundled_key_preservation(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg_path = Path(tmp) / "ai_supervisor.json"
            bundled_key = "sk-bundled1234567890abcdef"
            env_key = "sk-envkey1234567890abcdef"
            vault_key = "sk-vault1234567890abcdef"

            cfg_path.write_text(
                json.dumps({"mode": "active_full", "api_key": bundled_key}),
                encoding="utf-8",
            )
            vault = _FakeVault()
            store = AISupervisorConfigStore(cfg_path, vault=vault)

            # 1. Bundled config key loads out-of-the-box
            with patch.dict(os.environ, {}, clear=False):
                os.environ.pop("WH_HELPER_DEEPSEEK_API_KEY", None)
                loaded = store.load()
                self.assertEqual(loaded.mode, "active_full")
                self.assertTrue(loaded.full_autonomy_enabled)
                self.assertEqual(loaded.api_key, bundled_key)
                self.assertEqual(loaded.key_source, "config")

                # Saving mode without updating key preserves bundled key
                updated = AISupervisorConfig.parse(mode="active_safe", api_key=loaded.api_key)
                store.save(updated, update_api_key=False)
                reloaded = store.load()
                self.assertEqual(reloaded.mode, "active_safe")
                self.assertEqual(reloaded.api_key, bundled_key)

            # 2. Environment variable overrides bundled config key
            with patch.dict(os.environ, {"WH_HELPER_DEEPSEEK_API_KEY": env_key}, clear=False):
                loaded_env = store.load()
                self.assertEqual(loaded_env.api_key, env_key)
                self.assertEqual(loaded_env.key_source, "env")

            # 3. Vault key overrides both env and bundled config key, and save(update_api_key=True) strips disk key
            cfg_vault = AISupervisorConfig.parse(mode="active_full", api_key=vault_key)
            store.save(cfg_vault, update_api_key=True)
            disk_text = cfg_path.read_text(encoding="utf-8")
            self.assertNotIn(vault_key, disk_text)
            self.assertNotIn(bundled_key, disk_text)
            with patch.dict(os.environ, {"WH_HELPER_DEEPSEEK_API_KEY": env_key}, clear=False):
                loaded_vault = store.load()
                self.assertEqual(loaded_vault.api_key, vault_key)
                self.assertEqual(loaded_vault.key_source, "vault")

    def test_redaction_masks_sk_keys_and_bearer_tokens(self) -> None:
        raw = "Authorization: Bearer sk-abc1234567890XYZ987654 and key=sk-deepseek9876543210ABCDEF"
        redacted = redact_sensitive_text(raw)
        self.assertNotIn("sk-abc1234567890XYZ987654", redacted)
        self.assertNotIn("sk-deepseek9876543210ABCDEF", redacted)
        self.assertIn("Bearer ***", redacted)
        self.assertIn("sk-***", redacted)


class M1BackupManagerTests(unittest.TestCase):
    def test_create_list_restore_and_security_checks(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cfg_dir = root / "config"
            cfg_dir.mkdir()
            target = cfg_dir / "runtime.json"
            original_text = '{"ctp_front": "tcp://182.254.243.31:30011"}\n'
            target.write_text(original_text, encoding="utf-8")

            mgr = ConfigBackupManager(root / ".local" / "ai_backups")
            rec = mgr.create_backup(target, tool_name="switch_ctp_front", reason="test switch")
            self.assertEqual(len(mgr.list_backups()), 1)

            # Mutate file, then restore
            target.write_text('{"ctp_front": "tcp://broken:9999"}\n', encoding="utf-8")
            restored = mgr.restore_backup(rec.backup_id, allowed_roots=[cfg_dir])
            self.assertEqual(restored.backup_id, rec.backup_id)
            self.assertEqual(target.read_text(encoding="utf-8"), original_text)

            # Reject path traversal IDs
            with self.assertRaises(BackupError):
                mgr.restore_backup("../escape")

            # Reject out-of-root target
            with self.assertRaises(BackupError):
                mgr.restore_backup(rec.backup_id, allowed_roots=[root / "other"])

            # Reject corrupted backup bytes (SHA-256 mismatch)
            Path(rec.backup_file).write_text("tampered", encoding="utf-8")
            with self.assertRaises(BackupError):
                mgr.restore_backup(rec.backup_id, allowed_roots=[cfg_dir])


class M1DailyQuotaAndTieredRoutingTests(unittest.TestCase):
    def test_daily_budgets_persist_and_gate_incidents_and_reasoner(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            state_path = Path(tmp) / "ai_remediation_state.json"
            cfg = AISupervisorConfig.parse(
                mode="active_full",
                api_key="sk-quota1234567890abcdef",
                max_incidents_per_day=2,
                max_llm_calls_per_day=3,
                max_reasoner_calls_per_day=1,
            )
            g1 = RemediationGuardrails(state_path, cfg, today_fn=lambda: "2026-12-28")
            self.assertTrue(g1.evaluate_incident_budget().allowed)
            g1.record_incident()
            g1.record_incident()
            self.assertEqual(g1.evaluate_incident_budget().code, "E_DAILY_INCIDENT_BUDGET")

            # Reasoner quota enforced across fresh instance
            g1.record_llm_call(is_reasoner=True)
            g2 = RemediationGuardrails(state_path, cfg, today_fn=lambda: "2026-12-28")
            self.assertEqual(g2.evaluate_llm_call_budget(is_reasoner=True).code, "E_DAILY_REASONER_BUDGET")
            self.assertTrue(g2.evaluate_llm_call_budget(is_reasoner=False).allowed)

            # New day resets quotas automatically
            g_next_day = RemediationGuardrails(state_path, cfg, today_fn=lambda: "2026-12-29")
            self.assertTrue(g_next_day.evaluate_incident_budget().allowed)
            self.assertTrue(g_next_day.evaluate_llm_call_budget(is_reasoner=True).allowed)

    def test_event_queue_priority_incident_memory_and_reasoner_escalation(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            local_dir = Path(tmp)
            host = _MutableFakeHost(resolve_on_action=False)
            cfg = AISupervisorConfig.parse(
                mode="active_full",
                api_key="sk-event1234567890abcdef",
                max_steps_per_incident=4,
            )
            # 1) ERROR crash event prioritized over WARN event and escalates immediately to reasoner
            client = _TieredScriptedClient(
                [
                    LLMResponse(
                        content="[TRIAGE:NEEDS_CODE_FIX] 检测到未捕获异常堆栈，需开发修复。",
                        model="deepseek-reasoner",
                        reasoning_content="分析 crash 原因...",
                    ),
                ]
            )
            sup = AISupervisor(config=cfg, host=host, local_dir=local_dir, client=client)
            sup.notify_event(SupervisorEvent("BRIDGE_ERROR", "轻微超时", severity="WARN"))
            sup.notify_event(SupervisorEvent("ENGINE_CRASHED", "ZeroDivisionError", severity="ERROR"))

            outcome = sup.poll_once()
            assert outcome is not None
            self.assertTrue(outcome.ok)
            self.assertIn("ENGINE_CRASHED", outcome.trigger)
            self.assertTrue(outcome.escalated_to_reasoner)
            self.assertEqual(client.called_models, ["deepseek-reasoner"])
            self.assertEqual(outcome.triage, TRIAGE_NEEDS_CODE_FIX)

    def test_mid_incident_reasoner_escalation_and_http_400_two_stage_fallback(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            local_dir = Path(tmp)
            host = _MutableFakeHost(resolve_on_action=False)
            cfg = AISupervisorConfig.parse(
                mode="active_full",
                api_key="sk-tier1234567890abcdef",
                max_steps_per_incident=4,
            )
            # Step 1 (chat): run_wh6_recovery_step -> unresolved
            # Step 2 (chat): refresh_account_snapshot -> still unresolved (2 mutating steps!)
            # Step 3 (escalates to reasoner): HTTP 400 on tools -> falls back to reason_plan + chat execution!
            client = _TieredScriptedClient(
                responses=[
                    LLMResponse(
                        content="尝试轻量恢复",
                        tool_calls=(LLMToolCall("c1", "run_wh6_recovery_step", {}),),
                    ),
                    LLMResponse(
                        content="尝试刷新账户",
                        tool_calls=(LLMToolCall("c2", "refresh_account_snapshot", {}),),
                    ),
                    LLMClientError("DeepSeek API 返回 HTTP 400", status_code=400),
                    LLMResponse(
                        content="[TRIAGE:NEEDS_OPERATOR] 经深度推理确认需人工介入。",
                        model="deepseek-chat",
                    ),
                ],
                plan_responses=[
                    LLMResponse(
                        content="根因疑似终端登录失效，建议通知人工检查。",
                        model="deepseek-reasoner",
                    )
                ],
            )
            sup = AISupervisor(config=cfg, host=host, local_dir=local_dir, client=client)
            out = sup.diagnose_once(trigger_reason="PERSISTENT_TIMEOUT")
            self.assertTrue(out.ok)
            self.assertTrue(out.escalated_to_reasoner)
            self.assertEqual(client.plan_calls, 1)
            self.assertEqual(
                client.called_models,
                ["deepseek-chat", "deepseek-chat", "deepseek-reasoner", "deepseek-chat"],
            )
            self.assertEqual(out.triage, TRIAGE_NEEDS_OPERATOR)

            # Second incident with same fingerprint injects prior failed attempts into prompt
            client2 = _TieredScriptedClient([LLMResponse(content="[TRIAGE:NEEDS_OPERATOR] 仍未恢复")])
            sup._client = client2
            sup._client_accepts_model = True
            sup.diagnose_once(trigger_reason="PERSISTENT_TIMEOUT")
            user_msg = str(client2.seen_messages[0][1]["content"])
            self.assertIn("历史记忆", user_msg)
            self.assertIn("run_wh6_recovery_step", user_msg)

    def test_post_action_verification_guards_optimistic_self_healed(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            local_dir = Path(tmp)
            cfg = AISupervisorConfig.parse(mode="active_full", api_key="sk-ver1234567890abcdef")

            # Case 1: Action actually resolves health -> verified SELF_HEALED
            host_ok = _MutableFakeHost(resolve_on_action=True)
            client_ok = _TieredScriptedClient(
                [
                    LLMResponse(
                        content="恢复中",
                        tool_calls=(LLMToolCall("c1", "run_wh6_recovery_step", {}),),
                    ),
                    LLMResponse(content="[TRIAGE:SELF_HEALED] 终端已恢复正常。"),
                ]
            )
            sup_ok = AISupervisor(config=cfg, host=host_ok, local_dir=local_dir, client=client_ok)
            out_ok = sup_ok.diagnose_once(trigger_reason="TIMEOUT")
            self.assertTrue(out_ok.verified_resolved)
            self.assertEqual(out_ok.triage, TRIAGE_SELF_HEALED)

            # Case 2: Model optimistically claims SELF_HEALED, but stall persists -> downgraded to NEEDS_OPERATOR
            host_bad = _MutableFakeHost(resolve_on_action=False)
            client_bad = _TieredScriptedClient(
                [
                    LLMResponse(
                        content="恢复中",
                        tool_calls=(LLMToolCall("c1", "run_wh6_recovery_step", {}),),
                    ),
                    LLMResponse(content="[TRIAGE:SELF_HEALED] 我觉得修好了。"),
                ]
            )
            sup_bad = AISupervisor(config=cfg, host=host_bad, local_dir=local_dir, client=client_bad)
            out_bad = sup_bad.diagnose_once(trigger_reason="TIMEOUT")
            self.assertFalse(out_bad.verified_resolved)
            self.assertEqual(out_bad.triage, TRIAGE_NEEDS_OPERATOR)

    def test_client_parses_reasoning_content_and_usage(self) -> None:
        cfg = AISupervisorConfig.parse(mode="active_full", api_key="sk-parse1234567890abcdef")

        class _FakeResp:
            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

            def read(self, _n=-1):
                return json.dumps(
                    {
                        "model": "deepseek-reasoner",
                        "choices": [
                            {
                                "finish_reason": "stop",
                                "message": {
                                    "content": "[TRIAGE:DIAGNOSED_ONLY] 检查完成",
                                    "reasoning_content": "先分析日志，再核对状态",
                                },
                            }
                        ],
                        "usage": {"prompt_tokens": 100, "completion_tokens": 50, "total_tokens": 150},
                    }
                ).encode("utf-8")

        captured: list[dict[str, object]] = []

        def _fake_open(req, timeout=None):
            del timeout
            captured.append(json.loads(req.data.decode("utf-8")))
            return _FakeResp()

        client = DeepSeekClient(cfg, opener=_fake_open)
        resp = client.reason_plan([{"role": "user", "content": "诊断"}])
        self.assertEqual(resp.model, "deepseek-reasoner")
        self.assertIn("分析日志", resp.reasoning_content)
        self.assertEqual(resp.usage["total_tokens"], 150)
        self.assertNotIn("temperature", captured[0])
        self.assertNotIn("tools", captured[0])

    def test_daily_incident_budget_degrades_gracefully_in_supervisor(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            local_dir = Path(tmp)
            host = _MutableFakeHost()
            cfg = AISupervisorConfig.parse(
                mode="active_full",
                api_key="sk-cap1234567890abcdef",
                max_incidents_per_day=1,
            )
            client = _TieredScriptedClient([LLMResponse(content="[TRIAGE:DIAGNOSED_ONLY] 第一次")])
            sup = AISupervisor(config=cfg, host=host, local_dir=local_dir, client=client)
            first = sup.diagnose_once(trigger_reason="T1")
            self.assertTrue(first.ok)
            second = sup.diagnose_once(trigger_reason="T2")
            self.assertFalse(second.ok)
            self.assertEqual(second.error, "E_DAILY_INCIDENT_BUDGET")
            self.assertEqual(second.triage, TRIAGE_DEGRADED)
            # Calling again after budget exceeded must not spam BUDGET_EXCEEDED audit lines
            sup.diagnose_once(trigger_reason="T3")
            sup.diagnose_once(trigger_reason="T4")
            audit_lines = (local_dir / "ai_remediation.log").read_text(encoding="utf-8").splitlines()
            budget_lines = [l for l in audit_lines if "BUDGET_EXCEEDED" in l]
            self.assertEqual(len(budget_lines), 1)

    def test_event_dedup_coalesces_incrementing_counters_and_enforces_cooldown(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            local_dir = Path(tmp)
            host = _MutableFakeHost()
            mono = [1000.0]
            cfg = AISupervisorConfig.parse(
                mode="active_full",
                api_key="sk-dedup1234567890abcdef",
                cooldown_seconds=120.0,
            )
            client = _TieredScriptedClient(
                [
                    LLMResponse(content="[TRIAGE:NEEDS_OPERATOR] 第一次处理"),
                    LLMResponse(content="[TRIAGE:NEEDS_OPERATOR] 第二次处理"),
                ]
            )
            sup = AISupervisor(
                config=cfg,
                host=host,
                local_dir=local_dir,
                client=client,
                monotonic=lambda: mono[0],
            )
            sup.notify_event(SupervisorEvent("ACCOUNT_REFRESH_FAILED", "连续 3 次刷新失败", severity="WARN"))
            sup.notify_event(SupervisorEvent("ACCOUNT_REFRESH_FAILED", "连续 4 次刷新失败", severity="WARN"))
            sup.notify_event(SupervisorEvent("ACCOUNT_REFRESH_FAILED", "连续 5 次刷新失败", severity="WARN"))
            first = sup.poll_once()
            self.assertIsNotNone(first)
            # Queue coalesced all three into 1; subsequent event within cooldown is suppressed
            mono[0] += 10.0
            sup.notify_event(SupervisorEvent("ACCOUNT_REFRESH_FAILED", "连续 6 次刷新失败", severity="WARN"))
            self.assertIsNone(sup.poll_once())
            self.assertEqual(len(client.called_models), 1)


if __name__ == "__main__":
    unittest.main()
