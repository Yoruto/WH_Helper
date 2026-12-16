"""Bridge-agnostic Strategy Core runtime orchestrator aligned with OnlineTrader."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from decimal import Decimal
import time
from typing import Any
from uuid import uuid4

from contracts import (
    AccountSnapshot,
    ExecutionResult,
    MarketFeed,
    MarketQuote,
    Offset,
    OrderIntent,
    OrderStatus,
    PriceType,
    TradingBridge,
    is_terminal_order_status,
)
from strategy_core.domain.values import decimal_text
from strategy_core.dsv.transition import ordinary_entry, protect
from strategy_core.errors import TraderError
from strategy_core.execution.close_routes import close_routes
from strategy_core.execution.order_risk import (
    CANCEL_RETRY_INTERVAL_SECONDS,
    MAX_CANCEL_ATTEMPTS,
    order_risk,
)
from strategy_core.execution.policy import select_price
from strategy_core.execution.types import BrokerOrderState, CancelCapability, SendState
from strategy_core.market.ctp_adapter import create_ctp_market_client, snapshot_to_dsv_tick
from strategy_core.runtime.bars import BarAggregator
from strategy_core.scheduling import (
    SessionWindow,
    TradingCalendar,
    in_scheduled_close_window,
    resolve_session_window,
)
from strategy_core.state import (
    StateStore,
    default_symbol_state,
    reconcile_symbol_state,
    record_fill_from_order,
)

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
    symbol_margin: str = "0",
) -> dict[str, Any]:
    """Combine normalized AccountSnapshot with live tick into a dsv_core market dict."""
    return {
        "tick": tick,
        "session_open": session_open,
        "session_close": session_close,
        "entry_close": entry_close if entry_close is not None else session_close,
        "liquidation_at": liquidation_at,
        "opening_session": opening_session,
        "available": str(snap.available) if snap.available is not None else None,
        "equity": str(snap.equity) if snap.equity is not None else None,
        "risk_ratio": str(snap.risk_ratio) if snap.risk_ratio is not None else "0",
        "margin": str(snap.margin) if snap.margin is not None else "0",
        "frozen_margin": str(snap.frozen_margin) if snap.frozen_margin is not None else "0",
        "pending_margin": pending_margin,
        "symbol_margin": symbol_margin,
        "multiplier": multiplier,
        "margin_per_lot": margin_per_lot,
    }


def _canonical_policy_market(tick: dict[str, Any]) -> dict[str, Any]:
    def _canon(v: Any) -> str | None:
        if v is None:
            return None
        d = Decimal(str(v))
        ts = tick.get("tick_size")
        if ts:
            d = (d / Decimal(str(ts))).to_integral_value() * Decimal(str(ts))
        return decimal_text(d)

    return {
        "last": _canon(tick.get("last")),
        "bid1": _canon(tick.get("bid1")),
        "ask1": _canon(tick.get("ask1")),
        "tick_size": _canon(tick.get("tick_size")),
        "lower_limit": _canon(tick.get("lower_limit")),
        "upper_limit": _canon(tick.get("upper_limit")),
        "complete": True,
        "fresh": True,
        "is_trading": True,
        "quality": "CONTIGUOUS",
    }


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


def _record_order_outcome(
    state: dict[str, Any],
    intent: OrderIntent,
    res: ExecutionResult,
    *,
    trading_day: str,
    target_meta: dict[str, Any] | None = None,
) -> None:
    _increment_daily_order_count(state, trading_day)
    if res.ok and res.status == OrderStatus.FILLED:
        effect = "OPEN" if intent.offset == "OPEN" else "REDUCE"
        direction = (
            ("LONG" if intent.side == "BUY" else "SHORT")
            if effect == "OPEN"
            else ("LONG" if intent.side == "SELL" else "SHORT")
        )
        offset_kind = (
            "CLOSE_TODAY"
            if intent.offset == "CLOSE_TODAY"
            else ("CLOSE_YESTERDAY" if intent.offset == "CLOSE_YESTERDAY" else "CLOSE")
        )
        if effect == "OPEN" and not state.get("position_cycle_id"):
            state["position_cycle_id"] = f"cyc-{uuid4().hex[:10]}"
        record_fill_from_order(
            state,
            contract_id=intent.contract,
            direction=direction,
            effect=effect,
            offset_kind=offset_kind,
            quantity=intent.quantity,
            trading_day=trading_day,
            trade_key=f"ord-{res.order_id or intent.client_order_id}",
            position_cycle_id=state.get("position_cycle_id"),
        )
        if effect == "OPEN" and target_meta is not None:
            state["last_open_target"] = dict(target_meta)
        return

    if res.ok and not is_terminal_order_status(res.status):
        send_state = (
            SendState.UNKNOWN.value
            if res.status == OrderStatus.UNKNOWN
            else SendState.CALL_RETURNED.value
        )
        broker_state = (
            BrokerOrderState.NOT_SEEN.value
            if res.status == OrderStatus.UNKNOWN
            else BrokerOrderState.ALIVE.value
        )
        pending_payload: dict[str, Any] = {
            "child_order_id": intent.client_order_id,
            "client_order_id": intent.client_order_id,
            "order_id": res.order_id,
            "native_id": res.order_id,
            "local_order_id": res.order_id,
            "contract_id": intent.contract,
            "effect": "OPEN" if intent.offset == "OPEN" else "REDUCE",
            "direction": (
                ("LONG" if intent.side == "BUY" else "SHORT")
                if intent.offset == "OPEN"
                else ("LONG" if intent.side == "SELL" else "SHORT")
            ),
            "native_offset": "CLOSETODAY" if intent.offset == "CLOSE_TODAY" else "CLOSE",
            "original_qty": intent.quantity,
            "filled_qty": 0,
            "reported_fill_qty": 0,
            "send_state": send_state,
            "broker_state": broker_state,
            "terminal_confirmed": False,
            "submitted_at": time.time(),
            "cancel_attempts": 0,
            "cancel_attempt": 0,
            "last_cancel_at": 0.0,
            "status": res.status.value,
            "trading_day": trading_day,
        }
        if target_meta is not None:
            pending_payload["target"] = dict(target_meta)
        state["pending_order"] = pending_payload


def _plan_close_offsets(
    *,
    state: dict[str, Any],
    contract_id: str,
    direction: str,
    trading_day: str,
    account: AccountSnapshot,
    close_lots: int,
) -> list[tuple[Offset, int]]:
    """Compute exact close offsets via close_routes when fills/native positions allow, else fallback."""
    pos_rec = next(
        (
            p
            for p in (account.positions or [])
            if p.contract.upper() == contract_id.upper() and p.direction == direction
        ),
        None,
    )
    if pos_rec is None:
        return [("CLOSE", close_lots)]

    native = {
        "today": pos_rec.today_qty,
        "historical": pos_rec.yesterday_qty,
        "total": pos_rec.total_qty,
    }
    fills = [f for f in state.get("fills", []) if f.get("contract_id") == contract_id and f.get("direction") == direction]
    if not fills:
        if contract_id.split(".")[0].upper() in {"SHFE", "INE"} and pos_rec.today_qty > 0:
            take_today = min(close_lots, pos_rec.today_qty)
            routes: list[tuple[Offset, int]] = [("CLOSE_TODAY", take_today)]
            if close_lots > take_today:
                routes.append(("CLOSE", close_lots - take_today))
            return routes
        return [("CLOSE", close_lots)]

    try:
        plan = close_routes(
            contract_id=contract_id,
            direction=direction,
            current_day=trading_day,
            fills=fills,
            native=native,
            orders=[],
            target_quantity=close_lots,
            position_cycle_id=state.get("position_cycle_id"),
            allow_external=True,
        )
        mapped: list[tuple[Offset, int]] = []
        for r in plan.get("routes", []):
            off: Offset = "CLOSE_TODAY" if r["native_offset"] == "CLOSETODAY" else "CLOSE"
            mapped.append((off, int(r["quantity"])))
        return mapped or [("CLOSE", close_lots)]
    except TraderError:
        return [("CLOSE", close_lots)]


def _dispatch_close(
    *,
    state: dict[str, Any],
    contract_id: str,
    direction: str,
    close_lots: int,
    trading_day: str,
    account: AccountSnapshot,
    tick: dict[str, Any],
    bridge: TradingBridge,
) -> tuple[list[OrderIntent], ExecutionResult | None]:
    side = "SELL" if direction == "LONG" else "BUY"
    routes = _plan_close_offsets(
        state=state,
        contract_id=contract_id,
        direction=direction,
        trading_day=trading_day,
        account=account,
        close_lots=close_lots,
    )
    policy_market = _canonical_policy_market(tick)
    price_prop = select_price(side, policy_market)
    price_type: PriceType = "LIMIT" if price_prop.get("allowed") else "OPPONENT"
    price = price_prop.get("price") if price_type == "LIMIT" else None

    intents: list[OrderIntent] = []
    last_res: ExecutionResult | None = None
    for offset, qty in routes:
        if qty <= 0:
            continue
        intent = OrderIntent(
            contract=contract_id,
            side=side,
            offset=offset,
            quantity=qty,
            price_type=price_type,
            price=price,
            client_order_id=uuid4().hex[:16],
        )
        intents.append(intent)
        last_res = bridge.submit_order(intent)
        _record_order_outcome(state, intent, last_res, trading_day=trading_day)
    return intents, last_res


def run_once(
    *,
    state: dict[str, Any],
    snapshot: MarketQuote,
    account: AccountSnapshot,
    frame: dict[str, Any],
    spec: dict[str, Any],
    settings: dict[str, Any],
    bridge: TradingBridge,
    session_open: str | None = None,
    session_close: str | None = None,
    multiplier: str | None = None,
    contract_id: str | None = None,
    candle_id: str | None = None,
    session_window: SessionWindow | None = None,
    active_symbols: int = 1,
    open_symbols: int | None = None,
    pending_margin: str = "0",
    symbol_margin: str = "0",
) -> tuple[dict[str, Any], ExecutionResult | None]:
    """Evaluate one market snapshot against Strategy Core and dispatch via TradingBridge."""
    target_contract = contract_id or resolve_contract_id(spec)
    eff_multiplier = multiplier or str(spec.get("multiplier", "1"))
    wall_dt = datetime.fromisoformat(
        frame.get("wall_time") or datetime.now(_BEIJING).isoformat()
    )
    session = session_window or resolve_session_window(target_contract, wall_dt)
    eff_open = session_open or session.session_open
    eff_close = session_close or session.session_close

    tick = snapshot_to_dsv_tick(snapshot, tick_size=spec.get("tick_size"))
    if not tick.get("candle_id"):
        tick["candle_id"] = candle_id or wall_dt.astimezone(_BEIJING).strftime("%Y-%m-%d %H:%M")
    if not tick.get("native_time"):
        tick["native_time"] = wall_dt.isoformat()

    market = build_market_context(
        account,
        tick,
        session_open=eff_open,
        session_close=eff_close,
        multiplier=eff_multiplier,
        opening_session=session.is_opening_session,
        entry_close=eff_close,
        liquidation_at=eff_close if session.force_close_at_end else None,
        pending_margin=pending_margin,
        symbol_margin=symbol_margin,
    )
    reconcile_warnings = reconcile_symbol_state(
        state,
        target_contract,
        account,
        trading_day=session.trading_day,
    )

    pending = state.get("pending_order")
    if pending is not None:
        risk = order_risk(pending)
        if risk.execution_resolved:
            state["pending_order"] = None
        else:
            age_sec = time.time() - float(pending.get("submitted_at", time.time()))
            ttl_sec = float(settings.get("pending_cancel_seconds", 60.0))
            attempts = int(pending.get("cancel_attempts", 0))
            last_cancel = float(pending.get("last_cancel_at", 0.0))
            order_id = risk.cancel_identity or str(pending.get("order_id") or "").strip()
            can_cancel = risk.cancel_capability == CancelCapability.READY.value or risk.cancel_retry_eligible
            if (
                order_id
                and age_sec >= ttl_sec
                and can_cancel
                and attempts < MAX_CANCEL_ATTEMPTS
                and (time.time() - last_cancel) >= CANCEL_RETRY_INTERVAL_SECONDS
            ):
                pending["cancel_attempts"] = int(pending.get("cancel_attempts", 0)) + 1
                pending["cancel_attempt"] = int(pending.get("cancel_attempt", 0)) + 1
                pending["last_cancel_at"] = time.time()
                res = bridge.cancel_order(order_id)
                if res.ok and res.status == OrderStatus.CANCELED:
                    state["pending_order"] = None
                return {
                    "decision": {
                        "reason": "PENDING_TIMEOUT_CANCEL",
                        "order_id": order_id,
                        "warnings": reconcile_warnings,
                    }
                }, res
            return {
                "decision": {
                    "reason": "PENDING_ORDER_ACTIVE",
                    "send_uncertain": risk.send_uncertain,
                    "warnings": reconcile_warnings,
                }
            }, None

    if state.get("position") is not None:
        prev_pos = state["position"]
        close_before = int(settings.get("close_before_seconds", 20) or 0)
        if session_window is not None and in_scheduled_close_window(
            session_window,
            wall_dt,
            close_before_seconds=close_before,
        ):
            close_lots = int(prev_pos["owned"])
            if close_lots > 0:
                intents, res = _dispatch_close(
                    state=state,
                    contract_id=target_contract,
                    direction=prev_pos["direction"],
                    close_lots=close_lots,
                    trading_day=session.trading_day,
                    account=account,
                    tick=tick,
                    bridge=bridge,
                )
                return {
                    "decision": {"reason": "SCHEDULED_CLOSE", "remaining": 0},
                    "intent": intents[-1] if intents else None,
                    "intents": intents,
                    "warnings": reconcile_warnings,
                }, res

        prev_target = (
            prev_pos["owned"]
            if prev_pos.get("exit_target") is None
            else min(prev_pos["owned"], prev_pos["exit_target"])
        )
        updated_pos, events = protect(prev_pos, tick, settings, spec)
        state["position"] = updated_pos
        for ev in events:
            remaining = ev.get("remaining")
            if remaining is not None:
                close_lots = (
                    int(updated_pos["owned"])
                    if remaining == 0
                    else max(0, int(prev_target) - int(remaining))
                )
                if close_lots > 0:
                    intents, res = _dispatch_close(
                        state=state,
                        contract_id=target_contract,
                        direction=updated_pos["direction"],
                        close_lots=close_lots,
                        trading_day=session.trading_day,
                        account=account,
                        tick=tick,
                        bridge=bridge,
                    )
                    return {
                        "decision": ev,
                        "intent": intents[-1] if intents else None,
                        "intents": intents,
                        "warnings": reconcile_warnings,
                    }, res
        return {
            "decision": {
                "reason": "HOLD_PROTECT",
                "events": events,
                "warnings": reconcile_warnings,
            }
        }, None

    if _daily_orders_exhausted(state, settings, session.trading_day):
        return {
            "decision": {
                "reason": "DAILY_ORDER_LIMIT_REACHED",
                "warnings": reconcile_warnings,
            }
        }, None

    eff_open_symbols = (
        open_symbols if open_symbols is not None else len(account.positions or [])
    )
    decision = ordinary_entry(
        state,
        frame,
        market,
        spec,
        settings,
        active_symbols=max(1, active_symbols),
        open_symbols=eff_open_symbols,
    )
    if decision.get("reason") == "NORMAL_ENTRY" and "target" in decision:
        target = decision["target"]
        side = "BUY" if target["direction"] == "LONG" else "SELL"
        policy_market = _canonical_policy_market(tick)
        price_proposal = select_price(side, policy_market)

        use_limit = bool(price_proposal.get("allowed")) and (
            settings.get("passive_entry_first") or not settings.get("aggressive_mode")
        )
        price_type: PriceType = "LIMIT" if use_limit else "OPPONENT"
        price = price_proposal.get("price") if price_type == "LIMIT" else None

        intent = OrderIntent(
            contract=target_contract,
            side=side,
            offset="OPEN",
            quantity=int(target["quantity"]),
            price_type=price_type,
            price=price,
            client_order_id=uuid4().hex[:16],
        )
        res = bridge.submit_order(intent)
        _record_order_outcome(state, intent, res, trading_day=session.trading_day, target_meta=target)
        return {
            "decision": decision,
            "price_proposal": price_proposal,
            "intent": intent,
            "warnings": reconcile_warnings,
        }, res

    return {"decision": decision, "warnings": reconcile_warnings}, None


class MultiSymbolRunner:
    """Manage a MarketFeed, per-symbol BarAggregator/StateStore, and a TradingBridge."""

    def __init__(
        self,
        *,
        symbols: list[dict[str, Any]],
        settings: dict[str, Any],
        bridge: TradingBridge,
        market_feed: MarketFeed | None = None,
        calendar: TradingCalendar | None = None,
        ctp_front: str = "tcp://182.254.243.31:30011",
        broker_id: str = "9999",
        state_path: str = ".local/wh6-bridge/state.json",
    ) -> None:
        self.ctp_front = ctp_front
        self.broker_id = broker_id
        self.settings = settings
        self.bridge = bridge
        self.calendar = calendar
        self.symbols_by_contract = {resolve_contract_id(s): s for s in symbols}
        self.aggregators = {cid: BarAggregator() for cid in self.symbols_by_contract}
        self.store = StateStore(state_path)
        self.state_by_symbol = self.store.load()
        for cid in self.symbols_by_contract:
            self.state_by_symbol.setdefault(cid, default_symbol_state())
        self.client: MarketFeed = market_feed or create_ctp_market_client(
            ctp_front,
            broker_id=broker_id,
        )

    def start(self) -> None:
        self.bridge.connect()
        self.client.start(list(self.symbols_by_contract.keys()))

    def step(
        self,
        *,
        session_open: str | None = None,
        session_close: str | None = None,
        now: datetime | None = None,
    ) -> list[dict[str, Any]]:
        self.client.poll_supervision()
        snaps = self.client.drain_snapshots()
        if not snaps:
            return []
        account = self.bridge.get_account()
        active_count = len(self.symbols_by_contract)
        open_count = len({p.contract for p in (account.positions or []) if p.total_qty > 0})
        wall_dt = (now or datetime.now(_BEIJING)).astimezone(_BEIJING)

        events: list[dict[str, Any]] = []
        for snap in snaps:
            spec = self.symbols_by_contract.get(snap.contract_id)
            if spec is None:
                continue
            agg = self.aggregators[snap.contract_id]
            if snap.last and snap.source_time_utc:
                dt = datetime.fromisoformat(
                    snap.source_time_utc.replace("Z", "+00:00")
                ).astimezone(_BEIJING)
                agg.update(float(snap.last), dt)
            st = self.state_by_symbol[snap.contract_id]
            session = resolve_session_window(
                snap.contract_id,
                wall_dt,
                calendar=self.calendar,
            )
            frame = {"wall_time": wall_dt.isoformat()}
            outcome, exec_res = run_once(
                state=st,
                snapshot=snap,
                account=account,
                frame=frame,
                spec=spec,
                settings=self.settings,
                bridge=self.bridge,
                session_open=session_open or session.session_open,
                session_close=session_close or session.session_close,
                multiplier=str(spec["multiplier"]),
                contract_id=snap.contract_id,
                candle_id=agg.current.minute_key if agg.current else None,
                session_window=session,
                active_symbols=active_count,
                open_symbols=open_count,
            )
            events.append(
                {
                    "contract_id": snap.contract_id,
                    "last": snap.last,
                    "outcome": outcome,
                    "exec_result": exec_res,
                }
            )
        self.store.save(self.state_by_symbol)
        return events

    def stop(self) -> None:
        self.store.save(self.state_by_symbol)
        self.client.close()
