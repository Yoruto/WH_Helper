"""Trading session resolution for day/night sessions and scheduled close windows."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta, timezone

from strategy_core.scheduling.calendar import TradingCalendar, is_night_session

_BEIJING = timezone(timedelta(hours=8))

_CFFEX_PREFIXES = frozenset({"IF", "IH", "IC", "IM", "T", "TF", "TS", "TL"})


@dataclass(frozen=True)
class SessionWindow:
    """Active trading session boundaries for a contract."""

    trading_day: str
    session_open: str
    session_close: str
    is_opening_session: bool
    force_close_at_end: bool


def _contract_prefix(contract_id: str) -> str:
    symbol = contract_id.split(".")[-1]
    prefix = "".join(ch for ch in symbol if ch.isalpha()).upper()
    return prefix


def resolve_session_window(
    contract_id: str,
    now: datetime | None = None,
    *,
    calendar: TradingCalendar | None = None,
) -> SessionWindow:
    """Resolve current session open/close/trading_day from TradingCalendar or China futures defaults."""
    bj_now = (now or datetime.now(_BEIJING)).astimezone(_BEIJING)

    if calendar is not None:
        utc_now = bj_now.astimezone(timezone.utc)
        rec = calendar.session_for(contract_id, utc_now)
        if rec is not None:
            open_bj = datetime.fromisoformat(rec["open_utc"].replace("Z", "+00:00")).astimezone(_BEIJING)
            close_bj = datetime.fromisoformat(rec["close_utc"].replace("Z", "+00:00")).astimezone(_BEIJING)
            return SessionWindow(
                trading_day=rec["trading_day"],
                session_open=open_bj.isoformat(),
                session_close=close_bj.isoformat(),
                is_opening_session=bool(rec["is_opening_session"]),
                force_close_at_end=bool(rec["force_close_at_end"]),
            )

    day_str = bj_now.strftime("%Y-%m-%d")
    prefix = _contract_prefix(contract_id)
    exchange = contract_id.split(".")[0].upper() if "." in contract_id else ""

    if is_night_session(bj_now) and exchange != "CFFEX" and prefix not in _CFFEX_PREFIXES:
        # Night session: 21:00 -> 23:00 (or 01:00 / 02:30 next calendar day)
        base_date = bj_now.date() if bj_now.hour >= 18 else (bj_now.date() - timedelta(days=1))
        next_date = base_date + timedelta(days=1)
        trading_day = next_date.isoformat()
        open_dt = datetime(base_date.year, base_date.month, base_date.day, 21, 0, tzinfo=_BEIJING)
        close_dt = datetime(base_date.year, base_date.month, base_date.day, 23, 0, tzinfo=_BEIJING)
        return SessionWindow(
            trading_day=trading_day,
            session_open=open_dt.isoformat(),
            session_close=close_dt.isoformat(),
            is_opening_session=True,
            force_close_at_end=False,
        )

    is_cffex = exchange == "CFFEX" or prefix in _CFFEX_PREFIXES
    open_hour, open_minute = (9, 30) if is_cffex else (9, 0)
    open_dt = datetime(bj_now.year, bj_now.month, bj_now.day, open_hour, open_minute, tzinfo=_BEIJING)
    close_dt = datetime(bj_now.year, bj_now.month, bj_now.day, 15, 0, tzinfo=_BEIJING)
    return SessionWindow(
        trading_day=day_str,
        session_open=open_dt.isoformat(),
        session_close=close_dt.isoformat(),
        is_opening_session=True,
        force_close_at_end=True,
    )


def in_scheduled_close_window(
    session: SessionWindow,
    now: datetime,
    *,
    close_before_seconds: int = 20,
) -> bool:
    """Return True when inside the pre-close force-exit window."""
    if not session.force_close_at_end or close_before_seconds <= 0:
        return False
    bj_now = now.astimezone(_BEIJING)
    close_dt = datetime.fromisoformat(session.session_close).astimezone(_BEIJING)
    remaining = (close_dt - bj_now).total_seconds()
    return 0 <= remaining <= close_before_seconds
