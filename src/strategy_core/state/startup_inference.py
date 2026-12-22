"""Infer daily strategy loss/streak/day-stop facts from confirmed broker trades.

Aligned with OnlineTrader ``dsv_runtime/startup_inference.py``:
- Only runs when ``account.trades`` is complete (``trades_complete`` is not False).
- Never restores a strategy position.
- Never overwrites complete live nominal accounting for the same trading day.
"""

from __future__ import annotations

from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
import re
from typing import Any

from contracts import AccountSnapshot, Trade
from strategy_core.domain.values import decimal_text
from strategy_core.dsv.business_statistics import (
    NET_LOSS_REASON,
    STREAK_LOSS_REASON,
    daily_loss_stop_evaluation,
)
from strategy_core.state.reconcile import _normalize_contract, is_orders_complete, is_trades_complete

_BEIJING = timezone(timedelta(hours=8))
_BARE_TIME_RE = re.compile(r"^(\d{1,2}):(\d{2}):(\d{2})(?:\.\d+)?$")


def _trade_sort_key(traded_at: str | None, sequence: int) -> tuple[int, int, int, int, int]:
    """Return a night-session-aware chronological sort key for WH6 or ISO timestamps."""
    text = (traded_at or "").strip()
    if text:
        m = _BARE_TIME_RE.match(text)
        if m:
            hour, minute, second = int(m.group(1)), int(m.group(2)), int(m.group(3))
            # Night session (18:00-23:59, 00:00-02:59) precedes daytime session (03:00-17:59).
            bucket = 0 if hour >= 18 else (1 if hour < 3 else 2)
            return (bucket, hour, minute, second, sequence)
        try:
            dt = datetime.fromisoformat(text.replace("Z", "+00:00"))
            if dt.utcoffset() is None:
                dt = dt.replace(tzinfo=_BEIJING)
            bj = dt.astimezone(_BEIJING)
            bucket = 0 if bj.hour >= 18 else (1 if bj.hour < 3 else 2)
            return (bucket, bj.hour, bj.minute, bj.second, sequence)
        except ValueError:
            pass
    return (3, 0, 0, 0, sequence)


def _is_night_trade_time(traded_at: str | None) -> bool:
    text = (traded_at or "").strip()
    if not text:
        return False
    m = _BARE_TIME_RE.match(text)
    if m:
        hour = int(m.group(1))
        return hour >= 18 or hour < 3
    try:
        dt = datetime.fromisoformat(text.replace("Z", "+00:00"))
        if dt.utcoffset() is None:
            dt = dt.replace(tzinfo=_BEIJING)
        hour = dt.astimezone(_BEIJING).hour
        return hour >= 18 or hour < 3
    except ValueError:
        return False


def _price_ok(value: Any) -> Decimal | None:
    if value is None:
        return None
    try:
        dec = Decimal(str(value))
    except Exception:
        return None
    return dec if dec.is_finite() and dec > 0 else None


def _is_other_trading_day(traded_at: str | None, trading_day: str | None) -> bool:
    """Return True when an explicit timestamp date clearly belongs to a different trading day."""
    text = (traded_at or "").strip()
    if not text or not trading_day or _BARE_TIME_RE.match(text):
        return False
    try:
        target_day = date.fromisoformat(trading_day[:10])
        dt = datetime.fromisoformat(text.replace("Z", "+00:00"))
        if dt.utcoffset() is None:
            dt = dt.replace(tzinfo=_BEIJING)
        bj = dt.astimezone(_BEIJING)
    except ValueError:
        return False
    if bj.hour < 18:
        # Saturday post-midnight night closes (00:00-02:59) belong to the next trading day.
        if bj.hour < 3 and bj.weekday() == 5:
            gap = (target_day - bj.date()).days
            return gap <= 0 or gap > 14
        return bj.date() != target_day
    # Night session opens (18:00-23:59) belong to the next trading day (which may jump a weekend/holiday).
    gap = (target_day - bj.date()).days
    return gap <= 0 or gap > 14


def summarize_today_trades(
    *,
    contract_id: str,
    spec: dict[str, Any],
    trade_settings: dict[str, Any],
    trading_day: str,
    today_trades: list[Trade] | None,
) -> dict[str, Any]:
    """Reduce confirmed daily broker trades without restoring a strategy position."""
    target = _normalize_contract(contract_id)
    exchange = target.partition(".")[0]
    parsed: list[dict[str, Any]] = []
    for sequence, trd in enumerate(today_trades or ()):
        if _normalize_contract(trd.contract) != target:
            continue
        if _is_other_trading_day(trd.traded_at, trading_day):
            continue
        side = str(trd.side or "").upper()
        offset = str(trd.offset or "").upper()
        quantity = int(trd.quantity or 0)
        price = _price_ok(trd.price)
        if side not in {"BUY", "SELL"} or offset not in {
            "OPEN",
            "CLOSE",
            "CLOSE_TODAY",
            "CLOSE_YESTERDAY",
        }:
            continue
        if quantity <= 0 or price is None:
            continue
        parsed.append(
            {
                "sequence": sequence,
                "order_id": str(trd.order_id or "").strip() or f"seq-{sequence}",
                "side": side,
                "offset": offset,
                "quantity": quantity,
                "price": price,
                "traded_at": trd.traded_at,
                "sort_key": _trade_sort_key(trd.traded_at, sequence),
            }
        )
    parsed.sort(key=lambda row: row["sort_key"])

    open_lots: dict[str, list[dict[str, Any]]] = {"LONG": [], "SHORT": []}
    active_open_identity: dict[str, tuple[str, str] | None] = {"LONG": None, "SHORT": None}
    open_targets: set[tuple[str, str]] = set()
    target_count = 0
    net_loss = Decimal("0")
    stop_streak = 0
    day_stop = False
    day_stop_reason: str | None = None
    night_had_open_fill = False

    profit_offset = Decimal(str(spec.get("profit_offset") or "0"))
    stop_offset = Decimal(str(spec.get("stop_offset") or "0"))

    for row in parsed:
        if row["offset"] == "OPEN":
            if _is_night_trade_time(row["traded_at"]):
                night_had_open_fill = True
            pos_dir = "LONG" if row["side"] == "BUY" else "SHORT"
            if active_open_identity[pos_dir] is not None:
                identity = active_open_identity[pos_dir]
            else:
                identity = (pos_dir, row["order_id"])
            assert identity is not None
            active_open_identity[pos_dir] = identity
            if identity not in open_targets:
                open_targets.add(identity)
                target_count += 1
            open_lots[pos_dir].append({"quantity": row["quantity"], "price": row["price"]})
            continue

        # CLOSE / CLOSE_TODAY / CLOSE_YESTERDAY
        if row["offset"] == "CLOSE_YESTERDAY" or (exchange in {"INE", "SHFE"} and row["offset"] == "CLOSE"):
            continue
        pos_dir = "SHORT" if row["side"] == "BUY" else "LONG"
        remaining = row["quantity"]
        lots = open_lots[pos_dir]
        matched_pnl = Decimal("0")
        matched_quantity = 0
        while remaining > 0 and lots:
            lot = lots[0]
            take = min(remaining, lot["quantity"])
            price_move = row["price"] - lot["price"]
            if pos_dir == "SHORT":
                price_move = -price_move
            matched_pnl += price_move * take
            matched_quantity += take
            remaining -= take
            lot["quantity"] -= take
            if lot["quantity"] <= 0:
                lots.pop(0)
        if not lots:
            active_open_identity[pos_dir] = None
        if matched_quantity <= 0:
            continue
        average_move = matched_pnl / Decimal(matched_quantity)
        net_loss -= average_move
        stop_streak = stop_streak + 1 if average_move < 0 else 0
        if profit_offset > 0 and average_move >= profit_offset and trade_settings.get("stop_day_on_profit", True):
            day_stop = True
            day_stop_reason = "止盈触发"

    max_daily = int(trade_settings.get("max_daily_orders") or 0)
    if max_daily > 0 and target_count >= max_daily:
        day_stop = True
        day_stop_reason = day_stop_reason or "DAILY_TARGET_LIMIT"
    stop_eval = daily_loss_stop_evaluation(
        loss=net_loss,
        stop_streak=stop_streak,
        stop_offset=stop_offset,
        trade=trade_settings,
    )
    if stop_eval["net_loss_triggered"]:
        day_stop = True
        day_stop_reason = day_stop_reason or NET_LOSS_REASON.format(threshold=decimal_text(stop_eval["threshold"]))
    if stop_eval["streak_triggered"]:
        day_stop = True
        day_stop_reason = day_stop_reason or STREAK_LOSS_REASON.format(count=stop_eval["streak_limit"])

    return {
        "contract_id": contract_id,
        "trading_day": trading_day,
        "target_count": target_count,
        "net_loss": decimal_text(net_loss),
        "stop_streak": stop_streak,
        "day_stop": day_stop,
        "day_stop_reason": day_stop_reason,
        "night_had_open_fill": night_had_open_fill,
    }


def select_startup_trades(account: AccountSnapshot) -> tuple[list[Trade], str] | tuple[None, None]:
    """Select the authoritative daily fill list for startup inference.

    Prefers complete ``account.trades`` (WH6 2412). When WH6 2412 is offscreen/collapsed,
    falls back to ``account.extra['order_fill_trades']`` derived from complete 2411 filled rows
    (using actual fill price ``成交价``, never limit price ``委托价``).
    """
    if is_trades_complete(account) and account.trades is not None:
        return account.trades, "trades"
    extra = account.extra if isinstance(account.extra, dict) else {}
    if extra.get("orders_filter_mode") in {"CANCELABLE", "CANCELED"}:
        return None, None
    fallback = extra.get("order_fill_trades")
    if is_orders_complete(account) and isinstance(fallback, list):
        return fallback, "orders_fill_fallback"
    return None, None


def apply_startup_trade_inference(
    state: dict[str, Any],
    *,
    contract_id: str,
    account: AccountSnapshot,
    spec: dict[str, Any],
    trade_settings: dict[str, Any],
    trading_day: str | None,
) -> str | None:
    """Hydrate missing daily loss/streak/day-stop facts once per trading day from complete trades.

    Returns a diagnostic warning string when state was hydrated from broker trades, else ``None``.
    """
    if not trading_day:
        return None
    if state.get("startup_inferred_day") == trading_day:
        return None
    source_trades, source_kind = select_startup_trades(account)
    if source_trades is None or source_kind is None:
        return None

    summary = summarize_today_trades(
        contract_id=contract_id,
        spec=spec,
        trade_settings=trade_settings,
        trading_day=trading_day,
        today_trades=source_trades,
    )

    local_target_count = int(state.get("target_count") or 0)
    local_net_loss = Decimal(str(state.get("net_loss") or "0"))
    local_stop_streak = int(state.get("stop_streak") or 0)
    local_fills_today = any(
        isinstance(f, dict) and str(f.get("trading_day") or "") == trading_day for f in (state.get("fills") or [])
    )
    is_fresh_local = (
        local_target_count == 0
        and local_net_loss == 0
        and local_stop_streak == 0
        and not state.get("day_stop")
        and not local_fills_today
    )
    local_missing_trades = int(summary["target_count"]) > local_target_count

    state["startup_inferred_day"] = trading_day
    if not (is_fresh_local or local_missing_trades):
        return None
    if int(summary["target_count"]) == 0 and local_net_loss == 0 and local_stop_streak == 0:
        return None

    state["target_count"] = max(local_target_count, int(summary["target_count"]))
    state["net_loss"] = summary["net_loss"]
    state["stop_streak"] = int(summary["stop_streak"])
    if summary["night_had_open_fill"]:
        state["night_had_open_fill"] = True
    if summary["day_stop"] and not state.get("day_stop"):
        state["day_stop"] = True
        state["day_stop_reason"] = summary["day_stop_reason"]

    reason_text = summary["day_stop_reason"] or ""
    return (
        f"STARTUP_INFERRED({source_kind}):target={state['target_count']},"
        f"net_loss={state['net_loss']},stop_streak={state['stop_streak']},"
        f"day_stop={bool(state.get('day_stop'))}" + (f":{reason_text}" if reason_text else "")
    )
