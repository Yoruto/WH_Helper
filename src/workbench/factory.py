"""Bridge factory for assembling StrategyWorkbench and CLI runners."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from bridges.mock import MockBridge
from contracts import BridgeError, TradingBridge, load_wh6_local_exe_path, resolve_app_path


def extract_wh6_contract_map(config: dict[str, Any]) -> dict[str, str]:
    """Build canonical -> WH6 contract map from generic or legacy config."""
    mapping: dict[str, str] = {}
    wh6_cfg = (config.get("bridges") or {}).get("wh6") or {}
    for k, v in (wh6_cfg.get("contract_map") or {}).items():
        mapping[str(k)] = str(v)
    for sym in config.get("symbols") or []:
        cid = sym.get("contract_id") or sym.get("ctp_code")
        wh6_code = sym.get("wh6_code")
        if cid and wh6_code:
            mapping[str(cid)] = str(wh6_code)
    return mapping


def create_bridge(
    bridge_name: str,
    config: dict[str, Any],
    *,
    pid: int | None = None,
    dry_run: bool = False,
    base_dir: Path | None = None,
    auto_relaunch_enabled: bool = True,
) -> TradingBridge:
    """Instantiate a TradingBridge by name (defaults to live order execution)."""
    name = bridge_name.strip().lower()
    if name == "mock":
        return MockBridge(auto_fill=True, dry_run=dry_run)
    if name == "wh6":
        from bridges.wh6 import WH6Bridge

        wh6_cfg = (config.get("bridges") or {}).get("wh6") or {}
        raw_exe = str(wh6_cfg.get("exe_path") or "").strip() or None
        if raw_exe is None and base_dir is not None:
            cached_exe = load_wh6_local_exe_path(base=base_dir)
            if cached_exe:
                raw_exe = cached_exe
        raw_cred = str(wh6_cfg.get("credentials_file") or ".local/wh6_credentials.json").strip()
        resolved_cred = str(resolve_app_path(raw_cred, base=base_dir))
        raw_expected = str(wh6_cfg.get("expected_account") or "").strip() or None
        return WH6Bridge(
            pid=pid,
            dry_run=dry_run,
            contract_map=extract_wh6_contract_map(config),
            exe_path=raw_exe,
            credentials_file=resolved_cred,
            expected_account=raw_expected,
            recovery_config=wh6_cfg.get("recovery"),
            auto_relaunch_enabled=auto_relaunch_enabled,
        )
    raise BridgeError(f"Unknown bridge: {bridge_name}", code="E_UNKNOWN_BRIDGE")
