"""Account connection evaluation, bridge operations, and start-gate logic (zero Qt dependencies)."""

from __future__ import annotations

from pathlib import Path
from typing import Any, Mapping, Sequence

from contracts import (
    AccountConnectionReport,
    AccountConnectionState,
    AccountSnapshot,
    BridgeError,
    BridgeStatus,
    LaunchableBridge,
    OrderIntent,
    Side,
    TradingBridge,
    WatchlistBridge,
)
from workbench.error_catalog import translate_exception, translate_order_status
from workbench.reasons import format_account_state_label
from workbench.factory import create_bridge
from workbench.services.models import (
    AccountRefreshOutcome,
    ActionLevel,
    ActionResult,
    StartGateAction,
    StartGateDecision,
)


def evaluate_account_connection(
    bridge: TradingBridge,
    *,
    status: BridgeStatus | None = None,
    snapshot: AccountSnapshot | None = None,
    error: str | None = None,
) -> AccountConnectionReport:
    """Evaluate whether the active bridge is connected to a user trading account."""
    check_fn = getattr(bridge, "check_account_connection", None)
    if callable(check_fn):
        try:
            report = check_fn(snapshot=snapshot)
            if isinstance(report, AccountConnectionReport):
                if error and report.state == AccountConnectionState.CONNECTED:
                    return AccountConnectionReport(
                        state=AccountConnectionState.UNHEALTHY,
                        account_connected=False,
                        trading_ready=False,
                        account_id=report.account_id,
                        expected_account=report.expected_account,
                        process_running=report.process_running,
                        account_window_open=report.account_window_open,
                        account_window_minimized=report.account_window_minimized,
                        funds_readable=False,
                        positions_readable=False,
                        orders_readable=False,
                        message=error,
                        details={**report.details, "refresh_error": error},
                    )
                if error and error not in (report.message or ""):
                    merged_msg = f"{report.message} ({error})" if report.message else error
                    return AccountConnectionReport(
                        state=report.state,
                        account_connected=report.account_connected,
                        trading_ready=report.trading_ready,
                        account_id=report.account_id,
                        expected_account=report.expected_account,
                        process_running=report.process_running,
                        account_window_open=report.account_window_open,
                        account_window_minimized=report.account_window_minimized,
                        funds_readable=report.funds_readable,
                        positions_readable=report.positions_readable,
                        orders_readable=report.orders_readable,
                        message=merged_msg,
                        details={**report.details, "refresh_error": error},
                    )
                return report
        except Exception as exc:
            error = error or str(exc)

    st = status or bridge.get_status()
    acct_id = (st.account_id or "").strip() or None
    if error or not st.connected:
        return AccountConnectionReport(
            state=AccountConnectionState.DISCONNECTED,
            account_connected=False,
            trading_ready=False,
            account_id=None,
            process_running=False,
            message=error or st.message or "未连接到交易终端",
        )
    if not acct_id:
        return AccountConnectionReport(
            state=AccountConnectionState.NOT_LOGGED_IN,
            account_connected=False,
            trading_ready=False,
            account_id=None,
            process_running=True,
            message="终端已连接，但尚未检测到已登录的用户交易账户",
        )
    if not st.ready:
        return AccountConnectionReport(
            state=AccountConnectionState.UNHEALTHY,
            account_connected=bool(st.account_connected or acct_id),
            trading_ready=False,
            account_id=acct_id,
            process_running=True,
            message=st.message or "Bridge 当前未就绪",
        )
    funds_ok = False
    pos_ok = False
    ord_ok = False
    acct_win_open = True
    acct_win_min = False
    if snapshot is not None:
        funds_ok = snapshot.equity is not None and snapshot.available is not None and snapshot.risk_ratio is not None
        pos_ok = snapshot.positions is not None
        ord_ok = snapshot.orders is not None
        acct_win_open = bool(snapshot.extra.get("account_window_open", True))
        acct_win_min = bool(snapshot.extra.get("account_window_minimized", False))
    if snapshot is None or acct_win_min or not acct_win_open or not funds_ok or not pos_ok or not ord_ok:
        return AccountConnectionReport(
            state=AccountConnectionState.PARTIAL,
            account_connected=True,
            trading_ready=False,
            account_id=acct_id,
            process_running=True,
            account_window_open=acct_win_open,
            account_window_minimized=acct_win_min,
            funds_readable=funds_ok,
            positions_readable=pos_ok,
            orders_readable=ord_ok,
            message=(
                f"已连接用户账户 {acct_id}，但尚未取得实际资金/持仓/委托快照"
                if snapshot is None
                else f"已连接用户账户 {acct_id}，但账户窗口或资金/风险度/持仓/委托数据暂未完整就绪"
            ),
        )
    return AccountConnectionReport(
        state=AccountConnectionState.CONNECTED,
        account_connected=True,
        trading_ready=True,
        account_id=acct_id,
        process_running=True,
        account_window_open=acct_win_open,
        account_window_minimized=acct_win_min,
        funds_readable=funds_ok,
        positions_readable=pos_ok,
        orders_readable=ord_ok,
        message=f"已连接用户账户 {acct_id}",
    )


def evaluate_start_gate(report: AccountConnectionReport) -> StartGateDecision:
    """Decide whether strategy startup should proceed; decouple engine start from full-field snapshot readiness."""
    details = report.details or {}
    auth_blocked = bool(details.get("auth_blocked"))
    candidate_pids = details.get("candidate_pids") or []
    if report.state == AccountConnectionState.ACCOUNT_MISMATCH:
        state_cn = format_account_state_label(report.state.value)
        return StartGateDecision(
            action=StartGateAction.BLOCK,
            report=report,
            title="交易账号不匹配",
            message=(
                f"当前终端登录账号与配置账号不匹配，已阻止启动策略。\n\n"
                f"状态: {state_cn}\n原因: {report.message}\n\n"
                "请切换到预期模拟账户后再启动策略。"
            ),
            log_line=f"[ERROR] 交易账号不匹配（{state_cn}），已阻止启动策略: {report.message}",
            event_text=f"启动被拦截: {report.message}",
        )
    if report.state == AccountConnectionState.UNHEALTHY and (auth_blocked or len(candidate_pids) > 1):
        state_cn = format_account_state_label(report.state.value)
        return StartGateDecision(
            action=StartGateAction.BLOCK,
            report=report,
            title="需要人工认证或进程消歧",
            message=(
                f"检测到需要人工确认的身份/进程异常，暂不可启动策略。\n\n"
                f"状态: {state_cn}\n原因: {report.message}\n\n"
                "请先完成验证码/凭证认证或关闭多余终端进程后再启动。"
            ),
            log_line=f"[ERROR] 账户存在人工阻断（{state_cn}），已阻止启动策略: {report.message}",
            event_text=f"启动被拦截: {report.message}",
        )
    # DISCONNECTED / NOT_LOGGED_IN / PARTIAL / recoverable UNHEALTHY:
    # Allow strategy startup to enter automatic connection & recovery lifecycle.
    return StartGateDecision(action=StartGateAction.ALLOW, report=report)


def detect_account_state_transition(
    prev_state: AccountConnectionState | None,
    report: AccountConnectionReport,
    account_id_display: str,
) -> tuple[str | None, tuple[str, str] | None]:
    """Return (log_line, optional_event_tuple) when AccountConnectionState changes."""
    if prev_state == report.state:
        return None, None
    level = "INFO" if report.account_connected and report.trading_ready else "WARN"
    state_cn = format_account_state_label(report.state.value)
    log_line = f"[账户检测/{level}] {state_cn} ({report.state.value}): {report.message}"
    if (
        prev_state in {AccountConnectionState.CONNECTED, AccountConnectionState.PARTIAL}
        and not report.account_connected
    ):
        return log_line, ("账户", f"用户账户连接断开: {report.message}")
    if (
        prev_state is not None
        and prev_state not in {AccountConnectionState.CONNECTED, AccountConnectionState.PARTIAL}
        and report.account_connected
    ):
        return log_line, ("账户", f"已连接用户账户: {account_id_display}")
    return log_line, None


class AccountService:
    """Orchestrates bridge connection checks, account snapshots, and manual trading commands."""

    def __init__(self, bridge: TradingBridge, *, custom_bridge: bool = False) -> None:
        self.bridge = bridge
        self.custom_bridge = custom_bridge

    def switch_bridge(
        self,
        bridge_name: str,
        config: Mapping[str, Any],
        *,
        pid: int | None = None,
        base_dir: Path | None = None,
    ) -> TradingBridge:
        if self.custom_bridge:
            return self.bridge
        if self.bridge.disconnect() is False:
            raise BridgeError(
                "旧 Bridge 尚未完成安全断开（后台线程/锁仍占用），已拒绝切换 Bridge",
                code="E_BRIDGE_SWITCH_BLOCKED",
            )
        self.bridge = create_bridge(
            bridge_name,
            dict(config),
            pid=pid,
            dry_run=False,
            base_dir=base_dir,
            auto_relaunch_enabled=False,
        )
        return self.bridge

    def fetch_snapshot(self, *, timeout: float = 0.05, attempt_connect: bool = True) -> AccountRefreshOutcome:
        """Fetch AccountSnapshot (optionally attaching when disconnected) and evaluate connection."""
        try:
            status = self.bridge.get_status()
            if not status.connected:
                if not attempt_connect:
                    report = evaluate_account_connection(self.bridge, status=status)
                    return AccountRefreshOutcome(
                        ok=False,
                        status=status,
                        report=report,
                        snapshot=None,
                        error=report.message,
                    )
                self.bridge.connect()
            try_fn = getattr(self.bridge, "try_get_account", None)
            if callable(try_fn):
                snap = try_fn(timeout=timeout)
                if snap is None:
                    st = self.bridge.get_status()
                    rep = evaluate_account_connection(self.bridge, status=st)
                    return AccountRefreshOutcome(ok=True, status=st, report=rep, skipped=True)
            else:
                snap = self.bridge.get_account()
            status = self.bridge.get_status()
            report = evaluate_account_connection(self.bridge, status=status, snapshot=snap)
            return AccountRefreshOutcome(ok=True, status=status, report=report, snapshot=snap)
        except Exception as exc:
            err = str(exc)
            report = evaluate_account_connection(self.bridge, error=err)
            status = self.bridge.get_status()
            return AccountRefreshOutcome(ok=False, status=status, report=report, error=err)

    def check_account_connection(
        self,
        *,
        attempt_connect: bool = True,
        blocking: bool = True,
        timeout: float | None = None,
    ) -> AccountRefreshOutcome:
        """Actively verify whether the bridge is connected to a user trading account."""
        eff_timeout = (1.5 if blocking else 0.05) if timeout is None else timeout
        err_msg: str | None = None
        snap: AccountSnapshot | None = None
        if attempt_connect:
            try:
                if not self.bridge.get_status().connected:
                    self.bridge.connect()
            except Exception as exc:
                err_msg = str(exc)

        status = self.bridge.get_status()
        if blocking and err_msg is None and status.connected:
            try:
                trades_fn = getattr(self.bridge, "get_full_account_with_trades", None)
                try_fn = getattr(self.bridge, "try_get_account", None)
                if callable(trades_fn):
                    snap = trades_fn(force=False)
                elif callable(try_fn):
                    snap = try_fn(timeout=eff_timeout)
                else:
                    snap = self.bridge.get_account()
                status = self.bridge.get_status()
            except Exception as exc:
                err_msg = str(exc)
                status = self.bridge.get_status()

        report = evaluate_account_connection(
            self.bridge,
            status=status,
            snapshot=snap,
            error=err_msg,
        )
        ok = err_msg is None and status.connected
        return AccountRefreshOutcome(
            ok=ok,
            status=status,
            report=report,
            snapshot=snap,
            error=err_msg,
        )

    def sync_watchlist(self, contracts: Sequence[str]) -> ActionResult:
        if not isinstance(self.bridge, WatchlistBridge):
            return ActionResult(
                ok=False,
                level=ActionLevel.INFO,
                title="不支持",
                message="当前 Bridge 未实现自选同步接口",
            )
        try:
            if not self.bridge.get_status().connected:
                self.bridge.connect()
            res = self.bridge.sync_watchlist(list(contracts))
        except BridgeError as exc:
            return ActionResult(
                ok=False,
                level=ActionLevel.WARN,
                title="同步自选失败",
                message=str(exc),
                log_line=f"[ERROR] 同步自选失败: {exc}",
            )
        return ActionResult(
            ok=True,
            level=ActionLevel.INFO,
            data=res,
            log_line=f"自选同步完成: ok={res.ok} added={res.added} skipped={res.skipped} failed={res.failed}",
        )

    def launch_terminal(self) -> ActionResult:
        if not isinstance(self.bridge, LaunchableBridge):
            return ActionResult(
                ok=False,
                level=ActionLevel.INFO,
                title="不支持",
                message="当前 Bridge 未实现一键启动接口",
            )
        try:
            status = self.bridge.launch_and_login()
        except BridgeError as exc:
            msg = translate_exception(exc)
            return ActionResult(
                ok=False,
                level=ActionLevel.WARN,
                title="启动终端失败",
                message=msg,
                log_line=f"[ERROR] 一键启动终端失败: {msg}",
            )
        return ActionResult(
            ok=True,
            level=ActionLevel.INFO,
            data=status,
            log_line=f"终端启动并登录成功: {status.bridge_name} | {status.message}",
        )

    def close_position(
        self,
        contract: str,
        direction: str,
        *,
        quantity: int = 1,
        engine_running: bool = False,
    ) -> ActionResult:
        if engine_running:
            return ActionResult(
                ok=False,
                level=ActionLevel.WARN,
                title="已锁定手工操作",
                message="策略运行期间禁止通过工作台直接手工平仓，请先停止策略。",
                log_line="[WARN] 策略运行期间已拦截手工平仓操作，请先停止策略",
            )
        side: Side = "SELL" if direction == "LONG" else "BUY"
        try:
            res = self.bridge.submit_order(
                OrderIntent(
                    contract=contract,
                    side=side,
                    offset="CLOSE",
                    quantity=quantity,
                    price_type="OPPONENT",
                    client_order_id="manual-close",
                )
            )
        except BridgeError as exc:
            return ActionResult(
                ok=False,
                level=ActionLevel.WARN,
                title="Bridge 拦截",
                message=str(exc),
            )
        return ActionResult(
            ok=True,
            level=ActionLevel.INFO,
            data=res,
            log_line=f"手动平仓 [{contract} {direction}]: {res}",
            event_contract=contract,
            event_text=f"手动平仓 {quantity} 手（{direction}）: {translate_order_status(res.status)}",
        )

    def cancel_order(self, order_id: str, *, engine_running: bool = False) -> ActionResult:
        if engine_running:
            return ActionResult(
                ok=False,
                level=ActionLevel.WARN,
                title="已锁定手工操作",
                message="策略运行期间禁止通过工作台直接手工撤单，请先停止策略。",
                log_line="[WARN] 策略运行期间已拦截手工撤单操作，请先停止策略",
            )
        try:
            res = self.bridge.cancel_order(order_id)
        except BridgeError as exc:
            return ActionResult(
                ok=False,
                level=ActionLevel.WARN,
                title="Bridge 拦截",
                message=str(exc),
            )
        return ActionResult(
            ok=True,
            level=ActionLevel.INFO,
            data=res,
            log_line=f"手动撤单 [{order_id}]: {res}",
            event_contract="委托",
            event_text=f"手动撤单 {order_id}: {translate_order_status(res.status)}",
        )

    def reconcile_and_resume_pause(self, *, note: str = "人工核对完成") -> ActionResult:
        """Confirm actual account/order state and clear Bridge pause/reconcile isolation."""
        confirm_fn = getattr(self.bridge, "confirm_reconciled", None)
        reset_fn = getattr(self.bridge, "reset_recovery_pause", None)
        if not callable(reset_fn):
            return ActionResult(
                ok=False,
                level=ActionLevel.INFO,
                title="无需解除",
                message="当前 Bridge 不存在恢复暂停状态",
            )
        snap: AccountSnapshot | None = None
        try:
            if callable(confirm_fn):
                snap = confirm_fn(note=note)
            reset_fn()
        except BridgeError as exc:
            msg = translate_exception(exc)
            return ActionResult(
                ok=False,
                level=ActionLevel.WARN,
                title="解除暂停失败",
                message=msg,
                log_line=f"[WARN] 解除暂停失败: {msg}",
            )
        return ActionResult(
            ok=True,
            level=ActionLevel.INFO,
            data=snap,
            log_line=f"已完成人工核对并解除 Bridge 异常暂停 ({note})",
            event_contract="系统",
            event_text="已人工核对并解除 Bridge 异常暂停",
        )

    def ensure_wh6_account_window_if_applicable(self, *, timeout: float = 6.0) -> ActionResult | None:
        """Open WH6 account window when auto-starting against a live WH6 bridge."""
        pid = getattr(self.bridge, "pid", None)
        if self.bridge.get_status().bridge_name != "wh6" or not pid:
            return None
        try:
            from bridges.wh6.window import ensure_account_window

            ensure_account_window(pid, open_if_missing=True, timeout=timeout)
            return ActionResult(ok=True)
        except Exception as exc:
            return ActionResult(
                ok=False,
                level=ActionLevel.WARN,
                message=str(exc),
                log_line=f"[WARN] 自动打开账户大窗口失败: {exc}",
            )
