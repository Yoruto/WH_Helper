"""Market context, symbol config defaults, day-roll, and stop helpers for Strategy Core runtime."""

from __future__ import annotations

from datetime import date, datetime, timedelta, timezone
from decimal import Decimal, ROUND_CEILING, ROUND_FLOOR
from typing import Any

from contracts import AccountSnapshot, MarketQuote
from strategy_core.domain.values import decimal_text
from strategy_core.dsv.business_statistics import reduce_stops
from strategy_core.dsv.transition import price_value
from strategy_core.market.ctp_adapter import snapshot_to_dsv_tick
from strategy_core.scheduling import TradingCalendar, is_night_session, resolve_session_window

_BEIJING = timezone(timedelta(hours=8))


def resolve_contract_id(spec: dict[str, Any]) -> str:
    """Resolve canonical contract_id from symbol config (with legacy fallback)."""
    cid = spec.get("contract_id") or spec.get("ctp_code")
    if not cid:
        raise ValueError("Symbol spec must define 'contract_id' (or legacy 'ctp_code')")
    return str(cid)


def build_market_context(
    snap: AccountSnapshot,
    tick: dict[str, Any],
    *,
    session_open: str,
    session_close: str,
    multiplier: str,
    margin_per_lot: str | None = None,
    opening_session: bool = True,
    entry_close: str | None = None,
    liquidation_at: str | None = None,
    pending_margin: str = "0",
    symbol_margin: str | None = "0",
    wall_reads: dict[str, str] | None = None,
    morning_open_price: str | None = None,
    days_to_expiry: int | None = None,
    open_min_order_qty: int | None = None,
) -> dict[str, Any]:
    """Combine normalized AccountSnapshot with live tick into a dsv_core market dict."""
    ctx: dict[str, Any] = {
        "tick": tick,
        "session_open": session_open,
        "session_close": session_close,
        "entry_close": entry_close if entry_close is not None else session_close,
        "liquidation_at": liquidation_at,
        "opening_session": opening_session,
        "available": str(snap.available) if snap.available is not None else None,
        "equity": str(snap.equity) if snap.equity is not None else None,
        "risk_ratio": str(snap.risk_ratio) if snap.risk_ratio is not None else None,
        "margin": str(snap.margin) if snap.margin is not None else None,
        "frozen_margin": str(snap.frozen_margin) if snap.frozen_margin is not None else None,
        "pending_margin": pending_margin,
        "symbol_margin": symbol_margin,
        "multiplier": multiplier,
        "margin_per_lot": margin_per_lot,
    }
    if wall_reads is not None:
        ctx["wall_reads"] = dict(wall_reads)
    if morning_open_price is not None:
        ctx["morning_open_price"] = str(morning_open_price)
    if days_to_expiry is not None:
        ctx["days_to_expiry"] = int(days_to_expiry)
    if open_min_order_qty is not None and int(open_min_order_qty) > 1:
        ctx["open_min_order_qty"] = int(open_min_order_qty)
    return ctx


def _resolve_days_to_expiry(
    frame: dict[str, Any],
    spec: dict[str, Any],
    trading_day: str | None,
) -> int | None:
    """Resolve contract days_to_expiry from explicit frame/spec field or expiry_date."""
    raw = frame.get("days_to_expiry")
    if raw is None:
        raw = spec.get("days_to_expiry")
    if raw is not None:
        try:
            return int(raw)
        except (TypeError, ValueError):
            return None
    expiry_date = spec.get("expiry_date")
    if expiry_date and trading_day:
        try:
            return (date.fromisoformat(str(expiry_date)) - date.fromisoformat(str(trading_day))).days
        except ValueError:
            return None
    return None


def _canonical_policy_market(tick: dict[str, Any]) -> dict[str, Any]:
    def _canon(v: Any) -> str | None:
        if v is None:
            return None
        d = Decimal(str(v))
        ts = tick.get("tick_size")
        if ts:
            d = (d / Decimal(str(ts))).to_integral_value() * Decimal(str(ts))
        return decimal_text(d)

    raw_quality = tick.get("quality")
    reject_reason = tick.get("reject_reason")
    if reject_reason or raw_quality == "INVALID":
        policy_quality = "INVALID"
        policy_complete = False
    elif raw_quality is None or str(raw_quality) in {"VALID", "CONTIGUOUS"}:
        policy_quality = "CONTIGUOUS"
        policy_complete = bool(tick.get("complete", True)) if "complete" in tick else True
    else:
        policy_quality = str(raw_quality)
        policy_complete = bool(tick.get("complete", False)) if "complete" in tick else False

    if "fresh" in tick:
        policy_fresh = bool(tick.get("fresh"))
    elif "native_time" in tick and tick.get("native_time") is None:
        policy_fresh = False
    else:
        policy_fresh = True

    return {
        "last": _canon(tick.get("last")),
        "bid1": _canon(tick.get("bid1")),
        "ask1": _canon(tick.get("ask1")),
        "tick_size": _canon(tick.get("tick_size")),
        "lower_limit": _canon(tick.get("lower_limit")),
        "upper_limit": _canon(tick.get("upper_limit")),
        "complete": policy_complete,
        "fresh": policy_fresh,
        "is_trading": bool(tick.get("is_trading", True)) if "is_trading" in tick else True,
        "quality": policy_quality,
    }


def _align_price_for_side(value: Any, tick_size: Any, side: str) -> str | None:
    """Align a reference price to tick_size using Decimal (BUY down, SELL up)."""
    if value is None or tick_size is None:
        return None
    try:
        dec_val = Decimal(str(value))
        dec_tick = Decimal(str(tick_size))
    except Exception:
        return None
    if not dec_val.is_finite() or dec_val <= 0 or not dec_tick.is_finite() or dec_tick <= 0:
        return None
    rounding = ROUND_FLOOR if side == "BUY" else ROUND_CEILING
    aligned = (dec_val / dec_tick).to_integral_value(rounding=rounding) * dec_tick
    if aligned <= 0:
        return None
    return decimal_text(aligned)


def _build_entry_price_contexts(
    target: dict[str, Any],
    *,
    side: str,
    tick: dict[str, Any],
    wall_dt: datetime,
) -> tuple[str, dict[str, Any] | None, str | None]:
    """Build single-mode ``select_price`` contexts aligned with OnlineTrader controller.

    Returns ``(target_mode, contexts, error_reason)``.
    """
    mode = str(target.get("mode") or "ACTIVE").upper()
    if mode not in {"CAP", "PASSIVE"}:
        return "ACTIVE", None, None

    raw_context_at = target.get("context_at")
    if raw_context_at is None:
        return mode, None, "ENTRY_PRICE_CONTEXT_MISSING"
    try:
        context_ts = float(raw_context_at)
    except (TypeError, ValueError):
        return mode, None, "ENTRY_PRICE_CONTEXT_INVALID"
    age_ms = max(0, int((wall_dt.timestamp() - context_ts) * 1000))

    ref_key = "cap" if mode == "CAP" else "theory"
    ctx_field = "cap" if mode == "CAP" else "level"
    aligned_ref = _align_price_for_side(target.get(ref_key), tick.get("tick_size"), side)
    if aligned_ref is None:
        return mode, None, "ENTRY_PRICE_REF_INVALID"

    return mode, {mode: {"side": side, "age_ms": age_ms, ctx_field: aligned_ref}}, None


def _increment_daily_order_count(state: dict[str, Any], trading_day: str) -> None:
    if state.get("daily_orders_date") != trading_day:
        state["daily_orders_date"] = trading_day
        state["daily_orders_count"] = 0
    state["daily_orders_count"] = int(state.get("daily_orders_count", 0)) + 1


def _daily_orders_exhausted(state: dict[str, Any], settings: dict[str, Any], trading_day: str) -> bool:
    limit = int(settings.get("max_daily_orders", 0) or 0)
    if limit <= 0:
        return False
    if state.get("daily_orders_date") != trading_day:
        return False
    return int(state.get("daily_orders_count", 0)) >= limit


_DEFAULT_TRADE_SETTINGS: dict[str, Any] = {
    "aggressive_mode": False,
    "passive_entry_first": False,
    "max_risk_ratio": "0.85",
    "total_margin_cap": "0.7",
    "risk_per_trade_ratio": "0.002",
    "max_volume": 30,
    "min_one_lot_fallback": True,
    "max_daily_orders": 200,
    "max_net_loss_stops": 2,
    "consecutive_loss_stop_enabled": True,
    "max_consecutive_loss_stops": 2,
    "month_stop_days": 4,
    "max_symbols_enabled": False,
    "max_symbols_on": 4,
    "limit_fallback_ratio": "0.01",
    "participate_auction": False,
    "no_open_after_open": False,
    "no_open_after_open_minutes": "5",
    "no_open_before_close_minutes": "10",
    "close_before_seconds": 90,
    "max_quote_age_seconds": "0",
    "min_days_to_expiry": 5,
    "geometry_filter_enabled": True,
    "first_minute_jump_block_enabled": True,
    "first_minute_hysteresis_enabled": True,
    "first_minute_observation_seconds": "60",
    "first_minute_hysteresis_ticks": "1.5",
    "morning_open_gap_block_enabled": True,
    "morning_open_gap_ratio": "0.03",
    "near_limit_block_enabled": True,
    "near_limit_ratio": "0.01",
    "take_profit_limit_block_enabled": True,
    "stop_cooldown_enabled": False,
    "stop_cooldown_minutes": 5,
    "require_trigger_update": False,
    "no_chase_after_act": True,
    "chase_window_minutes": "1",
    "chase_slip_ratio": "0.05",
    "entry_slip_ratio": "0.03",
    "open_jump_block_ratio": "0.8",
    "protect_80_enabled": True,
    "protect_80_ratio": "0.8",
    "protect_keep_ratio": "0.5",
    "protect_stop_day": True,
    "stop_day_on_trailing": True,
    "stop_day_on_profit": True,
    "half_close_enabled": False,
    "half_stage2": False,
    "half_stage2_trigger_ratio": "0.6",
    "half_pullback_close": False,
    "trailing_activate_ratio": "0.8",
    "trailing_pullback_ratio": "0.1",
    "continuation_entry": True,
    "cont_stop_day_stop": True,
    "continuation_ignore_no_open": False,
    "pending_cancel_seconds": 30,
}


def _effective_settings(settings: dict[str, Any]) -> dict[str, Any]:
    return _DEFAULT_TRADE_SETTINGS | settings


def default_trade_settings() -> dict[str, Any]:
    """Return a copy of the default DSV trade settings."""
    return dict(_DEFAULT_TRADE_SETTINGS)


_DEFAULT_SYMBOL_SPEC: dict[str, Any] = {
    "hysteresis_points": "0",
    "half_close_ratio": "0.5",
    "order_volume": 0,
}


def default_symbol_spec() -> dict[str, Any]:
    """Return a copy of the single-source default DSV per-symbol parameters."""
    return dict(_DEFAULT_SYMBOL_SPEC)


def _effective_spec(spec: dict[str, Any]) -> dict[str, Any]:
    out = dict(spec)
    for k, v in _DEFAULT_SYMBOL_SPEC.items():
        out.setdefault(k, v)
    return out


def _roll_day_if_needed(
    state: dict[str, Any],
    trading_day: str | None,
    *,
    allow_reset: bool = True,
    is_live_roll: bool = False,
) -> None:
    if not allow_reset or not trading_day:
        return
    prev_day = state.get("trading_day")
    if prev_day is None:
        state["trading_day"] = trading_day
        return
    if trading_day <= prev_day:
        return
    state["trading_day"] = trading_day
    state["last_signal_bar"] = None
    state["last_order_ms"] = None
    state["last_order_direction"] = None
    state["target_count"] = 0
    state["net_loss"] = "0"
    state["day_stop"] = False
    state["day_stop_reason"] = None
    state["stop_streak"] = 0
    state["continuation_attempted"] = False
    state["continuation_stopped"] = False
    state["night_had_open_fill"] = False
    state["night_reference"] = None
    state["learned_min_open_qty"] = None
    if is_live_roll:
        # Process rolled live into a brand-new trading day; never backfill stale broker trades into it.
        state["startup_inferred_day"] = trading_day
        state["startup_inferred_source"] = "live_roll"
    else:
        # Cold start loading a previous day's state must still run today's startup inference.
        state["startup_inferred_day"] = None
        state["startup_inferred_source"] = None
    state["consecutive_rejects"] = 0
    state["reject_cooldown_until"] = None
    state["pre_send_retry_streak"] = 0
    state["pre_send_cooldown_until"] = None
    state["reduce_pre_send_retry_streak"] = 0
    state["reduce_pre_send_cooldown_until"] = None
    state["opening_observation_start"] = None
    state["open_half_reached"] = False
    state["need_hyst"] = False
    state["hyst_armed"] = False
    state["expiry_days_checked"] = None
    pending_cur = state.get("pending_order")
    has_open_pending = isinstance(pending_cur, dict) and str(pending_cur.get("effect") or "").upper() == "OPEN"
    if state.get("position") is None and not has_open_pending:
        state["last_open_target"] = None


def _update_night_reference(
    state: dict[str, Any],
    tick: dict[str, Any],
    eff_open: str,
    eff_close: str,
    trading_day: str | None = None,
) -> None:
    open_dt = datetime.fromisoformat(eff_open)
    if is_night_session(open_dt):
        if tick.get("quality") == "INVALID" or tick.get("reject_reason"):
            return
        native_time = tick.get("native_time")
        if not native_time:
            return
        nt_dt = datetime.fromisoformat(native_time)
        close_dt = datetime.fromisoformat(eff_close)
        if not (open_dt <= nt_dt < close_dt):
            return
        last, high, low = (price_value(tick.get(k)) for k in ("last", "day_high", "day_low"))
        if None in (last, high, low) or not (low <= last <= high):
            return
        night = state.get("night_reference")
        same_day = night is not None and (trading_day is None or night.get("trading_day") in (None, trading_day))
        if night is None or not same_day:
            state["night_reference"] = {
                "trading_day": trading_day,
                "native_time": native_time,
                "high": str(tick["day_high"]),
                "low": str(tick["day_low"]),
                "last": str(tick["last"]),
                "complete": False,
            }
        elif not night.get("complete"):
            if trading_day is not None and night.get("trading_day") is None:
                night["trading_day"] = trading_day
            if nt_dt >= datetime.fromisoformat(night["native_time"]):
                night["native_time"] = native_time
                night["last"] = str(tick["last"])
            night["high"] = decimal_text(max(Decimal(str(tick["day_high"])), Decimal(str(night["high"]))))
            night["low"] = decimal_text(min(Decimal(str(tick["day_low"])), Decimal(str(night["low"]))))
    else:
        night = state.get("night_reference")
        if night is not None:
            night_day = night.get("trading_day")
            if trading_day is not None and night_day is not None and night_day != trading_day:
                state["night_reference"] = None
            elif not night.get("complete"):
                night["complete"] = True


def _apply_reduce_stops(
    state: dict[str, Any],
    contract_id: str,
    trading_day: str,
    spec: dict[str, Any],
    settings: dict[str, Any],
    calendar: TradingCalendar | None,
) -> dict[str, Any]:
    cal_days: list[str] = []
    if calendar is not None:
        raw_contracts = getattr(calendar, "_contracts", None)
        if raw_contracts:
            cal_days = sorted(
                {
                    str(sess.trading_day)
                    for _cid, sessions in raw_contracts
                    for sess in sessions
                    if getattr(sess, "trading_day", None)
                }
            )
        else:
            cal_days = sorted(
                {str(rec.get("trading_day")) for rec in getattr(calendar, "_records", []) if rec.get("trading_day")}
            )
    res = reduce_stops(
        contract_id,
        trading_day,
        loss=Decimal(str(state.get("net_loss") or "0")),
        stop_streak=int(state.get("stop_streak") or 0),
        continuation_stopped=bool(state.get("continuation_stopped")),
        day_stopped=bool(state.get("day_stop")),
        day_stopped_reason=state.get("day_stop_reason"),
        history=list(state.get("stop_days") or []),
        month_stop=state.get("month_stop"),
        calendar=cal_days,
        stop_offset=spec.get("stop_offset", "1"),
        trade=settings,
    )
    st = res["state"]
    if state.get("day_stop") and st["day_stopped"]:
        st["day_stopped_reason"] = state.get("day_stop_reason")
    state["day_stop"] = st["day_stopped"]
    state["day_stop_reason"] = st["day_stopped_reason"]
    state["stop_days"] = st["stop_days"]
    state["month_stop"] = st["month_stop"]
    return res


def _normalize_quote_day(raw_day: Any) -> str | None:
    text = str(raw_day or "").strip()
    if not text:
        return None
    if len(text) == 8 and text.isdigit():
        text = f"{text[:4]}-{text[4:6]}-{text[6:8]}"
    try:
        return date.fromisoformat(text[:10]).isoformat()
    except ValueError:
        return None


def _parse_quote_bj_time(raw_time: Any) -> datetime | None:
    text = str(raw_time or "").strip()
    if not text:
        return None
    try:
        dt = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return None
    if dt.utcoffset() is None:
        dt = dt.replace(tzinfo=_BEIJING)
    return dt.astimezone(_BEIJING)


def evaluate_quote_admissibility(
    quote: Any,
    *,
    session_trading_day: str | None = None,
    now_dt: datetime | None = None,
    max_quote_age_seconds: float = 0.0,
    future_skew_seconds: float = 5.0,
    contract_id: str | None = None,
    calendar: TradingCalendar | None = None,
) -> tuple[bool, str | None]:
    """Single authoritative gate determining whether a quote may drive price decisions or caches.

    Checks quality, reject_reason, presence/parseability of source time, trading-day alignment
    (allowing night-session calendar dates strictly prior to ``session_trading_day``),
    future timestamp skew, and optional max age.
    """
    if isinstance(quote, dict):
        quality = quote.get("quality", "VALID")
        reject_reason = quote.get("reject_reason")
        raw_time = quote.get("source_time_utc") or quote.get("native_time")
        raw_trading_day = quote.get("trading_day")
    else:
        quality = getattr(quote, "quality", "VALID")
        reject_reason = getattr(quote, "reject_reason", None)
        raw_time = getattr(quote, "source_time_utc", None) or getattr(quote, "native_time", None)
        raw_trading_day = getattr(quote, "trading_day", None)

    if quality == "INVALID":
        return False, str(reject_reason or "QUOTE_INVALID")
    if reject_reason:
        return False, str(reject_reason)

    quote_dt = _parse_quote_bj_time(raw_time)
    if quote_dt is None:
        return False, "QUOTE_SOURCE_TIME_MISSING"

    eff_sess_day = _normalize_quote_day(session_trading_day)
    quote_day = _normalize_quote_day(raw_trading_day)
    if eff_sess_day is not None:
        if quote_day is not None and quote_day != eff_sess_day:
            return False, "QUOTE_TRADING_DAY_MISMATCH"
        sess_date = date.fromisoformat(eff_sess_day)
        q_date = quote_dt.date()
        if quote_dt.hour >= 18:
            if q_date >= sess_date:
                return False, "QUOTE_TRADING_DAY_MISMATCH"
            if contract_id:
                q_sess = resolve_session_window(contract_id, quote_dt, calendar=calendar)
                if q_sess.trading_day != eff_sess_day:
                    return False, "QUOTE_TRADING_DAY_MISMATCH"
        elif quote_dt.hour < 8:
            if q_date > sess_date:
                return False, "QUOTE_TRADING_DAY_MISMATCH"
            if contract_id:
                q_sess = resolve_session_window(contract_id, quote_dt, calendar=calendar)
                if q_sess.trading_day != eff_sess_day:
                    return False, "QUOTE_TRADING_DAY_MISMATCH"
        else:
            if q_date != sess_date:
                return False, "QUOTE_TRADING_DAY_MISMATCH"

    if now_dt is not None:
        now_bj = now_dt.astimezone(_BEIJING) if now_dt.utcoffset() is not None else now_dt.replace(tzinfo=_BEIJING)
        delta_sec = (now_bj - quote_dt.replace(microsecond=0)).total_seconds()
        if future_skew_seconds >= 0 and delta_sec < -float(future_skew_seconds):
            return False, "QUOTE_FUTURE_TIME"
        if max_quote_age_seconds > 0 and delta_sec > float(max_quote_age_seconds):
            return False, "QUOTE_AGE"

    return True, None
