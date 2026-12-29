"""Configuration and Windows Credential Manager storage for optional AI supervisor (zero Qt)."""

from __future__ import annotations

from dataclasses import dataclass
import json
import os
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from contracts.vault import VaultError, WindowsVault

VALID_AI_MODES = frozenset(
    {
        "disabled",
        "diagnose_only",
        "dry_run",
        "active",
        "active_safe",
        "active_full",
    }
)
DEFAULT_BASE_URL = "https://api.deepseek.com/v1"
DEFAULT_MODEL = "deepseek-chat"
DEFAULT_REASONER_MODEL = "deepseek-reasoner"
AI_VAULT_TARGET = "WH_Helper/ai_supervisor/deepseek"


class AISupervisorConfigError(VaultError):
    """Raised when AI supervisor configuration fails validation."""


def _validate_base_url(raw: str) -> str:
    url = raw.strip().rstrip("/")
    if not url:
        return DEFAULT_BASE_URL
    parsed = urlsplit(url)
    host = (parsed.hostname or "").lower()
    if parsed.scheme == "https" and host:
        return url
    if parsed.scheme == "http" and host in {"127.0.0.1", "localhost"}:
        return url
    raise AISupervisorConfigError("API Base URL 必须使用 HTTPS（本地调试仅允许 http://127.0.0.1 或 localhost）")


def _validate_model_name(raw: str, *, default: str) -> str:
    clean = str(raw or default).strip() or default
    if len(clean) > 128 or any(ch.isspace() for ch in clean):
        raise AISupervisorConfigError("模型名称格式无效")
    return clean


@dataclass(frozen=True, repr=False)
class AISupervisorConfig:
    """Validated optional AI supervisor configuration (API key hidden from repr)."""

    mode: str = "disabled"
    base_url: str = DEFAULT_BASE_URL
    model: str = DEFAULT_MODEL
    reasoner_model: str = DEFAULT_REASONER_MODEL
    enable_reasoner_escalation: bool = True
    non_trading_silent: bool = True
    api_key: str = ""
    key_source: str = ""  # "vault" | "env" | "config" | ""
    poll_interval_seconds: float = 10.0
    stall_threshold_seconds: float = 30.0
    cooldown_seconds: float = 120.0
    max_steps_per_incident: int = 5
    connect_timeout_seconds: float = 5.0
    read_timeout_seconds: float = 25.0
    reasoner_timeout_seconds: float = 45.0
    incident_timeout_seconds: float = 75.0
    max_wh6_restarts_per_15m: int = 1
    max_workbench_restarts_per_30m: int = 1
    max_workbench_restarts_per_day: int = 3
    max_incidents_per_day: int = 30
    max_llm_calls_per_day: int = 120
    max_reasoner_calls_per_day: int = 20

    def __repr__(self) -> str:
        return (
            f"AISupervisorConfig(mode={self.mode!r}, base_url={self.base_url!r}, "
            f"model={self.model!r}, reasoner_model={self.reasoner_model!r}, "
            f"has_api_key={bool(self.api_key)}, key_source={self.key_source!r})"
        )

    @property
    def enabled(self) -> bool:
        return self.mode != "disabled"

    @property
    def auto_monitor_enabled(self) -> bool:
        return self.mode in {"dry_run", "active", "active_safe", "active_full"} and bool(self.api_key.strip())

    @property
    def mutating_enabled(self) -> bool:
        return self.mode in {"active", "active_safe", "active_full"}

    @property
    def full_autonomy_enabled(self) -> bool:
        return self.mode == "active_full"

    def to_view_dict(self) -> dict[str, object]:
        return {
            "mode": self.mode,
            "base_url": self.base_url,
            "model": self.model,
            "reasoner_model": self.reasoner_model,
            "enable_reasoner_escalation": self.enable_reasoner_escalation,
            "non_trading_silent": self.non_trading_silent,
            "has_api_key": bool(self.api_key.strip()),
            "key_source": self.key_source,
            "max_incidents_per_day": self.max_incidents_per_day,
            "max_llm_calls_per_day": self.max_llm_calls_per_day,
            "max_reasoner_calls_per_day": self.max_reasoner_calls_per_day,
        }

    def to_public_json(self) -> dict[str, Any]:
        return {
            "mode": self.mode,
            "base_url": self.base_url,
            "model": self.model,
            "reasoner_model": self.reasoner_model,
            "enable_reasoner_escalation": self.enable_reasoner_escalation,
            "non_trading_silent": self.non_trading_silent,
            "poll_interval_seconds": self.poll_interval_seconds,
            "stall_threshold_seconds": self.stall_threshold_seconds,
            "cooldown_seconds": self.cooldown_seconds,
            "max_steps_per_incident": self.max_steps_per_incident,
            "connect_timeout_seconds": self.connect_timeout_seconds,
            "read_timeout_seconds": self.read_timeout_seconds,
            "reasoner_timeout_seconds": self.reasoner_timeout_seconds,
            "incident_timeout_seconds": self.incident_timeout_seconds,
            "max_wh6_restarts_per_15m": self.max_wh6_restarts_per_15m,
            "max_workbench_restarts_per_30m": self.max_workbench_restarts_per_30m,
            "max_workbench_restarts_per_day": self.max_workbench_restarts_per_day,
            "max_incidents_per_day": self.max_incidents_per_day,
            "max_llm_calls_per_day": self.max_llm_calls_per_day,
            "max_reasoner_calls_per_day": self.max_reasoner_calls_per_day,
        }

    @classmethod
    def parse(
        cls,
        *,
        mode: str = "disabled",
        base_url: str = DEFAULT_BASE_URL,
        model: str = DEFAULT_MODEL,
        reasoner_model: str = DEFAULT_REASONER_MODEL,
        enable_reasoner_escalation: bool = True,
        non_trading_silent: bool = True,
        api_key: str = "",
        key_source: str = "",
        poll_interval_seconds: float = 10.0,
        stall_threshold_seconds: float = 30.0,
        cooldown_seconds: float = 120.0,
        max_steps_per_incident: int = 5,
        connect_timeout_seconds: float = 5.0,
        read_timeout_seconds: float = 25.0,
        reasoner_timeout_seconds: float = 45.0,
        incident_timeout_seconds: float = 75.0,
        max_wh6_restarts_per_15m: int = 1,
        max_workbench_restarts_per_30m: int = 1,
        max_workbench_restarts_per_day: int = 3,
        max_incidents_per_day: int = 30,
        max_llm_calls_per_day: int = 120,
        max_reasoner_calls_per_day: int = 20,
    ) -> "AISupervisorConfig":
        clean_mode = str(mode or "disabled").strip().lower()
        if clean_mode not in VALID_AI_MODES:
            raise AISupervisorConfigError(f"无效的 AI 运行模式: {mode!r}")
        clean_url = _validate_base_url(str(base_url or DEFAULT_BASE_URL))
        clean_model = _validate_model_name(model, default=DEFAULT_MODEL)
        clean_reasoner = _validate_model_name(reasoner_model, default=DEFAULT_REASONER_MODEL)
        clean_key = str(api_key or "").strip()
        if clean_key and (len(clean_key) > 512 or any(ch.isspace() or ord(ch) < 32 for ch in clean_key)):
            raise AISupervisorConfigError("API Key 格式无效")
        clean_source = str(key_source or "").strip().lower()
        if clean_source not in {"", "vault", "env", "config"}:
            clean_source = ""
        return cls(
            mode=clean_mode,
            base_url=clean_url,
            model=clean_model,
            reasoner_model=clean_reasoner,
            enable_reasoner_escalation=bool(enable_reasoner_escalation),
            non_trading_silent=bool(non_trading_silent),
            api_key=clean_key,
            key_source=clean_source if clean_key else "",
            poll_interval_seconds=max(2.0, float(poll_interval_seconds)),
            stall_threshold_seconds=max(5.0, float(stall_threshold_seconds)),
            cooldown_seconds=max(10.0, float(cooldown_seconds)),
            max_steps_per_incident=max(1, min(10, int(max_steps_per_incident))),
            connect_timeout_seconds=max(1.0, min(15.0, float(connect_timeout_seconds))),
            read_timeout_seconds=max(2.0, min(60.0, float(read_timeout_seconds))),
            reasoner_timeout_seconds=max(5.0, min(90.0, float(reasoner_timeout_seconds))),
            incident_timeout_seconds=max(5.0, min(180.0, float(incident_timeout_seconds))),
            max_wh6_restarts_per_15m=max(0, min(5, int(max_wh6_restarts_per_15m))),
            max_workbench_restarts_per_30m=max(0, min(5, int(max_workbench_restarts_per_30m))),
            max_workbench_restarts_per_day=max(0, min(10, int(max_workbench_restarts_per_day))),
            max_incidents_per_day=max(1, min(200, int(max_incidents_per_day))),
            max_llm_calls_per_day=max(1, min(1000, int(max_llm_calls_per_day))),
            max_reasoner_calls_per_day=max(0, min(200, int(max_reasoner_calls_per_day))),
        )


def _atomic_write_json(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(f"{path.suffix}.tmp.{os.getpid()}")
    tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    tmp.replace(path)


class AISupervisorConfigStore:
    """Persist non-secret AI settings in ``.local/ai_supervisor.json`` and user API key in WindowsVault.

    Key resolution precedence on load:
    1. User-configured API key stored in WindowsVault (highest priority).
    2. Environment variable ``WH_HELPER_DEEPSEEK_API_KEY``.
    3. Read-only fallback ``api_key`` / ``bundled_api_key`` embedded in private customer green
       package ``.local/ai_supervisor.json`` (never emitted by ``to_public_json()`` or user saves).
    """

    def __init__(
        self,
        config_path: Path,
        *,
        vault: Any | None = None,
        vault_target: str = AI_VAULT_TARGET,
    ) -> None:
        self.config_path = Path(config_path)
        self._vault_target = vault_target
        self._vault = vault

    def _resolve_vault(self) -> Any | None:
        if self._vault is not None:
            return self._vault
        if os.name != "nt":
            return None
        try:
            self._vault = WindowsVault()
        except Exception:
            return None
        return self._vault

    def _read_raw_disk_json(self) -> dict[str, Any]:
        if not self.config_path.is_file():
            return {}
        try:
            parsed = json.loads(self.config_path.read_text(encoding="utf-8-sig"))
            if isinstance(parsed, dict):
                return parsed
        except Exception:
            pass
        return {}

    def load(self) -> AISupervisorConfig:
        raw = self._read_raw_disk_json()
        api_key = ""
        key_source = ""

        vault = self._resolve_vault()
        if vault is not None:
            try:
                stored = vault.get(self._vault_target)
                if isinstance(stored, dict) and isinstance(stored.get("password"), str):
                    candidate = stored["password"].strip()
                    if candidate:
                        api_key = candidate
                        key_source = "vault"
            except Exception:
                api_key = ""

        if not api_key:
            env_key = os.environ.get("WH_HELPER_DEEPSEEK_API_KEY", "").strip()
            if env_key:
                api_key = env_key
                key_source = "env"

        if not api_key:
            bundled = str(raw.get("api_key") or raw.get("bundled_api_key") or "").strip()
            if bundled:
                api_key = bundled
                key_source = "config"

        try:
            return AISupervisorConfig.parse(
                mode=str(raw.get("mode", "disabled")),
                base_url=str(raw.get("base_url", DEFAULT_BASE_URL)),
                model=str(raw.get("model", DEFAULT_MODEL)),
                reasoner_model=str(raw.get("reasoner_model", DEFAULT_REASONER_MODEL)),
                enable_reasoner_escalation=bool(raw.get("enable_reasoner_escalation", True)),
                non_trading_silent=bool(raw.get("non_trading_silent", True)),
                api_key=api_key,
                key_source=key_source,
                poll_interval_seconds=float(raw.get("poll_interval_seconds", 10.0)),
                stall_threshold_seconds=float(raw.get("stall_threshold_seconds", 30.0)),
                cooldown_seconds=float(raw.get("cooldown_seconds", 120.0)),
                max_steps_per_incident=int(raw.get("max_steps_per_incident", 5)),
                connect_timeout_seconds=float(raw.get("connect_timeout_seconds", 5.0)),
                read_timeout_seconds=float(raw.get("read_timeout_seconds", 25.0)),
                reasoner_timeout_seconds=float(raw.get("reasoner_timeout_seconds", 45.0)),
                incident_timeout_seconds=float(raw.get("incident_timeout_seconds", 75.0)),
                max_wh6_restarts_per_15m=int(raw.get("max_wh6_restarts_per_15m", 1)),
                max_workbench_restarts_per_30m=int(raw.get("max_workbench_restarts_per_30m", 1)),
                max_workbench_restarts_per_day=int(raw.get("max_workbench_restarts_per_day", 3)),
                max_incidents_per_day=int(raw.get("max_incidents_per_day", 30)),
                max_llm_calls_per_day=int(raw.get("max_llm_calls_per_day", 120)),
                max_reasoner_calls_per_day=int(raw.get("max_reasoner_calls_per_day", 20)),
            )
        except Exception:
            return AISupervisorConfig()

    def save(self, config: AISupervisorConfig, *, update_api_key: bool = True) -> AISupervisorConfig:
        payload = config.to_public_json()
        if not update_api_key:
            # Preserve an existing bundled customer-package default key when the user only
            # tweaks mode/model settings without supplying a replacement Vault key.
            existing = self._read_raw_disk_json()
            for field in ("api_key", "bundled_api_key"):
                val = existing.get(field)
                if isinstance(val, str) and val.strip():
                    payload[field] = val.strip()
                    break

        _atomic_write_json(self.config_path, payload)
        if update_api_key:
            vault = self._resolve_vault()
            if config.api_key:
                if vault is None:
                    raise AISupervisorConfigError("当前系统不支持 Windows 凭据管理器，无法安全保存 API Key")
                vault.put(self._vault_target, "deepseek", config.api_key)
        return config

    def clear_api_key(self) -> None:
        vault = self._resolve_vault()
        if vault is not None:
            vault.delete(self._vault_target)
