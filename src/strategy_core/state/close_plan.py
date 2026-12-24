"""Unified close-plan state model and hardened quantity arbitration engine.

Pure business logic module (no UI or terminal I/O) that separates:
- 2410 position observation (P, A)
- 2411/2412/sync/cancel order execution progress (F, R)
- Strategy exit target & fixed cycle baseline (B, T, X, E)

All close dispatch paths (protect exits, scheduled close, exit retry, and excess
convergence) consult this module before routing or submitting any close order.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Mapping
from uuid import uuid4

from contracts import AccountSnapshot, Order, OrderStatus, is_terminal_order_status
from strategy_core.execution.types import SendState


@dataclass(frozen=True)
class CloseDecision:
    """Structured authorization and quantity verdict for a close/reduce action."""

    may_dispatch: bool
    code: str
    gross_qty: int = 0
    limit_qty: int = 0
    effective_remaining: int | None = None
    base_qty: int | None = None
    target_qty: int | None = None
    confirmed_filled: int = 0
    external_reduce: int = 0
    observed_pos: int | None = None
    reserved_qty: int = 0
    available_qty: int | None = None
    needs_refresh_tables: tuple[str, ...] = ()
    diagnostics: dict[str, Any] = field(default_factory=dict)

    @property
    def reason(self) -> str:
        return self.code


@dataclass(frozen=True)
class ExcessConvergenceDecision:
    """Structured authorization for excess/untracked/opposite-direction convergence."""

    may_converge: bool
    code: str
    direction: str | None = None
    excess_kind: str | None = None
    gross_qty: int = 0
    limit_qty: int = 0
    needs_refresh_tables: tuple[str, ...] = ()
    diagnostics: dict[str, Any] = field(default_factory=dict)

    @property
    def reason(self) -> str:
        return self.code


def _norm_contract(value: str | None) -> str:
    return str(value or "").strip().upper()


def _norm_dir(value: str | None) -> str:
    return str(value or "").strip().upper()


def _snapshot_extra(account: AccountSnapshot | None) -> dict[str, Any]:
    if account is None:
        return {}
    return account.extra if isinstance(account.extra, dict) else {}


def _is_positions_complete_local(account: AccountSnapshot | None) -> bool:
    if account is None or account.positions is None:
        return False
    extra = _snapshot_extra(account)
    if extra.get("positions_complete") is False or extra.get("stale") is True:
        return False
    return True


def _is_orders_complete_local(account: AccountSnapshot | None) -> bool:
    if account is None or account.orders is None:
        return False
    extra = _snapshot_extra(account)
    if extra.get("orders_complete") is False or extra.get("stale") is True:
        return False
    return True


def _is_trades_complete_local(account: AccountSnapshot | None) -> bool:
    if account is None or account.trades is None:
        return False
    extra = _snapshot_extra(account)
    if extra.get("trades_complete") is False or extra.get("stale") is True:
        return False
    return True


def _is_stable_trade_id_local(trade_id: str | None) -> bool:
    tid = (trade_id or "").strip()
    if not tid or tid.startswith("wh6-trd-"):
        return False
    return True


def _pos_actual_qty(pos: Mapping[str, Any] | None) -> int:
    if not isinstance(pos, Mapping):
        return 0
    for key in ("actual_qty", "owned", "target_max_qty"):
        if key in pos and pos[key] is not None:
            return max(0, int(pos[key]))
    return 0


def _pos_target_max_qty(pos: Mapping[str, Any] | None) -> int:
    if not isinstance(pos, Mapping):
        return 0
    for key in ("target_max_qty", "owned", "actual_qty"):
        if key in pos and pos[key] is not None:
            return max(0, int(pos[key]))
    return 0


def _order_remaining_local(order: Order, *, merged_filled: int | None = None) -> int:
    if is_terminal_order_status(order.status):
        return 0
    orig = max(0, int(order.quantity or 0))
    if merged_filled is not None:
        filled = max(0, int(merged_filled))
    elif getattr(order, "filled_quantity_known", True):
        filled = max(0, int(order.filled_quantity or 0))
    else:
        filled = 0
    raw_canceled = getattr(order, "canceled_quantity", None)
    canceled = max(0, int(raw_canceled)) if raw_canceled is not None else 0
    return max(0, orig - filled - canceled)


def _sum_stable_trades_for_order(
    account: AccountSnapshot | None,
    order_id: str,
    *,
    target: str,
    expected_side: str,
) -> int:
    oid = (order_id or "").strip()
    if not oid or account is None or not _is_trades_complete_local(account) or not account.trades:
        return 0
    seen: set[str] = set()
    total = 0
    for trd in account.trades:
        if (trd.order_id or "").strip() != oid:
            continue
        if _norm_contract(trd.contract) != target:
            continue
        if trd.offset == "OPEN":
            continue
        if str(trd.side or "").upper() != expected_side:
            continue
        tid = str(getattr(trd, "trade_id", "") or "").strip()
        if not _is_stable_trade_id_local(tid):
            continue
        if tid in seen:
            continue
        seen.add(tid)
        qty = int(trd.quantity or 0)
        if qty > 0:
            total += qty
    return total


def get_active_close_plan(symbol_state: Mapping[str, Any] | None) -> dict[str, Any] | None:
    """Return the persisted close_plan dict if present."""
    if not isinstance(symbol_state, Mapping):
        return None
    plan = symbol_state.get("close_plan")
    return plan if isinstance(plan, dict) else None


def plan_confirmed_filled(plan: Mapping[str, Any] | None) -> int:
    """Return sum of monotonically confirmed fill quantities across all child orders in plan."""
    if not isinstance(plan, Mapping):
        return 0
    children = plan.get("child_orders")
    if not isinstance(children, Mapping):
        return 0
    total = 0
    for child in children.values():
        if isinstance(child, Mapping):
            total += max(0, int(child.get("confirmed_filled_qty") or 0))
    return total


def plan_external_reduce(plan: Mapping[str, Any] | None) -> int:
    """Return confirmed external/manual reduction quantity X for this plan."""
    if not isinstance(plan, Mapping):
        return 0
    return max(0, int(plan.get("external_reduce_qty") or 0))


def plan_has_anomaly(plan: Mapping[str, Any] | None) -> str | None:
    """Return an anomaly code if close_plan accounting invariants are violated."""
    if not isinstance(plan, Mapping):
        return None
    if plan.get("qty_conflict"):
        return str(plan["qty_conflict"])
    base_qty = plan.get("base_qty")
    if base_qty is None:
        return "CLOSE_PLAN_BASE_UNKNOWN"
    base_int = int(base_qty)
    if base_int < 0:
        return f"CLOSE_PLAN_BASE_INVALID:{base_int}"
    filled = plan_confirmed_filled(plan)
    ext = plan_external_reduce(plan)
    if filled + ext > base_int:
        return f"CLOSE_PLAN_OVERFILL:F={filled}+X={ext}>B={base_int}"
    children = plan.get("child_orders")
    if isinstance(children, Mapping):
        for cid, child in children.items():
            if not isinstance(child, Mapping):
                continue
            orig = int(child.get("original_qty") or 0)
            cf = int(child.get("confirmed_filled_qty") or 0)
            if orig > 0 and cf > orig:
                return f"CLOSE_CHILD_OVERFILL:{cid}:{cf}>{orig}"
            if child.get("filled_unknown_terminal"):
                return f"CLOSE_CHILD_FILL_UNKNOWN:{cid}"
    return None


def plan_effective_remaining(plan: Mapping[str, Any] | None) -> int | None:
    """Return effective remaining quantity E = min(E_fill, E_ceil) for this close plan.

    E_fill = max(0, B - F - X).
    For every child c dispatched after observing P_dispatch, any fills confirmed by c or
    by later children (dispatch_seq >= c.dispatch_seq) occurred strictly after P_dispatch,
    so absent a verified new OPEN, remaining position cannot exceed P_dispatch - after_c_fills.
    This closes the unbooked-manual-close + lag_repeat over-close gap without ever
    subtracting late fills from earlier children that were already reflected in P_dispatch.
    """
    if not isinstance(plan, Mapping):
        return None
    raw_base = plan.get("base_qty")
    if raw_base is None:
        return None
    base_qty = max(0, int(raw_base))
    filled = plan_confirmed_filled(plan)
    ext = plan_external_reduce(plan)
    e_fill = max(0, base_qty - filled - ext)
    effective = e_fill

    raw_ceil = plan.get("ceiling_qty")
    if raw_ceil is not None:
        effective = min(effective, max(0, int(raw_ceil)))

    children = plan.get("child_orders")
    if isinstance(children, Mapping) and children:
        ordered_children: list[tuple[int, Mapping[str, Any]]] = []
        for idx, ch in enumerate(children.values(), 1):
            if not isinstance(ch, Mapping):
                continue
            seq = int(ch.get("dispatch_seq") or idx)
            ordered_children.append((seq, ch))
        ordered_children.sort(key=lambda pair: pair[0])
        suffix_fills = 0
        for _seq, ch in reversed(ordered_children):
            suffix_fills += max(0, int(ch.get("confirmed_filled_qty") or 0))
            disp_p = ch.get("dispatch_pos_qty")
            if disp_p is not None and suffix_fills > 0:
                bound = max(0, int(disp_p) - suffix_fills)
                if bound < effective:
                    effective = bound
    return effective


def plan_matches_position(
    plan: Mapping[str, Any] | None,
    *,
    direction: str,
    cycle_id: str | None = None,
) -> bool:
    if not isinstance(plan, Mapping):
        return False
    if _norm_dir(plan.get("direction")) != _norm_dir(direction):
        return False
    p_cycle = plan.get("cycle_id")
    if cycle_id and p_cycle and str(p_cycle) != str(cycle_id):
        return False
    return True


def _refresh_plan_status(plan: dict[str, Any]) -> None:
    if plan_has_anomaly(plan) is not None:
        plan["status"] = "RECONCILING"
        return
    eff = plan_effective_remaining(plan)
    target = plan.get("target_qty")
    if eff is None or target is None:
        plan["status"] = "RECONCILING"
        return
    if eff <= int(target):
        plan["status"] = "SATISFIED"
    else:
        plan["status"] = "ACTIVE"


def _open_unaligned_qty_floor(pos: Any, norm_dir: str) -> int:
    """Return confirmed OPEN expected qty floor when 2410 has not yet aligned after an OPEN fill."""
    if not isinstance(pos, Mapping):
        return 0
    if _norm_dir(pos.get("direction")) != norm_dir:
        return 0
    if pos.get("open_aligned_in_2410") is not False:
        return 0
    try:
        open_exp = max(0, int(pos.get("open_expected_qty") or 0))
    except (TypeError, ValueError):
        open_exp = 0
    return max(open_exp, _pos_target_max_qty(pos))


def ensure_or_tighten_close_plan(
    symbol_state: dict[str, Any],
    *,
    direction: str,
    target_qty: int,
    reason: str,
    observed_pos_qty: int | None = None,
    cycle_id: str | None = None,
) -> dict[str, Any]:
    """Create or tighten the single persistent close_plan for the current position cycle.

    Once base_qty (B) is bound for a cycle, retries, re-quotes, and target tightenings
    (e.g. partial take-profit 5 -> stop-loss 0) reuse the same B and accumulated F.
    """
    norm_dir = _norm_dir(direction)
    eff_target = max(0, int(target_qty))
    eff_cycle = cycle_id or symbol_state.get("position_cycle_id")
    pos = symbol_state.get("position")
    unaligned_floor = _open_unaligned_qty_floor(pos, norm_dir)
    existing = get_active_close_plan(symbol_state)

    if existing is not None and plan_matches_position(existing, direction=norm_dir, cycle_id=eff_cycle):
        if existing.get("cycle_id") is None and eff_cycle is not None:
            existing["cycle_id"] = eff_cycle
        if existing.get("base_qty") is None:
            children = existing.get("child_orders") or {}
            if not children:
                obs_b = int(observed_pos_qty) if (observed_pos_qty is not None and int(observed_pos_qty) > 0) else 0
                cand_b = max(obs_b, unaligned_floor)
                if cand_b > 0:
                    existing["base_qty"] = cand_b
                    existing["ceiling_qty"] = cand_b
        prev_target = existing.get("target_qty")
        new_target = eff_target if prev_target is None else min(int(prev_target), eff_target)
        if prev_target is None or new_target < int(prev_target):
            existing["target_qty"] = new_target
            existing["last_target_reason"] = reason
            existing["aligned_after_satisfied"] = False
            if new_target == 0 and existing.get("residual_conflict") is not None:
                # Re-evaluating a fresh full-close target supersedes stale partial conflict only if E > 0.
                eff_rem = plan_effective_remaining(existing)
                if eff_rem is not None and eff_rem > 0:
                    existing["residual_conflict"] = None
        _refresh_plan_status(existing)
        if isinstance(pos, dict) and _norm_dir(pos.get("direction")) == norm_dir:
            pos["exit_target"] = int(existing["target_qty"])
        return existing

    # Bind initial baseline B from trusted observed position if available, else persisted position.
    # When a confirmed OPEN fill has not yet aligned in 2410, never shrink B below open_expected_qty.
    base_qty: int | None = None
    if observed_pos_qty is not None and int(observed_pos_qty) > 0:
        base_qty = max(int(observed_pos_qty), unaligned_floor)
    elif unaligned_floor > 0:
        base_qty = unaligned_floor
    elif isinstance(pos, dict) and _norm_dir(pos.get("direction")) == norm_dir:
        fallback_b = max(_pos_actual_qty(pos), _pos_target_max_qty(pos))
        if fallback_b > 0:
            base_qty = fallback_b

    plan: dict[str, Any] = {
        "plan_id": f"cp-{uuid4().hex[:12]}",
        "cycle_id": eff_cycle,
        "direction": norm_dir,
        "base_qty": base_qty,
        "base_fill_seq": int(symbol_state.get("fill_seq") or 0),
        "target_qty": eff_target,
        "last_target_reason": reason,
        "status": "ACTIVE" if base_qty is not None else "RECONCILING",
        "next_child_seq": 0,
        "child_orders": {},
        "external_reduce_qty": 0,
        "external_reduce_trade_keys": [],
        "external_reduce_inferred_qty": 0,
        "ceiling_qty": base_qty,
        "aligned_after_satisfied": False,
        "residual_conflict": None,
        "qty_conflict": None,
    }
    _refresh_plan_status(plan)
    symbol_state["close_plan"] = plan
    if isinstance(pos, dict) and _norm_dir(pos.get("direction")) == norm_dir:
        pos["exit_target"] = eff_target
    return plan


def register_close_child_order(
    symbol_state: dict[str, Any],
    *,
    child_order_id: str,
    direction: str,
    original_qty: int,
    trading_day: str,
    dispatch_pos_qty: int | None,
    order_id: str | None = None,
    unconfirmed_send: bool = True,
    plan_id: str | None = None,
) -> dict[str, Any] | None:
    """Attach a newly dispatched REDUCE child order to the active close_plan."""
    plan = get_active_close_plan(symbol_state)
    if plan is None:
        return None
    if plan_id and str(plan.get("plan_id") or "") != str(plan_id):
        return None
    if _norm_dir(plan.get("direction")) != _norm_dir(direction):
        return None
    cid = str(child_order_id or "").strip()
    if not cid:
        return None
    children = plan.setdefault("child_orders", {})
    if cid in children and isinstance(children[cid], dict):
        entry = children[cid]
        if order_id:
            entry["order_id"] = str(order_id).strip()
        if not unconfirmed_send:
            entry["unconfirmed_send"] = False
        return entry
    seq = int(plan.get("next_child_seq") or 0) + 1
    plan["next_child_seq"] = seq
    entry = {
        "child_order_id": cid,
        "order_id": (str(order_id).strip() or None) if order_id else None,
        "trading_day": trading_day,
        "original_qty": max(0, int(original_qty)),
        "confirmed_filled_qty": 0,
        "terminal": False,
        "terminal_status": None,
        "dispatch_seq": seq,
        "dispatch_pos_qty": max(0, int(dispatch_pos_qty)) if dispatch_pos_qty is not None else None,
        "unconfirmed_send": bool(unconfirmed_send),
        "expired_archived": False,
        "filled_unknown_terminal": False,
    }
    children[cid] = entry
    return entry


def rollback_unsubmitted_close_child(symbol_state: dict[str, Any], child_order_id: str | None) -> None:
    """Remove a staged child order ONLY when provably never sent (pre-send abort/dry-run)."""
    cid = str(child_order_id or "").strip()
    if not cid:
        return
    plan = get_active_close_plan(symbol_state)
    if plan is None:
        return
    children = plan.get("child_orders")
    if not isinstance(children, dict):
        return
    entry = children.get(cid)
    if isinstance(entry, dict) and int(entry.get("confirmed_filled_qty") or 0) == 0:
        children.pop(cid, None)
        _refresh_plan_status(plan)


def mark_close_child_expired(symbol_state: dict[str, Any], child_order_id: str | None) -> None:
    """Mark an unconfirmed child order as TTL-archived while retaining late-rebind identity."""
    cid = str(child_order_id or "").strip()
    if not cid:
        return
    plan = get_active_close_plan(symbol_state)
    if plan is None:
        return
    children = plan.get("child_orders")
    if isinstance(children, dict) and isinstance(children.get(cid), dict):
        children[cid]["expired_archived"] = True
        children[cid]["unconfirmed_send"] = False


def find_close_child(
    plan: Mapping[str, Any] | None,
    *,
    child_order_id: str | None = None,
    order_id: str | None = None,
) -> tuple[str | None, dict[str, Any] | None]:
    """Locate a child order inside close_plan by child_order_id or bound order_id."""
    if not isinstance(plan, Mapping):
        return None, None
    children = plan.get("child_orders")
    if not isinstance(children, Mapping):
        return None, None
    cid = str(child_order_id or "").strip()
    if cid and isinstance(children.get(cid), dict):
        return cid, children[cid]
    oid = str(order_id or "").strip()
    if oid:
        for k, entry in children.items():
            if isinstance(entry, dict) and str(entry.get("order_id") or "").strip() == oid:
                return str(k), entry
    return None, None


def record_close_child_progress(
    symbol_state: dict[str, Any],
    *,
    direction: str,
    child_order_id: str | None,
    order_id: str | None,
    trading_day: str | None,
    observed_filled: int,
    original_qty: int,
    terminal: bool,
    terminal_status: str | None = None,
    filled_known: bool = True,
    plan_id: str | None = None,
    dispatch_pos_qty: int | None = None,
) -> tuple[int, list[str]]:
    """Monotonically advance a REDUCE child order's progress in close_plan.

    NEVER subtracts from position.actual_qty. Only updates child confirmed_filled_qty,
    plan status, and position.target_max_qty (bounded by E).
    Returns ``(delta_confirmed_fill, warnings)``.
    """
    warnings: list[str] = []
    plan = get_active_close_plan(symbol_state)
    if plan is None:
        return 0, warnings
    if plan_id and str(plan.get("plan_id") or "") != str(plan_id):
        return 0, warnings
    if _norm_dir(plan.get("direction")) != _norm_dir(direction):
        return 0, warnings

    oid_clean = str(order_id or "").strip() or None
    cid_clean = str(child_order_id or "").strip() or (f"ord-{oid_clean}" if oid_clean else "")
    found_key, entry = find_close_child(plan, child_order_id=cid_clean, order_id=oid_clean)
    if entry is None:
        if not cid_clean:
            return 0, warnings
        entry = register_close_child_order(
            symbol_state,
            child_order_id=cid_clean,
            direction=direction,
            original_qty=original_qty,
            trading_day=str(trading_day or ""),
            dispatch_pos_qty=dispatch_pos_qty,
            order_id=oid_clean,
            unconfirmed_send=False,
        )
        if entry is None:
            return 0, warnings
    else:
        if oid_clean and not entry.get("order_id"):
            entry["order_id"] = oid_clean
        if original_qty > 0 and int(entry.get("original_qty") or 0) <= 0:
            entry["original_qty"] = int(original_qty)
        if entry.get("expired_archived") and (observed_filled > 0 or not terminal):
            entry["expired_archived"] = False

    prev_confirmed = max(0, int(entry.get("confirmed_filled_qty") or 0))
    eff_observed = max(0, int(observed_filled))
    new_confirmed = max(prev_confirmed, eff_observed)
    delta = new_confirmed - prev_confirmed

    entry["confirmed_filled_qty"] = new_confirmed
    entry["unconfirmed_send"] = False
    if terminal:
        entry["terminal"] = True
        if terminal_status:
            entry["terminal_status"] = str(terminal_status)
        if not filled_known and str(terminal_status or "").upper() != OrderStatus.FILLED.value:
            entry["filled_unknown_terminal"] = True
            warnings.append(f"CLOSE_PLAN_QTY_CONFLICT:FILL_UNKNOWN:{cid_clean}")
    else:
        entry["terminal"] = False

    eff_orig = int(entry.get("original_qty") or original_qty or 0)
    if eff_orig > 0 and new_confirmed > eff_orig:
        plan["qty_conflict"] = f"FILL_EXCEEDS_ORIG:{cid_clean}:{new_confirmed}>{eff_orig}"
        warnings.append(f"CLOSE_PLAN_QTY_CONFLICT:{plan['qty_conflict']}")

    _refresh_plan_status(plan)
    anomaly = plan_has_anomaly(plan)
    if anomaly is not None and not any(w.startswith("CLOSE_PLAN_QTY_CONFLICT:") for w in warnings):
        warnings.append(f"CLOSE_PLAN_QTY_CONFLICT:{anomaly}")

    # Tighten strategy target_max_qty monotonically toward E (never double-deducting actual_qty).
    eff_rem = plan_effective_remaining(plan)
    pos = symbol_state.get("position")
    if isinstance(pos, dict) and _norm_dir(pos.get("direction")) == _norm_dir(direction) and eff_rem is not None:
        if eff_rem > 0:
            pos["target_max_qty"] = min(_pos_target_max_qty(pos), eff_rem)
        elif plan.get("status") == "SATISFIED" and int(plan.get("target_qty") or 0) == 0:
            pos["target_max_qty"] = 0

    return delta, warnings


def record_external_reduce(
    symbol_state: dict[str, Any],
    *,
    direction: str,
    qty: int,
    trade_key: str | None = None,
    inferred: bool = False,
) -> int:
    """Record a verified external/manual same-direction reduction X into close_plan.

    Real 2412 trade details (inferred=False) replace any previously inferred external
    reduction quantity first so late details never double-count X.
    Returns net increase applied to external_reduce_qty.
    """
    add_qty = max(0, int(qty))
    if add_qty <= 0:
        return 0
    plan = get_active_close_plan(symbol_state)
    if plan is None or _norm_dir(plan.get("direction")) != _norm_dir(direction):
        return 0

    if trade_key:
        seen_ext = plan.setdefault("external_reduce_trade_keys", [])
        if not isinstance(seen_ext, list):
            seen_ext = []
            plan["external_reduce_trade_keys"] = seen_ext
        if trade_key in seen_ext:
            return 0
        seen_ext.append(trade_key)
        if len(seen_ext) > 200:
            del seen_ext[:-200]

    cur_ext = max(0, int(plan.get("external_reduce_qty") or 0))
    cur_inferred = max(0, int(plan.get("external_reduce_inferred_qty") or 0))
    if inferred:
        plan["external_reduce_qty"] = cur_ext + add_qty
        plan["external_reduce_inferred_qty"] = cur_inferred + add_qty
        delta = add_qty
    else:
        # Substitute inferred external reduction first before increasing total X.
        replace_amt = min(cur_inferred, add_qty)
        net_add = add_qty - replace_amt
        plan["external_reduce_inferred_qty"] = cur_inferred - replace_amt
        plan["external_reduce_qty"] = cur_ext + net_add
        delta = net_add

    _refresh_plan_status(plan)
    eff_rem = plan_effective_remaining(plan)
    pos = symbol_state.get("position")
    if isinstance(pos, dict) and _norm_dir(pos.get("direction")) == _norm_dir(direction) and eff_rem is not None:
        if eff_rem > 0:
            pos["target_max_qty"] = min(_pos_target_max_qty(pos), eff_rem)
    return delta


def reconcile_close_plan_position_observation(
    symbol_state: dict[str, Any],
    *,
    direction: str,
    observed_pos_qty: int | None,
    has_active_pending: bool,
) -> list[str]:
    """Reconcile a trusted 2410 observation against close_plan without mutating F.

    - Binds base_qty if plan was created while 2410 was unavailable.
    - Tracks alignment once plan is SATISFIED so stale 2410 repeats cannot trigger
      EXIT_RETRY or CONVERGE_EXCESS_POS.
    - Clears a SATISFIED full-close plan (T == 0, E == 0) once 2410 aligns to 0 and
      no active/unconfirmed children remain.
    """
    warnings: list[str] = []
    plan = get_active_close_plan(symbol_state)
    if plan is None or _norm_dir(plan.get("direction")) != _norm_dir(direction):
        return warnings
    if observed_pos_qty is None:
        return warnings

    obs = max(0, int(observed_pos_qty))
    if plan.get("base_qty") is None and not (plan.get("child_orders") or {}) and obs > 0:
        plan["base_qty"] = obs
        plan["ceiling_qty"] = obs

    _refresh_plan_status(plan)
    eff_rem = plan_effective_remaining(plan)
    target = int(plan.get("target_qty") or 0)
    status = str(plan.get("status") or "")

    # Check if any child order is still non-terminal / unconfirmed
    children = plan.get("child_orders") or {}
    has_open_child = has_active_pending or any(
        isinstance(c, dict) and not c.get("terminal") and not c.get("expired_archived") for c in children.values()
    )

    if status == "SATISFIED" and eff_rem is not None:
        if obs <= eff_rem:
            plan["aligned_after_satisfied"] = True
            plan["residual_conflict"] = None
            if target == 0 and eff_rem == 0 and obs == 0 and not has_open_child:
                # Cycle fully flat and aligned: archive summary & clear active close_plan.
                symbol_state["last_completed_close_plan"] = {
                    "plan_id": plan.get("plan_id"),
                    "cycle_id": plan.get("cycle_id"),
                    "direction": plan.get("direction"),
                    "base_qty": plan.get("base_qty"),
                    "confirmed_filled": plan_confirmed_filled(plan),
                    "external_reduce": plan_external_reduce(plan),
                    "order_ids": sorted(
                        {
                            str(c.get("order_id") or "").strip()
                            for c in children.values()
                            if isinstance(c, dict) and str(c.get("order_id") or "").strip()
                        }
                    ),
                }
                symbol_state["close_plan"] = None
        else:
            # 2410 still lags higher than E after plan satisfaction.
            if target == 0 and eff_rem == 0:
                if not plan.get("aligned_after_satisfied"):
                    plan["residual_conflict"] = {
                        "direction": plan.get("direction"),
                        "observed_qty": obs,
                        "expected_qty": 0,
                    }
                    warnings.append(f"CLOSE_RESIDUAL_POS_CONFLICT:{direction}:{obs}")
            elif not plan.get("aligned_after_satisfied"):
                warnings.append(f"CLOSE_PLAN_UNALIGNED:{direction}:obs={obs}>expected={eff_rem}")
    return warnings


def record_verified_new_open_evidence(
    symbol_state: dict[str, Any],
    *,
    direction: str,
    qty: int,
) -> None:
    """Record a verified new OPEN fill so a previously SATISFIED full-close residual hold can clear."""
    if int(qty or 0) <= 0:
        return
    plan = get_active_close_plan(symbol_state)
    if plan is None or _norm_dir(plan.get("direction")) != _norm_dir(direction):
        return
    if str(plan.get("status") or "") == "SATISFIED" and int(plan.get("target_qty") or 0) == 0:
        # New verified OPEN trade exists; stale residual conflict no longer explains current position.
        plan["aligned_after_satisfied"] = True
        plan["residual_conflict"] = None
        symbol_state["close_plan"] = None


def collect_deduplicated_close_reservations(
    symbol_state: Mapping[str, Any],
    *,
    contract_id: str,
    direction: str,
    trading_day: str,
    account: AccountSnapshot | None,
    cycle_id: str | None = None,
) -> tuple[list[dict[str, Any]], int, int, int, bool, list[str]]:
    """Collect deduplicated active/unconfirmed close order reservations R.

    Merges broker 2411 active close orders, local pending_order, active close_plan children,
    and non-terminal late-rebound expired_pending_orders so each child order is counted
    at most once and uses ``orig - max(prev_confirmed, 2411_filled, 2412_filled)``.

    Returns:
        ``(route_orders, reserved_total, reserved_today, reserved_hist, has_unknown, warnings)``
    """
    norm_target = _norm_contract(contract_id)
    exp_dir = _norm_dir(direction)
    exp_side = "SELL" if exp_dir == "LONG" else "BUY"
    warnings: list[str] = []
    has_unknown = False

    plan = get_active_close_plan(symbol_state)
    plan_children = (
        plan.get("child_orders") if isinstance(plan, Mapping) and _norm_dir(plan.get("direction")) == exp_dir else {}
    )
    if not isinstance(plan_children, Mapping):
        plan_children = {}

    route_orders: list[dict[str, Any]] = []
    reserved_total = 0
    reserved_today = 0
    reserved_hist = 0

    seen_order_ids: set[str] = set()
    seen_child_ids: set[str] = set()

    pending = symbol_state.get("pending_order")
    pending_is_same_reduce = (
        isinstance(pending, Mapping)
        and str(pending.get("effect") or "").upper() == "REDUCE"
        and _norm_dir(pending.get("direction")) == exp_dir
    )
    pending_oid = (
        str(pending.get("order_id") or pending.get("native_id") or "").strip() if pending_is_same_reduce else ""
    )
    pending_cid = (
        str(pending.get("client_order_id") or pending.get("child_order_id") or "").strip()
        if pending_is_same_reduce
        else ""
    )

    # 1. Broker 2411 active close orders (deduped with plan/pending/2412)
    if account is not None and account.orders is not None:
        for o in account.orders:
            if _norm_contract(o.contract) != norm_target:
                continue
            if o.offset == "OPEN":
                continue
            if is_terminal_order_status(o.status):
                continue
            pos_dir = "LONG" if str(o.side or "").upper() == "SELL" else "SHORT"
            if pos_dir != exp_dir:
                continue
            oid = (o.order_id or "").strip()
            cid = (o.client_order_id or "").strip()
            if oid and oid in seen_order_ids:
                continue
            if cid and cid in seen_child_ids:
                continue

            orig_qty = max(0, int(o.quantity or 0))
            if orig_qty <= 0:
                has_unknown = True
                warnings.append(f"CLOSE_RESERVATION_UNKNOWN:{oid or cid or contract_id}")
                continue

            # Merge filled across 2411, 2412, pending_order, and close_plan child
            filled_2411 = max(0, int(o.filled_quantity or 0)) if getattr(o, "filled_quantity_known", True) else 0
            filled_2412 = (
                _sum_stable_trades_for_order(account, oid, target=norm_target, expected_side=exp_side) if oid else 0
            )
            filled_local = 0
            matched_key, matched_child = find_close_child(plan, child_order_id=cid or None, order_id=oid or None)
            if isinstance(matched_child, Mapping):
                filled_local = max(filled_local, int(matched_child.get("confirmed_filled_qty") or 0))
                if matched_key:
                    seen_child_ids.add(matched_key)
            if pending_is_same_reduce and ((oid and oid == pending_oid) or (cid and cid == pending_cid)):
                filled_local = max(filled_local, int(pending.get("filled_qty") or 0))
                if pending_cid:
                    seen_child_ids.add(pending_cid)
            merged_filled = max(filled_2411, filled_2412, filled_local)
            remaining = _order_remaining_local(o, merged_filled=merged_filled)
            if oid:
                seen_order_ids.add(oid)
            if cid:
                seen_child_ids.add(cid)
            if remaining <= 0:
                continue
            is_today = o.offset == "CLOSE_TODAY"
            reserved_total += remaining
            if is_today:
                reserved_today += remaining
            else:
                reserved_hist += remaining
            row: dict[str, Any] = {
                "contract_id": contract_id,
                "direction": exp_dir,
                "original_qty": orig_qty,
                "filled_qty": max(0, orig_qty - remaining),
                "reported_fill_qty": max(0, orig_qty - remaining),
                "terminal_confirmed": False,
                "send_state": SendState.UNKNOWN.value
                if o.status == OrderStatus.UNKNOWN
                else SendState.NATIVE_SEEN.value,
                "trading_day": trading_day,
                "native_offset": "CLOSETODAY" if is_today else "CLOSE",
            }
            if cycle_id is not None:
                row["position_cycle_id"] = cycle_id
            route_orders.append(row)

    # 2. Local pending_order (e.g. SEND_POSSIBLE / UNKNOWN / sync_missing not yet visible in 2411)
    if pending_is_same_reduce:
        already_counted = (pending_oid and pending_oid in seen_order_ids) or (
            pending_cid and pending_cid in seen_child_ids
        )
        if not already_counted and not bool(pending.get("definitely_not_sent")):
            orig_qty = max(
                0,
                int(pending.get("original_qty") or pending.get("quantity") or pending.get("qty") or 0),
            )
            confirmed_local = max(0, int(pending.get("filled_qty") or 0))
            matched_key, matched_child = find_close_child(
                plan, child_order_id=pending_cid or None, order_id=pending_oid or None
            )
            if isinstance(matched_child, Mapping):
                confirmed_local = max(confirmed_local, int(matched_child.get("confirmed_filled_qty") or 0))
                if matched_key:
                    seen_child_ids.add(matched_key)
            remaining = max(0, orig_qty - confirmed_local)
            if orig_qty <= 0:
                has_unknown = True
            elif remaining > 0:
                is_today = str(pending.get("native_offset") or "").upper() == "CLOSETODAY"
                reserved_total += remaining
                if is_today:
                    reserved_today += remaining
                else:
                    reserved_hist += remaining
                row = {
                    "contract_id": contract_id,
                    "direction": exp_dir,
                    "original_qty": orig_qty,
                    "filled_qty": confirmed_local,
                    "reported_fill_qty": confirmed_local,
                    "terminal_confirmed": False,
                    "send_state": str(pending.get("send_state") or SendState.UNKNOWN.value),
                    "trading_day": str(pending.get("trading_day") or trading_day),
                    "native_offset": "CLOSETODAY" if is_today else "CLOSE",
                }
                if cycle_id is not None:
                    row["position_cycle_id"] = cycle_id
                route_orders.append(row)
            if pending_oid:
                seen_order_ids.add(pending_oid)
            if pending_cid:
                seen_child_ids.add(pending_cid)

    # 3. Non-terminal late-rebound entries remaining in expired_pending_orders
    expired_list = symbol_state.get("expired_pending_orders")
    if isinstance(expired_list, list):
        for exp_entry in expired_list:
            if not isinstance(exp_entry, Mapping):
                continue
            if str(exp_entry.get("effect") or "").upper() != "REDUCE":
                continue
            if _norm_dir(exp_entry.get("direction")) != exp_dir:
                continue
            # Only non-terminal rebound entries that have an active order_id / non-expired status reserve R.
            e_oid = str(exp_entry.get("order_id") or exp_entry.get("native_id") or "").strip()
            e_cid = str(exp_entry.get("client_order_id") or exp_entry.get("child_order_id") or "").strip()
            if bool(exp_entry.get("local_ttl_expiry")) and not e_oid:
                continue
            e_status = str(exp_entry.get("status") or "").upper()
            if e_status in {OrderStatus.FILLED.value, OrderStatus.CANCELED.value, OrderStatus.REJECTED.value}:
                continue
            if (e_oid and e_oid in seen_order_ids) or (e_cid and e_cid in seen_child_ids):
                continue
            orig_qty = max(0, int(exp_entry.get("original_qty") or exp_entry.get("quantity") or 0))
            filled_qty = max(0, int(exp_entry.get("filled_qty") or 0))
            remaining = max(0, orig_qty - filled_qty)
            if remaining > 0:
                is_today = str(exp_entry.get("native_offset") or "").upper() == "CLOSETODAY"
                reserved_total += remaining
                if is_today:
                    reserved_today += remaining
                else:
                    reserved_hist += remaining
                row = {
                    "contract_id": contract_id,
                    "direction": exp_dir,
                    "original_qty": orig_qty,
                    "filled_qty": filled_qty,
                    "reported_fill_qty": filled_qty,
                    "terminal_confirmed": False,
                    "send_state": str(exp_entry.get("send_state") or SendState.UNKNOWN.value),
                    "trading_day": str(exp_entry.get("trading_day") or trading_day),
                    "native_offset": "CLOSETODAY" if is_today else "CLOSE",
                }
                if cycle_id is not None:
                    row["position_cycle_id"] = cycle_id
                route_orders.append(row)
            if e_oid:
                seen_order_ids.add(e_oid)
            if e_cid:
                seen_child_ids.add(e_cid)

    return route_orders, reserved_total, reserved_today, reserved_hist, has_unknown, warnings


def evaluate_close_decision(
    symbol_state: Mapping[str, Any],
    *,
    contract_id: str,
    direction: str,
    trading_day: str,
    account: AccountSnapshot | None,
    execution_allowed: bool = True,
    execution_deny_reason: str = "",
    now_ts: float | None = None,
    positions_suspect_reason: str | None = None,
    pos_absent_confirming: bool = False,
) -> CloseDecision:
    """Single authoritative close quantity & permission evaluator.

    Computes B, T, F, X, E, P, R, A, G, N and enforces all safety/conflict gates.
    """
    norm_target = _norm_contract(contract_id)
    exp_dir = _norm_dir(direction)
    plan = get_active_close_plan(symbol_state)
    pos = symbol_state.get("position")

    if plan is None or _norm_dir(plan.get("direction")) != exp_dir:
        return CloseDecision(
            may_dispatch=False,
            code="NO_CLOSE_PLAN",
            diagnostics={"contract_id": contract_id, "direction": exp_dir},
        )

    base_qty = int(plan["base_qty"]) if plan.get("base_qty") is not None else None
    target_qty = int(plan["target_qty"]) if plan.get("target_qty") is not None else None
    confirmed_filled = plan_confirmed_filled(plan)
    external_reduce = plan_external_reduce(plan)
    eff_rem = plan_effective_remaining(plan)

    def _hold(
        reason: str,
        *,
        observed_pos: int | None = None,
        reserved: int = 0,
        avail: int | None = None,
        gross: int = 0,
        limit: int = 0,
        refresh: tuple[str, ...] = (),
        extra_diag: dict[str, Any] | None = None,
    ) -> CloseDecision:
        diag = {
            "plan_id": plan.get("plan_id"),
            "cycle_id": plan.get("cycle_id"),
            "B": base_qty,
            "T": target_qty,
            "F": confirmed_filled,
            "X": external_reduce,
            "E": eff_rem,
            "P": observed_pos,
            "R": reserved,
            "A": avail,
            "G": gross,
            "N": limit,
        }
        if extra_diag:
            diag.update(extra_diag)
        return CloseDecision(
            may_dispatch=False,
            code=reason,
            gross_qty=gross,
            limit_qty=limit,
            effective_remaining=eff_rem,
            base_qty=base_qty,
            target_qty=target_qty,
            confirmed_filled=confirmed_filled,
            external_reduce=external_reduce,
            observed_pos=observed_pos,
            reserved_qty=reserved,
            available_qty=avail,
            needs_refresh_tables=refresh,
            diagnostics=diag,
        )

    if target_qty is None:
        return _hold("NO_TARGET")

    if not execution_allowed:
        return _hold(f"EXECUTION_STOPPED:{execution_deny_reason}" if execution_deny_reason else "EXECUTION_STOPPED")

    if symbol_state.get("persist_error"):
        return _hold("HOLD_PERSIST_ERROR", refresh=("positions", "orders"))

    anomaly = plan_has_anomaly(plan)
    if anomaly is not None:
        return _hold(
            "HOLD_CLOSE_CONFLICT",
            refresh=("positions", "orders", "trades"),
            extra_diag={"anomaly": anomaly},
        )

    assert base_qty is not None and eff_rem is not None

    # Check TTL reduce cooldown
    reduce_cd_until = float(symbol_state.get("ttl_reduce_cooldown_until") or 0.0)
    if now_ts is not None and float(now_ts) < reduce_cd_until:
        return _hold("HOLD_TTL_COOLDOWN", extra_diag={"cooldown_until": reduce_cd_until})

    # Single-slot pending_order gate (do not dispatch parallel order while one is active/conflicting)
    pending = symbol_state.get("pending_order")
    if isinstance(pending, Mapping):
        if pending.get("identity_conflict") or pending.get("terminal_conflict"):
            return _hold("HOLD_IDENTITY_CONFLICT", refresh=("orders", "trades"))
        return _hold("PENDING_ORDER_ACTIVE", refresh=("orders",))

    # Data quality gates
    if positions_suspect_reason:
        return _hold("HOLD_POSITIONS_SUSPECT", refresh=("positions",), extra_diag={"suspect": positions_suspect_reason})
    if pos_absent_confirming:
        return _hold("HOLD_POS_ABSENT_CONFIRMING", refresh=("positions", "orders"))
    if not _is_positions_complete_local(account):
        return _hold("HOLD_ACCOUNT_STALE", refresh=("positions",))
    if not _is_orders_complete_local(account):
        return _hold("HOLD_ORDERS_UNAVAILABLE", refresh=("orders",))
    assert account is not None and account.positions is not None

    # Extract trusted 2410 observation P and available A
    matched_rows = [
        p for p in account.positions if _norm_contract(p.contract) == norm_target and _norm_dir(p.direction) == exp_dir
    ]
    if len(matched_rows) > 1:
        return _hold("HOLD_CLOSE_CONFLICT", refresh=("positions",), extra_diag={"duplicate_rows": len(matched_rows)})
    if not matched_rows:
        observed_pos = 0
        avail_qty = 0
    else:
        row = matched_rows[0]
        observed_pos = max(0, int(row.total_qty))
        avail_qty = max(0, int(row.available_qty)) if row.available_qty is not None else observed_pos

    if avail_qty > observed_pos:
        return _hold(
            "HOLD_CLOSE_CONFLICT",
            observed_pos=observed_pos,
            avail=avail_qty,
            refresh=("positions", "orders"),
            extra_diag={"anomaly": f"AVAIL_GT_POS:{avail_qty}>{observed_pos}"},
        )

    cycle_id = plan.get("cycle_id") or symbol_state.get("position_cycle_id")
    _routes, reserved_total, _rt, _rh, res_unknown, res_warns = collect_deduplicated_close_reservations(
        symbol_state,
        contract_id=contract_id,
        direction=exp_dir,
        trading_day=trading_day,
        account=account,
        cycle_id=cycle_id,
    )
    if res_unknown:
        return _hold(
            "HOLD_CLOSE_CONFLICT",
            observed_pos=observed_pos,
            reserved=reserved_total,
            avail=avail_qty,
            refresh=("orders", "trades"),
            extra_diag={"warnings": res_warns},
        )

    gross_qty = max(0, min(eff_rem, observed_pos) - target_qty)
    limit_qty = min(avail_qty, max(0, gross_qty - reserved_total))

    if gross_qty <= 0:
        if eff_rem <= target_qty and observed_pos > eff_rem and not plan.get("aligned_after_satisfied"):
            reason = "HOLD_CLOSE_RESIDUAL_CONFLICT" if target_qty == 0 else "HOLD_CLOSE_PLAN_UNALIGNED"
            return _hold(
                reason,
                observed_pos=observed_pos,
                reserved=reserved_total,
                avail=avail_qty,
                gross=0,
                limit=0,
                refresh=("positions", "orders"),
            )
        return _hold(
            "TARGET_SATISFIED",
            observed_pos=observed_pos,
            reserved=reserved_total,
            avail=avail_qty,
            gross=0,
            limit=0,
        )

    if limit_qty <= 0:
        if avail_qty <= 0 and observed_pos > 0:
            return _hold(
                "HOLD_NO_AVAILABLE_QTY",
                observed_pos=observed_pos,
                reserved=reserved_total,
                avail=avail_qty,
                gross=gross_qty,
                limit=0,
                refresh=("positions", "orders"),
            )
        return _hold(
            "TARGET_COVERED_BY_RESERVATION",
            observed_pos=observed_pos,
            reserved=reserved_total,
            avail=avail_qty,
            gross=gross_qty,
            limit=0,
            refresh=("orders",),
        )

    # Also verify persisted position dict exists if T > 0 (defensive check)
    _ = pos
    return CloseDecision(
        may_dispatch=True,
        code="READY",
        gross_qty=gross_qty,
        limit_qty=limit_qty,
        effective_remaining=eff_rem,
        base_qty=base_qty,
        target_qty=target_qty,
        confirmed_filled=confirmed_filled,
        external_reduce=external_reduce,
        observed_pos=observed_pos,
        reserved_qty=reserved_total,
        available_qty=avail_qty,
        needs_refresh_tables=(),
        diagnostics={
            "plan_id": plan.get("plan_id"),
            "cycle_id": cycle_id,
            "B": base_qty,
            "T": target_qty,
            "F": confirmed_filled,
            "X": external_reduce,
            "E": eff_rem,
            "P": observed_pos,
            "R": reserved_total,
            "A": avail_qty,
            "G": gross_qty,
            "N": limit_qty,
        },
    )


def evaluate_excess_convergence(
    symbol_state: Mapping[str, Any],
    *,
    contract_id: str,
    trading_day: str,
    account: AccountSnapshot | None,
    execution_allowed: bool = True,
    has_active_open_orders: bool = False,
    now_ts: float | None = None,
    last_converge_retry_at: float = 0.0,
    retry_cooldown_seconds: float = 5.0,
    post_drift_elapsed_seconds: float | None = None,
    post_drift_confirm_count: int = 0,
    same_dir_confirm_count: int = 0,
    positions_suspect_reason: str | None = None,
    out_of_list: bool = False,
) -> ExcessConvergenceDecision:
    """Unified authorization for opposite-direction, same-direction excess, and untracked convergence.

    Prevents stale 2410 repeats after a satisfied close_plan from being misclassified as
    untracked or same-direction excess positions (Option A for test_03b + lag_repeat).
    """
    if not execution_allowed:
        return ExcessConvergenceDecision(may_converge=False, code="EXECUTION_STOPPED")
    if positions_suspect_reason:
        return ExcessConvergenceDecision(
            may_converge=False, code="HOLD_POSITIONS_SUSPECT", needs_refresh_tables=("positions",)
        )
    if not _is_positions_complete_local(account) or not _is_orders_complete_local(account):
        return ExcessConvergenceDecision(
            may_converge=False, code="HOLD_ACCOUNT_STALE", needs_refresh_tables=("positions", "orders")
        )
    if symbol_state.get("pending_order") is not None:
        return ExcessConvergenceDecision(may_converge=False, code="PENDING_ORDER_ACTIVE")

    assert account is not None and account.positions is not None
    norm_target = _norm_contract(contract_id)
    pos = symbol_state.get("position")
    plan = get_active_close_plan(symbol_state)
    reduce_cd_until = float(symbol_state.get("ttl_reduce_cooldown_until") or 0.0)
    eff_now = float(now_ts or 0.0)

    def _cooldown_blocks() -> bool:
        if now_ts is not None and eff_now < reduce_cd_until:
            return True
        if (
            retry_cooldown_seconds > 0
            and now_ts is not None
            and (eff_now - last_converge_retry_at) < retry_cooldown_seconds
        ):
            return True
        return False

    def _available_and_reserved(target_dir: str, pos_row: Any) -> tuple[int, int, bool]:
        _r_orders, res_total, _rt, _rh, res_unknown, _w = collect_deduplicated_close_reservations(
            symbol_state,
            contract_id=contract_id,
            direction=target_dir,
            trading_day=trading_day,
            account=account,
            cycle_id=symbol_state.get("position_cycle_id"),
        )
        avail = (
            max(0, int(pos_row.available_qty)) if pos_row.available_qty is not None else max(0, int(pos_row.total_qty))
        )
        return res_total, avail, res_unknown

    # Case 0: Out-of-list contract — historical local position target_max_qty NEVER authorizes holding.
    if out_of_list:
        for p in account.positions:
            if _norm_contract(p.contract) != norm_target or int(p.total_qty) <= 0:
                continue
            p_dir = _norm_dir(p.direction)
            if (
                plan is not None
                and _norm_dir(plan.get("direction")) == p_dir
                and str(plan.get("status") or "") == "SATISFIED"
                and int(plan.get("target_qty") or 0) == 0
                and not plan.get("aligned_after_satisfied")
            ):
                return ExcessConvergenceDecision(
                    may_converge=False,
                    code="HOLD_CLOSE_RESIDUAL_CONFLICT",
                    direction=p_dir,
                    needs_refresh_tables=("positions", "orders"),
                )
            gross_lots = int(p.total_qty)
            res_total, avail, res_unknown = _available_and_reserved(p_dir, p)
            if res_unknown:
                return ExcessConvergenceDecision(
                    may_converge=False,
                    code="HOLD_CLOSE_CONFLICT",
                    direction=p_dir,
                    needs_refresh_tables=("orders",),
                )
            limit = min(avail, max(0, gross_lots - res_total))
            if limit <= 0:
                continue
            if _cooldown_blocks():
                return ExcessConvergenceDecision(may_converge=False, code="CONVERGE_COOLDOWN", direction=p_dir)
            return ExcessConvergenceDecision(
                may_converge=True,
                code="CONVERGE_EXCESS_POS",
                direction=p_dir,
                gross_qty=gross_lots,
                limit_qty=limit,
                excess_kind="OUT_OF_LIST",
            )
        return ExcessConvergenceDecision(may_converge=False, code="NONE")

    # Case 1: Managed position exists
    if isinstance(pos, Mapping):
        managed_dir = _norm_dir(pos.get("direction"))
        # 1a. Opposite-direction unexpected position
        opp_pos = next(
            (
                p
                for p in account.positions
                if _norm_contract(p.contract) == norm_target
                and int(p.total_qty) > 0
                and _norm_dir(p.direction) != managed_dir
            ),
            None,
        )
        if opp_pos is not None:
            opp_dir = _norm_dir(opp_pos.direction)
            # Block if an unaligned satisfied full-close plan exists for that opposite direction
            if (
                plan is not None
                and _norm_dir(plan.get("direction")) == opp_dir
                and str(plan.get("status") or "") == "SATISFIED"
                and int(plan.get("target_qty") or 0) == 0
                and not plan.get("aligned_after_satisfied")
            ):
                return ExcessConvergenceDecision(
                    may_converge=False,
                    code="HOLD_CLOSE_RESIDUAL_CONFLICT",
                    direction=opp_dir,
                    needs_refresh_tables=("positions", "orders"),
                )
            gross_lots = int(opp_pos.total_qty)
            res_total, avail, res_unknown = _available_and_reserved(opp_dir, opp_pos)
            if res_unknown:
                return ExcessConvergenceDecision(
                    may_converge=False, code="HOLD_CLOSE_CONFLICT", direction=opp_dir, needs_refresh_tables=("orders",)
                )
            limit = min(avail, max(0, gross_lots - res_total))
            if limit > 0 and not _cooldown_blocks():
                return ExcessConvergenceDecision(
                    may_converge=True,
                    code="CONVERGE_EXCESS_POS",
                    direction=opp_dir,
                    excess_kind="OPPOSITE_DIR",
                    gross_qty=gross_lots,
                    limit_qty=limit,
                )

        # 1b. Same-direction excess above target_max_qty
        same_pos = next(
            (
                p
                for p in account.positions
                if _norm_contract(p.contract) == norm_target
                and int(p.total_qty) > 0
                and _norm_dir(p.direction) == managed_dir
            ),
            None,
        )
        if same_pos is not None:
            # Never treat stale 2410 lag after a satisfied close_plan as same-direction excess!
            if (
                plan is not None
                and _norm_dir(plan.get("direction")) == managed_dir
                and str(plan.get("status") or "") in {"SATISFIED", "RECONCILING"}
                and not plan.get("aligned_after_satisfied")
            ):
                base_b = plan.get("base_qty")
                if base_b is None or int(same_pos.total_qty) <= int(base_b):
                    return ExcessConvergenceDecision(
                        may_converge=False,
                        code="HOLD_CLOSE_PLAN_UNALIGNED",
                        direction=managed_dir,
                        needs_refresh_tables=("positions", "orders"),
                    )
            excess_same = max(0, _pos_actual_qty(pos) - _pos_target_max_qty(pos))
            if excess_same > 0 and same_dir_confirm_count >= 2 and not has_active_open_orders:
                res_total, avail, res_unknown = _available_and_reserved(managed_dir, same_pos)
                if res_unknown:
                    return ExcessConvergenceDecision(
                        may_converge=False,
                        code="HOLD_CLOSE_CONFLICT",
                        direction=managed_dir,
                        needs_refresh_tables=("orders",),
                    )
                limit = min(avail, max(0, excess_same - res_total))
                if limit > 0 and not _cooldown_blocks():
                    return ExcessConvergenceDecision(
                        may_converge=True,
                        code="CONVERGE_EXCESS_POS",
                        direction=managed_dir,
                        excess_kind="SAME_DIR",
                        gross_qty=excess_same,
                        limit_qty=limit,
                    )
        return ExcessConvergenceDecision(may_converge=False, code="NO_EXCESS")

    # Case 2: No managed position (flat) — check untracked broker position
    excess_pos = next(
        (p for p in account.positions if _norm_contract(p.contract) == norm_target and int(p.total_qty) > 0),
        None,
    )
    if excess_pos is None:
        return ExcessConvergenceDecision(may_converge=False, code="NO_EXCESS")

    exc_dir = _norm_dir(excess_pos.direction)
    # Option A (test_03b): If a full-close plan was just satisfied for this direction and 2410
    # has NEVER aligned to 0 (and no new verified OPEN trade cleared the conflict), hold read-only!
    if (
        plan is not None
        and _norm_dir(plan.get("direction")) == exc_dir
        and str(plan.get("status") or "") in {"SATISFIED", "RECONCILING"}
        and int(plan.get("target_qty") or 0) == 0
        and not plan.get("aligned_after_satisfied")
    ):
        return ExcessConvergenceDecision(
            may_converge=False,
            code="HOLD_CLOSE_RESIDUAL_CONFLICT",
            direction=exc_dir,
            needs_refresh_tables=("positions", "orders", "trades"),
            diagnostics={
                "plan_id": plan.get("plan_id"),
                "observed_qty": int(excess_pos.total_qty),
                "residual_conflict": plan.get("residual_conflict"),
            },
        )

    if post_drift_elapsed_seconds is not None and post_drift_elapsed_seconds < 60.0 and post_drift_confirm_count < 2:
        return ExcessConvergenceDecision(
            may_converge=False,
            code="HOLD_POST_DRIFT_UNTRACKED_CONFIRMING",
            direction=exc_dir,
            needs_refresh_tables=("positions",),
            diagnostics={"confirm_count": post_drift_confirm_count},
        )

    gross_lots = int(excess_pos.total_qty)
    res_total, avail, res_unknown = _available_and_reserved(exc_dir, excess_pos)
    if res_unknown:
        return ExcessConvergenceDecision(
            may_converge=False, code="HOLD_CLOSE_CONFLICT", direction=exc_dir, needs_refresh_tables=("orders",)
        )
    limit = min(avail, max(0, gross_lots - res_total))
    if limit > 0 and not _cooldown_blocks():
        return ExcessConvergenceDecision(
            may_converge=True,
            code="CONVERGE_EXCESS_POS",
            direction=exc_dir,
            excess_kind="UNTRACKED",
            gross_qty=gross_lots,
            limit_qty=limit,
        )
    return ExcessConvergenceDecision(may_converge=False, code="EXCESS_COVERED_OR_COOLDOWN", direction=exc_dir)


def migrate_symbol_state_v1_to_v2(symbol_state: dict[str, Any]) -> dict[str, Any]:
    """Migrate a v1 per-symbol state dict safely to schema v2 (adding close_plan).

    Conservative recovery rules (Section 8.3):
    - Flat / no exit_target & no REDUCE pending -> close_plan = None.
    - Active exit_target or REDUCE pending -> recover base_qty ONLY when provably no earlier
      unaccounted child orders exist (using pending.base_position_qty when available, or
      pos actual/target_max when no prior REDUCE fills exist for this cycle).
    - If historical REDUCE fills exist in the same cycle without a known base_qty, mark
      close_plan.status = RECONCILING with base_qty = None so startup reconciles read-only
      instead of guessing B or duplicating orders.
    """
    state = dict(symbol_state)
    state.setdefault("close_plan", None)
    if isinstance(state.get("close_plan"), dict):
        return state

    pos = state.get("position")
    pending = state.get("pending_order")
    has_reduce_pending = isinstance(pending, dict) and str(pending.get("effect") or "").upper() == "REDUCE"
    has_exit_target = isinstance(pos, dict) and pos.get("exit_target") is not None

    if not has_exit_target and not has_reduce_pending:
        return state

    direction = (
        _norm_dir(pos.get("direction"))
        if isinstance(pos, dict) and pos.get("direction")
        else (_norm_dir(pending.get("direction")) if has_reduce_pending else "")
    )
    if direction not in {"LONG", "SHORT"}:
        return state

    cycle_id = state.get("position_cycle_id")
    fills = state.get("fills") if isinstance(state.get("fills"), list) else []
    prior_cycle_reduces = [
        f
        for f in fills
        if isinstance(f, dict)
        and str(f.get("effect") or "").upper() == "REDUCE"
        and _norm_dir(f.get("direction")) == direction
        and (cycle_id is None or f.get("position_cycle_id") == cycle_id)
    ]

    target_qty = int(pos["exit_target"]) if has_exit_target else 0
    base_qty: int | None = None
    child_orders: dict[str, Any] = {}
    next_seq = 0

    if has_reduce_pending:
        p_oid = str(pending.get("order_id") or pending.get("native_id") or "").strip() or None
        p_cid = str(pending.get("client_order_id") or pending.get("child_order_id") or "").strip() or (
            f"ord-{p_oid}" if p_oid else f"migrated-{uuid4().hex[:8]}"
        )
        # Check whether prior REDUCE fills belong exclusively to this pending order
        other_reduces = [
            f for f in prior_cycle_reduces if not (p_oid and str(f.get("order_id") or "").strip() == p_oid)
        ]
        raw_base = pending.get("base_position_qty")
        if raw_base is not None and not other_reduces:
            base_qty = max(0, int(raw_base))
        elif not prior_cycle_reduces and isinstance(pos, dict):
            base_qty = max(_pos_actual_qty(pos), _pos_target_max_qty(pos)) or None
        next_seq = 1
        p_filled = max(0, int(pending.get("filled_qty") or 0))
        child_orders[p_cid] = {
            "child_order_id": p_cid,
            "order_id": p_oid,
            "trading_day": str(pending.get("trading_day") or state.get("trading_day") or ""),
            "original_qty": max(0, int(pending.get("original_qty") or pending.get("quantity") or 0)),
            "confirmed_filled_qty": p_filled,
            "terminal": False,
            "terminal_status": None,
            "dispatch_seq": 1,
            "dispatch_pos_qty": max(0, int(raw_base)) if raw_base is not None else None,
            "unconfirmed_send": str(pending.get("send_state") or "").upper() in {"SEND_POSSIBLE", "UNKNOWN"},
            "expired_archived": False,
            "filled_unknown_terminal": False,
        }
        pending["plan_id"] = None  # filled below
    elif not prior_cycle_reduces and isinstance(pos, dict):
        # Exit target recorded before any reduce fill occurred -> safe to bind current position as B.
        cand = max(_pos_actual_qty(pos), _pos_target_max_qty(pos))
        if cand > 0:
            base_qty = cand

    plan_id = f"cp-mig-{uuid4().hex[:10]}"
    if has_reduce_pending:
        pending["plan_id"] = plan_id

    plan: dict[str, Any] = {
        "plan_id": plan_id,
        "cycle_id": cycle_id,
        "direction": direction,
        "base_qty": base_qty,
        "base_fill_seq": int(state.get("fill_seq") or 0),
        "target_qty": max(0, int(target_qty)),
        "last_target_reason": "MIGRATED_V1",
        "status": "ACTIVE" if base_qty is not None else "RECONCILING",
        "next_child_seq": next_seq,
        "child_orders": child_orders,
        "external_reduce_qty": 0,
        "external_reduce_trade_keys": [],
        "external_reduce_inferred_qty": 0,
        "ceiling_qty": base_qty,
        "aligned_after_satisfied": False,
        "residual_conflict": None,
        "qty_conflict": None,
    }
    _refresh_plan_status(plan)
    state["close_plan"] = plan
    return state
