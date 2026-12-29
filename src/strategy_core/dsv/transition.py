"""Ordinary-session decisions for the DSV round contract."""

from datetime import datetime, timedelta, timezone
from contracts.instruments import get_min_open_volume
from strategy_core.dsv.business_statistics import daily_loss_stop_evaluation
from strategy_core.dsv.entry_rules import (
    continuation_direction,
    geometry_limit,
    hysteresis_ready,
    opening_jump_block,
    trigger_prices,
)
from strategy_core.dsv.protection_rules import half_close_target, trailing_floor
from strategy_core.dsv.sizing_rules import auto_lots, margin_lots

_BEIJING = timezone(timedelta(hours=8))


def price_value(value):
    if value is None or value == "NaN":
        return None
    number = float(value)
    return number if number > 0 else None


def entry_price(tick, direction, mode, cap):
    buy = direction == "LONG"
    opponent = price_value(tick.get("ask1" if buy else "bid1"))
    last = price_value(tick.get("last"))
    leading = opponent or last
    if mode == "PASSIVE":
        return cap
    if mode == "CAP" and leading is not None:
        return min(leading, cap) if buy else max(leading, cap)
    return leading or price_value(tick.get("upper_limit" if buy else "lower_limit"))


def _lots(market, settings, spec, active_symbols):
    available = market.get("available")
    if available is None:
        return None
    available = float(available)
    per_lot = price_value(market.get("margin_per_lot"))
    multiplier = price_value(market.get("multiplier"))
    if per_lot is None:
        if multiplier is None:
            return None
        per_lot = price_value(market["tick"]["last"]) * multiplier * 0.15
    limit = settings["max_volume"]
    contract_id = spec.get("contract_id") or spec.get("ctp_code") or market.get("contract_id")
    min_open = max(
        1,
        int(market.get("min_order_qty") or 1),
        int(market.get("open_min_order_qty") or 1),
        get_min_open_volume(contract_id),
    )
    if spec["order_volume"]:
        desired = max(int(spec["order_volume"]), min_open)
        affordable = min(limit, margin_lots(available, per_lot))
        return desired if desired <= affordable else 0

    keys = ("equity", "risk_ratio", "margin", "frozen_margin", "pending_margin", "symbol_margin")
    if multiplier is None or any(market.get(key) is None for key in keys):
        return None
    equity, risk_ratio, margin, frozen, pending, used_symbol = (float(market[key]) for key in keys)
    risk_cap = min(float(settings["max_risk_ratio"]), float(settings["total_margin_cap"]), 1.0)
    if risk_ratio >= risk_cap:
        return 0
    all_budget = equity * risk_cap - (margin + frozen + pending)
    symbol_budget = equity * (risk_cap / active_symbols) - used_symbol
    budget = symbol_budget if settings["aggressive_mode"] else min(symbol_budget, all_budget)
    ratio = float(settings["risk_per_trade_ratio"])
    risk_quantity = margin_lots(equity * ratio, float(spec["stop_offset"]) * multiplier)
    allowed = auto_lots(
        margin_lots(min(available, budget), per_lot),
        limit,
        aggressive=settings["aggressive_mode"],
        risk_enabled=ratio > 0,
        risk_quantity=risk_quantity,
    )
    if allowed == 0 and settings["min_one_lot_fallback"]:
        return min_open if (min_open <= limit and margin_lots(min(available, all_budget), per_lot) >= min_open) else 0
    if 0 < allowed < min_open:
        return min_open if (min_open <= limit and margin_lots(min(available, all_budget), per_lot) >= min_open) else 0
    return allowed


def _clock(frame, market, name):
    return datetime.fromisoformat(market.get("wall_reads", {}).get(name, frame["wall_time"]))


def _profit_activation(settings):
    return float(settings["protect_80_ratio"]) or 0.8


def _sync_opening_observation_session(state, market):
    if state.get("opening_observation_start") != market["session_open"]:
        state.update(
            opening_observation_start=market["session_open"], open_half_reached=False, need_hyst=False, hyst_armed=False
        )


def _opening_jump_block_decision(state, market, start, last, lines, profit, settings):
    """Check same-side directional first-minute opening jump BEFORE NO_CHASE_AFTER_ACT / GEOMETRY_BLOCK."""
    _sync_opening_observation_session(state, market)
    if not settings.get("first_minute_jump_block_enabled", True):
        return None
    if not market.get("opening_session", True):
        return None
    observed = market.get("wall_reads", {}).get("opening_observation")
    if observed is None:
        return None
    seconds = (datetime.fromisoformat(observed) - start).total_seconds()
    obs_seconds = float(settings.get("first_minute_observation_seconds", 60))
    if not (0 <= seconds <= obs_seconds) or state.get("need_hyst"):
        return None
    ratio = float(settings["open_jump_block_ratio"])
    long_jump = opening_jump_block(last, lines["LONG"], profit, ratio, direction="LONG")
    short_jump = opening_jump_block(last, lines["SHORT"], profit, ratio, direction="SHORT")
    if long_jump or short_jump:
        return {
            "reason": "FIRST_MINUTE_JUMP_DAY_STOP",
            "day_stop": True,
            "day_stop_reason": "FIRST_MINUTE_JUMP_DAY_STOP",
            "direction": "LONG" if long_jump else "SHORT",
        }
    return None


def _opening_observation(state, market, start, last, lines, stop, profit, spec, settings):
    _sync_opening_observation_session(state, market)
    hyst_enabled = settings.get("first_minute_hysteresis_enabled", True)
    if not hyst_enabled:
        state["need_hyst"] = False
        state["hyst_armed"] = False
        return {}, None
    observed = market.get("wall_reads", {}).get("opening_observation")
    if observed is None:
        return {}, None
    seconds = (datetime.fromisoformat(observed) - start).total_seconds()
    obs_seconds = float(settings.get("first_minute_observation_seconds", 60))
    long, short = lines["LONG"], lines["SHORT"]
    if 0 <= seconds <= obs_seconds and not state["need_hyst"]:
        hyst_ticks = float(settings.get("first_minute_hysteresis_ticks", 1.5))
        if last >= long + profit * 0.5 or last <= short - profit * 0.5:
            state["open_half_reached"] = True
        elif not state["open_half_reached"]:
            step = price_value(market["tick"].get("tick_size")) or 1.0
            state["need_hyst"] = any(abs(last - line) <= step * hyst_ticks for line in (long, short))
    if state["need_hyst"]:
        direction = "LONG" if last < (long + short) / 2 else "SHORT"
        distance = float(spec["hysteresis_points"]) or stop
        ready, state["hyst_armed"] = hysteresis_ready(direction, last, lines[direction], distance, state["hyst_armed"])
        if not ready:
            return {}, "HYSTERESIS_NOT_READY"
    return {}, None


def _open_quantity_issue(market, lots, *, allow_split=False):
    open_min = max(market.get("min_order_qty", 1), market.get("open_min_order_qty", 1))
    open_max = min(market.get("max_order_qty", 2_147_483_647), market.get("open_max_order_qty", 2_147_483_647))
    max_target = market.get("max_target_qty")
    if lots < open_min or (not allow_split and lots > open_max):
        return "ORDER_QUANTITY_UNSUPPORTED"
    if max_target is not None and lots > max_target:
        return "ORDER_QUANTITY_UNSUPPORTED"
    open_limit = market.get("open_limit")
    if open_limit is not None and open_limit > 0:
        used_open = int(market.get("today_open_volume") or 0)
        if used_open + lots > open_limit:
            return "OPEN_LIMIT_EXCEEDED"
    return None


def _morning_gap_check(state, frame, market, local_start, direction, theory, opening, settings):
    """Evaluate morning opening gap protection within the morning chase window.

    Returns ``'MORNING_OPEN_PRICE_UNAVAILABLE'`` when a real morning opening price
    is missing (must not silently fall back to ``last`` or consume the minute bar),
    ``'MORNING_OPEN_GAP_BLOCK'`` when the directional open gap exceeds 3% of
    ``open_offset``, or ``None`` when entry is allowed.
    """
    if not settings.get("morning_open_gap_block_enabled", True):
        return None
    if not market.get("opening_session") or state.get("night_had_open_fill"):
        return None
    local_open = local_start.astimezone(_BEIJING)
    if not (3 <= local_open.hour < 12):
        return None
    elapsed_chase = (_clock(frame, market, "chase") - local_start).total_seconds()
    if not (0 <= elapsed_chase <= float(settings["chase_window_minutes"]) * 60):
        return None
    if "morning_open_price" in market:
        open_price = price_value(market["morning_open_price"])
    else:
        open_price = price_value(market["tick"].get("open"))
    if open_price is None:
        return "MORNING_OPEN_PRICE_UNAVAILABLE"
    gap = (open_price - theory) if direction == "LONG" else (theory - open_price)
    gap_ratio = float(settings.get("morning_open_gap_ratio", 0.03))
    if gap > opening * gap_ratio:
        return "MORNING_OPEN_GAP_BLOCK"
    return None


def evaluate_quote_age_reason(
    native_time_raw: str | None,
    *,
    now_dt: datetime,
    settings,
) -> str | None:
    """Return QUOTE_SOURCE_TIME_MISSING, QUOTE_FUTURE_TIME, or QUOTE_AGE when unacceptable."""
    if not native_time_raw:
        return "QUOTE_SOURCE_TIME_MISSING"
    try:
        native_time = datetime.fromisoformat(native_time_raw).replace(microsecond=0)
    except ValueError:
        return "QUOTE_SOURCE_TIME_MISSING"
    delta_sec = (now_dt - native_time).total_seconds()
    future_skew = float(settings.get("max_quote_future_seconds", 5.0))
    if future_skew >= 0 and delta_sec < -future_skew:
        return "QUOTE_FUTURE_TIME"
    age_limit = float(settings.get("max_quote_age_seconds") or 0.0)
    if age_limit > 0 and delta_sec > age_limit:
        return "QUOTE_AGE"
    return None


def evaluate_entry_timing_window(
    now_dt: datetime,
    *,
    session_open: str | None,
    entry_close: str | None,
    is_opening_session: bool,
    settings,
    is_continuation: bool = False,
    opening_now: datetime | None = None,
    entry_close_now: datetime | None = None,
) -> str | None:
    """Pure read-only entry timing gate shared by decision evaluation and final execution check."""
    if settings.get("no_open_after_open") and is_opening_session and session_open:
        wait_sec = float(settings.get("no_open_after_open_minutes", 5) or 0) * 60.0
        if wait_sec > 0:
            try:
                open_dt = datetime.fromisoformat(session_open)
                elapsed = ((opening_now or now_dt) - open_dt).total_seconds()
                if is_continuation:
                    if not settings.get("continuation_ignore_no_open") and 0 <= elapsed < wait_sec:
                        return "OPENING_WAIT"
                elif 0 <= elapsed <= wait_sec:
                    return "OPENING_WAIT"
            except ValueError:
                pass
    if not is_continuation and entry_close:
        no_open_before_sec = float(settings.get("no_open_before_close_minutes", 10) or 0) * 60.0
        if no_open_before_sec >= 0:
            try:
                close_dt = datetime.fromisoformat(entry_close)
                remaining = (close_dt - (entry_close_now or now_dt)).total_seconds()
                if 0 <= remaining <= no_open_before_sec:
                    return "CLOSE_ENTRY_WINDOW"
            except ValueError:
                pass
    return None


def _quote_age_block_reason(tick, frame, market, settings) -> str | None:
    """Return QUOTE_FUTURE_TIME or QUOTE_AGE when a quote timestamp is unacceptable."""
    return evaluate_quote_age_reason(
        tick.get("native_time"),
        now_dt=_clock(frame, market, "quote_age"),
        settings=settings,
    )


def _resolve_expiry_gate(state, market, settings) -> tuple[dict[str, int], int | None, bool]:
    """Resolve contract days_to_expiry and whether min_days_to_expiry blocks new entries."""
    expiry_observation: dict[str, int] = {}
    if market.get("days_to_expiry") is not None:
        expiry = int(market["days_to_expiry"])
        expiry_observation["expiry_days_checked"] = expiry
    else:
        expiry = state.get("expiry_days_checked")
    blocked = expiry is not None and expiry <= settings["min_days_to_expiry"]
    return expiry_observation, expiry, blocked


def continuation_entry(state, frame, market, spec, settings, *, active_symbols, open_symbols):
    tick, night = market["tick"], state.get("night_reference")
    if tick.get("quality") == "INVALID" or tick.get("reject_reason") or not tick.get("native_time"):
        return None
    if _quote_age_block_reason(tick, frame, market, settings) is not None:
        return None
    _, _, expiry_blocked = _resolve_expiry_gate(state, market, settings)
    if expiry_blocked:
        return None
    bar = tick.get("candle_id")
    if bar is not None and state.get("last_signal_bar") == bar:
        return None
    if (
        not settings["continuation_entry"]
        or state.get("continuation_attempted")
        or state.get("stop_streak", 0) >= 2
        or state.get("continuation_stopped")
        and settings["cont_stop_day_stop"]
        or not night
        or not night["complete"]
        or state["day_stop"]
    ):
        return None
    last, high, low = (price_value(tick.get(key)) for key in ("last", "day_high", "day_low"))
    if None in (last, high, low):
        return None
    start = datetime.fromisoformat(market["session_open"])
    elapsed = (_clock(frame, market, "chase") - start).total_seconds()
    civil = datetime.fromisoformat(tick["native_time"]).astimezone(_BEIJING)
    if (
        start.astimezone(_BEIJING).strftime("%H:%M") != "09:00"
        or civil.hour != 9
        or not 0 <= elapsed <= float(settings["chase_window_minutes"]) * 60
    ):
        return None
    opening, stop, profit = (float(spec[key]) for key in ("open_offset", "stop_offset", "profit_offset"))
    stop_eval = daily_loss_stop_evaluation(
        loss=state["net_loss"],
        stop_streak=state.get("stop_streak", 0),
        stop_offset=spec["stop_offset"],
        trade=settings,
    )
    if (
        min(opening, stop, profit) <= 0
        or state["target_count"] >= settings["max_daily_orders"]
        or stop_eval["net_loss_triggered"]
        or stop_eval["streak_triggered"]
    ):
        return None
    geom_enabled = settings.get("geometry_filter_enabled", True)
    maximum = geometry_limit(opening, stop)
    wait = (_clock(frame, market, "opening") - start).total_seconds()
    if (
        geom_enabled
        and maximum > 0
        and high - low >= maximum
        or settings["no_open_after_open"]
        and not settings["continuation_ignore_no_open"]
        and 0 <= wait < float(settings["no_open_after_open_minutes"]) * 60
    ):
        night.pop("fallback", None)
        return None
    direction = continuation_direction(
        last, float(night["last"]), float(night["high"]), float(night["low"]), opening, night.get("fallback")
    )
    if direction is None or settings["max_symbols_enabled"] and open_symbols >= settings["max_symbols_on"]:
        return None
    cont_theory = float(night["low"]) + opening if direction == "LONG" else float(night["high"]) - opening
    if _morning_gap_check(state, frame, market, start, direction, cont_theory, opening, settings) is not None:
        return None
    lots = _lots(market, settings, spec, active_symbols)
    if not lots or _open_quantity_issue(market, lots) is not None:
        return None
    result = {
        "reason": "CONTINUATION_ENTRY",
        "target": {
            "direction": direction,
            "quantity": lots,
            "theory": str(last),
            "stop": str(stop),
            "profit": str(profit),
            "mode": "ACTIVE",
            "cap": str(last),
            "order_ms": str(int(_clock(frame, market, "submit").timestamp() * 1000)),
            "submitted_at": str(_clock(frame, market, "pending_start").timestamp()),
            "context_at": str(_clock(frame, market, "price_context").timestamp()),
        },
    }
    if bar is not None:
        result["consume"] = bar
    return result


def ordinary_entry(state, frame, market, spec, settings, *, active_symbols, open_symbols, allow_algo_split=False):
    """Evaluate ordinary entry and report the outcome and any consumed bar."""
    tick = market["tick"]
    if tick.get("quality") == "INVALID" or tick.get("reject_reason"):
        if tick.get("reject_reason") == "QUOTE_SOURCE_TIME_MISSING":
            return {"reason": "QUOTE_SOURCE_TIME_MISSING"}
        return {"reason": "QUOTE_INVALID"}
    if not tick.get("native_time"):
        return {"reason": "QUOTE_SOURCE_TIME_MISSING"}
    last, high, low = (price_value(tick.get(key)) for key in ("last", "day_high", "day_low"))
    if None in (last, high, low):
        return {"reason": "QUOTE_UNAVAILABLE"}
    if state["position"] is not None:
        return {"reason": "POSITION_OR_ENTRY_PENDING"}
    opening, stop, profit = (float(spec[key]) for key in ("open_offset", "stop_offset", "profit_offset"))
    target_count = state["target_count"]
    stop_eval = daily_loss_stop_evaluation(
        loss=state["net_loss"],
        stop_streak=state.get("stop_streak", 0),
        stop_offset=spec["stop_offset"],
        trade=settings,
    )
    if state.get("day_stop") or stop_eval["net_loss_triggered"] or stop_eval["streak_triggered"]:
        return {"reason": "DAY_STOP"}
    if target_count >= settings["max_daily_orders"]:
        return {"reason": "DAILY_TARGET_LIMIT", "day_stop": True}
    civil = datetime.fromisoformat(tick["native_time"]).astimezone(_BEIJING)
    if not settings["participate_auction"] and civil.hour in (8, 20) and civil.minute >= 55:
        return {"reason": "AUCTION_DISABLED"}
    local_start, local_end = map(datetime.fromisoformat, (market["session_open"], market["session_close"]))
    decision_time = _clock(frame, market, "session")
    if not local_start <= decision_time < local_end:
        return {"reason": "OUTSIDE_SESSION"}
    timing_block = evaluate_entry_timing_window(
        decision_time,
        session_open=market["session_open"],
        entry_close=market.get("entry_close"),
        is_opening_session=bool(market["opening_session"]),
        settings=settings,
        is_continuation=False,
        opening_now=_clock(frame, market, "opening"),
        entry_close_now=_clock(frame, market, "entry_close"),
    )
    if timing_block is not None:
        return {"reason": timing_block}
    age_block = _quote_age_block_reason(tick, frame, market, settings)
    if age_block is not None:
        return {"reason": age_block}
    # Always prefer the current frame's resolved days_to_expiry so multi-day runs and
    # contract expiry updates take effect immediately; fall back to cached state only when absent.
    expiry_observation, expiry, expiry_blocked = _resolve_expiry_gate(state, market, settings)
    if expiry_blocked:
        return expiry_observation | {"reason": "EXPIRY_ENTRY_BLOCK", "days_to_expiry": expiry}
    return expiry_observation | _ordinary_signal(
        state,
        frame,
        market,
        spec,
        settings,
        active_symbols,
        open_symbols,
        local_start,
        (last, high, low),
        (opening, stop, profit),
        allow_algo_split=allow_algo_split,
    )


def _ordinary_signal(
    state,
    frame,
    market,
    spec,
    settings,
    active_symbols,
    open_symbols,
    local_start,
    prices,
    offsets,
    *,
    allow_algo_split=False,
):
    last, high, low = prices
    opening, stop, profit = offsets
    tick = market["tick"]
    if market.get("liquidation_at") is not None:
        end = datetime.fromisoformat(market["liquidation_at"])
        if any(
            0 < (end - moment).total_seconds() <= settings["close_before_seconds"]
            for moment in (_clock(frame, market, "close"), datetime.fromisoformat(tick["native_time"]))
        ):
            return {"reason": "CLOSE_ENTRY_WINDOW"}
    if min(opening, stop, profit) <= 0:
        return {"reason": "OFFSETS_UNAVAILABLE"}
    lines = trigger_prices(high, low, opening)
    geometry_block = settings.get("geometry_filter_enabled", True) and high - low >= geometry_limit(opening, stop)
    bar = tick["candle_id"]
    if state["last_signal_bar"] == bar:
        return {"reason": "GEOMETRY_BLOCK" if geometry_block else "BAR_CONSUMED"}
    jump_decision = _opening_jump_block_decision(state, market, local_start, last, lines, profit, settings)
    if jump_decision is not None:
        return jump_decision
    activation = profit * (
        _profit_activation(settings) if settings["protect_80_enabled"] else float(settings["trailing_activate_ratio"])
    )
    long_hit, short_hit = last >= lines["LONG"], last <= lines["SHORT"]
    # DSV reports geometry before checking the activation that can consume the bar.
    if settings["no_chase_after_act"] and activation > 0:
        long_level, short_level = lines["LONG"] + activation, lines["SHORT"] - activation
        direction = None
        if long_hit and high >= long_level:
            direction, level = "LONG", long_level
        elif short_hit and low <= short_level:
            direction, level = "SHORT", short_level
        if direction is not None:
            return {
                "reason": "NO_CHASE_AFTER_ACT",
                "geometry_block": geometry_block,
                "direction": direction,
                "trigger_price": str(lines[direction]),
                "activation_price": str(level),
            }
    if geometry_block:
        return {"reason": "GEOMETRY_BLOCK"}
    meta, blocked = _opening_observation(state, market, local_start, last, lines, stop, profit, spec, settings)
    if blocked:
        return {"reason": blocked, **meta}
    return meta | _ordinary_target(
        state,
        frame,
        market,
        spec,
        settings,
        active_symbols,
        open_symbols,
        local_start,
        last,
        lines,
        long_hit,
        short_hit,
        opening,
        stop,
        profit,
        allow_algo_split=allow_algo_split,
    )


def _ordinary_target(
    state,
    frame,
    market,
    spec,
    settings,
    active_symbols,
    open_symbols,
    local_start,
    last,
    lines,
    long_hit,
    short_hit,
    opening,
    stop,
    profit,
    *,
    allow_algo_split=False,
):
    tick = market["tick"]
    bar = tick["candle_id"]
    direction = "LONG" if long_hit else "SHORT" if short_hit else None
    if direction is None:
        return {"reason": "TRIGGER_NOT_REACHED"}
    if settings["max_symbols_enabled"] and open_symbols >= settings["max_symbols_on"]:
        return {"reason": "ACTIVE_SYMBOL_LIMIT"}
    theory = lines[direction]
    gap_block = _morning_gap_check(state, frame, market, local_start, direction, theory, opening, settings)
    if gap_block == "MORNING_OPEN_PRICE_UNAVAILABLE":
        return {"reason": "MORNING_OPEN_PRICE_UNAVAILABLE"}
    if gap_block == "MORNING_OPEN_GAP_BLOCK":
        return {"reason": "MORNING_OPEN_GAP_BLOCK"}
    previous_stop = state.get("last_stop")
    if previous_stop and previous_stop["direction"] == direction:
        if settings["stop_cooldown_enabled"] and previous_stop.get("until") is not None:
            active = market.get("stop_cooldown_active")
            if active is None:
                active = _clock(frame, market, "cooldown").timestamp() < float(previous_stop["until"])
            if active:
                return {"reason": "STOP_COOLDOWN"}
        if settings["require_trigger_update"] and abs(float(previous_stop["theory"]) - theory) < 1e-6:
            return {"reason": "STOP_TRIGGER_UNCHANGED"}
    elapsed_chase = (_clock(frame, market, "chase") - local_start).total_seconds()
    near_open = market["opening_session"] and 0 <= elapsed_chase <= float(settings["chase_window_minutes"]) * 60
    # Floor chase cap at 1 tick (and at least 1.0 price unit) so large-tick contracts
    # such as CZCE.CJ705 (tick_size=5) never hit a zero-tick CHASE_CAP_EXCEEDED dead zone.
    tick_step = price_value(tick.get("tick_size")) or price_value(spec.get("tick_size")) or 1.0
    cap_distance = max(
        1,
        tick_step,
        round(opening * float(settings["chase_slip_ratio"] if near_open else settings["entry_slip_ratio"])),
    )
    buy = direction == "LONG"
    opponent = price_value(tick.get("ask1" if buy else "bid1")) or 0.0
    # DSV performs the boundary comparisons with native floats.
    band = theory + cap_distance if buy else theory - cap_distance
    if buy:
        exceeds = any(p > band for p in (last, opponent)) and not any(0 < p <= theory for p in (last, opponent))
    else:
        exceeds = any(0 < p < band for p in (last, opponent)) and not any(p >= theory for p in (last, opponent))
    if exceeds:
        return {"reason": "CHASE_CAP_EXCEEDED"}
    upper, lower = (price_value(tick.get(key)) for key in ("upper_limit", "lower_limit"))
    if settings.get("take_profit_limit_block_enabled", True) and (
        (buy and upper and theory + profit > upper) or (not buy and lower and theory - profit < lower)
    ):
        return {"reason": "TAKE_PROFIT_OUTSIDE_LIMIT"}
    near_limit_ratio = float(settings.get("near_limit_ratio", 0.01))
    if (
        settings.get("near_limit_block_enabled", True)
        and near_limit_ratio > 0
        and (
            (upper and (upper - last) / upper < near_limit_ratio)
            or (lower and (last - lower) / lower < near_limit_ratio)
        )
    ):
        return {"reason": "QUOTE_NEAR_LIMIT"}
    order_time = _clock(frame, market, "submit").timestamp()
    previous = state.get("last_order_ms")
    if state.get("last_order_direction") == direction and previous is not None:
        active = market.get("entry_throttle_active")
        if active is None:
            active = int(order_time * 1000) - int(previous) < 1000
        if active:
            return {"reason": "ENTRY_THROTTLED"}
    lots = _lots(market, settings, spec, active_symbols)
    if not lots:
        return {"reason": "FUNDS_UNAVAILABLE" if lots is None else "INSUFFICIENT_MARGIN"}
    qty_issue = _open_quantity_issue(market, lots, allow_split=allow_algo_split)
    if qty_issue is not None:
        return {"reason": qty_issue}
    submitted = _clock(frame, market, "pending_start").timestamp()
    context_at = _clock(frame, market, "price_context").timestamp()
    mode = "ACTIVE" if near_open else "PASSIVE" if settings["passive_entry_first"] else "CAP"
    return {
        "reason": "NORMAL_ENTRY",
        "consume": bar,
        "target": {
            "direction": direction,
            "quantity": lots,
            "theory": str(theory),
            "stop": str(stop),
            "profit": str(profit),
            "mode": mode,
            "cap": str(band),
            "order_ms": str(int(order_time * 1000)),
            "submitted_at": str(submitted),
            "context_at": str(context_at),
        },
    }


def protect(position, tick, settings, spec, *, effective_qty: int | None = None):
    """Evaluate one current quote in the source protection order."""
    owned = (
        int(position["actual_qty"])
        if "actual_qty" in position and position["actual_qty"] is not None
        else int(position.get("owned") or position.get("target_max_qty") or 0)
    )
    if effective_qty is not None and int(effective_qty) > 0:
        owned = int(effective_qty)
    if not owned or position["exit_target"] == 0 or price_value(tick.get("last")) is None:
        return position, []
    last = float(tick["last"])
    theory, stop, profit = (float(position[k]) for k in ("theory", "stop", "profit"))
    move = (last - theory) if position["direction"] == "LONG" else (theory - last)
    peak = max(float(position["peak"]), move)
    updated = position | {"peak": str(peak)}
    events = []
    if settings["protect_80_enabled"] and not updated["protected"] and peak >= profit * _profit_activation(settings):
        updated["protected"] = True
        events.append({"reason": "PROTECTION_ACTIVATED"})
    reason = None
    if updated["protected"]:
        if move >= profit:
            reason = "TAKE_PROFIT"
        elif move <= profit * (float(settings["protect_keep_ratio"]) or 0.5):
            reason = "PROTECTED_FLOOR"
    else:
        virtual = owned if updated["exit_target"] is None else min(owned, updated["exit_target"])
        stage = updated["half_stage"]
        first_ratio = float(spec["half_close_ratio"])
        first = first_ratio * profit
        second_ratio = min(0.95, max(0.05, float(settings["half_stage2_trigger_ratio"])))
        second = second_ratio * profit
        if second <= first:
            second = first * 1.5
        if (
            settings["half_close_enabled"]
            and 0 < first_ratio < 1
            and virtual >= 2
            and (
                stage == 0
                and move >= first
                or stage == 1
                and settings["half_stage2"]
                and (move >= second or settings.get("half_pullback_close", False) and move <= first)
            )
        ):
            # Frozen gui.decide_half_close 1871-1877: pullback is a second-stage
            # trigger, not an independent exit. Retain one remaining target.
            target = half_close_target(virtual)
            updated.update(half_stage=stage + 1, exit_target=target)
            events.append({"reason": f"PARTIAL_STAGE_{stage + 1}", "remaining": target})
        if move <= -stop:
            reason = "STOP_LOSS"
        elif move >= profit:
            reason = "TAKE_PROFIT"
        elif (activation := float(settings["trailing_activate_ratio"])) > 0 and peak >= profit * activation:
            if move <= trailing_floor(peak, profit, float(settings["trailing_pullback_ratio"])):
                reason = "TRAILING_STOP"
    if reason:
        updated["exit_target"] = 0
        events.append({"reason": reason, "remaining": 0, "move": str(move)})
    return updated, events
