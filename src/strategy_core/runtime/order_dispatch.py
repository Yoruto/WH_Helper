"""Send-boundary order dispatch, pending payload, close routing, and protect event helpers."""

from __future__ import annotations

from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from enum import Enum
import inspect
import time
from typing import Any, Callable
from uuid import uuid4

from contracts import (
    AccountSnapshot,
    BridgeError,
    ExecutionResult,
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
from strategy_core.errors import TraderError
from strategy_core.execution.close_routes import close_routes
from strategy_core.execution.order_risk import order_risk
from strategy_core.execution.policy import select_price
from strategy_core.execution.types import BrokerOrderState, SendState
from strategy_core.runtime.context_helpers import (
    _apply_reduce_stops,
    _canonical_policy_market,
    _increment_daily_order_count,
)
from strategy_core.scheduling import TradingCalendar
from strategy_core.state import StateStore, apply_order_fill_to_state
from strategy_core.state.close_plan import (
    collect_deduplicated_close_reservations,
    get_active_close_plan,
    plan_effective_remaining,
    plan_matches_position,
    record_close_child_progress,
    record_verified_new_open_evidence,
    register_close_child_order,
    rollback_unsubmitted_close_child,
)
from strategy_core.state.reconcile import (
    is_positions_complete,
    order_remaining_qty,
    position_actual_qty,
    record_open_reject,
)

_BEIJING = timezone(timedelta(hours=8))


class DispatchDisposition(str, Enum):
    """Single authoritative classification of an order dispatch attempt."""

    DRY_RUN = "DRY_RUN"
    PRE_SEND_RECOVERABLE = "PRE_SEND_RECOVERABLE"
    PRE_SEND_FATAL_SAFETY = "PRE_SEND_FATAL_SAFETY"
    IN_FLIGHT_OR_UNKNOWN = "IN_FLIGHT_OR_UNKNOWN"
    FILLED = "FILLED"
    BROKER_TERMINAL_FAIL = "BROKER_TERMINAL_FAIL"


_DEFINITELY_NOT_SENT_ERROR_CODES = frozenset(
    {
        "E_WH6_PRE_SEND",
        "E_WH6_SAFETY",
        "E_WH6_PAUSED",
        "E_WH6_LOCK_TIMEOUT",
        "E_WH6_ACCOUNT_MISMATCH",
        "E_STATE_PERSIST_FAILED",
        "E_UNSUPPORTED_INTENT",
        "E_NOT_CONNECTED",
    }
)

_FATAL_PRE_SEND_ERROR_CODES = frozenset(
    {
        "E_WH6_ACCOUNT_MISMATCH",
        "E_STATE_PERSIST_FAILED",
        "E_UNSUPPORTED_INTENT",
        "E_NOT_CONNECTED",
    }
)

_SKIP_OPEN_REJECT_ERROR_CODES = frozenset(
    {
        "E_WH6_PAUSED",
        "E_STATE_PERSIST_FAILED",
        "E_WH6_LOCK_TIMEOUT",
        "E_INTENT_EXPIRED",
    }
)


def _classify_dispatch_outcome(
    res: ExecutionResult,
    *,
    boundary_crossed: bool,
) -> DispatchDisposition:
    """Classify a dispatch outcome from authoritative boundary and send flags only.

    Never relies on fragile reason-text token whitelists. Once ``boundary_crossed``
    is True (or ``send_possible`` / ``order_id`` indicates possible submission), an
    attempt can NEVER be classified as pre-send not-sent.
    """
    raw = res.raw_details or {}
    if _is_dry_run_diagnostic(res):
        return DispatchDisposition.DRY_RUN

    err_code = str(raw.get("error_code") or "")
    has_order_id = bool(str(res.order_id or "").strip())
    send_possible = bool(raw.get("send_possible"))
    definitely_not_sent = bool(raw.get("definitely_not_sent"))

    if (
        not res.ok
        and res.status != OrderStatus.UNKNOWN
        and not boundary_crossed
        and not send_possible
        and not has_order_id
        and definitely_not_sent
    ):
        if err_code in _FATAL_PRE_SEND_ERROR_CODES:
            return DispatchDisposition.PRE_SEND_FATAL_SAFETY
        return DispatchDisposition.PRE_SEND_RECOVERABLE

    if res.ok and res.status == OrderStatus.FILLED:
        return DispatchDisposition.FILLED

    if res.status == OrderStatus.UNKNOWN or (res.ok and not is_terminal_order_status(res.status)):
        return DispatchDisposition.IN_FLIGHT_OR_UNKNOWN

    if res.status in {OrderStatus.REJECTED, OrderStatus.CANCELED} or not res.ok:
        return DispatchDisposition.BROKER_TERMINAL_FAIL

    return DispatchDisposition.IN_FLIGHT_OR_UNKNOWN


def _is_pre_send_disposition(disposition: DispatchDisposition | str | None) -> bool:
    return disposition in {
        DispatchDisposition.DRY_RUN,
        DispatchDisposition.DRY_RUN.value,
        DispatchDisposition.PRE_SEND_RECOVERABLE,
        DispatchDisposition.PRE_SEND_RECOVERABLE.value,
        DispatchDisposition.PRE_SEND_FATAL_SAFETY,
        DispatchDisposition.PRE_SEND_FATAL_SAFETY.value,
    }


def _is_pre_send_local_block(res: ExecutionResult) -> bool:
    """Return True when an order was provably blocked locally before any broker submission."""
    raw = res.raw_details or {}
    disp = raw.get("dispatch_disposition")
    if disp is not None:
        return disp in {
            DispatchDisposition.PRE_SEND_RECOVERABLE.value,
            DispatchDisposition.PRE_SEND_FATAL_SAFETY.value,
        }
    return _classify_dispatch_outcome(res, boundary_crossed=bool(raw.get("boundary_crossed"))) in {
        DispatchDisposition.PRE_SEND_RECOVERABLE,
        DispatchDisposition.PRE_SEND_FATAL_SAFETY,
    }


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
    baseline_empty_order_count: int | None = None,
    base_position_qty: int | None = None,
    plan_id: str | None = None,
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
        "native_offset": (
            "OPEN" if intent.offset == "OPEN" else ("CLOSETODAY" if intent.offset == "CLOSE_TODAY" else "CLOSE")
        ),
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
    if baseline_empty_order_count is not None:
        payload["baseline_empty_order_count"] = max(0, int(baseline_empty_order_count))
    if base_position_qty is not None and intent.offset != "OPEN":
        payload["base_position_qty"] = max(0, int(base_position_qty))
    if plan_id and intent.offset != "OPEN":
        payload["plan_id"] = str(plan_id)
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
    disposition: DispatchDisposition | None = None,
    plan_id: str | None = None,
) -> None:
    raw = res.raw_details or {}
    err_code = str(raw.get("error_code") or "")
    eff_disp = disposition or _classify_dispatch_outcome(res, boundary_crossed=bool(raw.get("boundary_crossed")))
    existing_pending = state.get("pending_order")
    same_staged_pending = (
        isinstance(existing_pending, dict) and existing_pending.get("client_order_id") == intent.client_order_id
    )
    eff_plan_id = plan_id or (
        str(existing_pending.get("plan_id"))
        if same_staged_pending and isinstance(existing_pending, dict) and existing_pending.get("plan_id")
        else None
    )
    if eff_disp == DispatchDisposition.DRY_RUN:
        if same_staged_pending:
            state["pending_order"] = None
        if intent.offset != "OPEN":
            rollback_unsubmitted_close_child(state, intent.client_order_id)
        return

    baseline_ids: list[str] | None = None
    if isinstance(raw.get("baseline_order_ids"), (list, tuple)):
        baseline_ids = [str(x) for x in raw["baseline_order_ids"]]
    elif (
        same_staged_pending
        and isinstance(existing_pending, dict)
        and isinstance(existing_pending.get("baseline_order_ids"), list)
    ):
        baseline_ids = list(existing_pending["baseline_order_ids"])
    baseline_unassigned: dict[str, int] | None = (
        dict(existing_pending["baseline_unassigned_counts"])
        if (
            same_staged_pending
            and isinstance(existing_pending, dict)
            and isinstance(existing_pending.get("baseline_unassigned_counts"), dict)
        )
        else None
    )
    baseline_empty_count: int | None = (
        int(existing_pending["baseline_empty_order_count"])
        if (
            same_staged_pending
            and isinstance(existing_pending, dict)
            and existing_pending.get("baseline_empty_order_count") is not None
        )
        else None
    )
    base_pos_qty: int | None = (
        int(existing_pending["base_position_qty"])
        if (
            same_staged_pending
            and isinstance(existing_pending, dict)
            and existing_pending.get("base_position_qty") is not None
        )
        else (
            position_actual_qty(state.get("position"))
            if intent.offset != "OPEN" and isinstance(state.get("position"), dict)
            else None
        )
    )

    if (
        eff_disp
        not in {
            DispatchDisposition.PRE_SEND_RECOVERABLE,
            DispatchDisposition.PRE_SEND_FATAL_SAFETY,
        }
        and err_code != "E_STATE_PERSIST_FAILED"
    ):
        _increment_daily_order_count(state, trading_day)

    if eff_disp == DispatchDisposition.FILLED:
        if same_staged_pending:
            state["pending_order"] = None
        if intent.offset == "OPEN" and target_meta is not None:
            meta = dict(target_meta)
            if entry_kind:
                meta["entry_kind"] = entry_kind
            state["last_open_target"] = meta
        if intent.offset == "OPEN":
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
                update_position=True,
                order_id=res.order_id,
            )
            open_dir = "LONG" if intent.side == "BUY" else "SHORT"
            record_verified_new_open_evidence(state, direction=open_dir, qty=intent.quantity)
        else:
            pos_dir = "LONG" if intent.side == "SELL" else "SHORT"
            record_close_child_progress(
                state,
                direction=pos_dir,
                child_order_id=intent.client_order_id,
                order_id=res.order_id or None,
                trading_day=trading_day,
                observed_filled=intent.quantity,
                original_qty=intent.quantity,
                terminal=True,
                terminal_status=OrderStatus.FILLED.value,
                filled_known=True,
                plan_id=eff_plan_id,
                dispatch_pos_qty=base_pos_qty,
            )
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
                update_position=False,
                order_id=res.order_id,
            )
            plan_now = get_active_close_plan(state)
            if (
                plan_now is not None
                and plan_matches_position(plan_now, direction=pos_dir)
                and plan_effective_remaining(plan_now) == 0
                and int(plan_now.get("target_qty") or 0) == 0
            ):
                cur_pos = state.get("position")
                if isinstance(cur_pos, dict) and cur_pos.get("direction") == pos_dir:
                    state["position"] = None
                    state["position_cycle_id"] = None
                    state["last_open_target"] = None
        return

    # Always preserve pending_order for UNKNOWN (even when res.ok is False) and non-terminal active orders.
    # Defensive FIX-R01 guard: a non-terminal active order without an assigned order_id MUST stay UNKNOWN.
    if eff_disp == DispatchDisposition.IN_FLIGHT_OR_UNKNOWN:
        resolved_oid = str(res.order_id or "").strip() or None
        is_unknown_outcome = res.status == OrderStatus.UNKNOWN or resolved_oid is None
        send_state = SendState.UNKNOWN.value if is_unknown_outcome else SendState.CALL_RETURNED.value
        broker_state = BrokerOrderState.NOT_SEEN.value if is_unknown_outcome else BrokerOrderState.ALIVE.value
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
            baseline_empty_order_count=baseline_empty_count,
            base_position_qty=base_pos_qty,
            plan_id=eff_plan_id,
        )
        if target_meta is not None and intent.offset == "OPEN":
            meta = dict(target_meta)
            if entry_kind:
                meta["entry_kind"] = entry_kind
            state["last_open_target"] = meta
        if intent.offset != "OPEN":
            pos_dir = "LONG" if intent.side == "SELL" else "SHORT"
            register_close_child_order(
                state,
                child_order_id=intent.client_order_id,
                direction=pos_dir,
                original_qty=intent.quantity,
                trading_day=trading_day,
                dispatch_pos_qty=base_pos_qty,
                order_id=None if is_unknown_outcome else resolved_oid,
                unconfirmed_send=is_unknown_outcome,
                plan_id=eff_plan_id,
            )
        state["pending_order"] = pending_payload
        return

    # Confirmed terminal rejection/cancellation (or definitely-not-sent local failure)
    if same_staged_pending:
        state["pending_order"] = None
    if intent.offset != "OPEN":
        if _is_pre_send_disposition(eff_disp):
            rollback_unsubmitted_close_child(state, intent.client_order_id)
        else:
            pos_dir = "LONG" if intent.side == "SELL" else "SHORT"
            record_close_child_progress(
                state,
                direction=pos_dir,
                child_order_id=intent.client_order_id,
                order_id=res.order_id or None,
                trading_day=trading_day,
                observed_filled=0,
                original_qty=intent.quantity,
                terminal=True,
                terminal_status=res.status.value,
                filled_known=True,
                plan_id=eff_plan_id,
                dispatch_pos_qty=base_pos_qty,
            )
    if (
        eff_disp == DispatchDisposition.BROKER_TERMINAL_FAIL
        and intent.offset == "OPEN"
        and err_code not in _SKIP_OPEN_REJECT_ERROR_CODES
    ):
        record_open_reject(state)


def _save_state_with_short_retry(
    store: StateStore,
    all_states: dict[str, dict[str, Any]],
    *,
    force: bool = True,
    max_attempts: int = 3,
    retry_delay: float = 0.015,
) -> None:
    """Persist state JSON with brief bounded backoff for transient Windows file locks (R06-d)."""
    last_exc: Exception | None = None
    for attempt in range(max(1, int(max_attempts))):
        try:
            if not force and hasattr(store, "save_if_dirty"):
                store.save_if_dirty(all_states)
            else:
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
    on_pre_send_abort: Callable[[], None] | None = None,
    plan_id: str | None = None,
    dispatch_pos_qty: int | None = None,
) -> ExecutionResult:
    """Persist SEND_POSSIBLE before crossing S07 boundary, dispatch order, and classify failures safely."""
    account_baseline_ids = sorted({o.order_id.strip() for o in (account.orders or []) if (o.order_id or "").strip()})
    boundary_crossed = False
    intent_pos_dir = (
        ("LONG" if intent.side == "BUY" else "SHORT")
        if intent.offset == "OPEN"
        else ("LONG" if intent.side == "SELL" else "SHORT")
    )
    active_plan = get_active_close_plan(state) if intent.offset != "OPEN" else None
    eff_plan_id = plan_id or (
        str(active_plan.get("plan_id"))
        if active_plan is not None and plan_matches_position(active_plan, direction=intent_pos_dir)
        else None
    )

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
        empty_count: int | None = None
        if isinstance(baseline, dict) and baseline.get("baseline_empty_order_count") is not None:
            try:
                empty_count = max(0, int(baseline["baseline_empty_order_count"]))
            except (TypeError, ValueError):
                empty_count = None
        elif account.orders is not None:
            norm_target = intent.contract.strip().upper()
            empty_count = sum(
                1
                for o in account.orders
                if not (o.order_id or "").strip()
                and o.contract.strip().upper() == norm_target
                and str(o.side or "").upper() == intent.side
                and (
                    (intent.offset == "OPEN" and o.offset == "OPEN") or (intent.offset != "OPEN" and o.offset != "OPEN")
                )
                and (intent.quantity <= 0 or int(o.quantity or 0) <= 0 or int(o.quantity) == intent.quantity)
            )
        # S06 live readback re-verification (without recursive UI lock acquisition):
        # if freshly read 2410 total/available dropped so intent.quantity exceeds close_plan limit, abort pre-send.
        s06_pos_total: int | None = None
        if isinstance(baseline, dict) and baseline.get("s06_pos_total_qty") is not None:
            try:
                s06_pos_total = max(0, int(baseline["s06_pos_total_qty"]))
            except (TypeError, ValueError):
                s06_pos_total = None
        s06_pos_avail: int | None = None
        if isinstance(baseline, dict) and baseline.get("s06_pos_available_qty") is not None:
            try:
                s06_pos_avail = max(0, int(baseline["s06_pos_available_qty"]))
            except (TypeError, ValueError):
                s06_pos_avail = None

        if intent.offset != "OPEN" and (s06_pos_total is not None or s06_pos_avail is not None):
            cur_plan = get_active_close_plan(state)
            if cur_plan is not None and plan_matches_position(cur_plan, direction=intent_pos_dir):
                eff_rem = plan_effective_remaining(cur_plan)
                target_q = cur_plan.get("target_qty")
                if eff_rem is not None and target_q is not None:
                    p_now = s06_pos_total if s06_pos_total is not None else eff_rem
                    a_now = s06_pos_avail if s06_pos_avail is not None else p_now
                    s06_gross = max(0, min(eff_rem, p_now) - int(target_q))
                    s06_limit = min(a_now, s06_gross)
                    if intent.quantity > s06_limit:
                        raise BridgeError(
                            f"S06 读回复核平仓额度变化 (需要={intent.quantity}, 允许上限={s06_limit})，已中止发单重算",
                            code="E_WH6_PRE_SEND",
                            send_possible=False,
                        )

        base_pos_qty = (
            s06_pos_total
            if s06_pos_total is not None
            else (
                dispatch_pos_qty
                if dispatch_pos_qty is not None
                else (
                    position_actual_qty(state.get("position"))
                    if intent.offset != "OPEN" and isinstance(state.get("position"), dict)
                    else None
                )
            )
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
            baseline_empty_order_count=empty_count,
            base_position_qty=base_pos_qty,
            plan_id=eff_plan_id,
        )
        prev_pending = state.get("pending_order")
        state["pending_order"] = staged
        if intent.offset != "OPEN" and eff_plan_id:
            cur_pos_for_child = state.get("position")
            child_dispatch_pos_qty = base_pos_qty
            if (
                isinstance(cur_pos_for_child, dict)
                and str(cur_pos_for_child.get("direction") or "").upper() == intent_pos_dir
                and cur_pos_for_child.get("open_aligned_in_2410") is False
            ):
                # 2410 has not yet caught up to confirmed OPEN fill qty; avoid letting a lagging
                # dispatch_pos_qty collapse plan_effective_remaining() to 0 prematurely.
                child_dispatch_pos_qty = None
            register_close_child_order(
                state,
                child_order_id=intent.client_order_id,
                direction=intent_pos_dir,
                original_qty=intent.quantity,
                trading_day=trading_day,
                dispatch_pos_qty=child_dispatch_pos_qty,
                order_id=None,
                unconfirmed_send=True,
                plan_id=eff_plan_id,
            )
        if store is not None and all_states is not None:
            try:
                _save_state_with_short_retry(store, all_states)
            except Exception as exc:
                state["pending_order"] = prev_pending
                if intent.offset != "OPEN" and eff_plan_id:
                    rollback_unsubmitted_close_child(state, intent.client_order_id)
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

    proven_not_sent_exc = False
    try:
        submit_kwargs: dict[str, Any] = {}
        if supports_allow_cb and check_execution_allowed is not None:
            submit_kwargs["check_execution_allowed"] = check_execution_allowed
        if supports_boundary_cb:
            submit_kwargs["before_send_boundary"] = _persist_before_send
            res = bridge.submit_order(intent, **submit_kwargs)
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
            res = bridge.submit_order(intent, **submit_kwargs)
    except BridgeError as exc:
        if _is_definitely_not_sent_error(exc):
            proven_not_sent_exc = True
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

    eff_boundary_crossed = False if proven_not_sent_exc else boundary_crossed
    disposition = _classify_dispatch_outcome(res, boundary_crossed=eff_boundary_crossed)
    raw_meta = dict(res.raw_details or {})
    raw_meta["dispatch_disposition"] = disposition.value
    raw_meta["boundary_crossed"] = eff_boundary_crossed
    res = ExecutionResult(
        ok=res.ok,
        status=res.status,
        reason=res.reason,
        order_id=res.order_id,
        client_order_id=res.client_order_id,
        contract=res.contract,
        raw_details=raw_meta,
    )

    _record_order_outcome(
        state,
        intent,
        res,
        trading_day=trading_day,
        target_meta=target_meta,
        entry_kind=entry_kind,
        is_night=is_night,
        disposition=disposition,
        plan_id=eff_plan_id,
    )
    if on_pre_send_abort is not None and disposition in {
        DispatchDisposition.DRY_RUN,
        DispatchDisposition.PRE_SEND_RECOVERABLE,
        DispatchDisposition.PRE_SEND_FATAL_SAFETY,
    }:
        on_pre_send_abort()
    if (
        store is not None
        and all_states is not None
        and disposition != DispatchDisposition.DRY_RUN
        and (res.raw_details or {}).get("error_code") != "E_STATE_PERSIST_FAILED"
    ):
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


def _collect_active_close_orders(
    *,
    account: AccountSnapshot,
    contract_id: str,
    direction: str,
    trading_day: str,
    cycle_id: str | None,
) -> tuple[list[dict[str, Any]], int, int, int]:
    """Collect active close order reservations for (contract_id, position direction).

    Returns ``(close_route_orders, reserved_total, reserved_today, reserved_historical)``.
    """
    norm_target = contract_id.strip().upper()
    exp_dir = direction.strip().upper()
    orders: list[dict[str, Any]] = []
    reserved_total = 0
    reserved_today = 0
    reserved_hist = 0
    for o in account.orders or []:
        if o.contract.strip().upper() != norm_target:
            continue
        if o.offset == "OPEN":
            continue
        if is_terminal_order_status(o.status):
            continue
        pos_dir = "LONG" if o.side == "SELL" else "SHORT"
        if pos_dir != exp_dir:
            continue
        orig_qty = int(o.quantity or 0)
        remaining = order_remaining_qty(o)
        if remaining <= 0:
            continue
        effective_filled_for_routes = max(0, orig_qty - remaining)
        is_today = o.offset == "CLOSE_TODAY"
        reserved_total += remaining
        if is_today:
            reserved_today += remaining
        else:
            reserved_hist += remaining
        row: dict[str, Any] = {
            "contract_id": contract_id,
            "direction": direction,
            "original_qty": orig_qty,
            "filled_qty": effective_filled_for_routes,
            "reported_fill_qty": effective_filled_for_routes,
            "terminal_confirmed": False,
            "send_state": SendState.UNKNOWN.value if o.status == OrderStatus.UNKNOWN else SendState.NATIVE_SEEN.value,
            "trading_day": trading_day,
            "native_offset": "CLOSETODAY" if is_today else "CLOSE",
        }
        if cycle_id is not None:
            row["position_cycle_id"] = cycle_id
        orders.append(row)
    return orders, reserved_total, reserved_today, reserved_hist


def _plan_close_offsets(
    *,
    state: dict[str, Any],
    contract_id: str,
    direction: str,
    trading_day: str,
    account: AccountSnapshot,
    close_lots: int,
    max_new_lots: int | None = None,
) -> list[tuple[Offset, int]]:
    """Compute exact close offsets via close_routes deducting deduplicated active close reservations.

    ``close_lots`` is the gross reduction demand ``G`` before deducting active reservations ``R``.
    ``max_new_lots`` (when provided) is the authoritative upper bound ``N = min(A, max(0, G - R))``
    enforced across BOTH primary ``close_routes()`` output and fallback allocation.
    """
    if not is_positions_complete(account):
        return []
    pos_rec = next(
        (
            p
            for p in (account.positions or [])
            if p.contract.upper() == contract_id.upper() and p.direction == direction
        ),
        None,
    )
    if pos_rec is None:
        return []

    cycle_id = state.get("position_cycle_id")
    active_close_orders, reserved_total, reserved_today, _reserved_hist, res_unknown, _res_warns = (
        collect_deduplicated_close_reservations(
            state,
            contract_id=contract_id,
            direction=direction,
            trading_day=trading_day,
            account=account,
            cycle_id=cycle_id,
        )
    )
    if res_unknown:
        return []
    # close_lots is the gross reduction request (G) before deducting active reservations R.
    # Broker available_qty already reflects broker-frozen active close orders, so apply it as
    # an independent cap without double-subtracting reserved_total.
    uncovered_lots = max(0, int(close_lots) - reserved_total)
    available_total = max(0, int(pos_rec.total_qty) - reserved_total)
    broker_available = max(0, int(pos_rec.available_qty)) if pos_rec.available_qty is not None else None
    broker_today_available = (
        max(0, int(pos_rec.today_available_qty)) if pos_rec.today_available_qty is not None else None
    )
    effective_close_lots = min(uncovered_lots, available_total)
    if broker_available is not None:
        effective_close_lots = min(effective_close_lots, broker_available)
    if max_new_lots is not None:
        effective_close_lots = min(effective_close_lots, max(0, int(max_new_lots)))
    if effective_close_lots <= 0:
        return []

    def _verify_upper_bound(candidate: list[tuple[Offset, int]]) -> list[tuple[Offset, int]]:
        if not candidate:
            return []
        total_out = sum(q for _, q in candidate if q > 0)
        if total_out <= 0 or total_out > effective_close_lots:
            return []
        if broker_available is not None and total_out > broker_available:
            return []
        if broker_today_available is not None:
            today_out = sum(q for off, q in candidate if off == "CLOSE_TODAY" and q > 0)
            if today_out > broker_today_available:
                return []
        return [(off, q) for off, q in candidate if q > 0]

    def _fallback_routes() -> list[tuple[Offset, int]]:
        if contract_id.split(".")[0].upper() in {"SHFE", "INE"} and pos_rec.today_qty > 0:
            today_avail = max(0, int(pos_rec.today_qty) - reserved_today)
            if broker_today_available is not None:
                today_avail = min(today_avail, broker_today_available)
            take_today = min(effective_close_lots, today_avail)
            routes: list[tuple[Offset, int]] = []
            if take_today > 0:
                routes.append(("CLOSE_TODAY", take_today))
            if effective_close_lots > take_today:
                routes.append(("CLOSE", effective_close_lots - take_today))
            return _verify_upper_bound(routes)
        return _verify_upper_bound([("CLOSE", effective_close_lots)])

    native = {
        "today": pos_rec.today_qty,
        "historical": pos_rec.yesterday_qty,
        "total": pos_rec.total_qty,
    }
    fills = [
        f for f in state.get("fills", []) if f.get("contract_id") == contract_id and f.get("direction") == direction
    ]
    if not fills:
        return _fallback_routes()

    try:
        plan = close_routes(
            contract_id=contract_id,
            direction=direction,
            current_day=trading_day,
            fills=fills,
            native=native,
            orders=active_close_orders,
            target_quantity=close_lots,
            position_cycle_id=cycle_id,
            allow_external=True,
            broker_available={
                "total": broker_available,
                "today": broker_today_available,
                "historical": None,
            },
        )
        mapped: list[tuple[Offset, int]] = []
        for r in plan.get("routes", []):
            off: Offset = "CLOSE_TODAY" if r["native_offset"] == "CLOSETODAY" else "CLOSE"
            mapped.append((off, int(r["quantity"])))
        if mapped:
            verified = _verify_upper_bound(mapped)
            # Never silently relax when primary close_routes exceeds N; reject and trigger refresh.
            return verified
        reasons = set(plan.get("routing_reasons") or [])
        if reasons & {
            "TARGET_COVERED_BY_PENDING",
            "CLOSE_UNAVAILABLE_BROKER_LIMIT",
            "NATIVE_POSITION_CONFLICT",
            "CLOSE_RESERVATION_CONFLICT",
            "CLOSE_RESERVATION_UNKNOWN",
        }:
            return []
        return _fallback_routes()
    except TraderError:
        return _fallback_routes()


_URGENT_CLOSE_REASONS = frozenset(
    {
        "STOP_LOSS",
        "PROTECT_STOP",
        "PROTECTED_FLOOR",
        "TRAILING_STOP",
        "SCHEDULED_CLOSE",
        "EXIT_RETRY",
    }
)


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
    now_ts: float | None = None,
    max_new_lots: int | None = None,
    plan_id: str | None = None,
    dispatch_pos_qty: int | None = None,
) -> tuple[list[OrderIntent], ExecutionResult | None]:
    eff_now = time.time() if now_ts is None else float(now_ts)
    reduce_cd_until = float(state.get("ttl_reduce_cooldown_until") or 0.0)
    if eff_now < reduce_cd_until:
        return [], None
    side: Side = "SELL" if direction == "LONG" else "BUY"
    routes = _plan_close_offsets(
        state=state,
        contract_id=contract_id,
        direction=direction,
        trading_day=trading_day,
        account=account,
        close_lots=close_lots,
        max_new_lots=max_new_lots,
    )
    # Bridges without explicit CLOSE_TODAY/CLOSE_YESTERDAY UI controls (e.g. WH6 single 3520 button)
    # should not click the same terminal-default close button twice for split today/yesterday legs.
    if not getattr(bridge, "supports_explicit_close_offset", True) and len(routes) > 1:
        total_close = sum(q for _, q in routes if q > 0)
        if max_new_lots is not None:
            total_close = min(total_close, max(0, int(max_new_lots)))
        routes = [("CLOSE", total_close)] if total_close > 0 else []

    if urgent:
        price_type: PriceType = "OPPONENT"
        price = None
    else:
        policy_market = _canonical_policy_market(tick)
        price_prop = select_price(side, policy_market)
        price_type = "LIMIT" if price_prop.get("allowed") else "OPPONENT"
        price = price_prop.get("price") if price_type == "LIMIT" else None

    pos_rec_disp = next(
        (
            p
            for p in (account.positions or [])
            if p.contract.upper() == contract_id.upper() and p.direction == direction
        ),
        None,
    )
    eff_dispatch_pos = (
        dispatch_pos_qty
        if dispatch_pos_qty is not None
        else (int(pos_rec_disp.total_qty) if pos_rec_disp is not None else None)
    )

    intents: list[OrderIntent] = []
    last_res: ExecutionResult | None = None
    remaining_budget = max_new_lots if max_new_lots is not None else sum(q for _, q in routes if q > 0)
    for offset, qty in routes:
        qty = min(qty, max(0, int(remaining_budget)))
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
            plan_id=plan_id,
            dispatch_pos_qty=eff_dispatch_pos,
        )
        remaining_budget = max(0, int(remaining_budget) - qty)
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
            if not state.get("day_stop_reason"):
                state["day_stop_reason"] = "利润保护触发"
        elif reason == "TRAILING_STOP" and eff_settings.get("stop_day_on_trailing"):
            state["day_stop"] = True
            if not state.get("day_stop_reason"):
                state["day_stop_reason"] = "移动止盈触发"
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
                if not state.get("day_stop_reason"):
                    state["day_stop_reason"] = "延续单止损停开"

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
            if reason == "TAKE_PROFIT" and eff_settings.get("stop_day_on_profit", True):
                if not state.get("day_stop"):
                    state["day_stop"] = True
                    state["day_stop_reason"] = "止盈触发"
                elif state.get("day_stop_reason") in (None, "", "利润保护触发"):
                    state["day_stop_reason"] = "止盈触发"
            _apply_reduce_stops(state, contract_id, trading_day, eff_spec, eff_settings, calendar)

        if ev.get("remaining") is not None:
            if selected_exit is None or int(ev["remaining"]) <= int(selected_exit["remaining"]):
                selected_exit = ev
    return selected_exit
