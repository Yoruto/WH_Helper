"""Bridge factory for assembling StrategyWorkbench and CLI runners."""

from __future__ import annotations

from typing import Any

from bridges.mock import MockBridge
from contracts import BridgeError, TradingBridge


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
) -> TradingBridge:
    """Instantiate a TradingBridge by name (defaults to live order execution)."""
    name = bridge_name.strip().lower()
    if name == "mock":
        return MockBridge(auto_fill=True, dry_run=dry_run)
    if name == "wh6":
        from bridges.wh6 import WH6Bridge

        wh6_cfg = (config.get("bridges") or {}).get("wh6") or {}
        return WH6Bridge(
            pid=pid,
            dry_run=dry_run,
            contract_map=extract_wh6_contract_map(config),
            exe_path=wh6_cfg.get("exe_path"),
            credentials_file=wh6_cfg.get("credentials_file"),
            expected_account=wh6_cfg.get("expected_account"),
            recovery_config=wh6_cfg.get("recovery"),
        )
    raise BridgeError(f"Unknown bridge: {bridge_name}", code="E_UNKNOWN_BRIDGE")
