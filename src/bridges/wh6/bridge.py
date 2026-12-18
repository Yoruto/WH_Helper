"""WH6Bridge implementing contracts.TradingBridge on top of WH6 UIA/Win32 modules."""

from __future__ import annotations

from decimal import Decimal, InvalidOperation
import inspect
import json
from pathlib import Path
from typing import Any, Callable, Mapping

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
from bridges.wh6.recovery import RecoveryConfig, WH6RecoveryManager
from bridges.wh6.status import parse_row_filled_qty, parse_wh6_order_status
from bridges.wh6.watchdog import WH6Watchdog
from bridges.wh6.watchlist import sync_wh6_watchlist
from bridges.wh6.window import ensure_account_window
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
    resolve_app_path,
)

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
    raise BridgeError(f"Unsupported side/offset combination: {side}/{offset}", code="E_UNSUPPORTED_INTENT")


def _parse_side(raw: str | None) -> Side:
    text = (raw or "").strip()
    return "BUY" if "买" in text or text.upper() == "BUY" else "SELL"


def _parse_offset(raw: str | None) -> Offset:
    text = (raw or "").strip()
    if "平今" in text:
        return "CLOSE_TODAY"
    if "平昨" in text:
        return "CLOSE_YESTERDAY"
    if "平" in text:
        return "CLOSE"
    return "OPEN"


def normalize_wh6_positions(
    rows: list[dict[str, str]] | None,
    *,
    reverse_map: Mapping[str, str] | None = None,
) -> list[Position] | None:
    """Convert raw WH6 2410 position rows to normalized Position list."""
    if rows is None:
        return None
    rev = {k.upper(): v for k, v in (reverse_map or {}).items()}
    result: list[Position] = []
    for r in rows:
        raw_contract = (r.get("合约") or "").strip()
        if not raw_contract:
            continue
        contract = rev.get(raw_contract.upper(), raw_contract)
        raw_dir = (r.get("方向") or r.get("买卖") or "").strip()
        direction: PositionDirection = "LONG" if raw_dir in {"多", "买", "LONG"} else "SHORT"
        total_qty = _to_int(r.get("总仓") or r.get("持仓") or r.get("数量"), 0)
        today_qty = _to_int(r.get("今仓"), -1)
        yesterday_qty = _to_int(r.get("昨仓"), -1)
        if today_qty < 0 and yesterday_qty < 0:
            today_qty = total_qty
            yesterday_qty = 0
        elif today_qty < 0:
            today_qty = max(0, total_qty - yesterday_qty)
        elif yesterday_qty < 0:
            yesterday_qty = max(0, total_qty - today_qty)
        avg_price = _to_decimal(r.get("开仓均价") or r.get("持仓均价") or r.get("均价"))
        result.append(
            Position(
                contract=contract,
                direction=direction,
                today_qty=today_qty,
                yesterday_qty=yesterday_qty,
                total_qty=total_qty,
                avg_price=avg_price,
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
        contract = rev.get(raw_contract.upper(), raw_contract)
        qty = _to_int(r.get("委托量") or r.get("委托数量") or r.get("手数") or r.get("数量"), 0)
        parsed_filled = parse_row_filled_qty(r)
        filled = 0 if parsed_filled is None else parsed_filled
        raw_status = (r.get("状态") or "").strip()
        result.append(
            Order(
                order_id=order_id,
                contract=contract,
                side=_parse_side(r.get("买卖") or r.get("方向")),
                offset=_parse_offset(r.get("开平")),
                quantity=qty,
                filled_quantity=filled,
                status=map_wh6_order_status(raw_status),
                price=_to_decimal(r.get("委托价") or r.get("委托价格") or r.get("价格")),
                submitted_at=(r.get("时间") or r.get("委托时间") or None),
                raw_status=raw_status or None,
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
        contract = rev.get(raw_contract.upper(), raw_contract)
        price = _to_decimal(r.get("成交价格") or r.get("价格")) or Decimal("0")
        result.append(
            Trade(
                trade_id=(r.get("成交号") or r.get("成交编号") or f"wh6-trd-{idx}"),
                order_id=(r.get("合同号") or r.get("委托号") or ""),
                contract=contract,
                side=_parse_side(r.get("买卖") or r.get("方向")),
                offset=_parse_offset(r.get("开平")),
                quantity=_to_int(r.get("成交手数") or r.get("成交数量") or r.get("手数"), 0),
                price=price,
                traded_at=(r.get("成交时间") or r.get("时间") or None),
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
    ) -> None:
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
        self._watchlist_cache: list[str] = []
        self._ui_lock = WH6_UI_LOCK
        self._auto_start_watchdog = auto_start_watchdog
        self._recovery_config = (
            recovery_config
            if isinstance(recovery_config, RecoveryConfig)
            else RecoveryConfig.from_dict(recovery_config)
        )
        self._lock_wait_timeout = max(1.0, min(5.0, float(self._recovery_config.operation_timeout_seconds)))
        self._recovery = WH6RecoveryManager(
            config=self._recovery_config,
            exe_path=self.exe_path,
            credentials_file=self.credentials_file,
            pid=self.pid,
            verify_fn=self._verify_expected_process,
            on_process_rebound=self._bind_process,
            verify_account_fn=self._verify_recovered_account,
        )
        self._watchdog = WH6Watchdog(
            recovery=self._recovery,
            run_serialized=self.run_serialized,
            config=self._recovery_config,
            verify_fn=self._verify_expected_process,
            on_operation_timeout=self._handle_operation_timeout,
        )

    def refresh_contract_map(self, contract_map: Mapping[str, str]) -> None:
        """Refresh canonical <-> WH6 contract code maps dynamically."""
        with self._ui_lock if hasattr(self, "_ui_lock") else WH6_UI_LOCK:
            self._contract_map = {k.upper(): v for k, v in contract_map.items()}
            self._reverse_map = {v.upper(): k for k, v in contract_map.items()}

    def start_watchdog(self) -> None:
        self._watchdog.start()

    def stop_watchdog(self, timeout: float = 2.0) -> bool:
        return self._watchdog.stop(timeout=timeout)

    def confirm_reconciled(
        self,
        *,
        snapshot: AccountSnapshot | None = None,
        note: str = "",
    ) -> AccountSnapshot:
        """Explicitly confirm post-uncertainty account/order reconciliation before resuming."""
        snap = snapshot if snapshot is not None else self.get_account()
        if snap.positions is None or snap.orders is None:
            raise BridgeError(
                "账户持仓或委托表不可读，无法确认已协调完成",
                code="E_RECONCILE_UNREADABLE",
            )
        with self._ui_lock:
            self._recovery.state.reconcile_required = False
            self._recovery.state.in_flight_uncertain = False
            detail = f" ({note})" if note else ""
            self._recovery.state.record_alert(f"已确认账户/持仓/委托核对完成{detail}")
        return snap

    def reset_recovery_pause(self) -> None:
        if self._recovery.state.reconcile_required or self._recovery.state.in_flight_uncertain:
            raise BridgeError(
                "超时隔离或存在未确认委托，须先读取并显式确认协调完成，再解除暂停",
                code="E_RECONCILE_REQUIRED",
            )
        self._recovery.reset_pause()

    def get_watchdog_status(self) -> dict[str, Any]:
        st = self._recovery.state
        return {
            "enabled": self._recovery_config.enabled,
            "running": self._watchdog.is_running,
            "healthy": st.healthy,
            "paused": st.paused,
            "requires_manual": st.requires_manual,
            "reconcile_required": st.reconcile_required,
            "in_flight_uncertain": st.in_flight_uncertain,
            "paused_reason": st.paused_reason,
            "last_action": st.last_action,
            "last_error": st.last_error,
            "retry_count": st.retry_count,
            "alerts": list(st.alerts),
        }

    def run_serialized(self, fn, *args, timeout: float | None = None, **kwargs):
        """Execute any WH6 UI/Win32 operation through the single bridge serialization lock."""
        if timeout is None:
            with self._ui_lock:
                return fn(*args, **kwargs)
        if not self._ui_lock.acquire(timeout=timeout):
            raise TimeoutError(f"WH6 UI lock busy for >{timeout:.2f}s")
        try:
            return fn(*args, **kwargs)
        finally:
            self._ui_lock.release()

    def _verify_expected_process(self, pid: int | None = None) -> WH6ProcessInfo:
        return verify_simulation_process(pid, expected_account=self._resolve_expected_account())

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

    def _isolate_send_uncertain(
        self,
        reason: str,
        *,
        action: str = "SEND_UNCERTAIN_ISOLATED",
    ) -> None:
        """Consistently pause and require manual reconciliation after uncertain send/cancel boundaries."""
        st = self._recovery.state
        st.healthy = False
        st.paused = True
        st.requires_manual = True
        st.reconcile_required = True
        st.in_flight_uncertain = True
        st.paused_reason = reason
        st.last_error = reason
        st.last_action = action
        st.record_alert(reason)

    def _handle_operation_timeout(self, op_name: str, elapsed: float) -> str:
        """Isolate bridge when a UI operation hangs holding WH6_UI_LOCK so callers fail fast."""
        reason = f"WH6 操作超时隔离 ({op_name}, {elapsed:.1f}s)，已暂停新委托等待协调与恢复"
        self._isolate_send_uncertain(reason, action="OPERATION_TIMEOUT_ISOLATED")
        return "OPERATION_TIMEOUT_ISOLATED"

    def to_wh6_contract(self, contract: str) -> str:
        mapped = self._contract_map.get(contract.upper())
        if mapped:
            return mapped
        return contract.split(".", 1)[-1]

    def to_canonical_contract(self, wh6_contract: str) -> str:
        return self._reverse_map.get(wh6_contract.upper(), wh6_contract)

    def connect(self) -> BridgeStatus:
        with self._ui_lock:
            try:
                proc = verify_simulation_process(
                    self.pid,
                    expected_account=self._resolve_expected_account(),
                )
            except WH6SafetyError as exc:
                code = "E_WH6_ACCOUNT_MISMATCH" if "不匹配" in str(exc) else "E_WH6_SAFETY"
                raise BridgeError(str(exc), code=code) from exc
            self._bind_process(proc)
            if self._auto_start_watchdog and self._recovery_config.enabled:
                self._watchdog.start()
            return self.get_status()

    def launch_and_login(self) -> BridgeStatus:
        """Launch WH6 simulation terminal if not running and log in using local credentials."""
        with self._ui_lock:
            proc = launch_and_login_wh6(
                exe_path=self.exe_path,
                credentials_file=self.credentials_file,
                pid=self.pid,
            )
            self._bind_process(proc)
            if self._auto_start_watchdog and self._recovery_config.enabled:
                self._watchdog.start()
            return self.get_status()

    def disconnect(self, timeout: float = 2.0) -> bool:
        if not self._watchdog.stop(timeout=timeout):
            return False
        if not self._ui_lock.acquire(timeout=timeout):
            return False
        try:
            self._process = None
            self._executor = None
            self._last_account_report = None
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
            raw = json.loads(cred_path.read_text(encoding="utf-8"))
        except Exception:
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
        st = self._recovery.state

        # Mutate bound process/executor/account latch only under WH6_UI_LOCK (non-blocking bounded wait)
        if self._ui_lock.acquire(timeout=0.05):
            try:
                if not probe.process_running or not probe.account_logged_in:
                    if self._process is not None and (not probe.process_running or probe.pid in {None, self._process.pid}):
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
                snapshot.equity is not None
                and snapshot.available is not None
                and snapshot.risk_ratio is not None
            )
            positions_readable = snapshot.positions is not None
            orders_readable = snapshot.orders is not None
        else:
            funds_readable = (
                probe.equity is not None
                and probe.available is not None
                and probe.risk_ratio is not None
            )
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
            "reconcile_required": st.reconcile_required,
            "in_flight_uncertain": st.in_flight_uncertain,
            "bound_account": self._bound_account,
        }

        if st.paused:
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
            self.pid == self._process.pid
            and self._executor is not None
            and self._executor.pid == self._process.pid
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

    def _read_raw_account(self) -> WH6AccountSnapshot:
        try:
            snap = read_account_snapshot(
                self.pid,
                expected_account=self._resolve_expected_account(),
            )
        except WH6SafetyError as exc:
            self._process = None
            self._executor = None
            code = "E_WH6_ACCOUNT_MISMATCH" if "不匹配" in str(exc) else "E_WH6_SAFETY"
            raise BridgeError(str(exc), code=code) from exc
        if snap.process.masked_account and self._bound_account is None and not self._resolve_explicit_expected_account():
            self._bound_account = snap.process.masked_account
        self._process = snap.process
        return snap

    def try_get_account(self, *, timeout: float = 0.05) -> AccountSnapshot | None:
        """Non-blocking/bounded-wait account snapshot read for UI refresh timers."""
        if not self._ui_lock.acquire(timeout=timeout):
            return None
        try:
            return self.get_account()
        finally:
            self._ui_lock.release()

    def get_account(self) -> AccountSnapshot:
        self._acquire_ui_lock_bounded("get_account")
        try:
            self._watchdog.mark_operation_start("get_account")
            try:
                raw = self._read_raw_account()
            finally:
                self._watchdog.mark_operation_end()
            snap = AccountSnapshot(
                captured_at=raw.captured_at,
                equity=_to_decimal(raw.funds.get("equity")),
                available=_to_decimal(raw.funds.get("available")),
                risk_ratio=_to_decimal(raw.funds.get("risk_ratio")),
                current_contract=(
                    self.to_canonical_contract(raw.current_contract)
                    if raw.current_contract
                    else None
                ),
                positions=normalize_wh6_positions(raw.positions, reverse_map=self._reverse_map),
                orders=normalize_wh6_orders(raw.orders, reverse_map=self._reverse_map),
                trades=normalize_wh6_trades(raw.trades, reverse_map=self._reverse_map),
                extra={
                    "pid": raw.process.pid,
                    "wh6_version": raw.process.wh6_version,
                    "account_id": raw.process.masked_account,
                    "account_window_open": raw.account_hwnd is not None,
                    "account_window_minimized": raw.account_window_minimized,
                },
            )
            # Merely reading lists does NOT clear reconcile_required / in_flight_uncertain;
            # callers/operators must explicitly invoke confirm_reconciled() after verifying outcomes.
            return snap
        finally:
            self._ui_lock.release()

    def get_positions(self) -> list[Position]:
        return self.get_account().positions or []

    def get_orders(self) -> list[Order]:
        return self.get_account().orders or []

    def get_trades(self) -> list[Trade]:
        return self.get_account().trades or []

    def submit_order(
        self,
        intent: OrderIntent,
        *,
        before_send_boundary: Callable[[dict[str, Any]], None] | None = None,
        check_execution_allowed: Callable[[], tuple[bool, str]] | None = None,
    ) -> ExecutionResult:
        if self._recovery.state.paused:
            raise BridgeError(
                self._recovery.state.paused_reason or "WH6 处于异常暂停状态，请先排查后恢复",
                code="E_WH6_PAUSED",
            )
        self._acquire_ui_lock_bounded(f"submit_order:{intent.contract}")
        try:
            if self._recovery.state.paused:
                raise BridgeError(
                    self._recovery.state.paused_reason or "WH6 处于异常暂停状态，请先排查后恢复",
                    code="E_WH6_PAUSED",
                )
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
            self._watchdog.mark_operation_start(f"submit_order:{intent.contract}")
            was_timed_out = False
            try:
                sig = inspect.signature(executor.submit_order)
                kwargs: dict[str, Any] = {}
                if "before_send_boundary" in sig.parameters:
                    kwargs["before_send_boundary"] = before_send_boundary
                elif before_send_boundary is not None and not self.dry_run:
                    before_send_boundary({"known_ids": [], "unassigned_counts": {}})
                if "check_execution_allowed" in sig.parameters and check_execution_allowed is not None:
                    kwargs["check_execution_allowed"] = check_execution_allowed
                if "client_order_id" in sig.parameters and intent.client_order_id:
                    kwargs["client_order_id"] = intent.client_order_id
                res: WH6ExecutionResult = executor.submit_order(wh6_intent, **kwargs)
            except WH6SafetyError as exc:
                if getattr(exc, "send_possible", False):
                    self._isolate_send_uncertain(
                        f"越过发送边界后异常，须核对委托状态: {exc}",
                        action="SUBMIT_BOUNDARY_EXCEPTION",
                    )
                    raise BridgeError(
                        str(exc),
                        code="E_WH6_SEND_UNCERTAIN",
                        send_possible=True,
                    ) from exc
                code = "E_WH6_ACCOUNT_MISMATCH" if "不匹配" in str(exc) else "E_WH6_PRE_SEND"
                raise BridgeError(str(exc), code=code, send_possible=False) from exc
            finally:
                was_timed_out = self._watchdog.mark_operation_end()

            if was_timed_out:
                self._isolate_send_uncertain(
                    f"下单操作超时返回 ({intent.contract})，须人工核对委托状态",
                    action="OPERATION_TIMEOUT_ISOLATED",
                )

            status = self._map_execution_status(res)
            if status == OrderStatus.UNKNOWN:
                self._isolate_send_uncertain(
                    f"下单结果不确定 ({intent.contract}: {res.reason or 'UNKNOWN'})，已暂停新委托等待核对",
                    action="SUBMIT_UNKNOWN_ISOLATED",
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
                "send_possible": bool(getattr(res, "send_possible", False)),
                "baseline_order_ids": list(getattr(res, "baseline_order_ids", ()) or ()),
                "recovery_events": list(getattr(res, "diagnostic_events", ()) or ()),
            }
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
        finally:
            self._ui_lock.release()

    def cancel_order(
        self,
        order_id: str,
        *,
        before_cancel_boundary: Callable[[], None] | None = None,
        check_execution_allowed: Callable[[], tuple[bool, str]] | None = None,
    ) -> ExecutionResult:
        if self._recovery.state.paused:
            raise BridgeError(
                self._recovery.state.paused_reason or "WH6 处于异常暂停状态，请先排查后恢复",
                code="E_WH6_PAUSED",
            )
        self._acquire_ui_lock_bounded(f"cancel_order:{order_id}")
        try:
            if self._recovery.state.paused:
                raise BridgeError(
                    self._recovery.state.paused_reason or "WH6 处于异常暂停状态，请先排查后恢复",
                    code="E_WH6_PAUSED",
                )
            executor = self._ensure_connected()
            self._watchdog.mark_operation_start(f"cancel_order:{order_id}")
            was_timed_out = False
            try:
                sig = inspect.signature(executor.cancel_order)
                kwargs: dict[str, Any] = {"dry_run": self.dry_run}
                if "check_execution_allowed" in sig.parameters:
                    if check_execution_allowed is not None:
                        kwargs["check_execution_allowed"] = check_execution_allowed
                elif check_execution_allowed is not None:
                    allowed, deny_reason = check_execution_allowed()
                    if not allowed:
                        raise WH6SafetyError(f"INTENT_EXPIRED:{deny_reason}", send_possible=False)
                if "before_cancel_boundary" in sig.parameters:
                    if before_cancel_boundary is not None:
                        kwargs["before_cancel_boundary"] = before_cancel_boundary
                elif before_cancel_boundary is not None and not self.dry_run:
                    before_cancel_boundary()
                res = executor.cancel_order(order_id, **kwargs)
            except WH6SafetyError as exc:
                if getattr(exc, "send_possible", False):
                    self._isolate_send_uncertain(
                        f"撤单越过发送边界后异常，须核对委托状态 ({order_id}): {exc}",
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

            if was_timed_out:
                self._isolate_send_uncertain(
                    f"撤单操作超时返回 ({order_id})，须人工核对委托状态",
                    action="OPERATION_TIMEOUT_ISOLATED",
                )

            status, cancel_state = self._map_cancel_status(res)
            definitely_not_sent = bool(getattr(res, "definitely_not_sent", False))
            # FIX-R02: Truly uncertain cancel outcomes isolate consistently;
            # normal in-flight CANCEL_REQUESTED, explicit terminal states, and provably definitely_not_sent do NOT pause.
            if (
                cancel_state == "UNKNOWN"
                and not definitely_not_sent
                and status not in {OrderStatus.CANCELED, OrderStatus.FILLED, OrderStatus.REJECTED, OrderStatus.DRY_RUN}
            ):
                self._isolate_send_uncertain(
                    f"撤单结果不确定 ({order_id}: {res.reason or 'UNKNOWN'})，已暂停等待人工核对",
                    action="CANCEL_UNKNOWN_ISOLATED",
                )

            raw_details: dict[str, Any] = {
                "dry_run": res.dry_run,
                "diagnostic_only": bool(res.dry_run),
                "dialog_texts": res.dialog_texts,
                "reconciled_status": res.reconciled_status,
                "filled_quantity": res.filled_quantity,
                "cancel_state": cancel_state,
                "definitely_not_sent": definitely_not_sent,
                "send_possible": bool(getattr(res, "send_possible", False)),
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
        finally:
            self._ui_lock.release()

    def get_watchlist(self) -> list[str]:
        self._acquire_ui_lock_bounded("get_watchlist")
        try:
            self._ensure_connected()
            return list(self._watchlist_cache)
        finally:
            self._ui_lock.release()

    def sync_watchlist(self, contracts: list[str]) -> WatchlistSyncResult:
        if self._recovery.state.paused:
            raise BridgeError(
                self._recovery.state.paused_reason or "WH6 处于异常暂停状态，请先排查后恢复",
                code="E_WH6_PAUSED",
            )
        self._acquire_ui_lock_bounded("sync_watchlist")
        try:
            if self._recovery.state.paused:
                raise BridgeError(
                    self._recovery.state.paused_reason or "WH6 处于异常暂停状态，请先排查后恢复",
                    code="E_WH6_PAUSED",
                )
            self._ensure_connected()
            self._watchdog.mark_operation_start("sync_watchlist")
            was_timed_out = False
            try:
                res = sync_wh6_watchlist(
                    contracts,
                    to_wh6_code=self.to_wh6_contract,
                    pid=self.pid,
                )
            except WH6SafetyError as exc:
                raise BridgeError(str(exc), code="E_WH6_SAFETY") from exc
            finally:
                was_timed_out = self._watchdog.mark_operation_end()
            if was_timed_out:
                self._isolate_send_uncertain(
                    "同步自选合约操作超时返回，已暂停等待确认",
                    action="OPERATION_TIMEOUT_ISOLATED",
                )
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
