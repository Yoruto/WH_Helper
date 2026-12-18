"""Workbench configuration, symbol CRUD, and StateStore service (zero Qt dependencies)."""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any, Mapping

from contracts import (
    AccountSnapshot,
    LoadedConfig,
    TradingBridge,
    is_terminal_order_status,
    load_app_config,
    resolve_bridge_state_path,
    save_runtime_config,
    save_symbols_config,
    save_trade_config,
)
from strategy_core.runtime import default_symbol_spec, resolve_contract_id
from strategy_core.state import StateStore
from workbench.factory import extract_wh6_contract_map
from workbench.services.models import ActionLevel, ActionResult


class WorkbenchConfigService:
    """Manages split (runtime/trade/symbols) or legacy single-file config persistence and StateStore reads."""

    def __init__(
        self,
        config_path: str | Path | None = None,
        *,
        symbols_path: str | Path | None = None,
        bridge_name: str | None = None,
    ) -> None:
        self.loaded: LoadedConfig = load_app_config(
            config_path,
            symbols_override=symbols_path,
        )
        self.config_path = self.loaded.config_path
        self.base_dir = self.loaded.base_dir
        self.config: dict[str, Any] = self.loaded.config
        self.config.setdefault("trade", {})
        self.config.setdefault("symbols", [])
        self.active_bridge_name: str = str(
            bridge_name or self.config.get("bridge") or "wh6"
        ).strip().lower()

    @property
    def symbols(self) -> list[dict[str, Any]]:
        return self.config.setdefault("symbols", [])

    @property
    def trade_settings(self) -> dict[str, Any]:
        return self.config.setdefault("trade", {})

    def state_file_path(self, bridge_name: str | None = None) -> Path:
        return resolve_bridge_state_path(
            self.config,
            bridge_name or self.active_bridge_name,
            base=self.base_dir,
        )

    def find_unmanaged_active_symbols(
        self,
        latest_snapshot: AccountSnapshot | None = None,
        *,
        bridge_name: str | None = None,
    ) -> list[str]:
        """Detect active positions/orders/pending states outside the current configured symbols list (RR11)."""
        configured = {resolve_contract_id(s).strip().upper() for s in self.symbols}
        issues: list[str] = []
        seen: set[str] = set()

        def _add(contract: str, reason: str) -> None:
            key = f"{contract.strip().upper()}:{reason}"
            if key not in seen:
                seen.add(key)
                issues.append(f"{contract}({reason})")

        saved = self.load_saved_states(bridge_name=bridge_name)
        for cid, st in saved.items():
            if not isinstance(st, dict):
                continue
            if cid.strip().upper() in configured:
                continue
            if st.get("position") is not None:
                _add(cid, "状态文件持仓")
            if st.get("pending_order") is not None:
                _add(cid, "状态文件未终结/未确认委托")

        if latest_snapshot is not None:
            for pos in latest_snapshot.positions or []:
                if pos.total_qty > 0 and pos.contract.strip().upper() not in configured:
                    _add(pos.contract, f"账户持仓:{pos.direction}x{pos.total_qty}")
            for order in latest_snapshot.orders or []:
                if (
                    not is_terminal_order_status(order.status)
                    and order.contract.strip().upper() not in configured
                ):
                    _add(order.contract, f"账户活动委托:{order.order_id or order.status.value}")

        return issues

    def _notify_bridge_map(self, bridge: TradingBridge | None) -> None:
        if bridge is not None:
            refresh_fn = getattr(bridge, "refresh_contract_map", None)
            if callable(refresh_fn):
                refresh_fn(extract_wh6_contract_map(self.config))

    def save_config(self, bridge: TradingBridge | None = None) -> None:
        """Atomically persist config to disk (split files or single file) and refresh bridge contract map."""
        if self.loaded.is_split:
            save_trade_config(self.loaded, self.trade_settings)
            save_symbols_config(self.loaded, self.symbols)
            save_runtime_config(self.loaded)
        else:
            save_runtime_config(self.loaded)
        self._notify_bridge_map(bridge)

    def save_symbols(self, bridge: TradingBridge | None = None) -> None:
        """Atomically persist only the symbols list (symbols.json in split mode, else single file)."""
        save_symbols_config(self.loaded, self.symbols)
        self._notify_bridge_map(bridge)

    def save_trade_settings(
        self,
        new_trade: Mapping[str, Any],
        *,
        bridge: TradingBridge | None = None,
    ) -> dict[str, Any]:
        """Atomically replace config['trade'] with a fresh snapshot and persist to disk."""
        snapshot = dict(new_trade)
        save_trade_config(self.loaded, snapshot)
        self._notify_bridge_map(bridge)
        return snapshot

    def load_saved_states(self, *, bridge_name: str | None = None) -> dict[str, dict[str, Any]]:
        """Load persisted per-symbol Strategy Core states from StateStore."""
        state_file = self.state_file_path(bridge_name=bridge_name)
        if not state_file.exists():
            return {}
        try:
            return StateStore(state_file).load()
        except Exception:
            return {}

    def has_open_position_or_order(
        self,
        contract_id: str,
        latest_snapshot: AccountSnapshot | None = None,
        *,
        bridge_name: str | None = None,
    ) -> bool:
        """Check whether a contract currently has an open position or non-terminal order."""
        target = contract_id.strip().upper()
        if latest_snapshot is not None:
            for pos in latest_snapshot.positions or []:
                if pos.contract.strip().upper() == target and pos.total_qty > 0:
                    return True
            for order in latest_snapshot.orders or []:
                if order.contract.strip().upper() == target and not is_terminal_order_status(order.status):
                    return True
        state_file = self.state_file_path(bridge_name=bridge_name)
        if state_file.exists():
            saved = StateStore(state_file).load()
            sym_st = saved.get(contract_id) or next(
                (v for k, v in saved.items() if k.strip().upper() == target),
                None,
            )
            if sym_st is not None:
                if sym_st.get("position") is not None or sym_st.get("pending_order") is not None:
                    return True
        return False

    def find_symbol(self, contract_id: str) -> dict[str, Any] | None:
        return next((s for s in self.symbols if resolve_contract_id(s) == contract_id), None)

    def active_watchlist_contracts(self, latest_snapshot: AccountSnapshot | None = None) -> list[str]:
        return [
            resolve_contract_id(s)
            for s in self.symbols
            if s.get("enabled", True)
            or self.has_open_position_or_order(resolve_contract_id(s), latest_snapshot)
        ]

    def add_symbol(
        self,
        spec: Mapping[str, Any],
        *,
        engine_running: bool,
        bridge: TradingBridge | None = None,
    ) -> ActionResult:
        if engine_running:
            return ActionResult(
                ok=False,
                level=ActionLevel.WARN,
                title="已锁定",
                message="策略运行期间锁定合约增删，请先停止策略",
                log_line="[WARN] 策略运行期间已锁定合约增删，请先停止策略",
            )
        cid = resolve_contract_id(dict(spec))
        if self.find_symbol(cid) is not None:
            return ActionResult(
                ok=False,
                level=ActionLevel.INFO,
                title="提示",
                message=f"合约 {cid} 已在监控列表中",
            )
        normalized = dict(spec)
        normalized.setdefault("wh6_code", cid.split(".", 1)[-1])
        normalized.setdefault("enabled", True)
        for k, v in default_symbol_spec().items():
            normalized.setdefault(k, v)
        self.symbols.append(normalized)
        self.save_symbols(bridge=bridge)
        return ActionResult(
            ok=True,
            level=ActionLevel.INFO,
            data=normalized,
            log_line=f"已添加并保存策略合约: {normalized.get('name', '')} ({cid} -> {normalized['wh6_code']})",
        )

    def edit_symbol(
        self,
        contract_id: str,
        updated_spec: Mapping[str, Any],
        *,
        engine_running: bool,
        bridge: TradingBridge | None = None,
    ) -> ActionResult:
        if engine_running:
            return ActionResult(
                ok=False,
                level=ActionLevel.WARN,
                title="已锁定",
                message="策略运行期间锁定合约修改，请先停止策略",
                log_line="[WARN] 策略运行期间已锁定合约修改，请先停止策略",
            )
        idx = next((i for i, s in enumerate(self.symbols) if resolve_contract_id(s) == contract_id), None)
        if idx is None:
            return ActionResult(ok=False, level=ActionLevel.WARN, message=f"未找到合约: {contract_id}")
        self.symbols[idx] = dict(updated_spec)
        self.save_symbols(bridge=bridge)
        return ActionResult(
            ok=True,
            level=ActionLevel.INFO,
            data=self.symbols[idx],
            log_line=f"已更新合约参数: {contract_id}",
        )

    def toggle_symbol_enabled(
        self,
        contract_id: str,
        *,
        engine_running: bool,
        bridge: TradingBridge | None = None,
    ) -> ActionResult:
        if engine_running:
            return ActionResult(
                ok=False,
                level=ActionLevel.WARN,
                title="已锁定",
                message="策略运行期间锁定合约变更，请先停止策略",
                log_line="[WARN] 策略运行期间已锁定合约修改，请先停止策略",
            )
        for s in self.symbols:
            if resolve_contract_id(s) == contract_id:
                new_val = not bool(s.get("enabled", True))
                s["enabled"] = new_val
                self.save_symbols(bridge=bridge)
                return ActionResult(
                    ok=True,
                    level=ActionLevel.INFO,
                    data=new_val,
                    log_line=f"合约 {contract_id} 状态切换为 enabled={new_val}",
                )
        return ActionResult(ok=False, level=ActionLevel.WARN, message=f"未找到合约: {contract_id}")

    def remove_symbol(
        self,
        contract_id: str,
        *,
        engine_running: bool,
        latest_snapshot: AccountSnapshot | None = None,
        bridge: TradingBridge | None = None,
    ) -> ActionResult:
        if engine_running:
            return ActionResult(
                ok=False,
                level=ActionLevel.WARN,
                title="已锁定",
                message="策略运行期间锁定合约删除，请先停止策略",
                log_line="[WARN] 策略运行期间已锁定合约删除，请先停止策略",
            )
        idx = next((i for i, s in enumerate(self.symbols) if resolve_contract_id(s) == contract_id), None)
        if idx is None:
            return ActionResult(ok=False, level=ActionLevel.WARN, message=f"未找到合约: {contract_id}")
        if self.has_open_position_or_order(contract_id, latest_snapshot):
            self.symbols[idx]["enabled"] = False
            self.save_symbols(bridge=bridge)
            return ActionResult(
                ok=False,
                level=ActionLevel.INFO,
                title="转为软禁用",
                message=f"合约 {contract_id} 仍有持仓或挂单，已保留平仓保护并设为停用 (enabled=false)。",
                data={"soft_disabled": True},
                log_line=(
                    f"[WARN] 合约 {contract_id} 仍有持仓或未终结委托，禁止物理删除，已自动设为停用 (enabled=false)"
                ),
            )
        self.symbols.pop(idx)
        self.save_symbols(bridge=bridge)
        return ActionResult(
            ok=True,
            level=ActionLevel.INFO,
            data={"soft_disabled": False},
            log_line=f"已删除策略合约并更新配置: {contract_id}",
        )
