"""SQLite MARKET_REPLAY_FIXTURE/1 MarketFeed implementation for WH_Helper."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
import sqlite3
from typing import Any, Sequence


@dataclass(frozen=True)
class ReplayQuote:
    """MarketQuote implementation hydrated from a MARKET_REPLAY_FIXTURE/1 SQLite row."""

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
    volume: int | None = None


def _ns_to_utc_iso(ns: int | None) -> str | None:
    if ns is None:
        return None
    dt = datetime.fromtimestamp(ns / 1_000_000_000, tz=timezone.utc)
    return dt.isoformat().replace("+00:00", "Z")


def load_fixture_instruments(db_path: str | Path) -> dict[str, dict[str, Any]]:
    """Read instrument metadata (price_tick, volume_multiple, limits) from a SQLite fixture."""
    conn = sqlite3.connect(str(db_path))
    try:
        rows = conn.execute(
            """
            SELECT symbol, exchange_id, instrument_id, price_tick, volume_multiple,
                   upper_limit, lower_limit, trading_day
            FROM instruments
            """
        ).fetchall()
    finally:
        conn.close()
    return {
        str(r[0]): {
            "contract_id": str(r[0]),
            "exchange_id": str(r[1]),
            "instrument_id": str(r[2]),
            "tick_size": str(r[3]),
            "multiplier": str(r[4]),
            "upper_limit": str(r[5]) if r[5] is not None else None,
            "lower_limit": str(r[6]) if r[6] is not None else None,
            "trading_day": str(r[7]),
        }
        for r in rows
    }


def load_fixture_batches(
    db_path: str | Path,
    *,
    contracts: Sequence[str] | None = None,
    max_ticks_per_symbol: int = 120,
    stride: int = 1,
    skip_null_last: bool = False,
) -> list[tuple[datetime, list[ReplayQuote]]]:
    """Load ticks grouped by timestamp into ordered ``(utc_dt, quotes)`` batches."""
    instruments = load_fixture_instruments(db_path)
    conn = sqlite3.connect(str(db_path))
    try:
        where_parts: list[str] = []
        params: list[Any] = []
        if contracts:
            placeholders = ",".join("?" for _ in contracts)
            where_parts.append(f"symbol IN ({placeholders})")
            params.extend(contracts)
        if skip_null_last:
            where_parts.append("last_price IS NOT NULL")
        where_sql = f"WHERE {' AND '.join(where_parts)}" if where_parts else ""
        # Use a bounded scan so 450k-row synthetic fixtures load quickly in offline tests
        sql = f"""
            SELECT symbol, source_timestamp_ns, last_price, highest, lowest,
                   bid_price1, ask_price1, lower_limit, upper_limit, open_price, volume
            FROM market_ticks
            {where_sql}
            ORDER BY source_timestamp_ns, sequence
        """
        cur = conn.execute(sql, params)

        per_symbol_seen: dict[str, int] = {}
        per_symbol_kept: dict[str, int] = {}
        target_symbols = set(contracts) if contracts else set(instruments.keys())
        batches_map: dict[int, list[ReplayQuote]] = {}

        for row in cur:
            symbol = str(row[0])
            if max_ticks_per_symbol > 0 and per_symbol_kept.get(symbol, 0) >= max_ticks_per_symbol:
                if len(per_symbol_kept) >= len(target_symbols) and all(
                    per_symbol_kept.get(s, 0) >= max_ticks_per_symbol for s in target_symbols
                ):
                    break
                continue
            seen = per_symbol_seen.get(symbol, 0)
            per_symbol_seen[symbol] = seen + 1
            if stride > 1 and (seen % stride) != 0:
                continue

            ts_ns = int(row[1])
            meta = instruments.get(symbol, {})
            quote = ReplayQuote(
                contract_id=symbol,
                source_time_utc=_ns_to_utc_iso(ts_ns),
                last=str(row[2]) if row[2] is not None else None,
                day_high=str(row[3]) if row[3] is not None else None,
                day_low=str(row[4]) if row[4] is not None else None,
                bid1=str(row[5]) if row[5] is not None else None,
                ask1=str(row[6]) if row[6] is not None else None,
                tick_size=meta.get("tick_size"),
                lower_limit=str(row[7]) if row[7] is not None else meta.get("lower_limit"),
                upper_limit=str(row[8]) if row[8] is not None else meta.get("upper_limit"),
                open=str(row[9]) if row[9] is not None else None,
                volume=int(row[10]) if row[10] is not None else None,
            )
            batches_map.setdefault(ts_ns, []).append(quote)
            per_symbol_kept[symbol] = per_symbol_kept.get(symbol, 0) + 1
    finally:
        conn.close()

    ordered: list[tuple[datetime, list[ReplayQuote]]] = []
    for ts_ns in sorted(batches_map.keys()):
        dt = datetime.fromtimestamp(ts_ns / 1_000_000_000, tz=timezone.utc)
        ordered.append((dt, batches_map[ts_ns]))
    return ordered


class SQLiteReplayFeed:
    """MarketFeed adapter that drains preloaded SQLite fixture batches deterministically."""

    def __init__(self, batches: Sequence[tuple[datetime, list[ReplayQuote]]]) -> None:
        self._batches = list(batches)
        self._cursor = 0
        self.started_contracts: list[str] = []
        self.closed = False

    def start(self, contracts: Sequence[str]) -> None:
        self.started_contracts = list(contracts)

    def poll_supervision(self) -> None:
        return None

    def drain_snapshots(self) -> list[ReplayQuote]:
        if self._cursor >= len(self._batches):
            return []
        _, quotes = self._batches[self._cursor]
        self._cursor += 1
        return list(quotes)

    def peek_time(self) -> datetime | None:
        if self._cursor >= len(self._batches):
            return None
        return self._batches[self._cursor][0]

    @property
    def remaining(self) -> int:
        return max(0, len(self._batches) - self._cursor)

    def status(self) -> dict[str, Any]:
        return {"state": "CONNECTED", "remaining_batches": self.remaining}

    def close(self) -> None:
        self.closed = True
