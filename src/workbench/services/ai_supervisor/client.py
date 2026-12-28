"""Stdlib-only OpenAI-compatible DeepSeek Chat + Reasoner Tool Calling client."""

from __future__ import annotations

from dataclasses import dataclass, field
import json
from typing import Any, Callable, Sequence
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen

from contracts.logging_setup import redact_sensitive_text
from workbench.services.ai_supervisor.config import AISupervisorConfig

_MAX_RESPONSE_BYTES = 1024 * 1024


class LLMClientError(RuntimeError):
    """Raised when the DeepSeek API call fails (guaranteed secret-free message)."""

    def __init__(self, message: str, *, status_code: int | None = None) -> None:
        super().__init__(redact_sensitive_text(message))
        self.status_code = status_code


@dataclass(frozen=True)
class LLMToolCall:
    call_id: str
    name: str
    arguments: dict[str, Any]


@dataclass(frozen=True)
class LLMResponse:
    content: str
    tool_calls: tuple[LLMToolCall, ...] = ()
    finish_reason: str = ""
    model: str = ""
    reasoning_content: str = ""
    usage: dict[str, int] = field(default_factory=dict)


def _is_reasoner_model(model_name: str) -> bool:
    return "reasoner" in model_name.lower() or "r1" in model_name.lower()


class DeepSeekClient:
    """Minimal stdlib HTTP client for DeepSeek chat & reasoner completions."""

    def __init__(
        self,
        config: AISupervisorConfig,
        *,
        opener: Callable[..., Any] | None = None,
    ) -> None:
        self.config = config
        self._open = opener or urlopen

    def chat_with_tools(
        self,
        messages: Sequence[dict[str, Any]],
        tools: Sequence[dict[str, Any]],
        *,
        timeout: float | None = None,
        model: str | None = None,
        max_tokens: int | None = None,
        temperature: float | None = None,
    ) -> LLMResponse:
        if not self.config.api_key:
            raise LLMClientError("未配置 DeepSeek API Key")

        target_model = str(model or self.config.model).strip() or self.config.model
        reasoner = _is_reasoner_model(target_model)
        endpoint = f"{self.config.base_url.rstrip('/')}/chat/completions"

        payload: dict[str, Any] = {
            "model": target_model,
            "messages": list(messages),
            "max_tokens": int(max_tokens if max_tokens is not None else (2048 if reasoner else 1000)),
        }
        if not reasoner:
            payload["temperature"] = float(0.1 if temperature is None else temperature)
        if tools:
            payload["tools"] = list(tools)
            payload["tool_choice"] = "auto"

        raw_body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        req = Request(
            endpoint,
            data=raw_body,
            headers={
                "Content-Type": "application/json",
                "Authorization": f"Bearer {self.config.api_key}",
                "User-Agent": "WH_Helper-AISupervisor/2.0",
            },
            method="POST",
        )
        default_timeout = self.config.reasoner_timeout_seconds if reasoner else self.config.read_timeout_seconds
        effective_timeout = float(timeout if timeout is not None else default_timeout)
        try:
            with self._open(req, timeout=effective_timeout) as resp:
                data = resp.read(_MAX_RESPONSE_BYTES + 1)
        except HTTPError as exc:
            raise LLMClientError(f"DeepSeek API 返回 HTTP {exc.code}", status_code=exc.code) from None
        except URLError as exc:
            raise LLMClientError(f"DeepSeek API 网络不可达 ({type(exc.reason).__name__})") from None
        except TimeoutError:
            raise LLMClientError("DeepSeek API 请求超时") from None
        except OSError as exc:
            raise LLMClientError(f"DeepSeek API 通信失败 ({type(exc).__name__})") from None

        if len(data) > _MAX_RESPONSE_BYTES:
            raise LLMClientError("DeepSeek API 响应体积超出上限")
        try:
            parsed = json.loads(data.decode("utf-8"))
        except (UnicodeError, ValueError):
            raise LLMClientError("DeepSeek API 返回非有效 JSON") from None

        choices = parsed.get("choices") if isinstance(parsed, dict) else None
        if not isinstance(choices, list) or not choices or not isinstance(choices[0], dict):
            raise LLMClientError("DeepSeek API 响应缺少有效 choices")

        choice = choices[0]
        message = choice.get("message") or {}
        if not isinstance(message, dict):
            raise LLMClientError("DeepSeek API 响应缺少 message")

        content = str(message.get("content") or "").strip()
        reasoning_content = str(message.get("reasoning_content") or "").strip()
        raw_calls = message.get("tool_calls") or []
        tool_calls: list[LLMToolCall] = []
        if isinstance(raw_calls, list):
            for idx, item in enumerate(raw_calls):
                if not isinstance(item, dict):
                    continue
                fn = item.get("function")
                if not isinstance(fn, dict):
                    continue
                name = str(fn.get("name") or "").strip()
                if not name:
                    continue
                call_id = str(item.get("id") or f"call_{idx}")
                raw_args = fn.get("arguments")
                args: dict[str, Any] = {}
                if isinstance(raw_args, dict):
                    args = dict(raw_args)
                elif isinstance(raw_args, str) and raw_args.strip():
                    try:
                        decoded = json.loads(raw_args)
                        if isinstance(decoded, dict):
                            args = decoded
                    except ValueError:
                        args = {}
                tool_calls.append(LLMToolCall(call_id=call_id, name=name, arguments=args))

        usage_raw = parsed.get("usage") if isinstance(parsed, dict) else None
        usage: dict[str, int] = {}
        if isinstance(usage_raw, dict):
            for k in ("prompt_tokens", "completion_tokens", "total_tokens"):
                v = usage_raw.get(k)
                if isinstance(v, int):
                    usage[k] = v

        return LLMResponse(
            content=content,
            tool_calls=tuple(tool_calls),
            finish_reason=str(choice.get("finish_reason") or ""),
            model=str(parsed.get("model") or target_model),
            reasoning_content=reasoning_content,
            usage=usage,
        )

    def reason_plan(
        self,
        messages: Sequence[dict[str, Any]],
        *,
        timeout: float | None = None,
    ) -> LLMResponse:
        """Invoke the configured reasoner model without tools for deep root-cause planning."""
        return self.chat_with_tools(
            messages,
            (),
            timeout=timeout,
            model=self.config.reasoner_model,
            max_tokens=2048,
        )
