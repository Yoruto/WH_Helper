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

_ONLINE_TRADER_BASELINE_COMMIT = "dde3f10148a11b7e8507a871ce0e46f686e1149d"
_STRICT_PARITY_REQUIRED = (
    os.environ.get("WH_REQUIRE_PARITY", "").strip().lower() in {"1", "true", "yes"}
    or bool(os.environ.get("ONLINE_TRADER_ROOT", "").strip())
    or bool(os.environ.get("ONLINE_TRADER_FIXTURE_DB", "").strip())
)


def _resolve_online_trader_root() -> Path | None:
    env_root = os.environ.get("ONLINE_TRADER_ROOT", "").strip()
    if env_root:
        return Path(env_root)
    sibling = Path(__file__).resolve().parents[3] / "online-trader"
    return sibling if sibling.exists() else None


def _resolve_fake_db_path(root: Path | None) -> Path | None:
    env_db = os.environ.get("ONLINE_TRADER_FIXTURE_DB", "").strip()
    if env_db:
        return Path(env_db)
    if root is None:
        return None
    return root / "qa" / "fixtures" / "market" / "synthetic" / "2026-11-25-fullmarket-v1" / "market_fixture.sqlite3"


_ONLINE_TRADER_ROOT = _resolve_online_trader_root()
_FAKE_DB_PATH = _resolve_fake_db_path(_ONLINE_TRADER_ROOT)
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
    open: str | None = None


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
    if _ONLINE_TRADER_ROOT is None or not _ONLINE_TRADER_ROOT.exists():
        raise AssertionError(
            "OnlineTrader reference repo unavailable; set ONLINE_TRADER_ROOT to the pinned reference checkout."
        )
    ot_src = _ONLINE_TRADER_ROOT / "src"
    if str(ot_src) not in sys.path:
        sys.path.append(str(ot_src))
    from online_trader.configuration.baseline import load_confirmed_baseline
    from online_trader.configuration.dsv import DsvProfile
    from online_trader.dsv_runtime.runner import DsvSession

    return load_confirmed_baseline, DsvProfile, DsvSession


def _load_ticks(symbol: str, *, limit: int = 3000, stride: int = 10) -> list[dict]:
    if _FAKE_DB_PATH is None or not _FAKE_DB_PATH.exists():
        raise AssertionError(f"OnlineTrader fakedata fixture unavailable: {_FAKE_DB_PATH}")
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

    def _make_snap(
        self,
        contract_id: str,
        last: float,
        bid1: float,
        ask1: float,
        tick_size: str = "1",
        *,
        update_time: str = "14:59:50",
    ):
        symbol = contract_id.split(".")[-1]
        exchange = contract_id.split(".")[0]
        return normalize_ctp_depth(
            {
                "InstrumentID": symbol,
                "ExchangeID": exchange,
                "ActionDay": "20261215",
                "TradingDay": "20261215",
                "UpdateTime": update_time,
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
        snap = self._make_snap("CFFEX.IF2701", 3985.0, 3984.8, 3985.2, tick_size="0.2", update_time="10:00:00")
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
        snap = self._make_snap("DCE.y2701", 7985.0, 7984.0, 7986.0, tick_size="2", update_time="10:00:00")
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
        self.assertEqual(st["position"]["actual_qty"], 1)
        self.assertTrue(any(f["effect"] == "REDUCE" and f["quantity"] == 1 for f in st["fills"]))

    def test_intraday_bar_consumption_and_net_loss_day_stop(self) -> None:
        bridge = MockBridge(auto_fill=True)
        bridge.connect()
        st = default_symbol_state()
        spec = {
            "contract_id": "DCE.y2701",
            "tick_size": "2",
            "multiplier": "10",
            "open_offset": "30",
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
        s1 = self._make_snap("DCE.y2701", 8020.0, 8018.0, 8020.0, tick_size="2", update_time="10:00:05")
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
        s2 = self._make_snap("DCE.y2701", 7985.0, 7984.0, 7986.0, tick_size="2", update_time="10:00:20")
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


@unittest.skipUnless(
    (_FAKE_DB_PATH is not None and _FAKE_DB_PATH.exists()) or _STRICT_PARITY_REQUIRED,
    "OnlineTrader fixture not configured; set ONLINE_TRADER_ROOT or WH_REQUIRE_PARITY=1 for strict parity",
)
class OnlineTraderFakeDataParityTests(unittest.TestCase):
    baseline_commit = _ONLINE_TRADER_BASELINE_COMMIT

    def setUp(self) -> None:
        if _ONLINE_TRADER_ROOT is None or not _ONLINE_TRADER_ROOT.exists():
            self.fail(
                "Strict parity check requires ONLINE_TRADER_ROOT pointing to an existing OnlineTrader repo "
                f"(resolved: {_ONLINE_TRADER_ROOT})"
            )
        if _FAKE_DB_PATH is None or not _FAKE_DB_PATH.exists():
            self.fail(f"Strict parity check requires OnlineTrader fakedata fixture DB (resolved: {_FAKE_DB_PATH})")
        from contracts import load_app_config

        cfg_path = Path(__file__).resolve().parents[2] / "config" / "runtime.json"
        self.cfg = load_app_config(cfg_path).config

    def _verify_online_trader_baseline_sha(self) -> None:
        if _ONLINE_TRADER_ROOT is None or not _ONLINE_TRADER_ROOT.exists():
            self.fail(f"OnlineTrader repo path missing: {_ONLINE_TRADER_ROOT}")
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

    def test_parity_00_reference_repo_and_fixture_baseline_verified(self) -> None:
        self._verify_online_trader_baseline_sha()
        assert _FAKE_DB_PATH is not None
        self.assertTrue(_FAKE_DB_PATH.exists(), f"Missing fixture DB: {_FAKE_DB_PATH}")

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

        first_session = session_window or resolve_session_window(symbol, datetime.fromisoformat(ticks[0]["bj_iso"]))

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
                        p.total_qty for p in (wh_acct.positions or []) if p.contract == symbol and p.direction == "LONG"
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
            self.assertEqual(
                int(wh_state["position"].get("half_stage", 0)), int(ot_sym["position"].get("half_stage", 0))
            )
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
        expect_wh_unconsumed_on_no_entry: bool = False,
        expect_wh_consumed_on_continuation: bool = False,
        expect_wh_jump_blocks_immediately: bool = False,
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
                active_ot_day = trading_day
                for idx, step in enumerate(steps, start=1):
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
                        open=str(step["open"]) if step.get("open") is not None else None,
                    )
                    wh_frame: dict = {"wall_time": step["bj_iso"]}
                    if step.get("opening_observation"):
                        wh_frame["wall_reads"] = {"opening_observation": step["bj_iso"]}
                    if "morning_open_price" in step:
                        wh_frame["morning_open_price"] = step["morning_open_price"]
                    if "days_to_expiry" in step:
                        wh_frame["days_to_expiry"] = step["days_to_expiry"]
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

                    ot_tick: dict = {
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
                    if step.get("open") is not None:
                        ot_tick["open"] = str(step["open"])
                    ot_mkt: dict = {
                        "contract_id": symbol,
                        "ticks": [ot_tick],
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
                    if "morning_open_price" in step:
                        ot_mkt["morning_open_price"] = step["morning_open_price"]
                    if "days_to_expiry" in step:
                        ot_mkt["days_to_expiry"] = step["days_to_expiry"]

                    if cur_session.trading_day != active_ot_day:
                        ot_seq += 1
                        roll_mkt = dict(ot_mkt)
                        roll_mkt["ticks"] = []
                        session.apply_round(
                            {
                                "id": f"sroll-{ot_seq}",
                                "sequence": ot_seq,
                                "session_id": "scripted-parity",
                                "trading_day": cur_session.trading_day,
                                "synchronized": True,
                                "wall_time": utc_iso,
                                "monotonic_ms": ot_seq * 1000,
                                "market": [roll_mkt],
                                "native": pending_facts,
                            }
                        )
                        pending_facts = []
                        active_ot_day = cur_session.trading_day
                        session.command({"id": f"start-{active_ot_day}-{ot_seq}", "action": "START"})

                    ot_seq += 1
                    ot_frame = {
                        "id": f"sround-{ot_seq}",
                        "sequence": ot_seq,
                        "session_id": "scripted-parity",
                        "trading_day": active_ot_day,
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
                        p.total_qty
                        for p in (wh_acct.positions or [])
                        if p.contract == symbol and p.direction == "SHORT"
                    )
                    self.assertEqual(
                        (wh_long, wh_short),
                        (ot_long_qty, ot_short_qty),
                        f"Scripted position mismatch at step {idx} ({step['bj_iso']})",
                    )
                ot_snap = session.snapshot()
            finally:
                session.close()

        if expect_wh_jump_blocks_immediately:
            # Confirmed WH_Helper contract (docs/strategy.md §4.1): directional first-minute jump
            # immediately returns FIRST_MINUTE_JUMP_DAY_STOP and blocks entry on the same frame,
            # whereas legacy OnlineTrader baseline fell through to _ordinary_target (e.g. CHASE_CAP_EXCEEDED).
            self.assertEqual(len(wh_reasons), len(ot_reasons))
            self.assertEqual(wh_reasons[0], "FIRST_MINUTE_JUMP_DAY_STOP")
            self.assertNotEqual(ot_reasons[0], "NORMAL_ENTRY")
            self.assertEqual(wh_reasons[1:], ot_reasons[1:])
        else:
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
        if expect_wh_unconsumed_on_no_entry:
            # Confirmed WH_Helper contract (docs/strategy.md §4.1): only actual order submission
            # consumes last_signal_bar; legacy OnlineTrader baseline consumed it on non-entry blocks too.
            self.assertIsNone(wh_state.get("last_signal_bar"))
            self.assertIsNotNone(ot_sym.get("last_signal_bar"))
        elif expect_wh_consumed_on_continuation:
            # Confirmed WH_Helper v0.4.x contract (Option A): CONTINUATION_ENTRY also consumes
            # the contract's current minute bar so the same minute cannot fire a second open order.
            self.assertIsNotNone(wh_state.get("last_signal_bar"))
            self.assertIsNone(ot_sym.get("last_signal_bar"))
        else:
            self.assertEqual(wh_state.get("last_signal_bar"), ot_sym.get("last_signal_bar"))
        self.assertEqual(bool(wh_state.get("day_stop")), bool(ot_sym.get("day_stop")))
        if wh_state.get("position") is not None and ot_sym.get("position") is not None:
            self.assertEqual(bool(wh_state["position"].get("protected")), bool(ot_sym["position"].get("protected")))
            self.assertEqual(
                int(wh_state["position"].get("half_stage", 0)), int(ot_sym["position"].get("half_stage", 0))
            )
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
        """Verify SHFE.bu2701 matches OnlineTrader up to tick 9 CHASE_CAP_EXCEEDED and then exercises
        WH_Helper's confirmed bar-consumption contract (docs/strategy.md §4.1): tick 9 does NOT consume
        bar 21:01, allowing the exact SHORT entry at tick 15 (21:01:45) and subsequent CLOSE_TODAY STOP_LOSS.
        """
        self._verify_online_trader_baseline_sha()
        load_confirmed_baseline, DsvProfile, DsvSession = _load_ot_runtime()
        symbol = "SHFE.bu2701"
        ticks = _load_ticks(symbol, limit=1500, stride=15)
        self.assertGreater(len(ticks), 100)
        spec = {
            "contract_id": symbol,
            "tick_size": "1",
            "multiplier": "10",
            "open_offset": "20",
            "stop_offset": "10",
            "profit_offset": "30",
            "half_close_ratio": "0.5",
            "order_volume": 1,
        }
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
        base_settings["symbols"] = [
            {
                "name": symbol,
                "code": symbol,
                "open_offset": 20.0,
                "stop_offset": 10.0,
                "profit_offset": 30.0,
                "order_volume": 1,
                "half_close_ratio": 0.5,
                "hysteresis_points": 0.0,
            }
        ]
        profile = DsvProfile.from_settings(base_settings)
        port = _SimpleRecordingPort()
        bridge = MockBridge(equity="1000000", available="850000", risk_ratio="0.15", auto_fill=True)
        bridge.connect()
        wh_state = default_symbol_state()
        wh_reasons: list[str] = []
        ot_prefix_reasons: list[str] = []
        first_session = resolve_session_window(symbol, datetime.fromisoformat(ticks[0]["bj_iso"]))

        with tempfile.TemporaryDirectory() as tmp:
            ot_session = DsvSession(
                Path(tmp) / "facts.db",
                account_key=f"DEV:parity-{symbol}",
                provider="OFFLINE",
                trading_day=first_session.trading_day,
                profile=profile,
                port=port,
            )
            try:
                ot_session.command({"id": "start", "action": "START"})
                for seq, row in enumerate(ticks, start=1):
                    cur_session = resolve_session_window(symbol, datetime.fromisoformat(row["bj_iso"]))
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
                        frame={"wall_time": row["bj_iso"], "wall_reads": {"opening_observation": row["bj_iso"]}},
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
                    wh_reasons.append(wh_out["decision"].get("reason", ""))
                    if seq <= 15:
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
                            "multiplier": str(spec["multiplier"]),
                        }
                        ot_frame = {
                            "id": f"bu-round-{seq}",
                            "sequence": seq,
                            "session_id": "parity-session",
                            "wall_time": row["utc_iso"],
                            "monotonic_ms": seq * 1000,
                            "market": [ot_market_entry],
                            "native": [],
                        }
                        ot_receipt = ot_session.apply_round(ot_frame)
                        ot_prefix_reasons.append(ot_receipt["decisions"][-1].get("reason", ""))
                        if seq == 9:
                            # Tick 9 (21:01:00): both hit CHASE_CAP_EXCEEDED; WH_Helper leaves bar unconsumed,
                            # whereas legacy OnlineTrader consumes 21:01.
                            self.assertEqual(wh_reasons[-1], "CHASE_CAP_EXCEEDED")
                            self.assertEqual(ot_prefix_reasons[-1], "CHASE_CAP_EXCEEDED")
                            self.assertIsNone(wh_state.get("last_signal_bar"))
                            self.assertEqual(
                                ot_session.snapshot()["symbols"][symbol].get("last_signal_bar"),
                                "2026-11-24 21:01",
                            )
                        elif seq == 15:
                            # Tick 15 (21:01:45): price returns to 4148/bid1=4147 within the same minute ->
                            # WH_Helper enters SHORT NORMAL_ENTRY while legacy OnlineTrader stays BAR_CONSUMED.
                            self.assertEqual(wh_reasons[-1], "NORMAL_ENTRY")
                            self.assertEqual(ot_prefix_reasons[-1], "BAR_CONSUMED")
                            self.assertEqual(wh_state.get("last_signal_bar"), "2026-11-24 21:01")
            finally:
                ot_session.close()

        self.assertEqual(wh_reasons[:9], ot_prefix_reasons[:9])
        counts = Counter(wh_reasons)
        self.assertEqual(counts.get("NORMAL_ENTRY", 0), 1)
        self.assertEqual(counts.get("STOP_LOSS", 0), 1)
        self.assertEqual(
            [(i.side, i.offset, int(i.quantity)) for i in bridge.submitted_intents],
            [("SELL", "OPEN", 1), ("BUY", "CLOSE_TODAY", 1)],
        )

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
            expect_wh_unconsumed_on_no_entry=True,
            expect_wh_jump_blocks_immediately=True,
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
            expect_wh_consumed_on_continuation=True,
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
                {
                    "bj_iso": "2026-12-18T09:10:00+08:00",
                    "candle_id": "2026-12-18 09:10",
                    "last": 3520,
                    "day_high": 3522,
                    "day_low": 3500,
                    "session": sess,
                },
                {
                    "bj_iso": "2026-12-18T09:11:00+08:00",
                    "candle_id": "2026-12-18 09:11",
                    "last": 3540,
                    "day_high": 3540,
                    "day_low": 3500,
                    "session": sess,
                },
                {
                    "bj_iso": "2026-12-18T09:12:00+08:00",
                    "candle_id": "2026-12-18 09:12",
                    "last": 3546,
                    "day_high": 3546,
                    "day_low": 3500,
                    "session": sess,
                },
                {
                    "bj_iso": "2026-12-18T09:13:00+08:00",
                    "candle_id": "2026-12-18 09:13",
                    "last": 3560,
                    "day_high": 3560,
                    "day_low": 3500,
                    "session": sess,
                },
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
                {
                    "bj_iso": "2026-12-18T10:00:00+08:00",
                    "candle_id": "2026-12-18 10:00",
                    "last": 3520,
                    "day_high": 3522,
                    "day_low": 3500,
                    "session": sess,
                },
                {
                    "bj_iso": "2026-12-18T14:59:45+08:00",
                    "candle_id": "2026-12-18 14:59",
                    "last": 3522,
                    "day_high": 3525,
                    "day_low": 3500,
                    "session": sess,
                },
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
                {
                    "bj_iso": "2026-12-18T10:00:00+08:00",
                    "candle_id": "2026-12-18 10:00",
                    "last": 4015,
                    "day_high": 4016,
                    "day_low": 4000,
                    "session": cffex_sess,
                },
                {
                    "bj_iso": "2026-12-18T10:01:00+08:00",
                    "candle_id": "2026-12-18 10:01",
                    "last": 4005,
                    "day_high": 4016,
                    "day_low": 4000,
                    "session": cffex_sess,
                },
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
            snapshot=_FakeQuote(
                "SHFE.rb2701", "2026-12-18T02:00:00Z", "3505", "3520", "3505", "3504", "3505", "1", "3200", "3800"
            ),
            account=bridge.get_account(),
            frame={"wall_time": "2026-12-18T10:00:00+08:00"},
            spec={
                "contract_id": "SHFE.rb2701",
                "tick_size": "1",
                "multiplier": "10",
                "open_offset": "20",
                "stop_offset": "10",
                "profit_offset": "30",
                "order_volume": 5,
            },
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
            {
                "name": "螺纹",
                "contract_id": "SHFE.rb2701",
                "tick_size": "1",
                "multiplier": "10",
                "open_offset": "20",
                "stop_offset": "10",
                "profit_offset": "30",
                "order_volume": 1,
                "enabled": True,
            },
            {
                "name": "股指",
                "contract_id": "CFFEX.IF2701",
                "tick_size": "0.2",
                "multiplier": "300",
                "open_offset": "20",
                "stop_offset": "10",
                "profit_offset": "30",
                "order_volume": 1,
                "enabled": True,
            },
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
        q1 = _FakeQuote(
            "SHFE.rb2701", "2026-12-18T02:00:00Z", "3520", "3522", "3500", "3519", "3520", "1", "3200", "3800"
        )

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
                                "ticks": [
                                    {
                                        "native_time": "2026-12-18T02:00:00Z",
                                        "candle_id": "2026-12-18 10:00",
                                        "last": "3520",
                                        "day_high": "3522",
                                        "day_low": "3500",
                                        "bid1": "3519",
                                        "ask1": "3520",
                                        "tick_size": "1",
                                        "lower_limit": "3200",
                                        "upper_limit": "3800",
                                    }
                                ],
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
                self.assertEqual(wh_state["position"]["actual_qty"], 1)

                terminal_facts = [
                    {
                        "kind": "ORDER",
                        "child_order_id": ot_cid,
                        "native_order_id": f"{ot_cid}|n",
                        "status": "CANCELLED",
                        "filled_qty": 1,
                    },
                    {
                        "kind": "TRADE",
                        "child_order_id": ot_cid,
                        "native_order_id": f"{ot_cid}|n",
                        "native_trade_id": "trd-p1",
                        "quantity": 1,
                        "price": "3520",
                    },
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
                                    "ticks": [
                                        {
                                            "native_time": t_utc,
                                            "candle_id": "2026-12-18 10:00",
                                            "last": "3520",
                                            "day_high": "3522",
                                            "day_low": "3500",
                                            "bid1": "3519",
                                            "ask1": "3520",
                                            "tick_size": "1",
                                            "lower_limit": "3200",
                                            "upper_limit": "3800",
                                        }
                                    ],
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
                self.assertEqual(wh_state["position"]["actual_qty"], ot_sym["position"]["owned"])
                self.assertEqual(wh_state["position"]["actual_qty"], 1)
                self.assertEqual(len(wh_state["fills"]), 1)
                self.assertEqual(wh_state["fills"][0]["quantity"], 1)
            finally:
                ot_sess.close()

    def test_parity_08_open_close_limits_morning_gap_expiry_trailing_and_day_rollover(self) -> None:
        day1 = SessionWindow("2026-12-18", "2026-12-18T09:00:00+08:00", "2026-12-18T15:00:00+08:00", True, False)
        day2 = SessionWindow("2026-12-21", "2026-12-21T09:00:00+08:00", "2026-12-21T15:00:00+08:00", True, False)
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

        # Subcase A: Opening wait + normal entry + protect_80 activation + protected floor + pre-close window
        res_limits = self._run_scripted_parity(
            symbol="SHFE.rb2701",
            spec=spec,
            trading_day="2026-12-18",
            trade_overrides={
                "no_open_after_open": True,
                "no_open_after_open_minutes": 5,
                "no_open_before_close_minutes": 10,
                "protect_80_enabled": True,
                "protect_80_ratio": 0.8,
                "protect_keep_ratio": 0.5,
            },
            steps=[
                {
                    "bj_iso": "2026-12-18T09:02:00+08:00",
                    "candle_id": "2026-12-18 09:02",
                    "last": 3520,
                    "day_high": 3522,
                    "day_low": 3500,
                    "session": day1,
                },
                {
                    "bj_iso": "2026-12-18T09:06:00+08:00",
                    "candle_id": "2026-12-18 09:06",
                    "last": 3520,
                    "day_high": 3522,
                    "day_low": 3500,
                    "session": day1,
                },
                {
                    "bj_iso": "2026-12-18T09:10:00+08:00",
                    "candle_id": "2026-12-18 09:10",
                    "last": 3545,
                    "day_high": 3545,
                    "day_low": 3500,
                    "session": day1,
                },
                {
                    "bj_iso": "2026-12-18T09:12:00+08:00",
                    "candle_id": "2026-12-18 09:12",
                    "last": 3534,
                    "day_high": 3545,
                    "day_low": 3500,
                    "session": day1,
                },
                {
                    "bj_iso": "2026-12-18T14:52:00+08:00",
                    "candle_id": "2026-12-18 14:52",
                    "last": 3520,
                    "day_high": 3545,
                    "day_low": 3500,
                    "session": day1,
                },
            ],
        )
        self.assertEqual(
            res_limits["reasons"],
            ["OPENING_WAIT", "NORMAL_ENTRY", "PROTECTION_ACTIVATED", "PROTECTED_FLOOR", "CLOSE_ENTRY_WINDOW"],
        )
        self.assertEqual(
            [(i.side, i.offset, i.quantity) for i in res_limits["wh_intents"]],
            [("BUY", "OPEN", 2), ("SELL", "CLOSE_TODAY", 2)],
        )

        # Subcase B: Morning open gap protection via real tick.open (missing -> unavailable, gap -> block, clean -> allow)
        res_gap = self._run_scripted_parity(
            symbol="SHFE.rb2701",
            spec=spec,
            trading_day="2026-12-18",
            trade_overrides={
                "morning_open_gap_block_enabled": True,
                "morning_open_gap_ratio": 0.03,
                "chase_window_minutes": 1,
            },
            steps=[
                {
                    "bj_iso": "2026-12-18T09:00:10+08:00",
                    "candle_id": "2026-12-18 09:00",
                    "last": 3520,
                    "day_high": 3522,
                    "day_low": 3500,
                    "session": day1,
                },
                {
                    "bj_iso": "2026-12-18T09:00:20+08:00",
                    "candle_id": "2026-12-18 09:00",
                    "last": 3520,
                    "day_high": 3522,
                    "day_low": 3500,
                    "open": 3525,
                    "session": day1,
                },
                {
                    "bj_iso": "2026-12-18T09:00:40+08:00",
                    "candle_id": "2026-12-18 09:01",
                    "last": 3520,
                    "day_high": 3522,
                    "day_low": 3500,
                    "open": 3520,
                    "session": day1,
                },
            ],
        )
        self.assertEqual(
            res_gap["reasons"],
            ["MORNING_OPEN_PRICE_UNAVAILABLE", "MORNING_OPEN_GAP_BLOCK", "NORMAL_ENTRY"],
        )
        self.assertEqual(len(res_gap["wh_intents"]), 1)

        # Subcase C: min_days_to_expiry block vs allow
        res_exp_block = self._run_scripted_parity(
            symbol="SHFE.rb2701",
            spec=spec,
            trading_day="2026-12-18",
            trade_overrides={"min_days_to_expiry": 5},
            steps=[
                {
                    "bj_iso": "2026-12-18T09:10:00+08:00",
                    "candle_id": "2026-12-18 09:10",
                    "last": 3520,
                    "day_high": 3522,
                    "day_low": 3500,
                    "days_to_expiry": 3,
                    "session": day1,
                },
            ],
        )
        self.assertEqual(res_exp_block["reasons"], ["EXPIRY_ENTRY_BLOCK"])
        self.assertEqual(len(res_exp_block["wh_intents"]), 0)

        res_exp_allow = self._run_scripted_parity(
            symbol="SHFE.rb2701",
            spec=spec,
            trading_day="2026-12-18",
            trade_overrides={"min_days_to_expiry": 5},
            steps=[
                {
                    "bj_iso": "2026-12-18T09:10:00+08:00",
                    "candle_id": "2026-12-18 09:10",
                    "last": 3520,
                    "day_high": 3522,
                    "day_low": 3500,
                    "days_to_expiry": 10,
                    "session": day1,
                },
            ],
        )
        self.assertEqual(res_exp_allow["reasons"], ["NORMAL_ENTRY"])
        self.assertEqual(len(res_exp_allow["wh_intents"]), 1)

        # Subcase D: Trailing stop -> day_stop -> DAY_STOP -> trading-day rollover clears day_stop & re-enters
        res_trail_roll = self._run_scripted_parity(
            symbol="SHFE.rb2701",
            spec=spec,
            trading_day="2026-12-18",
            trade_overrides={
                "protect_80_enabled": False,
                "trailing_activate_ratio": 0.8,
                "trailing_pullback_ratio": 0.1,
                "stop_day_on_trailing": True,
            },
            steps=[
                {
                    "bj_iso": "2026-12-18T09:10:00+08:00",
                    "candle_id": "2026-12-18 09:10",
                    "last": 3520,
                    "day_high": 3522,
                    "day_low": 3500,
                    "session": day1,
                },
                {
                    "bj_iso": "2026-12-18T09:11:00+08:00",
                    "candle_id": "2026-12-18 09:11",
                    "last": 3545,
                    "day_high": 3545,
                    "day_low": 3500,
                    "session": day1,
                },
                {
                    "bj_iso": "2026-12-18T09:12:00+08:00",
                    "candle_id": "2026-12-18 09:12",
                    "last": 3541,
                    "day_high": 3545,
                    "day_low": 3500,
                    "session": day1,
                },
                {
                    "bj_iso": "2026-12-18T09:15:00+08:00",
                    "candle_id": "2026-12-18 09:15",
                    "last": 3520,
                    "day_high": 3545,
                    "day_low": 3500,
                    "session": day1,
                },
                {
                    "bj_iso": "2026-12-21T09:10:00+08:00",
                    "candle_id": "2026-12-21 09:10",
                    "last": 3620,
                    "day_high": 3622,
                    "day_low": 3600,
                    "session": day2,
                },
            ],
        )
        self.assertEqual(
            res_trail_roll["reasons"],
            ["NORMAL_ENTRY", "HOLD_PROTECT", "TRAILING_STOP", "DAY_STOP", "NORMAL_ENTRY"],
        )
        self.assertFalse(res_trail_roll["wh_state"]["day_stop"])
        self.assertEqual(
            [(i.side, i.offset, i.quantity) for i in res_trail_roll["wh_intents"]],
            [("BUY", "OPEN", 2), ("SELL", "CLOSE_TODAY", 2), ("BUY", "OPEN", 2)],
        )

    def test_parity_09_multisymbol_runner_path_matches_onlinetrader_sequence(self) -> None:
        """Verify real MultiSymbolRunner (+CTP OpenPrice, expiry_date, BarAggregator, StateStore) matches DsvSession."""
        self._verify_online_trader_baseline_sha()
        load_confirmed_baseline, DsvProfile, DsvSession = _load_ot_runtime()

        trade_overrides = {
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
            "morning_open_gap_block_enabled": True,
            "morning_open_gap_ratio": 0.03,
            "chase_window_minutes": 1,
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
            "half_close_enabled": True,
            "half_stage2": False,
            "trailing_activate_ratio": 0.8,
            "trailing_pullback_ratio": 0.1,
        }
        base_settings = load_confirmed_baseline()[0].to_settings()
        base_settings["trade"].update(trade_overrides)
        base_settings["symbols"] = [
            {
                "name": "SHFE.rb2701",
                "code": "SHFE.rb2701",
                "open_offset": 20.0,
                "stop_offset": 10.0,
                "profit_offset": 40.0,
                "order_volume": 2,
                "half_close_ratio": 0.5,
                "hysteresis_points": 0.0,
            },
            {
                "name": "CFFEX.IF2701",
                "code": "CFFEX.IF2701",
                "open_offset": 15.0,
                "stop_offset": 8.0,
                "profit_offset": 25.0,
                "order_volume": 1,
                "half_close_ratio": 0.5,
                "hysteresis_points": 0.0,
            },
            {
                "name": "DCE.i2701",
                "code": "DCE.i2701",
                "open_offset": 10.0,
                "stop_offset": 5.0,
                "profit_offset": 20.0,
                "order_volume": 1,
                "half_close_ratio": 0.5,
                "hysteresis_points": 0.0,
            },
        ]
        profile = DsvProfile.from_settings(base_settings)
        port = _SimpleRecordingPort()

        wh_symbols = [
            {
                "name": "螺纹",
                "contract_id": "SHFE.rb2701",
                "tick_size": "1",
                "multiplier": "10",
                "open_offset": "20",
                "stop_offset": "10",
                "profit_offset": "40",
                "half_close_ratio": "0.5",
                "order_volume": 2,
                "expiry_date": "2027-01-15",
                "enabled": True,
            },
            {
                "name": "股指",
                "contract_id": "CFFEX.IF2701",
                "tick_size": "0.2",
                "multiplier": "300",
                "open_offset": "15",
                "stop_offset": "8",
                "profit_offset": "25",
                "half_close_ratio": "0.5",
                "order_volume": 1,
                "expiry_date": "2027-01-15",
                "enabled": True,
            },
            {
                "name": "铁矿近月",
                "contract_id": "DCE.i2701",
                "tick_size": "0.5",
                "multiplier": "100",
                "open_offset": "10",
                "stop_offset": "5",
                "profit_offset": "20",
                "half_close_ratio": "0.5",
                "order_volume": 1,
                "expiry_date": "2026-12-20",  # days_to_expiry = 2 <= 5 -> EXPIRY_ENTRY_BLOCK
                "enabled": True,
            },
        ]

        # Four synchronized rounds on 2026-12-18 (Friday):
        #  R1 (09:00:20): rb gap-blocked (OpenPrice=3525 > 3520+0.6); IF outside session (09:30 open); i expiry-blocked (2d <= 5d)
        #  R2 (09:35:00): rb NORMAL_ENTRY (2 lots); IF NORMAL_ENTRY (1 lot); i EXPIRY_ENTRY_BLOCK
        #  R3 (09:36:00): rb PARTIAL_STAGE_1 (CLOSE_TODAY 1 lot); IF STOP_LOSS (CLOSE 1 lot); i EXPIRY_ENTRY_BLOCK
        #  R4 (09:37:00): rb TAKE_PROFIT (CLOSE_TODAY 1 lot, day_stop=True); IF TRIGGER_NOT_REACHED; i EXPIRY_ENTRY_BLOCK
        rounds = [
            {
                "bj_time": datetime(2026, 12, 18, 9, 0, 20, tzinfo=_BJ),
                "quotes": {
                    "SHFE.rb2701": {
                        "last": 3520,
                        "high": 3522,
                        "low": 3500,
                        "open": 3525,
                        "low_lim": 3200,
                        "up_lim": 3800,
                    },
                    "CFFEX.IF2701": {
                        "last": 4005,
                        "high": 4008,
                        "low": 4000,
                        "open": 4002,
                        "low_lim": 3600,
                        "up_lim": 4400,
                    },
                    "DCE.i2701": {"last": 810, "high": 812, "low": 800, "open": 810, "low_lim": 720, "up_lim": 880},
                },
            },
            {
                "bj_time": datetime(2026, 12, 18, 9, 35, 0, tzinfo=_BJ),
                "quotes": {
                    "SHFE.rb2701": {
                        "last": 3520,
                        "high": 3522,
                        "low": 3500,
                        "open": 3520,
                        "low_lim": 3200,
                        "up_lim": 3800,
                    },
                    "CFFEX.IF2701": {
                        "last": 4015,
                        "high": 4016,
                        "low": 4000,
                        "open": 4015,
                        "low_lim": 3600,
                        "up_lim": 4400,
                    },
                    "DCE.i2701": {"last": 810, "high": 812, "low": 800, "open": 810, "low_lim": 720, "up_lim": 880},
                },
            },
            {
                "bj_time": datetime(2026, 12, 18, 9, 36, 0, tzinfo=_BJ),
                "quotes": {
                    "SHFE.rb2701": {
                        "last": 3542,
                        "high": 3542,
                        "low": 3500,
                        "open": 3520,
                        "low_lim": 3200,
                        "up_lim": 3800,
                    },
                    "CFFEX.IF2701": {
                        "last": 4005,
                        "high": 4016,
                        "low": 4000,
                        "open": 4015,
                        "low_lim": 3600,
                        "up_lim": 4400,
                    },
                    "DCE.i2701": {"last": 810, "high": 812, "low": 800, "open": 810, "low_lim": 720, "up_lim": 880},
                },
            },
            {
                "bj_time": datetime(2026, 12, 18, 9, 37, 0, tzinfo=_BJ),
                "quotes": {
                    "SHFE.rb2701": {
                        "last": 3560,
                        "high": 3560,
                        "low": 3500,
                        "open": 3520,
                        "low_lim": 3200,
                        "up_lim": 3800,
                    },
                    "CFFEX.IF2701": {
                        "last": 4008,
                        "high": 4016,
                        "low": 4000,
                        "open": 4015,
                        "low_lim": 3600,
                        "up_lim": 4400,
                    },
                    "DCE.i2701": {"last": 810, "high": 812, "low": 800, "open": 810, "low_lim": 720, "up_lim": 880},
                },
            },
        ]

        tick_sizes = {"SHFE.rb2701": "1", "CFFEX.IF2701": "0.2", "DCE.i2701": "0.5"}
        multipliers = {"SHFE.rb2701": "10", "CFFEX.IF2701": "300", "DCE.i2701": "100"}
        days_exp = {"SHFE.rb2701": 28, "CFFEX.IF2701": 28, "DCE.i2701": 2}
        feed_batches = []
        seq_counter = 0
        for rnd in rounds:
            bj_dt = rnd["bj_time"]
            batch = []
            for cid, q in rnd["quotes"].items():
                seq_counter += 1
                exch, inst = cid.split(".", 1)
                batch.append(
                    normalize_ctp_depth(
                        {
                            "InstrumentID": inst,
                            "ExchangeID": exch,
                            "ActionDay": bj_dt.strftime("%Y%m%d"),
                            "TradingDay": "20261218",
                            "UpdateTime": bj_dt.strftime("%H:%M:%S"),
                            "UpdateMillisec": 0,
                            "LastPrice": q["last"],
                            "OpenPrice": q["open"],
                            "BidPrice1": q["last"],
                            "AskPrice1": q["last"],
                            "HighestPrice": q["high"],
                            "LowestPrice": q["low"],
                            "UpperLimitPrice": q["up_lim"],
                            "LowerLimitPrice": q["low_lim"],
                        },
                        contract_id=cid,
                        source_epoch=1,
                        recv_seq=seq_counter,
                        received_mono_ns=seq_counter * 1_000_000,
                        tick_size=tick_sizes[cid],
                    )
                )
            feed_batches.append(batch)

        bridge = MockBridge(equity="1000000", available="850000", risk_ratio="0.15", auto_fill=True)
        wh_reasons_by_cid: dict[str, list[str]] = {cid: [] for cid in tick_sizes}
        ot_reasons_by_cid: dict[str, list[str]] = {cid: [] for cid in tick_sizes}
        ot_pos = {cid: {"long": 0, "short": 0} for cid in tick_sizes}
        pending_facts: list[dict] = []

        with tempfile.TemporaryDirectory() as tmp:
            state_path = Path(tmp) / "runner_state.json"
            runner = MultiSymbolRunner(
                symbols=wh_symbols,
                settings=base_settings["trade"] | {"block_trading_breaks": False, "pending_cancel_seconds": 5},
                bridge=bridge,
                market_feed=_FakeFeed(feed_batches),
                state_path=state_path,
            )
            runner.start()
            session = DsvSession(
                Path(tmp) / "multi_facts.db",
                account_key="DEV:multi-runner-parity",
                provider="OFFLINE",
                trading_day="2026-12-18",
                profile=profile,
                port=port,
            )
            try:
                session.command({"id": "start", "action": "START"})
                ot_seq = 0
                for r_idx, rnd in enumerate(rounds, start=1):
                    bj_dt = rnd["bj_time"]
                    utc_iso = bj_dt.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")
                    candle_id = bj_dt.strftime("%Y-%m-%d %H:%M")

                    events = runner.step(now=bj_dt)
                    by_cid = {ev["contract_id"]: ev for ev in events}
                    for cid in tick_sizes:
                        wh_reasons_by_cid[cid].append(by_cid[cid]["outcome"]["decision"]["reason"])

                    ot_markets = []
                    for cid, q in rnd["quotes"].items():
                        sess_win = resolve_session_window(cid, bj_dt)
                        open_utc = (
                            datetime.fromisoformat(sess_win.session_open)
                            .astimezone(timezone.utc)
                            .isoformat()
                            .replace("+00:00", "Z")
                        )
                        close_utc = (
                            datetime.fromisoformat(sess_win.session_close)
                            .astimezone(timezone.utc)
                            .isoformat()
                            .replace("+00:00", "Z")
                        )
                        ot_markets.append(
                            {
                                "contract_id": cid,
                                "ticks": [
                                    {
                                        "native_time": utc_iso,
                                        "candle_id": candle_id,
                                        "last": str(q["last"]),
                                        "open": str(q["open"]),
                                        "day_high": str(q["high"]),
                                        "day_low": str(q["low"]),
                                        "bid1": str(q["last"]),
                                        "ask1": str(q["last"]),
                                        "tick_size": tick_sizes[cid],
                                        "lower_limit": str(q["low_lim"]),
                                        "upper_limit": str(q["up_lim"]),
                                    }
                                ],
                                "opening_session": sess_win.is_opening_session,
                                "session_open": open_utc,
                                "session_close": close_utc,
                                "entry_close": close_utc,
                                "days_to_expiry": days_exp[cid],
                                "long_qty": ot_pos[cid]["long"],
                                "short_qty": ot_pos[cid]["short"],
                                "long_today": ot_pos[cid]["long"],
                                "long_historical": 0,
                                "short_today": ot_pos[cid]["short"],
                                "short_historical": 0,
                                "available": "850000",
                                "equity": "1000000",
                                "risk_ratio": "0.15",
                                "margin": "150000",
                                "frozen_margin": "0",
                                "pending_margin": "0",
                                "symbol_margin": "0",
                                "multiplier": multipliers[cid],
                            }
                        )
                    ot_seq += 1
                    ot_frame = {
                        "id": f"mr-{ot_seq}",
                        "sequence": ot_seq,
                        "session_id": "multi-runner",
                        "wall_time": utc_iso,
                        "monotonic_ms": ot_seq * 1000,
                        "market": ot_markets,
                        "native": pending_facts,
                    }
                    receipt = session.apply_round(ot_frame)
                    pending_facts = []
                    dec_by_cid = {d["contract_id"]: d["reason"] for d in receipt["decisions"] if "contract_id" in d}
                    if any(r == "PROTECTION_EXIT_SYNCHRONIZED" for r in dec_by_cid.values()):
                        ot_seq += 1
                        postsync = session.apply_round(
                            ot_frame
                            | {
                                "id": f"mr-{ot_seq}-postsync",
                                "sequence": ot_seq,
                                "monotonic_ms": ot_seq * 1000,
                                "native": [],
                            }
                        )
                        post_dec = {d["contract_id"]: d["reason"] for d in postsync["decisions"] if "contract_id" in d}
                        for cid in tick_sizes:
                            if dec_by_cid[cid] == "PROTECTION_EXIT_SYNCHRONIZED":
                                dec_by_cid[cid] = post_dec[cid]
                        receipt = {
                            "decisions": receipt["decisions"] + postsync["decisions"],
                            "effects": receipt["effects"] + postsync["effects"],
                        }
                    for cid in tick_sizes:
                        ot_reasons_by_cid[cid].append(dec_by_cid[cid])

                    for eff in receipt["effects"]:
                        if eff["kind"] == "SEND":
                            cid = eff["contract_id"]
                            child_id = eff["child_order_id"]
                            qty = int(eff["quantity"])
                            pending_facts.append(
                                {
                                    "kind": "ORDER",
                                    "child_order_id": child_id,
                                    "native_order_id": f"{child_id}|n",
                                    "status": "FILLED",
                                    "filled_qty": qty,
                                }
                            )
                            pending_facts.append(
                                {
                                    "kind": "TRADE",
                                    "child_order_id": child_id,
                                    "native_order_id": f"{child_id}|n",
                                    "native_trade_id": f"trd-{r_idx}-{child_id}",
                                    "quantity": qty,
                                    "price": str(rnd["quotes"][cid]["last"]),
                                }
                            )
                            if eff["native_offset"] == "OPEN":
                                if eff["direction"] == "BUY":
                                    ot_pos[cid]["long"] += qty
                                else:
                                    ot_pos[cid]["short"] += qty
                            else:
                                ot_pos[cid]["long"] = max(0, ot_pos[cid]["long"] - qty)

                ot_snap = session.snapshot()
            finally:
                session.close()
                runner.stop()

            self.assertEqual(wh_reasons_by_cid, ot_reasons_by_cid)
            self.assertEqual(
                wh_reasons_by_cid["SHFE.rb2701"],
                ["MORNING_OPEN_GAP_BLOCK", "NORMAL_ENTRY", "PARTIAL_STAGE_1", "TAKE_PROFIT"],
            )
            self.assertEqual(
                wh_reasons_by_cid["CFFEX.IF2701"],
                ["OUTSIDE_SESSION", "NORMAL_ENTRY", "STOP_LOSS", "TRIGGER_NOT_REACHED"],
            )
            self.assertEqual(
                wh_reasons_by_cid["DCE.i2701"],
                ["EXPIRY_ENTRY_BLOCK", "EXPIRY_ENTRY_BLOCK", "EXPIRY_ENTRY_BLOCK", "EXPIRY_ENTRY_BLOCK"],
            )

            wh_orders_sorted = sorted(
                bridge.submitted_intents,
                key=lambda i: (i.contract, i.side, i.offset, int(i.quantity)),
            )
            ot_orders_sorted = sorted(
                port.orders,
                key=lambda o: (
                    o["contract_id"],
                    o["direction"],
                    _OT_TO_WH_OFFSET.get(o["native_offset"], o["native_offset"]),
                    int(o["quantity"]),
                ),
            )
            self.assertEqual(len(wh_orders_sorted), len(ot_orders_sorted))
            for wh_i, ot_o in zip(wh_orders_sorted, ot_orders_sorted):
                ot_off = _OT_TO_WH_OFFSET.get(ot_o["native_offset"], ot_o["native_offset"])
                self.assertEqual(
                    (wh_i.contract, wh_i.side, wh_i.offset, int(wh_i.quantity)),
                    (ot_o["contract_id"], ot_o["direction"], ot_off, int(ot_o["quantity"])),
                )
                if wh_i.price_type == "LIMIT" and ot_o.get("limit_price") is not None:
                    self.assertEqual(Decimal(str(wh_i.price)), Decimal(str(ot_o["limit_price"])))
                else:
                    # Urgent STOP_LOSS uses WH6 OPPONENT price mode (matching OnlineTrader opponent bid1)
                    self.assertEqual(wh_i.price_type, "OPPONENT")
                    self.assertIsNone(wh_i.price)
                    self.assertEqual(Decimal(str(ot_o["limit_price"])), Decimal("4005"))

            from strategy_core.state import StateStore

            persisted = StateStore(state_path).load()
            self.assertTrue(persisted["SHFE.rb2701"]["day_stop"])
            for cid in ("SHFE.rb2701", "CFFEX.IF2701", "DCE.i2701"):
                self.assertEqual(
                    bool(persisted[cid]["day_stop"]),
                    bool(ot_snap["symbols"][cid]["day_stop"]),
                )
                self.assertEqual(
                    persisted[cid].get("last_signal_bar"),
                    ot_snap["symbols"][cid].get("last_signal_bar"),
                )
            self.assertEqual(persisted["DCE.i2701"]["expiry_days_checked"], 2)


if __name__ == "__main__":
    unittest.main()
