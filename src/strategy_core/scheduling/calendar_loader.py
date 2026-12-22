"""Shared TradingCalendar loader (zero-Qt) for GUI and CLI entrypoints."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Mapping

from contracts import resolve_app_path
from strategy_core.scheduling.calendar import TradingCalendar


def invalid_calendar_sentinel() -> TradingCalendar:
    """Return an incomplete fail-closed sentinel calendar when configured calendar fails to load."""
    return TradingCalendar.from_record(
        {
            "schema_version": "TRADING_CALENDAR/1",
            "calendar_id": "configured-calendar-load-failed",
            "calendar_version": "invalid",
            "complete": False,
            "coverage_from_utc": "2000-01-01T00:00:00Z",
            "coverage_to_utc": "2000-01-02T00:00:00Z",
            "contracts": [],
        }
    )


def load_trading_calendar(
    config: Mapping[str, Any],
    config_path: Path,
    *,
    base_dir: Path | None = None,
    injected_calendar: TradingCalendar | None = None,
) -> tuple[TradingCalendar | None, str, bool]:
    """Load configured TradingCalendar with fail-closed sentinel and diagnostic summary."""
    if injected_calendar is not None:
        diag = (
            f"外部注入: {injected_calendar.calendar_id} "
            f"({injected_calendar.calendar_version}, complete={injected_calendar.is_complete})"
        )
        return injected_calendar, diag, False

    cal_file = config.get("calendar_file")
    if not cal_file:
        return None, "未配置 (使用默认中国期货时段)", False

    path = Path(str(cal_file))
    if not path.is_absolute():
        cand_cfg = (config_path.parent / path).resolve()
        cand_base = resolve_app_path(path, base=base_dir)
        path = cand_cfg if cand_cfg.exists() else cand_base
    if not path.exists():
        return invalid_calendar_sentinel(), f"加载失败: 文件不存在 ({path})", True

    try:
        record = json.loads(path.read_text(encoding="utf-8-sig"))
        cal = TradingCalendar.from_record(record)
        diag = f"已加载: {cal.calendar_id} ({cal.calendar_version}, complete={cal.is_complete})"
        return cal, diag, False
    except Exception as exc:
        return invalid_calendar_sentinel(), f"加载失败: {exc} ({path})", True
