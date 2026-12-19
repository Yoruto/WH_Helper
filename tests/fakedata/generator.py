"""Deterministic MARKET_REPLAY_FIXTURE/1 SQLite generator for WH_Helper offline fakedata tests.

Pure Python standard library (zero OnlineTrader or third-party dependencies).
Covers all 6 domestic exchanges with both day and night (cross-midnight) sessions
and embeds microstructure regimes:
  1. quiet_gap          - no price updates for a window
  2. limit_up_lock      - one-sided book locked at upper limit
  3. wide_spread        - unusually wide bid/ask spread
  4. zero_volume_pulse  - quote arrives with volume=0
  5. sharp_reversal     - rapid breakout followed by reversal
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
import json
from pathlib import Path
import random
import sqlite3
from typing import Any

SCHEMA_VERSION = "MARKET_REPLAY_FIXTURE/1"
BEIJING_TZ = timezone(timedelta(hours=8))

_DDL = """
PRAGMA foreign_keys = ON;

CREATE TABLE IF NOT EXISTS dataset_metadata (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS instruments (
    symbol TEXT PRIMARY KEY,
    trading_day TEXT NOT NULL,
    exchange_id TEXT NOT NULL,
    instrument_id TEXT NOT NULL,
    price_tick TEXT NOT NULL,
    volume_multiple TEXT NOT NULL,
    upper_limit TEXT,
    lower_limit TEXT,
    pre_close TEXT,
    pre_settlement TEXT,
    expire_datetime_ns INTEGER
);

CREATE TABLE IF NOT EXISTS trading_sessions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    symbol TEXT NOT NULL,
    trading_day TEXT NOT NULL,
    session_id TEXT NOT NULL,
    session_kind TEXT NOT NULL,
    open_utc TEXT NOT NULL,
    close_utc TEXT NOT NULL,
    open_ns INTEGER NOT NULL,
    close_ns INTEGER NOT NULL,
    is_opening_session INTEGER NOT NULL,
    force_close_at_end INTEGER NOT NULL,
    UNIQUE(symbol, trading_day, session_id)
);

CREATE TABLE IF NOT EXISTS market_ticks (
    sequence INTEGER PRIMARY KEY,
    symbol TEXT NOT NULL,
    trading_day TEXT NOT NULL,
    source_timestamp_ns INTEGER NOT NULL,
    source_sequence INTEGER,
    received_at_ns INTEGER,
    batch_id TEXT,
    last_price TEXT,
    open_price TEXT,
    highest TEXT,
    lowest TEXT,
    average TEXT,
    volume INTEGER,
    amount TEXT,
    open_interest INTEGER,
    upper_limit TEXT,
    lower_limit TEXT,
    pre_close TEXT,
    pre_settlement TEXT,
    bid_price1 TEXT,
    bid_volume1 INTEGER,
    ask_price1 TEXT,
    ask_volume1 INTEGER
);

CREATE INDEX IF NOT EXISTS idx_ticks_symbol_time
ON market_ticks (symbol, source_timestamp_ns, sequence);
"""


@dataclass(frozen=True)
class FakeContractSpec:
    symbol: str
    exchange_id: str
    instrument_id: str
    price_tick: Decimal
    volume_multiple: str
    base_price: Decimal
    spread_ticks: int
    limit_pct: Decimal
    expire_date: str
    has_night: bool = True
    night_end_hour: int = 23
    night_end_minute: int = 0


FULL_MARKET_CONTRACTS: tuple[FakeContractSpec, ...] = (
    FakeContractSpec(
        "SHFE.ag2702",
        "SHFE",
        "ag2702",
        Decimal("1"),
        "15",
        Decimal("7800"),
        1,
        Decimal("0.06"),
        "2027-02-15",
        True,
        2,
        30,
    ),
    FakeContractSpec(
        "SHFE.rb2705",
        "SHFE",
        "rb2705",
        Decimal("1"),
        "10",
        Decimal("3500"),
        1,
        Decimal("0.06"),
        "2027-05-15",
        True,
        23,
        0,
    ),
    FakeContractSpec(
        "DCE.p2701", "DCE", "p2701", Decimal("2"), "10", Decimal("9600"), 1, Decimal("0.06"), "2027-01-15", True, 23, 0
    ),
    FakeContractSpec(
        "CZCE.OI701",
        "CZCE",
        "OI701",
        Decimal("1"),
        "10",
        Decimal("9100"),
        1,
        Decimal("0.06"),
        "2027-01-15",
        True,
        23,
        0,
    ),
    FakeContractSpec(
        "CFFEX.IF2703",
        "CFFEX",
        "IF2703",
        Decimal("0.2"),
        "300",
        Decimal("3980.0"),
        2,
        Decimal("0.10"),
        "2027-03-19",
        False,
        0,
        0,
    ),
    FakeContractSpec(
        "INE.sc2701",
        "INE",
        "sc2701",
        Decimal("0.1"),
        "1000",
        Decimal("540.0"),
        1,
        Decimal("0.07"),
        "2027-01-15",
        True,
        2,
        30,
    ),
    FakeContractSpec(
        "GFEX.lc2701",
        "GFEX",
        "lc2701",
        Decimal("50"),
        "1",
        Decimal("76500"),
        1,
        Decimal("0.07"),
        "2027-01-15",
        False,
        0,
        0,
    ),
)


def _align_tick(value: Decimal, tick: Decimal) -> Decimal:
    return (value / tick).to_integral_value() * tick


def _fmt(value: Decimal) -> str:
    text = format(value.normalize(), "f")
    return "0" if text == "-0" else text


def _ns_to_utc_iso(ns: int) -> str:
    dt = datetime.fromtimestamp(ns / 1_000_000_000, tz=timezone.utc)
    return dt.isoformat().replace("+00:00", "Z")


def _expire_ns(day_str: str) -> int:
    dt = datetime.combine(date.fromisoformat(day_str), datetime.min.time(), tzinfo=BEIJING_TZ) + timedelta(hours=15)
    return int(dt.timestamp()) * 1_000_000_000


def _generate_ticks_for_window(
    *,
    specs: tuple[FakeContractSpec, ...],
    trading_day: str,
    start_cst: datetime,
    duration_minutes: int,
    tick_interval_ms: int,
    rng: random.Random,
    start_seq: int,
    embed_regimes: bool,
) -> tuple[list[tuple[Any, ...]], int]:
    rows: list[tuple[Any, ...]] = []
    seq = start_seq
    start_ns = int(start_cst.timestamp()) * 1_000_000_000
    step_ns = tick_interval_ms * 1_000_000
    total_steps = max(1, int((duration_minutes * 60 * 1000) // tick_interval_ms))

    state: dict[str, dict[str, Any]] = {}
    for spec in specs:
        lower = _align_tick(spec.base_price * (Decimal("1") - spec.limit_pct), spec.price_tick)
        upper = _align_tick(spec.base_price * (Decimal("1") + spec.limit_pct), spec.price_tick)
        state[spec.symbol] = {
            "price": spec.base_price,
            "open": spec.base_price,
            "high": spec.base_price,
            "low": spec.base_price,
            "lower": lower,
            "upper": upper,
            "volume": 0,
            "oi": 100_000,
        }

    for step in range(total_steps):
        ts_ns = start_ns + step * step_ns
        frac = step / max(1, total_steps - 1)
        for spec in specs:
            st = state[spec.symbol]
            tick = spec.price_tick
            # Embedded microstructure regimes across normalized session timeline
            if embed_regimes and 0.18 <= frac < 0.22:
                # quiet_gap: emit nothing for this window
                continue

            if embed_regimes and 0.35 <= frac < 0.40:
                # sharp_reversal: strong upward move then drop back
                delta_ticks = 3 if frac < 0.375 else -4
            elif embed_regimes and 0.55 <= frac < 0.58:
                # zero_volume_pulse
                delta_ticks = 0
            else:
                delta_ticks = rng.choice((-2, -1, 0, 0, 1, 2))

            next_price = _align_tick(st["price"] + tick * delta_ticks, tick)
            next_price = max(st["lower"], min(st["upper"], next_price))
            st["price"] = next_price
            st["high"] = max(st["high"], next_price)
            st["low"] = min(st["low"], next_price)

            if embed_regimes and 0.55 <= frac < 0.58:
                vol_add = 0
            else:
                vol_add = rng.randint(1, 20)
            st["volume"] += vol_add
            st["oi"] += rng.randint(-3, 5)

            if embed_regimes and 0.70 <= frac < 0.73:
                # limit_up_lock: one-sided book at upper limit
                lock_p = st["upper"]
                bid1: str | None = _fmt(lock_p)
                bid_v1 = 500
                ask1: str | None = None
                ask_v1 = 0
                last_p = lock_p
                st["high"] = max(st["high"], lock_p)
            elif embed_regimes and 0.80 <= frac < 0.84:
                # wide_spread
                spread = tick * max(10, spec.spread_ticks * 8)
                bid1 = _fmt(max(st["lower"], next_price - spread))
                ask1 = _fmt(min(st["upper"], next_price + spread))
                bid_v1 = 2
                ask_v1 = 2
                last_p = next_price
            else:
                half = tick * spec.spread_ticks
                bid1 = _fmt(max(st["lower"], next_price - half))
                ask1 = _fmt(min(st["upper"], next_price + half))
                bid_v1 = rng.randint(5, 80)
                ask_v1 = rng.randint(5, 80)
                last_p = next_price

            seq += 1
            rows.append(
                (
                    seq,
                    spec.symbol,
                    trading_day,
                    ts_ns,
                    seq,
                    ts_ns + 5_000_000,
                    f"b{step}",
                    _fmt(last_p),
                    _fmt(st["open"]),
                    _fmt(st["high"]),
                    _fmt(st["low"]),
                    _fmt(last_p),
                    st["volume"],
                    "0",
                    st["oi"],
                    _fmt(st["upper"]),
                    _fmt(st["lower"]),
                    _fmt(spec.base_price),
                    _fmt(spec.base_price),
                    bid1,
                    bid_v1,
                    ask1,
                    ask_v1,
                )
            )
    return rows, seq


def generate_fixture(
    output_dir: str | Path,
    *,
    trading_day: str = "2026-12-19",
    duration_minutes: int = 30,
    tick_interval_ms: int = 1000,
    seed: int = 20261219,
    include_night_cross_midnight: bool = False,
    embed_regimes: bool = True,
    contracts: tuple[FakeContractSpec, ...] = FULL_MARKET_CONTRACTS,
) -> dict[str, Any]:
    """Generate a deterministic MARKET_REPLAY_FIXTURE/1 SQLite DB and manifest.json."""
    out_dir = Path(output_dir).resolve()
    out_dir.mkdir(parents=True, exist_ok=True)
    db_path = out_dir / "market_fixture.sqlite3"
    manifest_path = out_dir / "manifest.json"
    if db_path.exists():
        db_path.unlink()

    rng = random.Random(seed)
    conn = sqlite3.connect(str(db_path))
    try:
        conn.executescript(_DDL)
        conn.executemany(
            "INSERT INTO dataset_metadata (key, value) VALUES (?, ?)",
            [
                ("schema_version", SCHEMA_VERSION),
                ("trading_day", trading_day),
                ("seed", str(seed)),
                ("generator", "WH_Helper/tests/fakedata/generator.py"),
                ("embed_regimes", str(embed_regimes)),
                ("include_night_cross_midnight", str(include_night_cross_midnight)),
            ],
        )

        day_date = date.fromisoformat(trading_day)
        for spec in contracts:
            lower = _align_tick(spec.base_price * (Decimal("1") - spec.limit_pct), spec.price_tick)
            upper = _align_tick(spec.base_price * (Decimal("1") + spec.limit_pct), spec.price_tick)
            conn.execute(
                """
                INSERT INTO instruments (
                    symbol, trading_day, exchange_id, instrument_id,
                    price_tick, volume_multiple, upper_limit, lower_limit,
                    pre_close, pre_settlement, expire_datetime_ns
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    spec.symbol,
                    trading_day,
                    spec.exchange_id,
                    spec.instrument_id,
                    _fmt(spec.price_tick),
                    spec.volume_multiple,
                    _fmt(upper),
                    _fmt(lower),
                    _fmt(spec.base_price),
                    _fmt(spec.base_price),
                    _expire_ns(spec.expire_date),
                ),
            )
            open_cst = datetime.combine(day_date, datetime.min.time(), tzinfo=BEIJING_TZ).replace(hour=9, minute=30)
            close_cst = datetime.combine(day_date, datetime.min.time(), tzinfo=BEIJING_TZ).replace(hour=15, minute=0)
            open_ns = int(open_cst.timestamp()) * 1_000_000_000
            close_ns = int(close_cst.timestamp()) * 1_000_000_000
            conn.execute(
                """
                INSERT INTO trading_sessions (
                    symbol, trading_day, session_id, session_kind,
                    open_utc, close_utc, open_ns, close_ns,
                    is_opening_session, force_close_at_end
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    spec.symbol,
                    trading_day,
                    "day_1",
                    "DAY",
                    _ns_to_utc_iso(open_ns),
                    _ns_to_utc_iso(close_ns),
                    open_ns,
                    close_ns,
                    1,
                    1,
                ),
            )

        all_rows: list[tuple[Any, ...]] = []
        seq = 0

        if include_night_cross_midnight:
            night_specs = tuple(s for s in contracts if s.has_night)
            # Start 23:55 prev day -> cross midnight to 00:05 trading_day
            night_start = datetime.combine(
                day_date - timedelta(days=1), datetime.min.time(), tzinfo=BEIJING_TZ
            ).replace(hour=23, minute=55, second=0)
            night_rows, seq = _generate_ticks_for_window(
                specs=night_specs,
                trading_day=trading_day,
                start_cst=night_start,
                duration_minutes=max(10, duration_minutes),
                tick_interval_ms=tick_interval_ms,
                rng=rng,
                start_seq=seq,
                embed_regimes=False,
            )
            all_rows.extend(night_rows)
        else:
            day_start = datetime.combine(day_date, datetime.min.time(), tzinfo=BEIJING_TZ).replace(
                hour=9, minute=30, second=0
            )
            day_rows, seq = _generate_ticks_for_window(
                specs=contracts,
                trading_day=trading_day,
                start_cst=day_start,
                duration_minutes=duration_minutes,
                tick_interval_ms=tick_interval_ms,
                rng=rng,
                start_seq=seq,
                embed_regimes=embed_regimes,
            )
            all_rows.extend(day_rows)

        conn.executemany(
            """
            INSERT INTO market_ticks (
                sequence, symbol, trading_day, source_timestamp_ns, source_sequence,
                received_at_ns, batch_id, last_price, open_price, highest, lowest,
                average, volume, amount, open_interest, upper_limit, lower_limit,
                pre_close, pre_settlement, bid_price1, bid_volume1, ask_price1, ask_volume1
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            all_rows,
        )
        conn.commit()
    finally:
        conn.close()

    manifest = {
        "schema_version": SCHEMA_VERSION,
        "trading_day": trading_day,
        "seed": seed,
        "db_file": db_path.name,
        "contracts": [s.symbol for s in contracts],
        "tick_count": len(all_rows),
        "duration_minutes": duration_minutes,
        "tick_interval_ms": tick_interval_ms,
        "include_night_cross_midnight": include_night_cross_midnight,
        "embed_regimes": embed_regimes,
    }
    manifest_path.write_text(json.dumps(manifest, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return {
        "db_path": str(db_path),
        "manifest_path": str(manifest_path),
        "manifest": manifest,
    }
