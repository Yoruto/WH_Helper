"""Atomic JSON state persistence for Strategy Core."""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any


def default_symbol_state() -> dict[str, Any]:
    """Return a clean initial per-contract DSV strategy state."""
    return {
        "trading_day": None,
        "position": None,
        "last_signal_bar": None,
        "last_order_ms": None,
        "last_order_direction": None,
        "target_count": 0,
        "net_loss": "0",
        "day_stop": False,
        "day_stop_reason": None,
        "last_stop": None,
        "stop_streak": 0,
        "month_stop": None,
        "stop_days": [],
        "continuation_attempted": False,
        "continuation_stopped": False,
        "night_reference": None,
        "night_had_open_fill": False,
        "expiry_days_checked": None,
        "opening_observation_start": None,
        "open_half_reached": False,
        "need_hyst": False,
        "hyst_armed": False,
        "pending_order": None,
        "fills": [],
        "fill_seq": 0,
        "daily_orders_date": None,
        "daily_orders_count": 0,
        "position_cycle_id": None,
    }


class StateStore:
    """Persist per-contract DSV strategy and pending-order state safely on disk."""

    def __init__(self, path: str | Path) -> None:
        self.path = Path(path)

    def load(self) -> dict[str, dict[str, Any]]:
        if not self.path.exists():
            return {}
        raw = json.loads(self.path.read_text(encoding="utf-8-sig"))
        if not isinstance(raw, dict):
            return {}
        return {
            str(k): (default_symbol_state() | v)
            for k, v in raw.items()
            if isinstance(v, dict)
        }

    def save(self, state_by_symbol: dict[str, dict[str, Any]]) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(f".tmp.{os.getpid()}")
        tmp.write_text(
            json.dumps(state_by_symbol, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
        tmp.replace(self.path)
