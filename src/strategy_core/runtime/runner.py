"""Bridge-agnostic Strategy Core runtime orchestrator aligned with OnlineTrader."""

from __future__ import annotations

from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
import inspect
import threading
import time
from typing import Any, Callable
from uuid import uuid4

from contracts import (
    AccountSnapshot,
    BridgeError,
    ExecutionResult,
    MarketFeed,
    MarketQuote,
    Offset,
    OrderIntent,
    OrderStatus,
    PriceType,
    TradingBridge,
    is_terminal_order_status,
)
from strategy_core.domain.values import decimal_text
from strategy_core.dsv.business_statistics import reduce_stops
from strategy_core.dsv.entry_rules import geometry_limit, trigger_prices
from strategy_core.dsv.transition import continuation_entry, ordinary_entry, price_value, protect
from strategy_core.errors import TraderError
from strategy_core.execution.close_routes import close_routes
from strategy_core.execution.order_risk import (
    CANCEL_RETRY_INTERVAL_SECONDS,
    MAX_CANCEL_ATTEMPTS,
    order_risk,
)
from strategy_core.execution.policy import select_price
from strategy_core.execution.types import BrokerOrderState, CancelCapability, CancelStatus, SendState
from strategy_core.market.ctp_adapter import create_ctp_market_client, snapshot_to_dsv_tick
from strategy_core.runtime.bars import BarAggregator
from strategy_core.scheduling import (
    SessionWindow,
    TradingCalendar,
    in_scheduled_close_window,
    is_in_trading_break,
    is_night_session,
    resolve_session_window,
)
from strategy_core.state import (
    StateStore,
    apply_order_fill_to_state,
    default_symbol_state,
    reconcile_symbol_state,
    record_fill_from_order,
)
from strategy_core.state.reconcile import record_open_reject

_BEIJING = timezone(timedelta(hours=8))


def resolve_contract_id(spec: dict[str, Any]) -> str:
    """Resolve canonical contract_id from symbol config (with legacy fallback)."""
    cid = spec.get("contract_id") or spec.get("ctp_code")
    if not cid:
        raise ValueError("Symbol spec must define 'contract_id' (or legacy 'ctp_code')")
    return str(cid)


def build_market_context(
    snap: AccountSnapshot,
    tick: dict[str, Any],
    *,
    session_open: str,
    session_close: str,
    multiplier: str,
    margin_per_lot: str | None = None,
    opening_session: bool = True,
    entry_close: str | None = None,
    liquidation_at: str | None = None,
    pending_margin: str = "0",
    symbol_margin: str = "0",
    wall_reads: dict[str, str] | None = None,
    morning_open_price: str | None = None,
    days_to_expiry: int | None = None,
) -> dict[str, Any]:
    """Combine normalized AccountSnapshot with live tick into a dsv_core market dict."""
    ctx: dict[str, Any] = {
        "tick": tick,
        "session_open": session_open,
        "session_close": session_close,
        "entry_close": entry_close if entry_close is not None else session_close,
        "liquidation_at": liquidation_at,
        "opening_session": opening_session,
        "available": str(snap.available) if snap.available is not None else None,
        "equity": str(snap.equity) if snap.equity is not None else None,
        "risk_ratio": str(snap.risk_ratio) if snap.risk_ratio is not None else None,
        "margin": str(snap.margin) if snap.margin is not None else None,
        "frozen_margin": str(snap.frozen_margin) if snap.frozen_margin is not None else None,
        "pending_margin": pending_margin,
        "symbol_margin": symbol_margin,
        "multiplier": multiplier,
        "margin_per_lot": margin_per_lot,
    }
    if wall_reads is not None:
        ctx["wall_reads"] = dict(wall_reads)
    if morning_open_price is not None:
        ctx["morning_open_price"] = str(morning_open_price)
    if days_to_expiry is not None:
        ctx["days_to_expiry"] = int(days_to_expiry)
    return ctx


def _resolve_days_to_expiry(
    frame: dict[str, Any],
    spec: dict[str, Any],
    trading_day: str | None,
) -> int | None:
    """Resolve contract days_to_expiry from explicit frame/spec field or expiry_date."""
    raw = frame.get("days_to_expiry")
    if raw is None:
        raw = spec.get("days_to_expiry")
    if raw is not None:
        try:
            return int(raw)
        except (TypeError, ValueError):
            return None
    expiry_date = spec.get("expiry_date")
    if expiry_date and trading_day:
        try:
            return (date.fromisoformat(str(expiry_date)) - date.fromisoformat(str(trading_day))).days
        except ValueError:
            return None
    return None


def _canonical_policy_market(tick: dict[str, Any]) -> dict[str, Any]:
    def _canon(v: Any) -> str | None:
        if v is None:
            return None
        d = Decimal(str(v))
        ts = tick.get("tick_size")
        if ts:
            d = (d / Decimal(str(ts))).to_integral_value() * Decimal(str(ts))
        return decimal_text(d)

    return {
        "last": _canon(tick.get("last")),
        "bid1": _canon(tick.get("bid1")),
        "ask1": _canon(tick.get("ask1")),
        "tick_size": _canon(tick.get("tick_size")),
        "lower_limit": _canon(tick.get("lower_limit")),
        "upper_limit": _canon(tick.get("upper_limit")),
        "complete": True,
        "fresh": True,
        "is_trading": True,
        "quality": "CONTIGUOUS",
    }


def _increment_daily_order_count(state: dict[str, Any], trading_day: str) -> None:
    if state.get("daily_orders_date") != trading_day:
        state["daily_orders_date"] = trading_day
        state["daily_orders_count"] = 0
    state["daily_orders_count"] = int(state.get("daily_orders_count", 0)) + 1


def _daily_orders_exhausted(state: dict[str, Any], settings: dict[str, Any], trading_day: str) -> bool:
    limit = int(settings.get("max_daily_orders", 0) or 0)
    if limit <= 0:
        return False
    if state.get("daily_orders_date") != trading_day:
        return False
    return int(state.get("daily_orders_count", 0)) >= limit


_DEFAULT_TRADE_SETTINGS: dict[str, Any] = {
    "aggressive_mode": False,
    "passive_entry_first": False,
    "max_risk_ratio": "0.85",
    "total_margin_cap": "0.7",
    "risk_per_trade_ratio": "0.002",
    "max_volume": 30,
    "min_one_lot_fallback": True,
    "max_daily_orders": 200,
    "max_net_loss_stops": 0,
    "month_stop_days": 0,
    "max_symbols_enabled": False,
    "max_symbols_on": 6,
    "participate_auction": False,
    "no_open_after_open": False,
    "no_open_after_open_minutes": "5",
    "no_open_before_close_minutes": "10",
    "close_before_seconds": 20,
    "max_quote_age_seconds": "0",
    "min_days_to_expiry": 5,
    "geometry_filter_enabled": True,
    "first_minute_jump_block_enabled": True,
    "first_minute_hysteresis_enabled": True,
    "first_minute_observation_seconds": "60",
    "first_minute_hysteresis_ticks": "1.5",
    "morning_open_gap_block_enabled": True,
    "morning_open_gap_ratio": "0.03",
    "near_limit_block_enabled": True,
    "near_limit_ratio": "0.01",
    "take_profit_limit_block_enabled": True,
    "stop_cooldown_enabled": False,
    "stop_cooldown_minutes": 5,
    "require_trigger_update": False,
    "no_chase_after_act": False,
    "chase_window_minutes": "1",
    "chase_slip_ratio": "0.5",
    "entry_slip_ratio": "0.5",
    "open_jump_block_ratio": "0.8",
    "protect_80_enabled": True,
    "protect_80_ratio": "0.8",
    "protect_keep_ratio": "0.5",
    "protect_stop_day": False,
    "stop_day_on_trailing": False,
    "stop_day_on_profit": True,
    "half_close_enabled": False,
    "half_stage2": False,
    "half_stage2_trigger_ratio": "0.6",
    "half_pullback_close": False,
    "trailing_activate_ratio": "0.8",
    "trailing_pullback_ratio": "0.1",
    "continuation_entry": False,
    "cont_stop_day_stop": True,
    "continuation_ignore_no_open": False,
    "pending_cancel_seconds": 60,
}


def _effective_settings(settings: dict[str, Any]) -> dict[str, Any]:
    return _DEFAULT_TRADE_SETTINGS | settings


def default_trade_settings() -> dict[str, Any]:
    """Return a copy of the default DSV trade settings."""
    return dict(_DEFAULT_TRADE_SETTINGS)


_DEFAULT_SYMBOL_SPEC: dict[str, Any] = {
    "hysteresis_points": "0",
    "half_close_ratio": "0.5",
    "order_volume": 0,
}


def default_symbol_spec() -> dict[str, Any]:
    """Return a copy of the single-source default DSV per-symbol parameters."""
    return dict(_DEFAULT_SYMBOL_SPEC)


def _effective_spec(spec: dict[str, Any]) -> dict[str, Any]:
    out = dict(spec)
    for k, v in _DEFAULT_SYMBOL_SPEC.items():
        out.setdefault(k, v)
    return out


def _roll_day_if_needed(
    state: dict[str, Any],
    trading_day: str | None,
    *,
    allow_reset: bool = True,
) -> None:
    if not allow_reset or not trading_day:
        return
    prev_day = state.get("trading_day")
    if prev_day is None:
        state["trading_day"] = trading_day
        return
    if trading_day <= prev_day:
        return
    state["trading_day"] = trading_day
    state["last_signal_bar"] = None
    state["last_order_ms"] = None
    state["last_order_direction"] = None
    state["target_count"] = 0
    state["net_loss"] = "0"
    state["day_stop"] = False
    state["day_stop_reason"] = None
    state["stop_streak"] = 0
    state["continuation_attempted"] = False
    state["continuation_stopped"] = False
    state["night_had_open_fill"] = False
    state["night_reference"] = None
    state["consecutive_rejects"] = 0
    state["reject_cooldown_until"] = None
    state["opening_observation_start"] = None
    state["open_half_reached"] = False
    state["need_hyst"] = False
    state["hyst_armed"] = False


def _update_night_reference(
    state: dict[str, Any],
    tick: dict[str, Any],
    eff_open: str,
    eff_close: str,
    trading_day: str | None = None,
) -> None:
    open_dt = datetime.fromisoformat(eff_open)
    if is_night_session(open_dt):
        native_time = tick.get("native_time")
        if not native_time:
            return
        nt_dt = datetime.fromisoformat(native_time)
        close_dt = datetime.fromisoformat(eff_close)
        if not (open_dt <= nt_dt < close_dt):
            return
        last, high, low = (price_value(tick.get(k)) for k in ("last", "day_high", "day_low"))
        if None in (last, high, low) or not (low <= last <= high):
            return
        night = state.get("night_reference")
        same_day = (
            night is not None
            and (trading_day is None or night.get("trading_day") in (None, trading_day))
        )
        if night is None or not same_day:
            state["night_reference"] = {
                "trading_day": trading_day,
                "native_time": native_time,
                "high": str(tick["day_high"]),
                "low": str(tick["day_low"]),
                "last": str(tick["last"]),
                "complete": False,
            }
        elif not night.get("complete"):
            if trading_day is not None and night.get("trading_day") is None:
                night["trading_day"] = trading_day
            if nt_dt >= datetime.fromisoformat(night["native_time"]):
                night["native_time"] = native_time
                night["last"] = str(tick["last"])
            night["high"] = decimal_text(max(Decimal(str(tick["day_high"])), Decimal(str(night["high"]))))
            night["low"] = decimal_text(min(Decimal(str(tick["day_low"])), Decimal(str(night["low"]))))
    else:
        night = state.get("night_reference")
        if night is not None:
            night_day = night.get("trading_day")
            if trading_day is not None and night_day is not None and night_day != trading_day:
                state["night_reference"] = None
            elif not night.get("complete"):
                night["complete"] = True


def _apply_reduce_stops(
    state: dict[str, Any],
    contract_id: str,
    trading_day: str,
    spec: dict[str, Any],
    settings: dict[str, Any],
    calendar: TradingCalendar | None,
) -> dict[str, Any]:
    cal_days: list[str] = []
    if calendar is not None:
        raw_contracts = getattr(calendar, "_contracts", None)
        if raw_contracts:
            cal_days = sorted({
                str(sess.trading_day)
                for _cid, sessions in raw_contracts
                for sess in sessions
                if getattr(sess, "trading_day", None)
            })
        else:
            cal_days = sorted({
                str(rec.get("trading_day"))
                for rec in getattr(calendar, "_records", [])
                if rec.get("trading_day")
            })
    res = reduce_stops(
        contract_id,
        trading_day,
        loss=Decimal(str(state.get("net_loss") or "0")),
        stop_streak=int(state.get("stop_streak") or 0),
        continuation_stopped=bool(state.get("continuation_stopped")),
        day_stopped=bool(state.get("day_stop")),
        day_stopped_reason=state.get("day_stop_reason"),
        history=list(state.get("stop_days") or []),
        month_stop=state.get("month_stop"),
        calendar=cal_days,
        stop_offset=spec.get("stop_offset", "1"),
        trade=settings,
    )
    st = res["state"]
    if state.get("day_stop") and st["day_stopped"]:
        st["day_stopped_reason"] = state.get("day_stop_reason")
    state["day_stop"] = st["day_stopped"]
    state["day_stop_reason"] = st["day_stopped_reason"]
    state["stop_days"] = st["stop_days"]
    state["month_stop"] = st["month_stop"]
    return res


_DEFINITELY_NOT_SENT_ERROR_CODES = frozenset({
    "E_WH6_PRE_SEND",
    "E_WH6_SAFETY",
    "E_WH6_PAUSED",
    "E_WH6_LOCK_TIMEOUT",
    "E_WH6_ACCOUNT_MISMATCH",
    "E_STATE_PERSIST_FAILED",
    "E_UNSUPPORTED_INTENT",
    "E_NOT_CONNECTED",
})

_SKIP_OPEN_REJECT_ERROR_CODES = frozenset({
    "E_WH6_PAUSED",
    "E_STATE_PERSIST_FAILED",
    "E_WH6_LOCK_TIMEOUT",
})


def _is_definitely_not_sent_error(exc: BridgeError) -> bool:
    if getattr(exc, "send_possible", False):
        return False
    return exc.code in _DEFINITELY_NOT_SENT_ERROR_CODES


def _build_pending_payload(
    intent: OrderIntent,
    *,
    trading_day: str,
    send_state: str,
    broker_state: str,
    status_val: str,
    order_id: str | None = None,
    target_meta: dict[str, Any] | None = None,
    entry_kind: str | None = None,
    baseline_order_ids: list[str] | None = None,
    baseline_unassigned_counts: dict[str, int] | None = None,
) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "child_order_id": intent.client_order_id,
        "client_order_id": intent.client_order_id,
        "order_id": order_id,
        "native_id": order_id,
        "local_order_id": order_id,
        "contract_id": intent.contract,
        "effect": "OPEN" if intent.offset == "OPEN" else "REDUCE",
        "direction": (
            ("LONG" if intent.side == "BUY" else "SHORT")
            if intent.offset == "OPEN"
            else ("LONG" if intent.side == "SELL" else "SHORT")
        ),
        "native_offset": "CLOSETODAY" if intent.offset == "CLOSE_TODAY" else "CLOSE",
        "original_qty": intent.quantity,
        "filled_qty": 0,
        "reported_fill_qty": 0,
        "price_type": intent.price_type,
        "limit_price": intent.price,
        "send_state": send_state,
        "broker_state": broker_state,
        "terminal_confirmed": False,
        "submitted_at": time.time(),
        "cancel_attempts": 0,
        "cancel_attempt": 0,
        "last_cancel_at": 0.0,
        "status": status_val,
        "trading_day": trading_day,
    }
    if baseline_order_ids is not None:
        payload["baseline_order_ids"] = list(baseline_order_ids)
    if baseline_unassigned_counts is not None:
        payload["baseline_unassigned_counts"] = dict(baseline_unassigned_counts)
    if target_meta is not None:
        meta = dict(target_meta)
        if entry_kind:
            meta["entry_kind"] = entry_kind
        payload["target"] = meta
    return payload


def _is_dry_run_diagnostic(res: ExecutionResult) -> bool:
    raw = res.raw_details or {}
    return res.status == OrderStatus.DRY_RUN or (
        bool(raw.get("dry_run")) and bool(raw.get("definitely_not_sent") or raw.get("diagnostic_only"))
    )


def _record_order_outcome(
    state: dict[str, Any],
    intent: OrderIntent,
    res: ExecutionResult,
    *,
    trading_day: str,
    target_meta: dict[str, Any] | None = None,
    entry_kind: str | None = None,
    is_night: bool = False,
) -> None:
    raw = res.raw_details or {}
    err_code = str(raw.get("error_code") or "")
    existing_pending = state.get("pending_order")
    same_staged_pending = (
        isinstance(existing_pending, dict)
        and existing_pending.get("client_order_id") == intent.client_order_id
    )
    if _is_dry_run_diagnostic(res):
        if same_staged_pending:
            state["pending_order"] = None
        return

    baseline_ids: list[str] | None = None
    if isinstance(raw.get("baseline_order_ids"), (list, tuple)):
        baseline_ids = [str(x) for x in raw["baseline_order_ids"]]
    elif same_staged_pending and isinstance(existing_pending.get("baseline_order_ids"), list):
        baseline_ids = list(existing_pending["baseline_order_ids"])
    baseline_unassigned: dict[str, int] | None = (
        dict(existing_pending["baseline_unassigned_counts"])
        if same_staged_pending and isinstance(existing_pending.get("baseline_unassigned_counts"), dict)
        else None
    )

    if err_code != "E_STATE_PERSIST_FAILED" and not bool(raw.get("definitely_not_sent")):
        _increment_daily_order_count(state, trading_day)

    if res.ok and res.status == OrderStatus.FILLED:
        if same_staged_pending:
            state["pending_order"] = None
        if intent.offset == "OPEN" and target_meta is not None:
            meta = dict(target_meta)
            if entry_kind:
                meta["entry_kind"] = entry_kind
            state["last_open_target"] = meta
        apply_order_fill_to_state(
            state,
            contract_id=intent.contract,
            side=intent.side,
            offset=intent.offset,
            filled_qty=intent.quantity,
            trading_day=trading_day,
            trade_key=f"ord-{res.order_id or intent.client_order_id}",
            target_meta=target_meta,
            entry_kind=entry_kind,
            is_night=is_night,
        )
        return

    # Always preserve pending_order for UNKNOWN (even when res.ok is False) and non-terminal active orders.
    # Defensive FIX-R01 guard: a non-terminal active order without an assigned order_id MUST stay UNKNOWN.
    if res.status == OrderStatus.UNKNOWN or (res.ok and not is_terminal_order_status(res.status)):
        resolved_oid = str(res.order_id or "").strip() or None
        is_unknown_outcome = res.status == OrderStatus.UNKNOWN or resolved_oid is None
        send_state = (
            SendState.UNKNOWN.value
            if is_unknown_outcome
            else SendState.CALL_RETURNED.value
        )
        broker_state = (
            BrokerOrderState.NOT_SEEN.value
            if is_unknown_outcome
            else BrokerOrderState.ALIVE.value
        )
        status_val = OrderStatus.UNKNOWN.value if is_unknown_outcome else res.status.value
        pending_payload = _build_pending_payload(
            intent,
            trading_day=trading_day,
            send_state=send_state,
            broker_state=broker_state,
            status_val=status_val,
            order_id=None if is_unknown_outcome else resolved_oid,
            target_meta=target_meta,
            entry_kind=entry_kind,
            baseline_order_ids=baseline_ids,
            baseline_unassigned_counts=baseline_unassigned,
        )
        if target_meta is not None and intent.offset == "OPEN":
            meta = dict(target_meta)
            if entry_kind:
                meta["entry_kind"] = entry_kind
            state["last_open_target"] = meta
        state["pending_order"] = pending_payload
        return

    # Confirmed terminal rejection/cancellation (or definitely-not-sent local failure)
    if same_staged_pending:
        state["pending_order"] = None
    if (
        intent.offset == "OPEN"
        and (not res.ok or res.status in {OrderStatus.REJECTED, OrderStatus.CANCELED})
        and err_code not in _SKIP_OPEN_REJECT_ERROR_CODES
    ):
        record_open_reject(state)


def _save_state_with_short_retry(
    store: StateStore,
    all_states: dict[str, dict[str, Any]],
    *,
    max_attempts: int = 3,
    retry_delay: float = 0.015,
) -> None:
    """Persist state JSON with brief bounded backoff for transient Windows file locks (R06-d)."""
    last_exc: Exception | None = None
    for attempt in range(max(1, int(max_attempts))):
        try:
            store.save(all_states)
            return
        except Exception as exc:
            last_exc = exc
            if attempt + 1 < max_attempts and isinstance(exc, OSError):
                time.sleep(retry_delay)
                continue
            raise
    if last_exc is not None:
        raise last_exc


def _submit_order_with_boundary(
    *,
    state: dict[str, Any],
    intent: OrderIntent,
    account: AccountSnapshot,
    bridge: TradingBridge,
    trading_day: str,
    target_meta: dict[str, Any] | None = None,
    entry_kind: str | None = None,
    is_night: bool = False,
    store: StateStore | None = None,
    all_states: dict[str, dict[str, Any]] | None = None,
    check_execution_allowed: Callable[[], tuple[bool, str]] | None = None,
) -> ExecutionResult:
    """Persist SEND_POSSIBLE before crossing S07 boundary, dispatch order, and classify failures safely."""
    account_baseline_ids = sorted(
        {o.order_id.strip() for o in (account.orders or []) if (o.order_id or "").strip()}
    )
    boundary_crossed = False

    def _persist_before_send(baseline: dict[str, Any] | None = None) -> None:
        nonlocal boundary_crossed
        known_ids = (
            [str(x) for x in baseline.get("known_ids", [])]
            if isinstance(baseline, dict) and isinstance(baseline.get("known_ids"), (list, tuple))
            else list(account_baseline_ids)
        )
        unassigned = (
            dict(baseline.get("unassigned_counts") or {})
            if isinstance(baseline, dict) and isinstance(baseline.get("unassigned_counts"), dict)
            else None
        )
        staged = _build_pending_payload(
            intent,
            trading_day=trading_day,
            send_state=SendState.SEND_POSSIBLE.value,
            broker_state=BrokerOrderState.NOT_SEEN.value,
            status_val=OrderStatus.UNKNOWN.value,
            order_id=None,
            target_meta=target_meta,
            entry_kind=entry_kind,
            baseline_order_ids=known_ids,
            baseline_unassigned_counts=unassigned,
        )
        prev_pending = state.get("pending_order")
        state["pending_order"] = staged
        if store is not None and all_states is not None:
            try:
                _save_state_with_short_retry(store, all_states)
            except Exception as exc:
                state["pending_order"] = prev_pending
                raise BridgeError(
                    f"发送前状态落盘失败，已中止发单: {exc}",
                    code="E_STATE_PERSIST_FAILED",
                    send_possible=False,
                ) from exc
        boundary_crossed = True

    try:
        sig = inspect.signature(bridge.submit_order)
        supports_boundary_cb = "before_send_boundary" in sig.parameters
        supports_allow_cb = "check_execution_allowed" in sig.parameters
    except (TypeError, ValueError):
        supports_boundary_cb = False
        supports_allow_cb = False

    try:
        submit_kwargs: dict[str, Any] = {}
        if supports_allow_cb and check_execution_allowed is not None:
            submit_kwargs["check_execution_allowed"] = check_execution_allowed
        if supports_boundary_cb:
            submit_kwargs["before_send_boundary"] = _persist_before_send
            res = bridge.submit_order(intent, **submit_kwargs)  # type: ignore[call-arg]
        else:
            if check_execution_allowed is not None:
                allowed, deny_reason = check_execution_allowed()
                if not allowed:
                    raise BridgeError(
                        f"执行许可已失效: {deny_reason}",
                        code="E_WH6_PRE_SEND",
                        send_possible=False,
                    )
            if not getattr(bridge, "dry_run", False):
                _persist_before_send({"known_ids": account_baseline_ids, "unassigned_counts": {}})
            res = bridge.submit_order(intent, **submit_kwargs)  # type: ignore[call-arg]
    except BridgeError as exc:
        if _is_definitely_not_sent_error(exc):
            res = ExecutionResult(
                ok=False,
                status=OrderStatus.REJECTED,
                reason=str(exc),
                contract=intent.contract,
                client_order_id=intent.client_order_id,
                raw_details={"error_code": exc.code, "definitely_not_sent": True},
            )
        else:
            # Post-boundary or unclassified BridgeError -> NEVER map to REJECTED
            res = ExecutionResult(
                ok=False,
                status=OrderStatus.UNKNOWN,
                reason=str(exc),
                contract=intent.contract,
                client_order_id=intent.client_order_id,
                raw_details={
                    "error_code": exc.code,
                    "send_possible": True,
                    "boundary_crossed": boundary_crossed,
                },
            )

    _record_order_outcome(
        state,
        intent,
        res,
        trading_day=trading_day,
        target_meta=target_meta,
        entry_kind=entry_kind,
        is_night=is_night,
    )
    if store is not None and all_states is not None and not _is_dry_run_diagnostic(res):
        try:
            _save_state_with_short_retry(store, all_states)
            state.pop("persist_error", None)
        except Exception as exc:
            # R06-d (AUD-12): NEVER swallow post-send save failure or remap outcome to not-sent.
            # Keep pending_order intact and block unsafe future sends until persisted cleanly.
            err_msg = f"发单后状态写盘失败: {exc}"
            state["persist_error"] = err_msg
            raw_copy = dict(res.raw_details or {})
            raw_copy["persist_save_error"] = err_msg
            res = ExecutionResult(
                ok=res.ok,
                status=res.status,
                reason=res.reason,
                order_id=res.order_id,
                client_order_id=res.client_order_id,
                contract=res.contract,
                raw_details=raw_copy,
            )
    return res


def _plan_close_offsets(
    *,
    state: dict[str, Any],
    contract_id: str,
    direction: str,
    trading_day: str,
    account: AccountSnapshot,
    close_lots: int,
) -> list[tuple[Offset, int]]:
    """Compute exact close offsets via close_routes when fills/native positions allow, else fallback."""
    pos_rec = next(
        (
            p
            for p in (account.positions or [])
            if p.contract.upper() == contract_id.upper() and p.direction == direction
        ),
        None,
    )
    if pos_rec is None:
        return [("CLOSE", close_lots)]

    native = {
        "today": pos_rec.today_qty,
        "historical": pos_rec.yesterday_qty,
        "total": pos_rec.total_qty,
    }
    fills = [f for f in state.get("fills", []) if f.get("contract_id") == contract_id and f.get("direction") == direction]
    if not fills:
        if contract_id.split(".")[0].upper() in {"SHFE", "INE"} and pos_rec.today_qty > 0:
            take_today = min(close_lots, pos_rec.today_qty)
            routes: list[tuple[Offset, int]] = [("CLOSE_TODAY", take_today)]
            if close_lots > take_today:
                routes.append(("CLOSE", close_lots - take_today))
            return routes
        return [("CLOSE", close_lots)]

    try:
        plan = close_routes(
            contract_id=contract_id,
            direction=direction,
            current_day=trading_day,
            fills=fills,
            native=native,
            orders=[],
            target_quantity=close_lots,
            position_cycle_id=state.get("position_cycle_id"),
            allow_external=True,
        )
        mapped: list[tuple[Offset, int]] = []
        for r in plan.get("routes", []):
            off: Offset = "CLOSE_TODAY" if r["native_offset"] == "CLOSETODAY" else "CLOSE"
            mapped.append((off, int(r["quantity"])))
        return mapped or [("CLOSE", close_lots)]
    except TraderError:
        return [("CLOSE", close_lots)]


_URGENT_CLOSE_REASONS = frozenset({
    "STOP_LOSS",
    "PROTECT_STOP",
    "TRAILING_STOP",
    "SCHEDULED_CLOSE",
    "EXIT_RETRY",
})


def _dispatch_close(
    *,
    state: dict[str, Any],
    contract_id: str,
    direction: str,
    close_lots: int,
    trading_day: str,
    account: AccountSnapshot,
    tick: dict[str, Any],
    bridge: TradingBridge,
    urgent: bool = False,
    store: StateStore | None = None,
    all_states: dict[str, dict[str, Any]] | None = None,
    check_execution_allowed: Callable[[], tuple[bool, str]] | None = None,
) -> tuple[list[OrderIntent], ExecutionResult | None]:
    side = "SELL" if direction == "LONG" else "BUY"
    routes = _plan_close_offsets(
        state=state,
        contract_id=contract_id,
        direction=direction,
        trading_day=trading_day,
        account=account,
        close_lots=close_lots,
    )
    # Bridges without explicit CLOSE_TODAY/CLOSE_YESTERDAY UI controls (e.g. WH6 single 3520 button)
    # should not click the same terminal-default close button twice for split today/yesterday legs.
    if not getattr(bridge, "supports_explicit_close_offset", True) and len(routes) > 1:
        total_close = sum(q for _, q in routes if q > 0)
        routes = [("CLOSE", total_close)] if total_close > 0 else []

    if urgent:
        price_type: PriceType = "OPPONENT"
        price = None
    else:
        policy_market = _canonical_policy_market(tick)
        price_prop = select_price(side, policy_market)
        price_type = "LIMIT" if price_prop.get("allowed") else "OPPONENT"
        price = price_prop.get("price") if price_type == "LIMIT" else None

    intents: list[OrderIntent] = []
    last_res: ExecutionResult | None = None
    for offset, qty in routes:
        if qty <= 0:
            continue
        # FIX-R03: Re-check execution permission before every close leg (including split legs)
        if check_execution_allowed is not None:
            allowed, deny_reason = check_execution_allowed()
            if not allowed:
                if intents:
                    # Prior leg already crossed boundary; stop opening new legs cleanly
                    break
                return [], None
        intent = OrderIntent(
            contract=contract_id,
            side=side,
            offset=offset,
            quantity=qty,
            price_type=price_type,
            price=price,
            client_order_id=uuid4().hex[:16],
        )
        intents.append(intent)
        last_res = _submit_order_with_boundary(
            state=state,
            intent=intent,
            account=account,
            bridge=bridge,
            trading_day=trading_day,
            store=store,
            all_states=all_states,
            check_execution_allowed=check_execution_allowed,
        )
        if not last_res.ok or not is_terminal_order_status(last_res.status):
            break
    return intents, last_res


def _apply_protect_event_side_effects(
    *,
    state: dict[str, Any],
    updated_pos: dict[str, Any],
    events: list[dict[str, Any]],
    tick: dict[str, Any],
    wall_dt: datetime,
    contract_id: str,
    trading_day: str,
    eff_spec: dict[str, Any],
    eff_settings: dict[str, Any],
    calendar: TradingCalendar | None,
) -> dict[str, Any] | None:
    """Apply OnlineTrader-aligned state updates for protect() events and return primary exit event."""
    selected_exit: dict[str, Any] | None = None
    for ev in events:
        reason = ev.get("reason")
        if reason == "PROTECTION_ACTIVATED" and eff_settings.get("protect_stop_day"):
            state["day_stop"] = True
        elif reason == "TRAILING_STOP" and eff_settings.get("stop_day_on_trailing"):
            state["day_stop"] = True
        elif reason == "STOP_LOSS":
            state["stop_streak"] = int(state.get("stop_streak") or 0) + 1
            cooldown_min = float(eff_settings.get("stop_cooldown_minutes", 5) or 0)
            until = None
            if eff_settings.get("stop_cooldown_enabled") and cooldown_min > 0:
                until = str(wall_dt.timestamp() + cooldown_min * 60.0)
            state["last_stop"] = {
                "direction": updated_pos["direction"],
                "theory": updated_pos["theory"],
                "until": until,
            }
            if updated_pos.get("entry_kind") == "CONTINUATION_ENTRY" and eff_settings.get("cont_stop_day_stop"):
                state["continuation_stopped"] = True
                state["day_stop"] = True

        if ev.get("remaining") == 0:
            nominal_move = ev.get("move", "0")
            if reason == "PROTECTED_FLOOR":
                theory = float(updated_pos["theory"])
                distance = float(updated_pos["profit"]) * (float(eff_settings.get("protect_keep_ratio") or 0.5))
                level = theory + distance if updated_pos["direction"] == "LONG" else theory - distance
                nominal_move = str(level - theory if updated_pos["direction"] == "LONG" else theory - level)
            loss = (
                Decimal(str(updated_pos["stop"]))
                if reason == "STOP_LOSS"
                else (-Decimal(str(updated_pos["profit"])) if reason == "TAKE_PROFIT" else -Decimal(str(nominal_move)))
            )
            if reason in {"TAKE_PROFIT", "TRAILING_STOP", "PROTECTED_FLOOR"}:
                if loss > 0:
                    state["stop_streak"] = int(state.get("stop_streak") or 0) + 1
                else:
                    state["stop_streak"] = 0
            state["net_loss"] = decimal_text(Decimal(str(state.get("net_loss") or "0")) + loss)
            if reason == "TAKE_PROFIT" and eff_settings.get("stop_day_on_profit", True) and not state.get("day_stop"):
                state["day_stop"] = True
                state["day_stop_reason"] = "止盈触发"
            _apply_reduce_stops(state, contract_id, trading_day, eff_spec, eff_settings, calendar)

        if ev.get("remaining") is not None:
            if selected_exit is None or int(ev["remaining"]) <= int(selected_exit["remaining"]):
                selected_exit = ev
    return selected_exit


def run_once(
    *,
    state: dict[str, Any],
    snapshot: MarketQuote | None,
    account: AccountSnapshot,
    frame: dict[str, Any],
    spec: dict[str, Any],
    settings: dict[str, Any],
    bridge: TradingBridge,
    session_open: str | None = None,
    session_close: str | None = None,
    multiplier: str | None = None,
    contract_id: str | None = None,
    candle_id: str | None = None,
    session_window: SessionWindow | None = None,
    calendar: TradingCalendar | None = None,
    active_symbols: int = 1,
    open_symbols: int | None = None,
    pending_margin: str = "0",
    symbol_margin: str = "0",
    allow_entry: bool = True,
    block_entry_reason: str | None = None,
    store: StateStore | None = None,
    all_states: dict[str, dict[str, Any]] | None = None,
    check_execution_allowed: Callable[[], tuple[bool, str]] | None = None,
) -> tuple[dict[str, Any], ExecutionResult | None]:
    """Evaluate one market snapshot against Strategy Core and dispatch via TradingBridge."""
    eff_settings = _effective_settings(settings)
    eff_spec = _effective_spec(spec)
    target_contract = contract_id or resolve_contract_id(eff_spec)
    eff_multiplier = multiplier or str(eff_spec.get("multiplier", "1"))
    wall_dt = datetime.fromisoformat(
        frame.get("wall_time") or datetime.now(_BEIJING).isoformat()
    )
    session = session_window or resolve_session_window(target_contract, wall_dt, calendar=calendar)
    eff_open = session_open or session.session_open
    eff_close = session_close or session.session_close
    is_night = is_night_session(datetime.fromisoformat(eff_open))
    calendar_unknown = session.from_calendar and session.calendar_status != "COMPLETE"
    in_break = session.is_break or (
        not session.from_calendar and is_in_trading_break(target_contract, wall_dt)
    )
    can_roll_day = (not in_break) and (not calendar_unknown) and session.trading_day_confirmed

    _roll_day_if_needed(state, session.trading_day, allow_reset=can_roll_day)

    if snapshot is not None:
        tick = snapshot_to_dsv_tick(snapshot, tick_size=eff_spec.get("tick_size"))
    else:
        tick = {
            "instrument": target_contract,
            "last": None,
            "bid1": None,
            "ask1": None,
            "day_high": None,
            "day_low": None,
            "upper_limit": None,
            "lower_limit": None,
            "native_time": wall_dt.isoformat(),
            "tick_size": eff_spec.get("tick_size"),
        }
    if not tick.get("candle_id"):
        tick["candle_id"] = candle_id or wall_dt.astimezone(_BEIJING).strftime("%Y-%m-%d %H:%M")
    if not tick.get("native_time"):
        tick["native_time"] = wall_dt.isoformat()

    if snapshot is not None and allow_entry and not in_break and not calendar_unknown:
        _update_night_reference(state, tick, eff_open, eff_close, trading_day=session.trading_day)

    eff_wall_reads = (
        dict(frame["wall_reads"])
        if "wall_reads" in frame and isinstance(frame["wall_reads"], dict)
        else {"opening_observation": wall_dt.isoformat()}
    )
    market = build_market_context(
        account,
        tick,
        session_open=eff_open,
        session_close=eff_close,
        multiplier=eff_multiplier,
        opening_session=session.is_opening_session,
        entry_close=eff_close,
        liquidation_at=eff_close if session.force_close_at_end else None,
        pending_margin=pending_margin,
        symbol_margin=symbol_margin,
        wall_reads=eff_wall_reads,
        morning_open_price=frame.get("morning_open_price"),
        days_to_expiry=_resolve_days_to_expiry(frame, eff_spec, session.trading_day),
    )
    reconcile_day = state.get("trading_day") or session.trading_day
    reconcile_warnings = reconcile_symbol_state(
        state,
        target_contract,
        account,
        trading_day=reconcile_day,
    )

    # R06-d (AUD-12): If a prior post-send state save failed, retry saving before allowing
    # any new sends; keep blocking unsafe sends and surface visible warning until saved cleanly.
    eff_check_execution_allowed = check_execution_allowed
    if state.get("persist_error"):
        recovered_save = False
        if store is not None and all_states is not None:
            try:
                _save_state_with_short_retry(store, all_states)
                state.pop("persist_error", None)
                recovered_save = True
            except Exception as exc:
                state["persist_error"] = f"状态写盘持续失败: {exc}"
        if not recovered_save:
            persist_err = str(state.get("persist_error") or "STATE_PERSIST_DIRTY")
            reconcile_warnings.append(f"STATE_PERSIST_FAILED:{persist_err}")
            eff_check_execution_allowed = lambda _err=persist_err: (False, f"STATE_PERSIST_DIRTY:{_err}")

    if calendar_unknown:
        return {
            "decision": {
                "reason": "CALENDAR_COVERAGE_UNKNOWN",
                "calendar_status": session.calendar_status,
                "warnings": reconcile_warnings,
            }
        }, None

    if eff_settings.get("block_trading_breaks", True) and in_break:
        return {
            "decision": {
                "reason": "TRADING_BREAK",
                "warnings": reconcile_warnings,
            }
        }, None

    pending = state.get("pending_order")
    if pending is not None:
        risk = order_risk(pending)
        if risk.execution_resolved:
            state["pending_order"] = None
        else:
            age_sec = time.time() - float(pending.get("submitted_at", time.time()))
            ttl_sec = float(eff_settings.get("pending_cancel_seconds", 60.0))
            attempts = int(pending.get("cancel_attempts", 0))
            last_cancel = float(pending.get("last_cancel_at", 0.0))
            order_id = risk.cancel_identity or str(pending.get("order_id") or "").strip()
            cancel_state_now = pending.get("cancel_status")
            cancel_uncertain = cancel_state_now in {
                CancelStatus.SEND_POSSIBLE.value,
                CancelStatus.UNKNOWN.value,
            }
            can_cancel = (
                not cancel_uncertain
                and (risk.cancel_capability == CancelCapability.READY.value or risk.cancel_retry_eligible)
            )
            if (
                order_id
                and age_sec >= ttl_sec
                and can_cancel
                and attempts < MAX_CANCEL_ATTEMPTS
                and (time.time() - last_cancel) >= CANCEL_RETRY_INTERVAL_SECONDS
            ):
                # FIX-R03: Auto-cancel respects stop-strategy execution permission
                if eff_check_execution_allowed is not None:
                    allowed, deny_reason = eff_check_execution_allowed()
                    if not allowed:
                        return {
                            "decision": {
                                "reason": "PENDING_ORDER_ACTIVE",
                                "send_uncertain": risk.send_uncertain,
                                "cancel_blocked": deny_reason,
                                "warnings": reconcile_warnings,
                            }
                        }, None

                prev_cancel_attempts = int(pending.get("cancel_attempts", 0))
                prev_cancel_attempt = int(pending.get("cancel_attempt", 0))
                prev_last_cancel_at = float(pending.get("last_cancel_at", 0.0))
                prev_cancel_status = pending.get("cancel_status")
                cancel_boundary_crossed = False

                def _persist_before_cancel() -> None:
                    nonlocal cancel_boundary_crossed
                    pending["cancel_attempts"] = prev_cancel_attempts + 1
                    pending["cancel_attempt"] = prev_cancel_attempt + 1
                    pending["last_cancel_at"] = time.time()
                    pending["cancel_status"] = CancelStatus.SEND_POSSIBLE.value
                    if store is not None and all_states is not None:
                        try:
                            _save_state_with_short_retry(store, all_states)
                        except Exception as exc:
                            pending["cancel_attempts"] = prev_cancel_attempts
                            pending["cancel_attempt"] = prev_cancel_attempt
                            pending["last_cancel_at"] = prev_last_cancel_at
                            if prev_cancel_status is None:
                                pending.pop("cancel_status", None)
                            else:
                                pending["cancel_status"] = prev_cancel_status
                            raise BridgeError(
                                f"撤单前状态落盘失败，已中止撤单: {exc}",
                                code="E_STATE_PERSIST_FAILED",
                                send_possible=False,
                            ) from exc
                    cancel_boundary_crossed = True

                def _restore_pre_cancel_fields() -> None:
                    pending["cancel_attempts"] = prev_cancel_attempts
                    pending["cancel_attempt"] = prev_cancel_attempt
                    pending["last_cancel_at"] = prev_last_cancel_at
                    if prev_cancel_status is None:
                        pending.pop("cancel_status", None)
                    else:
                        pending["cancel_status"] = prev_cancel_status

                try:
                    c_sig = inspect.signature(bridge.cancel_order)
                    supports_cancel_boundary_cb = "before_cancel_boundary" in c_sig.parameters
                    supports_cancel_allow_cb = "check_execution_allowed" in c_sig.parameters
                except (TypeError, ValueError):
                    supports_cancel_boundary_cb = False
                    supports_cancel_allow_cb = False

                try:
                    cancel_kwargs: dict[str, Any] = {}
                    if supports_cancel_allow_cb and eff_check_execution_allowed is not None:
                        cancel_kwargs["check_execution_allowed"] = eff_check_execution_allowed
                    if supports_cancel_boundary_cb:
                        cancel_kwargs["before_cancel_boundary"] = _persist_before_cancel
                        res = bridge.cancel_order(order_id, **cancel_kwargs)  # type: ignore[call-arg]
                    else:
                        if eff_check_execution_allowed is not None:
                            allowed, deny_reason = eff_check_execution_allowed()
                            if not allowed:
                                raise BridgeError(
                                    f"执行许可已失效: {deny_reason}",
                                    code="E_WH6_PRE_SEND",
                                    send_possible=False,
                                )
                        if not getattr(bridge, "dry_run", False):
                            _persist_before_cancel()
                        res = bridge.cancel_order(order_id, **cancel_kwargs)  # type: ignore[call-arg]
                except BridgeError as exc:
                    is_not_sent = _is_definitely_not_sent_error(exc) and not cancel_boundary_crossed
                    cancel_status = OrderStatus.REJECTED if is_not_sent else OrderStatus.UNKNOWN
                    res = ExecutionResult(
                        ok=False,
                        status=cancel_status,
                        reason=str(exc),
                        order_id=order_id,
                        contract=target_contract,
                        raw_details={
                            "error_code": exc.code,
                            "definitely_not_sent": is_not_sent,
                            "send_possible": not is_not_sent,
                        },
                    )

                raw_cancel = res.raw_details or {}
                if _is_dry_run_diagnostic(res):
                    _restore_pre_cancel_fields()
                    return {
                        "decision": {
                            "reason": "PENDING_ORDER_ACTIVE",
                            "send_uncertain": risk.send_uncertain,
                            "dry_run_cancel": True,
                            "warnings": reconcile_warnings,
                        }
                    }, res

                if (res.ok and res.status == OrderStatus.CANCELED) or res.status == OrderStatus.FILLED:
                    acct_order = next((o for o in (account.orders or []) if o.order_id == order_id), None)
                    raw_filled = raw_cancel.get("filled_quantity")
                    pre_cancel_acct_filled = int(acct_order.filled_quantity) if acct_order is not None else 0
                    partial_qty = max(
                        int(pending.get("filled_qty") or 0),
                        int(raw_filled) if raw_filled is not None else 0,
                        pre_cancel_acct_filled,
                    )
                    if res.status == OrderStatus.FILLED and partial_qty <= 0:
                        partial_qty = int(
                            pending.get("original_qty")
                            or pending.get("quantity")
                            or pending.get("qty")
                            or 0
                        )
                    if partial_qty > 0:
                        p_eff = str(pending.get("effect") or "OPEN").upper()
                        p_dir = str(pending.get("direction") or "LONG").upper()
                        p_side = (
                            ("BUY" if p_dir == "LONG" else "SELL")
                            if p_eff == "OPEN"
                            else ("SELL" if p_dir == "LONG" else "BUY")
                        )
                        p_offset = (
                            "OPEN"
                            if p_eff == "OPEN"
                            else ("CLOSE_TODAY" if pending.get("native_offset") == "CLOSETODAY" else "CLOSE")
                        )
                        trade_key = f"ord-{order_id or pending.get('client_order_id')}"
                        already_recorded = any(
                            f.get("trade_key") == trade_key for f in state.get("fills", [])
                        )
                        open_needs_pos = p_eff == "OPEN" and state.get("position") is None
                        apply_order_fill_to_state(
                            state,
                            contract_id=target_contract,
                            side=p_side,
                            offset=p_offset,
                            filled_qty=partial_qty,
                            trading_day=session.trading_day,
                            trade_key=trade_key,
                            target_meta=pending.get("target"),
                            is_night=is_night,
                            update_position=open_needs_pos,
                        )
                        if not already_recorded and not open_needs_pos:
                            cur_pos = state.get("position")
                            if p_eff == "OPEN" and cur_pos is not None and cur_pos.get("direction") == p_dir:
                                cur_pos["owned"] = max(int(cur_pos.get("owned", 0)), partial_qty)
                            elif p_eff == "REDUCE" and cur_pos is not None:
                                unapplied_reduce = max(0, partial_qty - pre_cancel_acct_filled)
                                if unapplied_reduce > 0:
                                    remaining = int(cur_pos.get("owned", 0)) - unapplied_reduce
                                    if remaining <= 0:
                                        state["position"] = None
                                        state["position_cycle_id"] = None
                                    else:
                                        cur_pos["owned"] = remaining
                    state["pending_order"] = None
                else:
                    raw_filled = raw_cancel.get("filled_quantity")
                    if raw_filled is not None:
                        monotonic_filled = max(int(pending.get("filled_qty") or 0), int(raw_filled))
                        pending["filled_qty"] = monotonic_filled
                        pending["reported_fill_qty"] = max(int(pending.get("reported_fill_qty") or 0), monotonic_filled)
                    if bool(raw_cancel.get("definitely_not_sent")):
                        # Provably not sent before cancel click or verified dismissed -> restore cancel_status
                        if prev_cancel_status is None:
                            pending.pop("cancel_status", None)
                        else:
                            pending["cancel_status"] = prev_cancel_status
                        if raw_cancel.get("error_code") == "E_STATE_PERSIST_FAILED" or (res.reason or "").startswith("INTENT_EXPIRED:"):
                            _restore_pre_cancel_fields()
                    elif raw_cancel.get("cancel_state") == "CANCEL_REQUESTED" or res.reason == "CANCEL_REQUESTED":
                        pending["cancel_status"] = CancelStatus.CALL_RETURNED.value
                    elif res.status == OrderStatus.PARTIAL and raw_cancel.get("cancel_state") != "UNKNOWN":
                        pending["cancel_status"] = CancelStatus.CALL_RETURNED.value
                    else:
                        pending["cancel_status"] = CancelStatus.UNKNOWN.value

                if store is not None and all_states is not None:
                    try:
                        _save_state_with_short_retry(store, all_states)
                        state.pop("persist_error", None)
                    except Exception as exc:
                        reconcile_warnings.append(f"STATE_PERSIST_FAILED:cancel:{exc}")
                        state["persist_error"] = f"撤单后状态写盘失败: {exc}"
                return {
                    "decision": {
                        "reason": "PENDING_TIMEOUT_CANCEL",
                        "order_id": order_id,
                        "warnings": reconcile_warnings,
                    }
                }, res
            return {
                "decision": {
                    "reason": "PENDING_ORDER_ACTIVE",
                    "send_uncertain": risk.send_uncertain,
                    "cancel_uncertain": cancel_uncertain,
                    "warnings": reconcile_warnings,
                }
            }, None

    if state.get("position") is not None:
        prev_pos = state["position"]
        close_before = int(eff_settings.get("close_before_seconds", 20) or 0)
        if in_scheduled_close_window(
            session,
            wall_dt,
            close_before_seconds=close_before,
        ):
            close_lots = int(prev_pos["owned"])
            if eff_check_execution_allowed is not None:
                allowed, deny_reason = eff_check_execution_allowed()
                if not allowed:
                    return {
                        "decision": {
                            "reason": f"EXECUTION_STOPPED:{deny_reason}",
                            "blocked_action": "SCHEDULED_CLOSE",
                            "warnings": reconcile_warnings,
                        }
                    }, None
            if "close_started" not in prev_pos and not getattr(bridge, "dry_run", False):
                prev_pos["close_started"] = str(wall_dt.timestamp())
                prev_pos["exit_target"] = 0
                if is_night and state.get("night_reference"):
                    state["night_reference"]["fallback"] = prev_pos["direction"]
                last_val = price_value(tick.get("last"))
                if last_val is not None:
                    movement = Decimal(str(last_val)) - Decimal(str(prev_pos["theory"]))
                    if prev_pos["direction"] == "SHORT":
                        movement = -movement
                    state["net_loss"] = decimal_text(Decimal(str(state.get("net_loss") or "0")) - movement)
                    state["stop_streak"] = int(state.get("stop_streak") or 0) + 1 if movement < 0 else 0
            if close_lots > 0:
                intents, res = _dispatch_close(
                    state=state,
                    contract_id=target_contract,
                    direction=prev_pos["direction"],
                    close_lots=close_lots,
                    trading_day=session.trading_day,
                    account=account,
                    tick=tick,
                    bridge=bridge,
                    urgent=True,
                    store=store,
                    all_states=all_states,
                    check_execution_allowed=eff_check_execution_allowed,
                )
                if res is not None and (res.raw_details or {}).get("persist_save_error"):
                    reconcile_warnings.append(f"STATE_PERSIST_FAILED:{res.raw_details['persist_save_error']}")
                return {
                    "decision": {"reason": "SCHEDULED_CLOSE", "remaining": 0},
                    "intent": intents[-1] if intents else None,
                    "intents": intents,
                    "warnings": reconcile_warnings,
                }, res

        if eff_check_execution_allowed is not None:
            allowed, deny_reason = eff_check_execution_allowed()
            if not allowed:
                return {
                    "decision": {
                        "reason": f"EXECUTION_STOPPED:{deny_reason}",
                        "blocked_action": "PROTECT",
                        "warnings": reconcile_warnings,
                    }
                }, None

        prev_target = (
            prev_pos["owned"]
            if prev_pos.get("exit_target") is None
            else min(prev_pos["owned"], prev_pos["exit_target"])
        )
        updated_pos, events = protect(prev_pos, tick, eff_settings, eff_spec)
        state["position"] = updated_pos
        selected_exit = _apply_protect_event_side_effects(
            state=state,
            updated_pos=updated_pos,
            events=events,
            tick=tick,
            wall_dt=wall_dt,
            contract_id=target_contract,
            trading_day=session.trading_day,
            eff_spec=eff_spec,
            eff_settings=eff_settings,
            calendar=calendar,
        )
        if selected_exit is not None:
            remaining = selected_exit["remaining"]
            close_lots = (
                int(updated_pos["owned"])
                if remaining == 0
                else max(0, int(prev_target) - int(remaining))
            )
            if close_lots > 0:
                if eff_check_execution_allowed is not None:
                    allowed, deny_reason = eff_check_execution_allowed()
                    if not allowed:
                        return {
                            "decision": {
                                "reason": f"EXECUTION_STOPPED:{deny_reason}",
                                "blocked_action": selected_exit.get("reason"),
                                "warnings": reconcile_warnings,
                            }
                        }, None
                intents, res = _dispatch_close(
                    state=state,
                    contract_id=target_contract,
                    direction=updated_pos["direction"],
                    close_lots=close_lots,
                    trading_day=session.trading_day,
                    account=account,
                    tick=tick,
                    bridge=bridge,
                    urgent=str(selected_exit.get("reason") or "") in _URGENT_CLOSE_REASONS,
                    store=store,
                    all_states=all_states,
                    check_execution_allowed=eff_check_execution_allowed,
                )
                if res is not None and (res.raw_details or {}).get("persist_save_error"):
                    reconcile_warnings.append(f"STATE_PERSIST_FAILED:{res.raw_details['persist_save_error']}")
                return {
                    "decision": selected_exit,
                    "intent": intents[-1] if intents else None,
                    "intents": intents,
                    "warnings": reconcile_warnings,
                }, res
        elif updated_pos.get("exit_target") is not None and int(updated_pos["owned"]) > int(updated_pos["exit_target"]):
            retry_cooldown = float(eff_settings.get("exit_retry_cooldown_seconds", 5.0))
            last_retry = float(state.get("last_exit_retry_at") or 0.0)
            now_ts = time.time()
            if retry_cooldown > 0 and (now_ts - last_retry) < retry_cooldown:
                return {
                    "decision": {
                        "reason": "EXIT_RETRY_COOLDOWN",
                        "remaining": int(updated_pos["exit_target"]),
                    },
                    "warnings": reconcile_warnings,
                }, None
            if eff_check_execution_allowed is not None:
                allowed, deny_reason = eff_check_execution_allowed()
                if not allowed:
                    return {
                        "decision": {
                            "reason": f"EXECUTION_STOPPED:{deny_reason}",
                            "blocked_action": "EXIT_RETRY",
                            "warnings": reconcile_warnings,
                        }
                    }, None
            if not getattr(bridge, "dry_run", False):
                state["last_exit_retry_at"] = now_ts
            close_lots = int(updated_pos["owned"]) - int(updated_pos["exit_target"])
            intents, res = _dispatch_close(
                state=state,
                contract_id=target_contract,
                direction=updated_pos["direction"],
                close_lots=close_lots,
                trading_day=session.trading_day,
                account=account,
                tick=tick,
                bridge=bridge,
                urgent=True,
                store=store,
                all_states=all_states,
                check_execution_allowed=eff_check_execution_allowed,
            )
            if res is not None and (res.raw_details or {}).get("persist_save_error"):
                reconcile_warnings.append(f"STATE_PERSIST_FAILED:{res.raw_details['persist_save_error']}")
            return {
                "decision": {"reason": "EXIT_RETRY", "remaining": int(updated_pos["exit_target"])},
                "intent": intents[-1] if intents else None,
                "intents": intents,
                "warnings": reconcile_warnings,
            }, res
        return {
            "decision": {
                "reason": events[-1]["reason"] if events else "HOLD_PROTECT",
                "events": events,
                "warnings": reconcile_warnings,
            }
        }, None

    if not allow_entry:
        return {
            "decision": {
                "reason": block_entry_reason or "CLOCK_TASK_NO_FRESH_TICK",
                "warnings": reconcile_warnings,
            }
        }, None

    if (
        account.positions is None
        or account.orders is None
        or account.equity is None
        or account.available is None
        or account.risk_ratio is None
    ):
        return {
            "decision": {
                "reason": "ACCOUNT_NOT_READY",
                "warnings": reconcile_warnings,
            }
        }, None

    if not eff_spec.get("enabled", True):
        return {
            "decision": {
                "reason": "SYMBOL_DISABLED",
                "warnings": reconcile_warnings,
            }
        }, None

    _apply_reduce_stops(state, target_contract, session.trading_day, eff_spec, eff_settings, calendar)

    if _daily_orders_exhausted(state, eff_settings, session.trading_day):
        return {
            "decision": {
                "reason": "DAILY_ORDER_LIMIT_REACHED",
                "warnings": reconcile_warnings,
            }
        }, None

    if time.time() < float(state.get("reject_cooldown_until") or 0.0):
        return {
            "decision": {
                "reason": "REJECT_COOLDOWN",
                "consecutive_rejects": int(state.get("consecutive_rejects") or 0),
                "warnings": reconcile_warnings,
            }
        }, None

    eff_open_symbols = (
        open_symbols if open_symbols is not None else len(account.positions or [])
    )
    if not eff_settings.get("participate_auction", False) and session.is_opening_session:
        open_dt = datetime.fromisoformat(eff_open)
        gap_to_open = (open_dt - wall_dt).total_seconds()
        if 0 < gap_to_open <= 300:
            return {
                "decision": {
                    "reason": "AUCTION_DISABLED",
                    "warnings": reconcile_warnings,
                }
            }, None

    decision: dict[str, Any] | None = None
    if eff_settings.get("continuation_entry", False):
        decision = continuation_entry(
            state,
            frame,
            market,
            eff_spec,
            eff_settings,
            active_symbols=max(1, active_symbols),
            open_symbols=eff_open_symbols,
        )
    if decision is None:
        decision = ordinary_entry(
            state,
            frame,
            market,
            eff_spec,
            eff_settings,
            active_symbols=max(1, active_symbols),
            open_symbols=eff_open_symbols,
        )

    if "expiry_days_checked" in decision:
        state["expiry_days_checked"] = decision["expiry_days_checked"]
    if "consume" in decision:
        state["last_signal_bar"] = decision["consume"]
    if decision.get("day_stop"):
        state["day_stop"] = True
        if decision.get("day_stop_reason"):
            state["day_stop_reason"] = decision["day_stop_reason"]
    if decision.get("reason") == "CONTINUATION_ENTRY":
        state["continuation_attempted"] = True

    if decision.get("reason") in {"NORMAL_ENTRY", "CONTINUATION_ENTRY"} and "target" in decision:
        if eff_check_execution_allowed is not None:
            allowed, deny_reason = eff_check_execution_allowed()
            if not allowed:
                return {
                    "decision": {
                        "reason": f"EXECUTION_STOPPED:{deny_reason}",
                        "blocked_action": decision.get("reason"),
                        "warnings": reconcile_warnings,
                    }
                }, None
        target = decision["target"]
        is_dry = bool(getattr(bridge, "dry_run", False))
        prev_last_order_ms = state.get("last_order_ms")
        prev_last_order_dir = state.get("last_order_direction")
        prev_target_count = state.get("target_count")
        if not is_dry:
            state["last_order_ms"] = target["order_ms"]
            state["last_order_direction"] = target["direction"]
            state["target_count"] = int(state.get("target_count", 0)) + 1

        side = "BUY" if target["direction"] == "LONG" else "SELL"
        policy_market = _canonical_policy_market(tick)
        price_proposal = select_price(side, policy_market)

        # Prefer explicit LIMIT at CTP live opponent price whenever available;
        # avoids WH6 terminal "盘面没有对手价！" rejects when switching contracts quickly.
        use_limit = bool(price_proposal.get("allowed"))
        price_type: PriceType = "LIMIT" if use_limit else "OPPONENT"
        price = price_proposal.get("price") if price_type == "LIMIT" else None

        intent = OrderIntent(
            contract=target_contract,
            side=side,
            offset="OPEN",
            quantity=int(target["quantity"]),
            price_type=price_type,
            price=price,
            client_order_id=uuid4().hex[:16],
        )
        res = _submit_order_with_boundary(
            state=state,
            intent=intent,
            account=account,
            bridge=bridge,
            trading_day=session.trading_day,
            target_meta=target,
            entry_kind=decision["reason"],
            is_night=is_night,
            store=store,
            all_states=all_states,
            check_execution_allowed=eff_check_execution_allowed,
        )
        if res.raw_details and res.raw_details.get("persist_save_error"):
            reconcile_warnings.append(f"STATE_PERSIST_FAILED:{res.raw_details['persist_save_error']}")
        if _is_dry_run_diagnostic(res):
            state["last_order_ms"] = prev_last_order_ms
            state["last_order_direction"] = prev_last_order_dir
            if prev_target_count is None:
                state.pop("target_count", None)
            else:
                state["target_count"] = prev_target_count
        return {
            "decision": decision,
            "price_proposal": price_proposal,
            "intent": intent,
            "warnings": reconcile_warnings,
        }, res

    return {"decision": decision, "warnings": reconcile_warnings}, None


class MultiSymbolRunner:
    """Manage a MarketFeed, per-symbol BarAggregator/StateStore, and a TradingBridge."""

    def __init__(
        self,
        *,
        symbols: list[dict[str, Any]],
        settings: dict[str, Any],
        bridge: TradingBridge,
        market_feed: MarketFeed | None = None,
        calendar: TradingCalendar | None = None,
        ctp_front: str = "tcp://182.254.243.31:30011",
        broker_id: str = "9999",
        state_path: str = ".local/wh6-bridge/state.json",
        check_execution_allowed: Callable[[], tuple[bool, str]] | None = None,
    ) -> None:
        self.ctp_front = ctp_front
        self.broker_id = broker_id
        self.settings = settings
        self.bridge = bridge
        self.calendar = calendar
        self.check_execution_allowed = check_execution_allowed
        self.symbols_by_contract = {resolve_contract_id(s): s for s in symbols}
        self.aggregators = {cid: BarAggregator() for cid in self.symbols_by_contract}
        self.store = StateStore(state_path)
        self.state_by_symbol = self.store.load()
        for cid in self.symbols_by_contract:
            self.state_by_symbol.setdefault(cid, default_symbol_state())
        self._last_snapshots: dict[str, MarketQuote] = {}
        self._last_pending_reconcile_mono: float = 0.0
        self._pending_reconcile_interval: float = 2.0
        self._settings_lock = threading.Lock()
        self._pending_settings: dict[str, Any] | None = None
        self.client: MarketFeed = market_feed or create_ctp_market_client(
            ctp_front,
            broker_id=broker_id,
        )

    def update_settings(self, new_settings: dict[str, Any]) -> None:
        """Stage an immutable snapshot of trade settings to be swapped atomically before the next step."""
        with self._settings_lock:
            self._pending_settings = dict(new_settings)

    def _consume_pending_settings(self) -> None:
        with self._settings_lock:
            if self._pending_settings is not None:
                self.settings = self._pending_settings
                self._pending_settings = None

    def _active_contracts(self) -> list[str]:
        return [
            cid
            for cid, spec in self.symbols_by_contract.items()
            if spec.get("enabled", True)
            or self.state_by_symbol.get(cid, {}).get("position") is not None
            or self.state_by_symbol.get(cid, {}).get("pending_order") is not None
        ]

    def start(self) -> None:
        try:
            self.bridge.connect()
        except BridgeError as exc:
            if exc.code == "E_WH6_ACCOUNT_MISMATCH":
                raise
        self.client.start(self._active_contracts())

    @staticmethod
    def _build_event_telemetry(
        cid: str,
        spec: dict[str, Any],
        snap: MarketQuote | None,
        st: dict[str, Any],
        agg: BarAggregator,
        session: SessionWindow,
    ) -> dict[str, Any]:
        triggers: dict[str, str] = {}
        amplitude: str | None = None
        geom_limit_text: str | None = None
        try:
            open_off = Decimal(str(spec.get("open_offset", "0")))
            stop_off = Decimal(str(spec.get("stop_offset", "0")))
            if open_off > 0 and stop_off > 0:
                geom_limit_text = decimal_text(geometry_limit(open_off, stop_off))
            if snap is not None and snap.day_high is not None and snap.day_low is not None:
                dh = Decimal(str(snap.day_high))
                dl = Decimal(str(snap.day_low))
                if dh > 0 and dl > 0 and dh >= dl:
                    amplitude = decimal_text(dh - dl)
                    if open_off > 0:
                        lines = trigger_prices(dh, dl, open_off)
                        triggers = {
                            "LONG": decimal_text(lines["LONG"]),
                            "SHORT": decimal_text(lines["SHORT"]),
                        }
        except Exception:
            pass

        bars_raw = list(agg.completed[-59:])
        if agg.current is not None:
            bars_raw.append(agg.current)
        bars: list[tuple[int, str, str, str, str]] = []
        for bar in bars_raw:
            try:
                dt = datetime.strptime(bar.minute_key, "%Y-%m-%d %H:%M").replace(tzinfo=_BEIJING)
                minute_epoch = int(dt.timestamp()) // 60
                bars.append(
                    (
                        minute_epoch,
                        decimal_text(Decimal(str(bar.open))),
                        decimal_text(Decimal(str(bar.high))),
                        decimal_text(Decimal(str(bar.low))),
                        decimal_text(Decimal(str(bar.close))),
                    )
                )
            except Exception:
                continue

        pos = st.get("position")
        return {
            "bid1": snap.bid1 if snap is not None else None,
            "ask1": snap.ask1 if snap is not None else None,
            "day_high": snap.day_high if snap is not None else None,
            "day_low": snap.day_low if snap is not None else None,
            "upper_limit": snap.upper_limit if snap is not None else None,
            "lower_limit": snap.lower_limit if snap is not None else None,
            "quote_time": snap.source_time_utc if snap is not None else None,
            "trigger_prices": triggers,
            "geometry_limit": geom_limit_text,
            "amplitude": amplitude,
            "bars": bars,
            "strategy_state": {
                "position": dict(pos) if isinstance(pos, dict) else None,
                "day_stop": bool(st.get("day_stop", False)),
                "day_stop_reason": st.get("day_stop_reason"),
                "net_loss": str(st.get("net_loss") or "0"),
                "stop_streak": int(st.get("stop_streak") or 0),
                "target_count": int(st.get("target_count") or 0),
                "daily_orders_count": int(st.get("daily_orders_count") or 0),
                "pending_order": dict(st["pending_order"]) if isinstance(st.get("pending_order"), dict) else None,
                "need_hyst": bool(st.get("need_hyst", False)),
                "hyst_armed": bool(st.get("hyst_armed", False)),
                "trading_day": st.get("trading_day"),
            },
            "session": {
                "trading_day": session.trading_day,
                "open": session.session_open,
                "close": session.session_close,
            },
        }

    @staticmethod
    def _has_unconfirmed_open_occupancy(
        state_by_symbol: dict[str, dict[str, Any]],
        account: AccountSnapshot,
    ) -> bool:
        """Return True when any symbol holds an unconfirmed OPEN pending order not yet reflected in account."""
        seen_order_ids = {
            (o.order_id or "").strip()
            for o in (account.orders or [])
            if (o.order_id or "").strip()
        }
        seen_client_ids = {
            (o.client_order_id or "").strip()
            for o in (account.orders or [])
            if (o.client_order_id or "").strip()
        }
        for st in state_by_symbol.values():
            pending = st.get("pending_order")
            if not isinstance(pending, dict):
                continue
            if str(pending.get("effect") or "").upper() != "OPEN":
                continue
            risk = order_risk(pending)
            if risk.execution_resolved:
                continue
            if risk.send_uncertain:
                return True
            oid = str(pending.get("order_id") or pending.get("native_id") or "").strip()
            cid = str(pending.get("client_order_id") or pending.get("child_order_id") or "").strip()
            if not oid and (not cid or cid not in seen_client_ids):
                return True
            if oid and oid not in seen_order_ids and (not cid or cid not in seen_client_ids):
                return True
        return False

    @staticmethod
    def _compute_unconfirmed_open_occupancy(
        state_by_symbol: dict[str, dict[str, Any]],
        account: AccountSnapshot,
        symbols_by_contract: dict[str, dict[str, Any]],
    ) -> tuple[Decimal, int, bool]:
        """Compute worst-case remaining margin & symbol occupancy for unconfirmed OPEN pendings.

        Deduplicates against orders and positions already reflected in ``account`` so unrelated
        contracts are not unconditionally frozen by a single contract's UNKNOWN pending order.
        Returns ``(extra_pending_margin, extra_open_symbols, indeterminate)``.
        """
        seen_order_ids = {
            (o.order_id or "").strip()
            for o in (account.orders or [])
            if (o.order_id or "").strip()
        }
        seen_client_ids = {
            (o.client_order_id or "").strip()
            for o in (account.orders or [])
            if (o.client_order_id or "").strip()
        }
        open_pos_contracts = {
            p.contract.strip().upper(): int(p.total_qty)
            for p in (account.positions or [])
            if p.total_qty > 0
        }
        extra_margin = Decimal("0")
        extra_symbols: set[str] = set()
        indeterminate = False

        for contract_id, st in state_by_symbol.items():
            pending = st.get("pending_order")
            if not isinstance(pending, dict):
                continue
            if str(pending.get("effect") or "").upper() != "OPEN":
                continue
            risk = order_risk(pending)
            if risk.execution_resolved:
                continue
            oid = str(pending.get("order_id") or pending.get("native_id") or "").strip()
            cid = str(pending.get("client_order_id") or pending.get("child_order_id") or "").strip()
            already_in_orders = (bool(oid) and oid in seen_order_ids) or (bool(cid) and cid in seen_client_ids)
            if already_in_orders:
                continue
            orig_qty = int(pending.get("original_qty") or pending.get("quantity") or pending.get("qty") or 0)
            filled_qty = int(pending.get("filled_qty") or 0)
            norm_cid = contract_id.strip().upper()
            pos_qty = open_pos_contracts.get(norm_cid, 0)
            # Worst-case remaining open qty not yet reflected in account positions
            remaining_qty = max(0, orig_qty - max(filled_qty, pos_qty))
            if remaining_qty <= 0:
                continue
            if norm_cid not in open_pos_contracts:
                extra_symbols.add(norm_cid)
            spec = symbols_by_contract.get(contract_id) or {}
            mpl_raw = spec.get("margin_per_lot") or pending.get("margin_per_lot")
            if mpl_raw is not None:
                try:
                    mpl = Decimal(str(mpl_raw))
                    if mpl > 0:
                        extra_margin += mpl * remaining_qty
                        continue
                except Exception:
                    pass
            # Conservative fallback estimate using contract multiplier * price * 15%
            mult_raw = spec.get("multiplier")
            target_meta = pending.get("target") or {}
            ref_price_raw = pending.get("limit_price") or target_meta.get("theory")
            if mult_raw is not None and ref_price_raw is not None:
                try:
                    mult = Decimal(str(mult_raw))
                    ref_p = Decimal(str(ref_price_raw))
                    if mult > 0 and ref_p > 0:
                        extra_margin += ref_p * mult * Decimal("0.15") * remaining_qty
                        continue
                except Exception:
                    pass
            indeterminate = True

        return extra_margin, len(extra_symbols), indeterminate

    @staticmethod
    def _is_pending_uncertain(pending: Any) -> bool:
        if not isinstance(pending, dict):
            return False
        if order_risk(pending).send_uncertain:
            return True
        return str(pending.get("cancel_status") or "").upper() in {"SEND_POSSIBLE", "UNKNOWN"}

    def _sync_bridge_reconciliation_state(self, resolved_contracts: list[str]) -> None:
        """Notify Bridge when Core has resolved uncertain pending orders so channel flags auto-clear."""
        notify_fn = getattr(self.bridge, "notify_core_reconciled", None)
        if not callable(notify_fn):
            return
        has_remaining_unknown = any(
            self._is_pending_uncertain(st.get("pending_order"))
            for st in self.state_by_symbol.values()
        )
        notify_fn(
            resolved_contracts=resolved_contracts,
            has_remaining_unknown=has_remaining_unknown,
        )

    def reconcile_now(self, *, now: datetime | None = None) -> list[dict[str, Any]]:
        """Immediately query account snapshot and reconcile all symbols with pending orders or positions."""
        wall_dt = (now or datetime.now(_BEIJING)).astimezone(_BEIJING)
        account = self.bridge.get_account()
        resolved_contracts: list[str] = []
        events: list[dict[str, Any]] = []
        for cid, st in self.state_by_symbol.items():
            if st.get("pending_order") is None and st.get("position") is None:
                continue
            had_pending = st.get("pending_order") is not None
            session = resolve_session_window(cid, wall_dt, calendar=self.calendar)
            reconcile_day = st.get("trading_day") or session.trading_day
            warns = reconcile_symbol_state(st, cid, account, trading_day=reconcile_day)
            if had_pending and (
                st.get("pending_order") is None
                or any(w.startswith("PENDING_BOUND:") for w in warns)
            ):
                resolved_contracts.append(cid)
            spec = self.symbols_by_contract.get(cid)
            if spec is not None:
                agg = self.aggregators[cid]
                last_snap = self._last_snapshots.get(cid)
                events.append(
                    {
                        "contract_id": cid,
                        "last": last_snap.last if last_snap is not None else None,
                        "outcome": {
                            "decision": {"action": "HOLD", "reason": "RECONCILE_NOW"},
                            "warnings": warns,
                        },
                        "exec_result": None,
                        **self._build_event_telemetry(cid, spec, last_snap, st, agg, session),
                    }
                )
        self._sync_bridge_reconciliation_state(resolved_contracts)
        try:
            _save_state_with_short_retry(self.store, self.state_by_symbol)
        except Exception:
            pass
        return events

    def step(
        self,
        *,
        session_open: str | None = None,
        session_close: str | None = None,
        now: datetime | None = None,
    ) -> list[dict[str, Any]]:
        self._consume_pending_settings()
        self.client.poll_supervision()
        snaps = self.client.drain_snapshots()
        wall_dt = (now or datetime.now(_BEIJING)).astimezone(_BEIJING)
        eff_settings = _effective_settings(self.settings)

        # Separate clock-driven tasks from tick-driven tasks: every managed contract
        # without a fresh tick in this batch is still checked for scheduled close,
        # exit retry, pending-order timeout cancellation, and periodic pending/UNKNOWN reconciliation.
        snapped_contracts = {
            snap.contract_id for snap in snaps if snap.contract_id in self.symbols_by_contract
        }
        close_before = int(eff_settings.get("close_before_seconds", 20) or 0)
        ttl_sec = float(eff_settings.get("pending_cancel_seconds", 60.0))
        now_mono = time.monotonic()
        pending_reconcile_due = (now_mono - self._last_pending_reconcile_mono) >= self._pending_reconcile_interval
        due_contracts: list[str] = []
        for cid, st in self.state_by_symbol.items():
            if cid not in self.symbols_by_contract or cid in snapped_contracts:
                continue
            pos = st.get("position")
            pending = st.get("pending_order")
            if pos is not None:
                sess = resolve_session_window(cid, wall_dt, calendar=self.calendar)
                if in_scheduled_close_window(sess, wall_dt, close_before_seconds=close_before):
                    due_contracts.append(cid)
                    continue
                if pos.get("exit_target") is not None and int(pos["owned"]) > int(pos["exit_target"]):
                    due_contracts.append(cid)
                    continue
            if pending is not None:
                if (time.time() - float(pending.get("submitted_at", time.time()))) >= ttl_sec or pending_reconcile_due:
                    due_contracts.append(cid)

        if not snapped_contracts and not due_contracts:
            return []

        if pending_reconcile_due:
            self._last_pending_reconcile_mono = now_mono

        account = self.bridge.get_account()
        active_count = max(
            1,
            sum(
                1
                for cid, s in self.symbols_by_contract.items()
                if s.get("enabled", True) and not self.state_by_symbol[cid].get("day_stop")
            ),
        )
        open_count = len({p.contract for p in (account.positions or []) if p.total_qty > 0})

        # Prioritize protection/exit/pending symbols before flat symbols that may increase risk
        priority_snaps = [
            s for s in snaps
            if s.contract_id in self.symbols_by_contract
            and (
                self.state_by_symbol[s.contract_id].get("position") is not None
                or self.state_by_symbol[s.contract_id].get("pending_order") is not None
            )
        ]
        flat_snaps = [
            s for s in snaps
            if s.contract_id in self.symbols_by_contract
            and self.state_by_symbol[s.contract_id].get("position") is None
            and self.state_by_symbol[s.contract_id].get("pending_order") is None
        ]
        ordered_snaps = priority_snaps + flat_snaps

        events: list[dict[str, Any]] = []
        resolved_contracts: list[str] = []
        account_dirty = False
        for snap in ordered_snaps:
            spec = self.symbols_by_contract.get(snap.contract_id)
            if spec is None:
                continue
            self._last_snapshots[snap.contract_id] = snap
            agg = self.aggregators[snap.contract_id]
            if snap.last and snap.source_time_utc:
                dt = datetime.fromisoformat(
                    snap.source_time_utc.replace("Z", "+00:00")
                ).astimezone(_BEIJING)
                agg.update(float(snap.last), dt)
            st = self.state_by_symbol[snap.contract_id]
            had_uncertain_pending = self._is_pending_uncertain(st.get("pending_order"))
            is_risk_increasing_candidate = (
                st.get("position") is None and st.get("pending_order") is None
            )
            if is_risk_increasing_candidate and account_dirty:
                account = self.bridge.get_account()
                open_count = len({p.contract for p in (account.positions or []) if p.total_qty > 0})
                account_dirty = False

            allow_this_entry = True
            block_reason: str | None = None
            extra_pending_margin = Decimal("0")
            effective_open_symbols = open_count
            if is_risk_increasing_candidate:
                extra_pending_margin, extra_open_syms, occ_indeterminate = (
                    self._compute_unconfirmed_open_occupancy(
                        self.state_by_symbol,
                        account,
                        self.symbols_by_contract,
                    )
                )
                effective_open_symbols = open_count + extra_open_syms
                if occ_indeterminate:
                    allow_this_entry = False
                    block_reason = "PENDING_OCCUPANCY_UNCONFIRMED"

            session = resolve_session_window(
                snap.contract_id,
                wall_dt,
                calendar=self.calendar,
            )
            frame = {"wall_time": wall_dt.isoformat()}
            outcome, exec_res = run_once(
                state=st,
                snapshot=snap,
                account=account,
                frame=frame,
                spec=spec,
                settings=self.settings,
                bridge=self.bridge,
                session_open=session_open or session.session_open,
                session_close=session_close or session.session_close,
                multiplier=str(spec["multiplier"]),
                contract_id=snap.contract_id,
                candle_id=agg.current.minute_key if agg.current else None,
                session_window=session,
                calendar=self.calendar,
                active_symbols=active_count,
                open_symbols=effective_open_symbols,
                pending_margin=decimal_text(extra_pending_margin),
                allow_entry=allow_this_entry,
                block_entry_reason=block_reason,
                store=self.store,
                all_states=self.state_by_symbol,
                check_execution_allowed=self.check_execution_allowed,
            )
            if had_uncertain_pending:
                if not self._is_pending_uncertain(st.get("pending_order")):
                    resolved_contracts.append(snap.contract_id)
            if exec_res is not None:
                account_dirty = True
            events.append(
                {
                    "contract_id": snap.contract_id,
                    "last": snap.last,
                    "outcome": outcome,
                    "exec_result": exec_res,
                    **self._build_event_telemetry(snap.contract_id, spec, snap, st, agg, session),
                }
            )

        if due_contracts:
            if account_dirty:
                account = self.bridge.get_account()
                open_count = len({p.contract for p in (account.positions or []) if p.total_qty > 0})
                account_dirty = False
            for cid in due_contracts:
                spec = self.symbols_by_contract[cid]
                st = self.state_by_symbol[cid]
                had_uncertain_pending = self._is_pending_uncertain(st.get("pending_order"))
                agg = self.aggregators[cid]
                session = resolve_session_window(cid, wall_dt, calendar=self.calendar)
                last_snap = self._last_snapshots.get(cid)
                outcome, exec_res = run_once(
                    state=st,
                    snapshot=last_snap,
                    account=account,
                    frame={"wall_time": wall_dt.isoformat()},
                    spec=spec,
                    settings=self.settings,
                    bridge=self.bridge,
                    session_open=session_open or session.session_open,
                    session_close=session_close or session.session_close,
                    multiplier=str(spec["multiplier"]),
                    contract_id=cid,
                    candle_id=agg.current.minute_key if agg.current else None,
                    session_window=session,
                    calendar=self.calendar,
                    active_symbols=active_count,
                    open_symbols=open_count,
                    allow_entry=False,
                    store=self.store,
                    all_states=self.state_by_symbol,
                    check_execution_allowed=self.check_execution_allowed,
                )
                if had_uncertain_pending:
                    if not self._is_pending_uncertain(st.get("pending_order")):
                        resolved_contracts.append(cid)
                if exec_res is not None:
                    account_dirty = True
                events.append(
                    {
                        "contract_id": cid,
                        "last": last_snap.last if last_snap is not None else None,
                        "outcome": outcome,
                        "exec_result": exec_res,
                        **self._build_event_telemetry(cid, spec, last_snap, st, agg, session),
                    }
                )

        self._sync_bridge_reconciliation_state(resolved_contracts)

        try:
            _save_state_with_short_retry(self.store, self.state_by_symbol)
            for st in self.state_by_symbol.values():
                if isinstance(st, dict):
                    st.pop("persist_error", None)
        except Exception as exc:
            err_msg = f"步骤末尾状态写盘失败: {exc}"
            for ev in events:
                cid = ev.get("contract_id")
                if cid in self.state_by_symbol:
                    self.state_by_symbol[cid]["persist_error"] = err_msg
                out = ev.get("outcome")
                if isinstance(out, dict):
                    warns = out.setdefault("warnings", [])
                    if isinstance(warns, list):
                        warns.append(f"STATE_PERSIST_FAILED:{err_msg}")
        return events

    def stop(self) -> None:
        self.store.save(self.state_by_symbol)
        self.client.close()
