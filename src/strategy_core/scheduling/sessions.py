"""Trading session resolution for day/night sessions and scheduled close windows."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from typing import Collection

from strategy_core.scheduling.calendar import TradingCalendar, is_night_session

_BEIJING = timezone(timedelta(hours=8))

_CFFEX_PREFIXES = frozenset({"IF", "IH", "IC", "IM", "T", "TF", "TS", "TL"})
_NIGHT_0100_PREFIXES = frozenset({"CU", "AL", "ZN", "PB", "NI", "SN", "AO", "SS", "BC"})
_NIGHT_0230_PREFIXES = frozenset({"AU", "AG", "SC"})


@dataclass(frozen=True)
class SessionWindow:
    """Active trading session boundaries for a contract."""

    trading_day: str
    session_open: str
    session_close: str
    is_opening_session: bool
    force_close_at_end: bool
    from_calendar: bool = False
    is_break: bool = False
    calendar_status: str = "DEFAULT"
    trading_day_confirmed: bool = True


def _contract_prefix(contract_id: str) -> str:
    symbol = contract_id.split(".")[-1]
    prefix = "".join(ch for ch in symbol if ch.isalpha()).upper()
    return prefix


def _normalize_holidays(holidays: Collection[str | date] | None) -> set[date]:
    result: set[date] = set()
    if not holidays:
        return result
    for item in holidays:
        if isinstance(item, date) and not isinstance(item, datetime):
            result.add(item)
        elif isinstance(item, str) and item.strip():
            result.add(date.fromisoformat(item.strip()))
    return result


def next_china_trading_day(
    from_date: date,
    *,
    holidays: Collection[str | date] | None = None,
) -> date:
    """Return the next China futures trading day strictly after ``from_date`` (skipping weekends & holidays)."""
    holiday_set = _normalize_holidays(holidays)
    candidate = from_date + timedelta(days=1)
    while candidate.weekday() >= 5 or candidate in holiday_set:
        candidate += timedelta(days=1)
    return candidate


def _format_utc_z(dt: datetime) -> str:
    utc_dt = dt.astimezone(timezone.utc)
    if utc_dt.microsecond:
        return utc_dt.strftime("%Y-%m-%dT%H:%M:%S.%fZ")
    return utc_dt.strftime("%Y-%m-%dT%H:%M:%SZ")


def resolve_session_window(
    contract_id: str,
    now: datetime | None = None,
    *,
    calendar: TradingCalendar | None = None,
    holidays: Collection[str | date] | None = None,
) -> SessionWindow:
    """Resolve current session open/close/trading_day from TradingCalendar or China futures defaults."""
    bj_now = (now or datetime.now(_BEIJING)).astimezone(_BEIJING)

    if calendar is not None:
        utc_now = bj_now.astimezone(timezone.utc)
        if hasattr(calendar, "query"):
            q = calendar.query(contract_id, _format_utc_z(utc_now))
            if q.get("complete"):
                rec = q.get("session")
                if rec is not None:
                    open_bj = datetime.fromisoformat(rec["open_utc"].replace("Z", "+00:00")).astimezone(_BEIJING)
                    close_bj = datetime.fromisoformat(rec["close_utc"].replace("Z", "+00:00")).astimezone(_BEIJING)
                    return SessionWindow(
                        trading_day=rec["trading_day"],
                        session_open=open_bj.isoformat(),
                        session_close=close_bj.isoformat(),
                        is_opening_session=bool(rec["is_opening_session"]),
                        force_close_at_end=bool(rec["force_close_at_end"]),
                        from_calendar=True,
                        is_break=False,
                        calendar_status="COMPLETE",
                        trading_day_confirmed=True,
                    )
                # Authoritative calendar covers this contract & timestamp and confirms market is closed/break.
                next_rec = q.get("next_session")
                if next_rec is not None:
                    open_bj = datetime.fromisoformat(next_rec["open_utc"].replace("Z", "+00:00")).astimezone(_BEIJING)
                    close_bj = datetime.fromisoformat(next_rec["close_utc"].replace("Z", "+00:00")).astimezone(_BEIJING)
                    return SessionWindow(
                        trading_day=next_rec["trading_day"],
                        session_open=open_bj.isoformat(),
                        session_close=close_bj.isoformat(),
                        is_opening_session=bool(next_rec["is_opening_session"]),
                        force_close_at_end=bool(next_rec["force_close_at_end"]),
                        from_calendar=True,
                        is_break=True,
                        calendar_status="COMPLETE",
                        trading_day_confirmed=False,
                    )
                return SessionWindow(
                    trading_day=bj_now.strftime("%Y-%m-%d"),
                    session_open=bj_now.isoformat(),
                    session_close=bj_now.isoformat(),
                    is_opening_session=False,
                    force_close_at_end=False,
                    from_calendar=True,
                    is_break=True,
                    calendar_status="COMPLETE",
                    trading_day_confirmed=False,
                )
            # Calendar was provided, but coverage is incomplete/unknown: NEVER fall back to heuristic open trading.
            unknown_reason = str((q.get("reasons") or ["CALENDAR_COVERAGE_UNKNOWN"])[0])
            return SessionWindow(
                trading_day=bj_now.strftime("%Y-%m-%d"),
                session_open=bj_now.isoformat(),
                session_close=bj_now.isoformat(),
                is_opening_session=False,
                force_close_at_end=False,
                from_calendar=True,
                is_break=True,
                calendar_status=unknown_reason,
                trading_day_confirmed=False,
            )
        elif hasattr(calendar, "session_for"):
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
                    from_calendar=True,
                    is_break=False,
                )

    holiday_set = _normalize_holidays(holidays)
    day_str = bj_now.strftime("%Y-%m-%d")
    prefix = _contract_prefix(contract_id)
    exchange = contract_id.split(".")[0].upper() if "." in contract_id else ""

    if is_night_session(bj_now) and exchange != "CFFEX" and prefix not in _CFFEX_PREFIXES:
        # Night session: 21:00 -> 23:00 (or 01:00 / 02:30 next physical calendar day).
        # Trading day belongs to the next trading day (e.g. Friday night -> Monday / post-holiday).
        base_date = bj_now.date() if bj_now.hour >= 18 else (bj_now.date() - timedelta(days=1))
        next_phys_date = base_date + timedelta(days=1)
        trading_day = next_china_trading_day(base_date, holidays=holiday_set).isoformat()
        open_dt = datetime(base_date.year, base_date.month, base_date.day, 21, 0, tzinfo=_BEIJING)
        if prefix in _NIGHT_0230_PREFIXES:
            close_dt = datetime(next_phys_date.year, next_phys_date.month, next_phys_date.day, 2, 30, tzinfo=_BEIJING)
        elif prefix in _NIGHT_0100_PREFIXES:
            close_dt = datetime(next_phys_date.year, next_phys_date.month, next_phys_date.day, 1, 0, tzinfo=_BEIJING)
        else:
            close_dt = datetime(base_date.year, base_date.month, base_date.day, 23, 0, tzinfo=_BEIJING)
        is_holiday_or_weekend_open = base_date.weekday() >= 5 or base_date in holiday_set
        return SessionWindow(
            trading_day=trading_day,
            session_open=open_dt.isoformat(),
            session_close=close_dt.isoformat(),
            is_opening_session=True,
            force_close_at_end=True,
            from_calendar=False,
            is_break=is_holiday_or_weekend_open,
            calendar_status="DEFAULT",
            trading_day_confirmed=not is_holiday_or_weekend_open,
        )

    is_cffex = exchange == "CFFEX" or prefix in _CFFEX_PREFIXES
    open_hour, open_minute = (9, 30) if is_cffex else (9, 0)
    open_dt = datetime(bj_now.year, bj_now.month, bj_now.day, open_hour, open_minute, tzinfo=_BEIJING)
    close_dt = datetime(bj_now.year, bj_now.month, bj_now.day, 15, 0, tzinfo=_BEIJING)
    is_non_trading_day = bj_now.date().weekday() >= 5 or bj_now.date() in holiday_set
    effective_day = (
        next_china_trading_day(bj_now.date(), holidays=holiday_set).isoformat() if is_non_trading_day else day_str
    )
    return SessionWindow(
        trading_day=effective_day,
        session_open=open_dt.isoformat(),
        session_close=close_dt.isoformat(),
        is_opening_session=True,
        force_close_at_end=True,
        from_calendar=False,
        is_break=is_non_trading_day,
        calendar_status="DEFAULT",
        trading_day_confirmed=not is_non_trading_day,
    )


def is_in_trading_break(contract_id: str, now: datetime | None = None) -> bool:
    """Return True when Beijing wall time is strictly inside an intraday break (e.g. 10:15-10:30, 11:30-13:30)."""
    bj_now = (now or datetime.now(_BEIJING)).astimezone(_BEIJING)
    hms = (bj_now.hour, bj_now.minute, bj_now.second)
    prefix = _contract_prefix(contract_id)
    exchange = contract_id.split(".")[0].upper() if "." in contract_id else ""
    is_cffex = exchange == "CFFEX" or prefix in _CFFEX_PREFIXES

    if is_cffex:
        # CFFEX lunch break: 11:30:01 - 12:59:59 (preserve 09:25-09:30 auction and 11:30:00 tick)
        return (11, 30, 0) < hms < (13, 0, 0) or (15, 0, 0) < hms or hms < (9, 25, 0)

    # Commodity intraday breaks: 10:15:01-10:29:59, 11:30:01-13:29:59, 15:00:01-20:54:59
    if (10, 15, 0) < hms < (10, 30, 0):
        return True
    if (11, 30, 0) < hms < (13, 30, 0):
        return True
    if (15, 0, 0) < hms < (20, 55, 0):
        return True
    # Early morning post-night-close gap before 08:55 pre-open auction
    if hms < (8, 55, 0):
        if prefix in _NIGHT_0230_PREFIXES:
            return hms > (2, 30, 0)
        if prefix in _NIGHT_0100_PREFIXES:
            return hms > (1, 0, 0)
        return True
    # Late evening after 23:00:00 for non-extended night products
    if hms > (23, 0, 0) and prefix not in _NIGHT_0230_PREFIXES and prefix not in _NIGHT_0100_PREFIXES:
        return True
    # GFEX has no night session
    if exchange == "GFEX" and hms >= (20, 55, 0):
        return True
    return False


def trading_session_segment(contract_id: str, now: datetime | None = None) -> str:
    """Identify the continuous intraday/night trading sub-segment for cross-break detection."""
    bj_now = (now or datetime.now(_BEIJING)).astimezone(_BEIJING)
    if is_in_trading_break(contract_id, bj_now):
        return "BREAK"
    hms = (bj_now.hour, bj_now.minute, bj_now.second)
    prefix = _contract_prefix(contract_id)
    exchange = contract_id.split(".")[0].upper() if "." in contract_id else ""
    is_cffex = exchange == "CFFEX" or prefix in _CFFEX_PREFIXES
    if is_cffex:
        return "DAY_AM" if hms <= (11, 30, 0) else "DAY_PM"
    if hms >= (20, 55, 0) or hms < (3, 0, 0):
        return "NIGHT"
    if hms <= (10, 15, 0):
        return "DAY_1"
    if hms <= (11, 30, 0):
        return "DAY_2"
    return "DAY_3"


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
