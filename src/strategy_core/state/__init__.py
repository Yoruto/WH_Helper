"""Strategy state persistence and reconciliation."""

from strategy_core.state.close_plan import (
    CloseDecision,
    ExcessConvergenceDecision,
    collect_deduplicated_close_reservations,
    ensure_or_tighten_close_plan,
    evaluate_close_decision,
    evaluate_excess_convergence,
    get_active_close_plan,
    mark_close_child_expired,
    plan_confirmed_filled,
    plan_effective_remaining,
    plan_has_anomaly,
    plan_matches_position,
    reconcile_close_plan_position_observation,
    record_close_child_progress,
    record_external_reduce,
    record_verified_new_open_evidence,
    register_close_child_order,
    rollback_unsubmitted_close_child,
)
from strategy_core.state.reconcile import (
    apply_order_fill_to_state,
    record_fill_from_order,
    reconcile_symbol_state,
)
from strategy_core.state.startup_inference import (
    apply_startup_trade_inference,
    summarize_today_trades,
)
from strategy_core.state.store import (
    CURRENT_STATE_SCHEMA_VERSION,
    StateStore,
    StateStoreError,
    default_symbol_state,
    migrate_state_payload,
)

__all__ = [
    "CURRENT_STATE_SCHEMA_VERSION",
    "CloseDecision",
    "ExcessConvergenceDecision",
    "StateStore",
    "StateStoreError",
    "apply_order_fill_to_state",
    "apply_startup_trade_inference",
    "collect_deduplicated_close_reservations",
    "default_symbol_state",
    "ensure_or_tighten_close_plan",
    "evaluate_close_decision",
    "evaluate_excess_convergence",
    "get_active_close_plan",
    "mark_close_child_expired",
    "migrate_state_payload",
    "plan_confirmed_filled",
    "plan_effective_remaining",
    "plan_has_anomaly",
    "plan_matches_position",
    "reconcile_close_plan_position_observation",
    "reconcile_symbol_state",
    "record_close_child_progress",
    "record_external_reduce",
    "record_fill_from_order",
    "record_verified_new_open_evidence",
    "register_close_child_order",
    "rollback_unsubmitted_close_child",
    "summarize_today_trades",
]
