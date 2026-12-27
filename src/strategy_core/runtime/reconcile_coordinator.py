"""Pure reconciliation & auto-recovery planner for pending orders.

Centralizes when the runtime must escalate from lightweight 2410/2411 polling to
WH6 2411 ``ALL`` scope verification, 2412 trades lookup, or stuck-cancel recovery
probes — without importing Qt or Win32 and without holding UI locks.
"""

from __future__ import annotations

from dataclasses import dataclass
import time
from typing import Any, Collection, Mapping

from contracts import AccountSnapshot, Order, is_terminal_order_status
from strategy_core.execution.order_risk import (
    CANCEL_RECOVERY_PROBE_INTERVAL_SECONDS,
    MAX_CANCEL_ATTEMPTS,
)
from strategy_core.execution.types import CancelStatus, SendState
from strategy_core.state.reconcile import is_trades_complete

CANCEL_SEND_POSSIBLE_RECHECK_SECONDS = CANCEL_RECOVERY_PROBE_INTERVAL_SECONDS
PENDING_TRADES_LOOKUP_WAIT_SECONDS = 3.0


def is_pending_uncertain(pending: Any) -> bool:
    """Return True when a pending_order record is in an uncertain send or cancel state."""
    if not isinstance(pending, Mapping):
        return False
    if str(pending.get("status") or "").upper() == "UNKNOWN":
        return True
    if str(pending.get("send_state") or "").upper() in {SendState.SEND_POSSIBLE.value, SendState.UNKNOWN.value}:
        return True
    return str(pending.get("cancel_status") or "").upper() in {
        CancelStatus.SEND_POSSIBLE.value,
        CancelStatus.UNKNOWN.value,
    }


def is_order_cancelable(order: Order | None) -> bool:
    """Return True unless broker explicitly reports zero cancelable quantity for an active order."""
    if order is None:
        return True
    cancelable = getattr(order, "cancelable_quantity", None)
    if cancelable is None:
        return True
    try:
        return int(cancelable) > 0
    except (TypeError, ValueError):
        return True


@dataclass(frozen=True)
class ReconcilePlan:
    """Pure decision object telling Runner/Bridge which recovery reads are required now."""

    need_orders_all_scope: bool = False
    need_trades_sync: bool = False
    urgent: bool = False
    reason_tags: tuple[str, ...] = ()
    contracts_to_reconcile: tuple[str, ...] = ()
    contracts_needing_cancel_probe: tuple[str, ...] = ()


def should_fetch_trades_for_startup(
    state_by_symbol: Mapping[str, Any],
    *,
    configured_contracts: Collection[str] | None = None,
) -> bool:
    """Return True when any configured symbol has not yet completed startup trade verification."""
    allowed = {c.strip().upper() for c in configured_contracts} if configured_contracts is not None else None
    for cid, st in state_by_symbol.items():
        if allowed is not None and str(cid).strip().upper() not in allowed:
            continue
        if isinstance(st, Mapping) and st.get("startup_inferred_source") not in {"trades", "live_roll", "live_ledger"}:
            return True
    return False


def plan_reconciliation(
    state_by_symbol: Mapping[str, Any],
    *,
    snapshot: AccountSnapshot | None = None,
    now_ts: float | None = None,
    include_startup_trades: bool = False,
    configured_contracts: Collection[str] | None = None,
) -> ReconcilePlan:
    """Determine the minimal targeted recovery reads needed for active/pending orders."""
    eff_now = time.time() if now_ts is None else float(now_ts)
    need_all = False
    need_trades = False
    urgent = False
    tags: list[str] = []
    reconcile_cids: list[str] = []
    cancel_probe_cids: list[str] = []

    def _add_tag(tag: str) -> None:
        if tag not in tags:
            tags.append(tag)

    for cid, st in state_by_symbol.items():
        if not isinstance(st, Mapping):
            continue
        pending = st.get("pending_order")
        if isinstance(pending, Mapping):
            reconcile_cids.append(cid)
            oid = str(pending.get("order_id") or pending.get("native_id") or "").strip()
            cancel_st = str(pending.get("cancel_status") or "").upper()
            ord_st = str(pending.get("status") or "").upper()
            sync_missing = bool(pending.get("sync_missing", False))
            raw_sub = pending.get("submitted_at")
            try:
                age_sec = eff_now - float(raw_sub) if raw_sub is not None else 0.0
            except (TypeError, ValueError):
                age_sec = 0.0

            if not oid:
                need_all = True
                urgent = True
                _add_tag("UNNUMBERED_PENDING")
                if age_sec >= PENDING_TRADES_LOOKUP_WAIT_SECONDS:
                    need_trades = True
                    _add_tag("UNNUMBERED_PENDING_TRADES_CHECK")
            elif (
                sync_missing
                or ord_st == "UNKNOWN"
                or cancel_st
                in {
                    CancelStatus.SEND_POSSIBLE.value,
                    CancelStatus.UNKNOWN.value,
                }
            ):
                need_trades = True
                urgent = True
                _add_tag("BOUND_PENDING_TRADES_CHECK")

            try:
                cancel_attempts_val = int(pending.get("cancel_attempts", 0) or 0)
            except (TypeError, ValueError):
                cancel_attempts_val = 0
            if oid and (cancel_st == CancelStatus.SEND_POSSIBLE.value or cancel_attempts_val >= MAX_CANCEL_ATTEMPTS):
                cancel_probe_cids.append(cid)

        try:
            excess_cnt = int(st.get("same_dir_excess_confirm_count") or 0)
        except (TypeError, ValueError):
            excess_cnt = 0
        if excess_cnt > 0:
            need_all = True
            _add_tag("EXCESS_CONFIRM")

    if include_startup_trades and should_fetch_trades_for_startup(
        state_by_symbol, configured_contracts=configured_contracts
    ):
        need_trades = True
        _add_tag("STARTUP_TRADES_CHECK")

    if (
        snapshot is not None
        and not is_trades_complete(snapshot)
        and should_fetch_trades_for_startup(state_by_symbol, configured_contracts=configured_contracts)
    ):
        need_all = True
        _add_tag("STARTUP_ORDERS_FALLBACK")

    return ReconcilePlan(
        need_orders_all_scope=need_all,
        need_trades_sync=need_trades,
        urgent=urgent,
        reason_tags=tuple(tags),
        contracts_to_reconcile=tuple(reconcile_cids),
        contracts_needing_cancel_probe=tuple(cancel_probe_cids),
    )


def evaluate_cancel_recovery(
    pending: dict[str, Any],
    *,
    acct_order: Order | None,
    now_ts: float | None = None,
    max_cancel_attempts: int = MAX_CANCEL_ATTEMPTS,
    send_possible_recheck_seconds: float = CANCEL_SEND_POSSIBLE_RECHECK_SECONDS,
    recovery_probe_interval_seconds: float = CANCEL_RECOVERY_PROBE_INTERVAL_SECONDS,
) -> tuple[bool, str | None]:
    """Recover stuck cancel states when a fresh broker snapshot confirms the order is still ALIVE.

    Never fabricates ``DEFINITELY_NOT_SENT``: a stale ``SEND_POSSIBLE`` cancel on an order still
    confirmed alive and cancelable after ``send_possible_recheck_seconds`` is downgraded only to
    ``CALL_RETURNED`` (still in-flight), enabling safe idempotent retry.
    """
    if acct_order is None or is_terminal_order_status(acct_order.status) or not is_order_cancelable(acct_order):
        return False, None
    eff_now = time.time() if now_ts is None else float(now_ts)
    try:
        last_cancel = float(pending.get("last_cancel_at") or 0.0)
    except (TypeError, ValueError):
        last_cancel = 0.0
    elapsed = eff_now - last_cancel
    cancel_st = str(pending.get("cancel_status") or "").upper()
    try:
        attempts = int(pending.get("cancel_attempts", 0) or 0)
    except (TypeError, ValueError):
        attempts = 0

    if cancel_st == CancelStatus.SEND_POSSIBLE.value and elapsed >= send_possible_recheck_seconds:
        pending["cancel_status"] = CancelStatus.CALL_RETURNED.value
        return True, "CANCEL_SEND_POSSIBLE_RECOVERED"

    if attempts >= max_cancel_attempts and elapsed >= recovery_probe_interval_seconds:
        return True, "CANCEL_RECOVERY_PROBE"

    return False, None
