"""Terminal-agnostic state reconciliation against normalized AccountSnapshot."""

from __future__ import annotations

from typing import Any

from contracts import AccountSnapshot, OrderStatus, is_terminal_order_status
from strategy_core.execution.types import BrokerOrderState, SendState


def _normalize_contract(value: str) -> str:
    return value.strip().upper()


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
            pending["filled_qty"] = int(order.filled_quantity)
            pending["reported_fill_qty"] = int(order.filled_quantity)
            pending["broker_state"] = _map_order_status_to_broker_state(order.status)
            pending["send_state"] = SendState.NATIVE_SEEN.value
            if is_terminal_order_status(order.status):
                pending["terminal_confirmed"] = True
                if order.filled_quantity > 0 and trading_day:
                    effect = "OPEN" if order.offset == "OPEN" else "REDUCE"
                    pos_dir = (
                        ("LONG" if order.side == "BUY" else "SHORT")
                        if effect == "OPEN"
                        else ("LONG" if order.side == "SELL" else "SHORT")
                    )
                    offset_kind = (
                        "CLOSE_TODAY"
                        if order.offset == "CLOSE_TODAY"
                        else ("CLOSE_YESTERDAY" if order.offset == "CLOSE_YESTERDAY" else "CLOSE")
                    )
                    if effect == "OPEN" and not symbol_state.get("position_cycle_id"):
                        symbol_state["position_cycle_id"] = f"cyc-{order.order_id or cid}"
                    record_fill_from_order(
                        symbol_state,
                        contract_id=contract_id,
                        direction=pos_dir,
                        effect=effect,
                        offset_kind=offset_kind,
                        quantity=int(order.filled_quantity),
                        trading_day=trading_day,
                        trade_key=f"ord-{order.order_id or cid}",
                        position_cycle_id=symbol_state.get("position_cycle_id"),
                    )
                    target_meta = pending.get("target")
                    if effect == "OPEN" and target_meta is not None:
                        pos = symbol_state.get("position")
                        if pos is None:
                            symbol_state["position"] = {
                                "direction": pos_dir,
                                "owned": int(order.filled_quantity),
                                "theory": str(target_meta["theory"]),
                                "stop": str(target_meta["stop"]),
                                "profit": str(target_meta["profit"]),
                                "peak": "0",
                                "protected": False,
                                "half_stage": 0,
                                "exit_target": None,
                            }
                        elif pos.get("direction") == pos_dir:
                            pos["owned"] = int(pos.get("owned", 0)) + int(order.filled_quantity)
                    elif effect == "REDUCE" and symbol_state.get("position") is not None:
                        pos = symbol_state["position"]
                        remaining = int(pos.get("owned", 0)) - int(order.filled_quantity)
                        if remaining <= 0:
                            symbol_state["position"] = None
                            symbol_state["position_cycle_id"] = None
                        else:
                            pos["owned"] = remaining
                symbol_state["pending_order"] = None
                warnings.append(f"PENDING_TERMINAL:{order.order_id}:{order.status.value}")
            elif order.status == OrderStatus.UNKNOWN:
                warnings.append(f"PENDING_UNKNOWN:{order.order_id}")

    return warnings
