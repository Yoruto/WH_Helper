"""Terminal-agnostic state reconciliation against normalized AccountSnapshot."""

from __future__ import annotations

from decimal import Decimal, InvalidOperation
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
    pos_dir = ("LONG" if side == "BUY" else "SHORT") if effect == "OPEN" else ("LONG" if side == "SELL" else "SHORT")
    offset_kind = (
        "CLOSE_TODAY" if offset == "CLOSE_TODAY" else ("CLOSE_YESTERDAY" if offset == "CLOSE_YESTERDAY" else "CLOSE")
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
    already_recorded = any(f.get("trade_key") == trade_key for f in symbol_state.get("fills", []))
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


# OnlineTrader-aligned short anti-dup TTLs for unconfirmed orders absent from a fresh complete snapshot.
UNCONFIRMED_PENDING_TTL_SECONDS = 8.0
CALL_RETURNED_OPEN_TTL_SECONDS = 30.0
TTL_OPEN_COOLDOWN_SECONDS = 60.0
TTL_REDUCE_COOLDOWN_SECONDS = 8.0
_MAX_EXPIRED_PENDING = 20


def _match_order_to_pending(
    account_orders: list[Any],
    pending: dict[str, Any],
    *,
    target: str,
    trading_day: str | None,
) -> tuple[Any | None, int]:
    """Match a pending/expired order record against broker orders by id, client id, or strict S06 baseline."""
    oid = str(pending.get("order_id") or pending.get("native_id") or "").strip()
    cid = str(pending.get("client_order_id") or pending.get("child_order_id") or "").strip()
    if oid:
        found = next((o for o in account_orders if o.order_id == oid), None)
        if found is not None:
            return found, 0
    if cid:
        found = next((o for o in account_orders if o.client_order_id == cid), None)
        if found is not None:
            return found, 0
    if not oid:
        baseline_ids = pending.get("baseline_order_ids")
        pending_day = pending.get("trading_day")
        same_day = not (pending_day and trading_day and str(pending_day) != str(trading_day))
        if isinstance(baseline_ids, (list, tuple, set)) and same_day:
            known_before = {str(x).strip() for x in baseline_ids if str(x).strip()}
            p_eff = str(pending.get("effect") or "").upper()
            p_dir = str(pending.get("direction") or "").upper()
            exp_side = (
                ("BUY" if p_dir == "LONG" else "SELL") if p_eff == "OPEN" else ("SELL" if p_dir == "LONG" else "BUY")
            )
            exp_qty = _pending_original_qty(pending)
            exp_price: Decimal | None = None
            if str(pending.get("price_type") or "").upper() == "LIMIT" and pending.get("limit_price") is not None:
                try:
                    exp_price = Decimal(str(pending["limit_price"]))
                except (InvalidOperation, ValueError):
                    exp_price = None
            candidates = []
            for o in account_orders:
                cand_id = (o.order_id or "").strip()
                if not cand_id or cand_id in known_before:
                    continue
                if _normalize_contract(o.contract) != target:
                    continue
                if o.side != exp_side:
                    continue
                if not ((p_eff == "OPEN" and o.offset == "OPEN") or (p_eff == "REDUCE" and o.offset != "OPEN")):
                    continue
                if exp_qty > 0 and o.quantity > 0 and int(o.quantity) != exp_qty:
                    continue
                if exp_price is not None and o.price is not None and o.price != exp_price:
                    continue
                candidates.append(o)
            if len(candidates) == 1:
                return candidates[0], 0
            if len(candidates) > 1:
                return None, len(candidates)
    return None, 0


def _pending_ttl_seconds(pending: dict[str, Any]) -> float:
    effect = str(pending.get("effect") or "").upper()
    send_state = str(pending.get("send_state") or "").upper()
    if effect == "OPEN" and send_state == SendState.CALL_RETURNED.value:
        return CALL_RETURNED_OPEN_TTL_SECONDS
    return UNCONFIRMED_PENDING_TTL_SECONDS


def _reconcile_late_expired_orders(
    symbol_state: dict[str, Any],
    contract_id: str,
    target: str,
    account: AccountSnapshot,
    matching_pos: list[Any],
    *,
    trading_day: str | None,
) -> list[str]:
    """Revoke local_ttl_expiry and rebind any order that shows up late in broker orders."""
    expired_list = symbol_state.get("expired_pending_orders")
    if not isinstance(expired_list, list) or not expired_list or account.orders is None:
        return []
    warnings: list[str] = []
    remaining: list[dict[str, Any]] = []
    for entry in expired_list:
        if not isinstance(entry, dict):
            continue
        order, _ambig = _match_order_to_pending(account.orders, entry, target=target, trading_day=trading_day)
        if order is None:
            remaining.append(entry)
            continue
        cid = str(entry.get("client_order_id") or entry.get("child_order_id") or contract_id).strip()
        warnings.append(f"PENDING_LATE_REBOUND:{order.order_id}:{order.status.value}")
        trade_filled = 0
        if account.trades:
            trade_filled = sum(
                int(t.quantity or 0)
                for t in account.trades
                if (t.order_id or "").strip() and (t.order_id or "").strip() == (order.order_id or "").strip()
            )
        observed_filled = max(int(entry.get("filled_qty") or 0), int(order.filled_quantity or 0), trade_filled)
        if order.status == OrderStatus.FILLED and observed_filled <= 0:
            observed_filled = _pending_original_qty(entry)
        already_applied = int(entry.get("applied_fill_qty") or 0)
        delta_fill = max(0, observed_filled - already_applied)
        if delta_fill > 0 and trading_day:
            cur_pos = symbol_state.get("position")
            order_pos_dir = "LONG" if order.side == "SELL" else "SHORT"
            update_pos = (order.offset == "OPEN" and cur_pos is None) or (
                order.offset != "OPEN" and cur_pos is not None and cur_pos.get("direction") == order_pos_dir
            )
            apply_order_fill_to_state(
                symbol_state,
                contract_id=contract_id,
                side=order.side,
                offset=order.offset,
                filled_qty=delta_fill,
                trading_day=trading_day,
                trade_key=f"ord-{order.order_id or cid}-late-{observed_filled}",
                target_meta=entry.get("target"),
                update_position=update_pos,
            )
            entry["applied_fill_qty"] = observed_filled
        if str(entry.get("effect") or "").upper() == "OPEN" and (
            observed_filled > 0 or not is_terminal_order_status(order.status)
        ):
            # OnlineTrader parity: block chasing extra opens after a late OPEN rebind while keeping SL/TP/close active.
            symbol_state["day_stop"] = True
            symbol_state["day_stop_reason"] = "迟到回报重绑禁追开"
        if not is_terminal_order_status(order.status) and symbol_state.get("pending_order") is None:
            rebound = dict(entry)
            rebound.pop("local_ttl_expiry", None)
            rebound.pop("expired_at", None)
            rebound["order_id"] = order.order_id
            rebound["native_id"] = order.order_id
            rebound["status"] = order.status.value
            rebound["filled_qty"] = observed_filled
            rebound["reported_fill_qty"] = observed_filled
            rebound["send_state"] = SendState.NATIVE_SEEN.value
            rebound["broker_state"] = _map_order_status_to_broker_state(order.status)
            rebound["sync_missing"] = False
            symbol_state["pending_order"] = rebound
    symbol_state["expired_pending_orders"] = remaining
    return warnings


def reconcile_symbol_state(
    symbol_state: dict[str, Any],
    contract_id: str,
    account: AccountSnapshot,
    *,
    trading_day: str | None = None,
    now_ts: float | None = None,
) -> list[str]:
    """Reconcile persisted DSV position & pending order against normalized account data."""
    warnings: list[str] = []
    if account.positions is None:
        return ["POSITIONS_UNAVAILABLE"]

    target = _normalize_contract(contract_id)
    matching_pos = [p for p in account.positions if _normalize_contract(p.contract) == target]

    pos = symbol_state.get("position")
    prev_pos_owned = int(pos.get("owned", 0)) if pos is not None else 0
    prev_cycle_id = symbol_state.get("position_cycle_id")
    drift_no_pos_warning: str | None = None
    if pos is not None:
        exp_dir = "LONG" if pos.get("direction") == "LONG" else "SHORT"
        matched = [p for p in matching_pos if p.direction == exp_dir]
        if not matched:
            drift_no_pos_warning = f"STATE_DRIFT_NO_POS:{contract_id}:{exp_dir}"
            warnings.append(drift_no_pos_warning)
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
    if pending is not None and bool(pending.get("definitely_not_sent")):
        cid = str(pending.get("client_order_id") or pending.get("child_order_id") or contract_id).strip()
        symbol_state["pending_order"] = None
        warnings.append(f"PENDING_CLEARED_NOT_SENT:{cid}")
        pending = None

    if pending is not None and account.orders is None:
        pending["sync_missing"] = True
        warnings.append(f"ORDERS_UNAVAILABLE:{contract_id}")
    elif pending is not None and account.orders is not None:
        eff_now = float(time.time() if now_ts is None else now_ts)
        was_uncertain = str(pending.get("status") or "").upper() == "UNKNOWN" or str(
            pending.get("send_state") or ""
        ).upper() in {SendState.SEND_POSSIBLE.value, SendState.UNKNOWN.value}
        oid = str(pending.get("order_id") or pending.get("native_id") or "").strip()
        cid = str(pending.get("client_order_id") or pending.get("child_order_id") or "").strip()
        order, ambig_count = _match_order_to_pending(account.orders, pending, target=target, trading_day=trading_day)
        if order is None and ambig_count > 1:
            pending["send_state"] = SendState.UNKNOWN.value
            warnings.append(f"PENDING_AMBIGUOUS:{contract_id}:{ambig_count}")
        if order is None:
            pending["sync_missing"] = True
            p_eff = str(pending.get("effect") or "").upper()
            p_dir = str(pending.get("direction") or "").upper()
            p_send_state = str(pending.get("send_state") or "").upper()
            submitted_raw = pending.get("submitted_at")
            has_timestamp = submitted_raw is not None
            try:
                submitted_at = float(submitted_raw) if has_timestamp else eff_now
            except (TypeError, ValueError):
                has_timestamp = False
                submitted_at = eff_now
            same_dir_pos_present = any(p.direction == p_dir and p.total_qty > 0 for p in matching_pos)
            can_ttl_expire = (
                not oid
                and has_timestamp
                and ambig_count == 0
                and p_send_state
                in {SendState.SEND_POSSIBLE.value, SendState.UNKNOWN.value, SendState.CALL_RETURNED.value}
                and not (p_eff == "OPEN" and symbol_state.get("position") is None and same_dir_pos_present)
                and (eff_now - submitted_at) >= _pending_ttl_seconds(pending)
            )
            if can_ttl_expire:
                archived = dict(pending)
                archived["local_ttl_expiry"] = True
                archived["expired_at"] = eff_now
                archived["sync_missing"] = True
                hist = symbol_state.setdefault("expired_pending_orders", [])
                if not isinstance(hist, list):
                    hist = []
                    symbol_state["expired_pending_orders"] = hist
                hist.append(archived)
                if len(hist) > _MAX_EXPIRED_PENDING:
                    del hist[:-_MAX_EXPIRED_PENDING]
                symbol_state["pending_order"] = None
                if p_eff == "OPEN":
                    symbol_state["ttl_open_cooldown_until"] = max(
                        float(symbol_state.get("ttl_open_cooldown_until") or 0.0),
                        eff_now + TTL_OPEN_COOLDOWN_SECONDS,
                    )
                else:
                    symbol_state["ttl_reduce_cooldown_until"] = max(
                        float(symbol_state.get("ttl_reduce_cooldown_until") or 0.0),
                        eff_now + TTL_REDUCE_COOLDOWN_SECONDS,
                    )
                warnings.append(f"PENDING_TTL_EXPIRED:{cid or contract_id}:{p_eff or 'ORDER'}")
            elif not oid and not any(w.startswith("PENDING_AMBIGUOUS:") for w in warnings):
                if p_send_state in {SendState.SEND_POSSIBLE.value, SendState.UNKNOWN.value}:
                    warnings.append(f"PENDING_UNCONFIRMED:{cid or contract_id}")
        else:
            pending["sync_missing"] = False
            pending["order_id"] = order.order_id
            pending["native_id"] = order.order_id
            pending["status"] = order.status.value
            trade_filled = 0
            if account.trades:
                trade_filled = sum(
                    int(t.quantity or 0)
                    for t in account.trades
                    if (t.order_id or "").strip() and (t.order_id or "").strip() == (order.order_id or "").strip()
                )
            prev_filled = int(pending.get("filled_qty") or 0)
            observed_filled = max(prev_filled, int(order.filled_quantity or 0), trade_filled)
            pending["filled_qty"] = observed_filled
            pending["reported_fill_qty"] = observed_filled
            pending["broker_state"] = _map_order_status_to_broker_state(order.status)
            pending["send_state"] = SendState.NATIVE_SEEN.value
            if is_terminal_order_status(order.status):
                pending["terminal_confirmed"] = True
                effective_filled = observed_filled
                if order.status == OrderStatus.FILLED and effective_filled <= 0:
                    effective_filled = _pending_original_qty(pending)
                already_applied = int(pending.get("applied_fill_qty") or 0)
                delta_to_apply = max(0, effective_filled - already_applied)
                if delta_to_apply > 0 and trading_day:
                    cur_pos = symbol_state.get("position")
                    cur_owned = int(cur_pos.get("owned", 0)) if cur_pos is not None else 0
                    order_pos_dir = "LONG" if order.side == "SELL" else "SHORT"
                    reduce_needs_sync = (
                        order.offset != "OPEN"
                        and cur_pos is not None
                        and cur_pos.get("direction") == order_pos_dir
                        and cur_owned >= delta_to_apply
                        and cur_owned == prev_pos_owned
                    )
                    restored_cycle = False
                    if order.offset != "OPEN" and not symbol_state.get("position_cycle_id") and prev_cycle_id:
                        symbol_state["position_cycle_id"] = prev_cycle_id
                        restored_cycle = True
                    apply_order_fill_to_state(
                        symbol_state,
                        contract_id=contract_id,
                        side=order.side,
                        offset=order.offset,
                        filled_qty=delta_to_apply,
                        trading_day=trading_day,
                        trade_key=f"ord-{order.order_id or cid}"
                        if already_applied == 0
                        else f"ord-{order.order_id or cid}-final-{effective_filled}",
                        target_meta=pending.get("target"),
                        update_position=(order.offset == "OPEN" and cur_pos is None and not matching_pos)
                        or reduce_needs_sync,
                    )
                    pending["applied_fill_qty"] = effective_filled
                    if restored_cycle and symbol_state.get("position") is None:
                        symbol_state["position_cycle_id"] = None
                    if (
                        order.offset != "OPEN"
                        and drift_no_pos_warning is not None
                        and effective_filled >= prev_pos_owned
                        and drift_no_pos_warning in warnings
                    ):
                        warnings.remove(drift_no_pos_warning)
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
            else:
                # Active order reliably bound: immediately exit UNKNOWN and protect any partial fill.
                if was_uncertain:
                    warnings.append(f"PENDING_BOUND:{order.order_id}:{order.status.value}")
                already_applied = int(pending.get("applied_fill_qty") or 0)
                delta_fill = max(0, observed_filled - already_applied)
                if order.status == OrderStatus.PARTIAL and delta_fill > 0 and trading_day:
                    cur_pos = symbol_state.get("position")
                    apply_order_fill_to_state(
                        symbol_state,
                        contract_id=contract_id,
                        side=order.side,
                        offset=order.offset,
                        filled_qty=delta_fill,
                        trading_day=trading_day,
                        trade_key=f"ord-{order.order_id or cid}"
                        if already_applied == 0
                        else f"ord-{order.order_id or cid}-partial-{observed_filled}",
                        target_meta=pending.get("target"),
                        update_position=(order.offset == "OPEN" and cur_pos is None and not matching_pos),
                    )
                    pending["applied_fill_qty"] = observed_filled

    if account.orders is not None:
        warnings.extend(
            _reconcile_late_expired_orders(
                symbol_state,
                contract_id,
                target,
                account,
                matching_pos,
                trading_day=trading_day,
            )
        )

    return warnings
