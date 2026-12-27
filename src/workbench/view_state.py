"""Pure-Python view-state projections for WH_Helper Workbench (zero Qt dependencies)."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation
import json
from typing import Any, Mapping, Sequence

from contracts import (
    AccountConnectionReport,
    AccountConnectionState,
    AccountSnapshot,
    BridgeStatus,
)
from strategy_core.runtime import resolve_contract_id
from strategy_core.scheduling import TradingCalendar, resolve_session_window
from workbench.error_catalog import (
    translate_feed_state,
    translate_offset,
    translate_order_status,
    translate_side,
)
from workbench.reasons import (
    format_account_state_label,
    format_reason_text,
    format_recovery_detail,
    format_warning_text,
    status_badge_for_decision,
)

_BEIJING = timezone(timedelta(hours=8))

ACCOUNT_STATE_LABELS: dict[AccountConnectionState, str] = {
    AccountConnectionState.CONNECTED: "已连接 (CONNECTED)",
    AccountConnectionState.PARTIAL: "部分就绪 (PARTIAL)",
    AccountConnectionState.NOT_LOGGED_IN: "未登录账户 (NOT_LOGGED_IN)",
    AccountConnectionState.ACCOUNT_MISMATCH: "账号不匹配 (ACCOUNT_MISMATCH)",
    AccountConnectionState.DISCONNECTED: "未连接 (DISCONNECTED)",
    AccountConnectionState.UNHEALTHY: "连接异常 (UNHEALTHY)",
}


def fmt_price(val: Any) -> str:
    """Format a price or decimal value compactly for UI display."""
    if val is None or val == "":
        return "--"
    try:
        dec = Decimal(str(val))
        return format(dec.normalize(), "f") if dec != 0 else "0"
    except (InvalidOperation, ValueError):
        return str(val)


def compute_symbol_metrics(spec: Mapping[str, Any]) -> tuple[str, str]:
    """Return (geometry_limit_text, risk_summary_text) for display in UI."""
    try:
        open_off = Decimal(str(spec.get("open_offset", "0")))
        stop_off = Decimal(str(spec.get("stop_offset", "0")))
        profit_off = Decimal(str(spec.get("profit_offset", "0")))
        mult = Decimal(str(spec.get("multiplier", "1")))
        vol = int(spec.get("order_volume", 1) or 1)
    except (InvalidOperation, ValueError, TypeError):
        return "--", "参数格式无效"

    geom = 2 * open_off - stop_off
    loss_yuan = stop_off * mult * vol
    profit_yuan = profit_off * mult * vol
    geom_text = f"{geom.normalize():f}" if geom > 0 else "--"
    summary = (
        f"几何上限(2O-S)={geom_text} | 单次止损={loss_yuan:,.1f}元 | "
        f"单次止盈={profit_yuan:,.1f}元 | 80%保护激活=+{(profit_off * Decimal('0.8')).normalize():f}"
    )
    return geom_text, summary


def fmt_focus(last_val: Any, triggers: Mapping[str, str], spec: Mapping[str, Any]) -> str:
    """Format trigger focus cell text showing nearest long/short trigger line and distance."""
    long_line = triggers.get("LONG")
    short_line = triggers.get("SHORT")
    if not long_line or not short_line:
        return (
            f"开±{spec.get('open_offset', '--')} / "
            f"止{spec.get('stop_offset', '--')} / "
            f"盈{spec.get('profit_offset', '--')}"
        )
    try:
        if last_val is not None:
            last_d = Decimal(str(last_val))
            l_d = Decimal(long_line)
            s_d = Decimal(short_line)
            dist_l = l_d - last_d
            dist_s = last_d - s_d
            if abs(dist_l) <= abs(dist_s):
                return f"多 {fmt_price(l_d)} (差 {dist_l:+g})"
            return f"空 {fmt_price(s_d)} (差 {dist_s:+g})"
    except (InvalidOperation, ValueError):
        pass
    return f"多 {fmt_price(long_line)} / 空 {fmt_price(short_line)}"


def _format_quote_time(raw: Any) -> str:
    """Format ISO UTC quote timestamp into Beijing wall clock, or '未知' if absent/invalid."""
    text = str(raw or "").strip()
    if not text:
        return "未知"
    try:
        dt = datetime.fromisoformat(text.replace("Z", "+00:00"))
        if dt.tzinfo is not None:
            dt = dt.astimezone(_BEIJING)
        return dt.strftime("%H:%M:%S")
    except ValueError:
        return text


def _compute_position_levels(position: Mapping[str, Any]) -> tuple[str | None, str | None]:
    """Compute theoretical stop-loss and take-profit price levels for an open position."""
    try:
        theory_d = Decimal(str(position["theory"]))
        stop_d = Decimal(str(position["stop"]))
        profit_d = Decimal(str(position["profit"]))
        if position.get("direction") == "LONG":
            stop_px = fmt_price(theory_d - stop_d)
            profit_px = fmt_price(theory_d + profit_d)
        else:
            stop_px = fmt_price(theory_d + stop_d)
            profit_px = fmt_price(theory_d - profit_d)
        return stop_px, profit_px
    except (InvalidOperation, ValueError, KeyError):
        return None, None


@dataclass(frozen=True)
class AccountBannerState:
    pill_text: str
    conn_state: str
    status_text: str
    dot_state: str
    tooltip: str
    should_reset_funds: bool
    account_id_display: str


def derive_account_banner(
    report: AccountConnectionReport,
    bridge_name: str,
    fallback_account_id: str | None = None,
) -> AccountBannerState:
    """Derive top-bar account button & status pill display state from an AccountConnectionReport."""
    bridge_tag = bridge_name.upper()
    acct_id = report.account_id or fallback_account_id or "--"

    if report.state == AccountConnectionState.CONNECTED:
        conn_state = "ok"
        dot_state = "ok"
        pill_text = f"{bridge_tag} · {acct_id}"
        status_text = f"账户已连接: {acct_id} (资金/账户窗就绪)"
    elif report.state == AccountConnectionState.PARTIAL:
        conn_state = "warn"
        dot_state = "warn"
        pill_text = f"未就绪 · {acct_id}"
        status_text = f"账户未就绪: {report.message}"
    elif report.state == AccountConnectionState.NOT_LOGGED_IN:
        conn_state = "error"
        dot_state = "error"
        pill_text = f"{bridge_tag} · 未登录账户"
        status_text = f"未登录账户: {report.message}"
    elif report.state == AccountConnectionState.ACCOUNT_MISMATCH:
        conn_state = "error"
        dot_state = "error"
        pill_text = f"账号不匹配 · {acct_id}"
        status_text = f"账号不匹配: {report.message}"
    elif report.state == AccountConnectionState.UNHEALTHY:
        conn_state = "error"
        dot_state = "error"
        pill_text = f"{bridge_tag} · 账户异常"
        status_text = f"账户异常: {report.message}"
    else:
        conn_state = "error"
        dot_state = "error"
        pill_text = f"{bridge_tag} · 未连接账户"
        status_text = f"账户未连接: {report.message}"

    return AccountBannerState(
        pill_text=pill_text,
        conn_state=conn_state,
        status_text=status_text,
        dot_state=dot_state,
        tooltip=report.message or pill_text,
        should_reset_funds=not report.account_connected,
        account_id_display=acct_id,
    )


@dataclass(frozen=True)
class BridgeBannerState:
    text: str
    tooltip: str
    dot_state: str


def derive_bridge_banner(
    status: BridgeStatus,
    *,
    snapshot: AccountSnapshot | None = None,
    error: str | None = None,
) -> BridgeBannerState:
    """Derive top-bar bridge connection pill display state."""
    if error is not None:
        text = f"终端: {status.bridge_name.upper()} 未连接"
        return BridgeBannerState(text=text, tooltip=f"{text} ({error})", dot_state="error")
    focus = snapshot.current_contract if snapshot is not None else None
    text = f"终端: 已连接 | 焦点合约={focus or '--'}"
    return BridgeBannerState(
        text=text,
        tooltip=status.message or text,
        dot_state="ok" if status.ready else "warn",
    )


@dataclass(frozen=True)
class FeedBannerState:
    text: str
    dot_state: str


def derive_feed_banner(feed_status: Mapping[str, Any]) -> FeedBannerState:
    """Derive top-bar market feed status pill display state."""
    state = str(feed_status.get("state", "UNKNOWN"))
    recv = (feed_status.get("mailbox") or {}).get("received_count", 0)
    dot_state = (
        "ok" if state in {"CONNECTED", "SUBSCRIBED", "RUNNING", "READY"} else ("idle" if state == "STOPPED" else "warn")
    )
    state_cn = translate_feed_state(state)
    return FeedBannerState(text=f"行情: {state_cn} ({recv} 笔)", dot_state=dot_state)


@dataclass(frozen=True)
class FundsStripState:
    funds_text: str
    margin_text: str


@dataclass(frozen=True)
class AlertBannerState:
    """Top-level simplified runtime status strip (NORMAL / RECOVERING / DEGRADED / MANUAL_REQUIRED)."""

    visible: bool
    level: str  # "error" | "warn"
    text: str
    tooltip: str = ""
    runtime_state: str = "NORMAL"  # "NORMAL" | "RECOVERING" | "DEGRADED" | "MANUAL_REQUIRED"
    can_resume_pause: bool = False
    can_reconcile_now: bool = False
    can_clear_unknown_orders: bool = False
    unknown_contracts: tuple[str, ...] = ()


def _is_contract_market_closed(
    contract_id: str,
    latest_events: Mapping[str, Mapping[str, Any]] | None,
    now: datetime | None,
) -> bool:
    """Return True when the contract appears closed or in a trading break."""
    ev = (latest_events or {}).get(contract_id)
    if isinstance(ev, Mapping):
        decision = (ev.get("outcome") or {}).get("decision") if isinstance(ev.get("outcome"), Mapping) else None
        if isinstance(decision, Mapping) and str(decision.get("reason") or "") in {"OUTSIDE_SESSION", "TRADING_BREAK"}:
            return True
    try:
        ref = now or datetime.now().astimezone()
        win = resolve_session_window(contract_id, ref)
        if win.is_break:
            return True
        open_dt = datetime.fromisoformat(win.session_open)
        close_dt = datetime.fromisoformat(win.session_close)
        if not (open_dt <= ref < close_dt):
            return True
    except Exception:
        return False
    return False


def derive_alert_banner(
    *,
    status: BridgeStatus,
    report: AccountConnectionReport | None = None,
    snapshot: AccountSnapshot | None = None,
    warnings_by_contract: Mapping[str, Sequence[str]] | None = None,
    saved_states: Mapping[str, Mapping[str, Any]] | None = None,
    latest_events: Mapping[str, Mapping[str, Any]] | None = None,
    engine_running: bool = False,
    now: datetime | None = None,
) -> AlertBannerState:
    """Derive 4-state user-facing runtime banner (zero Qt dependencies)."""
    wd = (status.details or {}).get("watchdog") or {}
    paused = bool(wd.get("paused"))
    requires_manual = bool(wd.get("requires_manual"))
    auth_blocked = bool(wd.get("auth_blocked"))
    auto_recovering = bool(wd.get("auto_recovering"))
    snapshot_pending = bool(wd.get("snapshot_pending"))
    read_degraded = bool(wd.get("read_degraded"))
    reconcile_req = bool(wd.get("reconcile_required"))
    in_flight_unc = bool(wd.get("in_flight_uncertain"))
    paused_reason = str(wd.get("paused_reason") or "").strip()

    # 1. MANUAL_REQUIRED: only true auth/account/captcha/manual-pause blockers
    if report is not None and report.state == AccountConnectionState.ACCOUNT_MISMATCH:
        return AlertBannerState(
            visible=True,
            level="error",
            runtime_state="MANUAL_REQUIRED",
            text=f"需要人工介入（账号不匹配）：{report.message}",
            tooltip=report.message,
            can_resume_pause=True,
            can_reconcile_now=False,
        )

    if auth_blocked or (paused and requires_manual):
        detail = paused_reason or str(wd.get("last_error") or "需要人工认证或确认终端状态")
        return AlertBannerState(
            visible=True,
            level="error",
            runtime_state="MANUAL_REQUIRED",
            text=f"需要人工介入：{detail}",
            tooltip=detail,
            can_resume_pause=True,
            can_reconcile_now=False,
        )

    # Collect UNKNOWN / uncertain pending orders and reconciliation warnings across contracts
    unknown_contracts: list[str] = []
    untracked_warnings: list[str] = []
    tracked_open_pos = 0
    tracked_pending = 0

    all_cids: set[str] = set()
    if saved_states:
        all_cids.update(saved_states.keys())
    if latest_events:
        all_cids.update(latest_events.keys())

    for cid in sorted(all_cids):
        ev = (latest_events or {}).get(cid)
        st = (ev.get("strategy_state") if isinstance(ev, Mapping) else None) or (saved_states or {}).get(cid) or {}
        if st.get("position") is not None:
            tracked_open_pos += 1
        pending = st.get("pending_order")
        if isinstance(pending, Mapping):
            tracked_pending += 1
            if (
                str(pending.get("status") or "").upper() == "UNKNOWN"
                or str(pending.get("send_state") or "").upper() in {"SEND_POSSIBLE", "UNKNOWN"}
                or str(pending.get("cancel_status") or "").upper() in {"SEND_POSSIBLE", "UNKNOWN"}
            ):
                unknown_contracts.append(cid)

    warning_texts: list[str] = []
    warning_tips: list[str] = []
    for cid, warns in (warnings_by_contract or {}).items():
        market_closed: bool | None = None
        for w in warns:
            if w.startswith(
                (
                    "UNTRACKED_POS:",
                    "PENDING_AMBIGUOUS:",
                    "PENDING_UNCONFIRMED:",
                    "PENDING_UNKNOWN:",
                    "STATE_PERSIST_FAILED:",
                )
            ):
                if market_closed is None and w.startswith("UNTRACKED_POS:"):
                    market_closed = _is_contract_market_closed(cid, latest_events, now)
                disp, tip = format_warning_text(cid, w, is_market_closed=bool(market_closed))
                warning_texts.append(disp)
                warning_tips.append(tip)

    # 2. DEGRADED (部分功能受限): localized UNKNOWN pending, blocking unknown popup, or untracked warnings
    if unknown_contracts:
        joined = ", ".join(unknown_contracts)
        tooltip_lines = [f"[W104] 待自动核对合约: {joined}（系统正在自动同步核对，无需人工操作）"]
        if warning_tips:
            tooltip_lines.extend(warning_tips[:6])
        return AlertBannerState(
            visible=True,
            level="warn",
            runtime_state="DEGRADED",
            text=f"部分功能受限：[W104] {joined} 有委托待确认，系统正在自动核对（其他合规合约继续运行）",
            tooltip="\n".join(tooltip_lines),
            can_resume_pause=False,
            can_reconcile_now=not engine_running and tracked_pending > 0,
            can_clear_unknown_orders=False,
            unknown_contracts=tuple(unknown_contracts),
        )

    last_action = str(wd.get("last_action") or "").strip()
    if last_action in {"UNKNOWN_POPUP_OBSERVED", "UNEXPECTED_CONFIRM_OBSERVED"}:
        raw_detail = str(wd.get("last_error") or last_action)
        detail = format_recovery_detail(raw_detail)
        return AlertBannerState(
            visible=True,
            level="warn",
            runtime_state="DEGRADED",
            text=f"下单受阻（终端弹窗）：{detail}，请到文华终端检查并关闭弹窗（关闭后自动恢复）",
            tooltip=f"{detail} | 原始状态：{raw_detail}" if raw_detail != detail else detail,
            can_resume_pause=False,
            can_reconcile_now=False,
        )

    if warning_texts:
        joined = "；".join(warning_texts[:3])
        if len(warning_texts) > 3:
            joined += f"（另有 {len(warning_texts) - 3} 条，悬停查看）"
        return AlertBannerState(
            visible=True,
            level="warn",
            runtime_state="DEGRADED",
            text=f"部分功能受限：{joined}",
            tooltip="\n".join(warning_tips),
            can_resume_pause=False,
            can_reconcile_now=False,
        )

    # 3. RECOVERING (自动恢复中): transient reconnect, snapshot pending, read timeout, or Core reconciling
    if auto_recovering or snapshot_pending or read_degraded or reconcile_req or in_flight_unc:
        raw_detail = str(wd.get("last_error") or wd.get("last_action") or "")
        detail = format_recovery_detail(raw_detail)
        return AlertBannerState(
            visible=True,
            level="warn",
            runtime_state="RECOVERING",
            text=f"自动恢复中：{detail}（无需人工操作，恢复后自动清除）",
            tooltip=f"{detail} | 原始状态：{raw_detail}" if raw_detail and raw_detail != detail else detail,
            can_resume_pause=False,
            can_reconcile_now=False,
        )

    if report is not None and not report.trading_ready and engine_running:
        state_cn = format_account_state_label(report.state.value)
        return AlertBannerState(
            visible=True,
            level="warn",
            runtime_state="RECOVERING",
            text=f"自动恢复中（{state_cn}）：{report.message}",
            tooltip=f"{state_cn} ({report.state.value}): {report.message}",
            can_resume_pause=False,
            can_reconcile_now=False,
        )

    # 4. NORMAL (with stopped-engine protection reminder when positions/pending exist)
    real_pos_count = sum(1 for p in (snapshot.positions or []) if p.total_qty > 0) if snapshot is not None else 0
    if not engine_running and (real_pos_count > 0 or tracked_open_pos > 0 or tracked_pending > 0):
        pos_cnt = max(real_pos_count, tracked_open_pos)
        return AlertBannerState(
            visible=True,
            level="warn",
            runtime_state="NORMAL",
            text=(
                f"策略已停止（当前无自动止损/止盈保护）：仍有 {pos_cnt} 个持仓 / {tracked_pending} 笔待确认委托，"
                "请确认是否手动管理或重新启动策略"
            ),
            tooltip="策略停止状态下不会自动执行止损、止盈或收盘强平",
            can_resume_pause=False,
            can_reconcile_now=tracked_pending > 0,
        )

    return AlertBannerState(
        visible=False,
        level="warn",
        runtime_state="NORMAL",
        text="",
        tooltip="",
        can_resume_pause=False,
        can_reconcile_now=False,
    )


DISCONNECTED_FUNDS_STRIP = FundsStripState(
    funds_text="权益: -- | 可用: -- | 风险度: --",
    margin_text="保证金: -- | 冻结: --",
)


def derive_funds_strip(snapshot: AccountSnapshot | None) -> FundsStripState:
    """Derive funds & margin summary strip text from an AccountSnapshot."""
    if snapshot is None:
        return DISCONNECTED_FUNDS_STRIP
    margin_text = (
        f"保证金: {snapshot.margin if snapshot.margin is not None else '--'}   "
        f"冻结: {snapshot.frozen_margin if snapshot.frozen_margin is not None else '--'}"
    )
    extra = snapshot.extra if isinstance(snapshot.extra, dict) else {}
    pnl_summary = extra.get("broker_pnl_summary") or extra.get("last_broker_pnl_summary")
    if (
        isinstance(pnl_summary, Mapping)
        and pnl_summary.get("available")
        and int(pnl_summary.get("trade_count") or 0) > 0
    ):
        pnl_val = pnl_summary.get("close_profit_by_trade")
        comm_val = pnl_summary.get("commission")
        margin_text += (
            f"   |   平盈: {pnl_val if pnl_val is not None else '--'}   "
            f"手续费: {comm_val if comm_val is not None else '--'}"
        )
    return FundsStripState(
        funds_text=(
            f"权益: {snapshot.equity if snapshot.equity is not None else '--'}   "
            f"可用: {snapshot.available if snapshot.available is not None else '--'}   "
            f"风险度: {snapshot.risk_ratio if snapshot.risk_ratio is not None else '--'}"
        ),
        margin_text=margin_text,
    )


@dataclass(frozen=True)
class SymbolRowView:
    contract_id: str
    cells: tuple[str, str, str, str, str, str]


@dataclass(frozen=True)
class ConfigSymbolRowView:
    contract_id: str
    cells: tuple[str, str, str, str, str, str, str, str, str, str, str]


@dataclass(frozen=True)
class SymbolsTableProjection:
    main_rows: tuple[SymbolRowView, ...]
    config_rows: tuple[ConfigSymbolRowView, ...]
    row_by_contract: dict[str, int]
    enabled_count: int
    total_count: int
    summary_text: str


def _format_pos_qty(pos: Mapping[str, Any]) -> str:
    """Format position quantity using actual_qty (fallback owned/target_max_qty), surfacing cap drift."""
    actual = (
        int(pos["actual_qty"])
        if pos.get("actual_qty") is not None
        else int(pos.get("owned", pos.get("target_max_qty", 0)) or 0)
    )
    if pos.get("target_max_qty") is not None:
        cap = int(pos["target_max_qty"])
        if cap != actual:
            return f"{actual}/{cap}"
    return str(actual)


def derive_symbol_row_update(
    spec: Mapping[str, Any],
    ev: Mapping[str, Any],
    *,
    engine_running: bool,
) -> tuple[str, str, str, str]:
    """Derive (last_text, focus_text, pos_text, badge_text) for a single tick event update."""
    reason = ev["outcome"]["decision"].get("reason", "")
    st = ev.get("strategy_state") or {}
    pos = st.get("position")
    pending = st.get("pending_order")
    triggers = ev.get("trigger_prices") or {}
    last_val = ev.get("last")

    badge_text, _ = status_badge_for_decision(
        enabled=bool(spec.get("enabled", True)),
        engine_running=engine_running,
        reason=reason,
        has_position=pos is not None,
        has_pending=pending is not None,
        day_stop=bool(st.get("day_stop")),
        protected=bool(pos and pos.get("protected")),
    )
    pos_text = f"{'多' if pos.get('direction') == 'LONG' else '空'} {_format_pos_qty(pos)}" if pos else "0"
    return (
        fmt_price(last_val),
        fmt_focus(last_val, triggers, spec),
        pos_text,
        badge_text,
    )


def derive_symbols_tables(
    symbols: Sequence[Mapping[str, Any]],
    latest_events: Mapping[str, Mapping[str, Any]],
    saved_states: Mapping[str, Mapping[str, Any]],
    *,
    engine_running: bool,
) -> SymbolsTableProjection:
    """Derive both the main monitoring table and the strategy config symbol table."""
    main_rows: list[SymbolRowView] = []
    config_rows: list[ConfigSymbolRowView] = []
    row_by_contract: dict[str, int] = {}
    enabled_count = 0

    for row, s in enumerate(symbols):
        cid = resolve_contract_id(dict(s))
        row_by_contract[cid] = row
        enabled = bool(s.get("enabled", True))
        if enabled:
            enabled_count += 1
        wh6_code = str(s.get("wh6_code") or cid.split(".", 1)[-1])
        ev = latest_events.get(cid)
        st = (ev.get("strategy_state") if ev else None) or saved_states.get(cid) or {}
        pos = st.get("position")
        pending = st.get("pending_order")
        day_stop = bool(st.get("day_stop"))
        reason = ev["outcome"]["decision"].get("reason") if ev else None
        triggers = ev.get("trigger_prices", {}) if ev else {}
        last_val = ev.get("last") if ev else None

        badge_text, _ = status_badge_for_decision(
            enabled=enabled,
            engine_running=engine_running,
            reason=reason,
            has_position=pos is not None,
            has_pending=pending is not None,
            day_stop=day_stop,
            protected=bool(pos and pos.get("protected")),
        )
        if pos:
            side_cn = "多" if pos.get("direction") == "LONG" else "空"
            pos_text = f"{side_cn} {_format_pos_qty(pos)}"
        else:
            pos_text = "0"

        name = str(s.get("name", ""))
        title_text = f"{cid}  {name}" if name else cid
        if not enabled:
            title_text = f"{title_text} [停用]"

        vol = s.get("order_volume", 1)
        vol_text = "自动" if int(vol or 0) == 0 else f"{vol}手"
        off_text = f"{vol_text} | {s['open_offset']}/{s['stop_offset']}/{s['profit_offset']}"
        focus_text = fmt_focus(last_val, triggers, s)

        main_rows.append(
            SymbolRowView(
                contract_id=cid,
                cells=(title_text, fmt_price(last_val), focus_text, pos_text, badge_text, off_text),
            )
        )

        geom_text, _ = compute_symbol_metrics(s)
        code_new = str(s.get("code_new") or "").strip() or "—"
        config_rows.append(
            ConfigSymbolRowView(
                contract_id=cid,
                cells=(
                    name,
                    cid,
                    wh6_code,
                    code_new,
                    "启用" if enabled else "停用",
                    vol_text,
                    str(s["open_offset"]),
                    str(s["stop_offset"]),
                    str(s["profit_offset"]),
                    geom_text,
                    str(s.get("half_close_ratio", "0.4")),
                ),
            )
        )

    total = len(symbols)
    return SymbolsTableProjection(
        main_rows=tuple(main_rows),
        config_rows=tuple(config_rows),
        row_by_contract=row_by_contract,
        enabled_count=enabled_count,
        total_count=total,
        summary_text=f"监控合约: {enabled_count} 启用 / {total} 总计",
    )


@dataclass(frozen=True)
class SelectedExplanationView:
    contract_id: str
    status_text: str
    status_tone: str
    fields: dict[str, str]
    reason_text: str


def derive_selected_explanation(
    spec: Mapping[str, Any],
    ev: Mapping[str, Any] | None,
    saved_state: Mapping[str, Any] | None,
    *,
    engine_running: bool,
) -> SelectedExplanationView:
    """Derive the right-hand Strategy Explanation card fields for a selected symbol."""
    cid = resolve_contract_id(dict(spec))
    st = (ev.get("strategy_state") if ev else None) or saved_state or {}
    pos = st.get("position")
    pending = st.get("pending_order")
    enabled = bool(spec.get("enabled", True))
    reason = ev["outcome"]["decision"].get("reason") if ev else None

    badge_text, tone = status_badge_for_decision(
        enabled=enabled,
        engine_running=engine_running,
        reason=reason,
        has_position=pos is not None,
        has_pending=pending is not None,
        day_stop=bool(st.get("day_stop")),
        protected=bool(pos and pos.get("protected")),
    )

    triggers = ev.get("trigger_prices", {}) if ev else {}
    long_line = triggers.get("LONG")
    short_line = triggers.get("SHORT")
    last_val = ev.get("last") if ev else None

    dist_text = "--"
    if last_val is not None and long_line and short_line:
        try:
            last_d = Decimal(str(last_val))
            dl = Decimal(long_line) - last_d
            ds = last_d - Decimal(short_line)
            dist_text = f"距多 {dl:+g}" if abs(dl) <= abs(ds) else f"距空 {ds:+g}"
        except (InvalidOperation, ValueError):
            pass

    amp = ev.get("amplitude") if ev else None
    geom = ev.get("geometry_limit") if ev else compute_symbol_metrics(spec)[0]

    if pos:
        side_cn = "多" if pos.get("direction") == "LONG" else "空"
        stop_px, profit_px = _compute_position_levels(pos)
        if stop_px is not None and profit_px is not None:
            pos_field = f"{side_cn}{_format_pos_qty(pos)}手 @ {fmt_price(pos.get('theory'))} | 止损 {stop_px} / 止盈 {profit_px}"
        else:
            pos_field = (
                f"{side_cn}{_format_pos_qty(pos)}手 @ {fmt_price(pos.get('theory'))} | "
                f"止{pos.get('stop')} / 盈{pos.get('profit')}"
            )
    else:
        pos_field = "无持仓"

    bid1 = fmt_price(ev.get("bid1")) if ev else "--"
    ask1 = fmt_price(ev.get("ask1")) if ev else "--"
    quote_time_text = _format_quote_time(ev.get("quote_time") if ev else None)

    fields = {
        "多头触发": fmt_price(long_line),
        "空头触发": fmt_price(short_line),
        "距离最近触发": dist_text,
        "日内振幅 / 几何上限": f"{fmt_price(amp)} / {fmt_price(geom)}",
        "持仓 / 止损 / 止盈": pos_field,
        "最后报价 (买一/卖一)": f"{fmt_price(last_val)} ({bid1} / {ask1})",
        "行情时间": quote_time_text,
    }

    lines: list[str] = [format_reason_text(reason)]
    if pos:
        lines.append(
            f"峰值浮盈: {fmt_price(pos.get('peak'))} 点 | "
            f"80%保护: {'已激活' if pos.get('protected') else '未激活'} | "
            f"半仓阶段: {pos.get('half_stage', 0)}"
        )
    if st.get("day_stop"):
        lines.append(f"当日停开原因: {st.get('day_stop_reason') or '已触发当日风控停开'}")
    lines.append(
        f"当日报单: {st.get('daily_orders_count', 0)} 笔 | "
        f"净亏: {st.get('net_loss', '0')} 点 | 连损: {st.get('stop_streak', 0)}"
    )

    return SelectedExplanationView(
        contract_id=cid,
        status_text=f"{cid} · {badge_text}",
        status_tone=tone,
        fields=fields,
        reason_text="\n".join(lines),
    )


def derive_strategy_state_rows(
    symbols: Sequence[Mapping[str, Any]],
    latest_events: Mapping[str, Mapping[str, Any]],
    saved_states: Mapping[str, Mapping[str, Any]],
) -> list[tuple[str, ...]]:
    """Derive table rows for the Strategy Engine StateStore table."""
    rows: list[tuple[str, ...]] = []
    for s in symbols:
        cid = resolve_contract_id(dict(s))
        ev = latest_events.get(cid)
        st = (ev.get("strategy_state") if ev else None) or saved_states.get(cid) or {}
        pos = st.get("position")
        if pos:
            side_cn = "多" if pos.get("direction") == "LONG" else "空"
            pos_txt = f"{side_cn} {_format_pos_qty(pos)} 手"
            theory_txt = fmt_price(pos.get("theory"))
            sl_tp_txt = f"止损 {pos.get('stop')} / 止盈 {pos.get('profit')}"
            peak_txt = fmt_price(pos.get("peak"))
            prot_txt = f"{'已激活' if pos.get('protected') else '未激活'} / 阶段{pos.get('half_stage', 0)}"
        else:
            pos_txt = "空仓"
            theory_txt = "--"
            sl_tp_txt = "--"
            peak_txt = "--"
            prot_txt = "--"
        loss_txt = f"{st.get('net_loss', '0')} / 连损{st.get('stop_streak', 0)}"
        stop_txt = f"停开 ({st.get('day_stop_reason') or '触发日停'})" if st.get("day_stop") else "正常"
        rows.append((cid, pos_txt, theory_txt, sl_tp_txt, peak_txt, prot_txt, loss_txt, stop_txt))
    return rows


def derive_session_rows(
    symbols: Sequence[Mapping[str, Any]],
    now_bj: datetime,
    *,
    calendar: TradingCalendar | None = None,
) -> list[tuple[str, ...]]:
    """Derive trading session table rows for configured symbols."""
    rows: list[tuple[str, ...]] = []
    for s in symbols:
        cid = resolve_contract_id(dict(s))
        try:
            sess = resolve_session_window(cid, now_bj, calendar=calendar)
            open_str = datetime.fromisoformat(sess.session_open).strftime("%m-%d %H:%M")
            close_str = datetime.fromisoformat(sess.session_close).strftime("%m-%d %H:%M")
            rows.append(
                (
                    str(s.get("name", "")),
                    cid,
                    sess.trading_day,
                    open_str,
                    close_str,
                    "是 (日盘)" if sess.force_close_at_end else "否 (夜盘)",
                )
            )
        except Exception as exc:
            rows.append((str(s.get("name", "")), cid, "--", "--", "--", f"错误: {exc}"))
    return rows


def derive_diagnostics_rows(
    *,
    status: BridgeStatus,
    report: AccountConnectionReport | None,
    config: Mapping[str, Any],
    calendar_diagnostic: str,
    last_feed_status: Mapping[str, Any],
) -> list[tuple[str, str]]:
    """Derive key-value rows for the Diagnostics table."""
    wh6_cfg = (config.get("bridges") or {}).get("wh6") or {}

    if report is not None:
        acct_state_text = ACCOUNT_STATE_LABELS.get(report.state, report.state.value)
        acct_detail_text = report.message or "--"
        proc_text = "运行中" if report.process_running else "未运行"
        if not report.account_window_open:
            win_text = "未打开"
        elif report.account_window_minimized:
            win_text = "已最小化 (请还原)"
        else:
            win_text = "已打开且可读"
        read_text = (
            f"资金:{'✓' if report.funds_readable else '✕'} | "
            f"持仓:{'✓' if report.positions_readable else '✕'} | "
            f"委托:{'✓' if report.orders_readable else '✕'}"
        )
        if report.expected_account:
            match_text = (
                "匹配"
                if report.state != AccountConnectionState.ACCOUNT_MISMATCH and report.account_connected
                else ("不匹配" if report.state == AccountConnectionState.ACCOUNT_MISMATCH else "待登录后校验")
            )
        else:
            match_text = "未配置预期账号"
        acct_id_text = report.account_id or status.account_id or "--"
    else:
        acct_state_text = "待检测"
        acct_detail_text = "--"
        proc_text = "--"
        win_text = "--"
        read_text = "--"
        match_text = "--"
        acct_id_text = status.account_id or "--"

    wd = (status.details or {}).get("watchdog") or {}
    wd_state_text = (
        f"paused={wd.get('paused', False)} | reconcile_required={wd.get('reconcile_required', False)} | "
        f"in_flight_uncertain={wd.get('in_flight_uncertain', False)}"
    )
    if wd.get("paused_reason"):
        wd_state_text += f" | 原因: {wd['paused_reason']}"

    trade_cfg = config.get("trade") or {}
    min_exp = int(trade_cfg.get("min_days_to_expiry", 0) or 0)
    missing_expiry = [
        resolve_contract_id(dict(s))
        for s in (config.get("symbols") or [])
        if s.get("enabled", True) and not s.get("expiry_date") and s.get("days_to_expiry") is None
    ]
    input_check_text = (
        f"min_days_to_expiry={min_exp} 但未配置 expiry_date: {', '.join(missing_expiry)}"
        if min_exp > 0 and missing_expiry
        else "已启用策略参数输入完整"
    )

    return [
        ("用户账户连接状态", acct_state_text),
        ("账户检测说明", acct_detail_text),
        ("当前登录账号", acct_id_text),
        ("预期账号校验", match_text),
        ("终端进程状态", proc_text),
        ("账户大窗口状态", win_text),
        ("账户数据可读性", read_text),
        ("Bridge 类型", status.bridge_name),
        ("Bridge 连接状态", f"{'已连接' if status.connected else '未连接'} (ready={status.ready})"),
        ("Watchdog / 隔离状态", wd_state_text),
        (
            "委托/成交同步状态",
            f"filter_mode={(status.details or {}).get('orders_filter_mode') or 'UNPROBED'} | "
            f"probe_reason={(status.details or {}).get('filter_probe_reason') or '--'} | "
            f"last_probe={(status.details or {}).get('last_filter_probe_at') or '--'} | "
            f"last_trades={(status.details or {}).get('last_trades_sync_at') or '--'}",
        ),
        ("策略输入完整性", input_check_text),
        ("执行模式", "实单执行 (LIVE)"),
        ("行情前置 (ctp_front)", str(config.get("ctp_front", "--"))),
        ("Broker ID", str(config.get("broker_id", "--"))),
        ("状态文件 (state_file)", str(config.get("state_file", ".local/wh6-bridge/state.json"))),
        ("交易日历状态", calendar_diagnostic),
        ("行情引擎状态", str(last_feed_status)),
        ("WH6 自动恢复配置", json.dumps(wh6_cfg.get("recovery", {}), ensure_ascii=False)),
    ]


def derive_position_rows(snapshot: AccountSnapshot) -> list[tuple[str, ...]] | None:
    if snapshot.positions is None:
        return None
    return [
        (
            pos.contract,
            pos.direction,
            str(pos.total_qty),
            str(pos.today_qty),
            str(pos.yesterday_qty),
            str(pos.avg_price or "--"),
        )
        for pos in snapshot.positions
    ]


def derive_order_rows(snapshot: AccountSnapshot) -> list[tuple[str, ...]] | None:
    if snapshot.orders is None:
        return None
    return [
        (
            order.submitted_at or "--",
            order.contract,
            translate_order_status(order.status),
            translate_side(order.side),
            translate_offset(order.offset),
            str(order.price or "--"),
            f"{order.quantity}/{order.filled_quantity}",
            order.order_id,
        )
        for order in snapshot.orders
    ]


def derive_trade_rows(snapshot: AccountSnapshot) -> list[tuple[str, ...]] | None:
    if snapshot.trades is None:
        return None
    return [
        (
            tr.traded_at or "--",
            tr.contract,
            translate_side(tr.side),
            translate_offset(tr.offset),
            str(tr.price),
            str(tr.quantity),
            tr.trade_id,
        )
        for tr in snapshot.trades
    ]
