"""Cross-repo parity tests running OnlineTrader DsvSession against Strategy Core + MockBridge."""

from __future__ import annotations

from collections import Counter
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from decimal import Decimal
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import time
import unittest

_WH_SRC = Path(__file__).resolve().parents[2] / "src"
if str(_WH_SRC) not in sys.path:
    sys.path.insert(0, str(_WH_SRC))

from bridges.mock import MockBridge
from contracts import AccountSnapshot, Order, OrderIntent, OrderStatus, Position
from strategy_core.execution.close_routes import close_routes as wh_close_routes
from strategy_core.market.market_data import normalize_ctp_depth
from strategy_core.runtime import MultiSymbolRunner, run_once
from strategy_core.scheduling import SessionWindow, resolve_session_window
from strategy_core.state import default_symbol_state

# Documented semantic normalization between OnlineTrader native_offset and WH_Helper contracts.Offset:
#   OPEN <-> OPEN, CLOSETODAY <-> CLOSE_TODAY, CLOSE <-> CLOSE, CLOSEYESTERDAY <-> CLOSE_YESTERDAY
# (Never flattens CLOSE_TODAY / CLOSE_YESTERDAY into CLOSE!)
_OT_TO_WH_OFFSET: dict[str, str] = {
    "OPEN": "OPEN",
    "CLOSETODAY": "CLOSE_TODAY",
    "CLOSE": "CLOSE",
    "CLOSEYESTERDAY": "CLOSE_YESTERDAY",
}

_ONLINE_TRADER_ROOT = Path(os.environ.get("ONLINE_TRADER_ROOT", r"E:\online-trader"))
_ONLINE_TRADER_BASELINE_COMMIT = "dde3f10148a11b7e8507a871ce0e46f686e1149d"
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


class _FakeFeed:
    def __init__(self, batches: list[list]) -> None:
        self._batches = list(batches)
        self.started_contracts: list[str] = []

    def start(self, contracts) -> None:
        self.started_contracts = list(contracts)

    def poll_supervision(self) -> None:
        return None

    def drain_snapshots(self) -> list:
        return self._batches.pop(0) if self._batches else []

    def status(self) -> dict:
        return {"state": "CONNECTED"}

    def close(self) -> None:
        return None


class _SimpleRecordingPort:
    def __init__(self) -> None:
        self.orders: list[dict] = []
        self.cancels: list[dict] = []

    def send(self, effect):
        self.orders.append(dict(effect))
        return {"accepted": True}

    def cancel(self, effect):
        self.cancels.append(dict(effect))
        return {"accepted": True}


def _load_ot_runtime():
    ot_src = _ONLINE_TRADER_ROOT / "src"
    if str(ot_src) not in sys.path:
        sys.path.append(str(ot_src))
    from online_trader.configuration.baseline import load_confirmed_baseline
    from online_trader.configuration.dsv import DsvProfile
    from online_trader.dsv_runtime.runner import DsvSession

    return load_confirmed_baseline, DsvProfile, DsvSession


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


class StrategyCoreRuntimeParityTests(unittest.TestCase):
    """Runtime edge-case & OnlineTrader behavioral parity tests (no external fixture needed)."""

    def _make_snap(self, contract_id: str, last: float, bid1: float, ask1: float, tick_size: str = "1"):
        symbol = contract_id.split(".")[-1]
        exchange = contract_id.split(".")[0]
        return normalize_ctp_depth(
            {
                "InstrumentID": symbol,
                "ExchangeID": exchange,
                "ActionDay": "20261215",
                "TradingDay": "20261215",
                "UpdateTime": "14:59:50",
                "UpdateMillisec": 0,
                "LastPrice": last,
                "BidPrice1": bid1,
                "AskPrice1": ask1,
                "HighestPrice": last + 30.0,
                "LowestPrice": last - 30.0,
                "UpperLimitPrice": last + 500.0,
                "LowerLimitPrice": last - 500.0,
            },
            contract_id=contract_id,
            source_epoch=1,
            recv_seq=1,
            received_mono_ns=time.monotonic_ns(),
            tick_size=tick_size,
        )

    def test_no_tick_scheduled_close_via_multisymbol_runner(self) -> None:
        bridge = MockBridge(auto_fill=True)
        bridge.connect()
        bridge.seed_position("CFFEX.IF2701", "LONG", today_qty=1)

        feed = _FakeFeed([[]])
        spec = {
            "contract_id": "CFFEX.IF2701",
            "tick_size": "0.2",
            "multiplier": "300",
            "open_offset": "20",
            "stop_offset": "10",
            "profit_offset": "30",
            "order_volume": 1,
        }
        with tempfile.TemporaryDirectory() as tmp:
            runner = MultiSymbolRunner(
                symbols=[spec],
                settings={"close_before_seconds": 30},
                bridge=bridge,
                market_feed=feed,
                state_path=str(Path(tmp) / "state.json"),
            )
            runner.state_by_symbol["CFFEX.IF2701"]["position"] = {
                "direction": "LONG",
                "owned": 1,
                "theory": "3980.0",
                "stop": "10.0",
                "profit": "30.0",
                "peak": "0",
                "protected": False,
                "half_stage": 0,
                "exit_target": None,
            }
            events = runner.step(now=datetime(2026, 12, 15, 14, 59, 45, tzinfo=_BJ))
            self.assertEqual(len(events), 1)
            self.assertEqual(events[0]["outcome"]["decision"]["reason"], "SCHEDULED_CLOSE")
            self.assertEqual(bridge.get_positions(), [])

    def test_multi_event_protect_partial_and_stop_loss_same_tick(self) -> None:
        bridge = MockBridge(auto_fill=True)
        bridge.connect()
        bridge.seed_position("CFFEX.IF2701", "LONG", today_qty=2)

        st = default_symbol_state()
        st["position"] = {
            "direction": "LONG",
            "owned": 2,
            "theory": "4000.0",
            "stop": "10.0",
            "profit": "20.0",
            "peak": "0",
            "protected": False,
            "half_stage": 1,
            "exit_target": None,
        }
        settings = {
            "protect_80_enabled": False,
            "half_close_enabled": True,
            "half_stage2": True,
            "half_stage2_trigger_ratio": "0.6",
            "half_pullback_close": True,
            "trailing_activate_ratio": "0",
        }
        # Price drops below theory - stop AND triggers half_pullback_close -> both PARTIAL_STAGE_2 and STOP_LOSS
        snap = self._make_snap("CFFEX.IF2701", 3985.0, 3984.8, 3985.2, tick_size="0.2")
        out, res = run_once(
            state=st,
            snapshot=snap,
            account=bridge.get_account(),
            frame={"wall_time": "2026-12-15T10:00:00+08:00"},
            spec={"contract_id": "CFFEX.IF2701", "tick_size": "0.2", "multiplier": "300", "half_close_ratio": "0.5"},
            settings=settings,
            bridge=bridge,
        )
        self.assertEqual(out["decision"]["reason"], "STOP_LOSS")
        self.assertIsNotNone(res)
        self.assertEqual(bridge.get_positions(), [])

    def test_close_rejected_retries_and_cancel_partial_fill_records_fill(self) -> None:
        bridge = MockBridge(auto_fill=False)
        bridge.connect()
        bridge.seed_position("DCE.y2701", "LONG", today_qty=2)

        st = default_symbol_state()
        st["position"] = {
            "direction": "LONG",
            "owned": 2,
            "theory": "8000",
            "stop": "10",
            "profit": "30",
            "peak": "0",
            "protected": False,
            "half_stage": 0,
            "exit_target": None,
        }
        spec = {"contract_id": "DCE.y2701", "tick_size": "2", "multiplier": "10"}
        settings = {"protect_80_enabled": False, "trailing_activate_ratio": "0", "pending_cancel_seconds": 5}

        # 1) Reject close on first tick -> next tick retries via EXIT_RETRY
        bridge.set_next_rejection("BUSY")
        snap = self._make_snap("DCE.y2701", 7985.0, 7984.0, 7986.0, tick_size="2")
        out1, res1 = run_once(
            state=st,
            snapshot=snap,
            account=bridge.get_account(),
            frame={"wall_time": "2026-12-15T10:00:00+08:00"},
            spec=spec,
            settings=settings,
            bridge=bridge,
        )
        self.assertEqual(out1["decision"]["reason"], "STOP_LOSS")
        self.assertFalse(res1.ok)

        out2, res2 = run_once(
            state=st,
            snapshot=snap,
            account=bridge.get_account(),
            frame={"wall_time": "2026-12-15T10:00:01+08:00"},
            spec=spec,
            settings=settings,
            bridge=bridge,
        )
        self.assertEqual(out2["decision"]["reason"], "EXIT_RETRY")
        self.assertTrue(res2.ok)
        assert res2.order_id is not None

        # 2) Partial fill 1 lot then timeout cancel -> partial fill is preserved in fills & position
        bridge.fill_order(res2.order_id, fill_qty=1)
        st["pending_order"]["submitted_at"] = time.time() - 30.0
        out3, res3 = run_once(
            state=st,
            snapshot=snap,
            account=bridge.get_account(),
            frame={"wall_time": "2026-12-15T10:00:40+08:00"},
            spec=spec,
            settings=settings,
            bridge=bridge,
        )
        self.assertEqual(out3["decision"]["reason"], "PENDING_TIMEOUT_CANCEL")
        self.assertEqual(res3.status, OrderStatus.CANCELED)
        self.assertEqual(st["position"]["owned"], 1)
        self.assertTrue(any(f["effect"] == "REDUCE" and f["quantity"] == 1 for f in st["fills"]))

    def test_intraday_bar_consumption_and_net_loss_day_stop(self) -> None:
        bridge = MockBridge(auto_fill=True)
        bridge.connect()
        st = default_symbol_state()
        spec = {
            "contract_id": "DCE.y2701",
            "tick_size": "2",
            "multiplier": "10",
            "open_offset": "20",
            "stop_offset": "10",
            "profit_offset": "30",
            "order_volume": 1,
        }
        settings = {
            "max_net_loss_stops": 1,
            "geometry_filter_enabled": False,
            "protect_80_enabled": False,
            "trailing_activate_ratio": "0",
            "stop_day_on_profit": False,
        }
        # Entry tick at 10:00
        s1 = self._make_snap("DCE.y2701", 8020.0, 8018.0, 8020.0, tick_size="2")
        out1, _ = run_once(
            state=st,
            snapshot=s1,
            account=bridge.get_account(),
            frame={"wall_time": "2026-12-15T10:00:05+08:00"},
            spec=spec,
            settings=settings,
            bridge=bridge,
            candle_id="2026-12-15 10:00",
        )
        self.assertEqual(out1["decision"]["reason"], "NORMAL_ENTRY")
        self.assertEqual(st["last_signal_bar"], "2026-12-15 10:00")
        self.assertEqual(st["target_count"], 1)

        # Stop loss tick -> updates net_loss & triggers DAY_STOP via reduce_stops
        s2 = self._make_snap("DCE.y2701", 7985.0, 7984.0, 7986.0, tick_size="2")
        out2, _ = run_once(
            state=st,
            snapshot=s2,
            account=bridge.get_account(),
            frame={"wall_time": "2026-12-15T10:00:20+08:00"},
            spec=spec,
            settings=settings,
            bridge=bridge,
            candle_id="2026-12-15 10:00",
        )
        self.assertEqual(out2["decision"]["reason"], "STOP_LOSS")
        self.assertTrue(st["day_stop"])

        # Same bar or next bar is blocked by DAY_STOP
        out3, res3 = run_once(
            state=st,
            snapshot=s1,
            account=bridge.get_account(),
            frame={"wall_time": "2026-12-15T10:01:05+08:00"},
            spec=spec,
            settings=settings,
            bridge=bridge,
            candle_id="2026-12-15 10:01",
        )
        self.assertEqual(out3["decision"]["reason"], "DAY_STOP")
        self.assertIsNone(res3)

    def test_continuation_entry_follows_config_switch(self) -> None:
        spec = {
            "contract_id": "DCE.y2701",
            "tick_size": "2",
            "multiplier": "10",
            "open_offset": "20",
            "stop_offset": "10",
            "profit_offset": "30",
            "order_volume": 1,
        }
        for enabled, expected_reason in ((False, "TRIGGER_NOT_REACHED"), (True, "CONTINUATION_ENTRY")):
            bridge = MockBridge(auto_fill=True)
            bridge.connect()
            st = default_symbol_state()
            st["trading_day"] = "2026-12-15"
            st["night_reference"] = {
                "native_time": "2026-12-14T22:59:00+08:00",
                "high": "8050",
                "low": "8000",
                "last": "8040",
                "complete": True,
            }
            # last=8025 >= night_low+20 (8020) and < night_last (8040) -> LONG continuation,
            # while day_low=7995 + 20 = 8015 -> wait, make day_low=8020 so ordinary_entry line is 8040 (not reached)
            snap = normalize_ctp_depth(
                {
                    "InstrumentID": "y2701",
                    "ExchangeID": "DCE",
                    "ActionDay": "20261215",
                    "TradingDay": "20261215",
                    "UpdateTime": "09:00:10",
                    "UpdateMillisec": 0,
                    "LastPrice": 8025.0,
                    "BidPrice1": 8024.0,
                    "AskPrice1": 8026.0,
                    "HighestPrice": 8030.0,
                    "LowestPrice": 8020.0,
                    "UpperLimitPrice": 8500.0,
                    "LowerLimitPrice": 7500.0,
                },
                contract_id="DCE.y2701",
                source_epoch=1,
                recv_seq=1,
                received_mono_ns=time.monotonic_ns(),
                tick_size="2",
            )
            session = SessionWindow(
                trading_day="2026-12-15",
                session_open="2026-12-15T09:00:00+08:00",
                session_close="2026-12-15T15:00:00+08:00",
                is_opening_session=True,
                force_close_at_end=True,
            )
            out, _ = run_once(
                state=st,
                snapshot=snap,
                account=bridge.get_account(),
                frame={"wall_time": "2026-12-15T09:00:10+08:00"},
                spec=spec,
                settings={
                    "continuation_entry": enabled,
                    "geometry_filter_enabled": False,
                    "morning_open_gap_block_enabled": False,
                    "no_open_after_open": False,
                },
                bridge=bridge,
                session_window=session,
                candle_id="2026-12-15 09:00",
            )
            self.assertEqual(out["decision"]["reason"], expected_reason)


@unittest.skipUnless(_FAKE_DB_PATH.exists(), "E:\\online-trader fakedata fixture not available")
class OnlineTraderFakeDataParityTests(unittest.TestCase):
    baseline_commit = _ONLINE_TRADER_BASELINE_COMMIT

    def setUp(self) -> None:
        cfg_path = Path(__file__).resolve().parents[2] / "config" / "symbols_sim.json"
        self.cfg = json.loads(cfg_path.read_text(encoding="utf-8"))

    def _verify_online_trader_baseline_sha(self) -> None:
        proc = subprocess.run(
            ["git", "-C", str(_ONLINE_TRADER_ROOT), "rev-parse", "HEAD"],
            capture_output=True,
            text=True,
            check=False,
        )
        if proc.returncode != 0:
            self.fail(f"Unable to verify OnlineTrader git HEAD at {_ONLINE_TRADER_ROOT}: {proc.stderr.strip()}")
        actual_sha = proc.stdout.strip()
        self.assertEqual(
            actual_sha,
            _ONLINE_TRADER_BASELINE_COMMIT,
            f"OnlineTrader HEAD mismatch: expected {_ONLINE_TRADER_BASELINE_COMMIT}, got {actual_sha}",
        )

    def _run_dsv_session_parity(
        self,
        *,
        symbol: str,
        spec: dict,
        session_window: SessionWindow | None,
        trade_overrides: dict | None = None,
    ) -> dict[str, int]:
        self._verify_online_trader_baseline_sha()
        load_confirmed_baseline, DsvProfile, DsvSession = _load_ot_runtime()
        ticks = _load_ticks(symbol, limit=1500, stride=15)
        self.assertGreater(len(ticks), 100)

        base_settings = load_confirmed_baseline()[0].to_settings()
        base_settings["trade"].update(
            {
                "aggressive_mode": False,
                "passive_entry_first": False,
                "max_risk_ratio": 0.85,
                "total_margin_cap": 0.7,
                "risk_per_trade_ratio": 0.002,
                "max_volume": 30,
                "min_one_lot_fallback": True,
                "max_daily_orders": 200,
                "max_net_loss_stops": 0,
                "month_stop_days": 0,
                "max_symbols_enabled": False,
                "participate_auction": False,
                "no_open_after_open": False,
                "no_open_after_open_minutes": 0,
                "no_open_before_close_minutes": 0,
                "close_before_seconds": 0,
                "max_quote_age_seconds": 0,
                "min_days_to_expiry": 5,
                "geometry_filter_enabled": False,
                "first_minute_jump_block_enabled": False,
                "first_minute_hysteresis_enabled": False,
                "morning_open_gap_block_enabled": False,
                "near_limit_block_enabled": False,
                "take_profit_limit_block_enabled": False,
                "stop_cooldown_enabled": False,
                "require_trigger_update": False,
                "no_chase_after_act": False,
                "continuation_entry": False,
                "protect_80_enabled": True,
                "protect_80_ratio": 0.8,
                "protect_keep_ratio": 0.5,
                "protect_stop_day": False,
                "stop_day_on_trailing": False,
                "stop_day_on_profit": True,
                "half_close_enabled": False,
                "half_stage2": False,
                "trailing_activate_ratio": 0.8,
                "trailing_pullback_ratio": 0.1,
            }
        )
        if trade_overrides:
            base_settings["trade"].update(trade_overrides)
        base_settings["symbols"] = [
            {
                "name": symbol,
                "code": symbol,
                "open_offset": float(spec["open_offset"]),
                "stop_offset": float(spec["stop_offset"]),
                "profit_offset": float(spec["profit_offset"]),
                "order_volume": int(spec["order_volume"]),
                "half_close_ratio": float(spec["half_close_ratio"]),
                "hysteresis_points": float(spec.get("hysteresis_points", 0) or 0),
            }
        ]
        profile = DsvProfile.from_settings(base_settings)
        port = _SimpleRecordingPort()

        bridge = MockBridge(
            equity="1000000",
            available="850000",
            risk_ratio="0.15",
            auto_fill=True,
        )
        bridge.connect()

        wh_state = default_symbol_state()
        wh_reasons: list[str] = []
        ot_reasons: list[str] = []

        first_session = session_window or resolve_session_window(
            symbol, datetime.fromisoformat(ticks[0]["bj_iso"])
        )

        with tempfile.TemporaryDirectory() as tmp:
            session = DsvSession(
                Path(tmp) / "facts.db",
                account_key=f"DEV:parity-{symbol}",
                provider="OFFLINE",
                trading_day=first_session.trading_day,
                profile=profile,
                port=port,
            )
            try:
                session.command({"id": "start", "action": "START"})
                pending_facts: list[dict] = []
                ot_long_qty = 0
                ot_short_qty = 0
                ot_active_dir: str | None = None
                ot_seq = 0

                for seq, row in enumerate(ticks, start=1):
                    ot_seq += 1
                    cur_session = session_window or resolve_session_window(
                        symbol, datetime.fromisoformat(row["bj_iso"])
                    )
                    open_utc = (
                        datetime.fromisoformat(cur_session.session_open)
                        .astimezone(timezone.utc)
                        .isoformat()
                        .replace("+00:00", "Z")
                    )
                    close_utc = (
                        datetime.fromisoformat(cur_session.session_close)
                        .astimezone(timezone.utc)
                        .isoformat()
                        .replace("+00:00", "Z")
                    )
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
                    wh_out, _ = run_once(
                        state=wh_state,
                        snapshot=quote,
                        account=bridge.get_account(),
                        frame={
                            "wall_time": row["bj_iso"],
                            "wall_reads": {"opening_observation": row["bj_iso"]},
                        },
                        spec=spec,
                        settings=base_settings["trade"],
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

                    ot_market_entry = {
                        "contract_id": symbol,
                        "ticks": [
                            {
                                "native_time": row["utc_iso"],
                                "candle_id": row["candle_id"],
                                "last": row["last"],
                                "day_high": row["day_high"],
                                "day_low": row["day_low"],
                                "bid1": row["bid1"],
                                "ask1": row["ask1"],
                                "tick_size": spec["tick_size"],
                                "lower_limit": row["lower_limit"],
                                "upper_limit": row["upper_limit"],
                            }
                        ],
                        "opening_session": cur_session.is_opening_session,
                        "session_open": open_utc,
                        "session_close": close_utc,
                        "wall_reads": {"opening_observation": row["utc_iso"]},
                        "long_qty": ot_long_qty,
                        "short_qty": ot_short_qty,
                        "long_today": ot_long_qty,
                        "long_historical": 0,
                        "short_today": ot_short_qty,
                        "short_historical": 0,
                        "available": "850000",
                        "equity": "1000000",
                        "risk_ratio": "0.15",
                        "margin": "150000",
                        "frozen_margin": "0",
                        "pending_margin": "0",
                        "symbol_margin": "0",
                        "multiplier": str(spec["multiplier"]),
                    }
                    if cur_session.force_close_at_end:
                        ot_market_entry["liquidation_at"] = close_utc
                    ot_frame = {
                        "id": f"round-{ot_seq}",
                        "sequence": ot_seq,
                        "session_id": "parity-session",
                        "wall_time": row["utc_iso"],
                        "monotonic_ms": ot_seq * 1000,
                        "market": [ot_market_entry],
                        "native": pending_facts,
                    }
                    pending_facts = []
                    receipt = session.apply_round(ot_frame)
                    decs = receipt["decisions"]
                    ot_reason = decs[-1].get("reason", "")
                    if ot_reason == "POSITION_OR_ENTRY_PENDING":
                        ot_reason = "HOLD_PROTECT"
                    elif ot_reason == "PROTECTION_EXIT_AWAITING_SYNC":
                        ot_reason = "HOLD_PROTECT"
                    elif ot_reason == "PROTECTION_EXIT_SYNCHRONIZED":
                        # DsvSession uses an extra tick for 5s protection-sync completion before next entry check;
                        # re-evaluate on the same tick after sync clears position so both engines stay lockstep.
                        ot_seq += 1
                        receipt = session.apply_round(
                            ot_frame | {"id": f"round-{ot_seq}-postsync", "sequence": ot_seq, "native": []}
                        )
                        ot_reason = receipt["decisions"][-1].get("reason", "")
                    ot_reasons.append(ot_reason)

                    for eff in receipt["effects"]:
                        if eff["kind"] == "SEND":
                            cid = eff["child_order_id"]
                            qty = int(eff["quantity"])
                            pending_facts.append(
                                {
                                    "kind": "ORDER",
                                    "child_order_id": cid,
                                    "native_order_id": f"{cid}|nat",
                                    "status": "FILLED",
                                    "filled_qty": qty,
                                }
                            )
                            pending_facts.append(
                                {
                                    "kind": "TRADE",
                                    "child_order_id": cid,
                                    "native_order_id": f"{cid}|nat",
                                    "native_trade_id": f"trd-{seq}-{cid}",
                                    "quantity": qty,
                                    "price": row["last"],
                                }
                            )
                            if eff["native_offset"] == "OPEN":
                                if eff["direction"] == "BUY":
                                    ot_long_qty += qty
                                    ot_active_dir = "LONG"
                                else:
                                    ot_short_qty += qty
                                    ot_active_dir = "SHORT"
                            else:
                                if ot_active_dir == "LONG":
                                    ot_long_qty = max(0, ot_long_qty - qty)
                                else:
                                    ot_short_qty = max(0, ot_short_qty - qty)

                    # Verify per-tick position parity between WH_Helper and OnlineTrader
                    wh_acct = bridge.get_account()
                    wh_long = sum(
                        p.total_qty
                        for p in (wh_acct.positions or [])
                        if p.contract == symbol and p.direction == "LONG"
                    )
                    wh_short = sum(
                        p.total_qty
                        for p in (wh_acct.positions or [])
                        if p.contract == symbol and p.direction == "SHORT"
                    )
                    self.assertEqual(
                        (wh_long, wh_short),
                        (ot_long_qty, ot_short_qty),
                        f"Position mismatch at tick {seq} ({row['bj_iso']})",
                    )
            finally:
                ot_snap = session.snapshot()
                session.close()

        self.assertEqual(wh_reasons, ot_reasons)
        self.assertEqual(len(bridge.submitted_intents), len(port.orders))
        # Verify exact per-order side, offset (preserving CLOSE_TODAY vs CLOSE!), quantity, and price policy parity
        for idx, (wh_intent, ot_order) in enumerate(zip(bridge.submitted_intents, port.orders)):
            ot_norm_offset = _OT_TO_WH_OFFSET.get(ot_order["native_offset"], ot_order["native_offset"])
            self.assertEqual(
                (wh_intent.side, wh_intent.offset, int(wh_intent.quantity)),
                (ot_order["direction"], ot_norm_offset, int(ot_order["quantity"])),
                f"Order #{idx} mismatch: wh={wh_intent} vs ot={ot_order}",
            )
            if wh_intent.price_type == "LIMIT" and ot_order.get("limit_price") is not None:
                self.assertEqual(
                    Decimal(str(wh_intent.price)),
                    Decimal(str(ot_order["limit_price"])),
                    f"Order #{idx} LIMIT price mismatch: wh={wh_intent} vs ot={ot_order}",
                )
        ot_sym = ot_snap["symbols"][symbol]
        self.assertEqual(wh_state.get("last_signal_bar"), ot_sym.get("last_signal_bar"))
        self.assertEqual(bool(wh_state.get("day_stop")), bool(ot_sym.get("day_stop")))
        if wh_state.get("position") is not None and ot_sym.get("position") is not None:
            self.assertEqual(bool(wh_state["position"].get("protected")), bool(ot_sym["position"].get("protected")))
            self.assertEqual(int(wh_state["position"].get("half_stage", 0)), int(ot_sym["position"].get("half_stage", 0)))
        return {
            "ticks": len(ticks),
            "wh_intents": len(bridge.submitted_intents),
            "ot_orders": len(port.orders),
            "reason_counts": dict(Counter(wh_reasons)),
            "wh_offsets": [i.offset for i in bridge.submitted_intents],
            "ot_offsets": [_OT_TO_WH_OFFSET.get(o["native_offset"], o["native_offset"]) for o in port.orders],
        }

    def _run_scripted_parity(
        self,
        *,
        symbol: str,
        spec: dict,
        trading_day: str,
        steps: list[dict],
        trade_overrides: dict | None = None,
    ) -> dict:
        """Run deterministic scripted ticks identically on OnlineTrader DsvSession and WH_Helper run_once."""
        self._verify_online_trader_baseline_sha()
        load_confirmed_baseline, DsvProfile, DsvSession = _load_ot_runtime()

        base_settings = load_confirmed_baseline()[0].to_settings()
        base_settings["trade"].update(
            {
                "aggressive_mode": False,
                "passive_entry_first": False,
                "max_risk_ratio": 0.85,
                "total_margin_cap": 0.7,
                "risk_per_trade_ratio": 0.002,
                "max_volume": 30,
                "min_one_lot_fallback": True,
                "max_daily_orders": 200,
                "max_net_loss_stops": 0,
                "month_stop_days": 0,
                "max_symbols_enabled": False,
                "participate_auction": False,
                "no_open_after_open": False,
                "no_open_after_open_minutes": 0,
                "no_open_before_close_minutes": 0,
                "close_before_seconds": 0,
                "max_quote_age_seconds": 0,
                "min_days_to_expiry": 5,
                "geometry_filter_enabled": False,
                "first_minute_jump_block_enabled": False,
                "first_minute_hysteresis_enabled": False,
                "morning_open_gap_block_enabled": False,
                "near_limit_block_enabled": False,
                "take_profit_limit_block_enabled": False,
                "stop_cooldown_enabled": False,
                "require_trigger_update": False,
                "no_chase_after_act": False,
                "continuation_entry": False,
                "protect_80_enabled": True,
                "protect_80_ratio": 0.8,
                "protect_keep_ratio": 0.5,
                "protect_stop_day": False,
                "stop_day_on_trailing": False,
                "stop_day_on_profit": True,
                "half_close_enabled": False,
                "half_stage2": False,
                "trailing_activate_ratio": 0.8,
                "trailing_pullback_ratio": 0.1,
            }
        )
        if trade_overrides:
            base_settings["trade"].update(trade_overrides)
        base_settings["symbols"] = [
            {
                "name": symbol,
                "code": symbol,
                "open_offset": float(spec["open_offset"]),
                "stop_offset": float(spec["stop_offset"]),
                "profit_offset": float(spec["profit_offset"]),
                "order_volume": int(spec["order_volume"]),
                "half_close_ratio": float(spec["half_close_ratio"]),
                "hysteresis_points": float(spec.get("hysteresis_points", 0) or 0),
            }
        ]
        profile = DsvProfile.from_settings(base_settings)
        port = _SimpleRecordingPort()
        bridge = MockBridge(equity="1000000", available="850000", risk_ratio="0.15", auto_fill=True)
        bridge.connect()

        wh_state = default_symbol_state()
        wh_reasons: list[str] = []
        ot_reasons: list[str] = []
        ot_long_qty = 0
        ot_short_qty = 0
        ot_active_dir: str | None = None
        pending_facts: list[dict] = []
        ot_seq = 0

        with tempfile.TemporaryDirectory() as tmp:
            session = DsvSession(
                Path(tmp) / "facts.db",
                account_key=f"DEV:scripted-{symbol}",
                provider="OFFLINE",
                trading_day=trading_day,
                profile=profile,
                port=port,
            )
            try:
                session.command({"id": "start", "action": "START"})
                for idx, step in enumerate(steps, start=1):
                    ot_seq += 1
                    bj_dt = datetime.fromisoformat(step["bj_iso"])
                    utc_iso = bj_dt.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")
                    cur_session: SessionWindow = step["session"]
                    open_utc = (
                        datetime.fromisoformat(cur_session.session_open)
                        .astimezone(timezone.utc)
                        .isoformat()
                        .replace("+00:00", "Z")
                    )
                    close_utc = (
                        datetime.fromisoformat(cur_session.session_close)
                        .astimezone(timezone.utc)
                        .isoformat()
                        .replace("+00:00", "Z")
                    )
                    quote = _FakeQuote(
                        contract_id=symbol,
                        source_time_utc=utc_iso,
                        last=str(step["last"]),
                        day_high=str(step["day_high"]),
                        day_low=str(step["day_low"]),
                        bid1=str(step.get("bid1", step["last"])),
                        ask1=str(step.get("ask1", step["last"])),
                        tick_size=str(spec["tick_size"]),
                        lower_limit=str(step.get("lower_limit", "1000")),
                        upper_limit=str(step.get("upper_limit", "9000")),
                    )
                    wh_frame: dict = {"wall_time": step["bj_iso"]}
                    if step.get("opening_observation"):
                        wh_frame["wall_reads"] = {"opening_observation": step["bj_iso"]}
                    wh_out, _ = run_once(
                        state=wh_state,
                        snapshot=quote,
                        account=bridge.get_account(),
                        frame=wh_frame,
                        spec=spec,
                        settings=base_settings["trade"] | {"block_trading_breaks": False, "pending_cancel_seconds": 5},
                        bridge=bridge,
                        session_open=cur_session.session_open,
                        session_close=cur_session.session_close,
                        multiplier=str(spec["multiplier"]),
                        contract_id=symbol,
                        candle_id=step["candle_id"],
                        session_window=cur_session,
                    )
                    wh_reasons.append(wh_out["decision"].get("reason", ""))

                    ot_mkt: dict = {
                        "contract_id": symbol,
                        "ticks": [
                            {
                                "native_time": utc_iso,
                                "candle_id": step["candle_id"],
                                "last": str(step["last"]),
                                "day_high": str(step["day_high"]),
                                "day_low": str(step["day_low"]),
                                "bid1": str(step.get("bid1", step["last"])),
                                "ask1": str(step.get("ask1", step["last"])),
                                "tick_size": str(spec["tick_size"]),
                                "lower_limit": str(step.get("lower_limit", "1000")),
                                "upper_limit": str(step.get("upper_limit", "9000")),
                            }
                        ],
                        "opening_session": cur_session.is_opening_session,
                        "session_open": open_utc,
                        "session_close": close_utc,
                        "entry_close": close_utc,
                        "long_qty": ot_long_qty,
                        "short_qty": ot_short_qty,
                        "long_today": ot_long_qty,
                        "long_historical": 0,
                        "short_today": ot_short_qty,
                        "short_historical": 0,
                        "available": "850000",
                        "equity": "1000000",
                        "risk_ratio": "0.15",
                        "margin": "150000",
                        "frozen_margin": "0",
                        "pending_margin": "0",
                        "symbol_margin": "0",
                        "multiplier": str(spec["multiplier"]),
                    }
                    if cur_session.force_close_at_end:
                        ot_mkt["liquidation_at"] = close_utc
                    if step.get("opening_observation"):
                        ot_mkt["wall_reads"] = {"opening_observation": utc_iso}
                    if step.get("night_boundary_utc"):
                        ot_mkt["night_boundary"] = step["night_boundary_utc"]

                    ot_frame = {
                        "id": f"sround-{ot_seq}",
                        "sequence": ot_seq,
                        "session_id": "scripted-parity",
                        "wall_time": utc_iso,
                        "monotonic_ms": ot_seq * 1000,
                        "market": [ot_mkt],
                        "native": pending_facts,
                    }
                    pending_facts = []
                    receipt = session.apply_round(ot_frame)
                    ot_reason = receipt["decisions"][-1].get("reason", "")
                    if ot_reason in {"POSITION_OR_ENTRY_PENDING", "PROTECTION_EXIT_AWAITING_SYNC"}:
                        ot_reason = "HOLD_PROTECT"
                    elif ot_reason == "PROTECTION_EXIT_SYNCHRONIZED":
                        ot_seq += 1
                        receipt = session.apply_round(
                            ot_frame | {"id": f"sround-{ot_seq}-postsync", "sequence": ot_seq, "native": []}
                        )
                        ot_reason = receipt["decisions"][-1].get("reason", "")
                    ot_reasons.append(ot_reason)

                    for eff in receipt["effects"]:
                        if eff["kind"] == "SEND":
                            cid = eff["child_order_id"]
                            qty = int(eff["quantity"])
                            pending_facts.append(
                                {
                                    "kind": "ORDER",
                                    "child_order_id": cid,
                                    "native_order_id": f"{cid}|nat",
                                    "status": "FILLED",
                                    "filled_qty": qty,
                                }
                            )
                            pending_facts.append(
                                {
                                    "kind": "TRADE",
                                    "child_order_id": cid,
                                    "native_order_id": f"{cid}|nat",
                                    "native_trade_id": f"trd-{idx}-{cid}",
                                    "quantity": qty,
                                    "price": str(step["last"]),
                                }
                            )
                            if eff["native_offset"] == "OPEN":
                                if eff["direction"] == "BUY":
                                    ot_long_qty += qty
                                    ot_active_dir = "LONG"
                                else:
                                    ot_short_qty += qty
                                    ot_active_dir = "SHORT"
                            else:
                                if ot_active_dir == "LONG":
                                    ot_long_qty = max(0, ot_long_qty - qty)
                                else:
                                    ot_short_qty = max(0, ot_short_qty - qty)

                    wh_acct = bridge.get_account()
                    wh_long = sum(
                        p.total_qty for p in (wh_acct.positions or []) if p.contract == symbol and p.direction == "LONG"
                    )
                    wh_short = sum(
                        p.total_qty for p in (wh_acct.positions or []) if p.contract == symbol and p.direction == "SHORT"
                    )
                    self.assertEqual(
                        (wh_long, wh_short),
                        (ot_long_qty, ot_short_qty),
                        f"Scripted position mismatch at step {idx} ({step['bj_iso']})",
                    )
                ot_snap = session.snapshot()
            finally:
                session.close()

        self.assertEqual(wh_reasons, ot_reasons)
        self.assertEqual(len(bridge.submitted_intents), len(port.orders))
        for idx, (wh_intent, ot_order) in enumerate(zip(bridge.submitted_intents, port.orders)):
            ot_norm_offset = _OT_TO_WH_OFFSET.get(ot_order["native_offset"], ot_order["native_offset"])
            self.assertEqual(
                (wh_intent.side, wh_intent.offset, int(wh_intent.quantity)),
                (ot_order["direction"], ot_norm_offset, int(ot_order["quantity"])),
                f"Scripted order #{idx} mismatch: wh={wh_intent} vs ot={ot_order}",
            )
            if wh_intent.price_type == "LIMIT" and ot_order.get("limit_price") is not None:
                self.assertEqual(
                    Decimal(str(wh_intent.price)),
                    Decimal(str(ot_order["limit_price"])),
                    f"Scripted order #{idx} price mismatch",
                )
        ot_sym = ot_snap["symbols"][symbol]
        self.assertEqual(wh_state.get("last_signal_bar"), ot_sym.get("last_signal_bar"))
        self.assertEqual(bool(wh_state.get("day_stop")), bool(ot_sym.get("day_stop")))
        if wh_state.get("position") is not None and ot_sym.get("position") is not None:
            self.assertEqual(bool(wh_state["position"].get("protected")), bool(ot_sym["position"].get("protected")))
            self.assertEqual(int(wh_state["position"].get("half_stage", 0)), int(ot_sym["position"].get("half_stage", 0)))
        return {
            "reasons": wh_reasons,
            "reason_counts": dict(Counter(wh_reasons)),
            "wh_intents": list(bridge.submitted_intents),
            "ot_orders": list(port.orders),
            "wh_state": wh_state,
            "ot_state": ot_sym,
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
        stats = self._run_dsv_session_parity(
            symbol="CFFEX.IF2701",
            spec=spec,
            session_window=session,
        )
        self.assertEqual(stats["wh_intents"], stats["ot_orders"])
        self.assertGreater(stats["wh_intents"], 0)
        self.assertGreater(stats["reason_counts"].get("NORMAL_ENTRY", 0), 0)
        self.assertEqual(stats["wh_offsets"], stats["ot_offsets"])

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
        stats = self._run_dsv_session_parity(
            symbol="SHFE.bu2701",
            spec=spec,
            session_window=None,
        )
        self.assertEqual(stats["wh_intents"], stats["ot_orders"])
        self.assertGreater(stats["wh_intents"], 0)
        self.assertGreater(stats["reason_counts"].get("NORMAL_ENTRY", 0), 0)
        self.assertGreater(stats["reason_counts"].get("STOP_LOSS", 0), 0)
        self.assertIn("CLOSE_TODAY", stats["wh_offsets"])
        self.assertEqual(stats["wh_offsets"], stats["ot_offsets"])

    def test_fakedata_full_dsv_features_parity(self) -> None:
        """Full-feature DSV parity with geometry, first-minute, gap, limit, cooldown, half-close & continuation enabled."""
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
            "order_volume": 2,
        }
        full_overrides = {
            "geometry_filter_enabled": True,
            "first_minute_jump_block_enabled": True,
            "first_minute_hysteresis_enabled": True,
            "morning_open_gap_block_enabled": True,
            "near_limit_block_enabled": True,
            "take_profit_limit_block_enabled": True,
            "stop_cooldown_enabled": True,
            "stop_cooldown_minutes": 5,
            "no_chase_after_act": True,
            "continuation_entry": True,
            "half_close_enabled": True,
            "half_stage2": True,
            "close_before_seconds": 20,
        }
        stats = self._run_dsv_session_parity(
            symbol="CFFEX.IF2701",
            spec=spec,
            session_window=session,
            trade_overrides=full_overrides,
        )
        self.assertEqual(stats["wh_intents"], stats["ot_orders"])
        self.assertGreater(stats["wh_intents"], 0)
        self.assertGreater(stats["reason_counts"].get("PARTIAL_STAGE_1", 0), 0)
        self.assertGreater(stats["reason_counts"].get("PROTECTION_ACTIVATED", 0), 0)
        self.assertGreater(stats["reason_counts"].get("TAKE_PROFIT", 0), 0)

    # --- Dedicated branch-verified OnlineTrader parity suite (TEST-01 Section 4.2) ---

    def test_parity_01_geometry_filter_block_and_allow_branches(self) -> None:
        # open_offset=20, stop_offset=10 -> geometry_limit = 2*20 - 10 = 30
        sess = SessionWindow("2026-12-18", "2026-12-18T09:00:00+08:00", "2026-12-18T15:00:00+08:00", True, False)
        spec = {
            "contract_id": "SHFE.rb2701",
            "tick_size": "1",
            "multiplier": "10",
            "open_offset": "20",
            "stop_offset": "10",
            "profit_offset": "30",
            "half_close_ratio": "0.5",
            "order_volume": 1,
        }
        # Block branch: amplitude 35 >= 30 -> GEOMETRY_BLOCK, bar NOT consumed
        res_block = self._run_scripted_parity(
            symbol="SHFE.rb2701",
            spec=spec,
            trading_day="2026-12-18",
            trade_overrides={"geometry_filter_enabled": True},
            steps=[
                {
                    "bj_iso": "2026-12-18T09:05:00+08:00",
                    "candle_id": "2026-12-18 09:05",
                    "last": 3525,
                    "day_high": 3535,
                    "day_low": 3500,
                    "session": sess,
                },
            ],
        )
        self.assertEqual(res_block["reason_counts"].get("GEOMETRY_BLOCK"), 1)
        self.assertEqual(len(res_block["wh_intents"]), 0)
        self.assertIsNone(res_block["wh_state"]["last_signal_bar"])

        # Allow branch: amplitude 25 < 30 -> NORMAL_ENTRY, bar consumed identically
        res_allow = self._run_scripted_parity(
            symbol="SHFE.rb2701",
            spec=spec,
            trading_day="2026-12-18",
            trade_overrides={"geometry_filter_enabled": True},
            steps=[
                {
                    "bj_iso": "2026-12-18T09:05:00+08:00",
                    "candle_id": "2026-12-18 09:05",
                    "last": 3520,
                    "day_high": 3525,
                    "day_low": 3500,
                    "session": sess,
                },
            ],
        )
        self.assertEqual(res_allow["reason_counts"].get("NORMAL_ENTRY"), 1)
        self.assertEqual(len(res_allow["wh_intents"]), 1)
        self.assertEqual(res_allow["wh_state"]["last_signal_bar"], "2026-12-18 09:05")

    def test_parity_02_first_minute_hysteresis_and_jump_block(self) -> None:
        sess = SessionWindow("2026-12-18", "2026-12-18T09:00:00+08:00", "2026-12-18T15:00:00+08:00", True, False)
        spec = {
            "contract_id": "SHFE.rb2701",
            "tick_size": "1",
            "multiplier": "10",
            "open_offset": "20",
            "stop_offset": "10",
            "profit_offset": "30",
            "half_close_ratio": "0.5",
            "hysteresis_points": "5",
            "order_volume": 1,
        }
        # Subcase A: First-minute hysteresis blocks (HYSTERESIS_NOT_READY, consumes bar),
        # reverse pullback arms hysteresis, next minute breakout allows NORMAL_ENTRY!
        res_hyst = self._run_scripted_parity(
            symbol="SHFE.rb2701",
            spec=spec,
            trading_day="2026-12-18",
            trade_overrides={
                "first_minute_hysteresis_enabled": True,
                "first_minute_jump_block_enabled": False,
                "first_minute_observation_seconds": 60,
                "first_minute_hysteresis_ticks": 1.5,
            },
            steps=[
                # 09:00:10: LONG=3520, SHORT=3515, mid=3517.5; last=3519 within 1.5 ticks of LONG -> HYSTERESIS_NOT_READY
                {
                    "bj_iso": "2026-12-18T09:00:10+08:00",
                    "candle_id": "2026-12-18 09:00",
                    "last": 3519,
                    "day_high": 3535,
                    "day_low": 3500,
                    "session": sess,
                    "opening_observation": True,
                },
                # 09:01:05: reaches 3520 -> arms hysteresis (>= 3515 + 5) and triggers LONG NORMAL_ENTRY!
                {
                    "bj_iso": "2026-12-18T09:01:05+08:00",
                    "candle_id": "2026-12-18 09:01",
                    "last": 3520,
                    "day_high": 3535,
                    "day_low": 3500,
                    "session": sess,
                    "opening_observation": True,
                },
            ],
        )
        self.assertEqual(res_hyst["reasons"], ["HYSTERESIS_NOT_READY", "NORMAL_ENTRY"])
        self.assertEqual(len(res_hyst["wh_intents"]), 1)
        self.assertTrue(res_hyst["wh_state"]["hyst_armed"])

        # Subcase B: First-minute jump triggers FIRST_MINUTE_JUMP_DAY_STOP (day_stop=True) and blocks next bar
        res_jump = self._run_scripted_parity(
            symbol="SHFE.rb2701",
            spec=spec,
            trading_day="2026-12-18",
            trade_overrides={
                "first_minute_jump_block_enabled": True,
                "first_minute_hysteresis_enabled": False,
                "first_minute_observation_seconds": 60,
                "open_jump_block_ratio": 0.8,
                "entry_slip_ratio": 0.9,
            },
            steps=[
                # LONG=3520, profit=30, ratio=0.8 -> jump >= 24 pts -> last=3545 triggers jump day_stop!
                {
                    "bj_iso": "2026-12-18T09:00:10+08:00",
                    "candle_id": "2026-12-18 09:00",
                    "last": 3545,
                    "day_high": 3550,
                    "day_low": 3500,
                    "session": sess,
                    "opening_observation": True,
                },
                # Next minute: day_stop already latched -> DAY_STOP
                {
                    "bj_iso": "2026-12-18T09:01:10+08:00",
                    "candle_id": "2026-12-18 09:01",
                    "last": 3522,
                    "day_high": 3550,
                    "day_low": 3500,
                    "session": sess,
                    "opening_observation": True,
                },
            ],
        )
        self.assertTrue(res_jump["wh_state"]["day_stop"])
        self.assertEqual(res_jump["wh_state"]["day_stop_reason"], "FIRST_MINUTE_JUMP_DAY_STOP")
        self.assertEqual(res_jump["reasons"][-1], "DAY_STOP")

    def test_parity_03_night_reference_and_continuation_entry(self) -> None:
        night_sess = SessionWindow("2026-12-18", "2026-12-17T21:00:00+08:00", "2026-12-17T23:00:00+08:00", True, False)
        day_sess = SessionWindow("2026-12-18", "2026-12-18T09:00:00+08:00", "2026-12-18T15:00:00+08:00", True, True)
        spec = {
            "contract_id": "SHFE.rb2701",
            "tick_size": "1",
            "multiplier": "10",
            "open_offset": "20",
            "stop_offset": "10",
            "profit_offset": "30",
            "half_close_ratio": "0.5",
            "order_volume": 1,
        }
        # Subcase A: Night range [3500, 3540] last=3535 (blocked in night by 5m pre-close window),
        # morning 09:00:10 opens at 3525 (>= 3500+20 and < 3535) -> CONTINUATION_ENTRY!
        res_trig = self._run_scripted_parity(
            symbol="SHFE.rb2701",
            spec=spec,
            trading_day="2026-12-18",
            trade_overrides={
                "continuation_entry": True,
                "chase_window_minutes": 1,
                "no_open_before_close_minutes": 5,
            },
            steps=[
                {
                    "bj_iso": "2026-12-17T22:58:00+08:00",
                    "candle_id": "2026-12-17 22:58",
                    "last": 3535,
                    "day_high": 3540,
                    "day_low": 3500,
                    "session": night_sess,
                },
                {
                    "bj_iso": "2026-12-18T09:00:10+08:00",
                    "candle_id": "2026-12-18 09:00",
                    "last": 3525,
                    "day_high": 3528,
                    "day_low": 3520,
                    "session": day_sess,
                    "night_boundary_utc": "2026-12-17T14:58:00Z",
                },
            ],
        )
        self.assertEqual(res_trig["reasons"], ["CLOSE_ENTRY_WINDOW", "CONTINUATION_ENTRY"])
        self.assertEqual(len(res_trig["wh_intents"]), 1)
        self.assertEqual(res_trig["wh_intents"][0].side, "BUY")

        # Subcase B: Morning price 3536 (> night_last=3535) -> continuation does NOT trigger -> TRIGGER_NOT_REACHED
        res_notrig = self._run_scripted_parity(
            symbol="SHFE.rb2701",
            spec=spec,
            trading_day="2026-12-18",
            trade_overrides={
                "continuation_entry": True,
                "chase_window_minutes": 1,
                "no_open_before_close_minutes": 5,
            },
            steps=[
                {
                    "bj_iso": "2026-12-17T22:58:00+08:00",
                    "candle_id": "2026-12-17 22:58",
                    "last": 3535,
                    "day_high": 3540,
                    "day_low": 3500,
                    "session": night_sess,
                },
                {
                    "bj_iso": "2026-12-18T09:00:10+08:00",
                    "candle_id": "2026-12-18 09:00",
                    "last": 3536,
                    "day_high": 3538,
                    "day_low": 3530,
                    "session": day_sess,
                    "night_boundary_utc": "2026-12-17T14:58:00Z",
                },
            ],
        )
        self.assertEqual(res_notrig["reasons"], ["CLOSE_ENTRY_WINDOW", "TRIGGER_NOT_REACHED"])
        self.assertEqual(len(res_notrig["wh_intents"]), 0)

    def test_parity_04_half_close_stage1_stage2_and_subsequent_protection(self) -> None:
        sess = SessionWindow("2026-12-18", "2026-12-18T09:00:00+08:00", "2026-12-18T15:00:00+08:00", True, False)
        spec = {
            "contract_id": "SHFE.rb2701",
            "tick_size": "1",
            "multiplier": "10",
            "open_offset": "20",
            "stop_offset": "10",
            "profit_offset": "40",
            "half_close_ratio": "0.5",
            "order_volume": 4,
        }
        # Open 4 lots LONG @ theory 3520 (profit=40):
        #  - +20 pts (3540, 50% of profit) -> PARTIAL_STAGE_1 (4 -> 2 lots, CLOSE_TODAY 2)
        #  - +26 pts (3546, 65% >= 60% stage2 trigger) -> PARTIAL_STAGE_2 (2 -> 1 lot, CLOSE_TODAY 1)
        #  - +40 pts (3560, 100%) -> TAKE_PROFIT (1 -> 0 lots, CLOSE_TODAY 1)
        res = self._run_scripted_parity(
            symbol="SHFE.rb2701",
            spec=spec,
            trading_day="2026-12-18",
            trade_overrides={
                "half_close_enabled": True,
                "half_stage2": True,
                "half_stage2_trigger_ratio": 0.6,
                "protect_80_enabled": True,
                "protect_80_ratio": 0.8,
                "trailing_activate_ratio": 0.8,
            },
            steps=[
                {"bj_iso": "2026-12-18T09:10:00+08:00", "candle_id": "2026-12-18 09:10", "last": 3520, "day_high": 3522, "day_low": 3500, "session": sess},
                {"bj_iso": "2026-12-18T09:11:00+08:00", "candle_id": "2026-12-18 09:11", "last": 3540, "day_high": 3540, "day_low": 3500, "session": sess},
                {"bj_iso": "2026-12-18T09:12:00+08:00", "candle_id": "2026-12-18 09:12", "last": 3546, "day_high": 3546, "day_low": 3500, "session": sess},
                {"bj_iso": "2026-12-18T09:13:00+08:00", "candle_id": "2026-12-18 09:13", "last": 3560, "day_high": 3560, "day_low": 3500, "session": sess},
            ],
        )
        self.assertEqual(res["reasons"], ["NORMAL_ENTRY", "PARTIAL_STAGE_1", "PARTIAL_STAGE_2", "TAKE_PROFIT"])
        self.assertEqual(
            [(i.side, i.offset, i.quantity) for i in res["wh_intents"]],
            [("BUY", "OPEN", 4), ("SELL", "CLOSE_TODAY", 2), ("SELL", "CLOSE_TODAY", 1), ("SELL", "CLOSE_TODAY", 1)],
        )

    def test_parity_05_scheduled_close_with_force_close_at_end(self) -> None:
        sess = SessionWindow("2026-12-18", "2026-12-18T09:00:00+08:00", "2026-12-18T15:00:00+08:00", True, True)
        spec = {
            "contract_id": "SHFE.rb2701",
            "tick_size": "1",
            "multiplier": "10",
            "open_offset": "20",
            "stop_offset": "10",
            "profit_offset": "30",
            "half_close_ratio": "0.5",
            "order_volume": 2,
        }
        res = self._run_scripted_parity(
            symbol="SHFE.rb2701",
            spec=spec,
            trading_day="2026-12-18",
            trade_overrides={"close_before_seconds": 30},
            steps=[
                {"bj_iso": "2026-12-18T10:00:00+08:00", "candle_id": "2026-12-18 10:00", "last": 3520, "day_high": 3522, "day_low": 3500, "session": sess},
                {"bj_iso": "2026-12-18T14:59:45+08:00", "candle_id": "2026-12-18 14:59", "last": 3522, "day_high": 3525, "day_low": 3500, "session": sess},
            ],
        )
        self.assertEqual(res["reasons"], ["NORMAL_ENTRY", "SCHEDULED_CLOSE"])
        self.assertEqual(
            [(i.side, i.offset, i.quantity) for i in res["wh_intents"]],
            [("BUY", "OPEN", 2), ("SELL", "CLOSE_TODAY", 2)],
        )

    def test_parity_06_close_today_vs_historical_offset_parity(self) -> None:
        # Part A: Same-day close on CFFEX (combined -> CLOSE) vs SHFE (separated -> CLOSE_TODAY) against DsvSession
        cffex_sess = SessionWindow("2026-12-18", "2026-12-18T09:30:00+08:00", "2026-12-18T15:00:00+08:00", True, True)
        res_cffex = self._run_scripted_parity(
            symbol="CFFEX.IF2701",
            spec={
                "contract_id": "CFFEX.IF2701",
                "tick_size": "0.2",
                "multiplier": "300",
                "open_offset": "15",
                "stop_offset": "8",
                "profit_offset": "25",
                "half_close_ratio": "0.5",
                "order_volume": 1,
            },
            trading_day="2026-12-18",
            steps=[
                {"bj_iso": "2026-12-18T10:00:00+08:00", "candle_id": "2026-12-18 10:00", "last": 4015, "day_high": 4016, "day_low": 4000, "session": cffex_sess},
                {"bj_iso": "2026-12-18T10:01:00+08:00", "candle_id": "2026-12-18 10:01", "last": 4005, "day_high": 4016, "day_low": 4000, "session": cffex_sess},
            ],
        )
        self.assertEqual([i.offset for i in res_cffex["wh_intents"]], ["OPEN", "CLOSE"])

        # Part B: SHFE mixed today (2 lots) + yesterday (3 lots) close split parity against OnlineTrader close_routes
        self._verify_online_trader_baseline_sha()
        ot_src = _ONLINE_TRADER_ROOT / "src"
        if str(ot_src) not in sys.path:
            sys.path.append(str(ot_src))
        from online_trader.execution.close_routes import close_routes as ot_close_routes

        fills = [
            {
                "event_seq": 1,
                "contract_id": "SHFE.rb2701",
                "direction": "LONG",
                "trading_day": "2026-12-17",
                "quantity": 3,
                "effect": "OPEN",
                "trade_key": "t-hist",
                "position_cycle_id": "cyc-1",
            },
            {
                "event_seq": 2,
                "contract_id": "SHFE.rb2701",
                "direction": "LONG",
                "trading_day": "2026-12-18",
                "quantity": 2,
                "effect": "OPEN",
                "trade_key": "t-today",
                "position_cycle_id": "cyc-1",
            },
        ]
        native = {"today": 2, "historical": 3, "total": 5}
        wh_plan = wh_close_routes(
            contract_id="SHFE.rb2701",
            direction="LONG",
            current_day="2026-12-18",
            fills=fills,
            native=native,
            orders=[],
            target_quantity=5,
            position_cycle_id="cyc-1",
        )
        ot_plan = ot_close_routes(
            contract_id="SHFE.rb2701",
            direction="LONG",
            current_day="2026-12-18",
            fills=fills,
            native=native,
            orders=[],
            target_quantity=5,
            position_cycle_id="cyc-1",
        )
        self.assertEqual(wh_plan["routes"], ot_plan["routes"])
        self.assertEqual(
            wh_plan["routes"],
            [{"native_offset": "CLOSETODAY", "quantity": 2}, {"native_offset": "CLOSE", "quantity": 3}],
        )

        # Verify runner end-to-end dispatches exact [CLOSE_TODAY x2, CLOSE x3] on stop-loss
        bridge = MockBridge(auto_fill=True)
        bridge.connect()
        bridge.seed_position("SHFE.rb2701", "LONG", today_qty=2, yesterday_qty=3)
        st = default_symbol_state()
        st["trading_day"] = "2026-12-18"
        st["position_cycle_id"] = "cyc-1"
        st["fills"] = list(fills)
        st["position"] = {
            "direction": "LONG",
            "owned": 5,
            "theory": "3520",
            "stop": "10",
            "profit": "30",
            "peak": "0",
            "protected": False,
            "half_stage": 0,
            "exit_target": None,
        }
        shfe_sess = SessionWindow("2026-12-18", "2026-12-18T09:00:00+08:00", "2026-12-18T15:00:00+08:00", True, False)
        out, _ = run_once(
            state=st,
            snapshot=_FakeQuote("SHFE.rb2701", "2026-12-18T02:00:00Z", "3505", "3520", "3505", "3504", "3505", "1", "3200", "3800"),
            account=bridge.get_account(),
            frame={"wall_time": "2026-12-18T10:00:00+08:00"},
            spec={"contract_id": "SHFE.rb2701", "tick_size": "1", "multiplier": "10", "open_offset": "20", "stop_offset": "10", "profit_offset": "30", "order_volume": 5},
            settings={"block_trading_breaks": False},
            bridge=bridge,
            session_window=shfe_sess,
            contract_id="SHFE.rb2701",
        )
        self.assertEqual(out["decision"]["reason"], "STOP_LOSS")
        self.assertEqual(
            [(i.side, i.offset, i.quantity) for i in bridge.submitted_intents],
            [("SELL", "CLOSE_TODAY", 2), ("SELL", "CLOSE", 3)],
        )

    def test_parity_07_multi_contract_clock_and_pending_order_lifecycle(self) -> None:
        # Part A: Multi-contract A stale while B streams -> A executes scheduled close; B evaluated normally
        bridge = MockBridge(auto_fill=True)
        bridge.connect()
        bridge.seed_position("SHFE.rb2701", "LONG", today_qty=1)
        tick_b = normalize_ctp_depth(
            {
                "InstrumentID": "IF2701",
                "ExchangeID": "CFFEX",
                "ActionDay": "20261218",
                "TradingDay": "20261218",
                "UpdateTime": "14:59:50",
                "UpdateMillisec": 0,
                "LastPrice": 4000.0,
                "BidPrice1": 3999.8,
                "AskPrice1": 4000.2,
                "HighestPrice": 4005.0,
                "LowestPrice": 3995.0,
                "UpperLimitPrice": 4400.0,
                "LowerLimitPrice": 3600.0,
            },
            contract_id="CFFEX.IF2701",
            source_epoch=1,
            recv_seq=1,
            received_mono_ns=time.monotonic_ns(),
            tick_size="0.2",
        )
        symbols = [
            {"name": "螺纹", "contract_id": "SHFE.rb2701", "tick_size": "1", "multiplier": "10", "open_offset": "20", "stop_offset": "10", "profit_offset": "30", "order_volume": 1, "enabled": True},
            {"name": "股指", "contract_id": "CFFEX.IF2701", "tick_size": "0.2", "multiplier": "300", "open_offset": "20", "stop_offset": "10", "profit_offset": "30", "order_volume": 1, "enabled": True},
        ]
        with tempfile.TemporaryDirectory() as tmp:
            runner = MultiSymbolRunner(
                symbols=symbols,
                settings={"close_before_seconds": 30, "block_trading_breaks": True},
                bridge=bridge,
                market_feed=_FakeFeed([[tick_b]]),
                state_path=Path(tmp) / "state.json",
            )
            runner.state_by_symbol["SHFE.rb2701"]["position"] = {
                "direction": "LONG",
                "owned": 1,
                "theory": "3520",
                "stop": "10",
                "profit": "30",
                "peak": "0",
                "protected": False,
                "half_stage": 0,
                "exit_target": None,
            }
            events = runner.step(now=datetime(2026, 12, 18, 14, 59, 50, tzinfo=_BJ))
            by_cid = {e["contract_id"]: e for e in events}
            self.assertEqual(by_cid["SHFE.rb2701"]["outcome"]["decision"]["reason"], "SCHEDULED_CLOSE")
            self.assertEqual(by_cid["SHFE.rb2701"]["outcome"]["intent"].offset, "CLOSE_TODAY")
            self.assertIn("CFFEX.IF2701", by_cid)

        # Part B: Pending lifecycle (resting SUBMITTED -> PARTIAL 1/2 -> cancel CANCELED -> duplicate terminal idempotent)
        # compared directly against OnlineTrader DsvSession!
        self._verify_online_trader_baseline_sha()
        load_confirmed_baseline, DsvProfile, DsvSession = _load_ot_runtime()
        base_settings = load_confirmed_baseline()[0].to_settings()
        base_settings["trade"].update(
            {
                "geometry_filter_enabled": False,
                "first_minute_jump_block_enabled": False,
                "first_minute_hysteresis_enabled": False,
                "morning_open_gap_block_enabled": False,
                "near_limit_block_enabled": False,
                "take_profit_limit_block_enabled": False,
                "no_open_after_open": False,
                "no_open_before_close_minutes": 0,
                "close_before_seconds": 0,
                "max_quote_age_seconds": 0,
                "no_chase_after_act": False,
            }
        )
        base_settings["symbols"] = [
            {
                "name": "SHFE.rb2701",
                "code": "SHFE.rb2701",
                "open_offset": 20.0,
                "stop_offset": 10.0,
                "profit_offset": 30.0,
                "order_volume": 2,
                "half_close_ratio": 0.5,
                "hysteresis_points": 0,
            }
        ]
        profile = DsvProfile.from_settings(base_settings)
        port = _SimpleRecordingPort()
        wh_bridge = MockBridge(auto_fill=False)
        wh_bridge.connect()
        wh_state = default_symbol_state()
        sess_win = SessionWindow("2026-12-18", "2026-12-18T09:00:00+08:00", "2026-12-18T15:00:00+08:00", True, False)
        spec = {"contract_id": "SHFE.rb2701", "tick_size": "1", "multiplier": "10", "open_offset": "20", "stop_offset": "10", "profit_offset": "30", "half_close_ratio": "0.5", "order_volume": 2}
        q1 = _FakeQuote("SHFE.rb2701", "2026-12-18T02:00:00Z", "3520", "3522", "3500", "3519", "3520", "1", "3200", "3800")

        with tempfile.TemporaryDirectory() as tmp:
            ot_sess = DsvSession(
                Path(tmp) / "lc.db",
                account_key="DEV:lifecycle",
                provider="OFFLINE",
                trading_day="2026-12-18",
                profile=profile,
                port=port,
            )
            try:
                ot_sess.command({"id": "start", "action": "START"})
                # 1) Open 2 lots resting (SUBMITTED)
                wh_out1, wh_res1 = run_once(
                    state=wh_state,
                    snapshot=q1,
                    account=wh_bridge.get_account(),
                    frame={"wall_time": "2026-12-18T10:00:00+08:00"},
                    spec=spec,
                    settings=base_settings["trade"] | {"block_trading_breaks": False, "pending_cancel_seconds": 5},
                    bridge=wh_bridge,
                    session_window=sess_win,
                    candle_id="2026-12-18 10:00",
                )
                self.assertEqual(wh_out1["decision"]["reason"], "NORMAL_ENTRY")
                assert wh_res1 is not None and wh_res1.order_id is not None

                ot_r1 = ot_sess.apply_round(
                    {
                        "id": "lc1",
                        "sequence": 1,
                        "session_id": "lc",
                        "wall_time": "2026-12-18T02:00:00Z",
                        "monotonic_ms": 1000,
                        "market": [
                            {
                                "contract_id": "SHFE.rb2701",
                                "ticks": [{"native_time": "2026-12-18T02:00:00Z", "candle_id": "2026-12-18 10:00", "last": "3520", "day_high": "3522", "day_low": "3500", "bid1": "3519", "ask1": "3520", "tick_size": "1", "lower_limit": "3200", "upper_limit": "3800"}],
                                "opening_session": True,
                                "session_open": "2026-12-18T01:00:00Z",
                                "session_close": "2026-12-18T07:00:00Z",
                                "long_qty": 0,
                                "short_qty": 0,
                                "long_today": 0,
                                "long_historical": 0,
                                "short_today": 0,
                                "short_historical": 0,
                                "available": "850000",
                                "equity": "1000000",
                                "risk_ratio": "0.15",
                                "margin": "150000",
                                "frozen_margin": "0",
                                "pending_margin": "0",
                                "symbol_margin": "0",
                                "multiplier": "10",
                            }
                        ],
                        "native": [],
                    }
                )
                ot_cid = ot_r1["effects"][0]["child_order_id"]

                # 2) Partial fill 1 lot -> both preserve pending & protect 1 lot
                wh_bridge.fill_order(wh_res1.order_id, fill_qty=1)
                wh_out2, _ = run_once(
                    state=wh_state,
                    snapshot=q1,
                    account=wh_bridge.get_account(),
                    frame={"wall_time": "2026-12-18T10:00:02+08:00"},
                    spec=spec,
                    settings=base_settings["trade"] | {"block_trading_breaks": False, "pending_cancel_seconds": 5},
                    bridge=wh_bridge,
                    session_window=sess_win,
                    candle_id="2026-12-18 10:00",
                )
                self.assertEqual(wh_out2["decision"]["reason"], "PENDING_ORDER_ACTIVE")
                self.assertIsNotNone(wh_state["pending_order"])

                # 3) Cancel remainder (CANCELED with 1 filled) + duplicate terminal report on both
                wh_state["pending_order"]["submitted_at"] = time.time() - 30.0
                wh_out3, wh_res3 = run_once(
                    state=wh_state,
                    snapshot=q1,
                    account=wh_bridge.get_account(),
                    frame={"wall_time": "2026-12-18T10:00:10+08:00"},
                    spec=spec,
                    settings=base_settings["trade"] | {"block_trading_breaks": False, "pending_cancel_seconds": 5},
                    bridge=wh_bridge,
                    session_window=sess_win,
                    candle_id="2026-12-18 10:00",
                )
                self.assertEqual(wh_out3["decision"]["reason"], "PENDING_TIMEOUT_CANCEL")
                assert wh_res3 is not None
                self.assertEqual(wh_res3.status, OrderStatus.CANCELED)
                self.assertIsNone(wh_state["pending_order"])
                self.assertEqual(wh_state["position"]["owned"], 1)

                terminal_facts = [
                    {"kind": "ORDER", "child_order_id": ot_cid, "native_order_id": f"{ot_cid}|n", "status": "CANCELLED", "filled_qty": 1},
                    {"kind": "TRADE", "child_order_id": ot_cid, "native_order_id": f"{ot_cid}|n", "native_trade_id": "trd-p1", "quantity": 1, "price": "3520"},
                ]
                for seq_n, t_utc in ((2, "2026-12-18T02:00:10Z"), (3, "2026-12-18T02:00:12Z")):
                    ot_sess.apply_round(
                        {
                            "id": f"lc{seq_n}",
                            "sequence": seq_n,
                            "session_id": "lc",
                            "wall_time": t_utc,
                            "monotonic_ms": seq_n * 1000,
                            "market": [
                                {
                                    "contract_id": "SHFE.rb2701",
                                    "ticks": [{"native_time": t_utc, "candle_id": "2026-12-18 10:00", "last": "3520", "day_high": "3522", "day_low": "3500", "bid1": "3519", "ask1": "3520", "tick_size": "1", "lower_limit": "3200", "upper_limit": "3800"}],
                                    "opening_session": True,
                                    "session_open": "2026-12-18T01:00:00Z",
                                    "session_close": "2026-12-18T07:00:00Z",
                                    "long_qty": 1,
                                    "short_qty": 0,
                                    "long_today": 1,
                                    "long_historical": 0,
                                    "short_today": 0,
                                    "short_historical": 0,
                                    "available": "850000",
                                    "equity": "1000000",
                                    "risk_ratio": "0.15",
                                    "margin": "150000",
                                    "frozen_margin": "0",
                                    "pending_margin": "0",
                                    "symbol_margin": "0",
                                    "multiplier": "10",
                                }
                            ],
                            "native": terminal_facts,  # Sent TWICE to test duplicate terminal idempotency!
                        }
                    )
                ot_sym = ot_sess.snapshot()["symbols"]["SHFE.rb2701"]
                self.assertEqual(wh_state["position"]["owned"], ot_sym["position"]["owned"])
                self.assertEqual(wh_state["position"]["owned"], 1)
                self.assertEqual(len(wh_state["fills"]), 1)
                self.assertEqual(wh_state["fills"][0]["quantity"], 1)
            finally:
                ot_sess.close()


if __name__ == "__main__":
    unittest.main()
