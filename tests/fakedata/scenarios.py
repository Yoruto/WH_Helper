"""8 deterministic fakedata replay & fault-recovery scenarios for WH_Helper (FD-01..FD-08)."""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
from datetime import datetime, timedelta, timezone
from decimal import Decimal
import json
from pathlib import Path
import tempfile
from typing import Any

from contracts import (
    BridgeError,
    Order,
    OrderIntent,
    OrderStatus,
    Trade,
)
from strategy_core.runtime import MultiSymbolRunner, run_once
from strategy_core.scheduling import SessionWindow
from strategy_core.state import StateStore, default_symbol_state, reconcile_symbol_state
from tests.fakedata.fault_mock_bridge import FaultMockBridge
from tests.fakedata.generator import generate_fixture
from tests.fakedata.replay_feed import (
    ReplayQuote,
    SQLiteReplayFeed,
    load_fixture_batches,
    load_fixture_instruments,
)

_BJ = timezone(timedelta(hours=8))

DEFAULT_SETTINGS: dict[str, Any] = {
    "aggressive_mode": False,
    "passive_entry_first": False,
    "max_risk_ratio": "0.85",
    "total_margin_cap": "0.7",
    "risk_per_trade_ratio": "0.002",
    "max_volume": 30,
    "min_one_lot_fallback": True,
    "max_daily_orders": 200,
    "max_net_loss_stops": 0,
    "max_symbols_enabled": False,
    "max_symbols_on": 6,
    "limit_fallback_ratio": "0.01",
    "participate_auction": False,
    "no_open_after_open": False,
    "no_open_after_open_minutes": "0",
    "no_open_before_close_minutes": "0",
    "close_before_seconds": 90,
    "max_quote_age_seconds": "0",
    "min_days_to_expiry": 1,
    "geometry_filter_enabled": False,
    "first_minute_jump_block_enabled": False,
    "first_minute_hysteresis_enabled": False,
    "stop_cooldown_enabled": False,
    "require_trigger_update": False,
    "no_chase_after_act": False,
    "no_chase_tolerance": "1",
    "chase_base_now": False,
    "chase_slip_ratio": "0.5",
    "chase_window_minutes": "1",
    "entry_slip_ratio": "0.5",
    "open_jump_block_ratio": "0.8",
    "open_gap_max_ratio": "0.2",
    "protect_80_enabled": True,
    "protect_80_ratio": "0.8",
    "protect_keep_ratio": "0.5",
    "half_close_enabled": False,
    "half_stage2": False,
    "half_stage2_trigger_ratio": "0.6",
    "half_pullback_close": False,
    "trailing_activate_ratio": "0.8",
    "trailing_pullback_ratio": "0.1",
    "pending_cancel_seconds": 30,
}


@dataclass
class ScenarioResult:
    scenario_id: str
    title: str
    status: str  # PASS | FAIL
    duration_steps: int = 0
    orders_submitted: int = 0
    trades_recorded: int = 0
    details: dict[str, Any] = field(default_factory=dict)
    error: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def _symbol_spec_from_meta(
    meta: dict[str, Any], *, open_offset: str = "10", stop_offset: str = "10", profit_offset: str = "20"
) -> dict[str, Any]:
    cid = meta["contract_id"]
    return {
        "name": cid.split(".")[-1],
        "contract_id": cid,
        "wh6_code": cid.split(".")[-1],
        "open_offset": open_offset,
        "stop_offset": stop_offset,
        "profit_offset": profit_offset,
        "order_volume": 1,
        "half_close_ratio": "0.5",
        "hysteresis_points": "0",
        "tick_size": meta.get("tick_size", "1"),
        "multiplier": meta.get("multiplier", "10"),
        "enabled": True,
    }


def _make_buy_open_intent(contract: str, price: str, client_id: str, volume: int = 1) -> OrderIntent:
    return OrderIntent(
        contract=contract,
        side="BUY",
        offset="OPEN",
        quantity=volume,
        price_type="LIMIT",
        price=str(price),
        client_order_id=client_id,
    )


def _run_fd01_fullmarket_day_replay(db_path: Path, tmp_dir: Path) -> ScenarioResult:
    instruments = load_fixture_instruments(db_path)
    chosen = list(instruments.keys())[:4]
    batches = load_fixture_batches(
        db_path,
        contracts=chosen,
        max_ticks_per_symbol=40,
        stride=3,
        skip_null_last=True,
    )
    assert batches, "fixture produced no usable batches"

    specs = [_symbol_spec_from_meta(instruments[c]) for c in chosen]
    bridge = FaultMockBridge()
    bridge.connect()
    feed = SQLiteReplayFeed(batches)
    state_path = str(tmp_dir / "fd01_state.json")
    runner = MultiSymbolRunner(
        symbols=specs,
        settings=dict(DEFAULT_SETTINGS),
        bridge=bridge,
        market_feed=feed,
        state_path=state_path,
    )

    steps = 0
    while feed.remaining > 0:
        dt = feed.peek_time()
        runner.step(now=dt)
        steps += 1
    runner.step(now=batches[-1][0] + timedelta(seconds=1))
    steps += 1
    feed.close()

    snap = bridge.get_account()
    state_exists = Path(state_path).exists()
    assert state_exists, "StateStore did not persist state.json"
    return ScenarioResult(
        scenario_id="FD-01",
        title="全市场多合约正常日盘回放",
        status="PASS",
        duration_steps=steps,
        orders_submitted=len(bridge.submitted_intents),
        trades_recorded=len(snap.trades),
        details={"contracts": chosen, "batches": len(batches), "state_persisted": state_exists},
    )


def _run_fd02_microstructure_regimes(tmp_dir: Path) -> ScenarioResult:
    gen_dir = tmp_dir / "fd02_fixture"
    gen = generate_fixture(gen_dir, duration_minutes=20, tick_interval_ms=2000, seed=20261219, embed_regimes=True)
    db_path = Path(gen["db_path"])
    instruments = load_fixture_instruments(db_path)
    chosen = ["SHFE.rb2705", "DCE.p2701", "CFFEX.IF2703"]
    batches = load_fixture_batches(db_path, contracts=chosen, max_ticks_per_symbol=0, stride=5)
    assert batches, "generated microstructure fixture produced no batches"

    specs = [
        _symbol_spec_from_meta(instruments[c], open_offset="5", stop_offset="5", profit_offset="15") for c in chosen
    ]
    bridge = FaultMockBridge()
    bridge.connect()
    feed = SQLiteReplayFeed(batches)
    runner = MultiSymbolRunner(
        symbols=specs,
        settings=dict(DEFAULT_SETTINGS),
        bridge=bridge,
        market_feed=feed,
        state_path=str(tmp_dir / "fd02_state.json"),
    )

    steps = 0
    saw_limit_lock = False
    while feed.remaining > 0:
        dt = feed.peek_time()
        for q in feed._batches[feed._cursor][1]:
            if q.ask1 is None and q.upper_limit is not None and q.last == q.upper_limit:
                saw_limit_lock = True
        runner.step(now=dt)
        steps += 1
    feed.close()

    assert saw_limit_lock, "expected limit-up one-sided lock regime in generated fixture"
    return ScenarioResult(
        scenario_id="FD-02",
        title="微结构极端行情回放（静默/涨停封板/宽点差/零量/反转）",
        status="PASS",
        duration_steps=steps,
        orders_submitted=len(bridge.submitted_intents),
        trades_recorded=len(bridge.get_account().trades),
        details={"saw_limit_lock": saw_limit_lock, "tick_count": gen["manifest"]["tick_count"]},
    )


def _run_fd03_read_timeout_no_unknown(tmp_dir: Path) -> ScenarioResult:
    bridge = FaultMockBridge()
    bridge.connect()
    bridge.inject_read_timeouts(3)

    state_path = str(tmp_dir / "fd03_state.json")
    store = StateStore(state_path)
    state = default_symbol_state()
    state["trading_day"] = "2026-12-19"
    store.save({"SHFE.rb2705": state})

    spec = {
        "name": "rb2705",
        "contract_id": "SHFE.rb2705",
        "wh6_code": "rb2705",
        "open_offset": "10",
        "stop_offset": "10",
        "profit_offset": "20",
        "order_volume": 1,
        "tick_size": "1",
        "multiplier": "10",
        "enabled": True,
    }
    now = datetime(2026, 12, 19, 9, 35, 0, tzinfo=_BJ)
    quote = ReplayQuote(
        contract_id="SHFE.rb2705",
        source_time_utc=now.astimezone(timezone.utc).isoformat().replace("+00:00", "Z"),
        last="3500",
        day_high="3505",
        day_low="3495",
        bid1="3499",
        ask1="3500",
        tick_size="1",
        lower_limit="3290",
        upper_limit="3710",
    )

    class _StaticFeed:
        def start(self, contracts):
            _ = contracts

        def poll_supervision(self):
            return None

        def drain_snapshots(self):
            return [quote]

        def status(self):
            return {"state": "CONNECTED"}

        def close(self):
            return None

    runner = MultiSymbolRunner(
        symbols=[spec],
        settings=dict(DEFAULT_SETTINGS),
        bridge=bridge,
        market_feed=_StaticFeed(),
        state_path=state_path,
    )

    caught_read_timeouts = 0
    for _ in range(4):
        # Advance past M6 read-failure backoff between simulated steps so all 3 injected timeouts fire.
        runner._account_sync_next_retry_mono = 0.0
        try:
            runner.step(now=now)
        except BridgeError as exc:
            if exc.code == "E_READ_TIMEOUT":
                caught_read_timeouts += 1
            else:
                raise
        now += timedelta(seconds=1)

    loaded = store.load()
    sym_state = loaded.get("SHFE.rb2705", {})
    assert bridge.read_timeout_count == 3, f"expected 3 read timeouts, got {bridge.read_timeout_count}"
    assert sym_state.get("pending_order") is None, "read timeout must NOT create UNKNOWN pending_order"
    assert not sym_state.get("unknown_pending"), "read timeout must NOT flag unknown_pending"
    return ScenarioResult(
        scenario_id="FD-03",
        title="只读查询连续超时不产生 UNKNOWN",
        status="PASS",
        duration_steps=4,
        details={"read_timeout_count": bridge.read_timeout_count, "caught_in_runner": caught_read_timeouts},
    )


def _run_fd04_pre_send_failure_no_unknown(tmp_dir: Path) -> ScenarioResult:
    bridge = FaultMockBridge()
    bridge.connect()
    bridge.inject_pre_send_failures(1)

    intent = _make_buy_open_intent("SHFE.rb2705", "3500", "fd04-cid-1")
    pre_send_err: BridgeError | None = None
    try:
        bridge.submit_order(intent)
    except BridgeError as exc:
        pre_send_err = exc

    assert pre_send_err is not None and not pre_send_err.send_possible
    assert len(bridge.submitted_intents) == 0, "pre-send failure must not record a submitted intent"

    # Next cycle succeeds cleanly
    res = bridge.submit_order(_make_buy_open_intent("SHFE.rb2705", "3500", "fd04-cid-2"))
    assert res.ok and res.status == OrderStatus.FILLED
    return ScenarioResult(
        scenario_id="FD-04",
        title="发送边界前失败不产生虚假 UNKNOWN",
        status="PASS",
        duration_steps=2,
        orders_submitted=len(bridge.submitted_intents),
        trades_recorded=len(bridge.get_account().trades),
        details={"pre_send_error_code": pre_send_err.code},
    )


def _run_fd05_ack_loss_and_late_bind(tmp_dir: Path) -> ScenarioResult:
    bridge = FaultMockBridge(auto_fill=False)
    bridge.connect()
    bridge.inject_ack_loss(1)

    cid = "fd05-cid-unknown"
    res = bridge.submit_order(_make_buy_open_intent("SHFE.rb2705", "3500", cid))
    assert res.status == OrderStatus.UNKNOWN and res.raw_details.get("send_possible") is True

    state = default_symbol_state()
    state["trading_day"] = "2026-12-19"
    state["pending_order"] = {
        "client_order_id": cid,
        "client_id": cid,
        "order_id": None,
        "status": "UNKNOWN",
        "action": "OPEN",
        "side": "BUY",
        "offset": "OPEN",
        "quantity": 1,
        "price": "3500",
        "filled_quantity": 0,
        "created_at": "2026-12-19T01:30:00Z",
    }

    # First reconcile: empty snapshot must keep UNKNOWN pending intact
    snap_empty = bridge.get_account()
    reconcile_symbol_state(state, contract_id="SHFE.rb2705", account=snap_empty, trading_day="2026-12-19")
    assert state.get("pending_order") is not None, "empty snapshot must NOT clear UNKNOWN pending_order"

    # Delayed real working order arrives with matching client_order_id
    late_order = Order(
        order_id="WH6-LATE-001",
        contract="SHFE.rb2705",
        side="BUY",
        offset="OPEN",
        quantity=1,
        filled_quantity=0,
        status=OrderStatus.SUBMITTED,
        client_order_id=cid,
        price=Decimal("3500"),
    )
    bridge.schedule_delayed_order(after_polls=1, order=late_order)

    snap_late = bridge.get_account()
    reconcile_symbol_state(state, contract_id="SHFE.rb2705", account=snap_late, trading_day="2026-12-19")
    pending = state.get("pending_order")
    assert pending is not None, "active late-bound order must remain tracked"
    assert pending.get("order_id") == "WH6-LATE-001", f"expected late bind to WH6-LATE-001, got {pending}"
    assert pending.get("status") != "UNKNOWN", f"expected UNKNOWN cleared on bind, got {pending.get('status')}"
    # Verify original intent was never blindly replayed
    assert len(bridge.submitted_intents) == 1, "must NOT replay original intent during UNKNOWN"

    _ = tmp_dir
    return ScenarioResult(
        scenario_id="FD-05",
        title="发送后丢回报 → 迟到委托自动绑定（零重放）",
        status="PASS",
        duration_steps=3,
        orders_submitted=len(bridge.submitted_intents),
        details={"bound_order_id": pending.get("order_id"), "bound_status": pending.get("status")},
    )


def _run_fd06_partial_fill_then_cancel(tmp_dir: Path) -> ScenarioResult:
    bridge = FaultMockBridge(auto_fill=True)
    bridge.connect()
    bridge.partial_fill_qty = 2

    cid = "fd06-cid-pf"
    intent = _make_buy_open_intent("DCE.p2701", "9600", cid, volume=5)
    res = bridge.submit_order(intent)
    assert res.ok and res.status == OrderStatus.PARTIAL and res.order_id is not None

    state = default_symbol_state()
    state["trading_day"] = "2026-12-19"
    state["pending_order"] = {
        "client_order_id": cid,
        "client_id": cid,
        "order_id": res.order_id,
        "status": "PARTIAL",
        "action": "OPEN",
        "side": "BUY",
        "offset": "OPEN",
        "quantity": 5,
        "filled_quantity": 0,
        "price": "9600",
    }

    snap1 = bridge.get_account()
    reconcile_symbol_state(state, contract_id="DCE.p2701", account=snap1, trading_day="2026-12-19")
    pending1 = state.get("pending_order") or {}
    synced_filled = int(pending1.get("filled_qty", pending1.get("applied_fill_qty", 0)) or 0)
    assert synced_filled == 2, f"expected filled=2 after partial fill reconcile, got {pending1}"
    assert len(snap1.positions) == 1 and snap1.positions[0].total_qty == 2

    # Cancel remaining 3 lots
    cancel_res = bridge.cancel_order(res.order_id)
    assert cancel_res.ok

    snap2 = bridge.get_account()
    reconcile_symbol_state(state, contract_id="DCE.p2701", account=snap2, trading_day="2026-12-19")
    assert state.get("pending_order") is None, "cancelled partial fill should clear pending_order after syncing fills"
    assert len(snap2.positions) == 1 and snap2.positions[0].total_qty == 2, "filled position must be preserved"

    _ = tmp_dir
    return ScenarioResult(
        scenario_id="FD-06",
        title="部分成交后撤单（成交量幂等与持仓保留）",
        status="PASS",
        duration_steps=3,
        orders_submitted=len(bridge.submitted_intents),
        trades_recorded=len(snap2.trades),
        details={"position_qty": snap2.positions[0].total_qty},
    )


def _run_fd07_local_unknown_isolation(tmp_dir: Path) -> ScenarioResult:
    bridge = FaultMockBridge()
    bridge.connect()
    state_path = str(tmp_dir / "fd07_state.json")
    store = StateStore(state_path)

    # Contract A (SHFE.ru2705) has an unconfirmed UNKNOWN open order using the real Core schema
    state_a = default_symbol_state()
    state_a["trading_day"] = "2026-12-18"
    state_a["pending_order"] = {
        "client_order_id": "ru2705-unknown-1",
        "order_id": None,
        "native_id": None,
        "status": "UNKNOWN",
        "send_state": "SEND_POSSIBLE",
        "effect": "OPEN",
        "direction": "LONG",
        "quantity": 1,
        "original_qty": 1,
        "filled_qty": 0,
        "applied_fill_qty": 0,
        "price_type": "LIMIT",
        "limit_price": "15000",
        "trading_day": "2026-12-18",
        "baseline_order_ids": [],
        "submitted_at": datetime(2026, 12, 18, 9, 1, 0, tzinfo=_BJ).timestamp(),
    }
    # Contract B (DCE.p2701) is clean and ready to trade
    state_b = default_symbol_state()
    state_b["trading_day"] = "2026-12-18"
    store.save({"SHFE.ru2705": state_a, "DCE.p2701": state_b})

    spec_a = {
        "name": "ru2705",
        "contract_id": "SHFE.ru2705",
        "wh6_code": "ru2705",
        "open_offset": "50",
        "stop_offset": "100",
        "profit_offset": "200",
        "order_volume": 1,
        "tick_size": "5",
        "multiplier": "10",
        "enabled": True,
    }
    spec_b = {
        "name": "p2701",
        "contract_id": "DCE.p2701",
        "wh6_code": "p2701",
        "open_offset": "4",
        "stop_offset": "10",
        "profit_offset": "20",
        "order_volume": 1,
        "tick_size": "2",
        "multiplier": "10",
        "enabled": True,
    }

    # Drive a real opening + breakout sequence on DCE.p2701 via MultiSymbolRunner.step()
    t0 = datetime(2026, 12, 18, 9, 0, 10, tzinfo=_BJ).astimezone(timezone.utc)
    t1 = datetime(2026, 12, 18, 9, 1, 5, tzinfo=_BJ).astimezone(timezone.utc)
    t2 = datetime(2026, 12, 18, 9, 1, 30, tzinfo=_BJ).astimezone(timezone.utc)
    t3 = datetime(2026, 12, 18, 9, 2, 10, tzinfo=_BJ).astimezone(timezone.utc)

    def _ru_quote(ts: datetime, price: str) -> ReplayQuote:
        iso = ts.isoformat().replace("+00:00", "Z")
        return ReplayQuote(
            contract_id="SHFE.ru2705",
            source_time_utc=iso,
            last=price,
            day_high="15120",
            day_low="14980",
            bid1=price,
            ask1=price,
            tick_size="5",
            lower_limit="13500",
            upper_limit="16500",
            open="15000",
        )

    def _p_quote(ts: datetime, price: str, high: str, low: str) -> ReplayQuote:
        iso = ts.isoformat().replace("+00:00", "Z")
        return ReplayQuote(
            contract_id="DCE.p2701",
            source_time_utc=iso,
            last=price,
            day_high=high,
            day_low=low,
            bid1=price,
            ask1=str(int(price) + 2),
            tick_size="2",
            lower_limit="9024",
            upper_limit="10176",
            open="9600",
        )

    batches = [
        (t0, [_ru_quote(t0, "15000"), _p_quote(t0, "9600", "9602", "9598")]),
        (t1, [_ru_quote(t1, "15100"), _p_quote(t1, "9602", "9604", "9598")]),
        (t2, [_ru_quote(t2, "15120"), _p_quote(t2, "9610", "9612", "9598")]),
        (t3, [_ru_quote(t3, "15120"), _p_quote(t3, "9616", "9618", "9598")]),
    ]
    feed = SQLiteReplayFeed(batches)
    runner = MultiSymbolRunner(
        symbols=[spec_a, spec_b],
        settings=dict(DEFAULT_SETTINGS),
        bridge=bridge,
        market_feed=feed,
        state_path=state_path,
    )
    steps = 0
    while feed.remaining > 0:
        runner.step(now=feed.peek_time())
        steps += 1
    runner.stop()
    feed.close()

    # Contract A's un-identified UNKNOWN must NOT be replayed: under OnlineTrader-aligned TTL expiry
    # (8s on complete snapshot, 60s open cooldown), it archives with local_ttl_expiry=True at t2 (09:01:30)
    # and stays in open cooldown through t3 (09:02:10), while unrelated DCE.p2701 trades normally.
    reloaded = store.load()
    state_a_after = reloaded["SHFE.ru2705"]
    pending_a = state_a_after.get("pending_order")
    expired_a = state_a_after.get("expired_pending_orders") or []
    assert pending_a is None, f"un-identified ru2705 UNKNOWN should TTL-expire by t3, got {pending_a}"
    assert any(
        e.get("client_order_id") == "ru2705-unknown-1"
        and e.get("local_ttl_expiry") is True
        and "definitely_not_sent" not in e
        for e in expired_a
    ), f"ru2705-unknown-1 must be archived with local_ttl_expiry=True, got {expired_a}"
    assert float(state_a_after.get("ttl_open_cooldown_until") or 0.0) >= t2.timestamp() + 60.0
    ru_orders = [i for i in bridge.submitted_intents if i.contract == "SHFE.ru2705"]
    p_orders = [i for i in bridge.submitted_intents if i.contract == "DCE.p2701"]
    assert not ru_orders, f"SHFE.ru2705 UNKNOWN must not replay orders during TTL cooldown, got {ru_orders}"
    assert len(p_orders) >= 1, "unrelated contract DCE.p2701 must actually submit an order via runner.step()"

    return ScenarioResult(
        scenario_id="FD-07",
        title="单合约 UNKNOWN 局部隔离与 TTL 释放防重（不冻结无关合约）",
        status="PASS",
        duration_steps=steps,
        orders_submitted=len(bridge.submitted_intents),
        details={
            "ru2705_ttl_expired": True,
            "ru2705_orders": len(ru_orders),
            "p2701_orders": len(p_orders),
        },
    )


def _run_fd08_night_cross_midnight_and_restart(tmp_dir: Path) -> ScenarioResult:
    gen_dir = tmp_dir / "fd08_night_fixture"
    gen = generate_fixture(
        gen_dir,
        trading_day="2026-12-19",
        duration_minutes=12,
        tick_interval_ms=3000,
        seed=20261220,
        include_night_cross_midnight=True,
        embed_regimes=False,
    )
    db_path = Path(gen["db_path"])
    instruments = load_fixture_instruments(db_path)
    chosen = ["SHFE.ag2702", "INE.sc2701"]
    batches = load_fixture_batches(db_path, contracts=chosen, max_ticks_per_symbol=40, stride=2)
    assert batches, "night fixture produced no batches"

    state_path = str(tmp_dir / "fd08_state.json")
    store = StateStore(state_path)
    seed_state = default_symbol_state()
    seed_state["trading_day"] = "2026-12-19"
    seed_state["pending_order"] = {
        "client_id": "fd08-hist-pending",
        "order_id": None,
        "status": "UNKNOWN",
        "action": "OPEN",
        "direction": "BUY",
        "offset": "OPEN",
        "volume": 1,
        "price": "7800",
        "filled_volume": 0,
    }
    store.save({"SHFE.ag2702": seed_state})

    specs = [_symbol_spec_from_meta(instruments[c]) for c in chosen]
    bridge = FaultMockBridge()
    bridge.connect()
    mid = max(1, len(batches) // 2)

    # Boot 1: before midnight
    feed1 = SQLiteReplayFeed(batches[:mid])
    runner1 = MultiSymbolRunner(
        symbols=specs,
        settings=dict(DEFAULT_SETTINGS),
        bridge=bridge,
        market_feed=feed1,
        state_path=state_path,
    )
    while feed1.remaining > 0:
        runner1.step(now=feed1.peek_time())
    feed1.close()

    # Boot 2: simulate restart across midnight reading same StateStore
    feed2 = SQLiteReplayFeed(batches[mid:])
    runner2 = MultiSymbolRunner(
        symbols=specs,
        settings=dict(DEFAULT_SETTINGS),
        bridge=bridge,
        market_feed=feed2,
        state_path=state_path,
    )
    while feed2.remaining > 0:
        runner2.step(now=feed2.peek_time())
    feed2.close()

    reloaded = store.load()
    assert reloaded.get("SHFE.ag2702", {}).get("pending_order") is not None, (
        "historical UNKNOWN pending must survive restart without reliable evidence"
    )
    assert len(bridge.submitted_intents) == 0 or all(
        i.client_order_id != "fd08-hist-pending" for i in bridge.submitted_intents
    ), "restart must NOT replay historical UNKNOWN intent"

    return ScenarioResult(
        scenario_id="FD-08",
        title="夜盘跨午夜与重启恢复（历史 pending 不重放）",
        status="PASS",
        duration_steps=len(batches),
        orders_submitted=len(bridge.submitted_intents),
        details={"batches_boot1": mid, "batches_boot2": len(batches) - mid},
    )


def run_all_scenarios(
    fixture_db: Path | None = None, *, seed: int = 20261219, minutes: int = 15
) -> list[ScenarioResult]:
    """Run all FD-01..FD-08 scenarios in an isolated temporary directory."""
    with tempfile.TemporaryDirectory(prefix="wh_fakedata_") as td:
        tmp_dir = Path(td)
        if fixture_db is not None and fixture_db.is_file():
            day_db = fixture_db
        else:
            gen = generate_fixture(
                tmp_dir / "fd01_fallback_fixture",
                duration_minutes=minutes,
                tick_interval_ms=2000,
                seed=seed,
                embed_regimes=True,
            )
            day_db = Path(gen["db_path"])

        runners = [
            lambda: _run_fd01_fullmarket_day_replay(day_db, tmp_dir),
            lambda: _run_fd02_microstructure_regimes(tmp_dir),
            lambda: _run_fd03_read_timeout_no_unknown(tmp_dir),
            lambda: _run_fd04_pre_send_failure_no_unknown(tmp_dir),
            lambda: _run_fd05_ack_loss_and_late_bind(tmp_dir),
            lambda: _run_fd06_partial_fill_then_cancel(tmp_dir),
            lambda: _run_fd07_local_unknown_isolation(tmp_dir),
            lambda: _run_fd08_night_cross_midnight_and_restart(tmp_dir),
        ]
        labels = [
            ("FD-01", "全市场多合约正常日盘回放"),
            ("FD-02", "微结构极端行情回放（静默/涨停封板/宽点差/零量/反转）"),
            ("FD-03", "只读查询连续超时不产生 UNKNOWN"),
            ("FD-04", "发送边界前失败不产生虚假 UNKNOWN"),
            ("FD-05", "发送后丢回报 → 迟到委托自动绑定（零重放）"),
            ("FD-06", "部分成交后撤单（成交量幂等与持仓保留）"),
            ("FD-07", "单合约 UNKNOWN 局部隔离与 TTL 释放防重（不冻结无关合约）"),
            ("FD-08", "夜盘跨午夜与重启恢复（历史 pending 不重放）"),
        ]
        results: list[ScenarioResult] = []
        for fn, (sid, title) in zip(runners, labels):
            try:
                results.append(fn())
            except Exception as exc:
                results.append(
                    ScenarioResult(
                        scenario_id=sid,
                        title=title,
                        status="FAIL",
                        error=f"{type(exc).__name__}: {exc}",
                    )
                )
        return results
