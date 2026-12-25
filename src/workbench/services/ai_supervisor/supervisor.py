"""Optional, non-blocking DeepSeek remediation supervisor running on a daemon thread."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
import threading
import time
from typing import Any, Callable

from contracts.logging_setup import redact_sensitive_text
from workbench.services.ai_supervisor.client import DeepSeekClient, LLMClientError
from workbench.services.ai_supervisor.config import AISupervisorConfig
from workbench.services.ai_supervisor.guardrails import RemediationGuardrails
from workbench.services.ai_supervisor.protocol import (
    WHITELISTED_TOOL_SCHEMAS,
    RemediationHost,
    RemediationOutcome,
)

_BEIJING = timezone(timedelta(hours=8))

_SYSTEM_PROMPT = (
    "你是 WH_Helper（文华财经 6 模拟版交易工作台）的受控运维诊断助手。\n"
    "严格遵守以下不可违背的安全边界：\n"
    "1. 你无权也绝不能尝试下单、撤单、改策略参数或修改 state.json。\n"
    "2. 只能使用已开放的白名单工具，按「只读观察 -> L1 轻量恢复 -> L2 终端恢复 -> L3 兜底关闭/重启或通知人工」逐级处置。\n"
    "3. 遇到账号不匹配、验证码、凭证无效、磁盘空间不足、状态保存失败等无法靠重启解决的问题，必须调用 notify_operator 给出清晰的中文排障步骤，严禁重启。\n"
    "4. 如果工作台正在自动更新、退出、或存在在途发单边界（WRITE_SEND），必须立即停止处置。\n"
    "5. 最终回复请用简洁清晰的中文总结：根因判断、已执行/建议的动作、是否需要人工介入。"
)


def _extract_error_codes(health: dict[str, Any]) -> list[str]:
    codes: list[str] = []
    for key in ("error_codes", "active_error_codes"):
        val = health.get(key)
        if isinstance(val, list):
            codes.extend(str(x) for x in val if x)
    for key in ("last_error", "paused_reason", "bridge_error", "engine_error"):
        val = health.get(key)
        if isinstance(val, str) and val.strip():
            for token in val.replace("[", " ").replace("]", " ").replace(":", " ").split():
                if token.startswith("E") and (len(token) == 4 and token[1:].isdigit() or "_" in token):
                    codes.append(token)
                elif token in {"ACCOUNT_MISMATCH", "STATE_PERSIST_FAILED"}:
                    codes.append(token)
    return codes


def _detect_persistent_stall_reason(health: dict[str, Any]) -> str | None:
    """Return a concise stall reason if deterministic recovery appears stuck, else None."""
    if not isinstance(health, dict):
        return None
    if health.get("update_in_progress") or health.get("shutting_down"):
        return None
    if health.get("operation_timed_out"):
        return f"WH6 操作持续超时 ({health.get('last_action') or 'OPERATION_TIMEOUT'})"
    if health.get("launch_exhausted"):
        return "WH6 自动拉起已耗尽重试次数"
    if health.get("auth_blocked"):
        return f"认证或身份阻断 ({health.get('paused_reason') or 'AUTH_BLOCKED'})"
    if health.get("engine_crashed"):
        return f"策略引擎异常退出 ({health.get('engine_error') or 'ENGINE_CRASHED'})"
    if health.get("blocking_popup_detected"):
        return "检测到持续阻断弹窗"
    if health.get("engine_running") and str(health.get("feed_state") or "").upper() in {"ERROR", "DISCONNECTED"}:
        return f"CTP 行情持续异常 ({health.get('feed_state')})"
    if health.get("read_degraded") and not health.get("healthy", True):
        return "终端账户读取持续降级"
    return None


class AISupervisor:
    """Optional background supervisor with strict tool whitelisting and zero main-thread blocking."""

    def __init__(
        self,
        *,
        config: AISupervisorConfig,
        host: RemediationHost,
        local_dir: Path,
        client: DeepSeekClient | None = None,
        guardrails: RemediationGuardrails | None = None,
        on_audit: Callable[[str], None] | None = None,
        monotonic: Callable[[], float] | None = None,
    ) -> None:
        self.config = config
        self.host = host
        self.local_dir = Path(local_dir)
        self.audit_log_path = self.local_dir / "ai_remediation.log"
        self._client = client or DeepSeekClient(config)
        self._guardrails = guardrails or RemediationGuardrails(
            self.local_dir / "ai_remediation_state.json",
            config,
        )
        self._on_audit = on_audit
        self._monotonic = monotonic or time.monotonic

        self._stop_event = threading.Event()
        self._update_paused = threading.Event()
        self._shutdown_paused = threading.Event()
        self._incident_lock = threading.Lock()
        self._thread: threading.Thread | None = None
        self._stall_since: float | None = None
        self._last_incident_at: float = 0.0

    @property
    def mode(self) -> str:
        return self.config.mode

    def start(self) -> None:
        if not self.config.auto_monitor_enabled:
            return
        if self._thread is not None and self._thread.is_alive():
            return
        self._stop_event.clear()
        self._shutdown_paused.clear()
        self._thread = threading.Thread(
            target=self._monitor_loop,
            name="wh-helper-ai-supervisor",
            daemon=True,
        )
        self._thread.start()

    def stop(self, timeout: float = 0.2) -> None:
        self._shutdown_paused.set()
        self._stop_event.set()
        thread = self._thread
        if thread is not None and thread.is_alive():
            # Never block workbench shutdown or auto-update waiting for external HTTP calls.
            thread.join(timeout=max(0.0, float(timeout)))
        if thread is not None and not thread.is_alive():
            self._thread = None

    def pause_for_update(self) -> None:
        self._update_paused.set()

    def resume_after_update(self) -> None:
        self._update_paused.clear()

    def pause_for_shutdown(self) -> None:
        self._shutdown_paused.set()
        self._stop_event.set()

    def _record_audit(self, entry: dict[str, Any]) -> None:
        stamped = {
            "at": datetime.now(_BEIJING).isoformat(timespec="seconds"),
            **entry,
        }
        line = redact_sensitive_text(json.dumps(stamped, ensure_ascii=False))
        try:
            self.audit_log_path.parent.mkdir(parents=True, exist_ok=True)
            with self.audit_log_path.open("a", encoding="utf-8") as fh:
                fh.write(line + "\n")
        except OSError:
            pass
        if self._on_audit is not None:
            try:
                summary = str(entry.get("summary") or entry.get("event") or line)
                self._on_audit(f"[{stamped['at']}] [{self.config.mode}] {redact_sensitive_text(summary)}")
            except Exception:
                pass

    def _dispatch_tool(
        self,
        name: str,
        arguments: dict[str, Any],
        *,
        active_error_codes: list[str],
    ) -> dict[str, Any]:
        notify_key = (
            f"{arguments.get('severity', '')}:{arguments.get('summary', '')}" if name == "notify_operator" else ""
        )
        decision = self._guardrails.evaluate(
            name,
            host=self.host,
            active_error_codes=active_error_codes,
            notify_key=notify_key,
            update_paused=self._update_paused.is_set(),
            shutdown_paused=self._shutdown_paused.is_set(),
        )
        if not decision.allowed:
            return {
                "ok": False,
                "blocked": not decision.dry_run,
                "dry_run": decision.dry_run,
                "code": decision.code,
                "message": decision.reason,
            }

        try:
            if name == "get_runtime_health":
                res = {"ok": True, "health": self.host.get_sanitized_health()}
            elif name == "get_blocking_dialogs":
                res = {"ok": True, "dialogs": self.host.get_sanitized_dialogs()}
            elif name == "trigger_reconcile_now":
                res = self.host.trigger_reconcile_now()
            elif name == "refresh_account_snapshot":
                res = self.host.refresh_account_snapshot()
            elif name == "restart_ctp_worker":
                res = self.host.restart_ctp_worker()
            elif name == "run_wh6_recovery_step":
                res = self.host.run_wh6_recovery_step()
            elif name == "restart_wh6_terminal":
                res = self.host.restart_wh6_terminal(str(arguments.get("reason") or "AI 判定终端无响应"))
            elif name == "request_workbench_restart":
                res = self.host.request_workbench_restart(str(arguments.get("reason") or "AI 兜底恢复重启"))
            elif name == "request_workbench_shutdown":
                res = self.host.request_workbench_shutdown(str(arguments.get("reason") or "AI 判定需人工安全关闭"))
            elif name == "notify_operator":
                res = self.host.notify_operator(
                    str(arguments.get("severity") or "WARN"),
                    str(arguments.get("summary") or "AI 运维告警")[:60],
                    str(arguments.get("advice") or "")[:400],
                )
            else:
                res = {"ok": False, "code": "E_TOOL_NOT_ALLOWED", "message": "未授权工具"}
        except Exception as exc:
            res = {
                "ok": False,
                "code": "E_TOOL_ERROR",
                "message": redact_sensitive_text(f"{type(exc).__name__}: {exc}"),
            }

        if bool(res.get("ok")):
            self._guardrails.record_execution(name, notify_key=notify_key)
        return res

    def diagnose_once(self, *, trigger_reason: str = "MANUAL") -> RemediationOutcome:
        if self.config.mode == "disabled":
            return RemediationOutcome(
                ok=False,
                mode=self.config.mode,
                trigger=trigger_reason,
                summary="AI 运维模块已关闭。",
                error="E_AI_DISABLED",
            )
        if not self.config.api_key:
            return RemediationOutcome(
                ok=False,
                mode=self.config.mode,
                trigger=trigger_reason,
                summary="未配置 DeepSeek API Key，跳过本次诊断。",
                error="E_API_KEY_MISSING",
            )
        if not self._incident_lock.acquire(blocking=False):
            return RemediationOutcome(
                ok=False,
                mode=self.config.mode,
                trigger=trigger_reason,
                summary="已有一次 AI 诊断正在进行中。",
                error="E_BUSY",
            )

        actions: list[dict[str, Any]] = []
        started = self._monotonic()
        try:
            health = self.host.get_sanitized_health()
            active_codes = _extract_error_codes(health)
            user_prompt = (
                f"触发原因：{trigger_reason}\n"
                f"当前运行模式：{self.config.mode}\n"
                f"脱敏健康快照：\n{redact_sensitive_text(json.dumps(health, ensure_ascii=False))}\n\n"
                "请分析当前是否存在阻塞或异常，如确有必要再调用白名单工具，最后给出简明中文结论。"
            )
            messages: list[dict[str, Any]] = [
                {"role": "system", "content": _SYSTEM_PROMPT},
                {"role": "user", "content": user_prompt},
            ]
            allowed_schemas = (
                [
                    s
                    for s in WHITELISTED_TOOL_SCHEMAS
                    if s["function"]["name"] in {"get_runtime_health", "get_blocking_dialogs"}
                ]
                if self.config.mode == "diagnose_only"
                else list(WHITELISTED_TOOL_SCHEMAS)
            )

            final_text = ""
            for _step in range(self.config.max_steps_per_incident):
                if self._shutdown_paused.is_set() or self.host.is_shutting_down():
                    final_text = "工作台正在退出，已中止 AI 诊断。"
                    break
                remaining = self.config.incident_timeout_seconds - (self._monotonic() - started)
                if remaining <= 1.0:
                    final_text = final_text or "AI 诊断达到单轮总耗时上限，已安全结束。"
                    break
                resp = self._client.chat_with_tools(
                    messages,
                    allowed_schemas,
                    timeout=min(self.config.read_timeout_seconds, remaining),
                )
                if resp.content:
                    final_text = resp.content
                if not resp.tool_calls:
                    break

                messages.append(
                    {
                        "role": "assistant",
                        "content": resp.content,
                        "tool_calls": [
                            {
                                "id": tc.call_id,
                                "type": "function",
                                "function": {
                                    "name": tc.name,
                                    "arguments": json.dumps(tc.arguments, ensure_ascii=False),
                                },
                            }
                            for tc in resp.tool_calls
                        ],
                    }
                )
                for tc in resp.tool_calls:
                    tool_result = self._dispatch_tool(tc.name, tc.arguments, active_error_codes=active_codes)
                    actions.append(
                        {
                            "tool": tc.name,
                            "arguments": tc.arguments,
                            "result": tool_result,
                        }
                    )
                    messages.append(
                        {
                            "role": "tool",
                            "tool_call_id": tc.call_id,
                            "content": redact_sensitive_text(json.dumps(tool_result, ensure_ascii=False)),
                        }
                    )
                    if tc.name in {"request_workbench_restart", "request_workbench_shutdown"} and tool_result.get("ok"):
                        final_text = final_text or f"已触发 {tc.name}"
                        break
                else:
                    continue
                break

            summary = redact_sensitive_text(final_text or "AI 未返回异常处置动作。")
            outcome = RemediationOutcome(
                ok=True,
                mode=self.config.mode,
                trigger=trigger_reason,
                summary=summary,
                actions=tuple(actions),
            )
            self._record_audit(
                {
                    "event": "INCIDENT_COMPLETE",
                    "trigger": trigger_reason,
                    "summary": summary,
                    "actions": actions,
                }
            )
            return outcome
        except LLMClientError as exc:
            err_msg = redact_sensitive_text(str(exc))
            self._record_audit(
                {
                    "event": "LLM_ERROR",
                    "trigger": trigger_reason,
                    "summary": f"DeepSeek 调用失败（已静默降级）: {err_msg}",
                }
            )
            return RemediationOutcome(
                ok=False,
                mode=self.config.mode,
                trigger=trigger_reason,
                summary=f"AI 诊断暂不可用（已静默降级，不影响主程序）: {err_msg}",
                actions=tuple(actions),
                error=err_msg,
            )
        except Exception as exc:
            err_msg = redact_sensitive_text(f"{type(exc).__name__}: {exc}")
            self._record_audit(
                {
                    "event": "SUPERVISOR_ERROR",
                    "trigger": trigger_reason,
                    "summary": f"AI 运维内部异常（已隔离）: {err_msg}",
                }
            )
            return RemediationOutcome(
                ok=False,
                mode=self.config.mode,
                trigger=trigger_reason,
                summary=f"AI 诊断异常（已隔离，不影响主程序）: {err_msg}",
                actions=tuple(actions),
                error=err_msg,
            )
        finally:
            self._last_incident_at = self._monotonic()
            self._incident_lock.release()

    def poll_once(self) -> RemediationOutcome | None:
        """Single non-blocking health observation tick; invokes DeepSeek only on persistent stalls."""
        if not self.config.auto_monitor_enabled:
            return None
        if self._shutdown_paused.is_set() or self._update_paused.is_set():
            self._stall_since = None
            return None
        if self.host.is_shutting_down() or self.host.is_update_in_progress():
            self._stall_since = None
            return None

        now = self._monotonic()
        try:
            health = self.host.get_sanitized_health()
        except Exception:
            return None

        reason = _detect_persistent_stall_reason(health)
        if not reason:
            self._stall_since = None
            return None
        if self._stall_since is None:
            self._stall_since = now
            return None
        if now - self._stall_since < self.config.stall_threshold_seconds:
            return None
        if self._last_incident_at > 0 and now - self._last_incident_at < self.config.cooldown_seconds:
            return None
        self._stall_since = None
        return self.diagnose_once(trigger_reason=reason)

    def _monitor_loop(self) -> None:
        while not self._stop_event.wait(self.config.poll_interval_seconds):
            if self._stop_event.is_set() or self._shutdown_paused.is_set():
                break
            try:
                self.poll_once()
            except Exception:
                # Never allow an unhandled exception to crash or bubble out of optional supervisor.
                continue
