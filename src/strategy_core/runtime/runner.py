"""Bridge-agnostic Strategy Core runtime orchestrator aligned with OnlineTrader."""

from __future__ import annotations

from dataclasses import dataclass, field, replace
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
import json
import logging
from pathlib import Path
import threading
import time
from typing import Any, Callable, Mapping
from uuid import uuid4

_logger = logging.getLogger("wh_helper.strategy_runner")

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
from strategy_core.dsv.transition import (
    continuation_entry,
    evaluate_entry_timing_window,
    evaluate_quote_age_reason,
    ordinary_entry,
    price_value,
    protect,
)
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
from strategy_core.runtime.reconcile_coordinator import (
    CANCEL_SEND_POSSIBLE_RECHECK_SECONDS,
    evaluate_cancel_recovery,
    is_pending_uncertain as _coord_is_pending_uncertain,
    plan_reconciliation,
)
from strategy_core.runtime.context_helpers import (
    _DEFAULT_SYMBOL_SPEC,
    _DEFAULT_TRADE_SETTINGS,
    _apply_reduce_stops,
    _build_entry_price_contexts,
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
    evaluate_quote_admissibility,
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
    _is_pre_send_local_block,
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
from strategy_core.scheduling.sessions import trading_session_segment
from strategy_core.state import (
    StateStore,
    apply_order_fill_to_state,
    apply_startup_trade_inference,
    default_symbol_state,
    ensure_or_tighten_close_plan,
    evaluate_close_decision,
    evaluate_excess_convergence,
    get_active_close_plan,
    plan_effective_remaining,
    plan_matches_position,
    reconcile_symbol_state,
    record_close_child_progress,
    record_fill_from_order,
    record_verified_new_open_evidence,
)
from strategy_core.state.reconcile import (
    FillQuantityFact,
    QuantityOutcome,
    active_close_reserved_qty,
    active_open_orders_for_contract,
    evaluate_untracked_position_adoption,
    has_matched_filled_reduce_order,
    is_orders_complete,
    is_orders_scope_all,
    is_positions_complete,
    is_trades_complete,
    mark_position_open_unaligned,
    normalize_position_quantities,
    order_applied_fill_qty,
    order_remaining_qty,
    position_actual_qty,
    position_target_max_qty,
    record_open_reject,
    resolve_order_fill_quantity,
    unmatched_active_open_orders,
)
from strategy_core.state.startup_inference import select_startup_trades

_BEIJING = timezone(timedelta(hours=8))
_STRATEGY_LOGGER = logging.getLogger("wh_helper.strategy")


def _log_day_stop_latch(
    contract_id: str,
    state: dict[str, Any],
    *,
    prev_day_stop: bool,
    prev_reason: Any,
    source: str,
) -> None:
    cur_day_stop = bool(state.get("day_stop"))
    cur_reason = state.get("day_stop_reason")
    if cur_day_stop and (not prev_day_stop or cur_reason != prev_reason):
        _STRATEGY_LOGGER.warning(
            "day_stop latched (%s): cid=%s trading_day=%s reason=%s net_loss=%s stop_streak=%s target_count=%s",
            source,
            contract_id,
            state.get("trading_day"),
            cur_reason or "DAY_STOP",
            state.get("net_loss", "0"),
            state.get("stop_streak", 0),
            state.get("target_count", 0),
        )


def _is_order_cancelable(order: Any | None) -> bool:
    """Return False when a non-terminal broker order explicitly reports cancelable_quantity == 0."""
    if order is None:
        return False
    if is_terminal_order_status(order.status):
        return False
    return getattr(order, "cancelable_quantity", None) != 0


def _auto_cancel_unmatched_open_orders(
    *,
    state: dict[str, Any],
    contract_id: str,
    account: AccountSnapshot,
    bridge: TradingBridge,
    store: StateStore | None,
    all_states: dict[str, dict[str, Any]] | None,
    check_execution_allowed: Callable[[], tuple[bool, str]] | None,
    reconcile_warnings: list[str],
) -> tuple[dict[str, Any], ExecutionResult | None] | None:
    """Auto-cancel any unmatched active OPEN broker order for a managed contract (single-account mode)."""
    if not is_positions_complete(account) or not is_orders_complete(account):
        return None
    unmatched = unmatched_active_open_orders(account, contract_id, state.get("pending_order"))
    active_ids = {(o.order_id or "").strip() for o in unmatched if (o.order_id or "").strip()}
    cancel_map = state.get("external_open_cancels")
    if not isinstance(cancel_map, dict):
        cancel_map = {}
        state["external_open_cancels"] = cancel_map
    # Prune entries for orders no longer active in broker snapshot.
    for stale_oid in [k for k in list(cancel_map) if k not in active_ids]:
        cancel_map.pop(stale_oid, None)
    if not unmatched:
        return None
    target_order = None
    for cand in unmatched:
        cand_oid = (cand.order_id or "").strip()
        if not cand_oid:
            continue
        if not _is_order_cancelable(cand):
            reconcile_warnings.append(f"CANCEL_SKIPPED_ZERO_CANCELABLE:{cand_oid}")
            continue
        target_order = cand
        break
    if target_order is None:
        return None
    order_id = (target_order.order_id or "").strip()
    rec = cancel_map.get(order_id)
    if not isinstance(rec, dict):
        rec = {"attempts": 0, "last_cancel_at": 0.0, "status": None}
        cancel_map[order_id] = rec
    now_ts = time.time()
    attempts = int(rec.get("attempts") or 0)
    last_cancel_at = float(rec.get("last_cancel_at") or 0.0)
    cur_status = rec.get("status")
    if cur_status == CancelStatus.SEND_POSSIBLE.value:
        if (now_ts - last_cancel_at) >= CANCEL_SEND_POSSIBLE_RECHECK_SECONDS:
            rec["status"] = CancelStatus.CALL_RETURNED.value
            cur_status = CancelStatus.CALL_RETURNED.value
            reconcile_warnings.append(f"EXTERNAL_CANCEL_SEND_POSSIBLE_RECOVERED:{order_id}")
        else:
            return {
                "decision": {
                    "reason": "ACTIVE_OPEN_ORDER_EXISTS",
                    "order_id": order_id,
                    "cancel_uncertain": True,
                    "warnings": reconcile_warnings,
                }
            }, None
    if attempts >= MAX_CANCEL_ATTEMPTS or (now_ts - last_cancel_at) < CANCEL_RETRY_INTERVAL_SECONDS:
        return None
    pre_next_retry = float(rec.get("pre_cancel_next_retry_at") or 0.0)
    if pre_next_retry > now_ts:
        reconcile_warnings.append(f"CANCEL_PRE_SEND_BACKOFF:{order_id}")
        return None
    if check_execution_allowed is not None:
        allowed, deny_reason = check_execution_allowed()
        if not allowed:
            return {
                "decision": {
                    "reason": f"EXECUTION_STOPPED:{deny_reason}",
                    "blocked_action": "UNMATCHED_OPEN_CANCEL",
                    "order_id": order_id,
                    "warnings": reconcile_warnings,
                }
            }, None

    prev_attempts = attempts
    prev_last = last_cancel_at
    prev_status = cur_status
    prev_pre_failures = rec.get("pre_cancel_failures")
    prev_pre_next = rec.get("pre_cancel_next_retry_at")
    cancel_boundary_crossed = False

    def _persist_before_cancel() -> None:
        nonlocal cancel_boundary_crossed
        rec["attempts"] = prev_attempts + 1
        rec["last_cancel_at"] = time.time()
        rec["status"] = CancelStatus.SEND_POSSIBLE.value
        rec.pop("pre_cancel_failures", None)
        rec.pop("pre_cancel_next_retry_at", None)
        if store is not None and all_states is not None:
            try:
                _save_state_with_short_retry(store, all_states)
            except Exception as exc:
                rec["attempts"] = prev_attempts
                rec["last_cancel_at"] = prev_last
                rec["status"] = prev_status
                if prev_pre_failures is not None:
                    rec["pre_cancel_failures"] = prev_pre_failures
                if prev_pre_next is not None:
                    rec["pre_cancel_next_retry_at"] = prev_pre_next
                raise BridgeError(
                    f"撤单前状态落盘失败，已中止撤单: {exc}",
                    code="E_STATE_PERSIST_FAILED",
                    send_possible=False,
                ) from exc
        cancel_boundary_crossed = True

    def _restore_pre_cancel() -> None:
        rec["attempts"] = prev_attempts
        rec["last_cancel_at"] = prev_last
        rec["status"] = prev_status
        if prev_pre_failures is None:
            rec.pop("pre_cancel_failures", None)
        else:
            rec["pre_cancel_failures"] = prev_pre_failures
        if prev_pre_next is None:
            rec.pop("pre_cancel_next_retry_at", None)
        else:
            rec["pre_cancel_next_retry_at"] = prev_pre_next

    try:
        res = bridge.cancel_order(
            order_id,
            before_cancel_boundary=_persist_before_cancel,
            check_execution_allowed=check_execution_allowed,
        )
    except BridgeError as exc:
        is_not_sent = _is_definitely_not_sent_error(exc) and not cancel_boundary_crossed
        res = ExecutionResult(
            ok=False,
            status=OrderStatus.REJECTED if is_not_sent else OrderStatus.UNKNOWN,
            reason=str(exc),
            order_id=order_id,
            contract=contract_id,
            raw_details={
                "error_code": exc.code,
                "definitely_not_sent": is_not_sent,
                "send_possible": not is_not_sent,
            },
        )
    except Exception as exc:
        is_not_sent = not cancel_boundary_crossed
        res = ExecutionResult(
            ok=False,
            status=OrderStatus.REJECTED if is_not_sent else OrderStatus.UNKNOWN,
            reason=f"撤单发生非预期异常: {type(exc).__name__}: {exc}",
            order_id=order_id,
            contract=contract_id,
            raw_details={
                "error_code": f"E_UNEXPECTED_{type(exc).__name__}",
                "definitely_not_sent": is_not_sent,
                "send_possible": not is_not_sent,
            },
        )

    raw_cancel = res.raw_details or {}
    if _is_dry_run_diagnostic(res):
        _restore_pre_cancel()
        return {
            "decision": {
                "reason": "UNMATCHED_OPEN_CANCEL",
                "order_id": order_id,
                "dry_run_cancel": True,
                "warnings": reconcile_warnings,
            }
        }, res

    if (res.ok and res.status == OrderStatus.CANCELED) or res.status == OrderStatus.FILLED:
        cancel_map.pop(order_id, None)
    elif bool(raw_cancel.get("definitely_not_sent")):
        rec["status"] = prev_status
        if raw_cancel.get("error_code") == "E_STATE_PERSIST_FAILED" or (res.reason or "").startswith("INTENT_EXPIRED:"):
            _restore_pre_cancel()
        else:
            pre_failures = int(rec.get("pre_cancel_failures") or 0) + 1
            backoff_s = min(30.0, CANCEL_RETRY_INTERVAL_SECONDS * (2 ** min(pre_failures - 1, 3)))
            rec["pre_cancel_failures"] = pre_failures
            rec["pre_cancel_next_retry_at"] = time.time() + backoff_s
    elif raw_cancel.get("cancel_state") == "CANCEL_REQUESTED" or res.reason == "CANCEL_REQUESTED":
        rec["status"] = CancelStatus.CALL_RETURNED.value
    elif res.status == OrderStatus.PARTIAL and raw_cancel.get("cancel_state") != "UNKNOWN":
        rec["status"] = CancelStatus.CALL_RETURNED.value
    else:
        rec["status"] = CancelStatus.UNKNOWN.value

    if store is not None and all_states is not None:
        try:
            _save_state_with_short_retry(store, all_states)
            state.pop("persist_error", None)
        except Exception as exc:
            reconcile_warnings.append(f"STATE_PERSIST_FAILED:ext_cancel:{exc}")
            state["persist_error"] = f"无归属开仓撤单后写盘失败: {exc}"

    reconcile_warnings.append(f"UNMATCHED_OPEN_CANCEL:{order_id}:{res.status.value}")
    return {
        "decision": {
            "reason": "UNMATCHED_OPEN_CANCEL",
            "order_id": order_id,
            "warnings": reconcile_warnings,
        }
    }, res


def _resolve_symbol_margin(account: AccountSnapshot, contract_id: str) -> str | None:
    """Resolve per-contract occupied margin from Position.margin facts (never fabricating 0 when unknown on WH6)."""
    if not is_positions_complete(account) or account.positions is None:
        return "0"
    norm_cid = contract_id.strip().upper()
    matched = [p for p in account.positions if p.contract.strip().upper() == norm_cid and int(p.total_qty) > 0]
    if not matched:
        return "0"
    if all(p.margin is not None for p in matched):
        total = sum((max(Decimal("0"), p.margin) for p in matched if p.margin is not None), Decimal("0"))
        return decimal_text(total)
    extra = account.extra if isinstance(account.extra, dict) else {}
    if str(extra.get("source") or "").strip().lower() == "wh6_reader" or extra.get("margin_source") in {
        "POSITIONS_TABLE",
        "TOTAL_OCCUPIED_ONLY",
    }:
        return None
    return "0"


def _resolve_margin_per_lot(spec: dict[str, Any], account: AccountSnapshot, contract_id: str) -> str | None:
    """Resolve explicit per-lot margin from symbol spec or account extra without fabricating estimates."""
    raw_spec = spec.get("margin_per_lot")
    if raw_spec is not None and str(raw_spec).strip():
        return str(raw_spec).strip()
    extra = account.extra if isinstance(account.extra, dict) else {}
    extra_map = extra.get("margin_per_lot")
    if isinstance(extra_map, dict):
        if contract_id in extra_map and extra_map[contract_id] is not None:
            return str(extra_map[contract_id]).strip()
        norm_cid = contract_id.strip().upper()
        for k, v in extra_map.items():
            if str(k).strip().upper() == norm_cid and v is not None:
                return str(v).strip()
    return None


def should_retain_unconfigured_state(
    symbol_state: Mapping[str, Any],
    *,
    current_trading_day: str | None = None,
    now_ts: float | None = None,
) -> bool:
    """Return True if an out-of-list symbol state still carries active, same-day, or cross-day responsibilities."""
    if not isinstance(symbol_state, Mapping):
        return False
    # 1. Active positions, in-flight orders, close plans, late-rebind history, external cancel tracking, or cooldowns
    if (
        symbol_state.get("position") is not None
        or symbol_state.get("pending_order") is not None
        or symbol_state.get("close_plan") is not None
        or bool(symbol_state.get("expired_pending_orders"))
        or bool(symbol_state.get("external_open_cancels"))
    ):
        return True
    if now_ts is not None:
        for cd_key in ("ttl_open_cooldown_until", "ttl_reduce_cooldown_until", "reject_cooldown_until"):
            if float(symbol_state.get(cd_key) or 0.0) > now_ts:
                return True
    # 2. Cross-trading-day risk constraints
    if symbol_state.get("month_stop") or symbol_state.get("stop_days"):
        return True
    # 3. Same-day risk, throttling, signal consumption, and open-fill records (kept until confirmed day roll)
    st_day = str(symbol_state.get("trading_day") or "").strip() or None
    cur_day = str(current_trading_day or "").strip() or None
    day_rolled = bool(cur_day and st_day and cur_day > st_day)
    if not day_rolled:
        if (
            bool(symbol_state.get("day_stop"))
            or int(symbol_state.get("target_count") or 0) > 0
            or int(symbol_state.get("stop_streak") or 0) > 0
            or int(symbol_state.get("consecutive_rejects") or 0) > 0
            or bool(symbol_state.get("continuation_attempted"))
            or bool(symbol_state.get("continuation_stopped"))
            or symbol_state.get("last_signal_bar") is not None
            or symbol_state.get("last_order_ms") is not None
            or symbol_state.get("night_reference") is not None
            or bool(symbol_state.get("night_had_open_fill"))
        ):
            return True
        try:
            if Decimal(str(symbol_state.get("net_loss") or "0")) != Decimal("0"):
                return True
        except Exception:
            return True
        daily_date = str(symbol_state.get("daily_orders_date") or "").strip() or st_day
        if (
            not symbol_state.get("_ephemeral_out_of_list")
            and int(symbol_state.get("daily_orders_count") or 0) > 0
            and (not cur_day or not daily_date or daily_date >= cur_day)
        ):
            return True
        for fill in symbol_state.get("fills") or ():
            if isinstance(fill, Mapping) and str(fill.get("effect") or "").upper() == "OPEN":
                fill_day = str(fill.get("trading_day") or st_day or "").strip() or None
                if not cur_day or not fill_day or fill_day >= cur_day:
                    return True
    return False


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
    symbol_margin: str | None = "0",
    margin_per_lot: str | None = None,
    allow_entry: bool = True,
    allow_convergence: bool = False,
    allow_untracked_adoption: bool = True,
    out_of_list: bool = False,
    block_entry_reason: str | None = None,
    store: StateStore | None = None,
    all_states: dict[str, dict[str, Any]] | None = None,
    check_execution_allowed: Callable[[], tuple[bool, str]] | None = None,
    is_live_roll: bool = False,
    allow_reverify_legacy: bool = False,
    clock: Callable[[], datetime] | None = None,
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
    auction_blocked = False
    if not eff_settings.get("participate_auction", False) and session.is_opening_session:
        try:
            _open_dt = datetime.fromisoformat(eff_open)
            _gap_to_open = (_open_dt - wall_dt).total_seconds()
            auction_blocked = 0 < _gap_to_open <= 300
        except (TypeError, ValueError):
            auction_blocked = False
    can_roll_day = (not in_break) and (not calendar_unknown) and session.trading_day_confirmed

    _roll_day_if_needed(state, session.trading_day, allow_reset=can_roll_day, is_live_roll=is_live_roll)

    if snapshot is not None:
        tick = snapshot_to_dsv_tick(snapshot, tick_size=eff_spec.get("tick_size"))
        if tick.get("owner_consumed_mono_ns") is None:
            tick["owner_consumed_mono_ns"] = time.monotonic_ns()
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
    if snapshot is not None:
        quote_ok, quote_block_reason = evaluate_quote_admissibility(
            snapshot,
            session_trading_day=session.trading_day,
            now_dt=wall_dt,
            max_quote_age_seconds=float(eff_settings.get("max_quote_age_seconds") or 0.0),
            future_skew_seconds=float(eff_settings.get("max_quote_future_seconds", 5.0)),
            contract_id=target_contract,
            calendar=calendar,
        )
        is_invalid_quote = not quote_ok
        if is_invalid_quote and not tick.get("reject_reason"):
            tick["reject_reason"] = quote_block_reason or "QUOTE_INVALID"
    else:
        is_invalid_quote = bool(tick.get("quality") == "INVALID" or tick.get("reject_reason"))

    if snapshot is not None and not is_invalid_quote and allow_entry and not in_break and not calendar_unknown:
        _update_night_reference(state, tick, eff_open, eff_close, trading_day=session.trading_day)

    eff_wall_reads = (
        dict(frame["wall_reads"])
        if "wall_reads" in frame and isinstance(frame["wall_reads"], dict)
        else {"opening_observation": wall_dt.isoformat()}
    )
    eff_margin_per_lot = (
        margin_per_lot if margin_per_lot is not None else _resolve_margin_per_lot(eff_spec, account, target_contract)
    )
    market = build_market_context(
        account,
        tick,
        session_open=eff_open,
        session_close=eff_close,
        multiplier=eff_multiplier,
        margin_per_lot=eff_margin_per_lot,
        opening_session=session.is_opening_session,
        entry_close=eff_close,
        liquidation_at=eff_close if session.force_close_at_end else None,
        pending_margin=pending_margin,
        symbol_margin=symbol_margin,
        wall_reads=eff_wall_reads,
        morning_open_price=frame.get("morning_open_price"),
        days_to_expiry=_resolve_days_to_expiry(frame, eff_spec, session.trading_day),
        open_min_order_qty=int(state.get("learned_min_open_qty") or 0) or None,
    )
    reconcile_day = state.get("trading_day") or session.trading_day
    had_local_fills_before_sync = bool(
        reconcile_day
        and any(
            isinstance(f, dict)
            and str(f.get("trading_day") or "") == reconcile_day
            and (bool(f.get("managed")) or str(f.get("trade_key") or "").startswith("ord-"))
            for f in (state.get("fills") or [])
        )
    )
    reconcile_warnings = reconcile_symbol_state(
        state,
        target_contract,
        account,
        trading_day=reconcile_day,
        now_ts=wall_dt.timestamp(),
        calendar=calendar,
    )
    infer_warning = apply_startup_trade_inference(
        state,
        contract_id=target_contract,
        account=account,
        spec=eff_spec,
        trade_settings=eff_settings,
        trading_day=reconcile_day,
        allow_reverify_legacy=allow_reverify_legacy,
        pre_sync_has_local_fills=had_local_fills_before_sync,
    )
    if infer_warning is not None:
        reconcile_warnings.append(infer_warning)
        prev_ds = bool(state.get("day_stop"))
        prev_ds_reason = state.get("day_stop_reason")
        _apply_reduce_stops(state, target_contract, reconcile_day, eff_spec, eff_settings, calendar)
        _log_day_stop_latch(
            target_contract,
            state,
            prev_day_stop=prev_ds,
            prev_reason=prev_ds_reason,
            source="startup_inference",
        )

    # R06-d (AUD-12): If a prior post-send state save failed, retry saving before allowing
    # any new sends; keep blocking unsafe sends and surface visible warning until saved cleanly.
    eff_check_execution_allowed = check_execution_allowed
    if state.get("persist_error"):
        recovered_save = False
        if store is not None and all_states is not None:
            saved_errors = {
                cid_k: st_v.pop("persist_error", None)
                for cid_k, st_v in all_states.items()
                if isinstance(st_v, dict) and "persist_error" in st_v
            }
            try:
                _save_state_with_short_retry(store, all_states)
                recovered_save = True
            except Exception as exc:
                for cid_k, prev_err in saved_errors.items():
                    if prev_err is not None and isinstance(all_states.get(cid_k), dict):
                        all_states[cid_k]["persist_error"] = prev_err
                state["persist_error"] = f"状态写盘持续失败: {exc}"
        if not recovered_save:
            persist_err = str(state.get("persist_error") or "STATE_PERSIST_DIRTY")
            reconcile_warnings.append(f"STATE_PERSIST_FAILED:{persist_err}")
            eff_check_execution_allowed = lambda _err=persist_err: (False, f"STATE_PERSIST_DIRTY:{_err}")

    if calendar_unknown and state.get("position") is None and state.get("pending_order") is None:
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

    origin_segment = trading_session_segment(target_contract, wall_dt)

    def _make_action_check(
        action: str,
        *,
        entry_target: dict[str, Any] | None = None,
        is_continuation: bool = False,
        quote_native_time: str | None = None,
    ) -> Callable[[], tuple[bool, str]] | None:
        if eff_check_execution_allowed is None and clock is None:
            return None

        def _check() -> tuple[bool, str]:
            if eff_check_execution_allowed is not None:
                allowed, deny_reason = eff_check_execution_allowed()
                if not allowed:
                    return False, deny_reason
            if clock is not None:
                now_dt = clock().astimezone(_BEIJING)
                cur_sess = resolve_session_window(target_contract, now_dt, calendar=calendar)
                cur_break = cur_sess.is_break or (
                    not cur_sess.from_calendar and is_in_trading_break(target_contract, now_dt)
                )
                if cur_break:
                    return False, "TRADING_BREAK"
                if cur_sess.session_close:
                    try:
                        close_dt = datetime.fromisoformat(cur_sess.session_close)
                        if now_dt >= close_dt:
                            return False, "SESSION_CLOSED"
                    except ValueError:
                        pass
                if (
                    cur_sess.trading_day != session.trading_day
                    or cur_sess.session_open != session.session_open
                    or cur_sess.session_close != session.session_close
                ):
                    return False, "SESSION_CHANGED"
                cur_segment = trading_session_segment(target_contract, now_dt)
                if origin_segment != "BREAK" and cur_segment != origin_segment:
                    return False, "SESSION_SEGMENT_CHANGED"
                if action == "OPEN":
                    if cur_sess.from_calendar and cur_sess.calendar_status != "COMPLETE":
                        return False, "CALENDAR_COVERAGE_UNKNOWN"
                    timing_block = evaluate_entry_timing_window(
                        now_dt,
                        session_open=cur_sess.session_open,
                        entry_close=market.get("entry_close") or cur_sess.session_close,
                        is_opening_session=cur_sess.is_opening_session,
                        settings=eff_settings,
                        is_continuation=is_continuation,
                    )
                    if timing_block is not None:
                        return False, timing_block
                    if quote_native_time is not None:
                        age_block = evaluate_quote_age_reason(
                            quote_native_time,
                            now_dt=now_dt,
                            settings=eff_settings,
                        )
                        if age_block is not None:
                            return False, age_block
                    if isinstance(entry_target, dict):
                        t_mode = str(entry_target.get("mode") or "ACTIVE").upper()
                        ctx_at = entry_target.get("context_at")
                        if t_mode in {"CAP", "PASSIVE"} and ctx_at is not None:
                            try:
                                age_ms = (now_dt.timestamp() - float(ctx_at)) * 1000.0
                                if age_ms > 90_000.0:
                                    return False, "PRICE_CONTEXT_EXPIRED"
                            except (TypeError, ValueError):
                                pass
            return True, ""

        return _check

    cancel_exec_check = _make_action_check("CANCEL")
    close_exec_check = _make_action_check("CLOSE")

    pending = state.get("pending_order")
    if pending is not None:
        sync_missing = bool(pending.get("sync_missing", False)) or account is None or not is_orders_complete(account)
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
            # M2: Partial-fill OPEN protection — evaluate scheduled close and protect() on filled qty;
            # if an urgent/scheduled exit triggers while OPEN order is still working, cancel remaining OPEN first.
            force_cancel_open_for_exit = False
            exit_trigger_reason: str | None = None
            p_eff_now = str(pending.get("effect") or "").upper()
            cur_pos_partial = state.get("position")
            if p_eff_now == "OPEN" and isinstance(cur_pos_partial, dict) and position_actual_qty(cur_pos_partial) > 0:
                close_before_partial = int(eff_settings.get("close_before_seconds", 20) or 0)
                if in_scheduled_close_window(session, wall_dt, close_before_seconds=close_before_partial):
                    force_cancel_open_for_exit = True
                    exit_trigger_reason = "SCHEDULED_CLOSE"
                elif not is_invalid_quote:
                    updated_partial, partial_events = protect(cur_pos_partial, tick, eff_settings, eff_spec)
                    state["position"] = updated_partial
                    selected_partial_exit = _apply_protect_event_side_effects(
                        state=state,
                        updated_pos=updated_partial,
                        events=partial_events,
                        tick=tick,
                        wall_dt=wall_dt,
                        contract_id=target_contract,
                        trading_day=session.trading_day,
                        eff_spec=eff_spec,
                        eff_settings=eff_settings,
                        calendar=calendar,
                    )
                    if selected_partial_exit is not None or (
                        updated_partial.get("exit_target") is not None
                        and position_actual_qty(updated_partial) > int(updated_partial["exit_target"])
                    ):
                        force_cancel_open_for_exit = True
                        exit_trigger_reason = (
                            str(selected_partial_exit.get("reason") or "PROTECT_EXIT")
                            if selected_partial_exit is not None
                            else "EXIT_RETRY"
                        )

            acct_pending_order = (
                next((o for o in (account.orders or []) if (o.order_id or "").strip() == order_id), None)
                if order_id
                else None
            )
            cancel_recovery_due, cancel_recovery_tag = evaluate_cancel_recovery(
                pending,
                acct_order=acct_pending_order,
                now_ts=time.time(),
            )
            if cancel_recovery_due:
                if cancel_recovery_tag:
                    reconcile_warnings.append(cancel_recovery_tag)
                risk = order_risk(pending, sync_missing=sync_missing)
                cancel_state_now = pending.get("cancel_status")
                cancel_uncertain = cancel_state_now in {
                    CancelStatus.SEND_POSSIBLE.value,
                    CancelStatus.UNKNOWN.value,
                }
                can_cancel = risk.cancel_capability == CancelCapability.READY.value or risk.cancel_retry_eligible
            broker_zero_cancelable = (
                acct_pending_order is not None
                and not is_terminal_order_status(acct_pending_order.status)
                and not _is_order_cancelable(acct_pending_order)
            )
            if (
                order_id
                and (age_sec >= ttl_sec or force_cancel_open_for_exit)
                and can_cancel
                and broker_zero_cancelable
            ):
                reconcile_warnings.append(f"CANCEL_SKIPPED_ZERO_CANCELABLE:{order_id}")

            cancel_attempt_allowed = attempts < MAX_CANCEL_ATTEMPTS or cancel_recovery_tag == "CANCEL_RECOVERY_PROBE"
            cancel_interval_ok = (
                cancel_recovery_tag == "CANCEL_RECOVERY_PROBE"
                or (time.time() - last_cancel) >= CANCEL_RETRY_INTERVAL_SECONDS
            )
            pre_cancel_next_retry = float(pending.get("pre_cancel_next_retry_at") or 0.0)
            pre_cancel_backoff_ok = (
                cancel_recovery_tag == "CANCEL_RECOVERY_PROBE" or time.time() >= pre_cancel_next_retry
            )
            if (
                order_id
                and (age_sec >= ttl_sec or force_cancel_open_for_exit)
                and can_cancel
                and not broker_zero_cancelable
                and cancel_attempt_allowed
                and cancel_interval_ok
                and not pre_cancel_backoff_ok
            ):
                reconcile_warnings.append(f"CANCEL_PRE_SEND_BACKOFF:{order_id}")
            if (
                order_id
                and (age_sec >= ttl_sec or force_cancel_open_for_exit)
                and can_cancel
                and not broker_zero_cancelable
                and cancel_attempt_allowed
                and cancel_interval_ok
                and pre_cancel_backoff_ok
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
                prev_pre_failures = pending.get("pre_cancel_failures")
                prev_pre_next = pending.get("pre_cancel_next_retry_at")
                cancel_boundary_crossed = False

                def _persist_before_cancel() -> None:
                    nonlocal cancel_boundary_crossed
                    pending["cancel_attempts"] = prev_cancel_attempts + 1
                    pending["cancel_attempt"] = prev_cancel_attempt + 1
                    pending["last_cancel_at"] = time.time()
                    pending["cancel_status"] = CancelStatus.SEND_POSSIBLE.value
                    pending.pop("pre_cancel_failures", None)
                    pending.pop("pre_cancel_next_retry_at", None)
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
                            if prev_pre_failures is not None:
                                pending["pre_cancel_failures"] = prev_pre_failures
                            if prev_pre_next is not None:
                                pending["pre_cancel_next_retry_at"] = prev_pre_next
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
                    if prev_pre_failures is None:
                        pending.pop("pre_cancel_failures", None)
                    else:
                        pending["pre_cancel_failures"] = prev_pre_failures
                    if prev_pre_next is None:
                        pending.pop("pre_cancel_next_retry_at", None)
                    else:
                        pending["pre_cancel_next_retry_at"] = prev_pre_next

                try:
                    res = bridge.cancel_order(
                        order_id,
                        before_cancel_boundary=_persist_before_cancel,
                        check_execution_allowed=cancel_exec_check,
                    )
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
                except Exception as exc:
                    is_not_sent = not cancel_boundary_crossed
                    res = ExecutionResult(
                        ok=False,
                        status=OrderStatus.REJECTED if is_not_sent else OrderStatus.UNKNOWN,
                        reason=f"撤单发生非预期异常: {type(exc).__name__}: {exc}",
                        order_id=order_id,
                        contract=target_contract,
                        raw_details={
                            "error_code": f"E_UNEXPECTED_{type(exc).__name__}",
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
                    p_eff = str(pending.get("effect") or "OPEN").upper()
                    p_dir = str(pending.get("direction") or "LONG").upper()
                    p_cid = str(pending.get("client_order_id") or pending.get("child_order_id") or "").strip() or None
                    oid_key = str(order_id or pending.get("client_order_id") or "").strip()
                    fills_applied = order_applied_fill_qty(
                        state.get("fills", []),
                        order_id=oid_key,
                        effect=p_eff,
                    )
                    already_applied = max(int(pending.get("applied_fill_qty") or 0), fills_applied)
                    orig_qty = int(pending.get("original_qty") or pending.get("quantity") or pending.get("qty") or 0)
                    reported_cancel_qty: int | None = None
                    if raw_filled is not None:
                        reported_cancel_qty = int(raw_filled)
                    elif acct_order is not None and bool(getattr(acct_order, "filled_quantity_known", True)):
                        reported_cancel_qty = int(acct_order.filled_quantity)
                    qty_res = resolve_order_fill_quantity(
                        FillQuantityFact(
                            status=res.status,
                            original=orig_qty if orig_qty > 0 else None,
                            previous=int(pending.get("filled_qty") or 0),
                            reported=reported_cancel_qty,
                            trades=None,
                            applied=already_applied,
                        )
                    )
                    if qty_res.outcome == QuantityOutcome.CONFLICT:
                        reconcile_warnings.append(f"ORDER_FILL_QTY_CONFLICT:{oid_key}")
                        pending["terminal_conflict"] = True
                        return {
                            "decision": {
                                "reason": "PENDING_ORDER_ACTIVE",
                                "send_uncertain": True,
                                "warnings": reconcile_warnings,
                            }
                        }, res
                    if qty_res.source_discrepancy:
                        reconcile_warnings.append(
                            f"ORDER_FILLED_QTY_DISCREPANCY:{oid_key}:reported={reported_cancel_qty}:original={orig_qty}"
                        )
                    pre_cancel_acct_filled = int(acct_order.filled_quantity) if acct_order is not None else 0
                    partial_qty = (
                        qty_res.cumulative
                        if qty_res.outcome in {QuantityOutcome.OK, QuantityOutcome.LOWER_BOUND_RECHECK}
                        else max(
                            int(pending.get("filled_qty") or 0),
                            int(raw_filled) if raw_filled is not None else 0,
                            pre_cancel_acct_filled,
                        )
                    )
                    if p_eff == "REDUCE":
                        if get_active_close_plan(state) is None:
                            cur_pos_boot = state.get("position")
                            if (
                                isinstance(cur_pos_boot, dict)
                                and str(cur_pos_boot.get("direction") or "").upper() == p_dir
                                and cur_pos_boot.get("exit_target") is not None
                            ):
                                boot_base = pending.get("base_position_qty")
                                if boot_base is None:
                                    boot_base = position_actual_qty(cur_pos_boot)
                                ensure_or_tighten_close_plan(
                                    state,
                                    direction=p_dir,
                                    target_qty=int(cur_pos_boot["exit_target"]),
                                    reason="EXIT_RETRY",
                                    observed_pos_qty=int(boot_base) if boot_base is not None else None,
                                    cycle_id=state.get("position_cycle_id"),
                                )
                        filled_known_cancel = (
                            raw_filled is not None
                            or (acct_order is not None and bool(getattr(acct_order, "filled_quantity_known", True)))
                            or res.status == OrderStatus.FILLED
                            or partial_qty > 0
                        )
                        _delta_c, cp_warns = record_close_child_progress(
                            state,
                            direction=p_dir,
                            child_order_id=p_cid,
                            order_id=order_id or None,
                            trading_day=str(pending.get("trading_day") or session.trading_day),
                            observed_filled=partial_qty,
                            original_qty=orig_qty,
                            terminal=True,
                            terminal_status=res.status.value,
                            filled_known=filled_known_cancel,
                            plan_id=pending.get("plan_id"),
                            dispatch_pos_qty=pending.get("base_position_qty"),
                        )
                        reconcile_warnings.extend(cp_warns)
                    if partial_qty > 0:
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
                        delta_qty = max(0, partial_qty - already_applied)
                        trade_key = f"ord-{oid_key}" if already_applied <= 0 else f"ord-{oid_key}-final-{partial_qty}"
                        open_needs_pos = p_eff == "OPEN" and state.get("position") is None
                        if delta_qty > 0 or open_needs_pos:
                            apply_order_fill_to_state(
                                state,
                                contract_id=target_contract,
                                side=p_side,
                                offset=p_offset,
                                filled_qty=delta_qty if delta_qty > 0 else partial_qty,
                                trading_day=session.trading_day,
                                trade_key=trade_key,
                                target_meta=pending.get("target"),
                                is_night=is_night,
                                update_position=open_needs_pos,
                                order_id=order_id or None,
                                cumulative_filled_qty=partial_qty,
                                now_ts=wall_dt.timestamp(),
                            )
                        pending["applied_fill_qty"] = partial_qty
                        if p_eff == "OPEN":
                            record_verified_new_open_evidence(state, direction=p_dir, qty=partial_qty)
                            if not open_needs_pos:
                                cur_pos = state.get("position")
                                if isinstance(cur_pos, dict):
                                    normalize_position_quantities(cur_pos)
                                if cur_pos is not None and cur_pos.get("direction") == p_dir:
                                    orig_cap = int(pending.get("original_qty") or pending.get("quantity") or 0)
                                    bounded_qty = min(partial_qty, orig_cap) if orig_cap > 0 else partial_qty
                                    new_actual = max(position_actual_qty(cur_pos), bounded_qty)
                                    prev_target = position_target_max_qty(cur_pos)
                                    cur_pos["actual_qty"] = new_actual
                                    cur_pos["target_max_qty"] = max(prev_target, bounded_qty)
                                    if cur_pos["target_max_qty"] > prev_target:
                                        mark_position_open_unaligned(
                                            cur_pos,
                                            expected_qty=cur_pos["target_max_qty"],
                                            now_ts=wall_dt.timestamp(),
                                            symbol_state=state,
                                        )
                    if p_eff == "REDUCE":
                        plan_now = get_active_close_plan(state)
                        if (
                            plan_now is not None
                            and plan_matches_position(plan_now, direction=p_dir)
                            and plan_effective_remaining(plan_now) == 0
                            and int(plan_now.get("target_qty") or 0) == 0
                        ):
                            cur_pos = state.get("position")
                            if isinstance(cur_pos, dict) and cur_pos.get("direction") == p_dir:
                                state["position"] = None
                                state["position_cycle_id"] = None
                                state["last_open_target"] = None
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
                        else:
                            pre_failures = int(pending.get("pre_cancel_failures") or 0) + 1
                            backoff_s = min(30.0, CANCEL_RETRY_INTERVAL_SECONDS * (2 ** min(pre_failures - 1, 3)))
                            pending["pre_cancel_failures"] = pre_failures
                            pending["pre_cancel_next_retry_at"] = time.time() + backoff_s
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
                        "reason": "PENDING_EXIT_CANCEL_OPEN"
                        if force_cancel_open_for_exit
                        else "PENDING_TIMEOUT_CANCEL",
                        "exit_trigger": exit_trigger_reason,
                        "order_id": order_id,
                        "warnings": reconcile_warnings,
                    }
                }, res
            return {
                "decision": {
                    "reason": "PENDING_ORDER_ACTIVE",
                    "send_uncertain": risk.send_uncertain,
                    "cancel_uncertain": cancel_uncertain,
                    "exit_trigger": exit_trigger_reason,
                    "warnings": reconcile_warnings,
                }
            }, None

    # M2: Auto-cancel any unmatched active OPEN broker order on this managed contract.
    ext_cancel_outcome = _auto_cancel_unmatched_open_orders(
        state=state,
        contract_id=target_contract,
        account=account,
        bridge=bridge,
        store=store,
        all_states=all_states,
        check_execution_allowed=cancel_exec_check,
        reconcile_warnings=reconcile_warnings,
    )
    if ext_cancel_outcome is not None:
        return ext_cancel_outcome

    exit_now_ts = wall_dt.timestamp()
    reduce_cd_until = float(state.get("ttl_reduce_cooldown_until") or 0.0)
    suspect_pos_warn = next((w for w in reconcile_warnings if w.startswith("POSITIONS_SUSPECT_")), None)

    # Batch 4: For monitored contracts with an untracked broker position at startup, evaluate whether
    # it conforms to today's DSV strategy before deciding between adoption (hold & protect) vs auto-close.
    if (
        allow_convergence
        and allow_untracked_adoption
        and state.get("position") is None
        and state.get("pending_order") is None
        and suspect_pos_warn is None
        and is_positions_complete(account)
        and is_orders_complete(account)
    ):
        can_exec_adopt = eff_check_execution_allowed is None or eff_check_execution_allowed()[0]
        if can_exec_adopt:
            close_before_adopt = int(eff_settings.get("close_before_seconds", 20) or 0)
            adopt_verdict, adopted_pos = evaluate_untracked_position_adoption(
                state,
                contract_id=target_contract,
                account=account,
                spec=eff_spec,
                settings=eff_settings,
                tick=tick,
                quote_valid=(snapshot is not None and not is_invalid_quote),
                in_scheduled_close=in_scheduled_close_window(session, wall_dt, close_before_seconds=close_before_adopt),
                now_ts=exit_now_ts,
            )
            if adopt_verdict == "WAIT_QUOTE":
                return {
                    "decision": {
                        "reason": "HOLD_ADOPT_WAITING_QUOTE",
                        "warnings": reconcile_warnings,
                    }
                }, None
            if adopt_verdict == "ADOPT" and adopted_pos is not None:
                state["position"] = adopted_pos
                if not state.get("position_cycle_id"):
                    state["position_cycle_id"] = f"cyc-adopt-{target_contract}"
                reconcile_warnings[:] = [w for w in reconcile_warnings if not w.startswith("UNTRACKED_POS:")]
                adopt_warn = (
                    f"UNTRACKED_POS_ADOPTED:{target_contract}:{adopted_pos['direction']}:"
                    f"{adopted_pos['target_max_qty']}:theory={adopted_pos['theory']}"
                )
                reconcile_warnings.append(adopt_warn)
                _STRATEGY_LOGGER.info(
                    "Adopted strategy-compliant untracked position: cid=%s dir=%s actual=%s target_max=%s theory=%s",
                    target_contract,
                    adopted_pos["direction"],
                    adopted_pos["actual_qty"],
                    adopted_pos["target_max_qty"],
                    adopted_pos["theory"],
                )

    def _observed_pos_qty_for_dir(direction: str) -> int | None:
        if not is_positions_complete(account) or suspect_pos_warn is not None or account.positions is None:
            return None
        norm_t = target_contract.strip().upper()
        exp_d = direction.strip().upper()
        matched_rows = [
            p
            for p in account.positions
            if p.contract.strip().upper() == norm_t and p.direction.strip().upper() == exp_d
        ]
        if len(matched_rows) != 1:
            return None
        return max(0, int(matched_rows[0].total_qty))

    if state.get("position") is not None:
        pos_absent_confirming = int(state.get("pos_absent_confirm_count") or 0) > 0
        hold_close_reason: str | None = None
        if suspect_pos_warn is not None:
            hold_close_reason = "HOLD_POSITIONS_SUSPECT"
        elif pos_absent_confirming:
            hold_close_reason = "HOLD_POS_ABSENT_CONFIRMING"
        elif not is_positions_complete(account):
            hold_close_reason = "HOLD_ACCOUNT_STALE"

        def _hold_close_outcome(exit_target_val: Any = None) -> tuple[dict[str, Any], None]:
            decision: dict[str, Any] = {
                "reason": hold_close_reason or "HOLD_ACCOUNT_STALE",
                "warnings": reconcile_warnings,
            }
            if suspect_pos_warn is not None:
                decision["suspect_reason"] = suspect_pos_warn
            if pos_absent_confirming:
                decision["confirm_count"] = int(state.get("pos_absent_confirm_count") or 0)
            if exit_target_val is not None:
                decision["exit_target"] = exit_target_val
            return {"decision": decision}, None

        prev_pos = state["position"]
        close_before = int(eff_settings.get("close_before_seconds", 20) or 0)
        if in_scheduled_close_window(
            session,
            wall_dt,
            close_before_seconds=close_before,
        ):
            if not getattr(bridge, "dry_run", False):
                sched_plan = ensure_or_tighten_close_plan(
                    state,
                    direction=prev_pos["direction"],
                    target_qty=0,
                    reason="SCHEDULED_CLOSE",
                    observed_pos_qty=_observed_pos_qty_for_dir(prev_pos["direction"]),
                    cycle_id=state.get("position_cycle_id"),
                )
            else:
                sched_plan = get_active_close_plan(state)
            if hold_close_reason is not None:
                if not getattr(bridge, "dry_run", False):
                    prev_pos["exit_target"] = 0
                return _hold_close_outcome(prev_pos.get("exit_target"))
            if exit_now_ts < reduce_cd_until:
                return {
                    "decision": {
                        "reason": "SCHEDULED_CLOSE_COOLDOWN",
                        "remaining": 0,
                        "cooldown_until": reduce_cd_until,
                    },
                    "warnings": reconcile_warnings,
                }, None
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
                last_val = price_value(tick.get("last")) if not is_invalid_quote else None
                if last_val is not None:
                    movement = Decimal(str(last_val)) - Decimal(str(prev_pos["theory"]))
                    if prev_pos["direction"] == "SHORT":
                        movement = -movement
                    state["net_loss"] = decimal_text(Decimal(str(state.get("net_loss") or "0")) - movement)
                    state["stop_streak"] = int(state.get("stop_streak") or 0) + 1 if movement < 0 else 0
            if getattr(bridge, "dry_run", False) and sched_plan is None:
                sched_gross = position_actual_qty(prev_pos)
                sched_limit = sched_gross
                sched_obs = _observed_pos_qty_for_dir(prev_pos["direction"])
                sched_plan_id = None
                sched_may_dispatch = sched_gross > 0
                sched_verdict = "READY" if sched_may_dispatch else "TARGET_SATISFIED"
            else:
                sched_decision = evaluate_close_decision(
                    state,
                    contract_id=target_contract,
                    direction=prev_pos["direction"],
                    trading_day=session.trading_day,
                    account=account,
                    execution_allowed=True,
                    now_ts=exit_now_ts,
                    positions_suspect_reason=suspect_pos_warn,
                    pos_absent_confirming=pos_absent_confirming,
                )
                sched_gross = sched_decision.gross_qty
                sched_limit = sched_decision.limit_qty
                sched_obs = sched_decision.observed_pos
                sched_plan_id = sched_plan.get("plan_id") if isinstance(sched_plan, dict) else None
                sched_may_dispatch = sched_decision.may_dispatch
                sched_verdict = sched_decision.reason
            if sched_may_dispatch and sched_limit > 0:
                sched_retry_cd = max(0.0, min(5.0, float(eff_settings.get("exit_retry_cooldown_seconds", 2.0) or 2.0)))
                last_sched_retry = float(state.get("last_scheduled_close_fail_at") or 0.0)
                if sched_retry_cd > 0 and last_sched_retry > 0.0 and (exit_now_ts - last_sched_retry) < sched_retry_cd:
                    return {
                        "decision": {
                            "reason": "SCHEDULED_CLOSE_COOLDOWN",
                            "remaining": 0,
                            "warnings": reconcile_warnings,
                        }
                    }, None
                intents, close_res = _dispatch_close(
                    state=state,
                    contract_id=target_contract,
                    direction=prev_pos["direction"],
                    close_lots=sched_gross,
                    max_new_lots=sched_limit,
                    plan_id=sched_plan_id,
                    dispatch_pos_qty=sched_obs,
                    trading_day=session.trading_day,
                    account=account,
                    tick=tick,
                    bridge=bridge,
                    urgent=True,
                    store=store,
                    all_states=all_states,
                    check_execution_allowed=close_exec_check,
                    now_ts=exit_now_ts,
                )
                if close_res is not None and not close_res.ok and state.get("pending_order") is None:
                    state["last_scheduled_close_fail_at"] = exit_now_ts
                elif close_res is not None and (close_res.ok or state.get("pending_order") is not None):
                    state.pop("last_scheduled_close_fail_at", None)
                if close_res is not None and (close_res.raw_details or {}).get("persist_save_error"):
                    reconcile_warnings.append(f"STATE_PERSIST_FAILED:{close_res.raw_details['persist_save_error']}")
                return {
                    "decision": {"reason": "SCHEDULED_CLOSE", "remaining": 0},
                    "intent": intents[-1] if intents else None,
                    "intents": intents,
                    "warnings": reconcile_warnings,
                }, close_res
            if sched_verdict in {
                "HOLD_CLOSE_CONFLICT",
                "HOLD_CLOSE_PLAN_UNALIGNED",
                "HOLD_CLOSE_RESIDUAL_CONFLICT",
                "HOLD_NO_AVAILABLE_QTY",
            }:
                return {
                    "decision": {
                        "reason": sched_verdict,
                        "remaining": 0,
                        "warnings": reconcile_warnings,
                    }
                }, None
            return {
                "decision": {"reason": "SCHEDULED_CLOSE", "remaining": 0},
                "intent": None,
                "intents": [],
                "warnings": reconcile_warnings,
            }, None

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

        cur_plan_for_protect = get_active_close_plan(state)
        if cur_plan_for_protect is not None and plan_matches_position(
            cur_plan_for_protect, direction=prev_pos["direction"]
        ):
            eff_qty_for_protect = plan_effective_remaining(cur_plan_for_protect)
        elif not bool(prev_pos.get("open_aligned_in_2410", True)):
            # 2410 position table is lagging behind verified cycle fills: size stage-1 half-close
            # against the confirmed cycle target rather than the transient lagging 2410 row.
            eff_qty_for_protect = max(position_actual_qty(prev_pos), position_target_max_qty(prev_pos))
        else:
            eff_qty_for_protect = None
        if is_invalid_quote:
            updated_pos, events = prev_pos, []
        else:
            updated_pos, events = protect(
                prev_pos,
                tick,
                eff_settings,
                eff_spec,
                effective_qty=eff_qty_for_protect,
            )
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
            remaining = int(selected_exit["remaining"])
            exit_plan = ensure_or_tighten_close_plan(
                state,
                direction=updated_pos["direction"],
                target_qty=remaining,
                reason=str(selected_exit.get("reason") or "PROTECT_EXIT"),
                observed_pos_qty=_observed_pos_qty_for_dir(updated_pos["direction"]),
                cycle_id=state.get("position_cycle_id"),
            )
            if exit_now_ts < reduce_cd_until:
                return {
                    "decision": {
                        "reason": "EXIT_TTL_COOLDOWN",
                        "blocked_action": selected_exit.get("reason"),
                        "remaining": remaining,
                        "cooldown_until": reduce_cd_until,
                    },
                    "warnings": reconcile_warnings,
                }, None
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
            if hold_close_reason is not None:
                return _hold_close_outcome(updated_pos.get("exit_target"))
            exit_decision = evaluate_close_decision(
                state,
                contract_id=target_contract,
                direction=updated_pos["direction"],
                trading_day=session.trading_day,
                account=account,
                execution_allowed=True,
                now_ts=exit_now_ts,
                positions_suspect_reason=suspect_pos_warn,
                pos_absent_confirming=pos_absent_confirming,
            )
            if exit_decision.may_dispatch and exit_decision.limit_qty > 0:
                intents, close_res = _dispatch_close(
                    state=state,
                    contract_id=target_contract,
                    direction=updated_pos["direction"],
                    close_lots=exit_decision.gross_qty,
                    max_new_lots=exit_decision.limit_qty,
                    plan_id=exit_plan.get("plan_id"),
                    dispatch_pos_qty=exit_decision.observed_pos,
                    trading_day=session.trading_day,
                    account=account,
                    tick=tick,
                    bridge=bridge,
                    urgent=str(selected_exit.get("reason") or "") in _URGENT_CLOSE_REASONS,
                    store=store,
                    all_states=all_states,
                    check_execution_allowed=close_exec_check,
                    now_ts=exit_now_ts,
                )
                if close_res is not None and (close_res.raw_details or {}).get("persist_save_error"):
                    reconcile_warnings.append(f"STATE_PERSIST_FAILED:{close_res.raw_details['persist_save_error']}")
                return {
                    "decision": selected_exit,
                    "intent": intents[-1] if intents else None,
                    "intents": intents,
                    "warnings": reconcile_warnings,
                }, close_res
            if exit_decision.reason in {
                "HOLD_CLOSE_CONFLICT",
                "HOLD_CLOSE_PLAN_UNALIGNED",
                "HOLD_CLOSE_RESIDUAL_CONFLICT",
                "HOLD_NO_AVAILABLE_QTY",
                "HOLD_ORDERS_UNAVAILABLE",
                "HOLD_ACCOUNT_STALE",
            }:
                return {
                    "decision": {
                        "reason": exit_decision.reason,
                        "remaining": remaining,
                        "diagnostics": exit_decision.diagnostics,
                        "warnings": reconcile_warnings,
                    }
                }, None
        elif updated_pos.get("exit_target") is not None:
            retry_target = int(updated_pos["exit_target"])
            retry_plan = ensure_or_tighten_close_plan(
                state,
                direction=updated_pos["direction"],
                target_qty=retry_target,
                reason="EXIT_RETRY",
                observed_pos_qty=_observed_pos_qty_for_dir(updated_pos["direction"]),
                cycle_id=state.get("position_cycle_id"),
            )
            retry_decision = evaluate_close_decision(
                state,
                contract_id=target_contract,
                direction=updated_pos["direction"],
                trading_day=session.trading_day,
                account=account,
                execution_allowed=True,
                now_ts=exit_now_ts,
                positions_suspect_reason=suspect_pos_warn,
                pos_absent_confirming=pos_absent_confirming,
            )
            if retry_decision.gross_qty > 0 or retry_decision.reason in {
                "HOLD_TTL_COOLDOWN",
                "HOLD_POSITIONS_SUSPECT",
                "HOLD_POS_ABSENT_CONFIRMING",
                "HOLD_ACCOUNT_STALE",
                "HOLD_ORDERS_UNAVAILABLE",
                "HOLD_CLOSE_CONFLICT",
            }:
                retry_cooldown = float(eff_settings.get("exit_retry_cooldown_seconds", 5.0))
                last_retry = float(state.get("last_exit_retry_at") or 0.0)
                now_ts = exit_now_ts
                if now_ts < reduce_cd_until:
                    return {
                        "decision": {
                            "reason": "EXIT_RETRY_TTL_COOLDOWN",
                            "remaining": retry_target,
                            "cooldown_until": reduce_cd_until,
                        },
                        "warnings": reconcile_warnings,
                    }, None
                reduce_pre_send_cd = float(state.get("reduce_pre_send_cooldown_until") or 0.0)
                if now_ts < reduce_pre_send_cd:
                    return {
                        "decision": {
                            "reason": "EXIT_RETRY_COOLDOWN",
                            "remaining": retry_target,
                            "cooldown_until": reduce_pre_send_cd,
                            "pre_send_retry_streak": int(state.get("reduce_pre_send_retry_streak") or 0),
                        },
                        "warnings": reconcile_warnings,
                    }, None
                if auction_blocked:
                    return {
                        "decision": {
                            "reason": "AUCTION_DISABLED",
                            "remaining": retry_target,
                        },
                        "warnings": reconcile_warnings,
                    }, None
                if retry_cooldown > 0 and (now_ts - last_retry) < retry_cooldown and retry_decision.gross_qty > 0:
                    return {
                        "decision": {
                            "reason": "EXIT_RETRY_COOLDOWN",
                            "remaining": retry_target,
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
                if hold_close_reason is not None:
                    return _hold_close_outcome(updated_pos.get("exit_target"))
                if retry_decision.reason in {"HOLD_CLOSE_CONFLICT", "HOLD_ORDERS_UNAVAILABLE"}:
                    return {
                        "decision": {
                            "reason": retry_decision.reason,
                            "remaining": retry_target,
                            "diagnostics": retry_decision.diagnostics,
                            "warnings": reconcile_warnings,
                        }
                    }, None
                if retry_decision.may_dispatch and retry_decision.limit_qty > 0:
                    intents, close_res = _dispatch_close(
                        state=state,
                        contract_id=target_contract,
                        direction=updated_pos["direction"],
                        close_lots=retry_decision.gross_qty,
                        max_new_lots=retry_decision.limit_qty,
                        plan_id=retry_plan.get("plan_id"),
                        dispatch_pos_qty=retry_decision.observed_pos,
                        trading_day=session.trading_day,
                        account=account,
                        tick=tick,
                        bridge=bridge,
                        urgent=True,
                        store=store,
                        all_states=all_states,
                        check_execution_allowed=close_exec_check,
                        now_ts=exit_now_ts,
                    )
                    if (intents or close_res is not None) and not getattr(bridge, "dry_run", False):
                        state["last_exit_retry_at"] = now_ts
                    if close_res is not None and (close_res.raw_details or {}).get("persist_save_error"):
                        reconcile_warnings.append(f"STATE_PERSIST_FAILED:{close_res.raw_details['persist_save_error']}")
                    return {
                        "decision": {
                            "reason": "EXIT_RETRY"
                            if (intents or close_res is not None)
                            else "EXIT_RETRY_WAITING_AVAILABLE",
                            "remaining": retry_target,
                        },
                        "intent": intents[-1] if intents else None,
                        "intents": intents,
                        "warnings": reconcile_warnings,
                    }, close_res
                if retry_decision.gross_qty > 0:
                    return {
                        "decision": {
                            "reason": "EXIT_RETRY_WAITING_AVAILABLE",
                            "remaining": retry_target,
                            "diagnostics": retry_decision.diagnostics,
                        },
                        "warnings": reconcile_warnings,
                    }, None

        if allow_convergence and is_positions_complete(account) and is_orders_complete(account):
            can_converge = eff_check_execution_allowed is None or eff_check_execution_allowed()[0]
            conv_decision = evaluate_excess_convergence(
                state,
                contract_id=target_contract,
                trading_day=session.trading_day,
                account=account,
                execution_allowed=can_converge,
                has_active_open_orders=bool(active_open_orders_for_contract(account, target_contract)),
                now_ts=exit_now_ts,
                last_converge_retry_at=float(state.get("last_converge_retry_at") or 0.0),
                retry_cooldown_seconds=float(eff_settings.get("exit_retry_cooldown_seconds", 5.0)),
                same_dir_confirm_count=int(state.get("same_dir_excess_confirm_count") or 0),
                positions_suspect_reason=suspect_pos_warn,
                out_of_list=out_of_list,
            )
            if conv_decision.may_converge and conv_decision.direction is not None and conv_decision.limit_qty > 0:
                if auction_blocked:
                    return {
                        "decision": {
                            "reason": "AUCTION_DISABLED",
                            "warnings": reconcile_warnings,
                        }
                    }, None
                reduce_pre_send_cd = float(state.get("reduce_pre_send_cooldown_until") or 0.0)
                if exit_now_ts < reduce_pre_send_cd:
                    return {
                        "decision": {
                            "reason": "EXIT_RETRY_COOLDOWN",
                            "cooldown_until": reduce_pre_send_cd,
                            "pre_send_retry_streak": int(state.get("reduce_pre_send_retry_streak") or 0),
                            "warnings": reconcile_warnings,
                        }
                    }, None
                if not getattr(bridge, "dry_run", False):
                    state["last_converge_retry_at"] = exit_now_ts
                    if conv_decision.excess_kind == "SAME_DIR":
                        state["same_dir_excess_confirm_count"] = 0
                conv_intents, conv_res = _dispatch_close(
                    state=state,
                    contract_id=target_contract,
                    direction=conv_decision.direction,
                    close_lots=conv_decision.gross_qty,
                    max_new_lots=conv_decision.limit_qty,
                    plan_id=None,
                    trading_day=session.trading_day,
                    account=account,
                    tick=tick,
                    bridge=bridge,
                    urgent=True,
                    store=store,
                    all_states=all_states,
                    check_execution_allowed=close_exec_check,
                    now_ts=exit_now_ts,
                )
                if conv_res is not None and (conv_res.raw_details or {}).get("persist_save_error"):
                    reconcile_warnings.append(f"STATE_PERSIST_FAILED:{conv_res.raw_details['persist_save_error']}")
                dec_payload: dict[str, Any] = {
                    "reason": "CONVERGE_EXCESS_POS",
                    "direction": conv_decision.direction,
                    "lots": conv_decision.limit_qty,
                }
                if conv_decision.excess_kind == "SAME_DIR":
                    dec_payload["excess_kind"] = "SAME_DIR"
                return {
                    "decision": dec_payload,
                    "intent": conv_intents[-1] if conv_intents else None,
                    "intents": conv_intents,
                    "warnings": reconcile_warnings,
                }, conv_res
        if hold_close_reason in {"HOLD_POSITIONS_SUSPECT", "HOLD_POS_ABSENT_CONFIRMING"}:
            return _hold_close_outcome(updated_pos.get("exit_target"))
        return {
            "decision": {
                "reason": events[-1]["reason"] if events else "HOLD_PROTECT",
                "events": events,
                "warnings": reconcile_warnings,
            }
        }, None

    if allow_convergence and is_positions_complete(account) and is_orders_complete(account):
        can_converge = eff_check_execution_allowed is None or eff_check_execution_allowed()[0]
        last_drift_mono = state.get("last_drift_no_pos_mono")
        post_drift_elapsed = (time.monotonic() - float(last_drift_mono)) if last_drift_mono is not None else None
        conv_flat = evaluate_excess_convergence(
            state,
            contract_id=target_contract,
            trading_day=session.trading_day,
            account=account,
            execution_allowed=can_converge,
            now_ts=exit_now_ts,
            last_converge_retry_at=float(state.get("last_converge_retry_at") or 0.0),
            retry_cooldown_seconds=float(eff_settings.get("exit_retry_cooldown_seconds", 5.0)),
            post_drift_elapsed_seconds=post_drift_elapsed,
            post_drift_confirm_count=int(state.get("post_drift_untracked_confirm_count") or 0),
            positions_suspect_reason=suspect_pos_warn,
            out_of_list=out_of_list,
        )
        if conv_flat.reason in {"HOLD_CLOSE_RESIDUAL_CONFLICT", "HOLD_CLOSE_CONFLICT"} or any(
            w.startswith("CLOSE_RESIDUAL_POS_CONFLICT:") for w in reconcile_warnings
        ):
            return {
                "decision": {
                    "reason": "HOLD_CLOSE_RESIDUAL_CONFLICT"
                    if conv_flat.reason != "HOLD_CLOSE_CONFLICT"
                    else "HOLD_CLOSE_CONFLICT",
                    "warnings": reconcile_warnings,
                }
            }, None
        if conv_flat.reason == "HOLD_POST_DRIFT_UNTRACKED_CONFIRMING":
            return {
                "decision": {
                    "reason": "HOLD_POST_DRIFT_UNTRACKED_CONFIRMING",
                    "confirm_count": int(state.get("post_drift_untracked_confirm_count") or 0),
                    "warnings": reconcile_warnings,
                }
            }, None
        if conv_flat.may_converge and conv_flat.direction is not None and conv_flat.limit_qty > 0:
            if auction_blocked:
                return {
                    "decision": {
                        "reason": "AUCTION_DISABLED",
                        "warnings": reconcile_warnings,
                    }
                }, None
            reduce_pre_send_cd = float(state.get("reduce_pre_send_cooldown_until") or 0.0)
            if exit_now_ts < reduce_pre_send_cd:
                return {
                    "decision": {
                        "reason": "EXIT_RETRY_COOLDOWN",
                        "cooldown_until": reduce_pre_send_cd,
                        "pre_send_retry_streak": int(state.get("reduce_pre_send_retry_streak") or 0),
                        "warnings": reconcile_warnings,
                    }
                }, None
            if not getattr(bridge, "dry_run", False):
                state["last_converge_retry_at"] = exit_now_ts
            conv_intents, conv_res = _dispatch_close(
                state=state,
                contract_id=target_contract,
                direction=conv_flat.direction,
                close_lots=conv_flat.gross_qty,
                max_new_lots=conv_flat.limit_qty,
                plan_id=None,
                trading_day=session.trading_day,
                account=account,
                tick=tick,
                bridge=bridge,
                urgent=True,
                store=store,
                all_states=all_states,
                check_execution_allowed=close_exec_check,
                now_ts=exit_now_ts,
            )
            if conv_res is not None and (conv_res.raw_details or {}).get("persist_save_error"):
                reconcile_warnings.append(f"STATE_PERSIST_FAILED:{conv_res.raw_details['persist_save_error']}")
            return {
                "decision": {
                    "reason": "CONVERGE_EXCESS_POS",
                    "direction": conv_flat.direction,
                    "lots": conv_flat.limit_qty,
                },
                "intent": conv_intents[-1] if conv_intents else None,
                "intents": conv_intents,
                "warnings": reconcile_warnings,
            }, conv_res

    if calendar_unknown:
        return {
            "decision": {
                "reason": "CALENDAR_COVERAGE_UNKNOWN",
                "calendar_status": session.calendar_status,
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

    # M2: Never submit a new OPEN while broker reports an active OPEN order for this contract.
    if is_orders_complete(account) and active_open_orders_for_contract(account, target_contract):
        return {
            "decision": {
                "reason": "ACTIVE_OPEN_ORDER_EXISTS",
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
        not is_positions_complete(account)
        or not is_orders_complete(account)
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

    prev_ds_pre_entry = bool(state.get("day_stop"))
    prev_ds_reason_pre_entry = state.get("day_stop_reason")
    _apply_reduce_stops(state, target_contract, session.trading_day, eff_spec, eff_settings, calendar)
    _log_day_stop_latch(
        target_contract,
        state,
        prev_day_stop=prev_ds_pre_entry,
        prev_reason=prev_ds_reason_pre_entry,
        source="reduce_stops",
    )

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

    pre_send_cd_until = float(state.get("pre_send_cooldown_until") or 0.0)
    if wall_dt.timestamp() < pre_send_cd_until:
        return {
            "decision": {
                "reason": "PRE_SEND_COOLDOWN",
                "pre_send_retry_streak": int(state.get("pre_send_retry_streak") or 0),
                "warnings": reconcile_warnings,
            }
        }, None

    eff_open_symbols = open_symbols if open_symbols is not None else len(account.positions or [])
    if auction_blocked:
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
    if decision.get("day_stop"):
        prev_ds_dec = bool(state.get("day_stop"))
        prev_ds_reason_dec = state.get("day_stop_reason")
        state["day_stop"] = True
        if decision.get("day_stop_reason"):
            state["day_stop_reason"] = decision["day_stop_reason"]
        _log_day_stop_latch(
            target_contract,
            state,
            prev_day_stop=prev_ds_dec,
            prev_reason=prev_ds_reason_dec,
            source=str(decision.get("reason") or "entry_decision"),
        )
    prev_continuation_attempted = state.get("continuation_attempted")
    if decision.get("reason") == "CONTINUATION_ENTRY":
        state["continuation_attempted"] = True

    def _rollback_continuation_attempted() -> None:
        if decision.get("reason") == "CONTINUATION_ENTRY":
            if prev_continuation_attempted is None:
                state.pop("continuation_attempted", None)
            else:
                state["continuation_attempted"] = prev_continuation_attempted

    if decision.get("reason") in {"NORMAL_ENTRY", "CONTINUATION_ENTRY"} and "target" in decision:
        if eff_check_execution_allowed is not None:
            allowed, deny_reason = eff_check_execution_allowed()
            if not allowed:
                _rollback_continuation_attempted()
                return {
                    "decision": {
                        "reason": f"EXECUTION_STOPPED:{deny_reason}",
                        "blocked_action": decision.get("reason"),
                        "warnings": reconcile_warnings,
                    }
                }, None
        target = decision["target"]
        side: Side = "BUY" if target["direction"] == "LONG" else "SELL"
        policy_market = _canonical_policy_market(tick)
        target_mode, price_contexts, ctx_error = _build_entry_price_contexts(
            target,
            side=side,
            tick=tick,
            wall_dt=wall_dt,
        )
        if ctx_error is not None:
            _rollback_continuation_attempted()
            return {
                "decision": {
                    "reason": f"ENTRY_PRICE_BLOCKED:{ctx_error}",
                    "blocked_action": decision.get("reason"),
                    "mode": target_mode,
                },
                "warnings": reconcile_warnings,
            }, None

        price_proposal = select_price(side, policy_market, contexts=price_contexts)
        if target_mode in {"CAP", "PASSIVE"} and price_proposal.get("mode") != target_mode:
            _rollback_continuation_attempted()
            return {
                "decision": {
                    "reason": "ENTRY_PRICE_CONTEXT_EXPIRED",
                    "blocked_action": decision.get("reason"),
                    "mode": target_mode,
                },
                "price_proposal": price_proposal,
                "warnings": reconcile_warnings,
            }, None

        if not bool(price_proposal.get("allowed")):
            _rollback_continuation_attempted()
            return {
                "decision": {
                    "reason": "ENTRY_PRICE_BLOCKED",
                    "blocked_action": decision.get("reason"),
                    "mode": price_proposal.get("mode"),
                    "price_reasons": list(price_proposal.get("reasons") or []),
                },
                "price_proposal": price_proposal,
                "warnings": reconcile_warnings,
            }, None

        entry_exec_check = _make_action_check(
            "OPEN",
            entry_target=target,
            is_continuation=(decision.get("reason") == "CONTINUATION_ENTRY"),
            quote_native_time=tick.get("native_time"),
        )
        if entry_exec_check is not None:
            allowed, deny_reason = entry_exec_check()
            if not allowed:
                _rollback_continuation_attempted()
                return {
                    "decision": {
                        "reason": f"EXECUTION_STOPPED:{deny_reason}",
                        "blocked_action": decision.get("reason"),
                        "warnings": reconcile_warnings,
                    }
                }, None

        is_dry = bool(getattr(bridge, "dry_run", False))
        prev_last_order_ms = state.get("last_order_ms")
        prev_last_order_dir = state.get("last_order_direction")
        prev_target_count = state.get("target_count")
        prev_last_signal_bar = state.get("last_signal_bar")
        if not is_dry:
            if "consume" in decision:
                state["last_signal_bar"] = decision["consume"]
            state["last_order_ms"] = target["order_ms"]
            state["last_order_direction"] = target["direction"]
            state["target_count"] = int(state.get("target_count", 0)) + 1

        price_type: PriceType = "LIMIT"
        price = price_proposal.get("price")

        intent = OrderIntent(
            contract=target_contract,
            side=side,
            offset="OPEN",
            quantity=int(target["quantity"]),
            price_type=price_type,
            price=price,
            client_order_id=uuid4().hex[:16],
        )

        def _rollback_entry_reservation() -> None:
            state["last_signal_bar"] = prev_last_signal_bar
            state["last_order_ms"] = prev_last_order_ms
            state["last_order_direction"] = prev_last_order_dir
            if prev_target_count is None:
                state.pop("target_count", None)
            else:
                state["target_count"] = prev_target_count
            _rollback_continuation_attempted()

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
            check_execution_allowed=entry_exec_check,
            on_pre_send_abort=_rollback_entry_reservation,
            now_ts=wall_dt.timestamp(),
        )
        if res.raw_details and res.raw_details.get("persist_save_error"):
            reconcile_warnings.append(f"STATE_PERSIST_FAILED:{res.raw_details['persist_save_error']}")
        return {
            "decision": decision,
            "price_proposal": price_proposal,
            "intent": intent,
            "warnings": reconcile_warnings,
        }, res

    return {"decision": decision, "warnings": reconcile_warnings}, None


@dataclass(frozen=True)
class ReconcilePendingResult:
    """Result of a single stopped-mode Core reconciliation pass over pending orders."""

    ok: bool
    states: dict[str, dict[str, Any]]
    resolved_contracts: tuple[str, ...] = ()
    warnings_by_contract: dict[str, list[str]] = field(default_factory=dict)
    dirty: bool = False
    has_remaining_unknown: bool = False
    error_stage: str | None = None
    error_message: str | None = None


def _is_pending_uncertain(pending: Any) -> bool:
    if not isinstance(pending, dict):
        return False
    return _coord_is_pending_uncertain(pending) or order_risk(pending).send_uncertain


def _notify_bridge_core_reconciled(
    bridge: TradingBridge | None,
    state_by_symbol: dict[str, dict[str, Any]],
    resolved_contracts: list[str],
) -> bool:
    """Notify Bridge of Core reconciliation results and return whether uncertain orders remain."""
    has_remaining_unknown = any(
        isinstance(st, dict) and _is_pending_uncertain(st.get("pending_order")) for st in state_by_symbol.values()
    )
    notify_fn = getattr(bridge, "notify_core_reconciled", None) if bridge is not None else None
    if callable(notify_fn):
        notify_fn(
            resolved_contracts=resolved_contracts,
            has_remaining_unknown=has_remaining_unknown,
        )
    return has_remaining_unknown


def reconcile_pending_orders_once(
    state_path: str | Path,
    snapshot: AccountSnapshot | None,
    *,
    now_ts: float | None = None,
    bridge: TradingBridge | None = None,
) -> ReconcilePendingResult:
    """Reconcile persisted pending orders against a complete snapshot without trading or day-roll side effects.

    Intended for stopped/read-verified reconciliation callers (such as workbench UI actions) so
    ``strategy_core`` remains the single writer of ``StateStore`` and shares completeness and
    bridge-notification semantics with ``MultiSymbolRunner.reconcile_now()``.
    """
    if snapshot is None or not is_positions_complete(snapshot) or not is_orders_complete(snapshot):
        return ReconcilePendingResult(
            ok=False,
            states={},
            error_stage="snapshot",
            error_message="当前账户快照不可读或不完整，无法完成核对；稍后将自动重试",
        )
    store = StateStore(state_path)
    try:
        states = store.load()
    except Exception as exc:
        return ReconcilePendingResult(
            ok=False,
            states={},
            error_stage="load",
            error_message=str(exc),
        )
    rec_plan = plan_reconciliation(states, snapshot=snapshot, now_ts=now_ts)
    if (
        (rec_plan.need_orders_all_scope and not is_orders_scope_all(snapshot))
        or (rec_plan.need_trades_sync and not is_trades_complete(snapshot))
    ) and bridge is not None:
        full_fn = getattr(bridge, "get_full_orders_account", None)
        trades_fn = getattr(bridge, "get_full_account_with_trades", None)
        try:
            if rec_plan.need_orders_all_scope and not is_orders_scope_all(snapshot) and callable(full_fn):
                full_snap = full_fn(
                    ensure_all=True,
                    include_trades=rec_plan.need_trades_sync and not is_trades_complete(snapshot),
                    urgent=rec_plan.urgent,
                )
                if is_positions_complete(full_snap) and is_orders_complete(full_snap):
                    snapshot = full_snap
            elif rec_plan.need_trades_sync and not is_trades_complete(snapshot) and callable(trades_fn):
                full_snap = trades_fn(force=False, min_interval_seconds=5.0 if rec_plan.urgent else None)
                if is_positions_complete(full_snap) and is_orders_complete(full_snap):
                    snapshot = full_snap
        except Exception:
            pass
    before_json = json.dumps(states, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    resolved: list[str] = []
    warnings_by_contract: dict[str, list[str]] = {}
    eff_now_ts = time.time() if now_ts is None else float(now_ts)
    for cid, st in states.items():
        if not isinstance(st, dict) or st.get("pending_order") is None:
            continue
        warns = reconcile_symbol_state(st, cid, snapshot, trading_day=st.get("trading_day"), now_ts=eff_now_ts)
        if st.get("pending_order") is None or any(w.startswith("PENDING_BOUND:") for w in warns):
            resolved.append(cid)
        if warns:
            warnings_by_contract[cid] = list(warns)
    after_json = json.dumps(states, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    dirty = after_json != before_json
    if dirty:
        try:
            store.save_if_dirty(states)
        except Exception as exc:
            has_remaining_unknown = any(
                isinstance(st, dict) and _is_pending_uncertain(st.get("pending_order")) for st in states.values()
            )
            return ReconcilePendingResult(
                ok=False,
                states=states,
                warnings_by_contract=warnings_by_contract,
                dirty=True,
                has_remaining_unknown=has_remaining_unknown,
                error_stage="save",
                error_message=str(exc),
            )
    has_remaining_unknown = _notify_bridge_core_reconciled(bridge, states, resolved)
    return ReconcilePendingResult(
        ok=True,
        states=states,
        resolved_contracts=tuple(resolved),
        warnings_by_contract=warnings_by_contract,
        dirty=dirty,
        has_remaining_unknown=has_remaining_unknown,
    )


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
        ctp_front_fallbacks: tuple[str, ...] | list[str] = (),
        broker_id: str = "9999",
        state_path: str | Path = ".local/wh6-bridge/state.json",
        check_execution_allowed: Callable[[], tuple[bool, str]] | None = None,
        clock: Callable[[], datetime] | None = None,
    ) -> None:
        self.ctp_front = ctp_front
        self.ctp_front_fallbacks = tuple(str(x).strip() for x in ctp_front_fallbacks if str(x).strip())
        self.broker_id = broker_id
        self.settings = settings
        self.bridge = bridge
        self.calendar = calendar
        self.check_execution_allowed = check_execution_allowed
        self._clock_explicit: bool = clock is not None
        self._clock: Callable[[], datetime] = clock if clock is not None else (lambda: datetime.now(_BEIJING))
        self.symbols_by_contract = {resolve_contract_id(s): s for s in symbols}
        self.aggregators = {cid: BarAggregator() for cid in self.symbols_by_contract}
        self.store = StateStore(state_path, backup_interval_seconds=300.0)
        self.state_by_symbol = self.store.load()
        for cid in self.symbols_by_contract:
            self.state_by_symbol.setdefault(cid, default_symbol_state())
        self._last_snapshots: dict[str, MarketQuote] = {}
        self._quote_reject_log_at: dict[tuple[str, str], float] = {}
        self._last_pending_reconcile_mono: float = 0.0
        self._pending_reconcile_interval: float = 2.0
        self._last_all_orders_escalation_mono: float = 0.0
        self._last_valid_account: AccountSnapshot | None = None
        self._account_sync_failures: int = 0
        self._account_sync_next_retry_mono: float = 0.0
        self._last_account_sync_error: str | None = None
        self._mass_drop_confirm: dict[str, Any] | None = None
        # In-memory only: distinguish cold-start vs live cross-day rolls per contract.
        self._seen_live_day_by_symbol: dict[str, str] = {}
        self._startup_verified_by_symbol: set[tuple[str, str]] = set()
        self._settings_lock = threading.Lock()
        self._pending_settings: dict[str, Any] | None = None
        self.client: MarketFeed = market_feed or create_ctp_market_client(
            ctp_front,
            fallback_front_urls=self.ctp_front_fallbacks,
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

        # M2: Also include ALL unmatched active broker OPEN orders in margin/symbol occupancy.
        matched_order_ids: set[str] = set()
        matched_client_ids: set[str] = set()
        for st in state_by_symbol.values():
            p = st.get("pending_order")
            if isinstance(p, dict):
                p_oid = str(p.get("order_id") or p.get("native_id") or "").strip()
                p_cid = str(p.get("client_order_id") or p.get("child_order_id") or "").strip()
                if p_oid:
                    matched_order_ids.add(p_oid)
                if p_cid:
                    matched_client_ids.add(p_cid)
        for o in account.orders or []:
            if o.offset != "OPEN" or is_terminal_order_status(o.status):
                continue
            rem_qty = order_remaining_qty(o)
            if rem_qty <= 0:
                continue
            o_oid = (o.order_id or "").strip()
            o_cid = (o.client_order_id or "").strip()
            if (o_oid and o_oid in matched_order_ids) or (o_cid and o_cid in matched_client_ids):
                continue
            norm_cid = o.contract.strip().upper()
            if norm_cid not in open_pos_contracts:
                extra_symbols.add(norm_cid)
            spec = next(
                (sp for k, sp in symbols_by_contract.items() if k.strip().upper() == norm_cid),
                {},
            )
            mpl_raw = spec.get("margin_per_lot")
            if mpl_raw is not None:
                try:
                    mpl = Decimal(str(mpl_raw))
                    if mpl > 0:
                        extra_margin += mpl * rem_qty
                        continue
                except Exception:
                    pass
            mult_raw = spec.get("multiplier")
            if mult_raw is not None and o.price is not None and o.price > 0:
                try:
                    mult = Decimal(str(mult_raw))
                    if mult > 0:
                        extra_margin += o.price * mult * Decimal("0.15") * rem_qty
                        continue
                except Exception:
                    pass
            indeterminate = True

        return extra_margin, len(extra_symbols), indeterminate

    @staticmethod
    def _is_pending_uncertain(pending: Any) -> bool:
        return _is_pending_uncertain(pending)

    def _sync_bridge_reconciliation_state(self, resolved_contracts: list[str]) -> None:
        """Notify Bridge when Core has resolved uncertain pending orders so channel flags auto-clear."""
        _notify_bridge_core_reconciled(self.bridge, self.state_by_symbol, resolved_contracts)

    @staticmethod
    def _make_stale_account_snapshot(base: AccountSnapshot | None) -> AccountSnapshot:
        """Build a non-authoritative stale snapshot preserving last-valid data for reference only."""
        if base is None:
            return AccountSnapshot(
                captured_at=datetime.now(_BEIJING).isoformat(),
                positions=None,
                orders=None,
                trades=None,
                extra={
                    "stale": True,
                    "positions_complete": False,
                    "orders_complete": False,
                    "trades_complete": False,
                },
            )
        extra = dict(base.extra) if isinstance(base.extra, dict) else {}
        extra.update(
            {
                "stale": True,
                "positions_complete": False,
                "orders_complete": False,
                "trades_complete": False,
            }
        )
        return AccountSnapshot(
            captured_at=base.captured_at,
            equity=base.equity,
            available=base.available,
            risk_ratio=base.risk_ratio,
            margin=base.margin,
            frozen_margin=base.frozen_margin,
            current_contract=base.current_contract,
            positions=base.positions,
            orders=base.orders,
            trades=base.trades,
            extra=extra,
        )

    def _needs_full_orders_scope(self, snapshot: AccountSnapshot | None = None) -> bool:
        """Return True when pending absence confirmation or 2411 startup fallback requires ALL orders scope."""
        return plan_reconciliation(
            self.state_by_symbol,
            snapshot=snapshot,
            now_ts=time.time(),
            configured_contracts=self.symbols_by_contract.keys(),
        ).need_orders_all_scope

    def _fetch_account_safe(
        self,
        now_mono: float,
        *,
        force: bool = False,
        require_all_orders: bool = False,
        require_trades: bool = False,
    ) -> tuple[AccountSnapshot, str | None]:
        """Fetch account snapshot with bounded backoff on transient errors, never forging fresh completeness."""
        if not force and now_mono < self._account_sync_next_retry_mono:
            return self._make_stale_account_snapshot(self._last_valid_account), self._last_account_sync_error
        try:
            full_fetch = getattr(self.bridge, "get_full_orders_account", None)
            trades_fetch = getattr(self.bridge, "get_full_account_with_trades", None)
            configured = self.symbols_by_contract.keys()
            rec_plan = plan_reconciliation(
                self.state_by_symbol,
                now_ts=time.time(),
                configured_contracts=configured,
            )
            want_all = require_all_orders or rec_plan.need_orders_all_scope
            want_trades = require_trades or rec_plan.need_trades_sync
            if require_all_orders and callable(full_fetch):
                snap = full_fetch(ensure_all=True, include_trades=want_trades, urgent=rec_plan.urgent)
                self._last_all_orders_escalation_mono = now_mono
            elif require_trades and callable(trades_fetch) and not want_all:
                snap = trades_fetch(force=False, min_interval_seconds=5.0 if rec_plan.urgent else None)
            else:
                snap = self.bridge.get_account()
                rec_plan = plan_reconciliation(
                    self.state_by_symbol,
                    snapshot=snap,
                    now_ts=time.time(),
                    configured_contracts=configured,
                )
                need_all_now = (require_all_orders or rec_plan.need_orders_all_scope) and not is_orders_scope_all(snap)
                need_trades_now = (require_trades or rec_plan.need_trades_sync) and not is_trades_complete(snap)
                esc_interval = 3.0 if rec_plan.urgent else 15.0
                esc_due = (
                    force
                    or self._last_all_orders_escalation_mono <= 0.0
                    or (now_mono - self._last_all_orders_escalation_mono) >= esc_interval
                )
                if need_all_now and esc_due and callable(full_fetch):
                    snap = full_fetch(ensure_all=True, include_trades=need_trades_now, urgent=rec_plan.urgent)
                    self._last_all_orders_escalation_mono = now_mono
                elif need_trades_now and callable(trades_fetch):
                    snap = trades_fetch(force=False, min_interval_seconds=5.0 if rec_plan.urgent else None)
        except BridgeError as exc:
            if exc.code == "E_WH6_ACCOUNT_MISMATCH":
                raise
            self._account_sync_failures += 1
            backoff = min(15.0, 2.0 * (2 ** min(self._account_sync_failures - 1, 3)))
            self._account_sync_next_retry_mono = now_mono + backoff
            self._last_account_sync_error = str(exc)
            return self._make_stale_account_snapshot(self._last_valid_account), self._last_account_sync_error
        self._last_valid_account = snap
        self._account_sync_failures = 0
        self._account_sync_next_retry_mono = 0.0
        self._last_account_sync_error = None
        return snap, None

    def _apply_positions_suspect_guard(self, account: AccountSnapshot) -> AccountSnapshot:
        """Detect sudden multi-contract disappearance or unexplained empty-margin snapshots (L1b + L2).

        Marks only the 1st independent suspect snapshot with ``positions_suspect_reason`` so transient
        WH6 mid-refresh truncations cannot wipe positions, trigger duplicate opens, or trigger false
        convergence liquidations; 2 consecutive independent snapshots release the guard automatically.
        """
        if not is_positions_complete(account) or account.positions is None:
            self._mass_drop_confirm = None
            return account
        extra = dict(account.extra or {})
        held_cids: list[str] = []
        missing_cids: list[str] = []
        for cid, st in self.state_by_symbol.items():
            if not isinstance(st, dict):
                continue
            pos = st.get("position")
            if not isinstance(pos, dict):
                continue
            held_cids.append(cid)
            exp_dir = "LONG" if pos.get("direction") == "LONG" else "SHORT"
            norm_cid = cid.strip().upper()
            found = any(p.contract.strip().upper() == norm_cid and p.direction == exp_dir for p in account.positions)
            if not found:
                prev_qty = position_actual_qty(pos)
                if not has_matched_filled_reduce_order(st, cid, exp_dir, prev_qty, account):
                    missing_cids.append(cid)

        suspect_reason: str | None = None
        if len(missing_cids) >= 2:
            suspect_reason = "POSITIONS_SUSPECT_MASS_DROP"
        elif extra.get("positions_margin_suspect") is True and len(held_cids) >= 1:
            suspect_reason = "POSITIONS_SUSPECT_MARGIN_MISMATCH"

        if suspect_reason is None:
            self._mass_drop_confirm = None
            return account

        key = (tuple(sorted(missing_cids)), suspect_reason)
        captured_mono = extra.get("captured_mono")
        prev = self._mass_drop_confirm
        if prev is None or prev.get("key") != key:
            count = 1
        elif captured_mono is not None and prev.get("captured_mono") == captured_mono:
            count = int(prev.get("count") or 1)
        else:
            count = int(prev.get("count") or 1) + 1
        self._mass_drop_confirm = {"key": key, "captured_mono": captured_mono, "count": count}

        if count < 2:
            logging.getLogger("wh_helper.reconcile").warning(
                "Suspect positions snapshot guarded (count=%s/2): reason=%s missing=%s held=%s pos_len=%s lvm=%s equity=%s available=%s orders_complete=%s",
                count,
                suspect_reason,
                sorted(missing_cids),
                len(held_cids),
                len(account.positions),
                extra.get("positions_lvm_count"),
                account.equity,
                account.available,
                is_orders_complete(account),
            )
            extra["positions_suspect_reason"] = suspect_reason
            return replace(account, extra=extra)
        return account

    def reconcile_now(self, *, now: datetime | None = None) -> list[dict[str, Any]]:
        """Immediately query account snapshot and reconcile active, pending, or broker-occupied symbols."""
        wall_dt = (now or datetime.now(_BEIJING)).astimezone(_BEIJING)
        rec_plan = plan_reconciliation(
            self.state_by_symbol,
            now_ts=wall_dt.timestamp(),
            include_startup_trades=True,
            configured_contracts=self.symbols_by_contract.keys(),
        )
        account, acct_err = self._fetch_account_safe(
            time.monotonic(),
            force=True,
            require_all_orders=rec_plan.need_orders_all_scope,
            require_trades=rec_plan.need_trades_sync,
        )
        account = self._apply_positions_suspect_guard(account)
        resolved_contracts: list[str] = []
        events: list[dict[str, Any]] = []
        pos_contracts = (
            {p.contract.strip().upper() for p in account.positions if int(p.total_qty) > 0}
            if is_positions_complete(account) and account.positions is not None
            else set()
        )
        open_order_contracts = (
            {
                o.contract.strip().upper()
                for o in account.orders
                if o.offset == "OPEN" and not is_terminal_order_status(o.status) and order_remaining_qty(o) > 0
            }
            if is_orders_complete(account) and account.orders is not None
            else set()
        )
        startup_trades, startup_kind = select_startup_trades(account)
        trade_contracts = (
            {t.contract.strip().upper() for t in startup_trades if t.contract} if startup_trades is not None else set()
        )
        eff_settings = _effective_settings(self.settings)
        for cid, st in self.state_by_symbol.items():
            norm_cid = cid.strip().upper()
            session = resolve_session_window(cid, wall_dt, calendar=self.calendar)
            calendar_unknown = session.from_calendar and session.calendar_status != "COMPLETE"
            in_break = session.is_break or (not session.from_calendar and is_in_trading_break(cid, wall_dt))
            can_roll_day = (not in_break) and (not calendar_unknown) and session.trading_day_confirmed
            prev_live_day = self._seen_live_day_by_symbol.get(cid)
            is_live_roll = bool(can_roll_day and prev_live_day and session.trading_day > prev_live_day)
            _roll_day_if_needed(st, session.trading_day, allow_reset=can_roll_day, is_live_roll=is_live_roll)
            if can_roll_day and session.trading_day:
                self._seen_live_day_by_symbol[cid] = session.trading_day
            reconcile_day = st.get("trading_day") or session.trading_day
            replacing_fallback = (
                startup_kind == "trades"
                and st.get("startup_inferred_day") == reconcile_day
                and st.get("startup_inferred_source") == "orders_fill_fallback"
            )
            needs_legacy_check = (
                (cid, reconcile_day) not in self._startup_verified_by_symbol
                and st.get("startup_inferred_day") == reconcile_day
                and st.get("startup_inferred_source") is None
            )
            needs_startup_infer = (
                startup_trades is not None
                and norm_cid in trade_contracts
                and (st.get("startup_inferred_day") != reconcile_day or replacing_fallback or needs_legacy_check)
            )
            if (
                st.get("pending_order") is None
                and st.get("position") is None
                and norm_cid not in pos_contracts
                and norm_cid not in open_order_contracts
                and not needs_startup_infer
            ):
                continue
            had_pending = st.get("pending_order") is not None
            had_local_fills_before_sync = bool(
                reconcile_day
                and any(
                    isinstance(f, dict)
                    and str(f.get("trading_day") or "") == reconcile_day
                    and (bool(f.get("managed")) or str(f.get("trade_key") or "").startswith("ord-"))
                    for f in (st.get("fills") or [])
                )
            )
            warns = reconcile_symbol_state(
                st,
                cid,
                account,
                trading_day=reconcile_day,
                now_ts=wall_dt.timestamp(),
            )
            spec = self.symbols_by_contract.get(cid)
            if spec is not None and needs_startup_infer:
                infer_warning = apply_startup_trade_inference(
                    st,
                    contract_id=cid,
                    account=account,
                    spec=_effective_spec(spec),
                    trade_settings=eff_settings,
                    trading_day=reconcile_day,
                    allow_reverify_legacy=needs_legacy_check,
                    pre_sync_has_local_fills=had_local_fills_before_sync,
                )
                if (
                    reconcile_day
                    and st.get("startup_inferred_day") == reconcile_day
                    and st.get("startup_inferred_source") in {"trades", "live_roll", "live_ledger"}
                ):
                    self._startup_verified_by_symbol.add((cid, reconcile_day))
                if infer_warning is not None:
                    warns.append(infer_warning)
                    _apply_reduce_stops(st, cid, reconcile_day, _effective_spec(spec), eff_settings, self.calendar)
            if acct_err:
                warns.insert(0, f"ACCOUNT_READ_FAILED:{acct_err}")
            if had_pending and (st.get("pending_order") is None or any(w.startswith("PENDING_BOUND:") for w in warns)):
                resolved_contracts.append(cid)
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
            for st in self.state_by_symbol.values():
                if isinstance(st, dict):
                    st.pop("persist_error", None)
        except Exception as exc:
            err_msg = f"reconcile_now 写盘失败: {exc}"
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

    def repair_state(
        self,
        *,
        action: str,
        contract_id: str = "",
        snapshot: AccountSnapshot | None = None,
        current_trading_day: str = "",
        min_stuck_seconds: float = 60.0,
        reason: str = "",
        now: datetime | None = None,
    ) -> dict[str, Any]:
        """Run one controlled single-writer state repair against a fresh complete snapshot."""
        from strategy_core.state.repair import repair_in_memory_states

        wall_dt = (now or datetime.now(_BEIJING)).astimezone(_BEIJING)
        effective_snapshot = snapshot
        if effective_snapshot is None and str(action or "").strip().lower() != "restore_corrupted_state":
            account, _acct_err = self._fetch_account_safe(
                time.monotonic(),
                force=True,
                require_all_orders=True,
                require_trades=False,
            )
            effective_snapshot = self._apply_positions_suspect_guard(account)

        tday = str(current_trading_day or "").strip()
        if not tday and self.symbols_by_contract:
            first_cid = next(iter(self.symbols_by_contract))
            try:
                tday = resolve_session_window(first_cid, wall_dt, calendar=self.calendar).trading_day
            except Exception:
                tday = ""

        res = repair_in_memory_states(
            self.state_by_symbol,
            action=action,
            contract_id=contract_id,
            snapshot=effective_snapshot,
            configured_contracts=self.symbols_by_contract.keys(),
            symbols_by_contract=self.symbols_by_contract,
            current_trading_day=tday,
            min_stuck_seconds=min_stuck_seconds,
            now_ts=wall_dt.timestamp(),
            reason=reason,
        )
        if res.get("ok") and res.get("mutated"):
            try:
                _save_state_with_short_retry(self.store, self.state_by_symbol, force=True)
                for st in self.state_by_symbol.values():
                    if isinstance(st, dict):
                        st.pop("persist_error", None)
                res["persisted"] = True
            except Exception as exc:
                res["ok"] = False
                res["persisted"] = False
                res["code"] = "E_STATE_PERSIST_FAILED"
                res["message"] = f"状态修复写盘失败: {exc}"
        return res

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
        if self._clock_explicit or now is None:
            step_clock = self._clock
        else:
            step_offset = wall_dt - datetime.now(_BEIJING)
            step_clock = lambda _off=step_offset: datetime.now(_BEIJING) + _off
        eff_settings = _effective_settings(self.settings)

        for cid in self.symbols_by_contract:
            st_cfg = self.state_by_symbol.get(cid)
            if isinstance(st_cfg, dict):
                st_cfg.pop("_ephemeral_out_of_list", None)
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
                if pos.get("exit_target") is not None and position_actual_qty(pos) > int(pos["exit_target"]):
                    due_contracts.append(cid)
                    continue
            if pending is not None:
                if (time.time() - float(pending.get("submitted_at", time.time()))) >= ttl_sec or pending_reconcile_due:
                    due_contracts.append(cid)
                    continue
            cp = st.get("close_plan")
            if isinstance(cp, dict) and (
                cp.get("status") == "RECONCILING"
                or cp.get("residual_conflict") is not None
                or (cp.get("status") == "SATISFIED" and not cp.get("aligned_after_satisfied"))
            ):
                if pending_reconcile_due:
                    due_contracts.append(cid)
                    continue
            if int(st.get("pos_absent_confirm_count") or 0) > 0 and pending_reconcile_due:
                due_contracts.append(cid)

        # M6: Account sync is decoupled from fresh ticks via _pending_reconcile_interval.
        if not snapped_contracts and not urgent_close_contracts and not due_contracts and not pending_reconcile_due:
            return []

        if pending_reconcile_due:
            self._last_pending_reconcile_mono = now_mono

        account, account_sync_err = self._fetch_account_safe(
            now_mono,
            force=bool(urgent_close_contracts),
        )
        account = self._apply_positions_suspect_guard(account)
        # Also include managed contracts with untracked/opposite broker positions, unmatched active OPEN
        # orders, same-direction excess, or in-progress confirmation counters that must be reset on incomplete reads.
        unconfigured_due: list[str] = []
        pruned_unconfigured = False
        configured_norm = {cid.strip().upper() for cid in self.symbols_by_contract}
        if is_positions_complete(account) and is_orders_complete(account):
            assert account.positions is not None
            seen_unconf: set[str] = set()
            suspect_snap = bool((account.extra or {}).get("positions_suspect_reason"))
            norm_state_keys: dict[str, list[str]] = {}
            for existing_cid in self.state_by_symbol:
                norm_state_keys.setdefault(existing_cid.strip().upper(), []).append(existing_cid)
            for p in account.positions:
                if int(p.total_qty) <= 0:
                    continue
                norm_p = p.contract.strip().upper()
                if norm_p in configured_norm or norm_p in seen_unconf:
                    continue
                if not suspect_snap:
                    seen_unconf.add(norm_p)
                    candidates = norm_state_keys.get(norm_p, [])
                    target_key = candidates[0] if len(candidates) == 1 else p.contract
                    unconfigured_due.append(target_key)
            for out_cid, out_st in list(self.state_by_symbol.items()):
                if out_cid in self.symbols_by_contract:
                    continue
                norm_out = out_cid.strip().upper()
                if norm_out in seen_unconf:
                    continue
                if isinstance(out_st, dict) and (
                    out_st.get("pending_order") is not None
                    or out_st.get("close_plan") is not None
                    or out_st.get("position") is not None
                ):
                    seen_unconf.add(norm_out)
                    unconfigured_due.append(out_cid)
                elif not suspect_snap and isinstance(out_st, dict):
                    sess_out = resolve_session_window(out_cid, wall_dt, calendar=self.calendar)
                    confirmed_day = (
                        sess_out.trading_day
                        if sess_out.trading_day_confirmed
                        and not (sess_out.from_calendar and sess_out.calendar_status != "COMPLETE")
                        else None
                    )
                    if not should_retain_unconfigured_state(
                        out_st,
                        current_trading_day=confirmed_day,
                        now_ts=wall_dt.timestamp(),
                    ):
                        self.state_by_symbol.pop(out_cid, None)
                        pruned_unconfigured = True
            for cid, st in self.state_by_symbol.items():
                if (
                    cid not in self.symbols_by_contract
                    or cid in snapped_contracts
                    or cid in urgent_close_contracts
                    or cid in due_contracts
                ):
                    continue
                if st.get("pending_order") is not None:
                    continue
                exp_dir = st["position"]["direction"] if st.get("position") is not None else None
                norm_cid = cid.strip().upper()
                has_excess = any(
                    p.contract.strip().upper() == norm_cid
                    and int(p.total_qty) - active_close_reserved_qty(account, cid, p.direction) > 0
                    and (exp_dir is None or p.direction != exp_dir)
                    for p in account.positions
                )
                has_unmatched_open = bool(unmatched_active_open_orders(account, cid, st.get("pending_order")))
                pos_cur = st.get("position")
                has_same_dir_excess = isinstance(pos_cur, dict) and position_actual_qty(
                    pos_cur
                ) > position_target_max_qty(pos_cur)
                pos_changed_or_confirming = False
                if isinstance(pos_cur, dict):
                    same_dir_qty = sum(
                        int(p.total_qty)
                        for p in account.positions
                        if p.contract.strip().upper() == norm_cid and p.direction == exp_dir
                    )
                    pos_changed_or_confirming = (
                        same_dir_qty != position_actual_qty(pos_cur)
                        or same_dir_qty != position_target_max_qty(pos_cur)
                        or int(st.get("same_dir_excess_confirm_count") or 0) > 0
                        or int(st.get("pos_absent_confirm_count") or 0) > 0
                    )
                if has_excess or has_unmatched_open or has_same_dir_excess or pos_changed_or_confirming:
                    due_contracts.append(cid)
        else:
            for cid, st in self.state_by_symbol.items():
                if (
                    cid not in self.symbols_by_contract
                    or cid in snapped_contracts
                    or cid in urgent_close_contracts
                    or cid in due_contracts
                ):
                    continue
                has_excess_progress = int(st.get("same_dir_excess_confirm_count") or 0) > 0
                has_pos_absent_progress = int(st.get("pos_absent_confirm_count") or 0) > 0
                has_open_shrink_progress = int(st.get("open_shrink_confirm_count") or 0) > 0
                pending_cur = st.get("pending_order")
                has_absent_progress = isinstance(pending_cur, dict) and (
                    int(pending_cur.get("ttl_absent_confirm_count") or 0) > 0
                    or bool(pending_cur.get("identity_conflict"))
                )
                cp_cur = st.get("close_plan")
                has_plan_reconciling = isinstance(cp_cur, dict) and (
                    cp_cur.get("status") == "RECONCILING"
                    or cp_cur.get("residual_conflict") is not None
                    or (cp_cur.get("status") == "SATISFIED" and not cp_cur.get("aligned_after_satisfied"))
                )
                if (
                    has_excess_progress
                    or has_pos_absent_progress
                    or has_open_shrink_progress
                    or has_absent_progress
                    or has_plan_reconciling
                ):
                    due_contracts.append(cid)
        if not snapped_contracts and not urgent_close_contracts and not due_contracts and not unconfigured_due:
            if pruned_unconfigured:
                try:
                    _save_state_with_short_retry(self.store, self.state_by_symbol, force=False)
                except Exception:
                    pass
            return []
        active_count = max(
            1,
            sum(
                1
                for cid, s in self.symbols_by_contract.items()
                if s.get("enabled", True) and not self.state_by_symbol[cid].get("day_stop")
            ),
        )
        open_count = len({p.contract for p in (account.positions or []) if p.total_qty > 0})

        # Prioritize scheduled tail-close (both without and with fresh ticks), then protection/exit/pending,
        # before flat symbols that may increase risk.
        urgent_snaps = [
            s
            for s in snaps
            if s.contract_id in self.symbols_by_contract
            and self.state_by_symbol[s.contract_id].get("position") is not None
            and in_scheduled_close_window(
                resolve_session_window(s.contract_id, wall_dt, calendar=self.calendar),
                wall_dt,
                close_before_seconds=close_before,
            )
        ]
        urgent_snap_ids = {s.contract_id for s in urgent_snaps}
        priority_snaps = [
            s
            for s in snaps
            if s.contract_id in self.symbols_by_contract
            and s.contract_id not in urgent_snap_ids
            and (
                self.state_by_symbol[s.contract_id].get("position") is not None
                or self.state_by_symbol[s.contract_id].get("pending_order") is not None
            )
        ]
        flat_snaps = [
            s
            for s in snaps
            if s.contract_id in self.symbols_by_contract
            and s.contract_id not in urgent_snap_ids
            and self.state_by_symbol[s.contract_id].get("position") is None
            and self.state_by_symbol[s.contract_id].get("pending_order") is None
        ]

        events: list[dict[str, Any]] = []
        resolved_contracts: list[str] = []
        account_dirty = False

        def _attach_sync_err(out: dict[str, Any]) -> None:
            if not account_sync_err:
                return
            warns = out.setdefault("warnings", [])
            if isinstance(warns, list):
                warns.append(f"ACCOUNT_READ_FAILED:{account_sync_err}")

        def _run_due_contract(cid: str) -> None:
            nonlocal account, open_count, account_dirty
            if account_dirty:
                account, _ = self._fetch_account_safe(time.monotonic(), force=True)
                account = self._apply_positions_suspect_guard(account)
                open_count = len({p.contract for p in (account.positions or []) if p.total_qty > 0})
                account_dirty = False
            spec = self.symbols_by_contract[cid]
            st = self.state_by_symbol[cid]
            had_uncertain_pending = self._is_pending_uncertain(st.get("pending_order"))
            agg = self.aggregators[cid]
            session = resolve_session_window(cid, wall_dt, calendar=self.calendar)
            calendar_unknown = session.from_calendar and session.calendar_status != "COMPLETE"
            in_break = session.is_break or (not session.from_calendar and is_in_trading_break(cid, wall_dt))
            can_roll_day = (not in_break) and (not calendar_unknown) and session.trading_day_confirmed
            prev_live_day = self._seen_live_day_by_symbol.get(cid)
            is_live_roll = bool(can_roll_day and prev_live_day and session.trading_day > prev_live_day)
            reverify_day = st.get("trading_day") or session.trading_day
            allow_reverify_legacy = bool(reverify_day and (cid, reverify_day) not in self._startup_verified_by_symbol)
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
                allow_convergence=not bool((account.extra or {}).get("positions_suspect_reason")),
                store=self.store,
                all_states=self.state_by_symbol,
                clock=step_clock,
                check_execution_allowed=self.check_execution_allowed,
                is_live_roll=is_live_roll,
                allow_reverify_legacy=allow_reverify_legacy,
            )
            if can_roll_day and session.trading_day:
                self._seen_live_day_by_symbol[cid] = session.trading_day
            eff_verified_day = st.get("trading_day") or session.trading_day
            if (
                eff_verified_day
                and st.get("startup_inferred_day") == eff_verified_day
                and st.get("startup_inferred_source") in {"trades", "live_roll", "live_ledger"}
            ):
                self._startup_verified_by_symbol.add((cid, eff_verified_day))
            _attach_sync_err(outcome)
            if had_uncertain_pending and not self._is_pending_uncertain(st.get("pending_order")):
                resolved_contracts.append(cid)
            if exec_res is not None:
                account_dirty = True
            decision_obj = outcome.get("decision") if isinstance(outcome, dict) else None
            if (
                isinstance(decision_obj, dict)
                and decision_obj.get("reason")
                in {
                    "HOLD_CLOSE_RESIDUAL_CONFLICT",
                    "HOLD_CLOSE_PLAN_UNALIGNED",
                    "HOLD_CLOSE_CONFLICT",
                }
                and self._account_sync_failures == 0
            ):
                self._last_pending_reconcile_mono = 0.0
            events.append(
                {
                    "contract_id": cid,
                    "last": last_snap.last if last_snap is not None else None,
                    "outcome": outcome,
                    "exec_result": exec_res,
                    **self._build_event_telemetry(cid, spec, last_snap, st, agg, session),
                }
            )

        def _run_snap(snap: MarketQuote) -> None:
            nonlocal account, open_count, account_dirty
            spec = self.symbols_by_contract.get(snap.contract_id)
            if spec is None:
                return
            session = resolve_session_window(
                snap.contract_id,
                wall_dt,
                calendar=self.calendar,
            )
            max_age_cfg = float(self.settings.get("max_quote_age_seconds") or 0.0)
            snap_valid, _snap_block_reason = evaluate_quote_admissibility(
                snap,
                session_trading_day=session.trading_day,
                now_dt=wall_dt,
                max_quote_age_seconds=max_age_cfg,
                future_skew_seconds=float(self.settings.get("max_quote_future_seconds", 5.0)),
                contract_id=snap.contract_id,
                calendar=self.calendar,
            )
            agg = self.aggregators[snap.contract_id]
            if snap_valid:
                self._last_snapshots[snap.contract_id] = snap
                if snap.last and snap.source_time_utc:
                    dt = datetime.fromisoformat(snap.source_time_utc.replace("Z", "+00:00")).astimezone(_BEIJING)
                    agg.update(float(snap.last), dt)
            else:
                reject_reason_key = str(_snap_block_reason or "QUOTE_INVALID")
                reject_key = (snap.contract_id, reject_reason_key)
                now_mono_q = time.monotonic()
                if now_mono_q - self._quote_reject_log_at.get(reject_key, 0.0) >= 60.0:
                    self._quote_reject_log_at[reject_key] = now_mono_q
                    _logger.warning(
                        "Quote rejected: cid=%s reason=%s source_time=%s trading_day=%s session_day=%s",
                        snap.contract_id,
                        reject_reason_key,
                        getattr(snap, "source_time_utc", None),
                        getattr(snap, "trading_day", None),
                        session.trading_day,
                    )
            st = self.state_by_symbol[snap.contract_id]
            had_uncertain_pending = self._is_pending_uncertain(st.get("pending_order"))
            is_risk_increasing_candidate = st.get("position") is None and st.get("pending_order") is None
            if is_risk_increasing_candidate and account_dirty:
                account, _ = self._fetch_account_safe(time.monotonic(), force=True)
                account = self._apply_positions_suspect_guard(account)
                open_count = len({p.contract for p in (account.positions or []) if p.total_qty > 0})
                account_dirty = False

            allow_this_entry = True
            block_reason: str | None = None
            suspect_snap_reason = str((account.extra or {}).get("positions_suspect_reason") or "").strip()
            allow_this_convergence = True
            if suspect_snap_reason:
                allow_this_entry = False
                block_reason = suspect_snap_reason
                allow_this_convergence = False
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

            calendar_unknown = session.from_calendar and session.calendar_status != "COMPLETE"
            in_break = session.is_break or (
                not session.from_calendar and is_in_trading_break(snap.contract_id, wall_dt)
            )
            can_roll_day = (not in_break) and (not calendar_unknown) and session.trading_day_confirmed
            prev_live_day = self._seen_live_day_by_symbol.get(snap.contract_id)
            is_live_roll = bool(can_roll_day and prev_live_day and session.trading_day > prev_live_day)
            reverify_day = st.get("trading_day") or session.trading_day
            allow_reverify_legacy = bool(
                reverify_day and (snap.contract_id, reverify_day) not in self._startup_verified_by_symbol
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
                symbol_margin=_resolve_symbol_margin(account, snap.contract_id),
                allow_entry=allow_this_entry,
                allow_convergence=allow_this_convergence,
                block_entry_reason=block_reason,
                store=self.store,
                all_states=self.state_by_symbol,
                clock=step_clock,
                check_execution_allowed=self.check_execution_allowed,
                is_live_roll=is_live_roll,
                allow_reverify_legacy=allow_reverify_legacy,
            )
            if can_roll_day and session.trading_day:
                self._seen_live_day_by_symbol[snap.contract_id] = session.trading_day
            eff_verified_day = st.get("trading_day") or session.trading_day
            if (
                eff_verified_day
                and st.get("startup_inferred_day") == eff_verified_day
                and st.get("startup_inferred_source") in {"trades", "live_roll", "live_ledger"}
            ):
                self._startup_verified_by_symbol.add((snap.contract_id, eff_verified_day))
            _attach_sync_err(outcome)
            if had_uncertain_pending and not self._is_pending_uncertain(st.get("pending_order")):
                resolved_contracts.append(snap.contract_id)
            if exec_res is not None:
                account_dirty = True
            decision_obj = outcome.get("decision") if isinstance(outcome, dict) else None
            if (
                isinstance(decision_obj, dict)
                and decision_obj.get("reason")
                in {
                    "HOLD_CLOSE_RESIDUAL_CONFLICT",
                    "HOLD_CLOSE_PLAN_UNALIGNED",
                    "HOLD_CLOSE_CONFLICT",
                }
                and self._account_sync_failures == 0
            ):
                self._last_pending_reconcile_mono = 0.0
            events.append(
                {
                    "contract_id": snap.contract_id,
                    "last": snap.last,
                    "outcome": outcome,
                    "exec_result": exec_res,
                    **self._build_event_telemetry(snap.contract_id, spec, snap, st, agg, session),
                }
            )

        def _run_unconfigured_contract(out_cid: str) -> None:
            nonlocal account, open_count, account_dirty
            if account_dirty:
                account, _ = self._fetch_account_safe(time.monotonic(), force=True)
                account = self._apply_positions_suspect_guard(account)
                open_count = len({p.contract for p in (account.positions or []) if p.total_qty > 0})
                account_dirty = False
            is_new_unconfigured = out_cid not in self.state_by_symbol
            st_out = self.state_by_symbol.setdefault(out_cid, default_symbol_state())
            if is_new_unconfigured:
                st_out["_ephemeral_out_of_list"] = True
            had_uncertain_pending = self._is_pending_uncertain(st_out.get("pending_order"))
            session = resolve_session_window(out_cid, wall_dt, calendar=self.calendar)
            out_spec = {
                "contract_id": out_cid,
                "tick_size": "1",
                "multiplier": "1",
                "open_offset": "0",
                "stop_offset": "0",
                "profit_offset": "0",
                "enabled": False,
            }
            outcome, exec_res = run_once(
                state=st_out,
                snapshot=None,
                account=account,
                frame={"wall_time": wall_dt.isoformat()},
                spec=out_spec,
                settings=self.settings,
                bridge=self.bridge,
                session_open=session_open or session.session_open,
                session_close=session_close or session.session_close,
                multiplier="1",
                contract_id=out_cid,
                session_window=session,
                calendar=self.calendar,
                active_symbols=active_count,
                open_symbols=open_count,
                allow_entry=False,
                allow_convergence=not bool((account.extra or {}).get("positions_suspect_reason")),
                allow_untracked_adoption=False,
                out_of_list=True,
                store=self.store,
                all_states=self.state_by_symbol,
                clock=step_clock,
                check_execution_allowed=self.check_execution_allowed,
            )
            _attach_sync_err(outcome)
            if had_uncertain_pending and not self._is_pending_uncertain(st_out.get("pending_order")):
                resolved_contracts.append(out_cid)
            if exec_res is not None:
                account_dirty = True
            has_broker_pos_now = any(
                p.contract.strip().upper() == out_cid.strip().upper() and int(p.total_qty) > 0
                for p in (account.positions or [])
            )
            confirmed_out_day = (
                session.trading_day
                if session.trading_day_confirmed
                and not (session.from_calendar and session.calendar_status != "COMPLETE")
                else None
            )
            if (
                out_cid not in self.symbols_by_contract
                and not has_broker_pos_now
                and not should_retain_unconfigured_state(
                    st_out,
                    current_trading_day=confirmed_out_day,
                    now_ts=wall_dt.timestamp(),
                )
            ):
                self.state_by_symbol.pop(out_cid, None)
            if exec_res is not None or (outcome.get("warnings") if isinstance(outcome, dict) else None):
                events.append(
                    {
                        "contract_id": out_cid,
                        "last": None,
                        "outcome": outcome,
                        "exec_result": exec_res,
                        "strategy_state": {
                            "position": dict(st_out["position"]) if isinstance(st_out.get("position"), dict) else None,
                            "day_stop": bool(st_out.get("day_stop")),
                            "day_stop_reason": st_out.get("day_stop_reason"),
                            "pending_order": dict(st_out["pending_order"])
                            if isinstance(st_out.get("pending_order"), dict)
                            else None,
                            "trading_day": session.trading_day,
                        },
                        "session": {
                            "trading_day": session.trading_day,
                            "open": session.session_open,
                            "close": session.session_close,
                        },
                    }
                )

        # M6 scheduling order with per-symbol bulkhead isolation:
        # 1) Tail-close (without tick, then with tick)
        # 2) Position protection / exit / active order management / convergence
        # 3) Out-of-list broker position auto-convergence
        # 4) Flat symbols that may increase risk (new entries)
        from strategy_core.state.store import StateStoreError

        def _invoke_isolated(label: str, fn: Callable[[], None]) -> None:
            try:
                fn()
            except StateStoreError:
                raise
            except BridgeError as exc:
                if exc.code == "E_WH6_ACCOUNT_MISMATCH":
                    raise
                _logger.exception("Per-symbol step BridgeError isolated (%s): %s", label, exc)
            except Exception as exc:
                _logger.exception("Per-symbol step exception isolated (%s): %s", label, exc)

        for cid in urgent_close_contracts:
            _invoke_isolated(cid, lambda _c=cid: _run_due_contract(_c))
        for snap in urgent_snaps:
            _invoke_isolated(snap.contract_id, lambda _s=snap: _run_snap(_s))
        for snap in priority_snaps:
            _invoke_isolated(snap.contract_id, lambda _s=snap: _run_snap(_s))
        for cid in due_contracts:
            _invoke_isolated(cid, lambda _c=cid: _run_due_contract(_c))
        for out_cid in unconfigured_due:
            _invoke_isolated(out_cid, lambda _c=out_cid: _run_unconfigured_contract(_c))
        for snap in flat_snaps:
            _invoke_isolated(snap.contract_id, lambda _s=snap: _run_snap(_s))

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
        save_exc: BaseException | None = None
        try:
            self.store.save(self.state_by_symbol, force=True, force_backup=True)
        except BaseException as exc:
            save_exc = exc
        try:
            self.client.close()
        except BaseException as close_exc:
            if save_exc is not None:
                save_exc.add_note(f"行情客户端关闭同时失败: {close_exc!r}")
                raise save_exc
            raise
        if save_exc is not None:
            raise save_exc
