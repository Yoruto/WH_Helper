"""Cross-repo parity test running OnlineTrader's synthetic fakedata against Strategy Core + MockBridge."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from decimal import Decimal
import importlib.util
import json
from pathlib import Path
import sqlite3
import sys
import unittest

_WH_SRC = Path(__file__).resolve().parents[2] / "src"
if str(_WH_SRC) not in sys.path:
    sys.path.insert(0, str(_WH_SRC))

from bridges.mock import MockBridge
from strategy_core.runtime import run_once
from strategy_core.scheduling import SessionWindow, resolve_session_window
from strategy_core.state import default_symbol_state

_ONLINE_TRADER_ROOT = Path(r"E:\online-trader")
_FAKE_DB_PATH = (
    _ONLINE_TRADER_ROOT
    / "qa"
    / "fixtures"
    / "market"
    / "synthetic"
    / "2026-11-25-fullmarket-v1"
    / "market_fixture.sqlite3"
)
_BJ = timezone(timedelta(hours=8))


@dataclass(frozen=True)
class _FakeQuote:
    contract_id: str
    source_time_utc: str | None
    last: str | None
    day_high: str | None
    day_low: str | None
    bid1: str | None
    ask1: str | None
    tick_size: str | None
    lower_limit: str | None
    upper_limit: str | None


def _load_online_trader_transition():
    """Load ordinary_entry and protect directly from E:\\online-trader\\src."""
    ot_src = _ONLINE_TRADER_ROOT / "src"
    if str(ot_src) not in sys.path:
        sys.path.append(str(ot_src))
    spec = importlib.util.spec_from_file_location(
        "ot_ref_transition",
        ot_src / "online_trader" / "dsv_core" / "transition.py",
    )
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod.ordinary_entry, mod.protect


def _load_ticks(symbol: str, *, limit: int = 3000, stride: int = 10) -> list[dict]:
    conn = sqlite3.connect(str(_FAKE_DB_PATH))
    try:
        rows = conn.execute(
            """
            SELECT symbol, trading_day, source_timestamp_ns, last_price, highest, lowest,
                   bid_price1, ask_price1, lower_limit, upper_limit
            FROM market_ticks
            WHERE symbol = ?
            ORDER BY source_timestamp_ns ASC, sequence ASC
            """,
            (symbol,),
        ).fetchall()
    finally:
        conn.close()

    sampled = rows[::stride][:limit]
    result = []
    for sym, tday, ts_ns, last, high, low, bid1, ask1, low_lim, up_lim in sampled:
        dt_utc = datetime.fromtimestamp(ts_ns / 1_000_000_000, tz=timezone.utc)
        dt_bj = dt_utc.astimezone(_BJ)
        result.append(
            {
                "symbol": sym,
                "trading_day": tday,
                "utc_iso": dt_utc.isoformat().replace("+00:00", "Z"),
                "bj_iso": dt_bj.isoformat(),
                "candle_id": dt_bj.strftime("%Y-%m-%d %H:%M"),
                "last": str(last) if last is not None else None,
                "day_high": str(high) if high is not None else None,
                "day_low": str(low) if low is not None else None,
                "bid1": str(bid1) if bid1 is not None else None,
                "ask1": str(ask1) if ask1 is not None else None,
                "lower_limit": str(low_lim) if low_lim is not None else None,
                "upper_limit": str(up_lim) if up_lim is not None else None,
            }
        )
    return result


@unittest.skipUnless(_FAKE_DB_PATH.exists(), "E:\\online-trader fakedata fixture not available")
class OnlineTraderFakeDataParityTests(unittest.TestCase):
    def setUp(self) -> None:
        cfg_path = Path(__file__).resolve().parents[2] / "config" / "symbols_sim.json"
        self.cfg = json.loads(cfg_path.read_text(encoding="utf-8"))

    def _run_parity_for_symbol(
        self,
        *,
        symbol: str,
        spec: dict,
        session_window: SessionWindow | None,
    ) -> dict[str, int]:
        ot_ordinary_entry, ot_protect = _load_online_trader_transition()
        ticks = _load_ticks(symbol, limit=4500, stride=15)
        self.assertGreater(len(ticks), 100)

        settings = dict(self.cfg["trade"])
        # Disable first-minute observation block so fakedata triggers entries cleanly
        settings["no_open_after_open"] = False
        settings["no_open_before_close_minutes"] = "0"
        settings["first_minute_jump_block_enabled"] = False
        settings["first_minute_hysteresis_enabled"] = False
        settings["close_before_seconds"] = 0

        bridge = MockBridge(
            equity="1000000",
            available="850000",
            risk_ratio="0.15",
            auto_fill=True,
        )
        bridge.connect()

        wh_state = default_symbol_state()
        ot_state = default_symbol_state()

        wh_reasons: list[str] = []
        ot_reasons: list[str] = []
        entry_count = 0
        exit_count = 0

        for row in ticks:
            quote = _FakeQuote(
                contract_id=symbol,
                source_time_utc=row["utc_iso"],
                last=row["last"],
                day_high=row["day_high"],
                day_low=row["day_low"],
                bid1=row["bid1"],
                ask1=row["ask1"],
                tick_size=spec["tick_size"],
                lower_limit=row["lower_limit"],
                upper_limit=row["upper_limit"],
            )
            frame = {"wall_time": row["bj_iso"]}
            cur_session = session_window or resolve_session_window(
                symbol, datetime.fromisoformat(row["bj_iso"])
            )

            # 1) WH_Helper Strategy Core + MockBridge
            acct = bridge.get_account()
            wh_out, wh_res = run_once(
                state=wh_state,
                snapshot=quote,
                account=acct,
                frame=frame,
                spec=spec,
                settings=settings,
                bridge=bridge,
                session_open=cur_session.session_open,
                session_close=cur_session.session_close,
                multiplier=str(spec["multiplier"]),
                contract_id=symbol,
                candle_id=row["candle_id"],
                session_window=cur_session,
            )
            wh_reason = wh_out["decision"].get("reason", "")
            wh_reasons.append(wh_reason)

            # 2) Reference OnlineTrader dsv_core.transition
            ot_tick = {
                "instrument": symbol,
                "last": row["last"],
                "bid1": row["bid1"],
                "ask1": row["ask1"],
                "day_high": row["day_high"],
                "day_low": row["day_low"],
                "upper_limit": row["upper_limit"],
                "lower_limit": row["lower_limit"],
                "native_time": row["bj_iso"],
                "tick_size": spec["tick_size"],
                "candle_id": row["candle_id"],
            }
            ot_market = {
                "tick": ot_tick,
                "session_open": cur_session.session_open,
                "session_close": cur_session.session_close,
                "opening_session": cur_session.is_opening_session,
                "available": "850000",
                "equity": "1000000",
                "risk_ratio": "0.15",
                "margin": "150000",
                "frozen_margin": "0",
                "pending_margin": "0",
                "symbol_margin": "0",
                "multiplier": str(spec["multiplier"]),
                "margin_per_lot": None,
            }
            if ot_state.get("position") is not None:
                prev_pos = ot_state["position"]
                updated_pos, events = ot_protect(prev_pos, ot_tick, settings, spec)
                ot_state["position"] = updated_pos
                closed_ev = next((e for e in events if e.get("remaining") is not None), None)
                if closed_ev is not None:
                    ot_reason = closed_ev.get("reason", "")
                    exit_count += 1
                else:
                    ot_reason = "HOLD_PROTECT"
            else:
                dec = ot_ordinary_entry(
                    ot_state,
                    frame,
                    ot_market,
                    spec,
                    settings,
                    active_symbols=1,
                    open_symbols=0 if wh_res is None and not bridge.get_positions() else len(bridge.get_positions()),
                )
                ot_reason = dec.get("reason", "")
                if ot_reason == "NORMAL_ENTRY":
                    entry_count += 1
            ot_reasons.append(ot_reason)

        self.assertEqual(wh_reasons, ot_reasons)
        return {
            "ticks": len(ticks),
            "entries": entry_count,
            "exits": exit_count,
            "trades": len(bridge.get_trades()),
        }

    def test_fakedata_cffex_if2701_parity(self) -> None:
        session = SessionWindow(
            trading_day="2026-11-25",
            session_open="2026-11-25T09:30:00+08:00",
            session_close="2026-11-25T15:00:00+08:00",
            is_opening_session=True,
            force_close_at_end=False,
        )
        spec = {
            "contract_id": "CFFEX.IF2701",
            "tick_size": "0.2",
            "multiplier": "300",
            "open_offset": "15",
            "stop_offset": "8",
            "profit_offset": "25",
            "half_close_ratio": "0.5",
            "order_volume": 1,
        }
        stats = self._run_parity_for_symbol(
            symbol="CFFEX.IF2701",
            spec=spec,
            session_window=session,
        )
        self.assertGreater(stats["entries"], 0)
        self.assertGreater(stats["trades"], 0)

    def test_fakedata_shfe_bu2701_parity(self) -> None:
        session = SessionWindow(
            trading_day="2026-11-25",
            session_open="2026-11-25T09:00:00+08:00",
            session_close="2026-11-25T15:00:00+08:00",
            is_opening_session=True,
            force_close_at_end=False,
        )
        spec = {
            "contract_id": "SHFE.bu2701",
            "tick_size": "1",
            "multiplier": "10",
            "open_offset": "20",
            "stop_offset": "10",
            "profit_offset": "30",
            "half_close_ratio": "0.5",
            "order_volume": 1,
        }
        stats = self._run_parity_for_symbol(
            symbol="SHFE.bu2701",
            spec=spec,
            session_window=None,
        )
        self.assertGreater(stats["entries"], 0)
        self.assertGreater(stats["trades"], 0)


if __name__ == "__main__":
    unittest.main()
