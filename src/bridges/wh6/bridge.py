"""WH6Bridge implementing contracts.TradingBridge on top of WH6 UIA/Win32 modules."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation
import json
import logging
from pathlib import Path
import threading
import time
from typing import Any, Callable, Mapping, Sequence

from bridges.wh6.executor import (
    ExecutionResult as WH6ExecutionResult,
    OrderIntent as WH6OrderIntent,
    WH6_UI_LOCK,
    WH6Executor,
)
from bridges.wh6.guard import (
    WH6ProcessInfo,
    WH6SafetyError,
    inspect_wh6_account_connection,
    verify_simulation_process,
)
from bridges.wh6.launcher import launch_and_login_wh6
from bridges.wh6.reader import AccountSnapshot as WH6AccountSnapshot, read_account_snapshot
from bridges.wh6.recovery import RecoveryConfig, TerminalPhase, WH6RecoveryManager, _MANUAL_AUTH_ERROR_CODES
from bridges.wh6.rpa_actor import UiPriority, WH6UiActor
from bridges.wh6.status import parse_row_filled_qty, parse_wh6_nonneg_int, parse_wh6_order_status
from bridges.wh6.watchdog import WH6Watchdog
from bridges.wh6.watchlist import sync_wh6_watchlist
from bridges.wh6.window import ensure_account_window
from contracts.instruments import qualify_contract_id
from contracts import (
    AccountConnectionReport,
    AccountConnectionState,
    AccountSnapshot,
    BridgeError,
    BridgeStatus,
    ExecutionResult,
    Offset,
    Order,
    OrderIntent,
    OrderStatus,
    Position,
    PositionDirection,
    Side,
    Trade,
    WatchlistSyncResult,
    is_terminal_order_status,
    resolve_app_path,
    summarize_broker_trade_pnl,
)

_logger = logging.getLogger("wh_helper.wh6_bridge")
_BEIJING = timezone(timedelta(hours=8))


def _to_int(val: Any, default: int = 0) -> int:
    if val is None:
        return default
    text = str(val).replace(",", "").strip()
    if not text:
        return default
    try:
        return int(float(text))
    except ValueError:
        return default


def _to_decimal(val: Any) -> Decimal | None:
    if val is None:
        return None
    if isinstance(val, Decimal):
        return val
    text = str(val).replace(",", "").strip()
    if not text:
        return None
    try:
        return Decimal(text)
    except InvalidOperation:
        return None


def map_wh6_order_status(raw_status: str | None) -> OrderStatus:
    """Map WH6 Chinese order status string to normalized OrderStatus."""
    return parse_wh6_order_status(raw_status)


def intent_to_wh6_action(side: Side, offset: Offset) -> str:
    """Map normalized side + offset into WH6 action string."""
    if side == "BUY" and offset == "OPEN":
        return "BUY_OPEN"
    if side == "SELL" and offset == "OPEN":
        return "SELL_OPEN"
    if side == "SELL" and offset in {"CLOSE", "CLOSE_TODAY", "CLOSE_YESTERDAY"}:
        return "SELL_CLOSE"
    if side == "BUY" and offset in {"CLOSE", "CLOSE_TODAY", "CLOSE_YESTERDAY"}:
        return "BUY_CLOSE"
    raise BridgeError(f"不支持的买卖/开平组合: {side}/{offset}", code="E_UNSUPPORTED_INTENT")


def _parse_side_strict(raw: str | None) -> Side | None:
    text = (raw or "").strip()
    if not text:
        return None
    if "买" in text or text.upper() == "BUY":
        return "BUY"
    if "卖" in text or text.upper() == "SELL":
        return "SELL"
    return None


def _parse_offset_strict(raw: str | None) -> Offset | None:
    text = (raw or "").strip()
    if not text:
        return None
    if "平今" in text or text.upper() == "CLOSE_TODAY":
        return "CLOSE_TODAY"
    if "平昨" in text or text.upper() == "CLOSE_YESTERDAY":
        return "CLOSE_YESTERDAY"
    if "平" in text or text.upper() == "CLOSE":
        return "CLOSE"
    if "开" in text or text.upper() == "OPEN":
        return "OPEN"
    return None


def normalize_wh6_positions(
    rows: list[dict[str, str]] | None,
    *,
    reverse_map: Mapping[str, str] | None = None,
) -> list[Position] | None:
    """Convert raw WH6 2410 position rows to normalized Position list.

    Returns ``None`` when any row contains missing or inconsistent core fields
    (contract, direction, total_qty, available/today quantities) so mid-refresh
    blank cells are never fabricated as zero or SHORT.
    """
    if rows is None:
        return None
    rev = {k.upper(): v for k, v in (reverse_map or {}).items()}
    result: list[Position] = []
    for r in rows:
        raw_contract = (r.get("合约") or "").strip()
        if not raw_contract:
            return None
        contract = rev.get(raw_contract.upper()) or qualify_contract_id(raw_contract)
        raw_dir = (r.get("方向") or r.get("买卖") or "").strip()
        if raw_dir in {"多", "买", "LONG"}:
            direction: PositionDirection = "LONG"
        elif raw_dir in {"空", "卖", "SHORT"}:
            direction = "SHORT"
        else:
            return None
        raw_total = r.get("总仓")
        if raw_total is None or not str(raw_total).strip():
            raw_total = r.get("持仓")
        if raw_total is None or not str(raw_total).strip():
            raw_total = r.get("数量")
        total_qty = parse_wh6_nonneg_int(raw_total)
        if total_qty is None:
            return None
        raw_today = r.get("今仓")
        raw_yesterday = r.get("昨仓")
        today_present = raw_today is not None and bool(str(raw_today).strip())
        yesterday_present = raw_yesterday is not None and bool(str(raw_yesterday).strip())
        today_parsed = parse_wh6_nonneg_int(raw_today) if today_present else None
        yesterday_parsed = parse_wh6_nonneg_int(raw_yesterday) if yesterday_present else None
        if (today_present and today_parsed is None) or (yesterday_present and yesterday_parsed is None):
            return None
        if today_parsed is None and yesterday_parsed is None:
            if total_qty > 0:
                return None
            today_qty = 0
            yesterday_qty = 0
        elif today_parsed is None:
            assert yesterday_parsed is not None
            if yesterday_parsed > total_qty:
                return None
            yesterday_qty = yesterday_parsed
            today_qty = total_qty - yesterday_qty
        elif yesterday_parsed is None:
            if today_parsed > total_qty:
                return None
            today_qty = today_parsed
            yesterday_qty = total_qty - today_qty
        else:
            if today_parsed + yesterday_parsed != total_qty:
                return None
            today_qty = today_parsed
            yesterday_qty = yesterday_parsed
        avg_price = _to_decimal(r.get("开仓均价") or r.get("持仓均价") or r.get("均价"))
        raw_avail = r.get("可用")
        avail_present = raw_avail is not None and bool(str(raw_avail).strip())
        available_qty = parse_wh6_nonneg_int(raw_avail) if avail_present else None
        if avail_present and available_qty is None:
            return None
        if available_qty is not None and available_qty > total_qty:
            return None
        raw_today_avail = r.get("今可用")
        today_avail_present = raw_today_avail is not None and bool(str(raw_today_avail).strip())
        today_available_qty = parse_wh6_nonneg_int(raw_today_avail) if today_avail_present else None
        if today_avail_present and today_available_qty is None:
            return None
        if today_available_qty is not None and today_available_qty > total_qty:
            return None
        raw_margin = _to_decimal(r.get("保证金") or r.get("占用保证金"))
        pos_margin = max(Decimal("0"), raw_margin) if raw_margin is not None else None
        result.append(
            Position(
                contract=contract,
                direction=direction,
                today_qty=today_qty,
                yesterday_qty=yesterday_qty,
                total_qty=total_qty,
                avg_price=avg_price,
                available_qty=available_qty,
                today_available_qty=today_available_qty,
                margin=pos_margin,
            )
        )
    return result


def normalize_wh6_orders(
    rows: list[dict[str, str]] | None,
    *,
    reverse_map: Mapping[str, str] | None = None,
) -> list[Order] | None:
    """Convert raw WH6 2411 order rows to normalized Order list."""
    if rows is None:
        return None
    rev = {k.upper(): v for k, v in (reverse_map or {}).items()}
    result: list[Order] = []
    for r in rows:
        order_id = (r.get("合同号") or r.get("委托号") or "").strip()
        raw_contract = (r.get("合约") or "").strip()
        if not order_id and not raw_contract:
            continue
        if not raw_contract:
            return None
        side = _parse_side_strict(r.get("买卖") or r.get("方向"))
        if side is None:
            return None
        offset = _parse_offset_strict(r.get("开平"))
        if offset is None:
            return None
        raw_qty = r.get("委托量")
        if raw_qty is None or not str(raw_qty).strip():
            raw_qty = r.get("委托数量")
        if raw_qty is None or not str(raw_qty).strip():
            raw_qty = r.get("手数")
        if raw_qty is None or not str(raw_qty).strip():
            raw_qty = r.get("数量")
        qty = parse_wh6_nonneg_int(raw_qty)
        if qty is None:
            return None
        contract = rev.get(raw_contract.upper()) or qualify_contract_id(raw_contract)
        parsed_filled = parse_row_filled_qty(r)
        filled = 0 if parsed_filled is None else parsed_filled
        filled_known = parsed_filled is not None
        canceled_raw = r.get("已撤单") if "已撤单" in r else r.get("已撤")
        cancelable_raw = r.get("可撤") if "可撤" in r else r.get("可撤数量")
        canceled_qty = parse_wh6_nonneg_int(canceled_raw)
        cancelable_qty = parse_wh6_nonneg_int(cancelable_raw)
        raw_status = (r.get("状态") or "").strip()
        result.append(
            Order(
                order_id=order_id,
                contract=contract,
                side=side,
                offset=offset,
                quantity=qty,
                filled_quantity=filled,
                status=map_wh6_order_status(raw_status),
                price=_to_decimal(r.get("委托价") or r.get("委托价格") or r.get("价格")),
                submitted_at=(r.get("时间") or r.get("委托时间") or None),
                raw_status=raw_status or None,
                canceled_quantity=canceled_qty,
                cancelable_quantity=cancelable_qty,
                filled_quantity_known=filled_known,
            )
        )
    return result


def derive_trades_from_wh6_orders(
    rows: list[dict[str, str]] | None,
    *,
    reverse_map: Mapping[str, str] | None = None,
) -> list[Trade]:
    """Derive confirmed Trade facts from filled WH6 2411 order rows (fallback when 2412 tab is offscreen)."""
    if not rows:
        return []
    rev = {k.upper(): v for k, v in (reverse_map or {}).items()}
    result: list[Trade] = []
    for idx, r in enumerate(rows, start=1):
        raw_contract = (r.get("合约") or "").strip()
        if not raw_contract:
            continue
        parsed_filled = parse_row_filled_qty(r)
        filled = 0 if parsed_filled is None else parsed_filled
        if filled <= 0:
            continue
        fill_price = _to_decimal(r.get("成交价") or r.get("成交均价") or r.get("成交价格"))
        if fill_price is None or fill_price <= 0:
            continue
        side = _parse_side_strict(r.get("买卖") or r.get("方向"))
        offset = _parse_offset_strict(r.get("开平"))
        if side is None or offset is None:
            continue
        order_id = (r.get("合同号") or r.get("委托号") or "").strip()
        contract = rev.get(raw_contract.upper()) or qualify_contract_id(raw_contract)
        result.append(
            Trade(
                trade_id=f"ordfill-{order_id or idx}",
                order_id=order_id,
                contract=contract,
                side=side,
                offset=offset,
                quantity=filled,
                price=fill_price,
                traded_at=(r.get("时间") or r.get("成交时间") or r.get("委托时间") or None),
            )
        )
    return result


def normalize_wh6_trades(
    rows: list[dict[str, str]] | None,
    *,
    reverse_map: Mapping[str, str] | None = None,
) -> list[Trade] | None:
    """Convert raw WH6 trade rows to normalized Trade list."""
    if rows is None:
        return None
    rev = {k.upper(): v for k, v in (reverse_map or {}).items()}
    result: list[Trade] = []
    for idx, r in enumerate(rows, start=1):
        raw_contract = (r.get("合约") or "").strip()
        if not raw_contract:
            continue
        side = _parse_side_strict(r.get("买卖") or r.get("方向"))
        if side is None:
            return None
        offset = _parse_offset_strict(r.get("开平"))
        if offset is None:
            return None
        raw_qty = r.get("成交手数")
        if raw_qty is None or not str(raw_qty).strip():
            raw_qty = r.get("成交数量")
        if raw_qty is None or not str(raw_qty).strip():
            raw_qty = r.get("成交量")
        if raw_qty is None or not str(raw_qty).strip():
            raw_qty = r.get("手数")
        qty = parse_wh6_nonneg_int(raw_qty)
        if qty is None:
            return None
        contract = rev.get(raw_contract.upper()) or qualify_contract_id(raw_contract)
        price = _to_decimal(r.get("成交价格") or r.get("成交价") or r.get("价格")) or Decimal("0")
        trade_id = (r.get("成交号") or r.get("成交编号") or r.get("主场号") or "").strip() or f"wh6-trd-{idx}"
        close_profit_by_trade = _to_decimal(r.get("平仓盈亏(逐笔)") or r.get("平仓盈亏（逐笔）"))
        close_profit_by_mark = _to_decimal(r.get("平仓盈亏(盯市)") or r.get("平仓盈亏（盯市）"))
        commission = _to_decimal(r.get("手续费"))
        result.append(
            Trade(
                trade_id=trade_id,
                order_id=(r.get("合同号") or r.get("委托号") or "").strip(),
                contract=contract,
                side=side,
                offset=offset,
                quantity=qty,
                price=price,
                traded_at=(r.get("成交时间") or r.get("时间") or None),
                close_profit_by_trade=close_profit_by_trade,
                close_profit_by_mark=close_profit_by_mark,
                commission=commission,
            )
        )
    return result


class WH6Bridge:
    """TradingBridge adapter for WenHua 6 simulation terminal."""

    # WH6 Ver6.8.964 exposes a single close button (3520, SHFE/INE defaults to 优先平今)
    supports_explicit_close_offset: bool = False

    def __init__(
        self,
        *,
        pid: int | None = None,
        dry_run: bool = False,
        contract_map: Mapping[str, str] | None = None,
        exe_path: str | None = None,
        credentials_file: str | None = None,
        expected_account: str | None = None,
        recovery_config: RecoveryConfig | dict[str, Any] | None = None,
        auto_start_watchdog: bool = True,
        auto_relaunch_enabled: bool = True,
    ) -> None:
        self._pinned_pid: int | None = pid
        self.pid = pid
        self.dry_run = dry_run
        self.exe_path = str(exe_path).strip() if exe_path else ""
        self.credentials_file = str(resolve_app_path(credentials_file or ".local/wh6_credentials.json"))
        self.expected_account = expected_account.strip() if expected_account else None
        self._bound_account: str | None = None
        self._contract_map: dict[str, str] = {}
        self._reverse_map: dict[str, str] = {}
        self.refresh_contract_map(contract_map or {})
        self._process: WH6ProcessInfo | None = None
        self._executor: WH6Executor | None = None
        self._last_account_report: AccountConnectionReport | None = None
        self._last_snapshot: AccountSnapshot | None = None
        self._last_snapshot_mono: float = 0.0
        self._watchlist_cache: list[str] = []
        self._ui_lock = WH6_UI_LOCK
        self._map_lock = threading.Lock()
        self._auto_start_watchdog = auto_start_watchdog
        self._recovery_config = (
            recovery_config
            if isinstance(recovery_config, RecoveryConfig)
            else RecoveryConfig.from_dict(recovery_config)
        )
        self._lock_wait_timeout = max(1.0, min(5.0, float(self._recovery_config.operation_timeout_seconds)))
        self._actor = WH6UiActor(ui_lock=self._ui_lock, default_timeout=self._lock_wait_timeout)
        self._cached_orders_filter_mode: str | None = None
        self._last_filter_probe_mono: float = 0.0
        self._last_filter_probe_at: str | None = None
        self._last_filter_probe_reason: str = ""
        self._filter_probe_failures: int = 0
        self._filter_probe_next_retry_mono: float = 0.0
        self._filter_probe_min_interval_seconds: float = 15.0
        self._filter_probe_urgent_base_seconds: float = 3.0
        self._filter_probe_urgent_max_seconds: float = 15.0
        self._last_trades_sync_mono: float = 0.0
        self._last_trades_sync_at: str | None = None
        self._trades_sync_min_interval_seconds: float = 15.0
        self._trades_sync_urgent_min_interval_seconds: float = 5.0
        self._last_pos_tab_restore_mono: float = 0.0
        self._pos_tab_restore_min_interval_seconds: float = 3.0
        self._last_broker_pnl_summary: dict[str, Any] | None = None
        self._recovery = WH6RecoveryManager(
            config=self._recovery_config,
            exe_path=self.exe_path,
            credentials_file=self.credentials_file,
            pid=self.pid,
            verify_fn=self._verify_expected_process,
            on_process_rebound=self._bind_process,
            verify_account_fn=self._verify_recovered_account,
            auto_relaunch_enabled=auto_relaunch_enabled,
        )
        self._watchdog = WH6Watchdog(
            recovery=self._recovery,
            run_serialized=self.run_serialized,
            config=self._recovery_config,
            verify_fn=self._verify_expected_process,
            on_operation_timeout=self._handle_operation_timeout,
        )

    def refresh_contract_map(self, contract_map: Mapping[str, str]) -> None:
        """Refresh canonical <-> WH6 contract code maps dynamically without contending for WH6_UI_LOCK."""
        map_lock = getattr(self, "_map_lock", None)
        if map_lock is not None:
            with map_lock:
                self._contract_map = {k.upper(): v for k, v in contract_map.items()}
                self._reverse_map = {v.upper(): k for k, v in contract_map.items()}
        else:
            self._contract_map = {k.upper(): v for k, v in contract_map.items()}
            self._reverse_map = {v.upper(): k for k, v in contract_map.items()}

    def start_watchdog(self) -> None:
        self._watchdog.start()

    def stop_watchdog(self, timeout: float = 2.0) -> bool:
        return self._watchdog.stop(timeout=timeout)

    @property
    def auto_relaunch_enabled(self) -> bool:
        return bool(self._recovery.auto_relaunch_enabled)

    def set_auto_relaunch_enabled(self, enabled: bool) -> None:
        """Enable or disable automatic WH6 terminal relaunch/login (gated by strategy start)."""
        target = bool(enabled)
        self._recovery.auto_relaunch_enabled = target
        st = self._recovery.state
        if target:
            if st.launch_exhausted:
                return
            if st.last_action == "IDLE_WAIT_STRATEGY_START":
                st.last_action = "NONE"
            if self._auto_start_watchdog and self._recovery_config.enabled and not st.auth_blocked:
                self._watchdog.start()
        elif not (
            st.reconcile_required
            or st.in_flight_uncertain
            or st.read_degraded
            or st.snapshot_pending
            or st.phase == TerminalPhase.DEGRADED_POPUP
            or st.last_action in {"UNKNOWN_POPUP_OBSERVED", "UNEXPECTED_CONFIRM_OBSERVED", "SAFE_DISMISS_FAILED"}
        ):
            st.auto_recovering = False

    def notify_core_reconciled(
        self,
        *,
        resolved_contracts: Sequence[str] = (),
        has_remaining_unknown: bool = False,
        note: str = "",
    ) -> None:
        """Synchronize Core automatic reconciliation results back to Bridge recovery flags."""
        st = self._recovery.state
        if not has_remaining_unknown:
            st.reconcile_required = False
            st.in_flight_uncertain = False
            if not st.auth_blocked:
                st.paused = False
                st.requires_manual = False
                st.paused_reason = None
                if st.last_action in {
                    "SEND_UNCERTAIN_RECONCILING",
                    "OPERATION_TIMEOUT_RECONCILING",
                    "SUBMIT_UNKNOWN_RECONCILING",
                    "CANCEL_UNKNOWN_RECONCILING",
                    "SEND_UNCERTAIN_ISOLATED",
                    "OPERATION_TIMEOUT_ISOLATED",
                }:
                    st.last_action = "CORE_RECONCILED"
            if resolved_contracts or note:
                detail = f" ({', '.join(resolved_contracts)}{' ' + note if note else ''})".strip()
                st.record_alert(f"Core 已自动完成委托核对并解除恢复标记 {detail}".strip())
        else:
            st.reconcile_required = True
            st.in_flight_uncertain = True

    def confirm_reconciled(
        self,
        *,
        snapshot: AccountSnapshot | None = None,
        note: str = "",
        core_verified: bool = True,
    ) -> AccountSnapshot:
        """Confirm post-uncertainty reconciliation after Core/operator verification."""
        snap = snapshot if snapshot is not None else self.get_account()
        if snap.positions is None or snap.orders is None:
            raise BridgeError(
                "账户持仓或委托表不可读，无法确认已协调完成",
                code="E_RECONCILE_UNREADABLE",
            )
        if not core_verified:
            raise BridgeError(
                "Core 尚未完成未确认委托协调，仅读取表格不足以清除恢复标记",
                code="E_CORE_RECONCILE_PENDING",
            )

        def _confirm() -> AccountSnapshot:
            self.notify_core_reconciled(has_remaining_unknown=False, note=note)
            return snap

        return self._actor.execute(
            UiPriority.RECOVERY,
            "confirm_reconciled",
            _confirm,
            category="RECOVERY",
            wait_timeout=self._lock_wait_timeout,
        )

    def reset_recovery_pause(self) -> None:
        if self._recovery.state.reconcile_required or self._recovery.state.in_flight_uncertain:
            raise BridgeError(
                "存在未确认委托，请等待或触发自动核对完成后再解除",
                code="E_RECONCILE_REQUIRED",
            )
        self._recovery.reset_pause()

    def reset_launch_exhaustion(self) -> None:
        """Allow an explicit operator launch click to clear prior automatic launch exhaustion."""
        self._actor.execute(
            UiPriority.RECOVERY,
            "reset_launch_exhaustion",
            self._recovery.reset_launch_exhaustion,
            category="RECOVERY",
            wait_timeout=min(2.0, self._lock_wait_timeout),
        )

    def get_watchdog_status(self) -> dict[str, Any]:
        st = self._recovery.state
        op_state = self._watchdog.get_operation_state()
        return {
            "enabled": self._recovery_config.enabled,
            "auto_relaunch_enabled": self._recovery.auto_relaunch_enabled,
            "running": self._watchdog.is_running,
            "phase": st.phase.value,
            "healthy": st.healthy,
            "paused": st.paused,
            "requires_manual": st.requires_manual,
            "auth_blocked": st.auth_blocked,
            "auto_recovering": st.auto_recovering,
            "snapshot_pending": st.snapshot_pending,
            "read_degraded": st.read_degraded,
            "reconcile_required": st.reconcile_required,
            "in_flight_uncertain": st.in_flight_uncertain,
            "paused_reason": st.paused_reason,
            "last_action": st.last_action,
            "last_error": st.last_error,
            "retry_count": st.retry_count,
            "launch_failure_count": st.launch_failure_count,
            "max_launch_failures": self._recovery_config.max_launch_failures,
            "launch_exhausted": st.launch_exhausted,
            "operation_in_progress": op_state["operation_in_progress"],
            "current_operation_category": op_state["current_operation_category"],
            "operation_timed_out": op_state["operation_timed_out"],
            "alerts": list(st.alerts),
        }

    def run_recovery_step(self) -> str:
        """Invoke one serialized deterministic WH6 recovery step via the STA RPA actor."""
        return str(
            self._actor.execute(
                UiPriority.RECOVERY,
                "run_recovery_step",
                self._recovery.recover_step,
                category="RECOVERY",
                wait_timeout=1.0,
                on_start=self._watchdog.mark_operation_start,
                on_end=self._watchdog.mark_operation_end,
                raise_bridge_error=False,
            )
        )

    def get_blocking_dialog_summaries(self) -> list[dict[str, Any]]:
        """Collect redacted metadata for visible WH6 dialogs (read-only, zero side effects)."""
        from bridges.wh6.recovery import redact_dialog_summary

        pid = self.pid or self._recovery.pid
        if pid is None:
            return []
        try:
            dialogs = self._recovery._collect_dialogs(pid)
        except Exception:
            return []
        return [redact_dialog_summary(dlg, ui_map=self._recovery.ui_map) for dlg in dialogs]

    def dismiss_non_trading_dialog_safe(
        self,
        hwnd: int,
        *,
        method: str = "click_button",
        button_text: str | None = None,
    ) -> dict[str, Any]:
        """Serialize and safely dismiss a verified non-trading dialog after live re-inspection.

        Performs an anti-TOCTOU live re-read of the target HWND inside the single STA actor,
        enforces the deterministic trading/risk/auth blocklist and safe button whitelist,
        and verifies the dialog actually closed afterwards.
        """
        from bridges.wh6.recovery import redact_dialog_summary
        from bridges.wh6.ui_tree import evaluate_safe_non_trading_dismiss

        target_hwnd = int(hwnd)
        clean_method = str(method or "click_button").strip().lower()
        clean_btn = str(button_text or "").strip() if button_text else None

        def _op() -> dict[str, Any]:
            pid = self.pid or self._recovery.pid
            if pid is None:
                return {"ok": False, "code": "E_DIALOG_UNAVAILABLE", "message": "当前未绑定 WH6 模拟进程"}

            dialogs = self._recovery._collect_dialogs(pid)
            live_dlg = next((d for d in dialogs if int(d.hwnd) == target_hwnd), None)
            if live_dlg is None:
                return {
                    "ok": True,
                    "dismissed": True,
                    "already_closed": True,
                    "hwnd": target_hwnd,
                    "message": "目标弹窗已不存在（可能已被关闭）",
                }

            allowed, code, reason = evaluate_safe_non_trading_dismiss(
                live_dlg,
                rules=self._recovery.ui_map.popup_rules,
                method=clean_method,
                button_text=clean_btn,
            )
            dialog_summary = redact_dialog_summary(live_dlg, ui_map=self._recovery.ui_map)
            if not allowed:
                return {
                    "ok": False,
                    "dismissed": False,
                    "code": code,
                    "hwnd": target_hwnd,
                    "dialog": dialog_summary,
                    "message": reason,
                }

            btn_arg = clean_btn if clean_method == "click_button" else None
            dismissed_ok = bool(self._recovery._dismiss_dialog(live_dlg, btn_arg))
            remaining = self._recovery._collect_dialogs(pid)
            still_present = any(int(d.hwnd) == target_hwnd for d in remaining)
            final_ok = dismissed_ok and not still_present
            if final_ok and not remaining:
                st_rec = self._recovery.state
                if st_rec.phase == TerminalPhase.DEGRADED_POPUP or st_rec.last_action in {
                    "UNKNOWN_POPUP_OBSERVED",
                    "UNEXPECTED_CONFIRM_OBSERVED",
                    "SAFE_DISMISS_FAILED",
                }:
                    self._recovery.mark_terminal_verified_ready(action="HEALTHY")
            return {
                "ok": final_ok,
                "dismissed": final_ok,
                "code": "OK" if final_ok else "E_DIALOG_DISMISS_FAILED",
                "hwnd": target_hwnd,
                "method": clean_method,
                "button_text": btn_arg or "",
                "dialog": dialog_summary,
                "remaining_dialog_count": len(remaining),
                "message": (
                    f"已安全关闭非交易提示弹窗: {dialog_summary.get('title', '')}"
                    if final_ok
                    else f"尝试关闭弹窗失败，弹窗仍可见: {dialog_summary.get('title', '')}"
                ),
            }

        return self._actor.execute(
            UiPriority.RECOVERY,
            "dismiss_non_trading_dialog_safe",
            _op,
            category="RECOVERY",
            wait_timeout=min(2.0, self._lock_wait_timeout),
            on_start=self._watchdog.mark_operation_start,
            on_end=self._watchdog.mark_operation_end,
            raise_bridge_error=False,
        )

    def inspect_wh6_environment(self) -> dict[str, Any]:
        """Read-only inspection of local WH6 processes, windows, install paths, and phase."""
        import ctypes

        import psutil

        from bridges.wh6.guard import _find_wh6_pids, inspect_wh6_account_connection
        from bridges.wh6.launcher import discover_wh6_exe_paths
        from bridges.wh6.window import find_order_small_windows

        bound_pid = self.pid or self._recovery.pid
        pids = _find_wh6_pids()
        processes: list[dict[str, Any]] = []
        user32 = ctypes.WinDLL("user32", use_last_error=False)
        for p in pids:
            entry: dict[str, Any] = {
                "pid": int(p),
                "ppid": None,
                "is_bound": bool(bound_pid is not None and int(p) == int(bound_pid)),
                "alive": False,
                "hung": False,
                "exe_name": "",
                "order_small_window_open": False,
                "order_small_window_count": 0,
            }
            try:
                proc = psutil.Process(int(p))
                entry["alive"] = bool(proc.is_running())
                entry["exe_name"] = Path(proc.exe()).name
                try:
                    entry["ppid"] = int(proc.ppid())
                except Exception:
                    entry["ppid"] = None
                try:
                    small_wins = find_order_small_windows(int(p))
                    entry["order_small_window_count"] = len(small_wins)
                    entry["order_small_window_open"] = bool(small_wins)
                except Exception:
                    pass
                probe_p = inspect_wh6_account_connection(
                    int(p),
                    expected_account=self._resolve_expected_account(),
                )
                entry["simulation_verified"] = bool(probe_p.simulation_verified)
                entry["account_logged_in"] = bool(probe_p.account_logged_in)
                entry["account_window_open"] = bool(probe_p.account_window_open)
                entry["account_window_minimized"] = bool(probe_p.account_window_minimized)
                entry["login_dialog_open"] = bool(probe_p.login_dialog_open)
                entry["wh6_version"] = probe_p.wh6_version or ""
                if probe_p.main_hwnd:
                    try:
                        entry["hung"] = bool(user32.IsHungAppWindow(int(probe_p.main_hwnd)))
                    except Exception:
                        entry["hung"] = False
            except Exception as exc:
                entry["error"] = type(exc).__name__
            processes.append(entry)

        configured_exe = str(self.exe_path or "").strip()
        discovered = [str(p) for p in discover_wh6_exe_paths()[:5]]
        backup_versions: list[str] = []
        base_exe_str = (
            configured_exe
            if (configured_exe and Path(configured_exe).is_file())
            else (discovered[0] if discovered else "")
        )
        if base_exe_str:
            update_dir = Path(base_exe_str).parent / "Update"
            if update_dir.is_dir():
                try:
                    backup_versions = sorted(
                        (d.name for d in update_dir.iterdir() if d.is_dir()),
                        reverse=True,
                    )[:5]
                except OSError:
                    backup_versions = []
        rec_state = self._recovery.state
        return {
            "ok": True,
            "bound_pid": bound_pid,
            "phase": rec_state.phase.value,
            "process_count": len(processes),
            "processes": processes,
            "configured_exe_set": bool(configured_exe),
            "configured_exe_exists": bool(configured_exe and Path(configured_exe).is_file()),
            "discovered_exe_count": len(discovered),
            "discovered_exe_names": [Path(p).name for p in discovered],
            "backup_versions": backup_versions,
            "blocking_dialogs": self.get_blocking_dialog_summaries(),
        }

    def close_order_small_windows_safe(self) -> dict[str, Any]:
        """Close only stray '下单小窗口' (#32770) via WM_CLOSE inside the single STA actor."""
        from bridges.wh6.window import close_order_small_windows, find_order_small_windows

        def _op() -> dict[str, Any]:
            pid = self.pid or self._recovery.pid
            if pid is None:
                return {"ok": False, "code": "E_RECOVERY_UNAVAILABLE", "message": "当前未绑定 WH6 模拟进程"}
            before = find_order_small_windows(int(pid))
            if not before:
                return {
                    "ok": True,
                    "closed_count": 0,
                    "remaining_count": 0,
                    "message": "当前未发现可见的「下单小窗口」",
                }
            closed = int(close_order_small_windows(int(pid), wait_timeout=0.6) or 0)
            remaining = find_order_small_windows(int(pid))
            ok = not remaining
            return {
                "ok": ok,
                "code": "OK" if ok else "E_DIALOG_DISMISS_FAILED",
                "closed_count": closed,
                "remaining_count": len(remaining),
                "message": (
                    f"已安全关闭 {closed} 个「下单小窗口」"
                    if ok
                    else f"已尝试关闭 {closed} 个「下单小窗口」，仍有 {len(remaining)} 个未关闭（可能无响应）"
                ),
            }

        return self._actor.execute(
            UiPriority.RECOVERY,
            "close_order_small_windows_safe",
            _op,
            category="RECOVERY",
            wait_timeout=min(3.0, max(1.5, self._lock_wait_timeout)),
            on_start=self._watchdog.mark_operation_start,
            on_end=self._watchdog.mark_operation_end,
            raise_bridge_error=False,
        )

    def reset_ui_focus_safe(self) -> dict[str, Any]:
        """Restore WH6 account window focus and reset UI panel state via the single STA actor."""

        def _op() -> dict[str, Any]:
            pid = self.pid or self._recovery.pid
            if pid is None:
                return {"ok": False, "code": "E_RECOVERY_UNAVAILABLE", "message": "当前未绑定 WH6 模拟进程"}
            acct_hwnd = ensure_account_window(pid, open_if_missing=True, timeout=3.0)
            self._last_pos_tab_restore_mono = 0.0
            rec_action = str(self._recovery.recover_step() or "DONE")
            return {
                "ok": bool(acct_hwnd),
                "pid": int(pid),
                "account_hwnd": int(acct_hwnd or 0),
                "recovery_action": rec_action,
                "phase": self._recovery.state.phase.value,
                "message": f"已复位 WH6 交易窗口焦点并执行恢复检查 ({rec_action})",
            }

        return self._actor.execute(
            UiPriority.RECOVERY,
            "reset_ui_focus_safe",
            _op,
            category="RECOVERY",
            wait_timeout=min(5.0, max(2.0, self._lock_wait_timeout)),
            on_start=self._watchdog.mark_operation_start,
            on_end=self._watchdog.mark_operation_end,
            raise_bridge_error=False,
        )

    def cleanup_hung_or_duplicate_processes(self) -> dict[str, Any]:
        """Terminate ONLY hung or duplicate unbound mytrader_wh.exe processes safely."""
        import ctypes

        import psutil

        from bridges.wh6.guard import _find_wh6_pids, inspect_wh6_account_connection

        bound_pid = self.pid or self._recovery.pid
        pids = _find_wh6_pids()
        if not pids:
            return {
                "ok": True,
                "terminated_pids": [],
                "kept_pids": [],
                "message": "当前未发现运行中的 WH6 进程",
            }

        user32 = ctypes.WinDLL("user32", use_last_error=False)
        inspected: list[dict[str, Any]] = []
        for p in pids:
            hung = False
            sim_ok = False
            create_time = 0.0
            exe_name = ""
            try:
                proc = psutil.Process(int(p))
                exe_name = Path(proc.exe()).name.lower()
                create_time = float(proc.create_time())
                probe_p = inspect_wh6_account_connection(
                    int(p),
                    expected_account=self._resolve_expected_account(),
                )
                sim_ok = bool(probe_p.simulation_verified)
                if probe_p.main_hwnd:
                    hung = bool(user32.IsHungAppWindow(int(probe_p.main_hwnd)))
            except Exception:
                pass
            inspected.append(
                {
                    "pid": int(p),
                    "exe_name": exe_name,
                    "hung": hung,
                    "sim_ok": sim_ok,
                    "create_time": create_time,
                }
            )

        to_kill: set[int] = set()
        kept: list[int] = []
        # 1. Always mark confirmed hung WH6 processes for termination
        for item in inspected:
            if item["exe_name"] == "mytrader_wh.exe" and item["hung"]:
                to_kill.add(item["pid"])

        # 2. If multiple WH6 processes exist, keep at most one healthy bound (or newest verified sim) process
        remaining = [item for item in inspected if item["pid"] not in to_kill]
        if len(remaining) > 1:
            keeper: int | None = None
            if bound_pid is not None and any(item["pid"] == int(bound_pid) for item in remaining):
                keeper = int(bound_pid)
            else:
                sim_candidates = [item for item in remaining if item["sim_ok"]]
                pool = sim_candidates or remaining
                keeper = max(pool, key=lambda x: x["create_time"])["pid"]
            for item in remaining:
                if item["pid"] != keeper and item["exe_name"] == "mytrader_wh.exe":
                    to_kill.add(item["pid"])

        terminated: list[int] = []
        for item in inspected:
            pid_i = item["pid"]
            if pid_i not in to_kill:
                kept.append(pid_i)
                continue
            try:
                proc = psutil.Process(pid_i)
                if Path(proc.exe()).name.lower() != "mytrader_wh.exe":
                    kept.append(pid_i)
                    continue
                proc.terminate()
                try:
                    proc.wait(timeout=3.0)
                except psutil.TimeoutExpired:
                    proc.kill()
                    proc.wait(timeout=2.0)
                terminated.append(pid_i)
                if bound_pid is not None and pid_i == int(bound_pid):
                    self._release_unbound_pid()
            except Exception:
                kept.append(pid_i)

        return {
            "ok": True,
            "terminated_pids": terminated,
            "kept_pids": kept,
            "message": (
                f"已清理异常/重复 WH6 进程 {terminated}，保留 {kept}"
                if terminated
                else f"未发现无响应或多余 WH6 进程（保留 {kept}）"
            ),
        }

    def run_serialized(self, fn, *args, timeout: float | None = None, **kwargs):
        """Execute any WH6 UI/Win32 operation through the single STA RPA actor."""
        wait_t = self._lock_wait_timeout if timeout is None else float(timeout)
        return self._actor.execute(
            UiPriority.RECOVERY,
            getattr(fn, "__name__", "serialized_op"),
            lambda: fn(*args, **kwargs),
            category="RECOVERY",
            wait_timeout=wait_t,
            on_start=self._watchdog.mark_operation_start,
            on_end=self._watchdog.mark_operation_end,
            raise_bridge_error=False,
        )

    def _release_unbound_pid(self) -> None:
        """Clear runtime bound PID when not explicitly pinned so restarted WH6 terminals can be rediscovered."""
        if self._pinned_pid is None:
            self.pid = None
            self._recovery.pid = None

    def _verify_expected_process(self, pid: int | None = None) -> WH6ProcessInfo:
        expected = self._resolve_expected_account()
        try:
            return verify_simulation_process(pid, expected_account=expected)
        except WH6SafetyError as exc:
            if pid is not None and self._pinned_pid is None and exc.code != "E_WH6_ACCOUNT_MISMATCH":
                self._release_unbound_pid()
                return verify_simulation_process(None, expected_account=expected)
            raise

    def _bind_process(self, proc: WH6ProcessInfo) -> None:
        """Single source of truth for binding WH6 process PID across Bridge, Recovery, and Executor."""
        if proc.masked_account and self._bound_account is None and not self._resolve_explicit_expected_account():
            self._bound_account = proc.masked_account
        self._process = proc
        self.pid = proc.pid
        self._recovery.pid = proc.pid
        # Executor total deadline stays strictly inside Watchdog operation_timeout_seconds
        op_budget = max(4.0, float(self._recovery_config.operation_timeout_seconds) - 3.0)
        self._executor = WH6Executor(
            proc.pid,
            expected_account=self._resolve_expected_account(),
            operation_budget_seconds=op_budget,
        )
        self._last_account_report = None

    def _verify_recovered_account(self, pid: int) -> bool:
        """Ensure account window is open and confirm recovered WH6 exposes positions, orders & funds."""
        try:
            acct_hwnd = ensure_account_window(pid, open_if_missing=True, timeout=5.0)
            snap = read_account_snapshot(
                pid,
                account_hwnd=acct_hwnd,
                expected_account=self._resolve_expected_account(),
            )
        except WH6SafetyError:
            return False
        self._process = snap.process
        funds_ok = (
            snap.funds.get("equity") is not None
            and snap.funds.get("available") is not None
            and snap.funds.get("risk_ratio") is not None
        )
        return funds_ok and snap.positions is not None and snap.orders is not None

    def _acquire_ui_lock_bounded(self, op_name: str, *, timeout: float | None = None) -> None:
        wait = self._lock_wait_timeout if timeout is None else timeout
        if not self._ui_lock.acquire(timeout=wait):
            raise BridgeError(
                f"WH6 UI 锁等待超时 ({wait:.2f}s): {op_name}",
                code="E_WH6_LOCK_TIMEOUT",
            )

    def _mark_send_uncertain(
        self,
        reason: str,
        *,
        action: str = "SEND_UNCERTAIN_RECONCILING",
    ) -> None:
        """Record uncertain send/cancel boundary for Core auto-reconciliation without global manual pause."""
        st = self._recovery.state
        st.reconcile_required = True
        st.in_flight_uncertain = True
        st.auto_recovering = True
        st.last_error = reason
        st.last_action = action
        st.record_alert(reason)

    def _isolate_send_uncertain(
        self,
        reason: str,
        *,
        action: str = "SEND_UNCERTAIN_RECONCILING",
    ) -> None:
        """Backward-compatible wrapper delegating to non-blocking Core reconciliation marker."""
        self._mark_send_uncertain(reason, action=action)

    def _handle_operation_timeout(self, op_name: str, elapsed: float) -> str:
        """Classify operation timeout by operation category: READ never creates trading UNKNOWN."""
        category = self._watchdog.current_operation_category
        if not category:
            category = WH6Watchdog._infer_op_category(op_name)
        st = self._recovery.state
        if category in {"READ", "WRITE_PRE_SEND"}:
            reason = f"WH6 只读/准备操作超时 ({op_name}, {elapsed:.1f}s)，等待旧调用结束后自动重试"
            st.read_degraded = True
            st.auto_recovering = True
            st.last_error = reason
            st.last_action = "READ_TIMEOUT_DEGRADED"
            st.record_alert(reason)
            return "READ_TIMEOUT_DEGRADED"
        reason = f"WH6 交易操作越界超时 ({op_name}, {elapsed:.1f}s)，已转入 Core 自动核对"
        self._mark_send_uncertain(reason, action="OPERATION_TIMEOUT_RECONCILING")
        return "OPERATION_TIMEOUT_RECONCILING"

    def to_wh6_contract(self, contract: str) -> str:
        mapped = self._contract_map.get(contract.upper())
        if mapped:
            return mapped
        return contract.split(".", 1)[-1]

    def to_canonical_contract(self, wh6_contract: str) -> str:
        return self._reverse_map.get(wh6_contract.upper()) or qualify_contract_id(wh6_contract)

    def connect(self) -> BridgeStatus:
        def _do_connect() -> BridgeStatus:
            try:
                proc = self._verify_expected_process(self.pid)
            except WH6SafetyError as exc:
                code = "E_WH6_ACCOUNT_MISMATCH" if exc.code == "E_WH6_ACCOUNT_MISMATCH" else "E_WH6_SAFETY"
                if code == "E_WH6_ACCOUNT_MISMATCH":
                    self._recovery._pause(f"WH6 账号不匹配，需要人工确认: {exc}", manual=True, auth_blocked=True)
                else:
                    self._recovery.state.healthy = False
                    self._recovery.state.last_error = str(exc)
                    if self._recovery.state.launch_exhausted:
                        self._recovery.state.auto_recovering = False
                        self._recovery.state.last_action = "LAUNCH_EXHAUSTED"
                    elif self._recovery.auto_relaunch_enabled:
                        self._recovery.state.auto_recovering = True
                        if self._auto_start_watchdog and self._recovery_config.enabled:
                            self._watchdog.start()
                    else:
                        self._recovery.state.auto_recovering = False
                        self._recovery.state.last_action = "IDLE_WAIT_STRATEGY_START"
                raise BridgeError(str(exc), code=code) from exc
            self._bind_process(proc)
            st = self._recovery.state
            if st.launch_exhausted or st.auth_blocked or st.paused or not st.healthy:
                self._recovery.mark_terminal_verified_ready(action="CONNECTED")
            if self._auto_start_watchdog and self._recovery_config.enabled:
                self._watchdog.start()
            return self.get_status()

        return self._actor.execute(
            UiPriority.RECOVERY,
            "connect",
            _do_connect,
            category="RECOVERY",
            wait_timeout=self._lock_wait_timeout,
        )

    def launch_and_login(self) -> BridgeStatus:
        """Launch WH6 simulation terminal if not running and log in using local credentials."""

        def _do_launch() -> BridgeStatus:
            if self._recovery.state.launch_exhausted:
                limit = max(1, int(self._recovery_config.max_launch_failures))
                msg = self._recovery.state.paused_reason or (
                    f"WH6 自动拉起已连续失败 {limit}/{limit} 次，"
                    "本次工作台运行期间不再尝试拉起；请关闭并重新打开工作台后重试"
                )
                raise BridgeError(msg, code="E_WH6_LAUNCH_EXHAUSTED")
            try:
                proc = launch_and_login_wh6(
                    exe_path=self.exe_path,
                    credentials_file=self.credentials_file,
                    pid=self.pid,
                )
            except BridgeError as exc:
                if exc.code in _MANUAL_AUTH_ERROR_CODES:
                    self._recovery._pause(f"WH6 登录需要人工确认: {exc}", manual=True, auth_blocked=True)
                    raise
                exhausted, msg = self._recovery.record_launch_failure(exc)
                if exhausted:
                    raise BridgeError(msg, code="E_WH6_LAUNCH_EXHAUSTED") from exc
                self._recovery.state.healthy = False
                self._recovery.state.last_error = str(exc)
                if self._recovery.auto_relaunch_enabled:
                    self._recovery.state.auto_recovering = True
                    if self._auto_start_watchdog and self._recovery_config.enabled:
                        self._watchdog.start()
                else:
                    self._recovery.state.auto_recovering = False
                    self._recovery.state.last_action = "IDLE_WAIT_STRATEGY_START"
                raise
            self._recovery.record_launch_success()
            self._bind_process(proc)
            self._recovery.mark_terminal_verified_ready(action="LAUNCH_LOGIN_OK")
            if self._auto_start_watchdog and self._recovery_config.enabled:
                self._watchdog.start()
            return self.get_status()

        return self._actor.execute(
            UiPriority.RECOVERY,
            "launch_and_login",
            _do_launch,
            category="RECOVERY",
            wait_timeout=max(55.0, self._lock_wait_timeout),
            on_start=self._watchdog.mark_operation_start,
            on_end=self._watchdog.mark_operation_end,
        )

    def _reset_orders_filter_cache(self) -> None:
        self._cached_orders_filter_mode = None
        self._last_filter_probe_mono = 0.0
        self._last_filter_probe_reason = ""
        self._filter_probe_failures = 0
        self._filter_probe_next_retry_mono = 0.0
        self._cached_filter_context: tuple[int | None, int | None, str | None] | None = None

    def _invalidate_orders_filter_if_context_changed(self, raw: WH6AccountSnapshot) -> None:
        ctx = (
            getattr(raw.process, "pid", None),
            getattr(raw, "orders_hwnd", None),
            getattr(raw.process, "masked_account", None),
        )
        prev = getattr(self, "_cached_filter_context", None)
        if prev is not None and prev != ctx:
            self._reset_orders_filter_cache()
        self._cached_filter_context = ctx

    def _probe_or_ensure_filter_locked(
        self,
        orders_hwnd: int,
        *,
        acct_hwnd: int | None = None,
        expected_pid: int | None = None,
        ensure_all: bool = False,
        force: bool = False,
        urgent: bool = False,
    ) -> tuple[str | None, bool]:
        """Must be called while holding self._ui_lock."""
        now_mono = time.monotonic()
        if not force:
            if now_mono < self._filter_probe_next_retry_mono:
                return self._cached_orders_filter_mode, False
            if (
                self._cached_orders_filter_mode == "ALL"
                and self._last_filter_probe_mono > 0.0
                and (now_mono - self._last_filter_probe_mono) < self._filter_probe_min_interval_seconds
            ):
                return self._cached_orders_filter_mode, False
        from bridges.wh6 import reader as wh6_reader

        self._last_filter_probe_mono = time.monotonic()
        self._last_filter_probe_at = datetime.now(_BEIJING).isoformat(timespec="seconds")
        switched = False
        if ensure_all:
            mode, switched = wh6_reader.ensure_orders_filter_all(
                orders_hwnd,
                acct_hwnd=acct_hwnd,
                expected_pid=expected_pid,
            )
        else:
            probe_kwargs: dict[str, Any] = {"acct_hwnd": acct_hwnd}
            if expected_pid is not None:
                probe_kwargs["expected_pid"] = expected_pid
            mode = wh6_reader.probe_orders_filter_mode(orders_hwnd, **probe_kwargs)
        probe_reason = str(wh6_reader.get_last_filter_probe_reason() or "")
        if mode in {"ALL", "CANCELABLE", "CANCELED"}:
            self._cached_orders_filter_mode = mode
            self._last_filter_probe_reason = probe_reason or "OK"
            self._filter_probe_failures = 0
            self._filter_probe_next_retry_mono = 0.0
        else:
            self._cached_orders_filter_mode = None
            self._last_filter_probe_reason = probe_reason or "UNKNOWN"
            self._filter_probe_failures += 1
            if urgent:
                base = float(getattr(self, "_filter_probe_urgent_base_seconds", 3.0))
                cap = float(getattr(self, "_filter_probe_urgent_max_seconds", 15.0))
                backoff = min(cap, base * (2 ** min(self._filter_probe_failures - 1, 3)))
            else:
                backoff = min(
                    60.0, self._filter_probe_min_interval_seconds * (2 ** min(self._filter_probe_failures - 1, 2))
                )
            self._filter_probe_next_retry_mono = time.monotonic() + backoff
            _logger.warning(
                "WH6 2411 filter probe failed: reason=%s failures=%s urgent=%s next_retry_s=%.1f",
                self._last_filter_probe_reason,
                self._filter_probe_failures,
                urgent,
                backoff,
            )
        return self._cached_orders_filter_mode, switched

    def refresh_orders_filter_mode(
        self,
        orders_hwnd: int,
        *,
        acct_hwnd: int | None = None,
        expected_pid: int | None = None,
        ensure_all: bool = False,
        force: bool = False,
    ) -> str | None:
        """On-demand cooldown-guarded wrapper around reader filter probe/switch (never per-tick)."""
        now_mono = time.monotonic()
        if not force:
            if now_mono < self._filter_probe_next_retry_mono:
                return self._cached_orders_filter_mode
            if (
                self._last_filter_probe_mono > 0.0
                and (now_mono - self._last_filter_probe_mono) < self._filter_probe_min_interval_seconds
            ):
                return self._cached_orders_filter_mode
        self._acquire_ui_lock_bounded("probe_orders_filter_mode")
        try:
            mode, _ = self._probe_or_ensure_filter_locked(
                orders_hwnd,
                acct_hwnd=acct_hwnd,
                expected_pid=expected_pid,
                ensure_all=ensure_all,
                force=force,
            )
            return mode
        finally:
            self._ui_lock.release()

    def disconnect(self, timeout: float = 2.0) -> bool:
        if not self._watchdog.stop(timeout=timeout):
            return False
        if not self._actor.stop(timeout=timeout):
            return False
        if not self._ui_lock.acquire(timeout=timeout):
            return False
        try:
            self._process = None
            self._executor = None
            self._release_unbound_pid()
            self._last_account_report = None
            self._reset_orders_filter_cache()
            self._last_trades_sync_mono = 0.0
            self._last_broker_pnl_summary = None
            return True
        finally:
            self._ui_lock.release()

    def _resolve_explicit_expected_account(self) -> str | None:
        """Return explicitly configured expected account ID (explicit option or local credentials file)."""
        if self.expected_account:
            return self.expected_account
        cred_path = Path(self.credentials_file)
        if not cred_path.exists():
            return None
        try:
            raw = json.loads(cred_path.read_text(encoding="utf-8-sig"))
        except Exception as exc:
            _logger.warning("读取凭证文件中的预期账号失败 (%s): %s", cred_path.name, exc)
            return None
        acct = str(raw.get("wh6_account") or "").strip()
        return acct or None

    def _resolve_expected_account(self) -> str | None:
        """Return configured or first-confirmed bound account ID to prevent silent account switching."""
        return self._resolve_explicit_expected_account() or self._bound_account

    def check_account_connection(
        self,
        *,
        snapshot: AccountSnapshot | None = None,
    ) -> AccountConnectionReport:
        """Inspect whether WH6 is currently connected to a verified user trading account."""
        expected = self._resolve_expected_account()
        probe = inspect_wh6_account_connection(self.pid, expected_account=expected)
        if not probe.process_running and self.pid is not None and self._pinned_pid is None:
            self._release_unbound_pid()
            probe = inspect_wh6_account_connection(None, expected_account=expected)
        st = self._recovery.state

        # Mutate bound process/executor/account latch only under WH6_UI_LOCK (non-blocking bounded wait)
        if self._ui_lock.acquire(timeout=0.05):
            try:
                if not probe.process_running or not probe.account_logged_in:
                    if self._process is not None and (
                        not probe.process_running or probe.pid in {None, self._process.pid}
                    ):
                        self._process = None
                        self._executor = None
                elif (
                    probe.account_matched
                    and probe.masked_account
                    and self._bound_account is None
                    and not self._resolve_explicit_expected_account()
                ):
                    self._bound_account = probe.masked_account
                    expected = self._bound_account
            finally:
                self._ui_lock.release()

        if snapshot is not None:
            funds_readable = (
                snapshot.equity is not None and snapshot.available is not None and snapshot.risk_ratio is not None
            )
            positions_readable = snapshot.positions is not None
            orders_readable = snapshot.orders is not None
        else:
            funds_readable = probe.equity is not None and probe.available is not None and probe.risk_ratio is not None
            # Never infer table readability solely from window existence without an actual snapshot
            positions_readable = False
            orders_readable = False
        details: dict[str, Any] = {
            "pid": probe.pid,
            "candidate_pids": list(probe.candidate_pids),
            "wh6_version": probe.wh6_version,
            "login_dialog_open": probe.login_dialog_open,
            "simulation_verified": probe.simulation_verified,
            "account_matched": probe.account_matched,
            "paused": st.paused,
            "requires_manual": st.requires_manual,
            "auth_blocked": st.auth_blocked,
            "auto_recovering": st.auto_recovering,
            "read_degraded": st.read_degraded,
            "snapshot_pending": st.snapshot_pending,
            "reconcile_required": st.reconcile_required,
            "in_flight_uncertain": st.in_flight_uncertain,
            "bound_account": self._bound_account,
        }

        if st.auth_blocked or (st.paused and st.requires_manual):
            report = AccountConnectionReport(
                state=AccountConnectionState.UNHEALTHY,
                account_connected=bool(probe.account_logged_in and probe.account_matched),
                trading_ready=False,
                account_id=probe.masked_account,
                expected_account=expected,
                process_running=probe.process_running,
                account_window_open=probe.account_window_open,
                account_window_minimized=probe.account_window_minimized,
                funds_readable=funds_readable,
                positions_readable=positions_readable,
                orders_readable=orders_readable,
                message=st.paused_reason or "WH6 处于异常暂停状态",
                details=details,
            )
        elif not probe.process_running:
            report = AccountConnectionReport(
                state=AccountConnectionState.DISCONNECTED,
                account_connected=False,
                trading_ready=False,
                expected_account=expected,
                process_running=False,
                message=probe.message or "未检测到运行中的 WH6 终端进程",
                details=details,
            )
        elif len(probe.candidate_pids) > 1:
            report = AccountConnectionReport(
                state=AccountConnectionState.UNHEALTHY,
                account_connected=False,
                trading_ready=False,
                expected_account=expected,
                process_running=True,
                message=probe.message,
                details=details,
            )
        elif not probe.account_logged_in:
            report = AccountConnectionReport(
                state=AccountConnectionState.NOT_LOGGED_IN,
                account_connected=False,
                trading_ready=False,
                expected_account=expected,
                process_running=True,
                account_window_open=probe.account_window_open,
                account_window_minimized=probe.account_window_minimized,
                message=probe.message or "WH6 终端已运行，但尚未登录用户交易账户",
                details=details,
            )
        elif not probe.account_matched:
            report = AccountConnectionReport(
                state=AccountConnectionState.ACCOUNT_MISMATCH,
                account_connected=False,
                trading_ready=False,
                account_id=probe.masked_account,
                expected_account=expected,
                process_running=True,
                account_window_open=probe.account_window_open,
                account_window_minimized=probe.account_window_minimized,
                funds_readable=funds_readable,
                message=probe.message,
                details=details,
            )
        elif probe.account_window_minimized:
            report = AccountConnectionReport(
                state=AccountConnectionState.PARTIAL,
                account_connected=True,
                trading_ready=False,
                account_id=probe.masked_account,
                expected_account=expected,
                process_running=True,
                account_window_open=True,
                account_window_minimized=True,
                funds_readable=funds_readable,
                positions_readable=False,
                orders_readable=False,
                message=f"已连接用户账户 {probe.masked_account}，但账户大窗口已最小化，请还原窗口",
                details=details,
            )
        elif not probe.account_window_open:
            report = AccountConnectionReport(
                state=AccountConnectionState.PARTIAL,
                account_connected=True,
                trading_ready=False,
                account_id=probe.masked_account,
                expected_account=expected,
                process_running=True,
                account_window_open=False,
                account_window_minimized=False,
                funds_readable=funds_readable,
                positions_readable=False,
                orders_readable=False,
                message=f"已连接用户账户 {probe.masked_account}，但未打开“账户大窗口”（按 Ctrl+~ 打开）",
                details=details,
            )
        elif not funds_readable:
            report = AccountConnectionReport(
                state=AccountConnectionState.PARTIAL,
                account_connected=True,
                trading_ready=False,
                account_id=probe.masked_account,
                expected_account=expected,
                process_running=True,
                account_window_open=True,
                account_window_minimized=False,
                funds_readable=False,
                positions_readable=positions_readable,
                orders_readable=orders_readable,
                message=f"已连接用户账户 {probe.masked_account}，但账户权益/可用资金/风险度数据未完整可读",
                details=details,
            )
        elif snapshot is None or not positions_readable or not orders_readable:
            report = AccountConnectionReport(
                state=AccountConnectionState.PARTIAL,
                account_connected=True,
                trading_ready=False,
                account_id=probe.masked_account,
                expected_account=expected,
                process_running=True,
                account_window_open=True,
                account_window_minimized=False,
                funds_readable=True,
                positions_readable=positions_readable,
                orders_readable=orders_readable,
                message=(
                    f"已连接用户账户 {probe.masked_account}，但尚未取得实际持仓/委托快照"
                    if snapshot is None
                    else f"已连接用户账户 {probe.masked_account}，但持仓/委托表暂不可读"
                ),
                details=details,
            )
        else:
            report = AccountConnectionReport(
                state=AccountConnectionState.CONNECTED,
                account_connected=True,
                trading_ready=True,
                account_id=probe.masked_account,
                expected_account=expected,
                process_running=True,
                account_window_open=True,
                account_window_minimized=False,
                funds_readable=True,
                positions_readable=True,
                orders_readable=True,
                message=f"已连接用户账户 {probe.masked_account}（资金与账户窗口就绪）",
                details=details,
            )

        self._last_account_report = report
        return report

    def get_status(self) -> BridgeStatus:
        if self._process is None:
            return BridgeStatus(
                connected=False,
                ready=False,
                bridge_name="wh6",
                account_connected=False,
                dry_run=self.dry_run,
                message="WH6Bridge not connected",
                details={
                    "watchdog": self.get_watchdog_status(),
                    "account_connection": (
                        self._last_account_report.state.value
                        if self._last_account_report is not None
                        else AccountConnectionState.DISCONNECTED.value
                    ),
                },
            )
        st = self._recovery.state
        paused = st.paused
        healthy = st.healthy
        pid_synced = (
            self.pid == self._process.pid and self._executor is not None and self._executor.pid == self._process.pid
        )
        account_connected = bool(self._process.masked_account)
        if self._last_account_report is not None and self._last_account_report.state in {
            AccountConnectionState.NOT_LOGGED_IN,
            AccountConnectionState.ACCOUNT_MISMATCH,
            AccountConnectionState.DISCONNECTED,
        }:
            account_connected = False
        ready = (not paused) and healthy and pid_synced and account_connected
        if paused:
            msg = f"WH6 PAUSED: {st.paused_reason}"
        elif not healthy:
            msg = f"WH6 UNHEALTHY: {st.last_error or st.last_action}"
        elif not pid_synced:
            msg = f"WH6 PID DESYNC: bridge={self.pid} proc={self._process.pid}"
        elif not account_connected:
            msg = "WH6 未连接到用户交易账户"
        else:
            msg = f"WH6 PID={self._process.pid} Ver={self._process.wh6_version}"
        return BridgeStatus(
            connected=True,
            ready=ready,
            bridge_name="wh6",
            account_id=self._process.masked_account,
            account_connected=account_connected,
            dry_run=self.dry_run,
            message=msg,
            details={
                "pid": self._process.pid,
                "version": self._process.wh6_version,
                "exe_path": self._process.exe_path,
                "watchdog": self.get_watchdog_status(),
                "rpa_actor": self._actor.stats(),
                "orders_filter_mode": getattr(self, "_cached_orders_filter_mode", None),
                "filter_probe_reason": getattr(self, "_last_filter_probe_reason", "") or None,
                "last_filter_probe_at": getattr(self, "_last_filter_probe_at", None),
                "last_trades_sync_at": getattr(self, "_last_trades_sync_at", None),
                "account_connection": (
                    self._last_account_report.state.value
                    if self._last_account_report is not None
                    else (
                        AccountConnectionState.CONNECTED.value
                        if account_connected
                        else AccountConnectionState.NOT_LOGGED_IN.value
                    )
                ),
            },
        )

    def _ensure_connected(self) -> WH6Executor:
        if self._executor is None or self._process is None:
            self.connect()
        assert self._executor is not None
        return self._executor

    def _read_raw_account(self, *, include_trades: bool = False) -> WH6AccountSnapshot:
        now_mono = time.monotonic()
        allow_pos_restore = not include_trades and (
            self._last_pos_tab_restore_mono <= 0.0
            or (now_mono - self._last_pos_tab_restore_mono) >= self._pos_tab_restore_min_interval_seconds
        )
        try:
            read_kwargs: dict[str, Any] = {"expected_account": self._resolve_expected_account()}
            if include_trades:
                read_kwargs["include_trades"] = True
            elif allow_pos_restore:
                read_kwargs["auto_restore_positions_tab"] = True
            snap = read_account_snapshot(self.pid, **read_kwargs)
        except WH6SafetyError as exc:
            self._process = None
            self._executor = None
            if exc.code != "E_WH6_ACCOUNT_MISMATCH":
                self._release_unbound_pid()
            code = "E_WH6_ACCOUNT_MISMATCH" if exc.code == "E_WH6_ACCOUNT_MISMATCH" else "E_WH6_SAFETY"
            raise BridgeError(str(exc), code=code) from exc
        if allow_pos_restore and bool(getattr(snap, "trades_complete", False)):
            self._last_pos_tab_restore_mono = time.monotonic()
        if (
            snap.process.masked_account
            and self._bound_account is None
            and not self._resolve_explicit_expected_account()
        ):
            self._bound_account = snap.process.masked_account
        self._process = snap.process
        return snap

    def get_cached_account(self, *, max_age_seconds: float = 2.0) -> AccountSnapshot | None:
        """Return recent cached AccountSnapshot if within max_age_seconds; never use stale cache for execution."""
        snap = self._last_snapshot
        if snap is None:
            return None
        age = time.monotonic() - self._last_snapshot_mono
        if age <= max_age_seconds:
            return snap
        return None

    def try_get_account(self, *, timeout: float = 0.05, max_cache_age: float = 1.5) -> AccountSnapshot | None:
        """Non-blocking/bounded-wait account snapshot read for UI refresh timers, reusing fresh cache."""
        cached = self.get_cached_account(max_age_seconds=max_cache_age)
        if cached is not None:
            return cached
        wait = max(0.05, float(timeout))
        try:
            return self._actor.execute(
                UiPriority.LIGHT_POLL,
                "get_account",
                self._do_get_account,
                category="READ",
                wait_timeout=wait,
                queue_timeout=wait,
                coalesce_key="get_account",
            )
        except BridgeError as exc:
            if exc.code == "E_WH6_LOCK_TIMEOUT":
                return None
            raise

    def _build_account_snapshot(self, raw: WH6AccountSnapshot, *, orders_filter_mode: str | None) -> AccountSnapshot:
        now_mono = time.monotonic()
        prev_mono = float(getattr(self, "_last_snapshot_mono", 0.0) or 0.0)
        captured_mono = now_mono if now_mono > prev_mono else (prev_mono + 1e-6)
        equity = _to_decimal(raw.funds.get("equity"))
        available = _to_decimal(raw.funds.get("available"))
        risk_ratio = _to_decimal(raw.funds.get("risk_ratio"))
        positions = normalize_wh6_positions(raw.positions, reverse_map=self._reverse_map)
        orders = normalize_wh6_orders(raw.orders, reverse_map=self._reverse_map)
        trades = normalize_wh6_trades(raw.trades, reverse_map=self._reverse_map)

        # Guard against transient 0-equity main caption immediately after login while 2410 already shows held margin.
        funds_settling = bool(
            equity == Decimal("0")
            and available == Decimal("0")
            and positions
            and any(p.total_qty > 0 and (p.margin or Decimal("0")) > 0 for p in positions)
        )
        if funds_settling:
            equity = None
            available = None
            risk_ratio = None

        positions_complete = positions is not None and bool(getattr(raw, "positions_complete", False))
        # Derive occupied margin & frozen margin from real WH6 equity/available and 2410 保证金 column.
        # Never fabricate 0 when equity/available is unreadable, or misattribute frozen margin to position
        # margin when flat or when 2410 保证金 cells are missing.
        margin: Decimal | None = None
        frozen_margin: Decimal | None = None
        total_occupied: Decimal | None = None
        margin_source = "UNAVAILABLE"
        if equity is not None and available is not None:
            total_occupied = max(Decimal("0"), equity - available)
            if positions_complete and positions is not None and len(positions) == 0:
                margin = Decimal("0")
                frozen_margin = total_occupied
                margin_source = "EMPTY_POSITIONS"
            elif positions is not None and len(positions) > 0 and all(p.margin is not None for p in positions):
                pos_margin = sum((max(Decimal("0"), p.margin) for p in positions if p.margin is not None), Decimal("0"))
                margin = pos_margin
                frozen_margin = max(Decimal("0"), total_occupied - pos_margin)
                margin_source = "POSITIONS_TABLE"
            else:
                margin = None
                frozen_margin = None
                margin_source = "TOTAL_OCCUPIED_ONLY"

        orders_complete = orders is not None and bool(getattr(raw, "orders_complete", False))
        trades_complete = trades is not None and bool(getattr(raw, "trades_complete", False))
        has_active_open_order = bool(
            orders is not None and any(o.offset == "OPEN" and not is_terminal_order_status(o.status) for o in orders)
        )
        # Keep margin_source/positions_complete backward compatible for flat accounts, while flagging
        # suspicious empty positions when unexplained occupied margin exists with no active OPEN order.
        positions_margin_suspect = bool(
            positions_complete
            and positions is not None
            and len(positions) == 0
            and total_occupied is not None
            and total_occupied > Decimal("0")
            and orders_complete
            and not has_active_open_order
        )
        broker_pnl_summary: dict[str, Any] | None = None
        if trades_complete and trades is not None:
            broker_pnl_summary = summarize_broker_trade_pnl(trades)
            broker_pnl_summary["captured_at"] = raw.captured_at
            self._last_broker_pnl_summary = dict(broker_pnl_summary)
        order_fill_trades = (
            derive_trades_from_wh6_orders(raw.orders, reverse_map=self._reverse_map) if orders_complete else []
        )
        extra: dict[str, Any] = {
            "source": "wh6_reader",
            "captured_mono": captured_mono,
            "stale": False,
            "pid": raw.process.pid,
            "wh6_version": raw.process.wh6_version,
            "account_id": raw.process.masked_account,
            "account_window_open": raw.account_hwnd is not None,
            "account_window_minimized": raw.account_window_minimized,
            "positions_complete": positions_complete,
            "orders_complete": orders_complete,
            "trades_complete": trades_complete,
            "order_fill_trades": order_fill_trades,
            "orders_filter_mode": orders_filter_mode,
            "filter_probe_reason": getattr(self, "_last_filter_probe_reason", "") or None,
            "last_filter_probe_at": getattr(self, "_last_filter_probe_at", None),
            "last_trades_sync_at": getattr(self, "_last_trades_sync_at", None),
            "margin_source": margin_source,
            "total_occupied_margin": str(total_occupied) if total_occupied is not None else None,
            "positions_margin_suspect": positions_margin_suspect,
            "positions_lvm_count": getattr(raw, "positions_lvm_count", None),
            "funds_settling": funds_settling,
            "broker_pnl_summary": broker_pnl_summary,
            "last_broker_pnl_summary": (
                dict(self._last_broker_pnl_summary) if self._last_broker_pnl_summary is not None else None
            ),
        }
        snap = AccountSnapshot(
            captured_at=raw.captured_at,
            equity=equity,
            available=available,
            risk_ratio=risk_ratio,
            margin=margin,
            frozen_margin=frozen_margin,
            current_contract=(self.to_canonical_contract(raw.current_contract) if raw.current_contract else None),
            positions=positions,
            orders=orders,
            trades=trades,
            extra=extra,
        )
        self._last_snapshot = snap
        self._last_snapshot_mono = captured_mono
        st = self._recovery.state
        st.read_degraded = False
        if positions is not None and orders is not None:
            st.snapshot_pending = False
            popup_blocked = st.phase == TerminalPhase.DEGRADED_POPUP or st.last_action in {
                "UNKNOWN_POPUP_OBSERVED",
                "UNEXPECTED_CONFIRM_OBSERVED",
                "SAFE_DISMISS_FAILED",
            }
            if not st.auth_blocked and not st.reconcile_required and not popup_blocked:
                st.auto_recovering = False
        # Merely reading lists does NOT clear reconcile_required / in_flight_uncertain;
        # Core automatic reconciliation invokes notify_core_reconciled() after verifying outcomes.
        return snap

    def _do_get_account(self) -> AccountSnapshot:
        self._watchdog.mark_operation_start("get_account", category="READ")
        try:
            raw = self._read_raw_account()
        finally:
            self._watchdog.mark_operation_end()
        self._invalidate_orders_filter_if_context_changed(raw)
        return self._build_account_snapshot(
            raw,
            orders_filter_mode=getattr(self, "_cached_orders_filter_mode", None),
        )

    def get_account(self) -> AccountSnapshot:
        return self._actor.execute(
            UiPriority.LIGHT_POLL,
            "get_account",
            self._do_get_account,
            category="READ",
            wait_timeout=max(self._lock_wait_timeout, self._recovery_config.operation_timeout_seconds),
            queue_timeout=self._lock_wait_timeout,
            coalesce_key="get_account",
        )

    def get_full_account_with_trades(
        self,
        *,
        force: bool = False,
        min_interval_seconds: float | None = None,
    ) -> AccountSnapshot:
        """On-demand serialized read that background-switches to 2412 (trades) and restores 2410 (positions).

        Cooldown-guarded so it never fires on every polling tick; when cooled down, falls back to normal
        non-switching ``get_account()``.
        """
        interval = (
            self._trades_sync_min_interval_seconds
            if min_interval_seconds is None
            else max(0.0, float(min_interval_seconds))
        )
        now_mono = time.monotonic()
        if not force and self._last_trades_sync_mono > 0.0 and (now_mono - self._last_trades_sync_mono) < interval:
            return self.get_account()

        def _do_get_trades() -> AccountSnapshot:
            self._watchdog.mark_operation_start("get_full_account_with_trades", category="READ")
            try:
                raw = self._read_raw_account(include_trades=True)
            finally:
                self._watchdog.mark_operation_end()
            self._invalidate_orders_filter_if_context_changed(raw)
            if bool(getattr(raw, "trades_complete", False)):
                self._last_trades_sync_mono = time.monotonic()
                self._last_trades_sync_at = datetime.now(_BEIJING).isoformat(timespec="seconds")
            return self._build_account_snapshot(
                raw,
                orders_filter_mode=getattr(self, "_cached_orders_filter_mode", None),
            )

        return self._actor.execute(
            UiPriority.RECONCILE_PROBE,
            "get_full_account_with_trades",
            _do_get_trades,
            category="READ",
            wait_timeout=max(self._lock_wait_timeout, self._recovery_config.operation_timeout_seconds),
            queue_timeout=self._lock_wait_timeout,
        )

    def get_full_orders_account(
        self,
        *,
        ensure_all: bool = True,
        force_probe: bool = False,
        include_trades: bool = False,
        urgent: bool = False,
    ) -> AccountSnapshot:
        """On-demand serialized read that verifies/switches WH6 2411 to '显示全部' and optionally reads 2412.

        Never attaches 'ALL' retroactively to a pre-switch table; always re-reads under the same UI lock.
        """
        trades_interval = (
            float(getattr(self, "_trades_sync_urgent_min_interval_seconds", 5.0))
            if urgent
            else float(getattr(self, "_trades_sync_min_interval_seconds", 15.0))
        )
        now_mono = time.monotonic()
        want_trades = bool(include_trades) and (
            force_probe
            or self._last_trades_sync_mono <= 0.0
            or (now_mono - self._last_trades_sync_mono) >= trades_interval
        )

        def _do_get_full_orders() -> AccountSnapshot:
            self._watchdog.mark_operation_start("get_full_orders_account", category="READ")
            try:
                raw = self._read_raw_account(include_trades=True) if want_trades else self._read_raw_account()
                self._invalidate_orders_filter_if_context_changed(raw)
                captured_trades = raw.trades if bool(getattr(raw, "trades_complete", False)) else None
                captured_trades_complete = bool(getattr(raw, "trades_complete", False))
                if captured_trades_complete:
                    self._last_trades_sync_mono = time.monotonic()
                    self._last_trades_sync_at = datetime.now(_BEIJING).isoformat(timespec="seconds")
                orders_hwnd = getattr(raw, "orders_hwnd", None)
                prev_mode = getattr(self, "_cached_orders_filter_mode", None)
                if (
                    orders_hwnd
                    and raw.account_hwnd is not None
                    and not raw.account_window_minimized
                    and (force_probe or prev_mode != "ALL")
                ):
                    mode, switched = self._probe_or_ensure_filter_locked(
                        int(orders_hwnd),
                        acct_hwnd=raw.account_hwnd,
                        expected_pid=raw.process.pid,
                        ensure_all=ensure_all,
                        force=force_probe,
                        urgent=urgent,
                    )
                    if mode == "ALL" and (switched or prev_mode != "ALL"):
                        # Always capture a fresh table AFTER verifying/switching to ALL.
                        raw = self._read_raw_account()
                        self._invalidate_orders_filter_if_context_changed(raw)
                        if captured_trades_complete and not bool(getattr(raw, "trades_complete", False)):
                            raw = WH6AccountSnapshot(
                                captured_at=raw.captured_at,
                                process=raw.process,
                                funds=raw.funds,
                                account_hwnd=raw.account_hwnd,
                                account_window_minimized=raw.account_window_minimized,
                                current_contract=raw.current_contract,
                                positions=raw.positions,
                                orders=raw.orders,
                                trades=captured_trades,
                                positions_complete=raw.positions_complete,
                                orders_complete=raw.orders_complete,
                                trades_complete=True,
                                orders_hwnd=raw.orders_hwnd,
                                positions_lvm_count=raw.positions_lvm_count,
                            )
            finally:
                self._watchdog.mark_operation_end()
            return self._build_account_snapshot(
                raw,
                orders_filter_mode=getattr(self, "_cached_orders_filter_mode", None),
            )

        return self._actor.execute(
            UiPriority.RECONCILE_PROBE if urgent else UiPriority.LIGHT_POLL,
            "get_full_orders_account",
            _do_get_full_orders,
            category="READ",
            wait_timeout=max(self._lock_wait_timeout, self._recovery_config.operation_timeout_seconds),
            queue_timeout=self._lock_wait_timeout,
        )

    def get_positions(self) -> list[Position]:
        return self.get_account().positions or []

    def get_orders(self) -> list[Order]:
        return self.get_account().orders or []

    def get_trades(self) -> list[Trade]:
        return self.get_account().trades or []

    def _check_manual_auth_gate(self) -> None:
        st = self._recovery.state
        if st.auth_blocked or (st.paused and st.requires_manual):
            raise BridgeError(
                st.paused_reason or "WH6 需要人工认证或账号确认，暂不可执行交易",
                code="E_WH6_PAUSED",
                send_possible=False,
            )

    def submit_order(
        self,
        intent: OrderIntent,
        *,
        before_send_boundary: Callable[[dict[str, Any]], None] | None = None,
        check_execution_allowed: Callable[[], tuple[bool, str]] | None = None,
    ) -> ExecutionResult:
        self._check_manual_auth_gate()

        def _do_submit() -> ExecutionResult:
            self._check_manual_auth_gate()
            executor = self._ensure_connected()
            wh6_contract = self.to_wh6_contract(intent.contract)
            action = intent_to_wh6_action(intent.side, intent.offset)
            wh6_intent = WH6OrderIntent(
                contract=wh6_contract,
                action=action,
                lots=intent.quantity,
                price_mode=intent.price_type,
                price=intent.price,
                dry_run=self.dry_run,
            )
            send_boundary_crossed = False

            def _wrapped_before_send_boundary(baseline: dict[str, Any]) -> None:
                nonlocal send_boundary_crossed
                enriched = dict(baseline) if isinstance(baseline, dict) else {}
                unassigned = enriched.get("unassigned_counts")
                if isinstance(unassigned, dict) and "baseline_empty_order_count" not in enriched:
                    from bridges.wh6.confirm_parser import _ACTION_EXPECTATIONS

                    exp_dir, exp_offset = _ACTION_EXPECTATIONS.get(wh6_intent.action, ("", ""))
                    raw_sig = f"{wh6_intent.contract.strip().upper()}|{exp_dir}|{exp_offset}|{wh6_intent.lots}"
                    enriched["baseline_empty_order_count"] = max(0, int(unassigned.get(raw_sig, 0) or 0))
                if before_send_boundary is not None:
                    before_send_boundary(enriched)
                send_boundary_crossed = True
                self._watchdog.mark_operation_stage("WRITE_SEND")

            self._watchdog.mark_operation_start(f"submit_order:{intent.contract}", category="WRITE_PRE_SEND")
            was_timed_out = False
            try:
                res: WH6ExecutionResult = executor.submit_order(
                    wh6_intent,
                    before_send_boundary=_wrapped_before_send_boundary,
                    check_execution_allowed=check_execution_allowed,
                    client_order_id=intent.client_order_id or "",
                )
            except WH6SafetyError as exc:
                if getattr(exc, "send_possible", False) or send_boundary_crossed:
                    self._mark_send_uncertain(
                        f"越过发送边界后异常，已转入自动核对: {exc}",
                        action="SUBMIT_BOUNDARY_EXCEPTION",
                    )
                    raise BridgeError(
                        str(exc),
                        code="E_WH6_SEND_UNCERTAIN",
                        send_possible=True,
                    ) from exc
                code = "E_WH6_ACCOUNT_MISMATCH" if exc.code == "E_WH6_ACCOUNT_MISMATCH" else "E_WH6_PRE_SEND"
                raise BridgeError(str(exc), code=code, send_possible=False) from exc
            finally:
                was_timed_out = self._watchdog.mark_operation_end()

            status = self._map_execution_status(res)
            send_possible = bool(getattr(res, "send_possible", False)) or send_boundary_crossed
            if was_timed_out and send_possible and not getattr(res, "definitely_not_sent", False):
                self._mark_send_uncertain(
                    f"下单越界超时返回 ({intent.contract})，已转入 Core 自动核对",
                    action="OPERATION_TIMEOUT_RECONCILING",
                )
            elif status == OrderStatus.UNKNOWN and not getattr(res, "definitely_not_sent", False):
                self._mark_send_uncertain(
                    f"下单结果待确认 ({intent.contract}: {res.reason or 'UNKNOWN'})，已转入 Core 自动核对",
                    action="SUBMIT_UNKNOWN_RECONCILING",
                )

            order_id: str | None = None
            if res.reconciled_status and res.reconciled_status.startswith("ORDER:"):
                parts = res.reconciled_status.split(":", 2)
                if len(parts) == 3 and parts[2].strip():
                    order_id = parts[2].strip()
            raw_details: dict[str, Any] = {
                "dry_run": res.dry_run,
                "diagnostic_only": bool(res.dry_run),
                "dialog_texts": res.dialog_texts,
                "contract_readback": res.contract_readback,
                "reconciled_status": res.reconciled_status,
                "definitely_not_sent": bool(getattr(res, "definitely_not_sent", False)),
                "send_possible": send_possible,
                "baseline_order_ids": list(getattr(res, "baseline_order_ids", ()) or ()),
                "recovery_events": list(getattr(res, "diagnostic_events", ()) or ()),
            }
            if (res.reason or "").startswith("INTENT_EXPIRED:") and raw_details["definitely_not_sent"]:
                raw_details["error_code"] = "E_INTENT_EXPIRED"
            elif (
                not res.ok
                and status != OrderStatus.UNKNOWN
                and raw_details["definitely_not_sent"]
                and not send_possible
            ):
                raw_details["error_code"] = "E_WH6_PRE_SEND"
            if intent.offset != "OPEN":
                raw_details["close_routing_mode"] = "WH6_TERMINAL_DEFAULT"
            if was_timed_out:
                raw_details["timed_out_during_execution"] = True
            return ExecutionResult(
                ok=res.ok and status != OrderStatus.UNKNOWN,
                status=status,
                reason=res.reason,
                order_id=order_id,
                client_order_id=intent.client_order_id or None,
                contract=intent.contract,
                raw_details=raw_details,
            )

        prio = UiPriority.URGENT_CLOSE if intent.offset != "OPEN" else UiPriority.OPEN
        return self._actor.execute(
            prio,
            f"submit_order:{intent.contract}",
            _do_submit,
            category="WRITE_PRE_SEND",
            wait_timeout=max(35.0, float(self._recovery_config.operation_timeout_seconds) + 10.0),
            queue_timeout=self._lock_wait_timeout,
        )

    def cancel_order(
        self,
        order_id: str,
        *,
        before_cancel_boundary: Callable[[], None] | None = None,
        check_execution_allowed: Callable[[], tuple[bool, str]] | None = None,
    ) -> ExecutionResult:
        self._check_manual_auth_gate()

        def _do_cancel() -> ExecutionResult:
            self._check_manual_auth_gate()
            executor = self._ensure_connected()
            cancel_boundary_crossed = False

            def _wrapped_before_cancel_boundary() -> None:
                nonlocal cancel_boundary_crossed
                if before_cancel_boundary is not None:
                    before_cancel_boundary()
                cancel_boundary_crossed = True
                self._watchdog.mark_operation_stage("WRITE_SEND")

            self._watchdog.mark_operation_start(f"cancel_order:{order_id}", category="WRITE_PRE_SEND")
            was_timed_out = False
            try:
                res = executor.cancel_order(
                    order_id,
                    dry_run=self.dry_run,
                    before_cancel_boundary=_wrapped_before_cancel_boundary,
                    check_execution_allowed=check_execution_allowed,
                )
            except WH6SafetyError as exc:
                if getattr(exc, "send_possible", False) or cancel_boundary_crossed:
                    self._mark_send_uncertain(
                        f"撤单越过发送边界后异常，已转入自动核对 ({order_id}): {exc}",
                        action="CANCEL_BOUNDARY_EXCEPTION",
                    )
                    raise BridgeError(
                        str(exc),
                        code="E_WH6_SEND_UNCERTAIN",
                        send_possible=True,
                    ) from exc
                raise BridgeError(str(exc), code="E_WH6_PRE_SEND", send_possible=False) from exc
            finally:
                was_timed_out = self._watchdog.mark_operation_end()

            status, cancel_state = self._map_cancel_status(res)
            definitely_not_sent = bool(getattr(res, "definitely_not_sent", False))
            send_possible = bool(getattr(res, "send_possible", False)) or cancel_boundary_crossed
            if was_timed_out and send_possible and not definitely_not_sent:
                self._mark_send_uncertain(
                    f"撤单越界超时返回 ({order_id})，已转入 Core 自动核对",
                    action="OPERATION_TIMEOUT_RECONCILING",
                )
            elif (
                cancel_state == "UNKNOWN"
                and not definitely_not_sent
                and status not in {OrderStatus.CANCELED, OrderStatus.FILLED, OrderStatus.REJECTED, OrderStatus.DRY_RUN}
            ):
                self._mark_send_uncertain(
                    f"撤单结果待确认 ({order_id}: {res.reason or 'UNKNOWN'})，已转入 Core 自动核对",
                    action="CANCEL_UNKNOWN_RECONCILING",
                )

            raw_details: dict[str, Any] = {
                "dry_run": res.dry_run,
                "diagnostic_only": bool(res.dry_run),
                "dialog_texts": res.dialog_texts,
                "reconciled_status": res.reconciled_status,
                "filled_quantity": res.filled_quantity,
                "cancel_state": cancel_state,
                "definitely_not_sent": definitely_not_sent,
                "send_possible": send_possible,
            }
            if was_timed_out:
                raw_details["timed_out_during_execution"] = True
            return ExecutionResult(
                ok=(status == OrderStatus.CANCELED) or (res.dry_run and res.ok and status == OrderStatus.DRY_RUN),
                status=status,
                reason=res.reason,
                order_id=order_id,
                raw_details=raw_details,
            )

        return self._actor.execute(
            UiPriority.CANCEL,
            f"cancel_order:{order_id}",
            _do_cancel,
            category="WRITE_PRE_SEND",
            wait_timeout=max(35.0, float(self._recovery_config.operation_timeout_seconds) + 10.0),
            queue_timeout=self._lock_wait_timeout,
        )

    def get_watchlist(self) -> list[str]:
        self._acquire_ui_lock_bounded("get_watchlist")
        try:
            self._ensure_connected()
            return list(self._watchlist_cache)
        finally:
            self._ui_lock.release()

    def sync_watchlist(self, contracts: list[str]) -> WatchlistSyncResult:
        self._check_manual_auth_gate()
        self._acquire_ui_lock_bounded("sync_watchlist")
        try:
            self._check_manual_auth_gate()
            self._ensure_connected()
            self._watchdog.mark_operation_start("sync_watchlist", category="WRITE_PRE_SEND")
            try:
                res = sync_wh6_watchlist(
                    contracts,
                    to_wh6_code=self.to_wh6_contract,
                    pid=self.pid,
                )
            except WH6SafetyError as exc:
                raise BridgeError(str(exc), code="E_WH6_SAFETY") from exc
            finally:
                self._watchdog.mark_operation_end()
            for c in res.added:
                if c not in self._watchlist_cache:
                    self._watchlist_cache.append(c)
            return res
        finally:
            self._ui_lock.release()

    @staticmethod
    def _map_cancel_status(res: WH6ExecutionResult) -> tuple[OrderStatus, str]:
        """Distinguish DRY_RUN / CANCEL_REQUESTED / CANCELED / FILLED / NOT_SENT / UNKNOWN without assuming click == canceled."""
        if res.dry_run and res.ok:
            return OrderStatus.DRY_RUN, "DRY_RUN_VERIFIED"
        reason_upper = (res.reason or "").upper()
        if reason_upper.startswith("UNKNOWN"):
            return OrderStatus.UNKNOWN, "UNKNOWN"
        if res.reconciled_status:
            mapped = map_wh6_order_status(res.reconciled_status)
            if mapped == OrderStatus.CANCELED:
                return OrderStatus.CANCELED, "CANCELED"
            if mapped == OrderStatus.FILLED:
                return OrderStatus.FILLED, "FILLED"
            if mapped == OrderStatus.REJECTED:
                return OrderStatus.REJECTED, "REJECTED"
            if getattr(res, "definitely_not_sent", False):
                return mapped, "NOT_SENT"
            if res.reason == "CANCEL_REQUESTED":
                return mapped, "CANCEL_REQUESTED"
            return OrderStatus.UNKNOWN, "UNKNOWN"
        if reason_upper.startswith("FILLED"):
            return OrderStatus.FILLED, "FILLED"
        if reason_upper == "CANCEL_REQUESTED":
            return OrderStatus.UNKNOWN, "CANCEL_REQUESTED"
        if res.ok and reason_upper in {"CANCELED", "CANCEL_CONFIRMED_NO_DIALOG"}:
            return OrderStatus.CANCELED, "CANCELED"
        if getattr(res, "definitely_not_sent", False):
            return OrderStatus.REJECTED, "NOT_SENT"
        if reason_upper.startswith("CANCEL_REJECTED:"):
            return OrderStatus.REJECTED, "REJECTED"
        return OrderStatus.UNKNOWN, "UNKNOWN"

    @staticmethod
    def _map_execution_status(res: WH6ExecutionResult) -> OrderStatus:
        if res.dry_run:
            if res.ok:
                return OrderStatus.DRY_RUN
            if getattr(res, "definitely_not_sent", False):
                return OrderStatus.REJECTED
            return OrderStatus.UNKNOWN
        if res.reconciled_status:
            if res.reconciled_status.startswith("REJECTED:"):
                return OrderStatus.REJECTED
            if res.reconciled_status.startswith("UNKNOWN"):
                return OrderStatus.UNKNOWN
            if res.reconciled_status.startswith("ORDER:"):
                parts = res.reconciled_status.split(":", 2)
                raw_st = parts[1].strip() if len(parts) >= 2 else ""
                order_id = parts[2].strip() if len(parts) >= 3 else ""
                mapped = map_wh6_order_status(raw_st)
                if mapped == OrderStatus.REJECTED:
                    return OrderStatus.REJECTED
                if not order_id or mapped == OrderStatus.UNKNOWN:
                    return OrderStatus.UNKNOWN
                return mapped
            return map_wh6_order_status(res.reconciled_status)
        if not res.ok:
            if getattr(res, "definitely_not_sent", False):
                return OrderStatus.REJECTED
            reason = res.reason or ""
            if reason.startswith(("REJECTED:", "PRE_SEND_REJECTED:")):
                return OrderStatus.REJECTED
            return OrderStatus.UNKNOWN
        return OrderStatus.UNKNOWN
