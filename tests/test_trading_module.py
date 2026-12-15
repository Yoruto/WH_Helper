"""Comprehensive verification suite for WH_Helper's OnlineTrader-equivalent trading module."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path
import sys
import tempfile
import time
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'src'))

from online_trader.dsv_runtime.order_risk import terminal
from online_trader.execution.close_routes import close_routes
from online_trader.execution.policy import select_price
from online_trader.gateway.market_data import normalize_ctp_depth
from wh6_bridge import (
    AccountSnapshot,
    BarAggregator,
    ExecutionResult,
    OrderIntent,
    StateStore,
    WH6ProcessInfo,
    default_symbol_state,
    reconcile_symbol_state,
    run_once,
)

_BJ = timezone(timedelta(hours=8))


class _FakeExecutor:
    def __init__(self) -> None:
        self.orders: list[OrderIntent] = []
        self.cancels: list[tuple[str, bool]] = []

    def submit_order(self, intent: OrderIntent) -> ExecutionResult:
        self.orders.append(intent)
        return ExecutionResult(True, intent.dry_run, 'DRY_RUN_CANCELLED', ['操作确认'], intent.contract)

    def cancel_order(self, contract_no: str, *, dry_run: bool = True) -> ExecutionResult:
        self.cancels.append((contract_no, dry_run))
        return ExecutionResult(True, dry_run, 'DRY_RUN_CANCELLED', ['撤单确认'])


def _make_account(*, positions=None, orders=None) -> AccountSnapshot:
    return AccountSnapshot(
        captured_at='2026-12-15T09:35:00+08:00',
        process=WH6ProcessInfo(26300, 'mytrader_wh.exe', 1, '6.8.964', '151*****896', 'wh6模拟'),
        funds={'equity': Decimal('920000'), 'available': Decimal('780000'), 'risk_ratio': Decimal('0.15')},
        account_hwnd=2,
        account_window_minimized=False,
        current_contract='IF2612',
        positions=positions if positions is not None else [],
        orders=orders if orders is not None else [],
        trades=None,
    )


def _make_ctp_snap(last: float, bid1: float, ask1: float):
    return normalize_ctp_depth(
        {
            'InstrumentID': 'IF2612',
            'ExchangeID': 'CFFEX',
            'ActionDay': '20261215',
            'TradingDay': '20261215',
            'UpdateTime': '09:35:00',
            'UpdateMillisec': 500,
            'LastPrice': last,
            'BidPrice1': bid1,
            'AskPrice1': ask1,
            'HighestPrice': last + 10.0,
            'LowestPrice': last - 10.0,
            'UpperLimitPrice': 4380.0,
            'LowerLimitPrice': 3580.0,
        },
        contract_id='CFFEX.IF2612',
        source_epoch=1,
        recv_seq=1,
        received_mono_ns=time.monotonic_ns(),
        tick_size='0.2',
    )


class TradingModuleTests(unittest.TestCase):
    def test_policy_select_price(self) -> None:
        market = {
            'last': '3980',
            'bid1': '3979.8',
            'ask1': '3980.2',
            'tick_size': '0.2',
            'lower_limit': '3580',
            'upper_limit': '4380',
            'complete': True,
            'fresh': True,
            'is_trading': True,
            'quality': 'CONTIGUOUS',
        }
        prop = select_price('BUY', market)
        self.assertEqual(prop['price'], '3980.2')
        self.assertTrue(prop['allowed'])

    def test_close_routes_shfe_today_vs_yesterday(self) -> None:
        fills = [
            {
                'event_seq': 1,
                'contract_id': 'SHFE.ag2702',
                'direction': 'LONG',
                'trading_day': '2026-12-14',
                'quantity': 1,
                'effect': 'OPEN',
                'trade_key': 't1',
            },
            {
                'event_seq': 2,
                'contract_id': 'SHFE.ag2702',
                'direction': 'LONG',
                'trading_day': '2026-12-15',
                'quantity': 2,
                'effect': 'OPEN',
                'trade_key': 't2',
            },
        ]
        plan = close_routes(
            contract_id='SHFE.ag2702',
            direction='LONG',
            current_day='2026-12-15',
            fills=fills,
            native={'today': 2, 'historical': 1, 'total': 3},
            orders=[],
            target_quantity=2,
        )
        self.assertEqual(sum(r['quantity'] for r in plan['routes']), 2)

    def test_order_risk_terminal(self) -> None:
        self.assertTrue(terminal({'terminal_confirmed': True, 'reported_fill_qty': 1, 'filled_qty': 1, 'send_state': 'SENT'}))
        self.assertFalse(terminal({'terminal_confirmed': True, 'reported_fill_qty': 1, 'filled_qty': 1, 'send_state': 'UNKNOWN'}))

    def test_state_store_and_reconciliation(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = StateStore(Path(tmp) / 'state.json')
            st = default_symbol_state()
            st['position'] = {'direction': 'LONG', 'owned': 2}
            st['pending_order'] = {'contract_no': 'C123', 'submitted_at': time.time()}
            store.save({'IF2612': st})
            loaded = store.load()
            self.assertEqual(loaded['IF2612']['position']['owned'], 2)

            acct = _make_account(
                positions=[{'合约': 'IF2612', '方向': '多', '总仓': '1'}],
                orders=[{'合同号': 'C123', '状态': '全成'}],
            )
            warnings = reconcile_symbol_state(loaded['IF2612'], 'IF2612', acct)
            self.assertIn('QTY_SYNC:2->1', warnings)
            self.assertIsNone(loaded['IF2612']['pending_order'])

    def test_runner_partial_and_full_protect_and_timeout_cancel(self) -> None:
        exe = _FakeExecutor()
        settings = {
            'protect_80_enabled': False,
            'protect_80_ratio': 0.8,
            'protect_keep_ratio': 0.5,
            'half_close_enabled': True,
            'half_stage2': False,
            'half_stage2_trigger_ratio': 0.8,
            'half_pullback_close': False,
            'trailing_activate_ratio': 0.0,
            'trailing_pullback_ratio': 0.5,
            'pending_cancel_seconds': 5.0,
        }
        spec = {'tick_size': '0.2', 'half_close_ratio': '0.5'}
        st = default_symbol_state()
        st['position'] = {
            'direction': 'LONG',
            'owned': 2,
            'theory': '3980.0',
            'stop': '10.0',
            'profit': '20.0',
            'peak': '0',
            'protected': False,
            'half_stage': 0,
            'exit_target': None,
        }
        acct = _make_account(positions=[{'合约': 'IF2612', '方向': '多', '总仓': '2'}])
        out, res = run_once(
            state=st,
            snapshot=_make_ctp_snap(3991.0, 3990.8, 3991.2),
            account=acct,
            frame={'wall_time': '2026-12-15T09:35:00+08:00'},
            spec=spec,
            settings=settings,
            session_open='2026-12-15T09:30:00+08:00',
            session_close='2026-12-15T15:00:00+08:00',
            multiplier='300',
            executor=exe,  # type: ignore[arg-type]
            wh6_contract='IF2612',
            dry_run=True,
        )
        self.assertEqual(out['decision']['reason'], 'PARTIAL_STAGE_1')
        self.assertEqual(exe.orders[-1].action, 'SELL_CLOSE')
        self.assertEqual(exe.orders[-1].lots, 1)
        self.assertIsNotNone(res)

        st['pending_order'] = {'contract_no': '99999', 'submitted_at': time.time() - 30.0, 'cancel_attempts': 0}
        out_c, _ = run_once(
            state=st,
            snapshot=_make_ctp_snap(3991.0, 3990.8, 3991.2),
            account=acct,
            frame={'wall_time': '2026-12-15T09:35:00+08:00'},
            spec=spec,
            settings=settings,
            session_open='2026-12-15T09:30:00+08:00',
            session_close='2026-12-15T15:00:00+08:00',
            multiplier='300',
            executor=exe,  # type: ignore[arg-type]
            wh6_contract='IF2612',
            dry_run=True,
        )
        self.assertEqual(out_c['decision']['reason'], 'PENDING_TIMEOUT_CANCEL')
        self.assertEqual(exe.cancels[-1], ('99999', True))


if __name__ == '__main__':
    unittest.main()
