"""Workbench configuration, symbol CRUD, and StateStore service (zero Qt dependencies)."""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any, Mapping, Sequence

from contracts import (
    AccountSnapshot,
    DEFAULT_WH6_LOCAL_CONFIG_FILE,
    LoadedConfig,
    TradingBridge,
    is_terminal_order_status,
    load_app_config,
    load_wh6_local_exe_path,
    resolve_app_path,
    resolve_bridge_state_path,
    save_runtime_config,
    save_symbols_config,
    save_trade_config,
    save_wh6_local_exe_path,
)
from strategy_core.runtime import default_symbol_spec, resolve_contract_id
from strategy_core.state import StateStore
from workbench.factory import extract_wh6_contract_map
from workbench.instrument_identity import default_expiry_date, validate_iso_expiry_date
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
        self.active_bridge_name: str = str(bridge_name or self.config.get("bridge") or "wh6").strip().lower()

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
                if not is_terminal_order_status(order.status) and order.contract.strip().upper() not in configured:
                    _add(order.contract, f"账户活动委托:{order.order_id or order.status.value}")

        return issues

    def find_unmanaged_state_pending_orders(
        self,
        *,
        bridge_name: str | None = None,
    ) -> list[str]:
        """Detect unresolved out-of-list pending orders persisted in StateStore."""
        configured = {resolve_contract_id(s).strip().upper() for s in self.symbols}
        issues: list[str] = []
        saved = self.load_saved_states(bridge_name=bridge_name)
        for cid, st in saved.items():
            if not isinstance(st, dict):
                continue
            if cid.strip().upper() in configured:
                continue
            if st.get("pending_order") is not None:
                issues.append(f"{cid}(状态文件未终结/未确认委托)")
        return issues

    def find_unmanaged_account_positions(
        self,
        latest_snapshot: AccountSnapshot | None = None,
    ) -> list[str]:
        """List non-zero account positions outside the current configured symbols list."""
        if latest_snapshot is None or latest_snapshot.positions is None:
            return []
        configured = {resolve_contract_id(s).strip().upper() for s in self.symbols}
        out: list[str] = []
        for pos in latest_snapshot.positions:
            if pos.total_qty > 0 and pos.contract.strip().upper() not in configured:
                out.append(f"{pos.contract}({pos.direction}x{pos.total_qty})")
        return out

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

    def local_wh6_config_path(self) -> Path:
        return resolve_app_path(DEFAULT_WH6_LOCAL_CONFIG_FILE, base=self.base_dir)

    def cached_wh6_exe_path(self) -> str:
        return load_wh6_local_exe_path(base=self.base_dir)

    @staticmethod
    def _sync_bridge_exe_path(bridge: TradingBridge | None, exe_path: Path) -> None:
        if bridge is None:
            return
        if hasattr(bridge, "exe_path"):
            setattr(bridge, "exe_path", str(exe_path))
        rec = getattr(bridge, "_recovery", None)
        if rec is not None and hasattr(rec, "exe_path"):
            setattr(rec, "exe_path", str(exe_path))

    def auto_configure_wh6_exe_path(self, *, bridge: TradingBridge | None = None) -> Path | None:
        """Discover installed WH6 simulation path when missing/stale and cache it in ``.local/wh6_local.json``.

        Never mutates ``config/runtime.json`` so the tracked/packaged config template stays clean.
        """
        bridges_cfg = self.config.get("bridges")
        wh6_cfg = bridges_cfg.get("wh6") if isinstance(bridges_cfg, dict) else None
        if isinstance(wh6_cfg, dict):
            current_raw = str(wh6_cfg.get("exe_path") or "").strip()
            if current_raw and Path(current_raw).is_file():
                resolved = Path(current_raw)
                self._sync_bridge_exe_path(bridge, resolved)
                return resolved

        cached_raw = load_wh6_local_exe_path(base=self.base_dir)
        if cached_raw and Path(cached_raw).is_file():
            resolved = Path(cached_raw)
            self._sync_bridge_exe_path(bridge, resolved)
            return resolved

        try:
            from bridges.wh6.launcher import discover_wh6_exe_paths

            discovered = discover_wh6_exe_paths()
        except Exception:
            discovered = []
        if not discovered:
            return None

        chosen = discovered[0]
        save_wh6_local_exe_path(chosen, base=self.base_dir)
        self._sync_bridge_exe_path(bridge, chosen)
        return chosen

    def save_symbols(self, bridge: TradingBridge | None = None) -> None:
        """Atomically persist only the symbols list (symbols.json in split mode, else single file)."""
        save_symbols_config(self.loaded, self.symbols)
        self._notify_bridge_map(bridge)

    def _commit_symbols(
        self,
        candidate: list[dict[str, Any]],
        *,
        bridge: TradingBridge | None = None,
    ) -> ActionResult | None:
        """Persist candidate symbols list to disk BEFORE mutating in-memory self.symbols."""
        try:
            save_symbols_config(self.loaded, candidate)
        except OSError as exc:
            return ActionResult(
                ok=False,
                level=ActionLevel.ERROR,
                title="保存合约失败",
                message=f"写入合约配置失败: {exc}",
                log_line=f"[ERROR] 写入合约配置失败: {exc}",
            )
        self.symbols[:] = candidate
        self._notify_bridge_map(bridge)
        return None

    def save_trade_settings(
        self,
        new_trade: Mapping[str, Any],
        *,
        bridge: TradingBridge | None = None,
    ) -> dict[str, Any]:
        """Atomically replace config['trade'] with a fresh snapshot and persist to disk."""
        del bridge  # trade.json never alters contract_map; avoid acquiring WH6 UI lock on Qt main thread.
        snapshot = dict(new_trade)
        save_trade_config(self.loaded, snapshot)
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

    def clear_unknown_pending_orders(
        self,
        contract_ids: Sequence[str] | None = None,
        *,
        engine_running: bool,
        bridge_name: str | None = None,
    ) -> ActionResult:
        """Clear operator-verified UNKNOWN/SEND_POSSIBLE pending orders from persisted StateStore."""
        if engine_running:
            return ActionResult(
                ok=False,
                message="请先停止策略，再清除未确认委托状态",
                level=ActionLevel.WARN,
                title="策略运行中无法清除",
            )
        state_file = self.state_file_path(bridge_name=bridge_name)
        if not state_file.exists():
            return ActionResult(
                ok=False,
                message="未找到本地策略状态文件，无需清除",
                level=ActionLevel.WARN,
                title="未找到状态文件",
            )
        try:
            store = StateStore(state_file)
            saved = store.load()
        except Exception as exc:
            return ActionResult(
                ok=False,
                message=f"读取状态文件失败: {exc}",
                level=ActionLevel.ERROR,
                title="清除未确认委托失败",
            )

        targets = {str(c).strip().upper() for c in contract_ids if str(c).strip()} if contract_ids else None
        cleared: list[str] = []
        for cid, st in saved.items():
            if not isinstance(st, dict):
                continue
            if targets is not None and cid.strip().upper() not in targets:
                continue
            pending = st.get("pending_order")
            if not isinstance(pending, Mapping):
                continue
            is_unknown = (
                str(pending.get("status") or "").upper() == "UNKNOWN"
                or str(pending.get("send_state") or "").upper() in {"SEND_POSSIBLE", "UNKNOWN"}
                or str(pending.get("cancel_status") or "").upper() in {"SEND_POSSIBLE", "UNKNOWN"}
            )
            if is_unknown:
                st["pending_order"] = None
                cleared.append(cid)

        if not cleared:
            return ActionResult(
                ok=False,
                message="当前没有可清除的未确认委托 (UNKNOWN)",
                level=ActionLevel.WARN,
                title="无需清除",
            )

        try:
            store.save(saved)
        except Exception as exc:
            return ActionResult(
                ok=False,
                message=f"写入状态文件失败: {exc}",
                level=ActionLevel.ERROR,
                title="清除未确认委托失败",
            )

        joined = ", ".join(cleared)
        return ActionResult(
            ok=True,
            message=f"已人工核对并清除未确认委托状态: {joined}",
            level=ActionLevel.INFO,
            title="已清除未确认委托",
            log_line=f"已人工核对并清除未确认委托 (UNKNOWN): {joined}",
            event_contract="系统",
            event_text=f"已人工核对并清除未确认委托: {joined}",
        )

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
            if s.get("enabled", True) or self.has_open_position_or_order(resolve_contract_id(s), latest_snapshot)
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
        if not validate_iso_expiry_date(normalized.get("expiry_date")):
            auto_exp = default_expiry_date(cid)
            if auto_exp:
                normalized["expiry_date"] = auto_exp
            else:
                normalized.pop("expiry_date", None)
        candidate = [*self.symbols, normalized]
        err = self._commit_symbols(candidate, bridge=bridge)
        if err is not None:
            return err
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
        latest_snapshot: AccountSnapshot | None = None,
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
        old_spec = self.symbols[idx]
        normalized = dict(updated_spec)
        new_cid = resolve_contract_id(normalized)
        if new_cid != contract_id:
            if any(resolve_contract_id(s) == new_cid for i, s in enumerate(self.symbols) if i != idx):
                return ActionResult(
                    ok=False,
                    level=ActionLevel.WARN,
                    title="合约重复",
                    message=f"目标合约 {new_cid} 已在监控列表中，无法重复添加。",
                )
            if self.has_open_position_or_order(contract_id, latest_snapshot):
                return ActionResult(
                    ok=False,
                    level=ActionLevel.WARN,
                    title="禁止更换合约",
                    message=f"原合约 {contract_id} 仍有持仓或未终结委托，请先平仓/撤单后再更换合约代码。",
                )
            normalized["contract_id"] = new_cid
            if (
                not str(normalized.get("wh6_code") or "").strip()
                or normalized.get("wh6_code") == contract_id.split(".", 1)[-1]
            ):
                normalized["wh6_code"] = new_cid.split(".", 1)[-1]
            old_exp = str(old_spec.get("expiry_date") or "").strip()
            cur_exp = str(normalized.get("expiry_date") or "").strip()
            if not cur_exp or cur_exp == old_exp:
                auto_exp = default_expiry_date(new_cid)
                if auto_exp:
                    normalized["expiry_date"] = auto_exp
                else:
                    normalized.pop("expiry_date", None)
        candidate = list(self.symbols)
        candidate[idx] = normalized
        err = self._commit_symbols(candidate, bridge=bridge)
        if err is not None:
            return err
        msg = (
            f"已更换合约并更新参数: {contract_id} -> {new_cid}"
            if new_cid != contract_id
            else f"已更新合约参数: {contract_id}"
        )
        return ActionResult(
            ok=True,
            level=ActionLevel.INFO,
            data=self.symbols[idx],
            log_line=msg,
        )

    def import_symbols(
        self,
        imported_symbols: Sequence[Mapping[str, Any]],
        *,
        mode: str = "replace",
        engine_running: bool,
        latest_snapshot: AccountSnapshot | None = None,
        bridge: TradingBridge | None = None,
    ) -> ActionResult:
        if engine_running:
            return ActionResult(
                ok=False,
                level=ActionLevel.WARN,
                title="已锁定",
                message="策略运行期间锁定合约导入，请先停止策略",
                log_line="[WARN] 策略运行期间已锁定合约导入，请先停止策略",
            )
        new_list = [dict(s) for s in imported_symbols]
        new_cids = {resolve_contract_id(s) for s in new_list}
        preserved_active: list[str] = []
        if mode == "replace":
            for old in self.symbols:
                old_cid = resolve_contract_id(old)
                if old_cid not in new_cids and self.has_open_position_or_order(old_cid, latest_snapshot):
                    kept = dict(old)
                    kept["enabled"] = False
                    new_list.append(kept)
                    preserved_active.append(old_cid)
        err = self._commit_symbols(new_list, bridge=bridge)
        if err is not None:
            return err
        mode_cn = "合并" if mode == "merge" else "替换"
        detail = f"已{mode_cn}导入合约清单，当前共 {len(self.symbols)} 个合约"
        if preserved_active:
            detail += f"（保留有持仓/挂单的合约并设为停用：{', '.join(preserved_active)}）"
        return ActionResult(
            ok=True,
            level=ActionLevel.INFO,
            title="导入成功",
            message=detail,
            data={"count": len(self.symbols), "preserved": preserved_active},
            log_line=detail,
        )

    def clear_symbols(
        self,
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
                message="策略运行期间锁定清空列表，请先停止策略",
                log_line="[WARN] 策略运行期间已锁定清空列表，请先停止策略",
            )
        kept: list[dict[str, Any]] = []
        preserved_cids: list[str] = []
        removed_count = 0
        for old in self.symbols:
            cid = resolve_contract_id(old)
            if self.has_open_position_or_order(cid, latest_snapshot):
                item = dict(old)
                item["enabled"] = False
                kept.append(item)
                preserved_cids.append(cid)
            else:
                removed_count += 1
        err = self._commit_symbols(kept, bridge=bridge)
        if err is not None:
            return err
        msg = f"已清空 {removed_count} 个监控合约"
        if preserved_cids:
            msg += f"；以下合约仍有持仓或挂单，已保留并设为停用：{', '.join(preserved_cids)}"
        return ActionResult(
            ok=True,
            level=ActionLevel.INFO,
            title="清空列表",
            message=msg,
            data={"removed": removed_count, "preserved": preserved_cids},
            log_line=msg,
        )

    def rollover_symbol(
        self,
        contract_id: str,
        target_contract_id: str,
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
                message="策略运行期间锁定换月操作，请先停止策略",
                log_line="[WARN] 策略运行期间已锁定换月操作，请先停止策略",
            )
        idx = next((i for i, s in enumerate(self.symbols) if resolve_contract_id(s) == contract_id), None)
        if idx is None:
            return ActionResult(ok=False, level=ActionLevel.WARN, message=f"未找到合约: {contract_id}")
        if target_contract_id == contract_id:
            return ActionResult(ok=False, level=ActionLevel.WARN, title="无需换月", message="目标合约与当前合约相同。")
        if any(resolve_contract_id(s) == target_contract_id for i, s in enumerate(self.symbols) if i != idx):
            return ActionResult(
                ok=False,
                level=ActionLevel.WARN,
                title="合约重复",
                message=f"目标换月合约 {target_contract_id} 已在监控列表中。",
            )
        if self.has_open_position_or_order(contract_id, latest_snapshot):
            return ActionResult(
                ok=False,
                level=ActionLevel.WARN,
                title="禁止换月",
                message=f"原合约 {contract_id} 仍有持仓或挂单，请先平仓/撤单后再执行换月。",
            )
        updated = dict(self.symbols[idx])
        updated["contract_id"] = target_contract_id
        updated["wh6_code"] = target_contract_id.split(".", 1)[-1]
        updated.pop("code_new", None)
        auto_exp = default_expiry_date(target_contract_id)
        if auto_exp:
            updated["expiry_date"] = auto_exp
        else:
            updated.pop("expiry_date", None)
        candidate = list(self.symbols)
        candidate[idx] = updated
        err = self._commit_symbols(candidate, bridge=bridge)
        if err is not None:
            return err
        msg = f"已完成换月: {contract_id} -> {target_contract_id}"
        return ActionResult(
            ok=True,
            level=ActionLevel.INFO,
            title="换月完成",
            message=msg,
            data=updated,
            log_line=msg,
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
        for idx, s in enumerate(self.symbols):
            if resolve_contract_id(s) == contract_id:
                new_val = not bool(s.get("enabled", True))
                candidate = list(self.symbols)
                updated_item = dict(s)
                updated_item["enabled"] = new_val
                candidate[idx] = updated_item
                err = self._commit_symbols(candidate, bridge=bridge)
                if err is not None:
                    return err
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
            candidate = list(self.symbols)
            soft_item = dict(self.symbols[idx])
            soft_item["enabled"] = False
            candidate[idx] = soft_item
            err = self._commit_symbols(candidate, bridge=bridge)
            if err is not None:
                return err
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
        candidate = list(self.symbols)
        candidate.pop(idx)
        err = self._commit_symbols(candidate, bridge=bridge)
        if err is not None:
            return err
        return ActionResult(
            ok=True,
            level=ActionLevel.INFO,
            data={"soft_disabled": False},
            log_line=f"已删除策略合约并更新配置: {contract_id}",
        )
