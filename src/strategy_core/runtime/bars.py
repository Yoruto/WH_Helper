"""1-minute OHLC bar aggregation in Beijing time."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime


@dataclass
class Bar1m:
    minute_key: str
    open: float
    high: float
    low: float
    close: float
    closed: bool = False


class BarAggregator:
    """Aggregate live quotes into 1-minute OHLC bars in Beijing time."""

    def __init__(self) -> None:
        self.current: Bar1m | None = None
        self.completed: list[Bar1m] = []

    def update(self, price: float, moment_bj: datetime) -> Bar1m | None:
        key = moment_bj.strftime("%Y-%m-%d %H:%M")
        finished: Bar1m | None = None
        if self.current is None:
            self.current = Bar1m(key, price, price, price, price)
            return None
        if key != self.current.minute_key:
            self.current.closed = True
            finished = self.current
            self.completed.append(finished)
            if len(self.completed) > 120:
                self.completed = self.completed[-120:]
            self.current = Bar1m(key, price, price, price, price)
            return finished
        self.current.high = max(self.current.high, price)
        self.current.low = min(self.current.low, price)
        self.current.close = price
        return None
