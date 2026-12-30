"""Bridge between read-only SubprocessCtpMarketClient and WH_Helper / dsv_core."""

from __future__ import annotations

from collections.abc import Iterable
import importlib.util
import os
from pathlib import Path
import sys
from typing import Any

from contracts import MarketQuote, is_frozen
from strategy_core.market.ctp_market import SubprocessCtpMarketClient, _prefer_console_python
from strategy_core.market.market_data import CtpFeedConfig, MarketQuoteSnapshot


def resolve_ctp_python(preferred: str | Path | None = None) -> str:
    """Resolve the runtime executable for spawning the read-only CTP MdApi worker.

    - Frozen portable mode: returns the frozen ``WH_Helper.exe`` itself (launched via ``--ctp-worker``).
    - Source / green embeddable mode: honors explicit ``preferred``, ``WH_CTP_PYTHON`` env var,
      or current ``sys.executable`` (preferring sibling ``python.exe`` over ``pythonw.exe``)
      when ``openctp_ctp`` is importable. Never hardcodes external project paths.
    """
    if preferred is not None:
        return str(preferred)
    env_py = os.environ.get("WH_CTP_PYTHON", "").strip()
    if env_py:
        return env_py
    if is_frozen():
        return str(Path(sys.executable).resolve())
    if importlib.util.find_spec("openctp_ctp") is not None:
        return _prefer_console_python(sys.executable)
    raise RuntimeError(
        "当前 Python 环境未安装 openctp-ctp；请在项目环境安装 openctp-ctp 或通过 WH_CTP_PYTHON 指定包含 openctp-ctp 的解释器"
    )


def create_ctp_market_client(
    front_url: str,
    *,
    fallback_front_urls: Iterable[str] = (),
    connect_timeout_seconds: float = 15.0,
    broker_id: str | None = None,
    front_profile_id: str | None = None,
    credential_reference: str | None = None,
    boot_id: str = "wh-helper-ctp",
    python_executable: str | Path | None = None,
) -> SubprocessCtpMarketClient:
    """Create a SubprocessCtpMarketClient for source or frozen portable execution (no ``python -c``)."""
    config = CtpFeedConfig(
        enabled=True,
        front_profile_id=front_profile_id,
        front_url=front_url,
        broker_id=broker_id,
        credential_reference=credential_reference,
    )
    if is_frozen() and python_executable is None:
        exe = str(Path(sys.executable).resolve())
        worker_cmd = [exe, "--ctp-worker"]
        worker_env = dict(os.environ, PYINSTALLER_RESET_ENVIRONMENT="1")
        return SubprocessCtpMarketClient(
            config,
            boot_id=boot_id,
            worker_command_override=worker_cmd,
            worker_env_override=worker_env,
            fallback_front_urls=fallback_front_urls,
            connect_timeout_seconds=connect_timeout_seconds,
        )

    py_exe = resolve_ctp_python(python_executable)
    src_root = str(Path(__file__).resolve().parents[2])
    worker_cmd = [py_exe, "-X", "utf8", "-m", "strategy_core.market.ctp_worker"]
    worker_env = dict(os.environ)
    existing_pp = worker_env.get("PYTHONPATH", "")
    parts = [p for p in existing_pp.split(os.pathsep) if p] if existing_pp else []
    if src_root not in parts:
        parts.insert(0, src_root)
    worker_env["PYTHONPATH"] = os.pathsep.join(parts)
    return SubprocessCtpMarketClient(
        config,
        boot_id=boot_id,
        python_executable=py_exe,
        worker_command_override=worker_cmd,
        worker_env_override=worker_env,
        fallback_front_urls=fallback_front_urls,
        connect_timeout_seconds=connect_timeout_seconds,
    )


def snapshot_to_dsv_tick(
    snapshot: MarketQuote | MarketQuoteSnapshot, *, tick_size: str | None = None
) -> dict[str, Any]:
    """Convert a MarketQuoteSnapshot to the tick dict expected by dsv_core.transition."""
    tick: dict[str, Any] = {
        "instrument": snapshot.contract_id,
        "last": snapshot.last,
        "bid1": snapshot.bid1,
        "ask1": snapshot.ask1,
        "day_high": snapshot.day_high,
        "day_low": snapshot.day_low,
        "upper_limit": snapshot.upper_limit,
        "lower_limit": snapshot.lower_limit,
        "native_time": snapshot.source_time_utc,
    }
    open_price = getattr(snapshot, "open", None)
    if open_price is not None:
        tick["open"] = open_price
    effective_tick = tick_size if tick_size is not None else snapshot.tick_size
    if effective_tick is not None:
        tick["tick_size"] = effective_tick
    # Losslessly propagate quote quality, timing, source, and depth metadata when available
    # on MarketQuoteSnapshot without breaking lightweight MarketQuote Protocol implementations.
    for attr in (
        "quality",
        "reject_reason",
        "trading_day",
        "session_id",
        "received_mono_ns",
        "owner_consumed_mono_ns",
        "source",
        "source_epoch",
        "recv_seq",
        "volume",
        "open_interest",
        "bid_volume1",
        "ask_volume1",
    ):
        if hasattr(snapshot, attr):
            tick[attr] = getattr(snapshot, attr)
    return tick
