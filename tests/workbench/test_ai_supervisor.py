"""Unit tests for the optional, non-blocking DeepSeek AI remediation supervisor."""

from __future__ import annotations

import json
from pathlib import Path
import tempfile
import threading
import time
import unittest

from workbench.services.ai_supervisor import (
    AISupervisor,
    AISupervisorConfig,
    AISupervisorConfigError,
    AISupervisorConfigStore,
    LLMClientError,
    LLMResponse,
    LLMToolCall,
    NullSupervisor,
    RemediationGuardrails,
    create_optional_supervisor,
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


class _FakeHost:
    def __init__(self) -> None:
        self.update_in_progress = False
        self.shutting_down = False
        self.user_stopped = False
        self.write_send_in_flight = False
        self.health: dict[str, object] = {
            "bridge_name": "wh6",
            "connected": True,
            "engine_running": True,
            "healthy": False,
            "operation_timed_out": True,
            "last_action": "OPERATION_TIMEOUT",
            "last_error": "[E208] 操作超时",
        }
        self.dialogs: list[dict[str, object]] = []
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
        return list(self.dialogs)

    def trigger_reconcile_now(self) -> dict[str, object]:
        self.calls.append(("trigger_reconcile_now", None))
        return {"ok": True}

    def refresh_account_snapshot(self) -> dict[str, object]:
        self.calls.append(("refresh_account_snapshot", None))
        return {"ok": True}

    def restart_ctp_worker(self) -> dict[str, object]:
        self.calls.append(("restart_ctp_worker", None))
        return {"ok": True}

    def run_wh6_recovery_step(self) -> dict[str, object]:
        self.calls.append(("run_wh6_recovery_step", None))
        return {"ok": True}

    def restart_wh6_terminal(self, reason: str) -> dict[str, object]:
        self.calls.append(("restart_wh6_terminal", reason))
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


class _ScriptedClient:
    def __init__(self, responses: list[LLMResponse | Exception]) -> None:
        self._responses = list(responses)
        self.seen_messages: list[list[dict[str, object]]] = []

    def chat_with_tools(self, messages, tools, *, timeout=None) -> LLMResponse:
        self.seen_messages.append(list(messages))
        nxt = self._responses.pop(0)
        if isinstance(nxt, Exception):
            raise nxt
        return nxt


class AISupervisorConfigTests(unittest.TestCase):
    def test_store_keeps_api_key_out_of_json_and_validates_url(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg_path = Path(tmp) / "ai_supervisor.json"
            vault = _FakeVault()
            store = AISupervisorConfigStore(cfg_path, vault=vault)

            # Default disabled
            loaded_default = store.load()
            self.assertEqual(loaded_default.mode, "disabled")
            self.assertFalse(loaded_default.enabled)

            # Reject plain HTTP remote host
            with self.assertRaises(AISupervisorConfigError):
                AISupervisorConfig.parse(mode="dry_run", base_url="http://api.deepseek.com/v1")

            # Save with secret key -> JSON must NOT contain key; vault holds it
            secret = "sk-super-secret-deepseek-999"
            cfg = AISupervisorConfig.parse(
                mode="dry_run",
                base_url="https://api.deepseek.com/v1",
                model="deepseek-chat",
                api_key=secret,
            )
            self.assertNotIn(secret, repr(cfg))
            store.save(cfg, update_api_key=True)
            disk_text = cfg_path.read_text(encoding="utf-8")
            self.assertNotIn(secret, disk_text)
            reloaded = store.load()
            self.assertEqual(reloaded.mode, "dry_run")
            self.assertEqual(reloaded.api_key, secret)


class AISupervisorGuardrailsTests(unittest.TestCase):
    def test_hard_guardrails_priority_blacklist_and_circuit_breakers(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            state_path = Path(tmp) / "ai_remediation_state.json"
            now = [10_000.0]
            cfg = AISupervisorConfig.parse(
                mode="active",
                api_key="sk-test",
                max_wh6_restarts_per_15m=1,
                max_workbench_restarts_per_30m=1,
                max_workbench_restarts_per_day=2,
            )
            guard = RemediationGuardrails(state_path, cfg, clock=lambda: now[0], today_fn=lambda: "2026-12-25")
            host = _FakeHost()

            # 1. Unknown/trading tools are physically forbidden
            for bad_tool in ("submit_order", "cancel_order", "modify_strategy", "clear_state_json", "run_shell"):
                dec = guard.evaluate(bad_tool, host=host)
                self.assertFalse(dec.allowed)
                self.assertEqual(dec.code, "E_TOOL_NOT_ALLOWED")

            # 2. Auto-update ALWAYS wins over AI mutating/restart tools
            host.update_in_progress = True
            dec = guard.evaluate("request_workbench_restart", host=host)
            self.assertFalse(dec.allowed)
            self.assertEqual(dec.code, "E_UPDATE_IN_PROGRESS")
            self.assertTrue(guard.evaluate("get_runtime_health", host=host).allowed)
            host.update_in_progress = False

            # 3. WRITE_SEND in-flight blocks restarts/recovery
            host.write_send_in_flight = True
            for sensitive in ("restart_wh6_terminal", "request_workbench_restart", "request_workbench_shutdown"):
                dec = guard.evaluate(sensitive, host=host)
                self.assertFalse(dec.allowed)
                self.assertEqual(dec.code, "E_BUSY_IN_FLIGHT")
            host.write_send_in_flight = False

            # 4. Non-restartable errors (captcha, account mismatch, state persist) block restarts
            for err_code in ("E106", "E101", "E501"):
                dec = guard.evaluate("request_workbench_restart", host=host, active_error_codes=[err_code])
                self.assertFalse(dec.allowed)
                self.assertEqual(dec.code, "E_NON_RESTARTABLE_ERROR")
                self.assertTrue(guard.evaluate("notify_operator", host=host, active_error_codes=[err_code]).allowed)

            # 5. Circuit breaker: 1 workbench restart per 30m, max 2 per day (persisted!)
            self.assertTrue(guard.evaluate("request_workbench_restart", host=host).allowed)
            guard.record_execution("request_workbench_restart")
            dec_30m = guard.evaluate("request_workbench_restart", host=host)
            self.assertFalse(dec_30m.allowed)
            self.assertEqual(dec_30m.code, "E_CIRCUIT_BREAKER")

            # Advance 31 minutes -> 2nd restart allowed
            now[0] += 1860.0
            self.assertTrue(guard.evaluate("request_workbench_restart", host=host).allowed)
            guard.record_execution("request_workbench_restart")

            # Advance another 31 minutes -> daily quota (2) reached even across new guard instance!
            now[0] += 1860.0
            guard2 = RemediationGuardrails(state_path, cfg, clock=lambda: now[0], today_fn=lambda: "2026-12-25")
            dec_daily = guard2.evaluate("request_workbench_restart", host=host)
            self.assertFalse(dec_daily.allowed)
            self.assertEqual(dec_daily.code, "E_CIRCUIT_BREAKER")


class AISupervisorRuntimeTests(unittest.TestCase):
    def test_optional_disabled_returns_null_supervisor(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            host = _FakeHost()
            sup = create_optional_supervisor(local_dir=Path(tmp), host=host)
            self.assertIsInstance(sup, NullSupervisor)
            self.assertEqual(sup.mode, "disabled")
            sup.start()
            sup.stop(timeout=0.05)

    def test_dry_run_records_without_executing_and_active_executes_whitelisted_restart(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            local_dir = Path(tmp)
            host = _FakeHost()

            # Dry-run: model proposes restart_workbench -> simulated only, host never called
            dry_cfg = AISupervisorConfig.parse(mode="dry_run", api_key="sk-dry-secret")
            dry_client = _ScriptedClient(
                [
                    LLMResponse(
                        content="建议重启工作台",
                        tool_calls=(LLMToolCall("c1", "request_workbench_restart", {"reason": "WH6 锁持续超时"}),),
                    ),
                    LLMResponse(content="演练完成，仅记录建议。"),
                ]
            )
            dry_sup = AISupervisor(config=dry_cfg, host=host, local_dir=local_dir, client=dry_client)
            out_dry = dry_sup.diagnose_once(trigger_reason="STALL_TEST")
            self.assertTrue(out_dry.ok)
            self.assertEqual(host.calls, [])
            self.assertEqual(out_dry.actions[0]["result"]["code"], "DRY_RUN_SIMULATED")

            # Active mode: model attempts forbidden submit_order (blocked) then whitelisted restart (allowed)
            act_cfg = AISupervisorConfig.parse(mode="active", api_key="sk-act-secret")
            act_client = _ScriptedClient(
                [
                    LLMResponse(
                        content="尝试修复",
                        tool_calls=(
                            LLMToolCall("c1", "submit_order", {"symbol": "rb2510"}),
                            LLMToolCall("c2", "request_workbench_restart", {"reason": "UI 线程死锁"}),
                        ),
                    ),
                ]
            )
            act_sup = AISupervisor(config=act_cfg, host=host, local_dir=local_dir, client=act_client)
            out_act = act_sup.diagnose_once(trigger_reason="UI_DEADLOCK")
            self.assertTrue(out_act.ok)
            self.assertEqual(out_act.actions[0]["result"]["code"], "E_TOOL_NOT_ALLOWED")
            self.assertEqual(host.calls, [("request_workbench_restart", "UI 线程死锁")])
            # Audit log written and never leaks API key
            audit_text = (local_dir / "ai_remediation.log").read_text(encoding="utf-8")
            self.assertIn("UI_DEADLOCK", audit_text)
            self.assertNotIn("sk-act-secret", audit_text)

    def test_network_error_degrades_silently_and_stop_never_blocks_shutdown(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            local_dir = Path(tmp)
            host = _FakeHost()
            cfg = AISupervisorConfig.parse(
                mode="active",
                api_key="sk-net-test",
                poll_interval_seconds=2.0,
                stall_threshold_seconds=10.0,
            )

            # 1. LLM error never raises out of diagnose_once
            err_client = _ScriptedClient([LLMClientError("DeepSeek API 返回 HTTP 503")])
            sup_err = AISupervisor(config=cfg, host=host, local_dir=local_dir, client=err_client)
            outcome = sup_err.diagnose_once(trigger_reason="TEST_NET_FAIL")
            self.assertFalse(outcome.ok)
            self.assertIn("静默降级", outcome.summary)

            # 2. Persistent stall threshold gating: transient glitch does not call LLM
            mono = [100.0]
            client_stall = _ScriptedClient([LLMResponse(content="仅观察完成")])
            sup_stall = AISupervisor(
                config=cfg,
                host=host,
                local_dir=local_dir,
                client=client_stall,
                monotonic=lambda: mono[0],
            )
            self.assertIsNone(sup_stall.poll_once())  # t=100 starts stall timer
            mono[0] = 105.0
            self.assertIsNone(sup_stall.poll_once())  # 5s < 10s threshold
            mono[0] = 112.0
            triggered = sup_stall.poll_once()  # 12s >= 10s threshold -> triggers!
            assert triggered is not None
            self.assertTrue(triggered.ok)

            # 3. Blocking HTTP in background thread NEVER blocks stop()
            release = threading.Event()

            class _SlowClient:
                def chat_with_tools(self, messages, tools, *, timeout=None):
                    release.wait(5.0)
                    return LLMResponse(content="late")

            sup_slow = AISupervisor(config=cfg, host=host, local_dir=local_dir, client=_SlowClient())
            t = threading.Thread(target=sup_slow.diagnose_once, daemon=True)
            t.start()
            t0 = time.monotonic()
            sup_slow.stop(timeout=0.1)
            self.assertLess(time.monotonic() - t0, 0.5)
            release.set()


if __name__ == "__main__":
    unittest.main()
