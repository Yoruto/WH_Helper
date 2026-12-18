"""Bridge between OnlineTrader's SubprocessCtpMarketClient and WH_Helper / dsv_core."""

from __future__ import annotations

import importlib.util
from pathlib import Path
import sys
from typing import Any

from strategy_core.market.ctp_market import SubprocessCtpMarketClient
from strategy_core.market.market_data import CtpFeedConfig, MarketQuoteSnapshot

_DEFAULT_ONLINE_TRADER_PYTHON = Path(r'E:\online-trader\.venv\Scripts\python.exe')


def resolve_ctp_python(preferred: str | Path | None = None) -> str:
    """Resolve a Python interpreter with `openctp_ctp` installed."""
    if preferred is not None:
        return str(preferred)
    if importlib.util.find_spec('openctp_ctp') is not None:
        return sys.executable
    if _DEFAULT_ONLINE_TRADER_PYTHON.exists():
        return str(_DEFAULT_ONLINE_TRADER_PYTHON)
    raise RuntimeError('未找到包含 openctp_ctp 的 Python 解释器')


def create_ctp_market_client(
    front_url: str,
    *,
    broker_id: str | None = None,
    front_profile_id: str | None = None,
    credential_reference: str | None = None,
    boot_id: str = 'wh-helper-ctp',
    python_executable: str | Path | None = None,
) -> SubprocessCtpMarketClient:
    """Create a SubprocessCtpMarketClient using the resolved CTP Python interpreter."""
    config = CtpFeedConfig(
        enabled=True,
        front_profile_id=front_profile_id,
        front_url=front_url,
        broker_id=broker_id,
        credential_reference=credential_reference,
    )
    py_exe = resolve_ctp_python(python_executable)
    src_root = str(Path(__file__).resolve().parents[2])
    worker_cmd = [
        py_exe,
        '-X',
        'utf8',
        '-c',
        f"import sys, runpy; sys.path.insert(0, {src_root!r}); runpy.run_module('strategy_core.market.ctp_worker', run_name='__main__')",
    ]
    return SubprocessCtpMarketClient(
        config,
        boot_id=boot_id,
        python_executable=py_exe,
        worker_command_override=worker_cmd,
    )


def snapshot_to_dsv_tick(snapshot: MarketQuoteSnapshot, *, tick_size: str | None = None) -> dict[str, Any]:
    """Convert a MarketQuoteSnapshot to the tick dict expected by dsv_core.transition."""
    tick: dict[str, Any] = {
        'instrument': snapshot.contract_id,
        'last': snapshot.last,
        'bid1': snapshot.bid1,
        'ask1': snapshot.ask1,
        'day_high': snapshot.day_high,
        'day_low': snapshot.day_low,
        'upper_limit': snapshot.upper_limit,
        'lower_limit': snapshot.lower_limit,
        'native_time': snapshot.source_time_utc,
    }
    open_price = getattr(snapshot, 'open', None)
    if open_price is not None:
        tick['open'] = open_price
    effective_tick = tick_size if tick_size is not None else snapshot.tick_size
    if effective_tick is not None:
        tick['tick_size'] = effective_tick
    return tick
