"""Bridge-agnostic Strategy Core runtime orchestrator aligned with OnlineTrader."""

from __future__ import annotations

from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
import inspect
from pathlib import Path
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
    Side,
    TradingBridge,
    is_terminal_order_status,
)
from strategy_core.domain.values import decimal_text
from strategy_core.dsv.entry_rules import geometry_limit, trigger_prices
from strategy_core.dsv.transition import continuation_entry, ordinary_entry, price_value, protect
from strategy_core.errors import TraderError
from strategy_core.execution.order_risk import (
    CANCEL_RETRY_INTERVAL_SECONDS,
    MAX_CANCEL_ATTEMPTS,
    order_risk,
)
from strategy_core.execution.policy import select_price
from strategy_core.execution.types import BrokerOrderState, CancelCapability, CancelStatus, SendState
from strategy_core.market.ctp_adapter import create_ctp_market_client, snapshot_to_dsv_tick
from strategy_core.runtime.bars import BarAggregator
from strategy_core.runtime.context_helpers import (
    _DEFAULT_SYMBOL_SPEC,
    _DEFAULT_TRADE_SETTINGS,
    _apply_reduce_stops,
    _canonical_policy_market,
    _daily_orders_exhausted,
    _effective_settings,
    _effective_spec,
    _increment_daily_order_count,
    _resolve_days_to_expiry,
    _roll_day_if_needed,
    _update_night_reference,
    build_market_context,
    default_symbol_spec,
    default_trade_settings,
    resolve_contract_id,
)
from strategy_core.runtime.order_dispatch import (
    _DEFINITELY_NOT_SENT_ERROR_CODES,
    _SKIP_OPEN_REJECT_ERROR_CODES,
    _URGENT_CLOSE_REASONS,
    _apply_protect_event_side_effects,
    _build_pending_payload,
    _dispatch_close,
    _is_definitely_not_sent_error,
    _is_dry_run_diagnostic,
    _plan_close_offsets,
    _record_order_outcome,
    _save_state_with_short_retry,
    _submit_order_with_boundary,
)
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
    allow_convergence: bool = False,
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
    wall_dt = datetime.fromisoformat(frame.get("wall_time") or datetime.now(_BEIJING).isoformat())
    session = session_window or resolve_session_window(target_contract, wall_dt, calendar=calendar)
    eff_open = session_open or session.session_open
    eff_close = session_close or session.session_close
    is_night = is_night_session(datetime.fromisoformat(eff_open))
    calendar_unknown = session.from_calendar and session.calendar_status != "COMPLETE"
    in_break = session.is_break or (not session.from_calendar and is_in_trading_break(target_contract, wall_dt))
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
        now_ts=wall_dt.timestamp(),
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
        sync_missing = bool(pending.get("sync_missing", False)) or account is None or account.orders is None
        risk = order_risk(pending, sync_missing=sync_missing)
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
            can_cancel = risk.cancel_capability == CancelCapability.READY.value or risk.cancel_retry_eligible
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
                        res = bridge.cancel_order(order_id, **cancel_kwargs)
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
                        res = bridge.cancel_order(order_id, **cancel_kwargs)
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
                            pending.get("original_qty") or pending.get("quantity") or pending.get("qty") or 0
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
                        already_recorded = any(f.get("trade_key") == trade_key for f in state.get("fills", []))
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
                        if raw_cancel.get("error_code") == "E_STATE_PERSIST_FAILED" or (res.reason or "").startswith(
                            "INTENT_EXPIRED:"
                        ):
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
                intents, close_res = _dispatch_close(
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
                if close_res is not None and (close_res.raw_details or {}).get("persist_save_error"):
                    reconcile_warnings.append(f"STATE_PERSIST_FAILED:{close_res.raw_details['persist_save_error']}")
                return {
                    "decision": {"reason": "SCHEDULED_CLOSE", "remaining": 0},
                    "intent": intents[-1] if intents else None,
                    "intents": intents,
                    "warnings": reconcile_warnings,
                }, close_res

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
            close_lots = int(updated_pos["owned"]) if remaining == 0 else max(0, int(prev_target) - int(remaining))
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
                intents, close_res = _dispatch_close(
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
                if close_res is not None and (close_res.raw_details or {}).get("persist_save_error"):
                    reconcile_warnings.append(f"STATE_PERSIST_FAILED:{close_res.raw_details['persist_save_error']}")
                return {
                    "decision": selected_exit,
                    "intent": intents[-1] if intents else None,
                    "intents": intents,
                    "warnings": reconcile_warnings,
                }, close_res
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
            intents, close_res = _dispatch_close(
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
            if close_res is not None and (close_res.raw_details or {}).get("persist_save_error"):
                reconcile_warnings.append(f"STATE_PERSIST_FAILED:{close_res.raw_details['persist_save_error']}")
            return {
                "decision": {"reason": "EXIT_RETRY", "remaining": int(updated_pos["exit_target"])},
                "intent": intents[-1] if intents else None,
                "intents": intents,
                "warnings": reconcile_warnings,
            }, close_res
        elif allow_convergence and account.positions is not None and account.orders is not None:
            can_converge = eff_check_execution_allowed is None or eff_check_execution_allowed()[0]
            if can_converge:
                norm_target = target_contract.strip().upper()
                opp_pos = next(
                    (
                        p
                        for p in account.positions
                        if p.contract.strip().upper() == norm_target
                        and int(p.total_qty) > 0
                        and p.direction != updated_pos["direction"]
                    ),
                    None,
                )
                if opp_pos is not None:
                    now_ts = wall_dt.timestamp()
                    reduce_cd_until = float(state.get("ttl_reduce_cooldown_until") or 0.0)
                    last_conv = float(state.get("last_converge_retry_at") or 0.0)
                    conv_retry_cd = float(eff_settings.get("exit_retry_cooldown_seconds", 5.0))
                    if now_ts >= reduce_cd_until and (conv_retry_cd <= 0 or (now_ts - last_conv) >= conv_retry_cd):
                        if not getattr(bridge, "dry_run", False):
                            state["last_converge_retry_at"] = now_ts
                        conv_intents, conv_res = _dispatch_close(
                            state=state,
                            contract_id=target_contract,
                            direction=opp_pos.direction,
                            close_lots=int(opp_pos.total_qty),
                            trading_day=session.trading_day,
                            account=account,
                            tick=tick,
                            bridge=bridge,
                            urgent=True,
                            store=store,
                            all_states=all_states,
                            check_execution_allowed=eff_check_execution_allowed,
                        )
                        if conv_res is not None and (conv_res.raw_details or {}).get("persist_save_error"):
                            reconcile_warnings.append(
                                f"STATE_PERSIST_FAILED:{conv_res.raw_details['persist_save_error']}"
                            )
                        return {
                            "decision": {
                                "reason": "CONVERGE_EXCESS_POS",
                                "direction": opp_pos.direction,
                                "lots": int(opp_pos.total_qty),
                            },
                            "intent": conv_intents[-1] if conv_intents else None,
                            "intents": conv_intents,
                            "warnings": reconcile_warnings,
                        }, conv_res
        return {
            "decision": {
                "reason": events[-1]["reason"] if events else "HOLD_PROTECT",
                "events": events,
                "warnings": reconcile_warnings,
            }
        }, None

    if allow_convergence and account.positions is not None and account.orders is not None:
        can_converge = eff_check_execution_allowed is None or eff_check_execution_allowed()[0]
        if can_converge:
            norm_target = target_contract.strip().upper()
            expected_dir = state["position"]["direction"] if state.get("position") is not None else None
            excess_pos = next(
                (
                    p
                    for p in account.positions
                    if p.contract.strip().upper() == norm_target
                    and int(p.total_qty) > 0
                    and (expected_dir is None or p.direction != expected_dir)
                ),
                None,
            )
            if excess_pos is not None:
                now_ts = wall_dt.timestamp()
                reduce_cd_until = float(state.get("ttl_reduce_cooldown_until") or 0.0)
                last_conv = float(state.get("last_converge_retry_at") or 0.0)
                conv_retry_cd = float(eff_settings.get("exit_retry_cooldown_seconds", 5.0))
                if now_ts >= reduce_cd_until and (conv_retry_cd <= 0 or (now_ts - last_conv) >= conv_retry_cd):
                    if not getattr(bridge, "dry_run", False):
                        state["last_converge_retry_at"] = now_ts
                    conv_intents, conv_res = _dispatch_close(
                        state=state,
                        contract_id=target_contract,
                        direction=excess_pos.direction,
                        close_lots=int(excess_pos.total_qty),
                        trading_day=session.trading_day,
                        account=account,
                        tick=tick,
                        bridge=bridge,
                        urgent=True,
                        store=store,
                        all_states=all_states,
                        check_execution_allowed=eff_check_execution_allowed,
                    )
                    if conv_res is not None and (conv_res.raw_details or {}).get("persist_save_error"):
                        reconcile_warnings.append(f"STATE_PERSIST_FAILED:{conv_res.raw_details['persist_save_error']}")
                    return {
                        "decision": {
                            "reason": "CONVERGE_EXCESS_POS",
                            "direction": excess_pos.direction,
                            "lots": int(excess_pos.total_qty),
                        },
                        "intent": conv_intents[-1] if conv_intents else None,
                        "intents": conv_intents,
                        "warnings": reconcile_warnings,
                    }, conv_res

    if not allow_entry:
        return {
            "decision": {
                "reason": block_entry_reason or "CLOCK_TASK_NO_FRESH_TICK",
                "warnings": reconcile_warnings,
            }
        }, None

    ttl_open_cd_until = float(state.get("ttl_open_cooldown_until") or 0.0)
    if wall_dt.timestamp() < ttl_open_cd_until:
        return {
            "decision": {
                "reason": "TTL_OPEN_COOLDOWN",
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

    eff_open_symbols = open_symbols if open_symbols is not None else len(account.positions or [])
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

        side: Side = "BUY" if target["direction"] == "LONG" else "SELL"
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
        state_path: str | Path = ".local/wh6-bridge/state.json",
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
        self.store = StateStore(state_path, backup_interval_seconds=300.0)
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
        seen_order_ids = {(o.order_id or "").strip() for o in (account.orders or []) if (o.order_id or "").strip()}
        seen_client_ids = {
            (o.client_order_id or "").strip() for o in (account.orders or []) if (o.client_order_id or "").strip()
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
        seen_order_ids = {(o.order_id or "").strip() for o in (account.orders or []) if (o.order_id or "").strip()}
        seen_client_ids = {
            (o.client_order_id or "").strip() for o in (account.orders or []) if (o.client_order_id or "").strip()
        }
        open_pos_contracts = {
            p.contract.strip().upper(): int(p.total_qty) for p in (account.positions or []) if p.total_qty > 0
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
            self._is_pending_uncertain(st.get("pending_order")) for st in self.state_by_symbol.values()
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
            if had_pending and (st.get("pending_order") is None or any(w.startswith("PENDING_BOUND:") for w in warns)):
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
        snapped_contracts = {snap.contract_id for snap in snaps if snap.contract_id in self.symbols_by_contract}
        close_before = int(eff_settings.get("close_before_seconds", 20) or 0)
        ttl_sec = float(eff_settings.get("pending_cancel_seconds", 60.0))
        now_mono = time.monotonic()
        pending_reconcile_due = (now_mono - self._last_pending_reconcile_mono) >= self._pending_reconcile_interval
        due_contracts: list[str] = []
        urgent_close_contracts: list[str] = []
        for cid, st in self.state_by_symbol.items():
            if cid not in self.symbols_by_contract or cid in snapped_contracts:
                continue
            pos = st.get("position")
            pending = st.get("pending_order")
            if pos is not None:
                sess = resolve_session_window(cid, wall_dt, calendar=self.calendar)
                if in_scheduled_close_window(sess, wall_dt, close_before_seconds=close_before):
                    urgent_close_contracts.append(cid)
                    continue
                if pos.get("exit_target") is not None and int(pos["owned"]) > int(pos["exit_target"]):
                    due_contracts.append(cid)
                    continue
            if pending is not None:
                if (time.time() - float(pending.get("submitted_at", time.time()))) >= ttl_sec or pending_reconcile_due:
                    due_contracts.append(cid)

        # Always run scheduled tail-close contracts FIRST so they are never starved by normal tick processing.
        due_contracts = urgent_close_contracts + due_contracts

        if not snapped_contracts and not due_contracts:
            return []

        if pending_reconcile_due:
            self._last_pending_reconcile_mono = now_mono

        account = self.bridge.get_account()
        # Also include managed contracts with untracked/opposite broker positions even without a fresh tick.
        if account.positions is not None and account.orders is not None:
            for cid, st in self.state_by_symbol.items():
                if cid not in self.symbols_by_contract or cid in snapped_contracts or cid in due_contracts:
                    continue
                if st.get("pending_order") is not None:
                    continue
                exp_dir = st["position"]["direction"] if st.get("position") is not None else None
                norm_cid = cid.strip().upper()
                has_excess = any(
                    p.contract.strip().upper() == norm_cid
                    and int(p.total_qty) > 0
                    and (exp_dir is None or p.direction != exp_dir)
                    for p in account.positions
                )
                if has_excess:
                    due_contracts.append(cid)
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
            s
            for s in snaps
            if s.contract_id in self.symbols_by_contract
            and (
                self.state_by_symbol[s.contract_id].get("position") is not None
                or self.state_by_symbol[s.contract_id].get("pending_order") is not None
            )
        ]
        flat_snaps = [
            s
            for s in snaps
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
                dt = datetime.fromisoformat(snap.source_time_utc.replace("Z", "+00:00")).astimezone(_BEIJING)
                agg.update(float(snap.last), dt)
            st = self.state_by_symbol[snap.contract_id]
            had_uncertain_pending = self._is_pending_uncertain(st.get("pending_order"))
            is_risk_increasing_candidate = st.get("position") is None and st.get("pending_order") is None
            if is_risk_increasing_candidate and account_dirty:
                account = self.bridge.get_account()
                open_count = len({p.contract for p in (account.positions or []) if p.total_qty > 0})
                account_dirty = False

            allow_this_entry = True
            block_reason: str | None = None
            extra_pending_margin = Decimal("0")
            effective_open_symbols = open_count
            if is_risk_increasing_candidate:
                extra_pending_margin, extra_open_syms, occ_indeterminate = self._compute_unconfirmed_open_occupancy(
                    self.state_by_symbol,
                    account,
                    self.symbols_by_contract,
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
                allow_convergence=True,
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
                    allow_convergence=True,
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
            _save_state_with_short_retry(self.store, self.state_by_symbol, force=False)
            for st in self.state_by_symbol.values():
                if isinstance(st, dict):
                    st.pop("persist_error", None)
        except Exception as exc:
            err_msg = f"步骤末尾状态写盘失败: {exc}"
            for ev in events:
                cid = str(ev.get("contract_id") or "")
                if cid and cid in self.state_by_symbol:
                    self.state_by_symbol[cid]["persist_error"] = err_msg
                out = ev.get("outcome")
                if isinstance(out, dict):
                    warns = out.setdefault("warnings", [])
                    if isinstance(warns, list):
                        warns.append(f"STATE_PERSIST_FAILED:{err_msg}")
        return events

    def stop(self) -> None:
        self.store.save(self.state_by_symbol, force=True, force_backup=True)
        self.client.close()
