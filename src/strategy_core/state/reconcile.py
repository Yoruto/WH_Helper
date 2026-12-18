"""Terminal-agnostic state reconciliation against normalized AccountSnapshot."""

from __future__ import annotations

import time
from typing import Any

from contracts import AccountSnapshot, OrderStatus, is_terminal_order_status
from strategy_core.execution.types import BrokerOrderState, SendState


def _normalize_contract(value: str) -> str:
    return value.strip().upper()


def _pending_original_qty(pending: dict[str, Any]) -> int:
    return int(pending.get("original_qty") or pending.get("quantity") or pending.get("qty") or 0)


def _map_order_status_to_broker_state(status: OrderStatus) -> str:
    if status == OrderStatus.FILLED:
        return BrokerOrderState.FILLED.value
    if status == OrderStatus.CANCELED:
        return BrokerOrderState.CANCELLED.value
    if status == OrderStatus.REJECTED:
        return BrokerOrderState.REJECTED.value
    if status in {OrderStatus.SUBMITTED, OrderStatus.PARTIAL}:
        return BrokerOrderState.ALIVE.value
    return BrokerOrderState.NOT_SEEN.value


def record_fill_from_order(
    symbol_state: dict[str, Any],
    *,
    contract_id: str,
    direction: str,
    effect: str,
    offset_kind: str,
    quantity: int,
    trading_day: str,
    trade_key: str,
    position_cycle_id: str | None = None,
) -> None:
    """Append an idempotent fill record to symbol_state['fills'] for close_routes."""
    if quantity <= 0:
        return
    fills: list[dict[str, Any]] = symbol_state.setdefault("fills", [])
    if any(f.get("trade_key") == trade_key for f in fills):
        return
    seq = int(symbol_state.get("fill_seq", 0)) + 1
    symbol_state["fill_seq"] = seq
    row: dict[str, Any] = {
        "event_seq": seq,
        "contract_id": contract_id,
        "direction": direction,
        "trading_day": trading_day,
        "quantity": int(quantity),
        "effect": effect,
        "trade_key": trade_key,
    }
    if effect == "REDUCE":
        row["offset_kind"] = offset_kind
    if position_cycle_id is not None:
        row["position_cycle_id"] = position_cycle_id
    fills.append(row)


def record_open_reject(
    symbol_state: dict[str, Any],
    *,
    max_consecutive_rejects: int = 5,
    base_cooldown_seconds: float = 30.0,
    max_cooldown_seconds: float = 300.0,
    now_ts: float | None = None,
) -> int:
    """Track consecutive rejected/unfilled OPEN orders with exponential backoff and day-stop circuit breaker."""
    count = int(symbol_state.get("consecutive_rejects") or 0) + 1
    symbol_state["consecutive_rejects"] = count
    ts = time.time() if now_ts is None else now_ts
    cooldown = min(max_cooldown_seconds, base_cooldown_seconds * (2 ** (count - 1)))
    symbol_state["reject_cooldown_until"] = ts + cooldown
    if max_consecutive_rejects > 0 and count >= max_consecutive_rejects:
        symbol_state["day_stop"] = True
        symbol_state["day_stop_reason"] = f"连续拒单/废单熔断({count}次)"
    return count


def apply_order_fill_to_state(
    symbol_state: dict[str, Any],
    *,
    contract_id: str,
    side: str,
    offset: str,
    filled_qty: int,
    trading_day: str,
    trade_key: str,
    target_meta: dict[str, Any] | None = None,
    entry_kind: str | None = None,
    is_night: bool = False,
    update_position: bool = True,
) -> None:
    """Apply an observed fill (OPEN or REDUCE) idempotently to fills and strategy position."""
    if filled_qty <= 0:
        return
    effect = "OPEN" if offset == "OPEN" else "REDUCE"
    pos_dir = (
        ("LONG" if side == "BUY" else "SHORT")
        if effect == "OPEN"
        else ("LONG" if side == "SELL" else "SHORT")
    )
    offset_kind = (
        "CLOSE_TODAY"
        if offset == "CLOSE_TODAY"
        else ("CLOSE_YESTERDAY" if offset == "CLOSE_YESTERDAY" else "CLOSE")
    )
    if effect == "OPEN":
        symbol_state["consecutive_rejects"] = 0
        symbol_state["reject_cooldown_until"] = 0.0
        if not symbol_state.get("position_cycle_id"):
            symbol_state["position_cycle_id"] = f"cyc-{trade_key}"
        if target_meta is not None:
            meta = dict(target_meta)
            if entry_kind:
                meta["entry_kind"] = entry_kind
            symbol_state["last_open_target"] = meta
    already_recorded = any(
        f.get("trade_key") == trade_key for f in symbol_state.get("fills", [])
    )
    record_fill_from_order(
        symbol_state,
        contract_id=contract_id,
        direction=pos_dir,
        effect=effect,
        offset_kind=offset_kind,
        quantity=int(filled_qty),
        trading_day=trading_day,
        trade_key=trade_key,
        position_cycle_id=symbol_state.get("position_cycle_id"),
    )
    if already_recorded:
        return
    if effect == "OPEN" and is_night:
        symbol_state["night_had_open_fill"] = True
    if not update_position:
        return
    if effect == "OPEN" and target_meta is not None:
        pos = symbol_state.get("position")
        if pos is None:
            symbol_state["position"] = {
                "direction": pos_dir,
                "owned": int(filled_qty),
                "theory": str(target_meta["theory"]),
                "stop": str(target_meta["stop"]),
                "profit": str(target_meta["profit"]),
                "peak": "0",
                "protected": False,
                "half_stage": 0,
                "exit_target": None,
                "entry_kind": entry_kind or target_meta.get("entry_kind") or "NORMAL_ENTRY",
            }
        elif pos.get("direction") == pos_dir:
            pos["owned"] = int(pos.get("owned", 0)) + int(filled_qty)
    elif effect == "REDUCE" and symbol_state.get("position") is not None:
        pos = symbol_state["position"]
        remaining = int(pos.get("owned", 0)) - int(filled_qty)
        if remaining <= 0:
            symbol_state["position"] = None
            symbol_state["position_cycle_id"] = None
        else:
            pos["owned"] = remaining


def reconcile_symbol_state(
    symbol_state: dict[str, Any],
    contract_id: str,
    account: AccountSnapshot,
    *,
    trading_day: str | None = None,
) -> list[str]:
    """Reconcile persisted DSV position & pending order against normalized account data."""
    warnings: list[str] = []
    if account.positions is None:
        return ["POSITIONS_UNAVAILABLE"]

    target = _normalize_contract(contract_id)
    matching_pos = [
        p for p in account.positions if _normalize_contract(p.contract) == target
    ]

    pos = symbol_state.get("position")
    prev_pos_owned = int(pos.get("owned", 0)) if pos is not None else 0
    if pos is not None:
        exp_dir = "LONG" if pos.get("direction") == "LONG" else "SHORT"
        matched = [p for p in matching_pos if p.direction == exp_dir]
        if not matched:
            warnings.append(f"STATE_DRIFT_NO_POS:{contract_id}:{exp_dir}")
            symbol_state["position"] = None
            symbol_state["position_cycle_id"] = None
        else:
            actual_qty = int(matched[0].total_qty)
            if actual_qty != int(pos.get("owned", 0)):
                warnings.append(f"QTY_SYNC:{pos.get('owned')}->{actual_qty}")
                pos["owned"] = actual_qty
    elif matching_pos:
        target_meta = symbol_state.get("last_open_target") or (symbol_state.get("pending_order") or {}).get("target")
        adopted = next(
            (p for p in matching_pos if target_meta and p.direction == target_meta.get("direction")),
            None,
        )
        if adopted is not None and target_meta is not None:
            symbol_state["position"] = {
                "direction": adopted.direction,
                "owned": int(adopted.total_qty),
                "theory": str(target_meta["theory"]),
                "stop": str(target_meta["stop"]),
                "profit": str(target_meta["profit"]),
                "peak": "0",
                "protected": False,
                "half_stage": 0,
                "exit_target": None,
                "entry_kind": target_meta.get("entry_kind") or "NORMAL_ENTRY",
            }
            if not symbol_state.get("position_cycle_id"):
                symbol_state["position_cycle_id"] = f"cyc-{contract_id}"
        else:
            warnings.append(f"UNTRACKED_POS:{contract_id}:{len(matching_pos)}")

    pending = symbol_state.get("pending_order")
    if pending is not None and account.orders is not None:
        oid = str(pending.get("order_id") or pending.get("native_id") or "").strip()
        cid = str(pending.get("client_order_id") or pending.get("child_order_id") or "").strip()
        order = None
        if oid:
            order = next((o for o in account.orders if o.order_id == oid), None)
        if order is None and cid:
            order = next((o for o in account.orders if o.client_order_id == cid), None)
        if order is None and not oid:
            p_eff = str(pending.get("effect") or "").upper()
            p_dir = str(pending.get("direction") or "").upper()
            exp_side = (
                ("BUY" if p_dir == "LONG" else "SELL")
                if p_eff == "OPEN"
                else ("SELL" if p_dir == "LONG" else "BUY")
            )
            candidates = [
                o for o in account.orders
                if _normalize_contract(o.contract) == target
                and o.side == exp_side
                and ((p_eff == "OPEN" and o.offset == "OPEN") or (p_eff == "REDUCE" and o.offset != "OPEN"))
            ]
            if candidates:
                order = candidates[-1]

        if order is not None:
            pending["order_id"] = order.order_id
            pending["native_id"] = order.order_id
            pending["status"] = order.status.value
            observed_filled = max(int(pending.get("filled_qty") or 0), int(order.filled_quantity or 0))
            pending["filled_qty"] = observed_filled
            pending["reported_fill_qty"] = observed_filled
            pending["broker_state"] = _map_order_status_to_broker_state(order.status)
            pending["send_state"] = SendState.NATIVE_SEEN.value
            if is_terminal_order_status(order.status):
                pending["terminal_confirmed"] = True
                effective_filled = observed_filled
                if order.status == OrderStatus.FILLED and effective_filled <= 0:
                    effective_filled = _pending_original_qty(pending)
                if effective_filled > 0 and trading_day:
                    cur_pos = symbol_state.get("position")
                    cur_owned = int(cur_pos.get("owned", 0)) if cur_pos is not None else 0
                    reduce_needs_sync = (
                        order.offset != "OPEN"
                        and cur_pos is not None
                        and cur_owned >= effective_filled
                        and cur_owned == prev_pos_owned
                    )
                    apply_order_fill_to_state(
                        symbol_state,
                        contract_id=contract_id,
                        side=order.side,
                        offset=order.offset,
                        filled_qty=effective_filled,
                        trading_day=trading_day,
                        trade_key=f"ord-{order.order_id or cid}",
                        target_meta=pending.get("target"),
                        update_position=(order.offset == "OPEN" and cur_pos is None and not matching_pos) or reduce_needs_sync,
                    )
                elif (
                    effective_filled == 0
                    and str(pending.get("effect") or "").upper() == "OPEN"
                    and order.status in {OrderStatus.REJECTED, OrderStatus.CANCELED}
                ):
                    record_open_reject(symbol_state)
                symbol_state["pending_order"] = None
                warnings.append(f"PENDING_TERMINAL:{order.order_id}:{order.status.value}")
            elif order.status == OrderStatus.UNKNOWN:
                warnings.append(f"PENDING_UNKNOWN:{order.order_id}")

    return warnings
