"""Static DSV pricing rules for explicit offline market facts.

No clock, transport, SDK or matching engine is used.
"""

from decimal import localcontext

from strategy_core.domain.codec import canonical_bytes
from strategy_core.domain.values import decimal_text, decimal_value, quantity
from strategy_core.dsv.price_rules import strategy_price
from strategy_core.errors import TraderError


_SIDES = {"BUY", "SELL"}
_TTL_MS = {"PASSIVE": 90_000, "AGGR1": 60_000, "MARKET": 120_000, "CAP": 90_000}


def _side(value):
    if value not in _SIDES:
        raise TraderError("E_EXECUTION_INPUT", "Expected an explicit BUY or SELL side")
    return value


def _milliseconds(value):
    return quantity(value)


def _price(value):
    """Zero/None represent an absent SDK quote, never an executable price."""
    if value is None:
        return None
    number = decimal_value(value)
    if number < 0:
        raise TraderError("E_EXECUTION_INPUT", "Negative market prices are invalid")
    return number if number else None


def select_price(side, market, *, contexts=None):
    """Return the source callback price and whether it is proven executable.

    ``market`` supplies canonical price strings (or None), ``tick_size``, both
    exchange limits and explicit complete/fresh/is_trading/quality facts.
    ``contexts`` is an optional map of PASSIVE/AGGR1/MARKET/CAP rows, each with
    side and nonnegative age_ms; PASSIVE adds level, CAP adds cap. The original
    callback's priority and inclusive TTL are preserved. It did not round or
    clamp every price, so invalid results are refused, not silently repaired.
    """
    _side(side)
    if type(market) is not dict or (contexts is not None and type(contexts) is not dict):
        raise TraderError("E_EXECUTION_INPUT", "Expected explicit market and price contexts")
    contexts = {} if contexts is None else contexts
    canonical_bytes(market)
    canonical_bytes(contexts)
    if set(contexts) - _TTL_MS.keys():
        raise TraderError("E_EXECUTION_INPUT", "Unsupported DSV price context")
    numbers = {
        key: _price(market.get(key)) for key in ("last", "bid1", "ask1", "tick_size", "lower_limit", "upper_limit")
    }
    selected = None
    for mode, ttl in _TTL_MS.items():
        row = contexts.get(mode)
        if row is None:
            continue
        if type(row) is not dict:
            raise TraderError("E_EXECUTION_INPUT", "Invalid DSV price context row")
        _side(row.get("side"))
        age = _milliseconds(row.get("age_ms"))
        value = _price(row.get("level" if mode == "PASSIVE" else "cap")) if mode in {"PASSIVE", "CAP"} else None
        if row["side"] == side and age <= ttl and (mode not in {"PASSIVE", "CAP"} or value is not None):
            selected = (mode, value)
            break
    mode, reference = selected or ("ACTIVE", None)
    opponent = numbers["ask1" if side == "BUY" else "bid1"] or numbers["last"]
    tick = numbers["tick_size"]
    low, high = numbers["lower_limit"], numbers["upper_limit"]
    raw = strategy_price(
        side, mode, opponent=opponent, tick=tick, limit=high if side == "BUY" else low, reference=reference
    )
    with localcontext() as context:
        context.prec = 80
        reasons = []
        if (
            market.get("complete") is not True
            or market.get("fresh") is not True
            or market.get("is_trading") is not True
            or market.get("quality") != "CONTIGUOUS"
        ):
            reasons.append("MARKET_FACTS_NOT_EXECUTABLE")
        if raw is None or raw <= 0:
            reasons.append("PRICE_UNAVAILABLE")
        if tick is None:
            reasons.append("TICK_SIZE_UNKNOWN")
        if low is None or high is None:
            reasons.append("PRICE_LIMITS_UNKNOWN")
        elif low > high:
            reasons.append("PRICE_LIMITS_INVALID")
        elif raw is not None and not low <= raw <= high:
            reasons.append("PRICE_OUTSIDE_EXCHANGE_LIMITS")
        if raw is not None and tick is not None and raw % tick:
            reasons.append("PRICE_NOT_TICK_ALIGNED")
    return {
        "allowed": not reasons,
        "price": decimal_text(raw) if raw is not None and not reasons else None,
        "raw_price": decimal_text(raw) if raw is not None else None,
        "mode": mode,
        "reasons": reasons,
    }
