"""Workbench configuration, symbol CRUD, and StateStore service (zero Qt dependencies)."""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any, Mapping

from contracts import AccountSnapshot, TradingBridge, is_terminal_order_status
from strategy_core.runtime import default_symbol_spec, resolve_contract_id
from strategy_core.state import StateStore
from workbench.factory import extract_wh6_contract_map
from workbench.services.models import ActionLevel, ActionResult


class WorkbenchConfigService:
    """Manages symbols_sim.json persistence, symbol CRUD with open-position guards, and StateStore reads."""

    def __init__(self, config_path: str | Path) -> None:
        self.config_path = Path(config_path)
        self.config: dict[str, Any] = json.loads(self.config_path.read_text(encoding="utf-8"))
        self.config.setdefault("trade", {})
        self.config.setdefault("symbols", [])

    @property
    def symbols(self) -> list[dict[str, Any]]:
        return self.config.setdefault("symbols", [])

    @property
    def trade_settings(self) -> dict[str, Any]:
        return self.config.setdefault("trade", {})

    def state_file_path(self) -> Path:
        return Path(self.config.get("state_file", ".local/wh6-bridge/state.json"))

    def save_config(self, bridge: TradingBridge | None = None) -> None:
        """Atomically persist config to disk and notify bridge contract map if supported."""
        self.config_path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.config_path.with_suffix(f".tmp.{os.getpid()}")
        tmp.write_text(
            json.dumps(self.config, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )
        tmp.replace(self.config_path)
        if bridge is not None:
            refresh_fn = getattr(bridge, "refresh_contract_map", None)
            if callable(refresh_fn):
                refresh_fn(extract_wh6_contract_map(self.config))

    def save_trade_settings(
        self,
        new_trade: Mapping[str, Any],
        *,
        bridge: TradingBridge | None = None,
    ) -> dict[str, Any]:
        """Atomically replace config['trade'] with a fresh snapshot and persist to disk."""
        snapshot = dict(new_trade)
        self.config["trade"] = snapshot
        self.save_config(bridge=bridge)
        return snapshot

    def load_saved_states(self) -> dict[str, dict[str, Any]]:
        """Load persisted per-symbol Strategy Core states from StateStore."""
        state_file = self.state_file_path()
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
        state_file = self.state_file_path()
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
        self.save_config(bridge=bridge)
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
        self.save_config(bridge=bridge)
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
                self.save_config(bridge=bridge)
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
            self.save_config(bridge=bridge)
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
        self.save_config(bridge=bridge)
        return ActionResult(
            ok=True,
            level=ActionLevel.INFO,
            data={"soft_disabled": False},
            log_line=f"已删除策略合约并更新配置: {contract_id}",
        )
