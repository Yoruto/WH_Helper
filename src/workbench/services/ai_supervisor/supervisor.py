"""Optional, non-blocking DeepSeek autonomous remediation supervisor (OODA + tiered models)."""

from __future__ import annotations

from collections import deque
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
import hashlib
import inspect
import json
from pathlib import Path
import re
import threading
import time
from typing import Any, Callable

from contracts.logging_setup import redact_sensitive_text
from workbench.services.ai_supervisor.backups import ConfigBackupManager
from workbench.services.ai_supervisor.client import DeepSeekClient, LLMClientError, LLMResponse
from workbench.services.ai_supervisor.config import AISupervisorConfig
from workbench.services.ai_supervisor.guardrails import (
    NON_RESTARTABLE_ERROR_CODES,
    RemediationGuardrails,
)
from workbench.services.ai_supervisor.observers import (
    append_popup_rule_suggestion,
    inspect_wh6_crash_events,
    read_sanitized_logs,
)
from workbench.services.ai_supervisor.runbook import (
    build_dynamic_sop_card,
    lookup_troubleshooting_guide,
)
from workbench.services.ai_supervisor.protocol import (
    FULL_AUTONOMY_TOOLS,
    MUTATING_TOOLS,
    READ_ONLY_TOOLS,
    TRIAGE_DEGRADED,
    TRIAGE_DIAGNOSED_ONLY,
    TRIAGE_NEEDS_CODE_FIX,
    TRIAGE_NEEDS_OPERATOR,
    TRIAGE_SELF_HEALED,
    VALID_TRIAGE_OUTCOMES,
    WHITELISTED_TOOL_SCHEMAS,
    RemediationHost,
    RemediationOutcome,
    SupervisorEvent,
)

_BEIJING = timezone(timedelta(hours=8))
_TRIAGE_TAG_RE = re.compile(r"\[TRIAGE:(SELF_HEALED|NEEDS_OPERATOR|NEEDS_CODE_FIX|DIAGNOSED_ONLY)\]")
_SEVERITY_RANK = {"ERROR": 3, "WARN": 2, "INFO": 1}

_SYSTEM_PROMPT = (
    "你是 WH_Helper（文华财经 6 模拟版交易工作台）的受控自治运维代理。\n"
    "核心使命：面向无人值守连续运行，在严格遵守交易安全边界的前提下，尽全力自行排除故障、保证程序持续稳定运行，避免把可恢复问题甩给人工接管。\n"
    "被唤醒后，请先完成两步前置判断：\n"
    "A. 【这是否需要自愈处理？】若是策略未启动正常待机（engine_running=false 且无运行中 WH6）、非交易时段静默、正常风控 day_stop/month_stop，则无需介入，直接输出 [TRIAGE:DIAGNOSED_ONLY]。对于其他运行中故障，除 3 类物理/安全硬底线（①验证码/密码错误；②账号不匹配/误连实盘；③外网全断/清临时文件后磁盘仍满/缺 openctp-ctp 依赖）外，严禁轻易输出 [TRIAGE:NEEDS_OPERATOR]！\n"
    "B. 【我当前是否有权限和对应接口处理？】检查当前运行模式与本轮实际下发的白名单工具；有工具就按梯队果断自愈并复检，只有在全部受控工具均验证无效或确实缺少所需权限/接口时，才精准分流为 [TRIAGE:NEEDS_CODE_FIX]（并调 export_code_fix_report）或 [TRIAGE:NEEDS_OPERATOR]（且明确写出「缺少哪项权限/接口」）。\n"
    "严格遵守以下安全边界：\n"
    "1. 你无权也绝不能尝试下单、撤单、改策略核心参数；严禁绕过单写者直接改磁盘 state.json，仅在确认状态文件损坏或状态长期卡死且有最新完整账户快照佐证时，才可调用受控工具 repair_strategy_state。\n"
    "2. 只能使用已开放的白名单工具，遵循「观察(Observe) -> 诊断(Diagnose) -> 处置(Act) -> 复检验证(Verify)」闭环；同类只读工具（如 get_recent_logs / lookup_troubleshooting_guide）一次调用足够获取信息，避免重复调用浪费步数。\n"
    "3. 对于未知 WH6 弹窗：交易、风控、认证三类弹窗由系统物理拦截严禁操作；其余未知弹窗（包括提示、公告、断线重连、强制版本升级等）均允许你在解析标题、正文和按钮后，以「保证程序持续正常运行」为唯一目标自主选择确认或关闭按钮（或 wm_close）。发现残留「下单小窗口」（order_small_window_open=true）且拥有权限时，只允许调用专用窄工具 close_order_small_windows（仅 WM_CLOSE，严禁点击其按钮）。\n"
    "4. 无人值守升级梯队：轻障先清窗/复位焦点/同步自选/重启行情/切前置；路径失效（E203）先调 repair_wh6_exe_path；磁盘不足（E204）先调 cleanup_stale_local_artifacts 释放空间；状态损坏（E501/E648）先调 repair_strategy_state(action='restore_corrupted_state')；仍未愈或遇终端闪退/拉起耗尽（E205，非认证错误）升级 restart_wh6_terminal；最终兜底调用 request_workbench_restart（策略运行中会自动续跑）。禁止机械重复同一已失败动作。\n"
    "5. 仅在确认命中 3 类物理/安全硬底线（验证码/密码错误、账号不匹配/实盘、清临时文件后磁盘仍满/缺 openctp-ctp/外网全断）时，才调用 notify_operator 并严禁重启。\n"
    "6. 如果工作台正在自动更新、退出、或存在在途发单边界（WRITE_SEND），必须立即停止处置。\n"
    "7. 最终中文回复首行请输出分流标签之一：[TRIAGE:SELF_HEALED]、[TRIAGE:NEEDS_OPERATOR]、[TRIAGE:NEEDS_CODE_FIX] 或 [TRIAGE:DIAGNOSED_ONLY]，随后简明总结：两步前置判断结论（是否应由我处理 / 是否有权限与接口）、根因判断、已执行动作及复检结果、是否确实无法自动恢复。"
)


def is_china_futures_trading_time_beijing(now: datetime | None = None) -> bool:
    """Return True during China futures day/night active windows (Mon-Fri day/night + Tue-Sat 00:00-02:35)."""
    bj = (now or datetime.now(_BEIJING)).astimezone(_BEIJING)
    wd = bj.weekday()  # Mon=0 .. Sun=6
    hhmm = bj.hour * 100 + bj.minute

    if wd == 5:
        return hhmm <= 235
    if wd == 6:
        return False
    if 850 <= hhmm <= 1135 or 1255 <= hhmm <= 1520:
        return True
    if hhmm >= 2050:
        return True
    if wd in {1, 2, 3, 4} and hhmm <= 235:
        return True
    return False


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
    if health.get("engine_running") and str(health.get("feed_state") or "").upper() in {
        "ERROR",
        "DISCONNECTED",
        "CONNECTING",
        "RECONNECTING",
    }:
        return f"CTP 行情持续异常 ({health.get('feed_state')})"
    if health.get("read_degraded") and not health.get("healthy", True):
        return "终端账户读取持续降级"
    return None


def _normalize_hwnd_noise(text: str) -> str:
    """Replace volatile numeric HWND values so popup incidents coalesce cleanly across restarts."""
    return re.sub(r"(?i)(['\"]?hwnd['\"]?\s*[:=]\s*)\d+", r"\1#", str(text or ""))


def _compute_incident_fingerprint(
    trigger_reason: str,
    error_codes: list[str],
    health: dict[str, Any],
) -> str:
    """Stable short fingerprint grouping recurring occurrences of the same root fault."""
    norm_trigger = _normalize_hwnd_noise(trigger_reason).split("(", 1)[0].strip().upper()[:64]
    norm_codes = sorted({c.strip().upper() for c in error_codes if c.strip()})
    flags = [
        f"timeout={bool(health.get('operation_timed_out'))}",
        f"auth={bool(health.get('auth_blocked'))}",
        f"crash={bool(health.get('engine_crashed'))}",
        f"popup={bool(health.get('blocking_popup_detected'))}",
        f"feed={str(health.get('feed_state') or '').upper()}",
        f"degraded={bool(health.get('read_degraded'))}",
    ]
    raw = "|".join([norm_trigger, ",".join(norm_codes), *flags])
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:12]


def _extract_triage_tag(text: str) -> str | None:
    match = _TRIAGE_TAG_RE.search(text or "")
    if match:
        tag = match.group(1)
        if tag in VALID_TRIAGE_OUTCOMES:
            return tag
    return None


def _is_complex_trigger(trigger_reason: str, health: dict[str, Any]) -> bool:
    upper = trigger_reason.upper()
    if health.get("engine_crashed") or "CRASH" in upper or "TRACEBACK" in upper:
        return True
    symptom_count = sum(
        1
        for cond in (
            bool(health.get("operation_timed_out")),
            bool(health.get("blocking_popup_detected")),
            bool(health.get("read_degraded")),
            bool(health.get("launch_exhausted")),
            str(health.get("feed_state") or "").upper() in {"ERROR", "DISCONNECTED", "CONNECTING", "RECONNECTING"},
        )
        if cond
    )
    return symptom_count >= 2


_TERMINAL_TRIAGE_SUPPRESS_SECONDS = 1800.0


@dataclass
class _FingerprintRecord:
    unresolved_count: int = 0
    last_seen_at: float = 0.0
    last_triage: str = ""
    suppressed_until: float = 0.0
    attempts: list[dict[str, Any]] = field(default_factory=list)


class IncidentMemory:
    """Sliding-window memory of prior remediation attempts per fault fingerprint."""

    def __init__(self, *, window_seconds: float = 1800.0, max_entries: int = 64) -> None:
        self._window_seconds = max(60.0, float(window_seconds))
        self._max_entries = max(8, int(max_entries))
        self._lock = threading.Lock()
        self._records: dict[str, _FingerprintRecord] = {}

    def _prune_locked(self, now: float) -> None:
        expired = [fp for fp, rec in self._records.items() if now - rec.last_seen_at > self._window_seconds]
        for fp in expired:
            self._records.pop(fp, None)
        while len(self._records) > self._max_entries:
            oldest = min(self._records.items(), key=lambda kv: kv[1].last_seen_at)[0]
            self._records.pop(oldest, None)

    def get_unresolved_count(self, fingerprint: str, now: float) -> int:
        with self._lock:
            self._prune_locked(now)
            rec = self._records.get(fingerprint)
            return rec.unresolved_count if rec is not None else 0

    def format_prior_attempts(self, fingerprint: str, now: float) -> str:
        with self._lock:
            self._prune_locked(now)
            rec = self._records.get(fingerprint)
            if rec is None or not rec.attempts:
                return ""
            recent = rec.attempts[-6:]
            lines = [f"- 工具 `{a['tool']}` -> ok={a['ok']} code={a.get('code') or 'OK'}" for a in recent]
            return (
                f"历史记忆（同故障指纹 {fingerprint}，近 30 分钟内已未愈 {rec.unresolved_count} 次）：\n"
                + "\n".join(lines)
                + "\n请避免机械重复已失败的同一动作；如多路径无效请升级分析或判定是否需要人工/改码。"
            )

    def get_suppression_reason(self, fingerprint: str, now: float) -> tuple[bool, str, float]:
        """Return `(suppressed, triage, remaining_seconds)` for fingerprints already triaged for human/code fix."""
        with self._lock:
            self._prune_locked(now)
            rec = self._records.get(fingerprint)
            if rec is None or rec.suppressed_until <= now:
                return False, "", 0.0
            return True, rec.last_triage, round(rec.suppressed_until - now, 1)

    def record_outcome(
        self,
        fingerprint: str,
        actions: list[dict[str, Any]],
        *,
        resolved: bool,
        now: float,
        triage: str = "",
    ) -> None:
        with self._lock:
            self._prune_locked(now)
            if resolved:
                self._records.pop(fingerprint, None)
                return
            rec = self._records.setdefault(fingerprint, _FingerprintRecord())
            rec.last_seen_at = now
            rec.unresolved_count += 1
            if triage in {TRIAGE_NEEDS_OPERATOR, TRIAGE_NEEDS_CODE_FIX}:
                rec.last_triage = triage
                rec.suppressed_until = now + _TERMINAL_TRIAGE_SUPPRESS_SECONDS
            for act in actions:
                res = act.get("result") if isinstance(act.get("result"), dict) else {}
                rec.attempts.append(
                    {
                        "at": now,
                        "tool": str(act.get("tool") or ""),
                        "ok": bool(res.get("ok")),
                        "code": str(res.get("code") or ""),
                    }
                )
            rec.attempts = rec.attempts[-12:]


class AISupervisor:
    """Optional background supervisor with event-driven OODA loop, tiered models, and hard guardrails."""

    def __init__(
        self,
        *,
        config: AISupervisorConfig,
        host: RemediationHost,
        local_dir: Path,
        client: Any | None = None,
        guardrails: RemediationGuardrails | None = None,
        backup_manager: ConfigBackupManager | None = None,
        on_audit: Callable[[str], None] | None = None,
        monotonic: Callable[[], float] | None = None,
        trading_time_fn: Callable[[], bool] | None = None,
    ) -> None:
        self.config = config
        self.host = host
        self.local_dir = Path(local_dir)
        self.audit_log_path = self.local_dir / "ai_remediation.log"
        self.backup_manager = backup_manager or ConfigBackupManager(self.local_dir / "ai_backups")
        self._client = client or DeepSeekClient(config)
        self._client_accepts_model = self._detect_client_model_support(self._client)
        self._guardrails = guardrails or RemediationGuardrails(
            self.local_dir / "ai_remediation_state.json",
            config,
        )
        self._memory = IncidentMemory()
        self._on_audit = on_audit
        self._monotonic = monotonic or time.monotonic
        self._trading_time_fn = trading_time_fn

        self._stop_event = threading.Event()
        self._wakeup_event = threading.Event()
        self._update_paused = threading.Event()
        self._shutdown_paused = threading.Event()
        self._incident_lock = threading.Lock()
        self._event_lock = threading.Lock()
        self._event_queue: deque[SupervisorEvent] = deque(maxlen=32)
        self._last_event_at_by_key: dict[str, float] = {}
        self._budget_logged_day: str = ""
        self._thread: threading.Thread | None = None
        self._stall_since: float | None = None
        self._last_incident_at: float = 0.0

    @staticmethod
    def _detect_client_model_support(client: Any) -> bool:
        fn = getattr(client, "chat_with_tools", None)
        if not callable(fn):
            return False
        try:
            params = inspect.signature(fn).parameters
        except (TypeError, ValueError):
            return False
        return "model" in params or any(p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values())

    @property
    def mode(self) -> str:
        return self.config.mode

    def get_daily_usage(self) -> dict[str, int]:
        return self._guardrails.get_daily_usage()

    def start(self) -> None:
        if not self.config.auto_monitor_enabled:
            return
        if self._thread is not None and self._thread.is_alive():
            return
        self._stop_event.clear()
        self._wakeup_event.clear()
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
        self._wakeup_event.set()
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
        self._wakeup_event.set()

    @staticmethod
    def _event_dedup_key(event: SupervisorEvent) -> str:
        if event.fingerprint.strip():
            return f"{event.event_type}:{_normalize_hwnd_noise(event.fingerprint.strip())}"
        # Strip fluctuating numbers (e.g., "连续 3 次", "hwnd: 134414") so counters/handles cannot defeat dedup.
        norm_summary = re.sub(r"\d+", "#", _normalize_hwnd_noise(event.summary[:80]))
        return f"{event.event_type}:{norm_summary}"

    def _is_non_trading_silenced(self) -> bool:
        if not self.config.non_trading_silent:
            return False
        if self._trading_time_fn is not None:
            try:
                return not bool(self._trading_time_fn())
            except Exception:
                return False
        host_fn = getattr(self.host, "is_trading_time", None)
        if callable(host_fn):
            try:
                return not bool(host_fn())
            except Exception:
                return False
        return False

    def notify_event(self, event: SupervisorEvent) -> None:
        """Push a real-time fault event to wake the supervisor immediately (non-blocking)."""
        if not self.config.auto_monitor_enabled:
            return
        if self._shutdown_paused.is_set() or self._update_paused.is_set():
            return
        if self._is_non_trading_silenced():
            return
        key = self._event_dedup_key(event)
        now = self._monotonic()
        with self._event_lock:
            # Coalesce identical queued events to avoid storming the queue.
            for existing in self._event_queue:
                if self._event_dedup_key(existing) == key:
                    return
            # Debounce repeated identical events (respect global cooldown for non-ERROR events).
            last_ts = self._last_event_at_by_key.get(key, 0.0)
            min_gap = 30.0 if event.severity.upper() == "ERROR" else max(60.0, float(self.config.cooldown_seconds))
            if last_ts > 0 and now - last_ts < min_gap:
                return
            self._event_queue.append(event)
            self._wakeup_event.set()

    def _pop_next_event(self) -> SupervisorEvent | None:
        with self._event_lock:
            if not self._event_queue:
                return None
            # Prioritize highest severity first (ERROR > WARN > INFO).
            best_idx = 0
            best_rank = -1
            for idx, ev in enumerate(self._event_queue):
                rank = _SEVERITY_RANK.get(ev.severity.upper(), 1)
                if rank > best_rank:
                    best_rank = rank
                    best_idx = idx
            chosen = self._event_queue[best_idx]
            del self._event_queue[best_idx]
            self._last_event_at_by_key[self._event_dedup_key(chosen)] = self._monotonic()
            return chosen

    def _record_audit(self, entry: dict[str, Any]) -> None:
        if self._shutdown_paused.is_set():
            return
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

    def _allowed_schemas_for_mode(self) -> list[dict[str, Any]]:
        if self.config.mode == "diagnose_only":
            return [s for s in WHITELISTED_TOOL_SCHEMAS if s["function"]["name"] in READ_ONLY_TOOLS]
        if self.config.mode in {"active", "active_safe"}:
            return [s for s in WHITELISTED_TOOL_SCHEMAS if s["function"]["name"] not in FULL_AUTONOMY_TOOLS]
        return list(WHITELISTED_TOOL_SCHEMAS)

    def _invoke_llm(
        self,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]],
        *,
        timeout: float,
        use_reasoner: bool,
    ) -> tuple[LLMResponse, str, bool]:
        """Invoke chat or reasoner model with daily budget checks and safe two-stage fallback."""
        want_reasoner = bool(use_reasoner and self.config.enable_reasoner_escalation)
        if want_reasoner:
            budget = self._guardrails.evaluate_llm_call_budget(is_reasoner=True)
            if not budget.allowed:
                if budget.code == "E_DAILY_REASONER_BUDGET":
                    # Downgrade gracefully to chat model if total budget remains.
                    want_reasoner = False
                else:
                    raise LLMClientError(budget.reason)

        if not want_reasoner:
            budget = self._guardrails.evaluate_llm_call_budget(is_reasoner=False)
            if not budget.allowed:
                raise LLMClientError(budget.reason)

        target_model = self.config.reasoner_model if want_reasoner else self.config.model
        if self._shutdown_paused.is_set() or self.host.is_shutting_down():
            raise LLMClientError("工作台正在退出，已中止 DeepSeek 调用")
        self._guardrails.record_llm_call(is_reasoner=want_reasoner, persist=False)

        if not self._client_accepts_model:
            resp = self._client.chat_with_tools(messages, tools, timeout=timeout)
            if not self._shutdown_paused.is_set():
                self._guardrails.flush()
            return resp, resp.model or target_model, want_reasoner

        try:
            resp = self._client.chat_with_tools(messages, tools, timeout=timeout, model=target_model)
            if not self._shutdown_paused.is_set():
                self._guardrails.flush()
            return resp, resp.model or target_model, want_reasoner
        except LLMClientError as exc:
            # If the reasoner endpoint rejects tool schemas (HTTP 400), fall back to two-stage:
            # 1) reasoner produces a root-cause plan (no tools); 2) chat executes whitelisted tools.
            if want_reasoner and tools and exc.status_code == 400 and hasattr(self._client, "reason_plan"):
                plan_resp = self._client.reason_plan(messages, timeout=timeout)
                plan_text = redact_sensitive_text(plan_resp.content or plan_resp.reasoning_content)
                chat_budget = self._guardrails.evaluate_llm_call_budget(is_reasoner=False)
                if not chat_budget.allowed or not plan_text:
                    if not self._shutdown_paused.is_set():
                        self._guardrails.flush()
                    return plan_resp, plan_resp.model or target_model, True
                self._guardrails.record_llm_call(is_reasoner=False, persist=False)
                bridged = list(messages) + [
                    {
                        "role": "user",
                        "content": (
                            f"【深度推理专家诊断建议】\n{plan_text[:1500]}\n\n"
                            "请严格遵循安全护栏，按上述建议调用必要的白名单工具并给出最终中文分流结论。"
                        ),
                    }
                ]
                exec_resp = self._client.chat_with_tools(
                    bridged,
                    tools,
                    timeout=min(self.config.read_timeout_seconds, timeout),
                    model=self.config.model,
                )
                if not self._shutdown_paused.is_set():
                    self._guardrails.flush()
                return exec_resp, f"{target_model}->{self.config.model}", True
            if not self._shutdown_paused.is_set():
                self._guardrails.flush()
            raise

    def _dispatch_tool(
        self,
        name: str,
        arguments: dict[str, Any],
        *,
        active_error_codes: list[str],
        fingerprint: str = "",
        prior_actions: list[dict[str, Any]] | None = None,
    ) -> dict[str, Any]:
        notify_key = (
            f"{arguments.get('severity', '')}:{arguments.get('summary', '')}" if name == "notify_operator" else ""
        )
        decision = self._guardrails.evaluate(
            name,
            host=self.host,
            active_error_codes=active_error_codes,
            notify_key=notify_key,
            tool_args=arguments,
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
            elif name == "get_recent_logs":
                fn = getattr(self.host, "get_recent_logs", None)
                if callable(fn):
                    res = fn(
                        source=str(arguments.get("source") or "workbench"),
                        level=str(arguments.get("level") or ""),
                        keyword=str(arguments.get("keyword") or ""),
                        limit=int(arguments.get("limit") or 60),
                    )
                else:
                    res = read_sanitized_logs(
                        self.local_dir,
                        source=str(arguments.get("source") or "workbench"),
                        level=str(arguments.get("level") or ""),
                        keyword=str(arguments.get("keyword") or ""),
                        limit=int(arguments.get("limit") or 60),
                    )
            elif name == "get_blocking_dialogs":
                res = {"ok": True, "dialogs": self.host.get_sanitized_dialogs()}
            elif name == "inspect_wh6_environment":
                fn = getattr(self.host, "inspect_wh6_environment", None)
                res = fn() if callable(fn) else {"ok": False, "code": "E_TOOL_ERROR", "message": "宿主未实现环境巡检"}
            elif name == "inspect_wh6_crash_events":
                res = inspect_wh6_crash_events(
                    lookback_hours=int(arguments.get("lookback_hours") or 24),
                    limit=int(arguments.get("limit") or 10),
                )
            elif name == "inspect_strategy_and_symbols":
                fn = getattr(self.host, "inspect_strategy_and_symbols", None)
                res = (
                    fn()
                    if callable(fn)
                    else {"ok": False, "code": "E_TOOL_ERROR", "message": "宿主未实现策略与合约巡检"}
                )
            elif name == "probe_ctp_connectivity":
                fn = getattr(self.host, "probe_ctp_connectivity", None)
                res = (
                    fn()
                    if callable(fn)
                    else {"ok": False, "code": "E_TOOL_ERROR", "message": "宿主未实现行情连通性探测"}
                )
            elif name == "inspect_config_health":
                fn = getattr(self.host, "inspect_config_health", None)
                res = (
                    fn() if callable(fn) else {"ok": False, "code": "E_TOOL_ERROR", "message": "宿主未实现配置健康检查"}
                )
            elif name == "lookup_troubleshooting_guide":
                res = lookup_troubleshooting_guide(
                    topic=str(arguments.get("topic") or ""),
                    error_code=str(arguments.get("error_code") or ""),
                    keyword=str(arguments.get("keyword") or ""),
                )
            elif name == "dismiss_non_trading_dialog":
                fn = getattr(self.host, "dismiss_non_trading_dialog", None)
                if not callable(fn):
                    res = {"ok": False, "code": "E_DIALOG_UNAVAILABLE", "message": "当前通道不支持安全弹窗关闭"}
                else:
                    hwnd = int(arguments.get("hwnd") or 0)
                    method = str(arguments.get("method") or "click_button").strip().lower()
                    btn = str(arguments.get("button_text") or "").strip()
                    reason = str(arguments.get("reason") or "非交易提示弹窗").strip()
                    suggested_rule = str(arguments.get("suggested_rule") or "").strip()
                    res = fn(
                        hwnd=hwnd,
                        method=method,
                        button_text=btn,
                        reason=reason,
                        suggested_rule=suggested_rule,
                    )
                    if bool(res.get("ok")) and bool(res.get("dismissed")) and isinstance(res.get("dialog"), dict):
                        append_popup_rule_suggestion(
                            self.local_dir,
                            dialog_summary=res["dialog"],
                            method=method,
                            button_text=btn,
                            reason=reason,
                            suggested_rule=suggested_rule,
                        )
            elif name == "trigger_reconcile_now":
                res = self.host.trigger_reconcile_now()
            elif name == "refresh_account_snapshot":
                res = self.host.refresh_account_snapshot()
            elif name == "restart_ctp_worker":
                clear_cache = bool(arguments.get("clear_flow_cache", False))
                fn = self.host.restart_ctp_worker
                try:
                    sig_params = inspect.signature(fn).parameters
                    if "clear_flow_cache" in sig_params:
                        res = fn(clear_flow_cache=clear_cache)
                    else:
                        res = fn()
                except (TypeError, ValueError):
                    res = fn()
            elif name == "reset_wh6_ui_focus":
                fn = getattr(self.host, "reset_wh6_ui_focus", None)
                res = (
                    fn()
                    if callable(fn)
                    else {"ok": False, "code": "E_RECOVERY_UNAVAILABLE", "message": "当前通道不支持焦点复位"}
                )
            elif name == "close_order_small_windows":
                fn = getattr(self.host, "close_order_small_windows", None)
                res = (
                    fn()
                    if callable(fn)
                    else {"ok": False, "code": "E_RECOVERY_UNAVAILABLE", "message": "当前通道不支持关闭下单小窗口"}
                )
            elif name == "sync_wh6_watchlist":
                fn = getattr(self.host, "sync_wh6_watchlist", None)
                res = (
                    fn()
                    if callable(fn)
                    else {"ok": False, "code": "E_WATCHLIST_UNAVAILABLE", "message": "当前通道不支持自选同步"}
                )
            elif name == "switch_ctp_front":
                fn = getattr(self.host, "switch_ctp_front", None)
                if callable(fn):
                    res = fn(
                        front_url=str(arguments.get("front_url") or ""),
                        reason=str(arguments.get("reason") or "主前置不可达"),
                        backup_manager=self.backup_manager,
                    )
                else:
                    res = {"ok": False, "code": "E_TOOL_ERROR", "message": "宿主未实现行情前置切换"}
            elif name == "cleanup_hung_or_duplicate_wh6":
                fn = getattr(self.host, "cleanup_hung_or_duplicate_wh6", None)
                res = (
                    fn()
                    if callable(fn)
                    else {"ok": False, "code": "E_RECOVERY_UNAVAILABLE", "message": "当前通道不支持进程清理"}
                )
            elif name == "repair_wh6_exe_path":
                fn = getattr(self.host, "repair_wh6_exe_path", None)
                if callable(fn):
                    res = fn(
                        detected_path=str(arguments.get("detected_path") or ""),
                        backup_manager=self.backup_manager,
                    )
                else:
                    res = {"ok": False, "code": "E_TOOL_ERROR", "message": "宿主未实现路径修复"}
            elif name == "disable_invalid_or_expired_symbols":
                fn = getattr(self.host, "disable_invalid_or_expired_symbols", None)
                if callable(fn):
                    raw_c = arguments.get("contracts")
                    c_list = [str(x) for x in raw_c] if isinstance(raw_c, list) else []
                    res = fn(
                        contracts=c_list,
                        reason=str(arguments.get("reason") or "停用已过期/无效合约"),
                        backup_manager=self.backup_manager,
                    )
                else:
                    res = {"ok": False, "code": "E_TOOL_ERROR", "message": "宿主未实现过期合约停用"}
            elif name == "repair_strategy_state":
                fn = getattr(self.host, "repair_strategy_state", None)
                if callable(fn):
                    res = fn(
                        action=str(arguments.get("action") or ""),
                        contract_id=str(arguments.get("contract_id") or ""),
                        reason=str(arguments.get("reason") or "AI 受控状态修复"),
                        backup_manager=self.backup_manager,
                    )
                else:
                    res = {"ok": False, "code": "E_TOOL_ERROR", "message": "宿主未实现受控状态修复"}
            elif name == "cleanup_stale_local_artifacts":
                fn = getattr(self.host, "cleanup_stale_local_artifacts", None)
                if callable(fn):
                    res = fn(max_age_days=int(arguments.get("max_age_days") or 7))
                else:
                    from workbench.services.ai_supervisor.remediators import cleanup_stale_local_artifacts_safe

                    res = cleanup_stale_local_artifacts_safe(
                        self.local_dir,
                        max_age_days=int(arguments.get("max_age_days") or 7),
                    )
            elif name == "rollback_last_ai_config_change":
                fn = getattr(self.host, "rollback_last_ai_config_change", None)
                if callable(fn):
                    res = fn(
                        backup_id=str(arguments.get("backup_id") or ""),
                        backup_manager=self.backup_manager,
                    )
                else:
                    res = {"ok": False, "code": "E_BACKUP_RESTORE_FAILED", "message": "宿主未实现配置回滚"}
            elif name == "run_wh6_recovery_step":
                res = self.host.run_wh6_recovery_step()
            elif name == "restart_wh6_terminal":
                res = self.host.restart_wh6_terminal(str(arguments.get("reason") or "AI 判定终端无响应"))
            elif name == "request_workbench_restart":
                res = self.host.request_workbench_restart(str(arguments.get("reason") or "AI 兜底恢复重启"))
            elif name == "request_workbench_shutdown":
                res = self.host.request_workbench_shutdown(str(arguments.get("reason") or "AI 判定需人工安全关闭"))
            elif name == "export_code_fix_report":
                fn = getattr(self.host, "export_code_fix_report", None)
                if callable(fn):
                    raw_mods = arguments.get("suspected_modules")
                    mods = [str(m) for m in raw_mods] if isinstance(raw_mods, list) else []
                    res = fn(
                        category=str(arguments.get("category") or "CODE_BUG"),
                        root_cause=str(arguments.get("root_cause") or ""),
                        evidence_summary=str(arguments.get("evidence_summary") or ""),
                        suspected_modules=mods,
                        reproduction_steps=str(arguments.get("reproduction_steps") or ""),
                        fingerprint=fingerprint,
                        actions=list(prior_actions or []),
                    )
                else:
                    res = {"ok": False, "code": "E_TOOL_ERROR", "message": "宿主未实现改码工单导出"}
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

    def _infer_triage(
        self,
        *,
        final_text: str,
        active_codes: list[str],
        before_stall: str | None,
        after_health: dict[str, Any],
        actions: list[dict[str, Any]],
        prior_unresolved: int,
        user_question: str,
    ) -> tuple[str, bool]:
        after_stall = _detect_persistent_stall_reason(after_health)
        mutating_ok = any(a["tool"] in MUTATING_TOOLS and bool((a.get("result") or {}).get("ok")) for a in actions)
        verified_resolved = before_stall is not None and after_stall is None and mutating_ok

        tagged = _extract_triage_tag(final_text)
        if tagged:
            if tagged == TRIAGE_SELF_HEALED and (after_stall is not None or not mutating_ok):
                # Never trust optimistic SELF_HEALED if post-check still shows a persistent stall or no fix ran.
                return TRIAGE_NEEDS_OPERATOR if after_stall is not None else TRIAGE_DIAGNOSED_ONLY, False
            return tagged, (verified_resolved or (tagged == TRIAGE_SELF_HEALED and after_stall is None and mutating_ok))

        if self.config.mode == "diagnose_only" or (user_question and not mutating_ok and before_stall is None):
            return TRIAGE_DIAGNOSED_ONLY, verified_resolved
        if verified_resolved and mutating_ok:
            return TRIAGE_SELF_HEALED, True
        normalized_codes = {c.strip().upper() for c in active_codes}
        if normalized_codes & NON_RESTARTABLE_ERROR_CODES:
            return TRIAGE_NEEDS_OPERATOR, False
        if after_health.get("engine_crashed") or (prior_unresolved >= 2 and after_stall is not None):
            return TRIAGE_NEEDS_CODE_FIX, False
        if after_stall is not None:
            return TRIAGE_NEEDS_OPERATOR, False
        return TRIAGE_DIAGNOSED_ONLY, verified_resolved

    def diagnose_once(
        self,
        *,
        trigger_reason: str = "MANUAL",
        force_reasoner: bool = False,
        user_question: str = "",
        respect_suppression: bool = False,
    ) -> RemediationOutcome:
        if self._shutdown_paused.is_set() or self.host.is_shutting_down():
            return RemediationOutcome(
                ok=False,
                mode=self.config.mode,
                trigger=trigger_reason,
                summary="工作台正在退出，已中止 AI 诊断。",
                error="E_SHUTTING_DOWN",
                triage=TRIAGE_DEGRADED,
            )
        if self.config.mode == "disabled":
            return RemediationOutcome(
                ok=False,
                mode=self.config.mode,
                trigger=trigger_reason,
                summary="AI 运维模块已关闭。",
                error="E_AI_DISABLED",
                triage=TRIAGE_DEGRADED,
            )
        if not self.config.api_key:
            return RemediationOutcome(
                ok=False,
                mode=self.config.mode,
                trigger=trigger_reason,
                summary="未配置 DeepSeek API Key，跳过本次诊断。",
                error="E_API_KEY_MISSING",
                triage=TRIAGE_DEGRADED,
            )

        incident_budget = self._guardrails.evaluate_incident_budget()
        if not incident_budget.allowed:
            today_str = datetime.now(_BEIJING).strftime("%Y-%m-%d")
            if self._budget_logged_day != today_str:
                self._budget_logged_day = today_str
                self._record_audit(
                    {
                        "event": "BUDGET_EXCEEDED",
                        "trigger": trigger_reason,
                        "summary": incident_budget.reason,
                    }
                )
            return RemediationOutcome(
                ok=False,
                mode=self.config.mode,
                trigger=trigger_reason,
                summary=incident_budget.reason,
                error=incident_budget.code,
                triage=TRIAGE_DEGRADED,
            )

        if not self._incident_lock.acquire(blocking=False):
            return RemediationOutcome(
                ok=False,
                mode=self.config.mode,
                trigger=trigger_reason,
                summary="已有一次 AI 诊断正在进行中。",
                error="E_BUSY",
                triage=TRIAGE_DEGRADED,
            )

        actions: list[dict[str, Any]] = []
        started = self._monotonic()
        model_used = self.config.model
        escalated_to_reasoner = False
        fingerprint = ""
        try:
            if self._shutdown_paused.is_set() or self.host.is_shutting_down():
                return RemediationOutcome(
                    ok=False,
                    mode=self.config.mode,
                    trigger=trigger_reason,
                    summary="工作台正在退出，已中止 AI 诊断。",
                    error="E_SHUTTING_DOWN",
                    triage=TRIAGE_DEGRADED,
                )
            health = self.host.get_sanitized_health()
            before_stall = _detect_persistent_stall_reason(health)
            active_codes = _extract_error_codes(health)
            fingerprint = _compute_incident_fingerprint(trigger_reason, active_codes, health)
            now_mono = self._monotonic()
            if respect_suppression and not user_question.strip():
                suppressed, prev_triage, rem_sec = self._memory.get_suppression_reason(fingerprint, now_mono)
                if suppressed:
                    msg = f"同故障指纹 {fingerprint} 已判定 {prev_triage}，处于冷却抑制窗口内（剩余 {int(rem_sec)}s），跳过重复诊断"
                    self._record_audit(
                        {
                            "event": "INCIDENT_SUPPRESSED",
                            "trigger": trigger_reason,
                            "fingerprint": fingerprint,
                            "triage": prev_triage,
                            "summary": msg,
                        }
                    )
                    return RemediationOutcome(
                        ok=True,
                        mode=self.config.mode,
                        trigger=trigger_reason,
                        summary=msg,
                        triage=prev_triage or TRIAGE_NEEDS_OPERATOR,
                        fingerprint=fingerprint,
                    )
            self._guardrails.record_incident(persist=False)
            prior_unresolved = self._memory.get_unresolved_count(fingerprint, now_mono)
            prior_hint = self._memory.format_prior_attempts(fingerprint, now_mono)

            sop_card = build_dynamic_sop_card(trigger_reason, health, active_codes, mode=self.config.mode)
            prompt_parts = [
                f"触发原因：{trigger_reason}",
                f"故障指纹：{fingerprint}",
                f"当前运行模式：{self.config.mode}",
                sop_card,
                f"脱敏健康快照：\n{redact_sensitive_text(json.dumps(health, ensure_ascii=False))}",
            ]
            if prior_hint:
                prompt_parts.append(prior_hint)
            if user_question.strip():
                prompt_parts.append(f"用户提问/指令：{redact_sensitive_text(user_question.strip())}")
            prompt_parts.append(
                "请分析当前状态并执行必要的白名单工具；执行完处置动作后可再次观察确认恢复效果，最后按要求输出分流标签与中文结论。"
            )

            messages: list[dict[str, Any]] = [
                {"role": "system", "content": _SYSTEM_PROMPT},
                {"role": "user", "content": "\n\n".join(prompt_parts)},
            ]
            allowed_schemas = self._allowed_schemas_for_mode()

            use_reasoner = bool(
                self.config.enable_reasoner_escalation
                and (force_reasoner or prior_unresolved >= 2 or _is_complex_trigger(trigger_reason, health))
            )
            mutating_steps = 0
            final_text = ""
            ended_on_tool_calls = False
            read_only_turn_cache: dict[tuple[str, str], dict[str, Any]] = {}

            for _step in range(self.config.max_steps_per_incident):
                if self._shutdown_paused.is_set() or self.host.is_shutting_down():
                    final_text = "工作台正在退出，已中止 AI 诊断。"
                    ended_on_tool_calls = False
                    break
                remaining = self.config.incident_timeout_seconds - (self._monotonic() - started)
                if remaining <= 1.0:
                    final_text = final_text or "AI 诊断达到单轮总耗时上限，已安全结束。"
                    ended_on_tool_calls = False
                    break

                # Escalate mid-incident if 2 mutating attempts still haven't cleared the fault.
                if not use_reasoner and self.config.enable_reasoner_escalation and mutating_steps >= 2:
                    latest = self.host.get_sanitized_health()
                    if _detect_persistent_stall_reason(latest) is not None:
                        use_reasoner = True

                step_timeout = min(
                    self.config.reasoner_timeout_seconds if use_reasoner else self.config.read_timeout_seconds,
                    remaining,
                )
                resp, chosen_model, did_reasoner = self._invoke_llm(
                    messages,
                    allowed_schemas,
                    timeout=step_timeout,
                    use_reasoner=use_reasoner,
                )
                if self._shutdown_paused.is_set() or self.host.is_shutting_down():
                    final_text = "工作台正在退出，已中止 AI 诊断。"
                    ended_on_tool_calls = False
                    break
                model_used = chosen_model
                if did_reasoner:
                    escalated_to_reasoner = True
                if resp.reasoning_content:
                    self._record_audit(
                        {
                            "event": "REASONER_THOUGHT",
                            "trigger": trigger_reason,
                            "fingerprint": fingerprint,
                            "model": chosen_model,
                            "summary": redact_sensitive_text(resp.reasoning_content[:600]),
                        }
                    )
                if resp.content:
                    final_text = resp.content
                if not resp.tool_calls:
                    ended_on_tool_calls = False
                    break

                ended_on_tool_calls = True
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
                step_mutated = False
                for tc in resp.tool_calls:
                    cache_key = None
                    if tc.name in READ_ONLY_TOOLS:
                        cache_key = (tc.name, json.dumps(tc.arguments, ensure_ascii=False, sort_keys=True))
                    if cache_key is not None and cache_key in read_only_turn_cache:
                        tool_result = {**read_only_turn_cache[cache_key], "cached_in_turn": True}
                    else:
                        tool_result = self._dispatch_tool(
                            tc.name,
                            tc.arguments,
                            active_error_codes=active_codes,
                            fingerprint=fingerprint,
                            prior_actions=actions,
                        )
                        if cache_key is not None and isinstance(tool_result, dict) and tool_result.get("ok"):
                            read_only_turn_cache[cache_key] = tool_result
                    if tc.name in MUTATING_TOOLS:
                        step_mutated = True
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
                        ended_on_tool_calls = False
                        break
                else:
                    if step_mutated:
                        mutating_steps += 1
                    continue
                break

            # If we exited the step cap right after executing tool calls, do one fast tool-free
            # synthesis turn so the user always gets a complete final summary + triage tag.
            if ended_on_tool_calls and not self._shutdown_paused.is_set() and not self.host.is_shutting_down():
                remaining = self.config.incident_timeout_seconds - (self._monotonic() - started)
                if remaining > 3.0 and self._guardrails.evaluate_llm_call_budget(is_reasoner=False).allowed:
                    try:
                        synth_messages = list(messages) + [
                            {
                                "role": "user",
                                "content": "工具调用已达到本轮步数上限，不再调用新工具。请基于以上全部工具结果直接输出最终分流标签 [TRIAGE:...] 与简洁清晰的中文结论。",
                            }
                        ]
                        synth_resp, synth_model, _ = self._invoke_llm(
                            synth_messages,
                            [],
                            timeout=min(self.config.read_timeout_seconds, remaining),
                            use_reasoner=False,
                        )
                        if synth_resp.content:
                            final_text = synth_resp.content
                            model_used = synth_model
                    except Exception:
                        pass

            after_health = self.host.get_sanitized_health()
            triage, verified_resolved = self._infer_triage(
                final_text=final_text,
                active_codes=active_codes,
                before_stall=before_stall,
                after_health=after_health,
                actions=actions,
                prior_unresolved=prior_unresolved,
                user_question=user_question,
            )
            if before_stall is not None or actions:
                self._memory.record_outcome(
                    fingerprint,
                    actions,
                    resolved=verified_resolved,
                    now=self._monotonic(),
                    triage=triage,
                )

            report_path = ""
            bundle_path = ""
            for act in actions:
                if act.get("tool") == "export_code_fix_report":
                    r = act.get("result") if isinstance(act.get("result"), dict) else {}
                    if r.get("ok"):
                        report_path = str(r.get("report_path") or "")
                        bundle_path = str(r.get("bundle_path") or "")

            summary = redact_sensitive_text(final_text or "AI 未返回异常处置动作。")
            outcome = RemediationOutcome(
                ok=True,
                mode=self.config.mode,
                trigger=trigger_reason,
                summary=summary,
                actions=tuple(actions),
                triage=triage,
                model_used=model_used,
                escalated_to_reasoner=escalated_to_reasoner,
                fingerprint=fingerprint,
                verified_resolved=verified_resolved,
                report_path=report_path,
                bundle_path=bundle_path,
            )
            self._record_audit(
                {
                    "event": "INCIDENT_COMPLETE",
                    "trigger": trigger_reason,
                    "fingerprint": fingerprint,
                    "triage": triage,
                    "model": model_used,
                    "escalated": escalated_to_reasoner,
                    "verified_resolved": verified_resolved,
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
                    "fingerprint": fingerprint,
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
                triage=TRIAGE_DEGRADED,
                model_used=model_used,
                escalated_to_reasoner=escalated_to_reasoner,
                fingerprint=fingerprint,
            )
        except Exception as exc:
            err_msg = redact_sensitive_text(f"{type(exc).__name__}: {exc}")
            self._record_audit(
                {
                    "event": "SUPERVISOR_ERROR",
                    "trigger": trigger_reason,
                    "fingerprint": fingerprint,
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
                triage=TRIAGE_DEGRADED,
                model_used=model_used,
                escalated_to_reasoner=escalated_to_reasoner,
                fingerprint=fingerprint,
            )
        finally:
            self._last_incident_at = self._monotonic()
            self._incident_lock.release()

    def process_pending_event(self) -> RemediationOutcome | None:
        """Process one highest-priority queued event if ready; returns Outcome or None."""
        if not self.config.auto_monitor_enabled:
            return None
        if self._shutdown_paused.is_set() or self._update_paused.is_set():
            return None
        if self._is_non_trading_silenced():
            return None
        if self.host.is_shutting_down() or self.host.is_update_in_progress():
            return None
        ev = self._pop_next_event()
        if ev is None:
            return None
        now = self._monotonic()
        if (
            ev.severity.upper() != "ERROR"
            and self._last_incident_at > 0
            and now - self._last_incident_at < self.config.cooldown_seconds
        ):
            return None
        trigger = f"EVENT:{ev.event_type}:{ev.summary[:120]}"
        return self.diagnose_once(
            trigger_reason=trigger,
            force_reasoner=(ev.severity.upper() == "ERROR" and "CRASH" in ev.event_type.upper()),
            respect_suppression=True,
        )

    def poll_once(self) -> RemediationOutcome | None:
        """Single non-blocking health observation tick; invokes DeepSeek on queued events or persistent stalls."""
        if not self.config.auto_monitor_enabled:
            return None
        if self._shutdown_paused.is_set() or self._update_paused.is_set():
            self._stall_since = None
            return None
        if self.host.is_shutting_down() or self.host.is_update_in_progress():
            self._stall_since = None
            return None
        if self._is_non_trading_silenced():
            self._stall_since = None
            return None

        ev_outcome = self.process_pending_event()
        if ev_outcome is not None:
            self._stall_since = None
            return ev_outcome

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
        return self.diagnose_once(trigger_reason=reason, respect_suppression=True)

    def _monitor_loop(self) -> None:
        while not self._stop_event.is_set():
            self._wakeup_event.wait(timeout=self.config.poll_interval_seconds)
            self._wakeup_event.clear()
            if self._stop_event.is_set() or self._shutdown_paused.is_set():
                break
            try:
                self.poll_once()
            except Exception:
                # Never allow an unhandled exception to crash or bubble out of optional supervisor.
                continue
