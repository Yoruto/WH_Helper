"""WH6 desktop automation & safety guard bridge package."""

from wh6_bridge.ctp_adapter import create_ctp_market_client, resolve_ctp_python, snapshot_to_dsv_tick
from wh6_bridge.executor import ExecutionResult, OrderIntent, WH6Executor
from wh6_bridge.guard import WH6ProcessInfo, WH6SafetyError, parse_main_caption_funds, verify_simulation_process
from wh6_bridge.reader import AccountSnapshot, read_account_snapshot
from wh6_bridge.runner import BarAggregator, MultiSymbolRunner, build_market_context, run_once, stream_loop
from wh6_bridge.state_store import StateStore, default_symbol_state, reconcile_symbol_state
from wh6_bridge.window import ensure_account_window, find_account_window

__all__ = [
    'AccountSnapshot',
    'BarAggregator',
    'ExecutionResult',
    'MultiSymbolRunner',
    'OrderIntent',
    'StateStore',
    'WH6Executor',
    'WH6ProcessInfo',
    'WH6SafetyError',
    'build_market_context',
    'create_ctp_market_client',
    'default_symbol_state',
    'ensure_account_window',
    'find_account_window',
    'parse_main_caption_funds',
    'read_account_snapshot',
    'reconcile_symbol_state',
    'resolve_ctp_python',
    'run_once',
    'snapshot_to_dsv_tick',
    'stream_loop',
    'verify_simulation_process',
]
