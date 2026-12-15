"""Minimal guarded runtime orchestrator: CTP MdApi -> BarAggregator -> dsv_core -> WH6Executor."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from decimal import Decimal
import time
from typing import Any

from online_trader.domain.values import decimal_text

from online_trader.dsv_core.transition import ordinary_entry, protect
from online_trader.dsv_runtime.order_risk import CANCEL_RETRY_INTERVAL_SECONDS, MAX_CANCEL_ATTEMPTS
from online_trader.execution.policy import select_price
from online_trader.gateway.market_data import MarketQuoteSnapshot
from wh6_bridge.ctp_adapter import create_ctp_market_client, snapshot_to_dsv_tick
from wh6_bridge.executor import ExecutionResult, OrderIntent, WH6Executor
from wh6_bridge.reader import AccountSnapshot, read_account_snapshot
from wh6_bridge.state_store import StateStore, default_symbol_state, reconcile_symbol_state

_BEIJING = timezone(timedelta(hours=8))


@dataclass
class Bar1m:
    minute_key: str
    open: float
    high: float
    low: float
    close: float
    closed: bool = False


class BarAggregator:
    """Aggregate live CTP ticks into 1-minute OHLC bars in Beijing time."""

    def __init__(self) -> None:
        self.current: Bar1m | None = None
        self.completed: list[Bar1m] = []

    def update(self, price: float, moment_bj: datetime) -> Bar1m | None:
        key = moment_bj.strftime('%Y-%m-%d %H:%M')
        finished: Bar1m | None = None
        if self.current is None:
            self.current = Bar1m(key, price, price, price, price)
            return None
        if key != self.current.minute_key:
            self.current.closed = True
            finished = self.current
            self.completed.append(finished)
            if len(self.completed) > 120:
                self.completed = self.completed[-120:]
            self.current = Bar1m(key, price, price, price, price)
            return finished
        self.current.high = max(self.current.high, price)
        self.current.low = min(self.current.low, price)
        self.current.close = price
        return None


def build_market_context(
    snap: AccountSnapshot,
    tick: dict[str, Any],
    *,
    session_open: str,
    session_close: str,
    multiplier: str,
    margin_per_lot: str | None = None,
    opening_session: bool = True,
) -> dict[str, Any]:
    """Combine WH6 account funds/positions with live CTP tick into a dsv_core market dict."""
    equity = snap.funds.get('equity')
    available = snap.funds.get('available')
    risk_ratio = snap.funds.get('risk_ratio')
    return {
        'tick': tick,
        'session_open': session_open,
        'session_close': session_close,
        'opening_session': opening_session,
        'available': str(available) if available is not None else None,
        'equity': str(equity) if equity is not None else None,
        'risk_ratio': str(risk_ratio) if risk_ratio is not None else '0',
        'margin': '0',
        'frozen_margin': '0',
        'pending_margin': '0',
        'symbol_margin': '0',
        'multiplier': multiplier,
        'margin_per_lot': margin_per_lot,
    }


def run_once(
    *,
    state: dict[str, Any],
    snapshot: MarketQuoteSnapshot,
    account: AccountSnapshot,
    frame: dict[str, Any],
    spec: dict[str, Any],
    settings: dict[str, Any],
    session_open: str,
    session_close: str,
    multiplier: str,
    executor: WH6Executor,
    wh6_contract: str,
    candle_id: str | None = None,
    dry_run: bool = True,
) -> tuple[dict[str, Any], ExecutionResult | None]:
    """Evaluate one CTP quote against dsv_core and optionally dispatch to WH6Executor."""
    tick = snapshot_to_dsv_tick(snapshot, tick_size=spec.get('tick_size'))
    if not tick.get('candle_id'):
        tick['candle_id'] = candle_id or datetime.now(_BEIJING).strftime('%Y-%m-%d %H:%M')
    market = build_market_context(
        account,
        tick,
        session_open=session_open,
        session_close=session_close,
        multiplier=multiplier,
    )
    reconcile_warnings = reconcile_symbol_state(state, wh6_contract, account)

    pending = state.get('pending_order')
    if pending is not None:
        age_sec = time.time() - float(pending.get('submitted_at', time.time()))
        ttl_sec = float(settings.get('pending_cancel_seconds', 60.0))
        attempts = int(pending.get('cancel_attempts', 0))
        last_cancel = float(pending.get('last_cancel_at', 0.0))
        cno = (pending.get('contract_no') or '').strip()
        if cno and age_sec >= ttl_sec and attempts < MAX_CANCEL_ATTEMPTS and (time.time() - last_cancel) >= CANCEL_RETRY_INTERVAL_SECONDS:
            pending['cancel_attempts'] = attempts + 1
            pending['last_cancel_at'] = time.time()
            res = executor.cancel_order(cno, dry_run=dry_run)
            return {'decision': {'reason': 'PENDING_TIMEOUT_CANCEL', 'contract_no': cno, 'warnings': reconcile_warnings}}, res
        return {'decision': {'reason': 'PENDING_ORDER_ACTIVE', 'warnings': reconcile_warnings}}, None

    if state.get('position') is not None:
        prev_pos = state['position']
        prev_target = prev_pos['owned'] if prev_pos.get('exit_target') is None else min(prev_pos['owned'], prev_pos['exit_target'])
        updated_pos, events = protect(prev_pos, tick, settings, spec)
        state['position'] = updated_pos
        for ev in events:
            remaining = ev.get('remaining')
            if remaining is not None:
                close_lots = int(updated_pos['owned']) if remaining == 0 else max(0, int(prev_target) - int(remaining))
                if close_lots > 0:
                    action = 'SELL_CLOSE' if updated_pos['direction'] == 'LONG' else 'BUY_CLOSE'
                    intent = OrderIntent(
                        contract=wh6_contract,
                        action=action,
                        lots=close_lots,
                        price_mode='OPPONENT',
                        dry_run=dry_run,
                    )
                    return {'decision': ev, 'intent': intent, 'warnings': reconcile_warnings}, executor.submit_order(intent)
        return {'decision': {'reason': 'HOLD_PROTECT', 'events': events, 'warnings': reconcile_warnings}}, None

    decision = ordinary_entry(
        state,
        frame,
        market,
        spec,
        settings,
        active_symbols=1,
        open_symbols=len(account.positions or []),
    )
    if decision.get('reason') == 'NORMAL_ENTRY' and 'target' in decision:
        target = decision['target']
        side = 'BUY' if target['direction'] == 'LONG' else 'SELL'
        action = 'BUY_OPEN' if side == 'BUY' else 'SELL_OPEN'
        def _canon(v: Any) -> str | None:
            if v is None:
                return None
            d = Decimal(str(v))
            ts = tick.get('tick_size')
            if ts:
                d = (d / Decimal(str(ts))).to_integral_value() * Decimal(str(ts))
            return decimal_text(d)

        policy_market = {
            'last': _canon(tick.get('last')),
            'bid1': _canon(tick.get('bid1')),
            'ask1': _canon(tick.get('ask1')),
            'tick_size': _canon(tick.get('tick_size')),
            'lower_limit': _canon(tick.get('lower_limit')),
            'upper_limit': _canon(tick.get('upper_limit')),
            'complete': True,
            'fresh': True,
            'is_trading': True,
            'quality': 'CONTIGUOUS',
        }
        price_proposal = select_price(side, policy_market)
        intent = OrderIntent(
            contract=wh6_contract,
            action=action,
            lots=int(target['quantity']),
            price_mode='OPPONENT',
            dry_run=dry_run,
        )
        return {
            'decision': decision,
            'price_proposal': price_proposal,
            'intent': intent,
            'warnings': reconcile_warnings,
        }, executor.submit_order(intent)
    return {'decision': decision, 'warnings': reconcile_warnings}, None


def stream_loop(
    *,
    ctp_front: str,
    ctp_contract: str,
    wh6_contract: str,
    broker_id: str = '9999',
    pid: int | None = None,
    seconds: float = 10.0,
    dry_run: bool = True,
) -> list[dict[str, Any]]:
    """Run a bounded live CTP-to-WH6 observation/dry-run loop."""
    client = create_ctp_market_client(ctp_front, broker_id=broker_id)
    executor = WH6Executor(pid)
    aggregator = BarAggregator()
    logs: list[dict[str, Any]] = []
    client.start([ctp_contract])
    deadline = time.monotonic() + seconds
    try:
        while time.monotonic() < deadline:
            client.poll_supervision()
            snaps = client.drain_snapshots()
            for snap in snaps:
                if snap.last and snap.source_time_utc:
                    dt = datetime.fromisoformat(snap.source_time_utc.replace('Z', '+00:00')).astimezone(_BEIJING)
                    aggregator.update(float(snap.last), dt)
                acct = read_account_snapshot(pid)
                logs.append({
                    'time': snap.source_time_utc,
                    'last': snap.last,
                    'bid1': snap.bid1,
                    'ask1': snap.ask1,
                    'wh6_contract': acct.current_contract,
                    'positions': len(acct.positions or []),
                    'dry_run': dry_run,
                })
            time.sleep(0.1)
    finally:
        client.close()
    return logs


class MultiSymbolRunner:
    """Manage one shared CTP feed, per-symbol BarAggregator/StateStore, and serialized WH6Executor."""

    def __init__(
        self,
        *,
        ctp_front: str,
        symbols: list[dict[str, Any]],
        settings: dict[str, Any],
        state_path: str = '.local/wh6-bridge/state.json',
        broker_id: str = '9999',
        pid: int | None = None,
        dry_run: bool = True,
    ) -> None:
        self.ctp_front = ctp_front
        self.broker_id = broker_id
        self.pid = pid
        self.dry_run = dry_run
        self.settings = settings
        self.symbols_by_ctp = {s['ctp_code']: s for s in symbols}
        self.aggregators = {s['ctp_code']: BarAggregator() for s in symbols}
        self.store = StateStore(state_path)
        self.state_by_symbol = self.store.load()
        for s in symbols:
            self.state_by_symbol.setdefault(s['wh6_code'], default_symbol_state())
        self.executor = WH6Executor(pid)
        self.client = create_ctp_market_client(ctp_front, broker_id=broker_id)

    def start(self) -> None:
        self.client.start(list(self.symbols_by_ctp.keys()))

    def step(self, *, session_open: str, session_close: str) -> list[dict[str, Any]]:
        self.client.poll_supervision()
        snaps = self.client.drain_snapshots()
        if not snaps:
            return []
        account = read_account_snapshot(self.pid)
        events: list[dict[str, Any]] = []
        for snap in snaps:
            spec = self.symbols_by_ctp.get(snap.contract_id)
            if spec is None:
                continue
            agg = self.aggregators[snap.contract_id]
            if snap.last and snap.source_time_utc:
                dt = datetime.fromisoformat(snap.source_time_utc.replace('Z', '+00:00')).astimezone(_BEIJING)
                agg.update(float(snap.last), dt)
            wh6_code = spec['wh6_code']
            st = self.state_by_symbol[wh6_code]
            frame = {'wall_time': datetime.now(_BEIJING).isoformat()}
            outcome, exec_res = run_once(
                state=st,
                snapshot=snap,
                account=account,
                frame=frame,
                spec=spec,
                settings=self.settings,
                session_open=session_open,
                session_close=session_close,
                multiplier=str(spec['multiplier']),
                executor=self.executor,
                wh6_contract=wh6_code,
                candle_id=agg.current.minute_key if agg.current else None,
                dry_run=self.dry_run,
            )
            events.append({
                'ctp_code': snap.contract_id,
                'wh6_code': wh6_code,
                'last': snap.last,
                'outcome': outcome,
                'exec_result': exec_res,
            })
        self.store.save(self.state_by_symbol)
        return events

    def stop(self) -> None:
        self.store.save(self.state_by_symbol)
        self.client.close()
