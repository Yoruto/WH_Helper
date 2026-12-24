"""Production-config real-world validation matrix (RV-01..RV-05).

Unlike the legacy ``FD-01..FD-08`` suite (which disables opening filters and uses
relaxed slip ratios), every scenario here loads the **actual** ``config/trade.json``,
``config/symbols.json``, and ``config/symbols_night.json`` and asserts end-to-end
``MultiSymbolRunner.step()`` outcomes (submitted intents, final broker positions,
``target_max_qty``, and ``day_stop`` state).

A FAIL result here is intentional and truthful: it exposes a real bug or rule
conflict under real production parameters and async 2410/2411/2412 refresh lag.
"""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
from datetime import datetime, timedelta, timezone
from decimal import Decimal
import json
from pathlib import Path
import sqlite3
import tempfile
import time
from typing import Any
from unittest.mock import patch

from contracts import Order, OrderStatus, Position, Trade
from strategy_core.market.market_data import normalize_ctp_depth
from strategy_core.runtime import MultiSymbolRunner
from strategy_core.state import get_active_close_plan
from tests.fakedata.fault_mock_bridge import FaultMockBridge
from tests.fakedata.replay_feed import ReplayQuote, load_fixture_instruments

_BJ = timezone(timedelta(hours=8))
_REPO_ROOT = Path(__file__).resolve().parents[2]


@dataclass
class ValidationResult:
    case_id: str
    title: str
    status: str  # PASS | FAIL | WARN
    details: dict[str, Any] = field(default_factory=dict)
    failure_summary: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


class _ManualFeed:
    def __init__(self) -> None:
        self.batch: list[Any] = []

    def drain_snapshots(self) -> list[Any]:
        batch, self.batch = self.batch, []
        return batch

    def poll_supervision(self) -> None:
        pass

    def close(self) -> None:
        pass

    def status(self) -> dict[str, Any]:
        return {"state": "READY"}


def _load_json(rel_path: str) -> dict[str, Any]:
    return json.loads((_REPO_ROOT / rel_path).read_text(encoding="utf-8-sig"))


def _make_quote(
    cid: str,
    dt: datetime,
    *,
    last: float,
    day_high: float,
    day_low: float,
    tick_size: str = "1",
    open_price: float | None = None,
    trading_day: str | None = None,
) -> Any:
    exch, inst = cid.split(".", 1)
    step = float(tick_size)
    op = last if open_price is None else open_price
    tday = (trading_day or dt.date().isoformat()).replace("-", "")
    raw = {
        "InstrumentID": inst,
        "ExchangeID": exch,
        "ActionDay": dt.strftime("%Y%m%d"),
        "TradingDay": tday,
        "UpdateTime": dt.strftime("%H:%M:%S"),
        "UpdateMillisec": 0,
        "LastPrice": last,
        "BidPrice1": last - step,
        "AskPrice1": last + step,
        "OpenPrice": op,
        "HighestPrice": day_high,
        "LowestPrice": day_low,
        "LowerLimitPrice": round(last * 0.85, 2),
        "UpperLimitPrice": round(last * 1.15, 2),
    }
    return normalize_ctp_depth(
        raw,
        contract_id=cid,
        source_epoch=1,
        recv_seq=1,
        received_mono_ns=time.monotonic_ns(),
        tick_size=tick_size,
    )


def _approx_base_price(spec: dict[str, Any]) -> float:
    """Pick a realistic reference price far above open_offset for boundary checks."""
    op = float(spec["open_offset"])
    tick = float(spec.get("tick_size") or 1)
    raw = max(op * 30.0, tick * 2000.0)
    return round(raw / tick) * tick


def _step_runner(runner: MultiSymbolRunner, feed: _ManualFeed, dt: datetime, snaps: list[Any]) -> list[dict[str, Any]]:
    feed.batch = list(snaps)
    runner._last_pending_reconcile_mono = -10.0
    with patch("time.time", return_value=dt.timestamp()):
        return runner.step(now=dt)


def rv01_opening_minute_real_params(
    *,
    symbols_file: str = "config/symbols.json",
    case_id: str = "RV-01",
    title: str = "真实参数全品种开盘首分钟平开/小幅波动误杀核验",
) -> ValidationResult:
    """Check every symbol in ``symbols_file`` under real ``config/trade.json`` at 09:00:10.

    On a flat open (0 gap, narrow 2-tick range, neither trigger line reached) or a small
    oscillation inside ``[SHORT, LONG]``, NO symbol should be latched into
    ``FIRST_MINUTE_JUMP_DAY_STOP``. Conversely, a real directional breakout jump
    (``last >= LONG + 0.8 * profit_offset``) SHOULD still trigger ``FIRST_MINUTE_JUMP_DAY_STOP``.
    """
    trade_cfg = _load_json("config/trade.json")
    symbols = _load_json(symbols_file)["symbols"]
    jump_ratio = float(trade_cfg.get("open_jump_block_ratio", 0.8))
    false_stops: list[dict[str, Any]] = []
    missed_true_jumps: list[str] = []
    ratio_audit: list[dict[str, Any]] = []

    dt_open = datetime.fromisoformat("2026-12-23T09:00:10+08:00")
    with tempfile.TemporaryDirectory() as tmp:
        for idx, spec in enumerate(symbols):
            cid = str(spec["contract_id"])
            op = float(spec["open_offset"])
            profit = float(spec["profit_offset"])
            tick_sz = str(spec.get("tick_size") or "1")
            tick = float(tick_sz)
            base = _approx_base_price(spec)
            threshold = profit * jump_ratio
            # CFFEX index futures open at 09:30; commodity futures open at 09:00.
            sym_open_dt = datetime.fromisoformat("2026-12-23T09:30:10+08:00") if cid.startswith("CFFEX.") else dt_open
            ratio_audit.append(
                {
                    "contract_id": cid,
                    "open_offset": op,
                    "profit_offset": profit,
                    "jump_threshold": round(threshold, 4),
                    "flat_open_exceeds": op >= threshold,
                }
            )

            # Subcase A: Flat open (no gap, range = 2 ticks, neither LONG nor SHORT reached)
            bridge = FaultMockBridge(auto_fill=False, equity=Decimal("2000000"), available=Decimal("1700000"))
            bridge.connect()
            feed = _ManualFeed()
            runner = MultiSymbolRunner(
                symbols=[dict(spec)],
                settings=dict(trade_cfg),
                bridge=bridge,
                market_feed=feed,
                state_path=Path(tmp) / f"flat_{idx}.json",
            )
            q_flat = _make_quote(
                cid, sym_open_dt, last=base, day_high=base + tick, day_low=base - tick, tick_size=tick_sz
            )
            _step_runner(runner, feed, sym_open_dt, [q_flat])
            st = runner.state_by_symbol[cid]
            if st.get("day_stop") and st.get("day_stop_reason") == "FIRST_MINUTE_JUMP_DAY_STOP":
                false_stops.append(
                    {
                        "contract_id": cid,
                        "open_offset": op,
                        "profit_offset": profit,
                        "threshold_0.8p": round(threshold, 4),
                        "flat_last": base,
                        "day_low": base - tick,
                        "day_high": base + tick,
                        "reason": st.get("day_stop_reason"),
                    }
                )

            # Subcase B: Genuine directional breakout jump (with no_chase_after_act=False to isolate opening_jump_block)
            bridge_j = FaultMockBridge(auto_fill=False, equity=Decimal("2000000"), available=Decimal("1700000"))
            bridge_j.connect()
            feed_j = _ManualFeed()
            jump_settings = dict(trade_cfg)
            jump_settings["no_chase_after_act"] = False
            jump_settings["geometry_filter_enabled"] = False
            runner_j = MultiSymbolRunner(
                symbols=[dict(spec)],
                settings=jump_settings,
                bridge=bridge_j,
                market_feed=feed_j,
                state_path=Path(tmp) / f"jump_{idx}.json",
            )
            jump_last = base + op + threshold + tick
            q_jump = _make_quote(
                cid,
                sym_open_dt,
                last=jump_last,
                day_high=jump_last,
                day_low=base,
                tick_size=tick_sz,
                open_price=base,
            )
            _step_runner(runner_j, feed_j, sym_open_dt, [q_jump])
            st_j = runner_j.state_by_symbol[cid]
            if not (st_j.get("day_stop") and st_j.get("day_stop_reason") == "FIRST_MINUTE_JUMP_DAY_STOP"):
                missed_true_jumps.append(cid)

    failed = bool(false_stops or missed_true_jumps)
    parts: list[str] = []
    if false_stops:
        names = ", ".join(x["contract_id"] for x in false_stops)
        parts.append(f"平开未触发却误置 FIRST_MINUTE_JUMP_DAY_STOP ({len(false_stops)}/{len(symbols)}): {names}")
    if missed_true_jumps:
        parts.append(f"真实突破跳空未触发停开: {', '.join(missed_true_jumps)}")
    return ValidationResult(
        case_id=case_id,
        title=title,
        status="FAIL" if failed else "PASS",
        details={
            "symbols_file": symbols_file,
            "first_minute_jump_block_enabled": trade_cfg.get("first_minute_jump_block_enabled"),
            "open_jump_block_ratio": jump_ratio,
            "total_symbols": len(symbols),
            "flat_open_false_stops": false_stops,
            "missed_true_jumps": missed_true_jumps,
            "ratio_audit": ratio_audit,
        },
        failure_summary="；".join(parts) if parts else None,
    )


def rv02_ao2702_open_terminal_2410_lag() -> ValidationResult:
    """Exact replay of the 2026-12-22 23:21 SHFE.ao2702 incident under real ``config/trade.json``.

    Timeline:
    1. Open SHORT 7 lots (PARTIAL 3 filled immediately; 2410 shows 3, 2411 shows PARTIAL 3/7).
    2. 2411 reaches FILLED(7) while 2410 STILL lags at 3 lots for 2 consecutive snapshots.
    3. 2410 catches up to 7 lots across 3 consecutive snapshots.

    Expected: ``target_max_qty`` stays 7 and ZERO ``CONVERGE_EXCESS_POS`` close orders are submitted!
    """
    trade_cfg = _load_json("config/trade.json")
    symbols = _load_json("config/symbols.json")["symbols"]
    ao_spec = dict(next(s for s in symbols if s["contract_id"] == "SHFE.ao2702"))
    # Pin order_volume=7 to match the real 23:21 auto-sized 7-lot entry without funding sensitivity.
    ao_spec["order_volume"] = 7
    cid = "SHFE.ao2702"
    day = "2026-12-23"
    t0 = datetime.fromisoformat("2026-12-22T23:21:03+08:00")

    bridge = FaultMockBridge(auto_fill=False, equity=Decimal("1000000"), available=Decimal("850000"))
    bridge.connect()
    bridge.partial_fill_qty = 3
    feed = _ManualFeed()
    with tempfile.TemporaryDirectory() as tmp:
        runner = MultiSymbolRunner(
            symbols=[ao_spec],
            settings=dict(trade_cfg),
            bridge=bridge,
            market_feed=feed,
            state_path=Path(tmp) / "state.json",
        )
        # Step 1: 23:21:03 trigger SHORT entry at 2657 (day_high=2677, open_offset=20 -> SHORT=2657)
        q0 = _make_quote(cid, t0, last=2657, day_high=2677, day_low=2655, open_price=2675, trading_day=day)
        ev0 = _step_runner(runner, feed, t0, [q0])
        if len(bridge.submitted_intents) != 1 or bridge.submitted_intents[0].quantity != 7:
            return ValidationResult(
                case_id="RV-02",
                title="ao2702 OPEN 全成后 2410 滞后防误缩减/误平仓（真实配置全链路）",
                status="FAIL",
                details={"step0_intents": [i.quantity for i in bridge.submitted_intents], "step0_events": ev0},
                failure_summary="初始开空 7 手未能正常派发，无法复现后续 2410 滞后场景",
            )
        oid = bridge.get_orders()[0].order_id
        lagged_pos = [
            Position(
                contract=cid,
                direction="SHORT",
                today_qty=3,
                yesterday_qty=0,
                total_qty=3,
                avg_price=Decimal("2657"),
                available_qty=3,
                today_available_qty=3,
            )
        ]

        # Step 2: 2411 completes FILLED(7), while 2410 lags at 3 lots for 2 polls!
        bridge.fill_order(oid, fill_qty=4, fill_price="2657")
        bridge.freeze_positions_for_polls(2, lagged_pos)
        warnings_seen: list[str] = []
        trace: list[dict[str, Any]] = []
        for k in range(1, 7):
            dt = t0 + timedelta(seconds=2 * k)
            # Keep price near entry (no stop/profit trigger) so any close order is pure false convergence!
            q = _make_quote(cid, dt, last=2658, day_high=2677, day_low=2655, open_price=2675, trading_day=day)
            evs = _step_runner(runner, feed, dt, [q])
            st = runner.state_by_symbol[cid]
            pos = st.get("position") or {}
            warns = [
                w
                for e in evs
                for w in (e["outcome"].get("warnings") or (e["outcome"]["decision"].get("warnings") or []))
            ]
            warnings_seen.extend(warns)
            trace.append(
                {
                    "at": dt.strftime("%H:%M:%S"),
                    "decision": [e["outcome"]["decision"].get("reason") for e in evs],
                    "actual_qty": pos.get("actual_qty"),
                    "target_max_qty": pos.get("target_max_qty"),
                    "broker_intents": [(i.side, i.offset, i.quantity) for i in bridge.submitted_intents],
                    "warnings": warns,
                }
            )

        st_final = runner.state_by_symbol[cid]
        pos_final = st_final.get("position") or {}
        final_intents = [(i.side, i.offset, i.quantity) for i in bridge.submitted_intents]
        close_intents = [x for x in final_intents if x[1] != "OPEN"]
        shrunk_warns = [w for w in warnings_seen if w.startswith("TARGET_MAX_SHRUNK:")]
        final_target_max = pos_final.get("target_max_qty")
        final_broker_qty = sum(p.total_qty for p in bridge.get_positions() if p.contract == cid)

        ok = (not close_intents) and final_target_max == 7 and final_broker_qty == 7
        summary = None
        if not ok:
            summary = (
                f"复现 ao2702 误平仓：target_max_qty={final_target_max}（期望 7），"
                f"误发平仓委托={close_intents}（2411 已 FILLED(7) 但 2410 滞留在 3 手，"
                f"本地直接按 3 锁死上限并触发 CONVERGE_EXCESS_POS）"
            )
        return ValidationResult(
            case_id="RV-02",
            title="ao2702 OPEN 全成后 2410 滞后防误缩减/误平仓（真实配置全链路）",
            status="PASS" if ok else "FAIL",
            details={
                "final_intents": final_intents,
                "final_target_max_qty": final_target_max,
                "final_broker_qty": final_broker_qty,
                "shrunk_warnings": shrunk_warns,
                "trace": trace,
            },
            failure_summary=summary,
        )


def rv03_multi_lot_reduce_split_and_2410_lag() -> ValidationResult:
    """Verify multi-lot REDUCE (7 lots) split fills + stale 2410 lag never over-closes under close_plan."""
    trade_cfg = _load_json("config/trade.json")
    symbols = _load_json("config/symbols.json")["symbols"]
    ao_spec = dict(next(s for s in symbols if s["contract_id"] == "SHFE.ao2702"))
    ao_spec["order_volume"] = 7
    cid = "SHFE.ao2702"
    day = "2026-12-23"
    t0 = datetime.fromisoformat("2026-12-23T09:50:00+08:00")

    bridge = FaultMockBridge(auto_fill=False, equity=Decimal("1000000"), available=Decimal("850000"))
    bridge.connect()
    bridge.seed_position(cid, "SHORT", today_qty=7, avg_price="2657")
    feed = _ManualFeed()
    with tempfile.TemporaryDirectory() as tmp:
        runner = MultiSymbolRunner(
            symbols=[ao_spec],
            settings=dict(trade_cfg),
            bridge=bridge,
            market_feed=feed,
            state_path=Path(tmp) / "state.json",
        )
        st = runner.state_by_symbol[cid]
        st.update(
            trading_day=day,
            position_cycle_id="cyc-rv03",
            position={
                "direction": "SHORT",
                "actual_qty": 7,
                "target_max_qty": 7,
                "theory": "2657",
                "stop": "6",
                "profit": "18",
                "peak": "0",
                "protected": False,
                "half_stage": 0,
                "exit_target": None,
            },
        )
        # Trigger STOP_LOSS at 2664 (move = -7 <= -6)
        q0 = _make_quote(cid, t0, last=2664, day_high=2664, day_low=2655, open_price=2657, trading_day=day)
        _step_runner(runner, feed, t0, [q0])
        if len(bridge.submitted_intents) != 1 or bridge.submitted_intents[0].quantity != 7:
            return ValidationResult(
                case_id="RV-03",
                title="ao2702 多手止损分批成交 + 2410 滞后残留（close_plan 防超平）",
                status="FAIL",
                details={"intents": [(i.side, i.offset, i.quantity) for i in bridge.submitted_intents]},
                failure_summary="止损单未按 7 手派发",
            )
        oid = bridge.get_orders()[0].order_id
        # Split fill 2 -> 2410 lags at 7; then 2 -> 2410 lags at 5; then 3 (FILLED) -> 2410 lags at 3; then 0!
        bridge.fill_order(oid, fill_qty=2, fill_price="2664")
        bridge.freeze_positions_for_polls(
            1,
            [
                Position(
                    contract=cid,
                    direction="SHORT",
                    today_qty=7,
                    yesterday_qty=0,
                    total_qty=7,
                    available_qty=7,
                    today_available_qty=7,
                )
            ],
        )
        _step_runner(
            runner,
            feed,
            t0 + timedelta(seconds=2),
            [
                _make_quote(
                    cid,
                    t0 + timedelta(seconds=2),
                    last=2664,
                    day_high=2664,
                    day_low=2655,
                    open_price=2657,
                    trading_day=day,
                )
            ],
        )

        bridge.fill_order(oid, fill_qty=2, fill_price="2664")
        bridge.freeze_positions_for_polls(
            1,
            [
                Position(
                    contract=cid,
                    direction="SHORT",
                    today_qty=5,
                    yesterday_qty=0,
                    total_qty=5,
                    available_qty=5,
                    today_available_qty=5,
                )
            ],
        )
        _step_runner(
            runner,
            feed,
            t0 + timedelta(seconds=4),
            [
                _make_quote(
                    cid,
                    t0 + timedelta(seconds=4),
                    last=2664,
                    day_high=2664,
                    day_low=2655,
                    open_price=2657,
                    trading_day=day,
                )
            ],
        )

        bridge.fill_order(oid, fill_qty=3, fill_price="2664")
        bridge.freeze_positions_for_polls(
            1,
            [
                Position(
                    contract=cid,
                    direction="SHORT",
                    today_qty=3,
                    yesterday_qty=0,
                    total_qty=3,
                    available_qty=3,
                    today_available_qty=3,
                )
            ],
        )
        _step_runner(
            runner,
            feed,
            t0 + timedelta(seconds=6),
            [
                _make_quote(
                    cid,
                    t0 + timedelta(seconds=6),
                    last=2664,
                    day_high=2664,
                    day_low=2655,
                    open_price=2657,
                    trading_day=day,
                )
            ],
        )

        # Finally 2410 catches up to 0
        _step_runner(
            runner,
            feed,
            t0 + timedelta(seconds=8),
            [
                _make_quote(
                    cid,
                    t0 + timedelta(seconds=8),
                    last=2664,
                    day_high=2664,
                    day_low=2655,
                    open_price=2657,
                    trading_day=day,
                )
            ],
        )

        intents = [(i.side, i.offset, i.quantity) for i in bridge.submitted_intents]
        final_pos = st.get("position")
        active_plan = get_active_close_plan(st)
        ok = intents == [("BUY", "CLOSE_TODAY", 7)] and final_pos is None and active_plan is None
        return ValidationResult(
            case_id="RV-03",
            title="ao2702 多手止损分批成交 + 2410 滞后残留（close_plan 防超平）",
            status="PASS" if ok else "FAIL",
            details={
                "intents": intents,
                "final_position": final_pos,
                "final_close_plan": active_plan,
                "broker_positions": len(bridge.get_positions()),
            },
            failure_summary=None
            if ok
            else f"预期仅 1 笔 7 手平仓且最终空仓，实际 intents={intents}, pos={final_pos}, plan={active_plan}",
        )


def _sample_full_session_batches(
    db_path: Path,
    contracts: list[str],
    *,
    per_minute_per_symbol: int = 1,
) -> list[tuple[datetime, list[ReplayQuote]]]:
    """Sample a full night->day timeline from the SQLite fixture (every minute, including opening 60s)."""
    instruments = load_fixture_instruments(db_path)
    conn = sqlite3.connect(str(db_path))
    try:
        placeholders = ",".join("?" for _ in contracts)
        sql = f"""
            SELECT symbol, source_timestamp_ns, last_price, highest, lowest,
                   bid_price1, ask_price1, lower_limit, upper_limit, open_price, volume
            FROM market_ticks
            WHERE symbol IN ({placeholders}) AND last_price IS NOT NULL
            ORDER BY source_timestamp_ns, sequence
        """
        cur = conn.execute(sql, contracts)
        seen_buckets: set[tuple[str, int]] = set()
        batches_map: dict[int, list[ReplayQuote]] = {}
        for row in cur:
            sym = str(row[0])
            ts_ns = int(row[1])
            sec = ts_ns // 1_000_000_000
            dt_bj = datetime.fromtimestamp(sec, tz=_BJ)
            # Sample every 5s during opening minutes (21:00 and 09:00), every 60s otherwise.
            if dt_bj.hour in (21, 9) and dt_bj.minute == 0:
                bucket = sec // 5
            else:
                bucket = sec // 60
            key = (sym, bucket)
            if key in seen_buckets:
                continue
            seen_buckets.add(key)
            meta = instruments.get(sym, {})
            ts_iso = datetime.fromtimestamp(ts_ns / 1_000_000_000, tz=timezone.utc).isoformat().replace("+00:00", "Z")
            q = ReplayQuote(
                contract_id=sym,
                source_time_utc=ts_iso,
                last=str(row[2]),
                day_high=str(row[3]) if row[3] is not None else None,
                day_low=str(row[4]) if row[4] is not None else None,
                bid1=str(row[5]) if row[5] is not None else None,
                ask1=str(row[6]) if row[6] is not None else None,
                tick_size=meta.get("tick_size"),
                lower_limit=str(row[7]) if row[7] is not None else None,
                upper_limit=str(row[8]) if row[8] is not None else None,
                open=str(row[9]) if row[9] is not None else None,
                volume=int(row[10]) if row[10] is not None else None,
            )
            batches_map.setdefault(sec, []).append(q)
    finally:
        conn.close()
    return [(datetime.fromtimestamp(sec, tz=timezone.utc), quotes) for sec, quotes in sorted(batches_map.items())]


_INVALID_QUOTE_DECISION_REASONS = frozenset(
    {
        "QUOTE_INVALID",
        "QUOTE_UNAVAILABLE",
        "QUOTE_SOURCE_TIME_MISSING",
        "QUOTE_TRADING_DAY_MISMATCH",
        "QUOTE_FUTURE_TIME",
        "QUOTE_AGE",
    }
)


def _session_bucket_for_bj_time(bj_dt: datetime) -> str:
    return "NIGHT" if (bj_dt.hour >= 20 or bj_dt.hour < 4) else "DAY"


def rv04_full_night_to_day_fixture_replay(
    fixture_path: Path | None,
    *,
    required_sessions: tuple[str, ...] = ("NIGHT", "DAY"),
    min_orders: int = 0,
) -> ValidationResult:
    """Replay full night (21:00) -> day (09:00..15:00) session under REAL ``config/trade.json``."""
    if fixture_path is None or not fixture_path.is_file():
        return ValidationResult(
            case_id="RV-04",
            title="全时段夜盘→日盘回放（真实 config/trade.json + 混合手数）",
            status="WARN",
            details={"reason": "未找到 online-trader SQLite fixture，已跳过全时段回放"},
        )
    trade_cfg = _load_json("config/trade.json")
    sym_templates = {s["contract_id"]: s for s in _load_json("config/symbols.json")["symbols"]}
    # Map 3 fixture contracts to real symbols.json offset profiles (1-lot + auto-volume=0 mixed).
    mapping = [
        ("SHFE.ag2702", "SHFE.ag2702", 0),  # auto-volume (multi-lot)
        ("DCE.p2701", "DCE.p2705", 1),  # 1-lot
        ("CZCE.OI701", "CZCE.OI705", 0),  # auto-volume (multi-lot)
    ]
    instruments = load_fixture_instruments(fixture_path)
    specs: list[dict[str, Any]] = []
    for fix_cid, tpl_cid, vol in mapping:
        meta = instruments[fix_cid]
        tpl = sym_templates[tpl_cid]
        specs.append(
            {
                "name": tpl["name"],
                "contract_id": fix_cid,
                "wh6_code": meta["instrument_id"],
                "expiry_date": "2027-05-19",
                "tick_size": meta["tick_size"],
                "multiplier": meta["multiplier"],
                "open_offset": tpl["open_offset"],
                "stop_offset": tpl["stop_offset"],
                "profit_offset": tpl["profit_offset"],
                "half_close_ratio": tpl["half_close_ratio"],
                "order_volume": vol,
            }
        )

    batches = _sample_full_session_batches(fixture_path, [m[0] for m in mapping])
    bridge = FaultMockBridge(auto_fill=True, equity=Decimal("2000000"), available=Decimal("1700000"))
    bridge.connect()
    feed = _ManualFeed()
    reason_counts: dict[str, dict[str, int]] = {m[0]: {} for m in mapping}
    quotes_injected = 0
    quotes_consumed = 0
    valid_quotes_consumed = 0
    decided_symbols: set[str] = set()
    sessions_covered: set[str] = set()
    with tempfile.TemporaryDirectory() as tmp:
        runner = MultiSymbolRunner(
            symbols=specs,
            settings=dict(trade_cfg),
            bridge=bridge,
            market_feed=feed,
            state_path=Path(tmp) / "state.json",
        )
        for utc_dt, quotes in batches:
            bj_dt = utc_dt.astimezone(_BJ)
            quotes_injected += len(quotes)
            # Only step during real session-relevant minutes (skip long closed gap cleanly).
            evs = _step_runner(runner, feed, bj_dt, quotes)
            for e in evs:
                cid = str(e.get("contract_id") or "")
                r = str((e.get("outcome") or {}).get("decision", {}).get("reason") or "UNKNOWN")
                bucket = reason_counts.setdefault(cid, {})
                bucket[r] = bucket.get(r, 0) + 1
                if e.get("last") is not None:
                    quotes_consumed += 1
                    if r not in _INVALID_QUOTE_DECISION_REASONS:
                        valid_quotes_consumed += 1
                        if cid:
                            decided_symbols.add(cid)
                        sessions_covered.add(_session_bucket_for_bj_time(bj_dt))

        sym_summary = {}
        jump_stopped: list[str] = []
        for fix_cid, _, vol in mapping:
            st = runner.state_by_symbol[fix_cid]
            ds = bool(st.get("day_stop"))
            ds_reason = st.get("day_stop_reason")
            if ds and ds_reason == "FIRST_MINUTE_JUMP_DAY_STOP":
                jump_stopped.append(fix_cid)
            sym_summary[fix_cid] = {
                "order_volume": vol,
                "day_stop": ds,
                "day_stop_reason": ds_reason,
                "target_count": st.get("target_count"),
                "fills_count": len(st.get("fills") or []),
                "top_reasons": dict(sorted(reason_counts.get(fix_cid, {}).items(), key=lambda x: -x[1])[:6]),
            }

        expected_cids = [m[0] for m in mapping]
        missing_symbols = [cid for cid in expected_cids if cid not in decided_symbols]
        missing_sessions = [s for s in required_sessions if s not in sessions_covered]
        orders_submitted = len(bridge.submitted_intents)
        trades_recorded = len(bridge.get_trades())

        failure_reasons: list[str] = []
        if jump_stopped:
            failure_reasons.append(f"以下合约被 FIRST_MINUTE_JUMP_DAY_STOP 锁死: {', '.join(jump_stopped)}")
        if quotes_consumed <= 0 or valid_quotes_consumed <= 0:
            failure_reasons.append(
                f"回放未实际消费有效行情 (injected={quotes_injected}, consumed={quotes_consumed}, valid={valid_quotes_consumed})"
            )
        if missing_symbols:
            failure_reasons.append(f"以下映射合约未执行有效行情决策: {', '.join(missing_symbols)}")
        if missing_sessions:
            failure_reasons.append(f"未覆盖约定交易时段: {', '.join(missing_sessions)}")
        if min_orders > 0 and orders_submitted < min_orders:
            failure_reasons.append(f"委托数不足: actual={orders_submitted} < min_orders={min_orders}")

        ok = not failure_reasons
        return ValidationResult(
            case_id="RV-04",
            title="全时段夜盘→日盘回放（真实 config/trade.json + 混合手数）",
            status="PASS" if ok else "FAIL",
            details={
                "fixture": fixture_path.name,
                "batches_replayed": len(batches),
                "quotes_injected": quotes_injected,
                "quotes_consumed": quotes_consumed,
                "valid_quotes_consumed": valid_quotes_consumed,
                "decided_symbols": sorted(decided_symbols),
                "sessions_covered": sorted(sessions_covered),
                "orders_submitted": orders_submitted,
                "trades_recorded": trades_recorded,
                "per_symbol": sym_summary,
            },
            failure_summary="；".join(failure_reasons) if failure_reasons else None,
        )


def rv05_untracked_position_on_fresh_start() -> list[ValidationResult]:
    """Verify Batch-4 fresh-start adoption vs. auto-convergence under real ``config/symbols.json`` (ag2702)."""
    trade_cfg = _load_json("config/trade.json")
    symbols = _load_json("config/symbols.json")["symbols"]
    ag_spec = dict(next(s for s in symbols if s["contract_id"] == "SHFE.ag2702"))
    cid = "SHFE.ag2702"
    dt = datetime.fromisoformat("2026-12-22T23:06:31+08:00")

    # RV-05a: Strategy-compliant pre-existing position (under current symbols.json open_offset=164,
    # day_low=9676 -> long_line=9840, |avg_price 9858 - 9840| = 18 <= stop_offset=40; historically 9858 matched 182).
    bridge_ok = FaultMockBridge(auto_fill=True, equity=Decimal("1000000"), available=Decimal("850000"))
    bridge_ok.connect()
    bridge_ok.seed_position(cid, "LONG", today_qty=1, avg_price="9858")
    feed_ok = _ManualFeed()
    with tempfile.TemporaryDirectory() as tmp:
        runner_ok = MultiSymbolRunner(
            symbols=[ag_spec],
            settings=dict(trade_cfg),
            bridge=bridge_ok,
            market_feed=feed_ok,
            state_path=Path(tmp) / "state.json",
        )
        q_ok = _make_quote(cid, dt, last=9884, day_high=9900, day_low=9676, open_price=9700, trading_day="2026-12-23")
        evs_ok = _step_runner(runner_ok, feed_ok, dt, [q_ok])
        reasons_ok = [e["outcome"]["decision"].get("reason") for e in evs_ok]
        warns_ok = [
            w
            for e in evs_ok
            for w in (e["outcome"].get("warnings") or (e["outcome"]["decision"].get("warnings") or []))
        ]
        close_intents_ok = [(i.side, i.offset, i.quantity) for i in bridge_ok.submitted_intents if i.offset != "OPEN"]
        pos_ok = runner_ok.state_by_symbol[cid].get("position")
        adopted_ok = (
            not close_intents_ok
            and isinstance(pos_ok, dict)
            and pos_ok.get("entry_kind") == "ADOPTED_UNTRACKED"
            and pos_ok.get("direction") == "LONG"
            and pos_ok.get("actual_qty") == 1
            and "HOLD_PROTECT" in reasons_ok
            and any(w.startswith("UNTRACKED_POS_ADOPTED:") for w in warns_ok)
        )
        res_a = ValidationResult(
            case_id="RV-05a",
            title="新目录空状态启动时合规遗留持仓认领保护（ag2702 真实 23:06 现场）",
            status="PASS" if adopted_ok else "FAIL",
            details={
                "decision_reasons": reasons_ok,
                "warnings": warns_ok,
                "close_intents_on_fresh_start": close_intents_ok,
                "adopted_position": pos_ok,
            },
            failure_summary=(
                None
                if adopted_ok
                else f"合规持仓未能正常认领保留: reasons={reasons_ok}, close_intents={close_intents_ok}, pos={pos_ok}"
            ),
        )

    # RV-05b: Non-compliant pre-existing position (day_low=9820 -> long_line=10002 > day_high=9900, |9858-10002|>stop)
    bridge_bad = FaultMockBridge(auto_fill=True, equity=Decimal("1000000"), available=Decimal("850000"))
    bridge_bad.connect()
    bridge_bad.seed_position(cid, "LONG", today_qty=1, avg_price="9858")
    feed_bad = _ManualFeed()
    with tempfile.TemporaryDirectory() as tmp:
        runner_bad = MultiSymbolRunner(
            symbols=[ag_spec],
            settings=dict(trade_cfg),
            bridge=bridge_bad,
            market_feed=feed_bad,
            state_path=Path(tmp) / "state.json",
        )
        q_bad = _make_quote(cid, dt, last=9884, day_high=9900, day_low=9820, open_price=9858, trading_day="2026-12-23")
        evs_bad = _step_runner(runner_bad, feed_bad, dt, [q_bad])
        reasons_bad = [e["outcome"]["decision"].get("reason") for e in evs_bad]
        close_intents_bad = [(i.side, i.offset, i.quantity) for i in bridge_bad.submitted_intents if i.offset != "OPEN"]
        converged_ok = "CONVERGE_EXCESS_POS" in reasons_bad and close_intents_bad == [("SELL", "CLOSE_TODAY", 1)]
        res_b = ValidationResult(
            case_id="RV-05b",
            title="新目录空状态启动时不合规遗留持仓自动收敛平仓（ag2702 未触线/均价偏离）",
            status="PASS" if converged_ok else "FAIL",
            details={
                "decision_reasons": reasons_bad,
                "close_intents_on_fresh_start": close_intents_bad,
                "broker_positions_after": len(bridge_bad.get_positions()),
            },
            failure_summary=(
                None
                if converged_ok
                else f"不合规遗留持仓未按预期收敛平仓: reasons={reasons_bad}, close_intents={close_intents_bad}"
            ),
        )

    return [res_a, res_b]


def run_real_validation(fixture_path: Path | None = None) -> list[ValidationResult]:
    return [
        rv01_opening_minute_real_params(
            symbols_file="config/symbols.json",
            case_id="RV-01a",
            title="真实参数日夜盘模板（symbols.json）开盘首分钟误杀核验",
        ),
        rv01_opening_minute_real_params(
            symbols_file="config/symbols_night.json",
            case_id="RV-01b",
            title="真实参数夜盘模板（symbols_night.json）开盘首分钟误杀核验",
        ),
        rv02_ao2702_open_terminal_2410_lag(),
        rv03_multi_lot_reduce_split_and_2410_lag(),
        rv04_full_night_to_day_fixture_replay(fixture_path),
        *rv05_untracked_position_on_fresh_start(),
    ]
