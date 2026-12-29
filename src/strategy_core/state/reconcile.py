"""Terminal-agnostic state reconciliation against normalized AccountSnapshot."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation
from enum import Enum
import logging
import re
import time
from typing import Any, Collection, Mapping
from uuid import uuid4

from contracts import AccountSnapshot, Order, OrderStatus, is_terminal_order_status
from contracts.instruments import parse_min_open_volume_reject
from strategy_core.domain.values import decimal_text
from strategy_core.execution.types import BrokerOrderState, CancelStatus, SendState
from strategy_core.scheduling.sessions import resolve_session_window
from strategy_core.state.close_plan import (
    find_close_child,
    get_active_close_plan,
    mark_close_child_expired,
    plan_effective_remaining,
    plan_matches_position,
    reconcile_close_plan_position_observation,
    record_close_child_progress,
    record_external_reduce,
    record_verified_new_open_evidence,
)

_BEIJING = timezone(timedelta(hours=8))
_BARE_TIME_RE = re.compile(r"^(\d{1,2}):(\d{2}):(\d{2})(?:\.\d+)?$")
_PROCESS_BOOT_ID = uuid4().hex[:12]
_DRIFT_NO_POS_CONFIRM_THRESHOLD = 2
_logger = logging.getLogger("wh_helper.reconcile")


def _reset_confirm_counter(symbol_state: dict[str, Any], count_key: str, mono_key: str, boot_key: str) -> None:
    symbol_state[count_key] = 0
    symbol_state.pop(mono_key, None)
    symbol_state.pop(boot_key, None)


def _advance_confirm_counter(
    symbol_state: dict[str, Any],
    count_key: str,
    mono_key: str,
    boot_key: str,
    captured_mono: Any,
) -> int:
    prev_boot = symbol_state.get(boot_key)
    same_boot = prev_boot == _PROCESS_BOOT_ID
    prev_mono = symbol_state.get(mono_key)
    prev_cnt = int(symbol_state.get(count_key) or 0) if (same_boot or not prev_boot) else 0
    if captured_mono is not None and same_boot and prev_mono == captured_mono:
        return prev_cnt
    new_cnt = prev_cnt + 1
    symbol_state[count_key] = new_cnt
    symbol_state[boot_key] = _PROCESS_BOOT_ID
    if captured_mono is not None:
        symbol_state[mono_key] = captured_mono
    else:
        symbol_state.pop(mono_key, None)
    return new_cnt


def has_matched_filled_reduce_order(
    symbol_state: dict[str, Any],
    contract_id: str,
    exp_dir: str,
    required_qty: int,
    account: AccountSnapshot,
) -> bool:
    """Return True only when close_plan or a verified full-close REDUCE order proves the cycle is flat."""
    if required_qty <= 0:
        return False
    plan = get_active_close_plan(symbol_state)
    if plan is not None and plan_matches_position(plan, direction=exp_dir):
        target_qty = plan.get("target_qty")
        if target_qty is not None and int(target_qty) > 0:
            # Partial-close target still intends to retain lots; never fast-clear cycle on a 2410 gap.
            return False
        eff_rem = plan_effective_remaining(plan)
        if eff_rem is not None and eff_rem == 0 and target_qty == 0:
            return True
        if not is_orders_complete(account) or account.orders is None:
            return False
        pending = symbol_state.get("pending_order")
        if not isinstance(pending, dict) or str(pending.get("effect") or "").upper() != "REDUCE":
            return False
        target = _normalize_contract(contract_id)
        order, _ambig = _match_order_to_pending(account.orders, pending, target=target, trading_day=None)
        if order is None or order.offset == "OPEN" or order.status != OrderStatus.FILLED:
            return False
        exp_side = "SELL" if exp_dir == "LONG" else "BUY"
        if str(getattr(order, "side", "") or "").upper() != exp_side:
            return False
        prev_filled = int(pending.get("filled_qty") or 0)
        effective_filled = max(prev_filled, int(getattr(order, "filled_quantity", 0) or 0))
        if effective_filled <= 0:
            effective_filled = _pending_original_qty(pending)
        if eff_rem is not None:
            cid = str(pending.get("client_order_id") or pending.get("child_order_id") or "").strip() or None
            oid = str(order.order_id or pending.get("order_id") or "").strip() or None
            _k, child = find_close_child(plan, child_order_id=cid, order_id=oid)
            already_in_plan = int(child.get("confirmed_filled_qty") or 0) if isinstance(child, dict) else 0
            delta = max(0, effective_filled - already_in_plan)
            return (eff_rem - delta) <= 0 and int(target_qty or 0) == 0
        return False

    if not is_orders_complete(account) or account.orders is None:
        return False
    pending = symbol_state.get("pending_order")
    if not isinstance(pending, dict) or str(pending.get("effect") or "").upper() != "REDUCE":
        return False
    target = _normalize_contract(contract_id)
    order, _ambig = _match_order_to_pending(account.orders, pending, target=target, trading_day=None)
    if order is None or order.offset == "OPEN" or order.status != OrderStatus.FILLED:
        return False
    exp_side = "SELL" if exp_dir == "LONG" else "BUY"
    if str(getattr(order, "side", "") or "").upper() != exp_side:
        return False
    prev_filled = int(pending.get("filled_qty") or 0)
    already_applied = int(pending.get("applied_fill_qty") or 0)
    effective_filled = max(prev_filled, int(getattr(order, "filled_quantity", 0) or 0))
    if effective_filled <= 0:
        effective_filled = _pending_original_qty(pending)
    raw_base_qty = pending.get("base_position_qty")
    if raw_base_qty is not None:
        baseline = max(0, int(raw_base_qty))
    elif prev_filled > 0 or already_applied > 0:
        # Never compare cumulative fill against a mid-split shrunken position quantity.
        return False
    else:
        baseline = required_qty
    return baseline > 0 and effective_filled >= baseline


def resolve_trade_trading_day(
    traded_at: str | None,
    *,
    contract_id: str | None = None,
    calendar: Any | None = None,
    holidays: Collection[str | date] | None = None,
) -> str | None:
    """Resolve an explicit trade timestamp to its single canonical trading day (YYYY-MM-DD)."""
    text = (traded_at or "").strip()
    if not text or _BARE_TIME_RE.match(text):
        return None
    try:
        dt = datetime.fromisoformat(text.replace("Z", "+00:00"))
        if dt.utcoffset() is None:
            dt = dt.replace(tzinfo=_BEIJING)
        bj = dt.astimezone(_BEIJING)
    except ValueError:
        return None
    eff_cid = contract_id or "SHFE.rb2705"
    if calendar is not None and contract_id and hasattr(calendar, "query"):
        utc_dt = bj.astimezone(timezone.utc)
        utc_z = (
            utc_dt.strftime("%Y-%m-%dT%H:%M:%S.%fZ") if utc_dt.microsecond else utc_dt.strftime("%Y-%m-%dT%H:%M:%SZ")
        )
        q = calendar.query(contract_id, utc_z)
        if q.get("complete") and q.get("session") is not None:
            return str(q["session"]["trading_day"])
    sess = resolve_session_window(eff_cid, bj, holidays=holidays)
    return sess.trading_day


def is_other_trading_day(
    traded_at: str | None,
    trading_day: str | None,
    *,
    contract_id: str | None = None,
    calendar: Any | None = None,
    holidays: Collection[str | date] | None = None,
) -> bool:
    """Return True when an explicit timestamp date belongs to a different trading day."""
    if not trading_day:
        return False
    resolved = resolve_trade_trading_day(
        traded_at,
        contract_id=contract_id,
        calendar=calendar,
        holidays=holidays,
    )
    if resolved is None:
        return False
    return resolved != trading_day[:10]


def position_actual_qty(pos: Mapping[str, Any] | None) -> int:
    """Return latest reconciled actual account quantity for a strategy position."""
    if not isinstance(pos, Mapping):
        return 0
    if "actual_qty" in pos and pos["actual_qty"] is not None:
        return max(0, int(pos["actual_qty"]))
    if "owned" in pos and pos["owned"] is not None:
        return max(0, int(pos["owned"]))
    if "target_max_qty" in pos and pos["target_max_qty"] is not None:
        return max(0, int(pos["target_max_qty"]))
    return 0


def position_target_max_qty(pos: Mapping[str, Any] | None) -> int:
    """Return strategy-allowed maximum quantity for a position (upper cap, never auto-adds)."""
    if not isinstance(pos, Mapping):
        return 0
    if "target_max_qty" in pos and pos["target_max_qty"] is not None:
        return max(0, int(pos["target_max_qty"]))
    if "owned" in pos and pos["owned"] is not None:
        return max(0, int(pos["owned"]))
    if "actual_qty" in pos and pos["actual_qty"] is not None:
        return max(0, int(pos["actual_qty"]))
    return 0


def normalize_position_quantities(pos: dict[str, Any]) -> dict[str, Any]:
    """Migrate legacy position['owned'] into explicit target_max_qty and actual_qty."""
    if "target_max_qty" not in pos:
        pos["target_max_qty"] = position_target_max_qty(pos)
    if "actual_qty" not in pos:
        pos["actual_qty"] = position_actual_qty(pos)
    pos.pop("owned", None)
    return pos


# Bounded grace window for WH6 2410 position table to catch up after an OPEN fill raises target_max_qty.
OPEN_2410_ALIGNMENT_GRACE_SECONDS = 15.0
_OPEN_SHRINK_CONFIRM_THRESHOLD = 2
UNTRACKED_ADOPT_QUOTE_WAIT_SECONDS = 10.0


def evaluate_untracked_position_adoption(
    symbol_state: dict[str, Any],
    *,
    contract_id: str,
    account: AccountSnapshot,
    spec: Mapping[str, Any],
    settings: Mapping[str, Any],
    tick: Mapping[str, Any] | None,
    quote_valid: bool,
    in_scheduled_close: bool,
    now_ts: float,
) -> tuple[str, dict[str, Any] | None]:
    """Decide whether an in-list untracked broker position conforms to DSV strategy for adoption.

    Returns ``(verdict, adopted_position_or_none)`` where ``verdict`` is one of:
      - ``"NONE"``: no untracked broker position exists (or already managed).
      - ``"WAIT_QUOTE"``: today-only single-direction candidate awaiting initial live quote (bounded 10s).
      - ``"ADOPT"``: conforms to strategy -> caller adopts ``adopted_position`` with trigger-line theory.
      - ``"CONVERGE"``: non-compliant -> caller must auto-close via ``CONVERGE_EXCESS_POS``.
    """
    if symbol_state.get("position") is not None or symbol_state.get("pending_order") is not None:
        symbol_state.pop("first_untracked_seen_at", None)
        return "NONE", None
    if not is_positions_complete(account) or not is_orders_complete(account) or account.positions is None:
        return "NONE", None
    target = _normalize_contract(contract_id)
    non_zero_rows = [p for p in account.positions if _normalize_contract(p.contract) == target and int(p.total_qty) > 0]
    if not non_zero_rows:
        symbol_state.pop("first_untracked_seen_at", None)
        return "NONE", None

    # Preconditions that immediately disqualify adoption (even before quote arrival).
    if (
        not spec.get("enabled", True)
        or bool(symbol_state.get("day_stop"))
        or symbol_state.get("last_drift_no_pos_mono") is not None
        or symbol_state.get("close_plan") is not None
        or symbol_state.get("last_completed_close_plan") is not None
        or in_scheduled_close
        or len(non_zero_rows) != 1
    ):
        symbol_state.pop("first_untracked_seen_at", None)
        return "CONVERGE", None

    pos_row = non_zero_rows[0]
    pos_dir = str(pos_row.direction or "").strip().upper()
    if pos_dir not in {"LONG", "SHORT"}:
        symbol_state.pop("first_untracked_seen_at", None)
        return "CONVERGE", None

    # Must be intraday today-only (no overnight/yesterday lots) with known avg_price and no active close order.
    if int(pos_row.yesterday_qty or 0) > 0 or int(pos_row.today_qty or 0) != int(pos_row.total_qty):
        symbol_state.pop("first_untracked_seen_at", None)
        return "CONVERGE", None
    if pos_row.avg_price is None or pos_row.avg_price <= 0:
        symbol_state.pop("first_untracked_seen_at", None)
        return "CONVERGE", None
    if active_close_reserved_qty(account, contract_id, pos_dir) > 0:
        symbol_state.pop("first_untracked_seen_at", None)
        return "CONVERGE", None

    try:
        open_off = Decimal(str(spec.get("open_offset") or "0"))
        stop_off = Decimal(str(spec.get("stop_offset") or "0"))
        profit_off = Decimal(str(spec.get("profit_offset") or "0"))
    except (InvalidOperation, ValueError):
        symbol_state.pop("first_untracked_seen_at", None)
        return "CONVERGE", None
    if min(open_off, stop_off, profit_off) <= 0:
        symbol_state.pop("first_untracked_seen_at", None)
        return "CONVERGE", None

    # Wait briefly (up to 10s) for initial live quote on startup before judging trigger/price compliance.
    has_quote_prices = False
    day_high = day_low = last_px = None
    if quote_valid and isinstance(tick, Mapping):
        try:
            dh = Decimal(str(tick.get("day_high"))) if tick.get("day_high") is not None else None
            dl = Decimal(str(tick.get("day_low"))) if tick.get("day_low") is not None else None
            lp = Decimal(str(tick.get("last"))) if tick.get("last") is not None else None
            if dh is not None and dl is not None and lp is not None and dh > 0 and dl > 0 and lp > 0 and dh >= dl:
                day_high, day_low, last_px = dh, dl, lp
                has_quote_prices = True
        except (InvalidOperation, ValueError):
            has_quote_prices = False

    if not has_quote_prices:
        first_seen = symbol_state.get("first_untracked_seen_at")
        if first_seen is None:
            symbol_state["first_untracked_seen_at"] = float(now_ts)
            return "WAIT_QUOTE", None
        try:
            elapsed = float(now_ts) - float(first_seen)
        except (TypeError, ValueError):
            elapsed = UNTRACKED_ADOPT_QUOTE_WAIT_SECONDS
        if 0 <= elapsed < UNTRACKED_ADOPT_QUOTE_WAIT_SECONDS:
            return "WAIT_QUOTE", None
        symbol_state.pop("first_untracked_seen_at", None)
        return "CONVERGE", None

    assert day_high is not None and day_low is not None and last_px is not None
    symbol_state.pop("first_untracked_seen_at", None)

    long_line = day_low + open_off
    short_line = day_high - open_off
    if pos_dir == "LONG":
        if day_high < long_line:
            return "CONVERGE", None
        theory = long_line
    else:
        if day_low > short_line:
            return "CONVERGE", None
        theory = short_line

    if abs(pos_row.avg_price - theory) > stop_off:
        return "CONVERGE", None

    total_qty = int(pos_row.total_qty)
    max_vol = max(1, int(settings.get("max_volume") or total_qty))
    order_vol = int(spec.get("order_volume") or 0)
    adopted_cap = min(total_qty, order_vol, max_vol) if order_vol > 0 else min(total_qty, max_vol)
    adopted_cap = max(1, adopted_cap)

    adopted: dict[str, Any] = {
        "direction": pos_dir,
        "target_max_qty": adopted_cap,
        "actual_qty": total_qty,
        "theory": decimal_text(theory),
        "stop": decimal_text(stop_off),
        "profit": decimal_text(profit_off),
        "peak": "0",
        "protected": False,
        "half_stage": 0,
        "exit_target": None,
        "entry_kind": "ADOPTED_UNTRACKED",
        "open_aligned_in_2410": True,
    }
    return "ADOPT", adopted


def mark_position_open_unaligned(
    pos: dict[str, Any] | None,
    *,
    expected_qty: int,
    now_ts: float | None = None,
    symbol_state: dict[str, Any] | None = None,
) -> None:
    """Mark a position cycle as awaiting 2410 catch-up to ``expected_qty`` after an OPEN fill."""
    if not isinstance(pos, dict) or int(expected_qty) <= 0:
        return
    prev_expected = int(pos.get("open_expected_qty") or 0)
    pos["open_expected_qty"] = max(prev_expected, int(expected_qty))
    pos["open_aligned_in_2410"] = False
    pos["open_filled_at"] = float(time.time() if now_ts is None else now_ts)
    if isinstance(symbol_state, dict):
        _reset_confirm_counter(
            symbol_state,
            "open_shrink_confirm_count",
            "last_open_shrink_captured_mono",
            "last_open_shrink_boot_id",
        )


def _snapshot_extra(account: AccountSnapshot) -> dict[str, Any]:
    return account.extra if isinstance(account.extra, dict) else {}


def is_positions_complete(account: AccountSnapshot) -> bool:
    """Return True when account.positions is present and not explicitly marked incomplete/stale."""
    if account.positions is None:
        return False
    extra = _snapshot_extra(account)
    if extra.get("positions_complete") is False or extra.get("stale") is True:
        return False
    return True


def is_orders_complete(account: AccountSnapshot) -> bool:
    """Return True when account.orders is present and not explicitly marked incomplete/stale."""
    if account.orders is None:
        return False
    extra = _snapshot_extra(account)
    if extra.get("orders_complete") is False or extra.get("stale") is True:
        return False
    return True


def is_orders_scope_all(account: AccountSnapshot) -> bool:
    """Return True when account.orders is complete AND confirmed to cover all daily orders (not filtered/unprobed).

    For WH6 (``source == 'wh6_reader'``), ``orders_filter_mode`` MUST be explicitly verified as ``'ALL'``;
    ``None``, empty strings, ``'UNKNOWN'``, ``'CANCELABLE'``, ``'CANCELED'``, or unknown values return False.
    For non-WH6 bridges (e.g. Mock), omitted ``orders_filter_mode`` retains full-scope semantics unless
    explicitly injected as a non-ALL mode.
    """
    if not is_orders_complete(account):
        return False
    extra = _snapshot_extra(account)
    raw_mode = extra.get("orders_filter_mode")
    source = str(extra.get("source") or "").strip().lower()
    if raw_mode is None:
        return source != "wh6_reader"
    norm_mode = str(raw_mode).strip().upper()
    return norm_mode == "ALL"


def is_trades_complete(account: AccountSnapshot) -> bool:
    """Return True when account.trades is present and not explicitly marked incomplete/stale."""
    if account.trades is None:
        return False
    extra = _snapshot_extra(account)
    if extra.get("trades_complete") is False or extra.get("stale") is True:
        return False
    return True


def is_stable_trade_id(trade_id: str | None) -> bool:
    """Return True only for real broker trade IDs (excluding WH6 row-index fallbacks)."""
    tid = (trade_id or "").strip()
    if not tid:
        return False
    if tid.startswith("wh6-trd-"):
        return False
    return True


def build_trade_key(account_id: str | None, trading_day: str, trade_id: str) -> str:
    """Build an idempotent key for a verified broker trade record."""
    acct = (account_id or "").strip()
    tid = trade_id.strip()
    if acct:
        return f"trd:{acct}:{trading_day}:{tid}"
    return f"trd:{trading_day}:{tid}"


_MAX_SEEN_TRADE_KEYS = 200


class QuantityOutcome(str, Enum):
    OK = "OK"
    LOWER_BOUND_RECHECK = "LOWER_BOUND_RECHECK"
    NEEDS_RECHECK = "NEEDS_RECHECK"
    CONFLICT = "CONFLICT"


@dataclass(frozen=True)
class FillQuantityFact:
    status: OrderStatus
    original: int | None
    previous: int | None
    reported: int | None
    trades: int | None
    applied: int | None
    unique_match: bool = True
    identity_consistent: bool = True


@dataclass(frozen=True)
class FillQuantityResult:
    outcome: QuantityOutcome
    cumulative: int = 0
    delta: int = 0
    source_discrepancy: bool = False


def resolve_order_fill_quantity(fact: FillQuantityFact) -> FillQuantityResult:
    """Single authoritative fill-quantity resolver shared across reconcile, cancel-fill, and late-rebind."""
    if not fact.unique_match or not fact.identity_consistent:
        return FillQuantityResult(QuantityOutcome.NEEDS_RECHECK)
    if fact.original is None or fact.original <= 0 or fact.applied is None:
        return FillQuantityResult(QuantityOutcome.NEEDS_RECHECK)
    known = [v for v in (fact.previous, fact.reported, fact.trades) if v is not None]
    if any(v < 0 or v > fact.original for v in known + [fact.applied]):
        return FillQuantityResult(QuantityOutcome.CONFLICT)

    if fact.status == OrderStatus.FILLED:
        cumulative = fact.original
        discrepancy = fact.reported is not None and fact.reported < fact.original
        if cumulative < fact.applied:
            return FillQuantityResult(QuantityOutcome.CONFLICT)
        return FillQuantityResult(
            QuantityOutcome.OK,
            cumulative=cumulative,
            delta=cumulative - fact.applied,
            source_discrepancy=discrepancy,
        )

    if not known:
        return FillQuantityResult(QuantityOutcome.NEEDS_RECHECK)

    cumulative = max(known)
    if cumulative < fact.applied:
        return FillQuantityResult(QuantityOutcome.CONFLICT)

    if fact.status in {OrderStatus.CANCELED, OrderStatus.REJECTED} and fact.reported is None:
        return FillQuantityResult(
            QuantityOutcome.LOWER_BOUND_RECHECK,
            cumulative=cumulative,
            delta=cumulative - fact.applied,
        )

    return FillQuantityResult(
        QuantityOutcome.OK,
        cumulative=cumulative,
        delta=cumulative - fact.applied,
    )


def _order_fill_qty_in_fills(
    fills: list[dict[str, Any]],
    *,
    order_id: str,
    effect: str,
    real_only: bool = False,
    synthetic_only: bool = False,
) -> int:
    oid = order_id.strip()
    if not oid:
        return 0
    exp_eff = effect.strip().upper()
    synth_prefix = f"ord-{oid}"
    total = 0
    for f in fills:
        if not isinstance(f, dict):
            continue
        if str(f.get("effect") or "").strip().upper() != exp_eff:
            continue
        tk = str(f.get("trade_key") or "")
        f_oid = str(f.get("order_id") or "").strip()
        is_synth = (tk == synth_prefix or tk.startswith(f"{synth_prefix}-")) and (not f_oid or f_oid == oid)
        is_real = (f_oid == oid) and not tk.startswith("ord-")
        if real_only and not is_real:
            continue
        if synthetic_only and not is_synth:
            continue
        if not real_only and not synthetic_only and not (is_real or is_synth):
            continue
        total += int(f.get("quantity") or 0)
    return total


order_applied_fill_qty = _order_fill_qty_in_fills


def _sum_order_trade_filled(
    account: AccountSnapshot,
    order_id: str,
    *,
    target: str | None = None,
    trading_day: str | None = None,
    stable_only: bool = False,
    expected_effect: str | None = None,
    expected_side: str | None = None,
) -> int:
    """Sum deduplicated trade quantities for an order_id from account.trades."""
    oid = (order_id or "").strip()
    if not oid or not account.trades:
        return 0
    seen_tids: set[str] = set()
    total = 0
    for trd in account.trades:
        if (trd.order_id or "").strip() != oid:
            continue
        if target is not None and _normalize_contract(trd.contract) != target:
            continue
        if trading_day and is_other_trading_day(trd.traded_at, trading_day):
            continue
        if expected_effect == "OPEN" and trd.offset != "OPEN":
            continue
        if expected_effect == "REDUCE" and trd.offset == "OPEN":
            continue
        if expected_side is not None and str(trd.side or "").upper() != expected_side:
            continue
        tid = (getattr(trd, "trade_id", "") or "").strip()
        if stable_only and not is_stable_trade_id(tid):
            continue
        if tid:
            if tid in seen_tids:
                continue
            seen_tids.add(tid)
        qty = int(trd.quantity or 0)
        if qty > 0:
            total += qty
    return total


def _mark_order_fills_managed(
    fills: list[dict[str, Any]],
    *,
    order_id: str,
    effect: str | None = None,
    owner_client_order_id: str | None = None,
) -> None:
    """Attach verified ownership to existing fills belonging to a claimed order_id."""
    oid = (order_id or "").strip()
    if not oid:
        return
    owner = (owner_client_order_id or "").strip() or None
    for f in fills:
        if not isinstance(f, dict):
            continue
        if str(f.get("order_id") or "").strip() != oid:
            continue
        if effect and f.get("effect") != effect:
            continue
        f["managed"] = True
        if owner and not f.get("owner_client_order_id"):
            f["owner_client_order_id"] = owner


def _absorb_synthetic_fill_qty(
    fills: list[dict[str, Any]],
    *,
    order_id: str,
    effect: str,
    absorb_qty: int,
) -> int:
    """Shrink or remove synthetic ord-<order_id> rows replaced by real 2412 trade rows."""
    oid = order_id.strip()
    remaining = max(0, int(absorb_qty))
    if not oid or remaining <= 0:
        return 0
    synth_prefix = f"ord-{oid}"
    absorbed = 0
    idx = 0
    while idx < len(fills) and remaining > 0:
        f = fills[idx]
        tk = str(f.get("trade_key") or "")
        is_synth = f.get("effect") == effect and (tk == synth_prefix or tk.startswith(f"{synth_prefix}-"))
        if not is_synth:
            idx += 1
            continue
        q = int(f.get("quantity") or 0)
        take = min(remaining, q)
        if take >= q:
            fills.pop(idx)
        else:
            f["quantity"] = q - take
            idx += 1
        remaining -= take
        absorbed += take
    return absorbed


def _remember_seen_trade_key(symbol_state: dict[str, Any], trade_key: str) -> None:
    seen = symbol_state.setdefault("seen_trade_keys", [])
    if not isinstance(seen, list):
        seen = []
        symbol_state["seen_trade_keys"] = seen
    if trade_key in seen:
        return
    seen.append(trade_key)
    if len(seen) > _MAX_SEEN_TRADE_KEYS:
        del seen[:-_MAX_SEEN_TRADE_KEYS]


def order_remaining_qty(order: Order) -> int:
    """Return conservative remaining working quantity for a non-terminal broker order.

    Accounts for ``canceled_quantity`` when reported and treats unknown filled quantity
    (``filled_quantity_known=False``) conservatively as 0 filled for occupancy/reservation.
    """
    if is_terminal_order_status(order.status):
        return 0
    orig = max(0, int(order.quantity or 0))
    filled = max(0, int(order.filled_quantity or 0)) if getattr(order, "filled_quantity_known", True) else 0
    raw_canceled = getattr(order, "canceled_quantity", None)
    canceled = max(0, int(raw_canceled)) if raw_canceled is not None else 0
    return max(0, orig - filled - canceled)


def active_open_orders_for_contract(account: AccountSnapshot, contract_id: str) -> list[Order]:
    """Return all non-terminal OPEN broker orders with remaining quantity for contract_id."""
    if account.orders is None:
        return []
    target = _normalize_contract(contract_id)
    result: list[Order] = []
    for o in account.orders:
        if _normalize_contract(o.contract) != target:
            continue
        if o.offset != "OPEN":
            continue
        if is_terminal_order_status(o.status):
            continue
        if order_remaining_qty(o) > 0:
            result.append(o)
    return result


def unmatched_active_open_orders(
    account: AccountSnapshot,
    contract_id: str,
    pending: Mapping[str, Any] | None,
) -> list[Order]:
    """Return active OPEN broker orders for contract_id that do not match local pending_order."""
    active_opens = active_open_orders_for_contract(account, contract_id)
    if not isinstance(pending, Mapping):
        return active_opens
    p_oid = str(pending.get("order_id") or pending.get("native_id") or "").strip()
    p_cid = str(pending.get("client_order_id") or pending.get("child_order_id") or "").strip()
    out: list[Order] = []
    for o in active_opens:
        o_oid = (o.order_id or "").strip()
        o_cid = (o.client_order_id or "").strip()
        if (p_oid and o_oid == p_oid) or (p_cid and o_cid == p_cid):
            continue
        out.append(o)
    return out


def sync_account_trades(
    symbol_state: dict[str, Any],
    contract_id: str,
    account: AccountSnapshot,
    *,
    trading_day: str | None,
    calendar: Any | None = None,
    holidays: Collection[str | date] | None = None,
) -> list[str]:
    """Independently import broker trades with stable trade IDs, deduplicating against ord-* fills."""
    if not trading_day or not is_trades_complete(account):
        return []
    assert account.trades is not None
    target = _normalize_contract(contract_id)
    acct_id = str(_snapshot_extra(account).get("account_id") or "").strip() or None
    fills: list[dict[str, Any]] = symbol_state.setdefault("fills", [])
    seen_keys = symbol_state.setdefault("seen_trade_keys", [])
    if not isinstance(seen_keys, list):
        seen_keys = []
        symbol_state["seen_trade_keys"] = seen_keys
    seen_set = set(seen_keys) | {str(f.get("trade_key") or "") for f in fills}
    pending = symbol_state.get("pending_order")
    pending_oid = (
        str(pending.get("order_id") or pending.get("native_id") or "").strip() if isinstance(pending, dict) else ""
    )
    warnings: list[str] = []
    for trd in account.trades:
        if _normalize_contract(trd.contract) != target:
            continue
        resolved_day = resolve_trade_trading_day(
            trd.traded_at,
            contract_id=contract_id,
            calendar=calendar,
            holidays=holidays,
        )
        if resolved_day is not None and resolved_day != trading_day[:10]:
            continue
        effective_trade_day = resolved_day or trading_day[:10]
        if not is_stable_trade_id(trd.trade_id):
            continue
        qty = int(trd.quantity or 0)
        if qty <= 0:
            continue
        trade_key = build_trade_key(acct_id, effective_trade_day, trd.trade_id)
        if trade_key in seen_set:
            continue
        effect = "OPEN" if trd.offset == "OPEN" else "REDUCE"
        pos_dir = (
            ("LONG" if trd.side == "BUY" else "SHORT")
            if effect == "OPEN"
            else ("LONG" if trd.side == "SELL" else "SHORT")
        )
        offset_kind = (
            "CLOSE_TODAY"
            if trd.offset == "CLOSE_TODAY"
            else ("CLOSE_YESTERDAY" if trd.offset == "CLOSE_YESTERDAY" else "CLOSE")
        )
        oid = (trd.order_id or "").strip()
        absorbed = 0
        if oid:
            absorbed = _absorb_synthetic_fill_qty(fills, order_id=oid, effect=effect, absorb_qty=qty)
        already_owned = bool(
            oid
            and any(
                isinstance(f, dict)
                and str(f.get("order_id") or "").strip() == oid
                and (bool(f.get("managed")) or bool(f.get("owner_client_order_id")))
                for f in fills
            )
        )
        plan = get_active_close_plan(symbol_state)
        in_plan_child = bool(oid and plan is not None and find_close_child(plan, order_id=oid)[1] is not None)
        managed = bool((oid and pending_oid and oid == pending_oid) or absorbed > 0 or already_owned or in_plan_child)
        record_fill_from_order(
            symbol_state,
            contract_id=contract_id,
            direction=pos_dir,
            effect=effect,
            offset_kind=offset_kind,
            quantity=qty,
            trading_day=effective_trade_day,
            trade_key=trade_key,
            position_cycle_id=symbol_state.get("position_cycle_id"),
            order_id=oid or None,
            managed=managed,
        )
        _remember_seen_trade_key(symbol_state, trade_key)
        seen_set.add(trade_key)
        warnings.append(f"TRADE_SYNCED:{trd.trade_id}:{effect}:{qty}")
        if effect == "OPEN":
            record_verified_new_open_evidence(symbol_state, direction=pos_dir, qty=qty)
        elif effect == "REDUCE":
            if not managed:
                cur_pos_ext = symbol_state.get("position")
                if (
                    isinstance(cur_pos_ext, dict)
                    and cur_pos_ext.get("direction") == pos_dir
                    and cur_pos_ext.get("open_aligned_in_2410") is False
                ):
                    # Verified broker 2412 external close trade immediately releases OPEN 2410 lag grace.
                    cur_pos_ext["open_aligned_in_2410"] = True
                    _reset_confirm_counter(
                        symbol_state,
                        "open_shrink_confirm_count",
                        "last_open_shrink_captured_mono",
                        "last_open_shrink_boot_id",
                    )
            if plan is not None and plan_matches_position(plan, direction=pos_dir):
                if managed and oid:
                    oid_total = _sum_order_trade_filled(
                        account,
                        oid,
                        target=target,
                        trading_day=effective_trade_day,
                        stable_only=True,
                        expected_effect="REDUCE",
                        expected_side=str(trd.side or "").upper(),
                    )
                    child_key, child_entry = find_close_child(plan, order_id=oid)
                    orig_q = int(child_entry.get("original_qty") or 0) if isinstance(child_entry, dict) else 0
                    is_term = bool(child_entry.get("terminal")) if isinstance(child_entry, dict) else False
                    term_st = child_entry.get("terminal_status") if isinstance(child_entry, dict) else None
                    _delta, cp_warns = record_close_child_progress(
                        symbol_state,
                        direction=pos_dir,
                        child_order_id=child_key,
                        order_id=oid,
                        trading_day=effective_trade_day,
                        observed_filled=oid_total,
                        original_qty=orig_q,
                        terminal=is_term,
                        terminal_status=term_st,
                        filled_known=True,
                    )
                    warnings.extend(cp_warns)
                elif not managed:
                    record_external_reduce(
                        symbol_state,
                        direction=pos_dir,
                        qty=qty,
                        trade_key=trade_key,
                        inferred=False,
                    )
    return warnings


def active_close_reserved_qty(account: AccountSnapshot, contract_id: str, direction: str) -> int:
    """Return total remaining quantity reserved by active close orders for (contract_id, position direction)."""
    if account.orders is None:
        return 0
    target = _normalize_contract(contract_id)
    exp_dir = direction.strip().upper()
    total = 0
    for o in account.orders:
        if _normalize_contract(o.contract) != target:
            continue
        if o.offset == "OPEN":
            continue
        if is_terminal_order_status(o.status):
            continue
        pos_dir = "LONG" if o.side == "SELL" else "SHORT"
        if pos_dir != exp_dir:
            continue
        total += order_remaining_qty(o)
    return total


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
    order_id: str | None = None,
    managed: bool = True,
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
        "managed": bool(managed),
    }
    if order_id:
        row["order_id"] = str(order_id).strip()
    if effect == "REDUCE":
        row["offset_kind"] = offset_kind
    if position_cycle_id is not None:
        row["position_cycle_id"] = position_cycle_id
    fills.append(row)


MAX_LEARNED_MIN_OPEN_VOLUME = 10


def maybe_learn_min_open_volume(
    symbol_state: dict[str, Any],
    *,
    attempted_qty: int,
    reason: str | None,
    max_volume: int | None = None,
) -> int | None:
    """Update ``learned_min_open_qty`` when an OPEN order is rejected for being below exchange min lots.

    If the broker reject text states an explicit minimum integer >= 2, jump directly to it
    (capped by ``max_volume`` when supplied). Otherwise step up by ``+1`` above the rejected
    quantity, strictly bounded by ``min(max_volume, MAX_LEARNED_MIN_OPEN_VOLUME)`` so an
    unexpected message can never escalate indefinitely.
    """
    is_min_reject, explicit_min = parse_min_open_volume_reject(reason)
    if not is_min_reject:
        return None
    current = max(1, int(symbol_state.get("learned_min_open_qty") or 1))
    attempted = max(1, int(attempted_qty or 1))
    if explicit_min is not None:
        next_min = explicit_min
        cap = max(1, int(max_volume)) if max_volume is not None else max(1, explicit_min)
    else:
        next_min = max(current, attempted) + 1
        cap = (
            max(1, min(int(max_volume), MAX_LEARNED_MIN_OPEN_VOLUME))
            if max_volume is not None
            else MAX_LEARNED_MIN_OPEN_VOLUME
        )
    if next_min <= current or next_min > cap:
        return None
    symbol_state["learned_min_open_qty"] = next_min
    return next_min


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
    order_id: str | None = None,
    managed: bool = True,
    cumulative_filled_qty: int | None = None,
    now_ts: float | None = None,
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
    fills: list[dict[str, Any]] = symbol_state.setdefault("fills", [])
    already_recorded = any(f.get("trade_key") == trade_key for f in fills)
    oid_clean = (order_id or "").strip()
    qty_to_record = int(filled_qty)
    if not already_recorded and trade_key.startswith("ord-") and oid_clean:
        real_qty = _order_fill_qty_in_fills(fills, order_id=oid_clean, effect=effect, real_only=True)
        synth_qty = _order_fill_qty_in_fills(fills, order_id=oid_clean, effect=effect, synthetic_only=True)
        recorded_total = real_qty + synth_qty
        if cumulative_filled_qty is not None:
            qty_to_record = max(0, int(cumulative_filled_qty) - recorded_total)
        elif real_qty >= synth_qty + int(filled_qty):
            qty_to_record = 0
    if qty_to_record > 0:
        record_fill_from_order(
            symbol_state,
            contract_id=contract_id,
            direction=pos_dir,
            effect=effect,
            offset_kind=offset_kind,
            quantity=qty_to_record,
            trading_day=trading_day,
            trade_key=trade_key,
            position_cycle_id=symbol_state.get("position_cycle_id"),
            order_id=oid_clean or None,
            managed=managed,
        )
    if managed and oid_clean:
        _mark_order_fills_managed(fills, order_id=oid_clean, effect=effect)
    if already_recorded:
        return
    if effect == "OPEN" and is_night:
        symbol_state["night_had_open_fill"] = True
    if not update_position:
        return
    if effect == "OPEN" and target_meta is not None:
        pos = symbol_state.get("position")
        if pos is None:
            new_pos: dict[str, Any] = {
                "direction": pos_dir,
                "target_max_qty": int(filled_qty),
                "actual_qty": int(filled_qty),
                "theory": str(target_meta["theory"]),
                "stop": str(target_meta["stop"]),
                "profit": str(target_meta["profit"]),
                "peak": "0",
                "protected": False,
                "half_stage": 0,
                "exit_target": None,
                "entry_kind": entry_kind or target_meta.get("entry_kind") or "NORMAL_ENTRY",
            }
            mark_position_open_unaligned(
                new_pos,
                expected_qty=int(filled_qty),
                now_ts=now_ts,
                symbol_state=symbol_state,
            )
            symbol_state["position"] = new_pos
        elif pos.get("direction") == pos_dir:
            normalize_position_quantities(pos)
            pos["target_max_qty"] = position_target_max_qty(pos) + int(filled_qty)
            pos["actual_qty"] = position_actual_qty(pos) + int(filled_qty)
            mark_position_open_unaligned(
                pos,
                expected_qty=position_target_max_qty(pos),
                now_ts=now_ts,
                symbol_state=symbol_state,
            )
    elif effect == "REDUCE" and symbol_state.get("position") is not None:
        pos = symbol_state["position"]
        normalize_position_quantities(pos)
        if pos.get("direction") == pos_dir:
            remaining = position_actual_qty(pos) - int(filled_qty)
            if remaining <= 0:
                symbol_state["position"] = None
                symbol_state["position_cycle_id"] = None
                p_cur = symbol_state.get("pending_order")
                if not (isinstance(p_cur, dict) and str(p_cur.get("effect") or "").upper() == "OPEN"):
                    symbol_state["last_open_target"] = None
            else:
                pos["actual_qty"] = remaining
                pos["target_max_qty"] = min(position_target_max_qty(pos), remaining)


# OnlineTrader-aligned short anti-dup TTLs for unconfirmed orders absent from a fresh complete snapshot.
UNCONFIRMED_PENDING_TTL_SECONDS = 8.0
CALL_RETURNED_OPEN_TTL_SECONDS = 30.0
TTL_OPEN_COOLDOWN_SECONDS = 60.0
TTL_REDUCE_COOLDOWN_SECONDS = 8.0
TTL_ABSENT_CONFIRM_SNAPSHOTS = 2
_MAX_EXPIRED_PENDING = 20


def _count_unnumbered_matching_orders(
    account_orders: list[Any],
    pending: dict[str, Any],
    *,
    target: str,
) -> int:
    """Count visible order rows with empty order_id that could correspond to an unconfirmed pending."""
    p_eff = str(pending.get("effect") or "").upper()
    p_dir = str(pending.get("direction") or "").upper()
    exp_side = ("BUY" if p_dir == "LONG" else "SELL") if p_eff == "OPEN" else ("SELL" if p_dir == "LONG" else "BUY")
    exp_qty = _pending_original_qty(pending)
    count = 0
    for o in account_orders:
        if (o.order_id or "").strip():
            continue
        if _normalize_contract(o.contract) != target:
            continue
        if str(o.side or "").upper() != exp_side:
            continue
        if not ((p_eff == "OPEN" and o.offset == "OPEN") or (p_eff == "REDUCE" and o.offset != "OPEN")):
            continue
        if exp_qty > 0 and int(o.quantity or 0) > 0 and int(o.quantity) != exp_qty:
            continue
        count += 1
    return count


def _parse_iso_timestamp_seconds(raw: str | None) -> float | None:
    """Parse an explicit ISO datetime (never bare HH:MM:SS) to Unix epoch seconds."""
    text = (raw or "").strip()
    if not text or _BARE_TIME_RE.match(text):
        return None
    try:
        dt = datetime.fromisoformat(text.replace("Z", "+00:00"))
        if dt.utcoffset() is None:
            dt = dt.replace(tzinfo=_BEIJING)
        return dt.timestamp()
    except ValueError:
        return None


def _has_matching_trade_for_pending(
    account: AccountSnapshot,
    pending: dict[str, Any],
    *,
    target: str,
    trading_day: str | None = None,
    fills: list[dict[str, Any]] | None = None,
) -> bool:
    """Return True when a complete trades snapshot shows a matching new trade for pending.

    When trades are unavailable (e.g. WH6 account window is on the positions tab so 2412
    is hidden with no headers), return False so TTL expiry is not permanently frozen.
    Excludes historical fills explicitly stamped earlier than ``pending.submitted_at`` and
    trades already owned by a different managed client_order_id.
    """
    if not is_trades_complete(account) or not account.trades:
        return False
    baseline_ids = pending.get("baseline_order_ids")
    if not isinstance(baseline_ids, (list, tuple, set)):
        return False
    known_before = {str(x).strip() for x in baseline_ids if str(x).strip()}
    p_cid = str(pending.get("client_order_id") or pending.get("child_order_id") or "").strip()
    submitted_ts: float | None = None
    if pending.get("submitted_at") is not None:
        try:
            submitted_ts = float(pending["submitted_at"])
        except (TypeError, ValueError):
            submitted_ts = None
    owned_by_other_oids: set[str] = set()
    if isinstance(fills, list):
        for f in fills:
            if not isinstance(f, dict):
                continue
            f_oid = str(f.get("order_id") or "").strip()
            if not f_oid:
                continue
            owner = str(f.get("owner_client_order_id") or "").strip()
            if owner and p_cid and owner != p_cid:
                owned_by_other_oids.add(f_oid)
    p_eff = str(pending.get("effect") or "").upper()
    p_dir = str(pending.get("direction") or "").upper()
    exp_side = ("BUY" if p_dir == "LONG" else "SELL") if p_eff == "OPEN" else ("SELL" if p_dir == "LONG" else "BUY")
    eff_day = str(pending.get("trading_day") or trading_day or "").strip() or None
    for trd in account.trades:
        if _normalize_contract(trd.contract) != target:
            continue
        if eff_day and is_other_trading_day(trd.traded_at, eff_day):
            continue
        if submitted_ts is not None:
            trd_ts = _parse_iso_timestamp_seconds(trd.traded_at)
            if trd_ts is not None and trd_ts < (submitted_ts - 2.0):
                continue
        if trd.side != exp_side:
            continue
        if not ((p_eff == "OPEN" and trd.offset == "OPEN") or (p_eff == "REDUCE" and trd.offset != "OPEN")):
            continue
        if int(trd.quantity or 0) <= 0:
            continue
        trd_oid = (trd.order_id or "").strip()
        if trd_oid and (trd_oid in known_before or trd_oid in owned_by_other_oids):
            continue
        return True
    return False


def _order_matches_pending_identity(order: Any, pending: Mapping[str, Any], *, target: str) -> bool:
    """Verify immutable identity fields (contract, side, open/reduce offset) against pending."""
    if _normalize_contract(getattr(order, "contract", "")) != target:
        return False
    p_eff = str(pending.get("effect") or "").upper()
    p_dir = str(pending.get("direction") or "").upper()
    if p_eff in {"OPEN", "REDUCE"}:
        o_is_open = getattr(order, "offset", None) == "OPEN"
        if (p_eff == "OPEN") != o_is_open:
            return False
        if p_dir in {"LONG", "SHORT"}:
            exp_side = (
                ("BUY" if p_dir == "LONG" else "SELL") if p_eff == "OPEN" else ("SELL" if p_dir == "LONG" else "BUY")
            )
            if str(getattr(order, "side", "") or "").upper() != exp_side:
                return False
    return True


def _match_order_to_pending(
    account_orders: list[Any],
    pending: dict[str, Any],
    *,
    target: str,
    trading_day: str | None,
    excluded_order_ids: set[str] | None = None,
    conflicts: list[str] | None = None,
) -> tuple[Any | None, int]:
    """Match a pending/expired order record against broker orders by id, client id, or strict S06 baseline."""
    oid = str(pending.get("order_id") or pending.get("native_id") or "").strip()
    cid = str(pending.get("client_order_id") or pending.get("child_order_id") or "").strip()
    if oid:
        # Once bound to a real broker order_id, never switch to a different order via cid or baseline diff.
        found = next((o for o in account_orders if o.order_id == oid), None)
        if found is not None and not _order_matches_pending_identity(found, pending, target=target):
            if conflicts is not None:
                conflicts.append(
                    f"ORDER_ID_IDENTITY_CONFLICT:{oid}:{getattr(found, 'contract', '')}:{getattr(found, 'side', '')}:{getattr(found, 'offset', '')}"
                )
            return None, 0
        return found, 0
    if cid:
        found = next((o for o in account_orders if o.client_order_id == cid), None)
        if found is not None:
            if excluded_order_ids and (found.order_id or "").strip() in excluded_order_ids:
                return None, 0
            if not _order_matches_pending_identity(found, pending, target=target):
                if conflicts is not None:
                    conflicts.append(
                        f"ORDER_ID_IDENTITY_CONFLICT:{getattr(found, 'order_id', '')}:{getattr(found, 'contract', '')}:{getattr(found, 'side', '')}:{getattr(found, 'offset', '')}"
                    )
                return None, 0
            return found, 0
    if not oid:
        baseline_ids = pending.get("baseline_order_ids")
        pending_day = pending.get("trading_day")
        same_day = not (pending_day and trading_day and str(pending_day) != str(trading_day))
        if isinstance(baseline_ids, (list, tuple, set)) and same_day:
            known_before = {str(x).strip() for x in baseline_ids if str(x).strip()}
            if excluded_order_ids:
                known_before |= {str(x).strip() for x in excluded_order_ids if str(x).strip()}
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


def _sync_open_target_max_from_order_fill(
    symbol_state: dict[str, Any],
    *,
    pending: dict[str, Any],
    order_side: str,
    confirmed_filled: int,
    warnings: list[str],
    now_ts: float | None = None,
) -> None:
    """Advance same-direction position.target_max_qty for additional confirmed fills of this OPEN order.

    Idempotent and strictly bounded by ``min(confirmed_filled, original_qty)`` so partial fills
    that later complete never get misclassified as ``SAME_DIR_EXCESS``, while genuine broker
    excess above the strategy's intended order quantity continues to trigger convergence.
    """
    cur_pos = symbol_state.get("position")
    if not isinstance(cur_pos, dict):
        return
    open_pos_dir = "LONG" if order_side == "BUY" else "SHORT"
    if cur_pos.get("direction") != open_pos_dir:
        return
    normalize_position_quantities(cur_pos)
    intended_qty = _pending_original_qty(pending)
    capped_fill = min(int(confirmed_filled), intended_qty) if intended_qty > 0 else int(confirmed_filled)
    if capped_fill <= 0:
        return
    old_target = position_target_max_qty(cur_pos)
    if capped_fill > old_target:
        cur_pos["target_max_qty"] = capped_fill
        mark_position_open_unaligned(
            cur_pos,
            expected_qty=capped_fill,
            now_ts=now_ts,
            symbol_state=symbol_state,
        )
    if position_actual_qty(cur_pos) <= position_target_max_qty(cur_pos):
        symbol_state["same_dir_excess_confirm_count"] = 0
        warnings[:] = [w for w in warnings if not w.startswith("SAME_DIR_EXCESS:")]


def _reconcile_late_expired_orders(
    symbol_state: dict[str, Any],
    contract_id: str,
    target: str,
    account: AccountSnapshot,
    matching_pos: list[Any],
    *,
    trading_day: str | None,
    claimed_order_ids: set[str] | None = None,
    now_ts: float | None = None,
) -> list[str]:
    """Revoke local_ttl_expiry and rebind any order that shows up late in broker orders."""
    expired_list = symbol_state.get("expired_pending_orders")
    if not isinstance(expired_list, list) or not expired_list or account.orders is None:
        return []
    fills = symbol_state.get("fills") or []
    excluded = set(claimed_order_ids or ())
    for f in fills:
        if not isinstance(f, dict):
            continue
        f_oid = str(f.get("order_id") or "").strip()
        if not f_oid:
            continue
        f_day = f.get("trading_day")
        if trading_day and f_day and str(f_day) != str(trading_day):
            continue
        # Only exclude order IDs with verified ownership (claimed/managed or synthetic ord-* fills).
        # Raw unmanaged broker trade facts imported by sync_account_trades must NOT hide a genuine late order!
        tk = str(f.get("trade_key") or "")
        is_owned_fill = bool(f.get("managed")) or bool(f.get("owner_client_order_id")) or tk.startswith("ord-")
        if not is_owned_fill:
            continue
        excluded.add(f_oid)
    warnings: list[str] = []
    remaining: list[dict[str, Any]] = []
    for entry in expired_list:
        if not isinstance(entry, dict):
            continue
        order, _ambig = _match_order_to_pending(
            account.orders,
            entry,
            target=target,
            trading_day=trading_day,
            excluded_order_ids=excluded,
        )
        if order is None:
            remaining.append(entry)
            continue
        excluded.add((order.order_id or "").strip())
        cid = str(entry.get("client_order_id") or entry.get("child_order_id") or contract_id).strip()
        warnings.append(f"PENDING_LATE_REBOUND:{order.order_id}:{order.status.value}")
        entry_day = str(entry.get("trading_day") or trading_day or "").strip() or None
        trade_filled = _sum_order_trade_filled(
            account,
            order.order_id,
            target=target,
            trading_day=entry_day,
        )
        entry_eff = "OPEN" if order.offset == "OPEN" else "REDUCE"
        if order.order_id:
            _mark_order_fills_managed(
                fills,
                order_id=order.order_id,
                effect=entry_eff,
                owner_client_order_id=cid,
            )
        fills_applied = _order_fill_qty_in_fills(fills, order_id=order.order_id or cid, effect=entry_eff)
        already_applied = max(int(entry.get("applied_fill_qty") or 0), fills_applied)
        order_filled_known = bool(getattr(order, "filled_quantity_known", True))
        orig_qty = _pending_original_qty(entry)
        qty_res = resolve_order_fill_quantity(
            FillQuantityFact(
                status=order.status,
                original=orig_qty if orig_qty > 0 else None,
                previous=int(entry.get("filled_qty") or 0),
                reported=int(order.filled_quantity) if order_filled_known else None,
                trades=trade_filled if (trade_filled > 0 or is_trades_complete(account)) else None,
                applied=already_applied,
            )
        )
        if qty_res.outcome == QuantityOutcome.CONFLICT:
            warnings.append(f"ORDER_FILL_QTY_CONFLICT:{order.order_id}")
            remaining.append(entry)
            continue
        if qty_res.source_discrepancy:
            warnings.append(
                f"ORDER_FILLED_QTY_DISCREPANCY:{order.order_id}:reported={order.filled_quantity}:original={orig_qty}"
            )
        observed_filled = (
            qty_res.cumulative
            if qty_res.outcome in {QuantityOutcome.OK, QuantityOutcome.LOWER_BOUND_RECHECK}
            else max(int(entry.get("filled_qty") or 0), int(order.filled_quantity or 0), trade_filled)
        )
        delta_fill = max(0, observed_filled - already_applied)
        if delta_fill > 0 and trading_day:
            cur_pos = symbol_state.get("position")
            order_pos_dir = "LONG" if order.side == "SELL" else "SHORT"
            if order.offset != "OPEN":
                _d, cp_warns = record_close_child_progress(
                    symbol_state,
                    direction=order_pos_dir,
                    child_order_id=cid,
                    order_id=order.order_id or None,
                    trading_day=entry_day or trading_day,
                    observed_filled=observed_filled,
                    original_qty=_pending_original_qty(entry),
                    terminal=is_terminal_order_status(order.status),
                    terminal_status=order.status.value if is_terminal_order_status(order.status) else None,
                    filled_known=bool(getattr(order, "filled_quantity_known", True)),
                    plan_id=entry.get("plan_id"),
                    dispatch_pos_qty=entry.get("base_position_qty"),
                )
                warnings.extend(cp_warns)
            update_pos = order.offset == "OPEN" and cur_pos is None
            apply_order_fill_to_state(
                symbol_state,
                contract_id=contract_id,
                side=order.side,
                offset=order.offset,
                filled_qty=delta_fill,
                trading_day=trading_day,
                trade_key=f"ord-{order.order_id or cid}"
                if already_applied == 0
                else f"ord-{order.order_id or cid}-final-{observed_filled}",
                target_meta=entry.get("target"),
                update_position=update_pos,
                order_id=order.order_id or None,
                cumulative_filled_qty=observed_filled,
                now_ts=now_ts,
            )
            if order.offset == "OPEN":
                _sync_open_target_max_from_order_fill(
                    symbol_state,
                    pending=entry,
                    order_side=order.side,
                    confirmed_filled=observed_filled,
                    warnings=warnings,
                    now_ts=now_ts,
                )
            entry["applied_fill_qty"] = observed_filled
        elif order.offset != "OPEN":
            order_pos_dir = "LONG" if order.side == "SELL" else "SHORT"
            _d, cp_warns = record_close_child_progress(
                symbol_state,
                direction=order_pos_dir,
                child_order_id=cid,
                order_id=order.order_id or None,
                trading_day=entry_day or trading_day,
                observed_filled=observed_filled,
                original_qty=_pending_original_qty(entry),
                terminal=is_terminal_order_status(order.status),
                terminal_status=order.status.value if is_terminal_order_status(order.status) else None,
                filled_known=bool(getattr(order, "filled_quantity_known", True)),
                plan_id=entry.get("plan_id"),
                dispatch_pos_qty=entry.get("base_position_qty"),
            )
            warnings.extend(cp_warns)
        if str(entry.get("effect") or "").upper() == "OPEN" and (
            observed_filled > 0 or not is_terminal_order_status(order.status)
        ):
            # OnlineTrader parity: block chasing extra opens after a late OPEN rebind while keeping SL/TP/close active.
            symbol_state["day_stop"] = True
            if not symbol_state.get("day_stop_reason"):
                symbol_state["day_stop_reason"] = "迟到回报重绑禁追开"
            if observed_filled > 0:
                open_dir = "LONG" if order.side == "BUY" else "SHORT"
                record_verified_new_open_evidence(symbol_state, direction=open_dir, qty=observed_filled)
        if not is_terminal_order_status(order.status):
            if symbol_state.get("pending_order") is None:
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
            else:
                # Keep tracking non-terminal late order when another pending_order occupies the active slot.
                entry["order_id"] = order.order_id
                entry["native_id"] = order.order_id
                entry["status"] = order.status.value
                entry["filled_qty"] = observed_filled
                entry["reported_fill_qty"] = observed_filled
                entry["sync_missing"] = False
                remaining.append(entry)
    symbol_state["expired_pending_orders"] = remaining
    return warnings


def reconcile_symbol_state(
    symbol_state: dict[str, Any],
    contract_id: str,
    account: AccountSnapshot,
    *,
    trading_day: str | None = None,
    now_ts: float | None = None,
    calendar: Any | None = None,
    holidays: Collection[str | date] | None = None,
) -> list[str]:
    """Reconcile persisted DSV position, close_plan, & pending order against normalized account data.

    Always follows one deterministic order:
      1. Sync verified 2412 trades (independent of 2410 availability)
      2. Reconcile 2411/2412 pending & expired order progress (independent of 2410 availability,
         never subtracting REDUCE fills from position.actual_qty)
      3. Sync 2410 position observation when 2410 is complete and non-suspect, preserving conflict
         evidence and never clearing a protected cycle on stale or missing single-frame reads.
    """
    warnings: list[str] = []
    # Step 1: Independent broker trade sync runs even if positions table is temporarily unavailable.
    warnings.extend(
        sync_account_trades(
            symbol_state,
            contract_id,
            account,
            trading_day=trading_day,
            calendar=calendar,
            holidays=holidays,
        )
    )

    extra = _snapshot_extra(account)
    captured_mono = extra.get("captured_mono")
    orders_complete = is_orders_complete(account)
    orders_scope_all = is_orders_scope_all(account)
    target = _normalize_contract(contract_id)

    positions_ok = is_positions_complete(account)
    suspect_reason = ""
    if positions_ok:
        suspect_reason = str(extra.get("positions_suspect_reason") or "").strip()
        if (
            not suspect_reason
            and extra.get("positions_margin_suspect") is True
            and symbol_state.get("position") is not None
        ):
            suspect_reason = "POSITIONS_SUSPECT_MARGIN_MISMATCH"
    positions_usable = positions_ok and not (suspect_reason and symbol_state.get("position") is not None)

    if not positions_ok:
        pending_tmp = symbol_state.get("pending_order")
        if isinstance(pending_tmp, dict):
            pending_tmp["ttl_absent_confirm_count"] = 0
            pending_tmp.pop("last_ttl_absent_captured_mono", None)
            pending_tmp.pop("last_ttl_absent_boot_id", None)
        _reset_confirm_counter(
            symbol_state,
            "same_dir_excess_confirm_count",
            "last_excess_confirm_captured_mono",
            "last_excess_confirm_boot_id",
        )
        _reset_confirm_counter(
            symbol_state,
            "pos_absent_confirm_count",
            "last_pos_absent_captured_mono",
            "last_pos_absent_boot_id",
        )
        _reset_confirm_counter(
            symbol_state,
            "post_drift_untracked_confirm_count",
            "last_post_drift_untracked_captured_mono",
            "last_post_drift_untracked_boot_id",
        )
        _reset_confirm_counter(
            symbol_state,
            "open_shrink_confirm_count",
            "last_open_shrink_captured_mono",
            "last_open_shrink_boot_id",
        )
        warnings.insert(0, "POSITIONS_UNAVAILABLE")
    elif not positions_usable:
        _reset_confirm_counter(
            symbol_state,
            "same_dir_excess_confirm_count",
            "last_excess_confirm_captured_mono",
            "last_excess_confirm_boot_id",
        )
        _reset_confirm_counter(
            symbol_state,
            "pos_absent_confirm_count",
            "last_pos_absent_captured_mono",
            "last_pos_absent_boot_id",
        )
        _reset_confirm_counter(
            symbol_state,
            "open_shrink_confirm_count",
            "last_open_shrink_captured_mono",
            "last_open_shrink_boot_id",
        )
        _logger.warning(
            "Reconcile deferred on suspect positions snapshot: cid=%s reason=%s pos_len=%s lvm=%s equity=%s available=%s orders_complete=%s",
            contract_id,
            suspect_reason,
            len(account.positions or ()),
            extra.get("positions_lvm_count"),
            account.equity,
            account.available,
            orders_complete,
        )
        warnings.insert(0, suspect_reason)

    matching_pos = (
        [p for p in (account.positions or ()) if _normalize_contract(p.contract) == target] if positions_usable else []
    )
    pos_before = symbol_state.get("position")
    if isinstance(pos_before, dict):
        normalize_position_quantities(pos_before)
    prev_pos_owned = position_actual_qty(pos_before)
    had_pos_before = pos_before is not None

    # Step 2: Reconcile pending_order & expired_pending_orders (2411 / 2412) BEFORE 2410 sync
    # so order progress and close_plan F/E are up to date before position observations are interpreted.
    claimed_order_ids: set[str] = set()
    pending = symbol_state.get("pending_order")
    pending_was_open = isinstance(pending, dict) and str(pending.get("effect") or "").upper() == "OPEN"
    open_just_created_pos = False
    confirmed_open_fill_by_dir: dict[str, int] = {}
    reduce_terminated_this_step = False
    full_close_terminal_this_step: tuple[str, int] | None = None  # (direction, residual_qty)

    def _record_confirmed_open_fill(pending_rec: dict[str, Any], direction: str, filled_qty: int) -> None:
        intended = _pending_original_qty(pending_rec)
        capped = min(int(filled_qty), intended) if intended > 0 else int(filled_qty)
        if capped > 0:
            confirmed_open_fill_by_dir[direction] = max(confirmed_open_fill_by_dir.get(direction, 0), capped)

    if isinstance(pending, dict):
        p_bound = str(pending.get("order_id") or pending.get("native_id") or "").strip()
        if p_bound:
            claimed_order_ids.add(p_bound)
    if pending is not None and bool(pending.get("definitely_not_sent")):
        cid = str(pending.get("client_order_id") or pending.get("child_order_id") or contract_id).strip()
        symbol_state["pending_order"] = None
        warnings.append(f"PENDING_CLEARED_NOT_SENT:{cid}")
        pending = None

    def _finalize_reduce_full_close_if_confirmed(
        *,
        order_pos_dir: str,
        pending_rec: dict[str, Any],
        effective_filled: int,
        prev_filled_before: int,
        already_applied_before: int,
        order_is_filled: bool,
    ) -> None:
        nonlocal full_close_terminal_this_step
        plan = get_active_close_plan(symbol_state)
        if plan is not None and plan_matches_position(plan, direction=order_pos_dir):
            eff_rem = plan_effective_remaining(plan)
            target_q = plan.get("target_qty")
            full_confirmed = eff_rem is not None and eff_rem == 0 and target_q is not None and int(target_q) == 0
        else:
            raw_base_qty = pending_rec.get("base_position_qty")
            if raw_base_qty is not None:
                close_base_qty: int | None = max(0, int(raw_base_qty))
            elif prev_filled_before > 0 or already_applied_before > 0:
                close_base_qty = None
            else:
                close_base_qty = prev_pos_owned
            full_confirmed = (
                order_is_filled
                and close_base_qty is not None
                and close_base_qty > 0
                and effective_filled >= close_base_qty
            )
        if not full_confirmed:
            return
        post_pos = symbol_state.get("position")
        if post_pos is not None and post_pos.get("direction") == order_pos_dir:
            symbol_state["position"] = None
            symbol_state["position_cycle_id"] = None
            if not pending_was_open:
                symbol_state["last_open_target"] = None
        warnings[:] = [w for w in warnings if not w.startswith("TARGET_MAX_SHRUNK:")]
        residual_qty = sum(
            int(p.total_qty) for p in matching_pos if p.direction == order_pos_dir and int(p.total_qty) > 0
        )
        full_close_terminal_this_step = (order_pos_dir, residual_qty)
        if residual_qty > 0 and plan is None:
            warnings.append(f"CLOSE_RESIDUAL_POS_CONFLICT:{contract_id}:{order_pos_dir}:{residual_qty}")

    if pending is not None and not orders_complete:
        pending["sync_missing"] = True
        pending["ttl_absent_confirm_count"] = 0
        pending.pop("last_ttl_absent_captured_mono", None)
        pending.pop("last_ttl_absent_boot_id", None)
        warnings.append(f"ORDERS_UNAVAILABLE:{contract_id}")
    elif pending is not None and account.orders is not None:
        eff_now = float(time.time() if now_ts is None else now_ts)
        was_uncertain = str(pending.get("status") or "").upper() == "UNKNOWN" or str(
            pending.get("send_state") or ""
        ).upper() in {SendState.SEND_POSSIBLE.value, SendState.UNKNOWN.value}
        oid = str(pending.get("order_id") or pending.get("native_id") or "").strip()
        cid = str(pending.get("client_order_id") or pending.get("child_order_id") or "").strip()
        match_conflicts: list[str] = []
        order, ambig_count = _match_order_to_pending(
            account.orders,
            pending,
            target=target,
            trading_day=trading_day,
            conflicts=match_conflicts,
        )
        if match_conflicts:
            warnings.extend(match_conflicts)
            pending["identity_conflict"] = True
            pending["terminal_conflict"] = True
            pending["ttl_absent_confirm_count"] = 0
            pending.pop("last_ttl_absent_captured_mono", None)
            pending.pop("last_ttl_absent_boot_id", None)
        elif order is not None and pending.get("identity_conflict"):
            # Clear identity_conflict ONLY upon a positive identity-verified match (never on empty/missing row).
            pending.pop("identity_conflict", None)
            pending["terminal_conflict"] = False
        if order is None and ambig_count > 1:
            pending["send_state"] = SendState.UNKNOWN.value
            pending["ttl_absent_confirm_count"] = 0
            warnings.append(f"PENDING_AMBIGUOUS:{contract_id}:{ambig_count}")
        if order is None:
            pending["sync_missing"] = True
            p_eff = str(pending.get("effect") or "").upper()
            p_dir = str(pending.get("direction") or "").upper()
            p_send_state = str(pending.get("send_state") or "").upper()
            exp_side = (
                ("BUY" if p_dir == "LONG" else "SELL") if p_eff == "OPEN" else ("SELL" if p_dir == "LONG" else "BUY")
            )
            # R19: A bound order_id omitted from 2411 can still resolve via conflict-free complete 2412 trades.
            pending_day = str(pending.get("trading_day") or trading_day or "").strip() or None
            has_persisted_conflict = bool(pending.get("identity_conflict")) or bool(match_conflicts)
            if oid and ambig_count == 0 and not has_persisted_conflict and is_trades_complete(account):
                stable_filled = _sum_order_trade_filled(
                    account,
                    oid,
                    target=target,
                    trading_day=pending_day,
                    stable_only=True,
                    expected_effect=p_eff,
                    expected_side=exp_side,
                )
                orig_qty = _pending_original_qty(pending)
                prev_filled = int(pending.get("filled_qty") or 0)
                if orig_qty > 0 and stable_filled >= orig_qty:
                    observed_filled = max(prev_filled, stable_filled)
                    already_applied = int(pending.get("applied_fill_qty") or 0)
                    delta_to_apply = max(0, observed_filled - already_applied)
                    if p_eff == "REDUCE":
                        _d, cp_warns = record_close_child_progress(
                            symbol_state,
                            direction=p_dir,
                            child_order_id=cid or None,
                            order_id=oid,
                            trading_day=pending_day or trading_day,
                            observed_filled=observed_filled,
                            original_qty=orig_qty,
                            terminal=True,
                            terminal_status=OrderStatus.FILLED.value,
                            filled_known=True,
                            plan_id=pending.get("plan_id"),
                            dispatch_pos_qty=pending.get("base_position_qty"),
                        )
                        warnings.extend(cp_warns)
                    if p_eff == "OPEN" and observed_filled > 0:
                        _record_confirmed_open_fill(pending, p_dir, observed_filled)
                    if delta_to_apply > 0 and trading_day:
                        cur_pos = symbol_state.get("position")
                        order_offset = "OPEN" if p_eff == "OPEN" else "CLOSE"
                        will_create_open = (
                            p_eff == "OPEN" and cur_pos is None and not (positions_usable and matching_pos)
                        )
                        apply_order_fill_to_state(
                            symbol_state,
                            contract_id=contract_id,
                            side=exp_side,
                            offset=order_offset,
                            filled_qty=delta_to_apply,
                            trading_day=trading_day,
                            trade_key=f"ord-{oid}" if already_applied == 0 else f"ord-{oid}-final-{observed_filled}",
                            target_meta=pending.get("target"),
                            update_position=will_create_open,
                            order_id=oid,
                            cumulative_filled_qty=observed_filled,
                            now_ts=eff_now,
                        )
                        if will_create_open and symbol_state.get("position") is not None:
                            open_just_created_pos = True
                        if p_eff == "OPEN":
                            _sync_open_target_max_from_order_fill(
                                symbol_state,
                                pending=pending,
                                order_side=exp_side,
                                confirmed_filled=observed_filled,
                                warnings=warnings,
                                now_ts=eff_now,
                            )
                            record_verified_new_open_evidence(symbol_state, direction=p_dir, qty=observed_filled)
                        pending["applied_fill_qty"] = observed_filled
                    pending["filled_qty"] = observed_filled
                    pending["reported_fill_qty"] = observed_filled
                    pending["terminal_confirmed"] = True
                    pending["sync_missing"] = False
                    claimed_order_ids.add(oid)
                    if p_eff == "REDUCE":
                        reduce_terminated_this_step = True
                        _finalize_reduce_full_close_if_confirmed(
                            order_pos_dir=p_dir,
                            pending_rec=pending,
                            effective_filled=observed_filled,
                            prev_filled_before=prev_filled,
                            already_applied_before=already_applied,
                            order_is_filled=True,
                        )
                    symbol_state["pending_order"] = None
                    warnings.append(f"PENDING_TERMINAL_BY_TRADES:{oid}:{stable_filled}")
                    pending = None
                elif 0 < stable_filled < orig_qty:
                    observed_filled = max(prev_filled, stable_filled)
                    already_applied = int(pending.get("applied_fill_qty") or 0)
                    delta_fill = max(0, observed_filled - already_applied)
                    if p_eff == "REDUCE":
                        _d, cp_warns = record_close_child_progress(
                            symbol_state,
                            direction=p_dir,
                            child_order_id=cid or None,
                            order_id=oid,
                            trading_day=pending_day or trading_day,
                            observed_filled=observed_filled,
                            original_qty=orig_qty,
                            terminal=False,
                            filled_known=True,
                            plan_id=pending.get("plan_id"),
                            dispatch_pos_qty=pending.get("base_position_qty"),
                        )
                        warnings.extend(cp_warns)
                    if p_eff == "OPEN" and observed_filled > 0:
                        _record_confirmed_open_fill(pending, p_dir, observed_filled)
                    if delta_fill > 0 and trading_day:
                        cur_pos = symbol_state.get("position")
                        order_offset = "OPEN" if p_eff == "OPEN" else "CLOSE"
                        will_create_open = (
                            p_eff == "OPEN" and cur_pos is None and not (positions_usable and matching_pos)
                        )
                        apply_order_fill_to_state(
                            symbol_state,
                            contract_id=contract_id,
                            side=exp_side,
                            offset=order_offset,
                            filled_qty=delta_fill,
                            trading_day=trading_day,
                            trade_key=f"ord-{oid}" if already_applied == 0 else f"ord-{oid}-partial-{observed_filled}",
                            target_meta=pending.get("target"),
                            update_position=will_create_open,
                            order_id=oid,
                            cumulative_filled_qty=observed_filled,
                            now_ts=eff_now,
                        )
                        if will_create_open and symbol_state.get("position") is not None:
                            open_just_created_pos = True
                        if p_eff == "OPEN":
                            _sync_open_target_max_from_order_fill(
                                symbol_state,
                                pending=pending,
                                order_side=exp_side,
                                confirmed_filled=observed_filled,
                                warnings=warnings,
                                now_ts=eff_now,
                            )
                            record_verified_new_open_evidence(symbol_state, direction=p_dir, qty=observed_filled)
                        pending["applied_fill_qty"] = observed_filled
                    pending["filled_qty"] = observed_filled
                    pending["reported_fill_qty"] = observed_filled
                    pending["ttl_absent_confirm_count"] = 0
                    warnings.append(f"PENDING_PARTIAL_BY_TRADES:{oid}:{stable_filled}/{orig_qty}")
            if pending is None:
                pass
            else:
                submitted_raw = pending.get("submitted_at")
                has_timestamp = submitted_raw is not None
                try:
                    submitted_at = float(submitted_raw) if has_timestamp else eff_now
                except (TypeError, ValueError):
                    has_timestamp = False
                    submitted_at = eff_now
                same_dir_pos_present = any(p.direction == p_dir and p.total_qty > 0 for p in matching_pos)
                matching_trade_seen = _has_matching_trade_for_pending(
                    account,
                    pending,
                    target=target,
                    trading_day=pending_day,
                    fills=symbol_state.get("fills"),
                )
                if matching_trade_seen:
                    warnings.append(f"PENDING_TRADE_SEEN_BLOCK_TTL:{cid or contract_id}")
                filter_mode = _snapshot_extra(account).get("orders_filter_mode")
                filter_mode_norm = str(filter_mode).strip().upper() if filter_mode is not None else None
                filter_blocks_absence = not orders_scope_all
                if filter_blocks_absence and not oid:
                    warnings.append(f"ORDERS_FILTER_NOT_ALL:{filter_mode_norm or 'UNPROBED'}")
                unnumbered_visible = 0
                if not oid and orders_complete:
                    unnumbered_count = _count_unnumbered_matching_orders(account.orders, pending, target=target)
                    baseline_empty = pending.get("baseline_empty_order_count")
                    if baseline_empty is not None:
                        try:
                            base_empty_int = max(0, int(baseline_empty))
                        except (TypeError, ValueError):
                            base_empty_int = 0
                        unnumbered_visible = max(0, unnumbered_count - base_empty_int)
                    else:
                        unnumbered_visible = unnumbered_count
                    if unnumbered_visible > 0:
                        warnings.append(f"PENDING_UNNUMBERED_VISIBLE:{cid or contract_id}:{unnumbered_visible}")
                absent_confirm_eligible = (
                    not oid
                    and not has_persisted_conflict
                    and orders_scope_all
                    and positions_usable
                    and ambig_count == 0
                    and not matching_trade_seen
                    and not filter_blocks_absence
                    and unnumbered_visible == 0
                    and p_send_state
                    in {SendState.SEND_POSSIBLE.value, SendState.UNKNOWN.value, SendState.CALL_RETURNED.value}
                    and not (p_eff == "OPEN" and symbol_state.get("position") is None and same_dir_pos_present)
                )
                if absent_confirm_eligible:
                    same_boot = pending.get("last_ttl_absent_boot_id") == _PROCESS_BOOT_ID
                    prev_mono = pending.get("last_ttl_absent_captured_mono")
                    if captured_mono is not None and same_boot and prev_mono == captured_mono:
                        absent_confirm = int(pending.get("ttl_absent_confirm_count") or 0)
                    else:
                        prev_cnt = (
                            int(pending.get("ttl_absent_confirm_count") or 0)
                            if (same_boot or not pending.get("last_ttl_absent_boot_id"))
                            else 0
                        )
                        absent_confirm = prev_cnt + 1
                        pending["ttl_absent_confirm_count"] = absent_confirm
                        pending["last_ttl_absent_boot_id"] = _PROCESS_BOOT_ID
                        if captured_mono is not None:
                            pending["last_ttl_absent_captured_mono"] = captured_mono
                        else:
                            pending.pop("last_ttl_absent_captured_mono", None)
                else:
                    absent_confirm = 0
                    pending["ttl_absent_confirm_count"] = 0
                    pending.pop("last_ttl_absent_captured_mono", None)
                    pending.pop("last_ttl_absent_boot_id", None)
                can_ttl_expire = (
                    absent_confirm_eligible
                    and has_timestamp
                    and absent_confirm >= TTL_ABSENT_CONFIRM_SNAPSHOTS
                    and (eff_now - submitted_at) >= _pending_ttl_seconds(pending)
                )
                if can_ttl_expire:
                    archived = dict(pending)
                    archived.pop("ttl_absent_confirm_count", None)
                    archived.pop("last_ttl_absent_captured_mono", None)
                    archived.pop("last_ttl_absent_boot_id", None)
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
                    if p_eff == "REDUCE":
                        mark_close_child_expired(symbol_state, cid)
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
            if (order.order_id or "").strip():
                claimed_order_ids.add((order.order_id or "").strip())
                _mark_order_fills_managed(
                    symbol_state.setdefault("fills", []),
                    order_id=order.order_id,
                    effect="OPEN" if order.offset == "OPEN" else "REDUCE",
                    owner_client_order_id=cid or None,
                )
            pending["ttl_absent_confirm_count"] = 0
            pending.pop("last_ttl_absent_captured_mono", None)
            pending.pop("last_ttl_absent_boot_id", None)
            pending["sync_missing"] = False
            pending["order_id"] = order.order_id
            pending["native_id"] = order.order_id
            pending["status"] = order.status.value
            pending_day = str(pending.get("trading_day") or trading_day or "").strip() or None
            trade_filled = _sum_order_trade_filled(account, order.order_id, target=target, trading_day=pending_day)
            prev_filled = int(pending.get("filled_qty") or 0)
            order_filled_known = bool(getattr(order, "filled_quantity_known", True))
            if not order_filled_known:
                warnings.append(f"ORDER_FILLED_QUANTITY_UNKNOWN:{order.order_id}")
                observed_filled = max(prev_filled, trade_filled)
            else:
                observed_filled = max(prev_filled, int(order.filled_quantity or 0), trade_filled)
            pending["filled_qty"] = observed_filled
            pending["reported_fill_qty"] = observed_filled
            pending["broker_state"] = _map_order_status_to_broker_state(order.status)
            pending["send_state"] = SendState.NATIVE_SEEN.value
            order_pos_dir = (
                ("LONG" if order.side == "BUY" else "SHORT")
                if order.offset == "OPEN"
                else ("LONG" if order.side == "SELL" else "SHORT")
            )
            if is_terminal_order_status(order.status):
                orig_qty_term = _pending_original_qty(pending)
                pending_eff_term = "OPEN" if order.offset == "OPEN" else "REDUCE"
                fills_applied_term = _order_fill_qty_in_fills(
                    symbol_state.get("fills") or [],
                    order_id=order.order_id or cid,
                    effect=pending_eff_term,
                )
                already_applied = max(int(pending.get("applied_fill_qty") or 0), fills_applied_term)
                qty_res = resolve_order_fill_quantity(
                    FillQuantityFact(
                        status=order.status,
                        original=orig_qty_term if orig_qty_term > 0 else None,
                        previous=prev_filled,
                        reported=int(order.filled_quantity) if order_filled_known else None,
                        trades=trade_filled if (trade_filled > 0 or is_trades_complete(account)) else None,
                        applied=already_applied,
                    )
                )
                if qty_res.outcome == QuantityOutcome.CONFLICT:
                    warnings.append(f"ORDER_FILL_QTY_CONFLICT:{order.order_id}")
                    pending["terminal_conflict"] = True
                else:
                    if qty_res.source_discrepancy:
                        warnings.append(
                            f"ORDER_FILLED_QTY_DISCREPANCY:{order.order_id}:"
                            f"reported={order.filled_quantity}:original={orig_qty_term}"
                        )
                    pending["terminal_confirmed"] = True
                    effective_filled = (
                        qty_res.cumulative
                        if qty_res.outcome in {QuantityOutcome.OK, QuantityOutcome.LOWER_BOUND_RECHECK}
                        else observed_filled
                    )
                    pending["filled_qty"] = effective_filled
                    pending["reported_fill_qty"] = effective_filled
                    delta_to_apply = max(0, effective_filled - already_applied)
                    if order.offset != "OPEN":
                        _d, cp_warns = record_close_child_progress(
                            symbol_state,
                            direction=order_pos_dir,
                            child_order_id=cid or None,
                            order_id=order.order_id or None,
                            trading_day=pending_day or trading_day,
                            observed_filled=effective_filled,
                            original_qty=_pending_original_qty(pending),
                            terminal=True,
                            terminal_status=order.status.value,
                            filled_known=order_filled_known,
                            plan_id=pending.get("plan_id"),
                            dispatch_pos_qty=pending.get("base_position_qty"),
                        )
                        warnings.extend(cp_warns)
                    if order.offset == "OPEN" and effective_filled > 0:
                        _record_confirmed_open_fill(pending, order_pos_dir, effective_filled)
                    if delta_to_apply > 0 and trading_day:
                        cur_pos = symbol_state.get("position")
                        will_create_open = (
                            order.offset == "OPEN" and cur_pos is None and not (positions_usable and matching_pos)
                        )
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
                            update_position=will_create_open,
                            order_id=order.order_id or None,
                            cumulative_filled_qty=effective_filled,
                            now_ts=eff_now,
                        )
                        if will_create_open and symbol_state.get("position") is not None:
                            open_just_created_pos = True
                        if order.offset == "OPEN":
                            _sync_open_target_max_from_order_fill(
                                symbol_state,
                                pending=pending,
                                order_side=order.side,
                                confirmed_filled=effective_filled,
                                warnings=warnings,
                                now_ts=eff_now,
                            )
                            record_verified_new_open_evidence(
                                symbol_state, direction=order_pos_dir, qty=effective_filled
                            )
                        pending["applied_fill_qty"] = effective_filled
                    elif (
                        not order_filled_known
                        and effective_filled == 0
                        and str(pending.get("effect") or "").upper() == "OPEN"
                        and order.status in {OrderStatus.REJECTED, OrderStatus.CANCELED}
                    ):
                        warnings.append(f"PENDING_TERMINAL_FILL_UNKNOWN:{order.order_id}")
                    elif (
                        order_filled_known
                        and effective_filled == 0
                        and str(pending.get("effect") or "").upper() == "OPEN"
                        and order.status in {OrderStatus.REJECTED, OrderStatus.CANCELED}
                    ):
                        cancel_st = str(pending.get("cancel_status") or "").strip().upper()
                        strategy_initiated_cancel = order.status == OrderStatus.CANCELED and cancel_st in {
                            CancelStatus.SEND_POSSIBLE.value,
                            CancelStatus.CALL_RETURNED.value,
                            CancelStatus.UNKNOWN.value,
                        }
                        if not strategy_initiated_cancel:
                            learned_min = (
                                maybe_learn_min_open_volume(
                                    symbol_state,
                                    attempted_qty=int(order.quantity or pending.get("original_qty") or 1),
                                    reason=order.raw_status,
                                )
                                if order.status == OrderStatus.REJECTED
                                else None
                            )
                            if learned_min is not None:
                                warnings.append(f"MIN_OPEN_LEARNED:{learned_min}")
                            else:
                                record_open_reject(symbol_state)
                    if order.offset != "OPEN":
                        reduce_terminated_this_step = True
                        _finalize_reduce_full_close_if_confirmed(
                            order_pos_dir=order_pos_dir,
                            pending_rec=pending,
                            effective_filled=effective_filled,
                            prev_filled_before=prev_filled,
                            already_applied_before=already_applied,
                            order_is_filled=(order.status == OrderStatus.FILLED),
                        )
                    symbol_state["pending_order"] = None
                    warnings.append(f"PENDING_TERMINAL:{order.order_id}:{order.status.value}")
            elif order.status == OrderStatus.UNKNOWN:
                warnings.append(f"PENDING_UNKNOWN:{order.order_id}")
            else:
                # Active order reliably bound: immediately exit UNKNOWN and protect any partial fill.
                if was_uncertain:
                    warnings.append(f"PENDING_BOUND:{order.order_id}:{order.status.value}")
                if order.offset != "OPEN":
                    _d, cp_warns = record_close_child_progress(
                        symbol_state,
                        direction=order_pos_dir,
                        child_order_id=cid or None,
                        order_id=order.order_id or None,
                        trading_day=pending_day or trading_day,
                        observed_filled=observed_filled,
                        original_qty=_pending_original_qty(pending),
                        terminal=False,
                        filled_known=order_filled_known,
                        plan_id=pending.get("plan_id"),
                        dispatch_pos_qty=pending.get("base_position_qty"),
                    )
                    warnings.extend(cp_warns)
                already_applied = int(pending.get("applied_fill_qty") or 0)
                delta_fill = max(0, observed_filled - already_applied)
                if order.offset == "OPEN" and observed_filled > 0:
                    _record_confirmed_open_fill(pending, order_pos_dir, observed_filled)
                if order.status == OrderStatus.PARTIAL and delta_fill > 0 and trading_day:
                    cur_pos = symbol_state.get("position")
                    will_create_open = (
                        order.offset == "OPEN" and cur_pos is None and not (positions_usable and matching_pos)
                    )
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
                        update_position=will_create_open,
                        order_id=order.order_id or None,
                        cumulative_filled_qty=observed_filled,
                        now_ts=eff_now,
                    )
                    if will_create_open and symbol_state.get("position") is not None:
                        open_just_created_pos = True
                    if order.offset == "OPEN":
                        _sync_open_target_max_from_order_fill(
                            symbol_state,
                            pending=pending,
                            order_side=order.side,
                            confirmed_filled=observed_filled,
                            warnings=warnings,
                            now_ts=eff_now,
                        )
                        record_verified_new_open_evidence(symbol_state, direction=order_pos_dir, qty=observed_filled)
                    pending["applied_fill_qty"] = observed_filled

    if orders_complete:
        warnings.extend(
            _reconcile_late_expired_orders(
                symbol_state,
                contract_id,
                target,
                account,
                matching_pos,
                trading_day=trading_day,
                claimed_order_ids=claimed_order_ids,
                now_ts=now_ts,
            )
        )

    if not positions_usable:
        return warnings

    # Step 3: 2410 position observation sync (never double-deducts fills).
    pending_after = symbol_state.get("pending_order")
    pending_is_open = isinstance(pending_after, dict) and str(pending_after.get("effect") or "").upper() == "OPEN"
    pending_is_reduce = isinstance(pending_after, dict) and str(pending_after.get("effect") or "").upper() == "REDUCE"
    active_opens = active_open_orders_for_contract(account, contract_id) if orders_complete else []
    has_open_in_flight = pending_is_open or bool(active_opens)

    pos = symbol_state.get("position")
    if isinstance(pos, dict):
        normalize_position_quantities(pos)
    cur_pos_owned = position_actual_qty(pos)

    if pos is not None:
        exp_dir = "LONG" if pos.get("direction") == "LONG" else "SHORT"
        matched = [p for p in matching_pos if p.direction == exp_dir]
        plan = get_active_close_plan(symbol_state)
        plan_matches = plan is not None and plan_matches_position(plan, direction=exp_dir)
        if not matched:
            if open_just_created_pos and not had_pos_before:
                # 2410 has not yet caught up to a brand-new OPEN fill created in this same tick.
                return warnings
            matched_filled_reduce = has_matched_filled_reduce_order(
                symbol_state,
                contract_id,
                exp_dir,
                cur_pos_owned,
                account,
            )
            if matched_filled_reduce:
                confirm_drift = True
            elif pos.get("open_aligned_in_2410") is False and (
                (float(time.time() if now_ts is None else now_ts) - float(pos.get("open_filled_at") or 0.0))
                < OPEN_2410_ALIGNMENT_GRACE_SECONDS
            ):
                _reset_confirm_counter(
                    symbol_state,
                    "pos_absent_confirm_count",
                    "last_pos_absent_captured_mono",
                    "last_pos_absent_boot_id",
                )
                warnings.append(f"OPEN_POS_2410_LAG:absent:expected={position_target_max_qty(pos)}")
                confirm_drift = False
            else:
                absent_cnt = _advance_confirm_counter(
                    symbol_state,
                    "pos_absent_confirm_count",
                    "last_pos_absent_captured_mono",
                    "last_pos_absent_boot_id",
                    captured_mono,
                )
                # If close_plan still intends to hold a protected remainder (T > 0 and E > 0),
                # never silently turn the cycle into an untracked orphan on a 2410 gap without proof.
                plan_protects_remainder = (
                    plan_matches
                    and plan is not None
                    and int(plan.get("target_qty") or 0) > 0
                    and (plan_effective_remaining(plan) or 0) > 0
                )
                confirm_drift = (absent_cnt >= _DRIFT_NO_POS_CONFIRM_THRESHOLD) and not plan_protects_remainder
                if not confirm_drift:
                    warnings.append(
                        f"STATE_DRIFT_NO_POS_PENDING:{contract_id}:{exp_dir}:{absent_cnt}/{_DRIFT_NO_POS_CONFIRM_THRESHOLD}"
                    )
                    _logger.warning(
                        "Position absent (awaiting confirm %s/%s): cid=%s dir=%s prev_qty=%s pos_len=%s lvm=%s equity=%s available=%s orders_complete=%s",
                        absent_cnt,
                        _DRIFT_NO_POS_CONFIRM_THRESHOLD,
                        contract_id,
                        exp_dir,
                        cur_pos_owned,
                        len(account.positions or ()),
                        extra.get("positions_lvm_count"),
                        account.equity,
                        account.available,
                        orders_complete,
                    )
            if confirm_drift:
                if not matched_filled_reduce:
                    _logger.warning(
                        "Position drift confirmed: cid=%s dir=%s prev_qty=%s pos_len=%s lvm=%s equity=%s available=%s orders_complete=%s",
                        contract_id,
                        exp_dir,
                        cur_pos_owned,
                        len(account.positions or ()),
                        extra.get("positions_lvm_count"),
                        account.equity,
                        account.available,
                        orders_complete,
                    )
                    symbol_state["last_drift_no_pos_mono"] = time.monotonic()
                    _reset_confirm_counter(
                        symbol_state,
                        "post_drift_untracked_confirm_count",
                        "last_post_drift_untracked_captured_mono",
                        "last_post_drift_untracked_boot_id",
                    )
                    warnings.append(f"STATE_DRIFT_NO_POS:{contract_id}:{exp_dir}")
                symbol_state["position"] = None
                symbol_state["position_cycle_id"] = None
                _reset_confirm_counter(
                    symbol_state,
                    "pos_absent_confirm_count",
                    "last_pos_absent_captured_mono",
                    "last_pos_absent_boot_id",
                )
                _reset_confirm_counter(
                    symbol_state,
                    "same_dir_excess_confirm_count",
                    "last_excess_confirm_captured_mono",
                    "last_excess_confirm_boot_id",
                )
                _reset_confirm_counter(
                    symbol_state,
                    "open_shrink_confirm_count",
                    "last_open_shrink_captured_mono",
                    "last_open_shrink_boot_id",
                )
                if not pending_is_open:
                    symbol_state["last_open_target"] = None
                if plan_matches:
                    warnings.extend(
                        reconcile_close_plan_position_observation(
                            symbol_state,
                            direction=exp_dir,
                            observed_pos_qty=0,
                            has_active_pending=(pending_after is not None),
                        )
                    )
        else:
            _reset_confirm_counter(
                symbol_state,
                "pos_absent_confirm_count",
                "last_pos_absent_captured_mono",
                "last_pos_absent_boot_id",
            )
            symbol_state.pop("last_drift_no_pos_mono", None)
            _reset_confirm_counter(
                symbol_state,
                "post_drift_untracked_confirm_count",
                "last_post_drift_untracked_captured_mono",
                "last_post_drift_untracked_boot_id",
            )
            actual_qty = int(matched[0].total_qty)
            prev_actual = position_actual_qty(pos)
            target_max = position_target_max_qty(pos)
            if actual_qty != prev_actual:
                warnings.append(f"QTY_SYNC:{prev_actual}->{actual_qty}")
                pos["actual_qty"] = actual_qty
            if plan_matches:
                warnings.extend(
                    reconcile_close_plan_position_observation(
                        symbol_state,
                        direction=exp_dir,
                        observed_pos_qty=actual_qty,
                        has_active_pending=(pending_after is not None),
                    )
                )
                # Refresh target_max after close_plan reconciliation
                target_max = position_target_max_qty(pos)
            plan_after = get_active_close_plan(symbol_state)
            plan_unaligned_lag = (
                plan_after is not None
                and plan_matches_position(plan_after, direction=exp_dir)
                and str(plan_after.get("status") or "") in {"SATISFIED", "RECONCILING"}
                and not plan_after.get("aligned_after_satisfied")
                and (plan_after.get("base_qty") is None or actual_qty <= int(plan_after["base_qty"]))
            )
            if actual_qty < target_max:
                if orders_complete and not has_open_in_flight and not pending_is_reduce:
                    # External/manual reduction shrinks strategy upper cap so we never auto-reopen.
                    # Never infer external reduction from a conflicting 0-qty row, on the same frame
                    # an own REDUCE order just terminated, or while a freshly filled OPEN has not yet
                    # aligned in 2410 (guarded by a bounded 15s grace window + 2-frame confirm, and
                    # released immediately if 2412 shows a verified external close trade).
                    if actual_qty > 0 and not reduce_terminated_this_step:
                        allow_shrink = True
                        if pos.get("open_aligned_in_2410") is False:
                            eff_now_step = float(time.time() if now_ts is None else now_ts)
                            raw_filled_at = pos.get("open_filled_at")
                            try:
                                open_filled_at = float(raw_filled_at) if raw_filled_at is not None else eff_now_step
                            except (TypeError, ValueError):
                                open_filled_at = eff_now_step
                            grace_elapsed = (eff_now_step - open_filled_at) >= OPEN_2410_ALIGNMENT_GRACE_SECONDS
                            if not grace_elapsed:
                                allow_shrink = False
                                _reset_confirm_counter(
                                    symbol_state,
                                    "open_shrink_confirm_count",
                                    "last_open_shrink_captured_mono",
                                    "last_open_shrink_boot_id",
                                )
                                warnings.append(f"OPEN_POS_2410_LAG:actual={actual_qty}<expected={target_max}")
                            else:
                                shrink_cnt = _advance_confirm_counter(
                                    symbol_state,
                                    "open_shrink_confirm_count",
                                    "last_open_shrink_captured_mono",
                                    "last_open_shrink_boot_id",
                                    captured_mono,
                                )
                                if shrink_cnt < _OPEN_SHRINK_CONFIRM_THRESHOLD:
                                    allow_shrink = False
                                    warnings.append(
                                        f"OPEN_POS_2410_LAG:actual={actual_qty}<expected={target_max}:confirm={shrink_cnt}/{_OPEN_SHRINK_CONFIRM_THRESHOLD}"
                                    )
                                else:
                                    pos["open_aligned_in_2410"] = True
                                    _reset_confirm_counter(
                                        symbol_state,
                                        "open_shrink_confirm_count",
                                        "last_open_shrink_captured_mono",
                                        "last_open_shrink_boot_id",
                                    )
                        if allow_shrink:
                            if plan_after is not None and plan_matches_position(plan_after, direction=exp_dir):
                                eff_rem_now = plan_effective_remaining(plan_after)
                                if eff_rem_now is not None and actual_qty < eff_rem_now:
                                    record_external_reduce(
                                        symbol_state,
                                        direction=exp_dir,
                                        qty=eff_rem_now - actual_qty,
                                        inferred=True,
                                    )
                            pos["target_max_qty"] = actual_qty
                            warnings.append(f"TARGET_MAX_SHRUNK:{target_max}->{actual_qty}")
                    elif (
                        actual_qty == 0
                        and plan_after is not None
                        and plan_matches_position(plan_after, direction=exp_dir)
                    ):
                        eff_rem_now = plan_effective_remaining(plan_after)
                        if eff_rem_now is not None and eff_rem_now > 0:
                            warnings.append(f"CLOSE_PLAN_QTY_CONFLICT:ZERO_ROW_WITH_EXPECTED:{eff_rem_now}")
                symbol_state["same_dir_excess_confirm_count"] = 0
                symbol_state.pop("last_excess_confirm_captured_mono", None)
                symbol_state.pop("last_excess_confirm_boot_id", None)
            elif actual_qty > target_max:
                if pos.get("open_aligned_in_2410") is False and actual_qty >= int(
                    pos.get("open_expected_qty") or target_max
                ):
                    pos["open_aligned_in_2410"] = True
                _reset_confirm_counter(
                    symbol_state,
                    "open_shrink_confirm_count",
                    "last_open_shrink_captured_mono",
                    "last_open_shrink_boot_id",
                )
                if plan_unaligned_lag:
                    # 2410 is still showing stale pre-fill quantity after a satisfied close_plan.
                    # Do NOT treat stale lag as broker excess or advance same_dir_excess_confirm_count.
                    symbol_state["same_dir_excess_confirm_count"] = 0
                    symbol_state.pop("last_excess_confirm_captured_mono", None)
                    symbol_state.pop("last_excess_confirm_boot_id", None)
                else:
                    # Never inflate target_max_qty to match broker excess; confirm across consecutive independent snapshots.
                    warnings.append(f"SAME_DIR_EXCESS:actual={actual_qty}>target_max={target_max}")
                    if orders_scope_all and not has_open_in_flight:
                        prev_boot = symbol_state.get("last_excess_confirm_boot_id")
                        same_boot = prev_boot == _PROCESS_BOOT_ID
                        prev_mono = symbol_state.get("last_excess_confirm_captured_mono")
                        if captured_mono is not None and same_boot and prev_mono == captured_mono:
                            pass
                        else:
                            prev_cnt = (
                                int(symbol_state.get("same_dir_excess_confirm_count") or 0)
                                if (same_boot or not prev_boot)
                                else 0
                            )
                            symbol_state["same_dir_excess_confirm_count"] = prev_cnt + 1
                            symbol_state["last_excess_confirm_boot_id"] = _PROCESS_BOOT_ID
                            if captured_mono is not None:
                                symbol_state["last_excess_confirm_captured_mono"] = captured_mono
                            else:
                                symbol_state.pop("last_excess_confirm_captured_mono", None)
                    else:
                        symbol_state["same_dir_excess_confirm_count"] = 0
                        symbol_state.pop("last_excess_confirm_captured_mono", None)
                        symbol_state.pop("last_excess_confirm_boot_id", None)
            else:
                if pos.get("open_aligned_in_2410") is False and actual_qty >= int(
                    pos.get("open_expected_qty") or target_max
                ):
                    pos["open_aligned_in_2410"] = True
                _reset_confirm_counter(
                    symbol_state,
                    "open_shrink_confirm_count",
                    "last_open_shrink_captured_mono",
                    "last_open_shrink_boot_id",
                )
                symbol_state["same_dir_excess_confirm_count"] = 0
                symbol_state.pop("last_excess_confirm_captured_mono", None)
                symbol_state.pop("last_excess_confirm_boot_id", None)
    else:
        # Flat position (or just cleared after verified full close): reconcile any lingering close_plan against 2410.
        plan_flat = get_active_close_plan(symbol_state)
        if plan_flat is not None:
            p_dir = str(plan_flat.get("direction") or "").upper()
            obs_plan_qty = sum(int(p.total_qty) for p in matching_pos if p.direction == p_dir and int(p.total_qty) > 0)
            warnings.extend(
                reconcile_close_plan_position_observation(
                    symbol_state,
                    direction=p_dir,
                    observed_pos_qty=obs_plan_qty,
                    has_active_pending=(pending_after is not None),
                )
            )
        if matching_pos:
            symbol_state["same_dir_excess_confirm_count"] = 0
            symbol_state.pop("last_excess_confirm_captured_mono", None)
            symbol_state.pop("last_excess_confirm_boot_id", None)
            target_meta = symbol_state.get("last_open_target") or (symbol_state.get("pending_order") or {}).get(
                "target"
            )
            adopted = next(
                (p for p in matching_pos if target_meta and p.direction == target_meta.get("direction")),
                None,
            )
            if adopted is not None and target_meta is not None:
                adopted_actual = int(adopted.total_qty)
                try:
                    adopted_cap = max(1, int(target_meta.get("quantity") or adopted_actual))
                except (TypeError, ValueError):
                    adopted_cap = adopted_actual
                confirmed_open_qty = confirmed_open_fill_by_dir.get(adopted.direction, 0)
                if (
                    isinstance(pending_after, dict)
                    and str(pending_after.get("effect") or "").upper() == "OPEN"
                    and str(pending_after.get("direction") or "").upper() == adopted.direction
                ):
                    p_filled = int(pending_after.get("filled_qty") or 0)
                    p_intended = _pending_original_qty(pending_after)
                    p_capped = min(p_filled, p_intended) if p_intended > 0 else p_filled
                    confirmed_open_qty = max(confirmed_open_qty, p_capped)
                # Never inflate target_max_qty past the strategy's intended entry quantity,
                # while preserving confirmed OPEN fill quantity when 2410 lags behind 2411/2412.
                adopted_target_max = min(adopted_cap, max(adopted_actual, confirmed_open_qty))
                adopted_pos: dict[str, Any] = {
                    "direction": adopted.direction,
                    "target_max_qty": adopted_target_max,
                    "actual_qty": adopted_actual,
                    "theory": str(target_meta["theory"]),
                    "stop": str(target_meta["stop"]),
                    "profit": str(target_meta["profit"]),
                    "peak": "0",
                    "protected": False,
                    "half_stage": 0,
                    "exit_target": None,
                    "entry_kind": target_meta.get("entry_kind") or "NORMAL_ENTRY",
                }
                if adopted_target_max > adopted_actual:
                    mark_position_open_unaligned(
                        adopted_pos,
                        expected_qty=adopted_target_max,
                        now_ts=float(time.time() if now_ts is None else now_ts),
                        symbol_state=symbol_state,
                    )
                symbol_state["position"] = adopted_pos
                if not symbol_state.get("position_cycle_id"):
                    symbol_state["position_cycle_id"] = f"cyc-{contract_id}"
            else:
                plan_now = get_active_close_plan(symbol_state)
                is_residual_conflict = (
                    plan_now is not None
                    and str(plan_now.get("status") or "") in {"SATISFIED", "RECONCILING"}
                    and int(plan_now.get("target_qty") or 0) == 0
                    and not plan_now.get("aligned_after_satisfied")
                )
                if not is_residual_conflict and full_close_terminal_this_step is None:
                    warnings.append(f"UNTRACKED_POS:{contract_id}:{len(matching_pos)}")
                    if symbol_state.get("last_drift_no_pos_mono") is not None:
                        _advance_confirm_counter(
                            symbol_state,
                            "post_drift_untracked_confirm_count",
                            "last_post_drift_untracked_captured_mono",
                            "last_post_drift_untracked_boot_id",
                            captured_mono,
                        )
        else:
            symbol_state["same_dir_excess_confirm_count"] = 0
            _reset_confirm_counter(
                symbol_state,
                "pos_absent_confirm_count",
                "last_pos_absent_captured_mono",
                "last_pos_absent_boot_id",
            )
            _reset_confirm_counter(
                symbol_state,
                "post_drift_untracked_confirm_count",
                "last_post_drift_untracked_captured_mono",
                "last_post_drift_untracked_boot_id",
            )
            _reset_confirm_counter(
                symbol_state,
                "open_shrink_confirm_count",
                "last_open_shrink_captured_mono",
                "last_open_shrink_boot_id",
            )

    return warnings
