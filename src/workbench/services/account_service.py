"""Account connection evaluation, bridge operations, and start-gate logic (zero Qt dependencies)."""

from __future__ import annotations

from typing import Any, Mapping, Sequence

from contracts import (
    AccountConnectionReport,
    AccountConnectionState,
    AccountSnapshot,
    BridgeError,
    BridgeStatus,
    LaunchableBridge,
    OrderIntent,
    TradingBridge,
    WatchlistBridge,
)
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
    funds_ok = True
    pos_ok = True
    ord_ok = True
    acct_win_open = True
    acct_win_min = False
    if snapshot is not None:
        funds_ok = snapshot.equity is not None or snapshot.available is not None
        pos_ok = snapshot.positions is not None
        ord_ok = snapshot.orders is not None
        acct_win_open = bool(snapshot.extra.get("account_window_open", True))
        acct_win_min = bool(snapshot.extra.get("account_window_minimized", False))
    if acct_win_min or not acct_win_open or not funds_ok or not pos_ok or not ord_ok:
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
            message=f"已连接用户账户 {acct_id}，但账户窗口或资金/持仓数据暂未就绪",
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
    """Decide whether strategy startup should proceed, ask confirmation, or be blocked."""
    if not report.account_connected or report.state == AccountConnectionState.UNHEALTHY:
        hint = (
            "\n\n请先点击右上角「一键启动终端」或手动登录交易账户，再点击「检测账户」确认连接。"
            if report.state in {AccountConnectionState.DISCONNECTED, AccountConnectionState.NOT_LOGGED_IN}
            else "\n\n请前往「日志与诊断 -> 连接诊断」排查账户连接状态后再启动。"
        )
        return StartGateDecision(
            action=StartGateAction.BLOCK,
            report=report,
            title="未连接到用户账户",
            message=(
                f"检测到当前未连接到可用用户交易账户，无法启动实单策略。\n\n"
                f"状态: {report.state.value}\n原因: {report.message}{hint}"
            ),
            log_line=f"[ERROR] 用户账户连接检测未通过 ({report.state.value})，已阻止启动策略: {report.message}",
            event_text=f"启动被拦截: {report.message}",
        )
    if report.state == AccountConnectionState.PARTIAL:
        return StartGateDecision(
            action=StartGateAction.CONFIRM_PARTIAL,
            report=report,
            title="用户账户尚未完全就绪",
            message=(
                f"已检测到用户账户 ({report.account_id or '--'})，但存在以下提醒：\n"
                f"{report.message}\n\n"
                "建议先在终端打开/还原“账户大窗口”以确保资金与持仓可读。\n"
                "是否仍继续启动策略？"
            ),
            log_line=f"[WARN] 用户账户已连接但尚未完全就绪: {report.message}",
            event_text=f"账户部分就绪: {report.message}",
        )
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
    log_line = f"[账户检测/{level}] {report.state.value}: {report.message}"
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
    ) -> TradingBridge:
        if self.custom_bridge:
            return self.bridge
        self.bridge.disconnect()
        self.bridge = create_bridge(bridge_name, dict(config), pid=pid, dry_run=False)
        return self.bridge

    def fetch_snapshot(self, *, timeout: float = 0.05) -> AccountRefreshOutcome:
        """Connect if needed, fetch AccountSnapshot, and evaluate user account connection."""
        try:
            if not self.bridge.get_status().connected:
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
        timeout: float = 0.05,
    ) -> AccountRefreshOutcome:
        """Actively verify whether the bridge is connected to a user trading account."""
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
                try_fn = getattr(self.bridge, "try_get_account", None)
                if callable(try_fn):
                    snap = try_fn(timeout=timeout)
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
            return ActionResult(
                ok=False,
                level=ActionLevel.WARN,
                title="启动终端失败",
                message=str(exc),
                log_line=f"[ERROR] 一键启动终端失败: {exc}",
            )
        return ActionResult(
            ok=True,
            level=ActionLevel.INFO,
            data=status,
            log_line=f"终端启动并登录成功: {status.bridge_name} | {status.message}",
        )

    def close_position(self, contract: str, direction: str, *, quantity: int = 1) -> ActionResult:
        side = "SELL" if direction == "LONG" else "BUY"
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
            event_text=f"手动平仓 {quantity} 手 ({direction}): {res.status.value}",
        )

    def cancel_order(self, order_id: str) -> ActionResult:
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
            event_text=f"手动撤单 {order_id}: {res.status.value}",
        )

    def ensure_wh6_account_window_if_applicable(self, *, timeout: float = 6.0) -> ActionResult | None:
        """Open WH6 account window when auto-starting against a live WH6 bridge."""
        if self.bridge.get_status().bridge_name != "wh6" or not getattr(self.bridge, "pid", None):
            return None
        try:
            from bridges.wh6.window import ensure_account_window

            ensure_account_window(self.bridge.pid, open_if_missing=True, timeout=timeout)
            return ActionResult(ok=True)
        except Exception as exc:
            return ActionResult(
                ok=False,
                level=ActionLevel.WARN,
                message=str(exc),
                log_line=f"[WARN] 自动打开账户大窗口失败: {exc}",
            )
