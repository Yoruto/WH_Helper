"""Trading calendar and session windows."""

from strategy_core.scheduling.calendar import TradingCalendar, is_night_session
from strategy_core.scheduling.calendar_loader import invalid_calendar_sentinel, load_trading_calendar
from strategy_core.scheduling.sessions import (
    SessionWindow,
    in_scheduled_close_window,
    is_in_trading_break,
    next_china_trading_day,
    resolve_session_window,
)

__all__ = [
    "SessionWindow",
    "TradingCalendar",
    "in_scheduled_close_window",
    "invalid_calendar_sentinel",
    "is_in_trading_break",
    "is_night_session",
    "load_trading_calendar",
    "next_china_trading_day",
    "resolve_session_window",
]
