"""Unified market feed protocol consumed by Strategy Core."""

from __future__ import annotations

from typing import Any, Protocol, Sequence, runtime_checkable


@runtime_checkable
class MarketQuote(Protocol):
    """Minimal market quote snapshot fields required by Strategy Core."""

    @property
    def contract_id(self) -> str: ...

    @property
    def source_time_utc(self) -> str | None: ...

    @property
    def last(self) -> str | None: ...

    @property
    def day_high(self) -> str | None: ...

    @property
    def day_low(self) -> str | None: ...

    @property
    def bid1(self) -> str | None: ...

    @property
    def ask1(self) -> str | None: ...

    @property
    def tick_size(self) -> str | None: ...

    @property
    def lower_limit(self) -> str | None: ...

    @property
    def upper_limit(self) -> str | None: ...


@runtime_checkable
class MarketFeed(Protocol):
    """Minimal market data feed lifecycle interface."""

    def start(self, contracts: Sequence[str]) -> None: ...

    def poll_supervision(self) -> None: ...

    def drain_snapshots(self) -> list[Any]: ...

    def status(self) -> dict[str, Any]: ...

    def close(self) -> None: ...
