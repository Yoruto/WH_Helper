"""Normalized immutable market-quote contract and read-only CTP feed config.

Zero Qt or trading SDK dependencies.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation
import math
import re
from typing import Any, Mapping


MARKET_QUOTE_SCHEMA = "MARKET_QUOTE/1"
CTP_SENTINEL_THRESHOLD = 1e100
_BEIJING_TZ = timezone(timedelta(hours=8))
_CTP_DATE_RE = re.compile(r"^(\d{4})(\d{2})(\d{2})$")
_CTP_TIME_RE = re.compile(r"^(\d{2}):(\d{2}):(\d{2})$")


def _prev_china_trading_day(from_date: date, holidays: set[date] | None = None) -> date:
    """Return the previous China futures trading day strictly before ``from_date``."""
    candidate = from_date - timedelta(days=1)
    while candidate.weekday() >= 5 or (holidays and candidate in holidays):
        candidate -= timedelta(days=1)
    return candidate


def derive_ctp_source_time_utc(
    action_day: str,
    trading_day: str,
    update_time: str,
    update_ms: int | None,
    *,
    holidays: set[date] | None = None,
) -> str | None:
    """Derive canonical UTC 'Z' strictly from CTP date/time fields (never using host wall clock).

    When ``ActionDay`` is omitted:
    - Day session (08:00-15:59) uses ``TradingDay`` directly.
    - Night session (18:00-23:59) uses the previous trading day relative to ``TradingDay``.
    - Post-midnight night close (00:00-07:59) uses ``prev_trading_day + 1 calendar day``
      (so Saturday 01:00 maps to Saturday for Monday's ``TradingDay``).
    """
    tm = _CTP_TIME_RE.match((update_time or "").strip())
    if not tm:
        return None
    hour, minute, second = int(tm.group(1)), int(tm.group(2)), int(tm.group(3))
    if not (0 <= hour <= 23 and 0 <= minute <= 59 and 0 <= second <= 59):
        return None
    ms = 0 if update_ms is None else int(update_ms)
    if not (0 <= ms <= 999):
        ms = 0

    clean_action = (action_day or "").strip()
    clean_trading = (trading_day or "").strip()
    date_str = clean_action if _CTP_DATE_RE.match(clean_action) else ""
    if date_str and _CTP_DATE_RE.match(clean_trading) and date_str == clean_trading:
        if hour >= 18:
            # Standard CTP/DCE night-session quirk: 18:00-23:59 cannot share the next TradingDay's wall date.
            date_str = ""
        elif hour < 8:
            try:
                td = date(int(clean_trading[:4]), int(clean_trading[4:6]), int(clean_trading[6:8]))
                prev_td = _prev_china_trading_day(td, holidays=holidays)
                if (prev_td + timedelta(days=1)) < td:
                    # Post-midnight Friday/pre-holiday night close (e.g. Saturday 01:00 vs Monday TradingDay).
                    date_str = ""
            except ValueError:
                return None
    if not date_str and _CTP_DATE_RE.match(clean_trading):
        if 8 <= hour < 16:
            date_str = clean_trading
        elif hour >= 18 or hour < 8:
            try:
                td = date(int(clean_trading[:4]), int(clean_trading[4:6]), int(clean_trading[6:8]))
                prev_td = _prev_china_trading_day(td, holidays=holidays)
                inferred = prev_td if hour >= 18 else (prev_td + timedelta(days=1))
                date_str = inferred.strftime("%Y%m%d")
            except ValueError:
                return None
    dm = _CTP_DATE_RE.match(date_str)
    if not dm:
        return None
    try:
        dt_bj = datetime(
            int(dm.group(1)),
            int(dm.group(2)),
            int(dm.group(3)),
            hour,
            minute,
            second,
            ms * 1000,
            tzinfo=_BEIJING_TZ,
        )
    except ValueError:
        return None
    return dt_bj.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")


_derive_ctp_source_time_utc = derive_ctp_source_time_utc


def clean_decimal_price(value: Any, *, allow_zero: bool = False) -> str | None:
    """Normalize a numeric/string price, filtering NaN/Inf/CTP DBL_MAX sentinels."""
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, float):
        if not math.isfinite(value) or abs(value) >= CTP_SENTINEL_THRESHOLD:
            return None
    try:
        dec = Decimal(str(value).strip())
    except (InvalidOperation, AttributeError, ValueError):
        return None
    if not dec.is_finite() or abs(dec) >= Decimal("1e100"):
        return None
    if allow_zero:
        if dec < 0:
            return None
    elif dec <= 0:
        return None
    text = format(dec.normalize(), "f")
    return "0" if text in {"-0", "-0.0"} else text


def normalize_utc_z(value: Any) -> str | None:
    """Normalize an ISO-8601 timestamp with offset to canonical UTC ending in 'Z'."""
    if not isinstance(value, str):
        return None
    text = value.strip()
    if not text:
        return None
    try:
        dt = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return None
    if dt.tzinfo is None:
        return None
    return dt.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")


def clean_nonneg_int(value: Any) -> int | None:
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, float):
        if not math.isfinite(value) or abs(value) >= CTP_SENTINEL_THRESHOLD:
            return None
        if value != int(value):
            return None
        value = int(value)
    if not isinstance(value, int):
        try:
            value = int(str(value).strip())
        except (TypeError, ValueError):
            return None
    return value if value >= 0 else None


@dataclass(frozen=True)
class CtpFeedConfig:
    """Optional read-only CTP MdApi configuration (never configures TraderApi)."""

    enabled: bool = False
    front_profile_id: str | None = None
    front_url: str | None = None
    broker_id: str | None = None
    credential_reference: str | None = None
    isolation_mode: str = "SUBPROCESS"
    reconnect_backoff_seconds: tuple[int, ...] = (1, 2, 5, 10, 30)
    max_queue_size: int = 512


@dataclass(frozen=True)
class MarketQuoteSnapshot:
    """Immutable internal snapshot (MARKET_QUOTE/1) from one market data source.

    Timestamp semantics:
    - ``source_time_raw`` / ``source_time_utc``: exchange/market timestamp carried by the quote.
    - ``received_mono_ns``: monotonic host timestamp when the program first observed this quote.
    - ``owner_consumed_mono_ns``: monotonic host timestamp when the Owner loop consumed it.
    """

    contract_id: str
    source: str  # e.g. 'CTP'
    source_instance: str
    source_epoch: int
    recv_seq: int
    trading_day: str | None
    session_id: str | None
    source_time_raw: str | None
    source_time_utc: str | None
    source_precision_ns: int | None
    received_mono_ns: int
    received_utc_ns: int | None
    last: str | None
    day_high: str | None
    day_low: str | None
    bid1: str | None
    ask1: str | None
    tick_size: str | None
    lower_limit: str | None
    upper_limit: str | None
    bid_volume1: int | None = None
    ask_volume1: int | None = None
    volume: int | None = None
    turnover: str | None = None
    open_interest: int | None = None
    open: str | None = None
    candle_id: str | None = None
    native_candle_ns: str | None = None
    quality: str = "VALID"
    reject_reason: str | None = None
    meta_revision: str | None = None
    owner_consumed_mono_ns: int | None = None

    def to_summary_dict(self) -> dict[str, Any]:
        return {
            "schema_version": MARKET_QUOTE_SCHEMA,
            "contract_id": self.contract_id,
            "source": self.source,
            "source_instance": self.source_instance,
            "source_epoch": self.source_epoch,
            "recv_seq": self.recv_seq,
            "trading_day": self.trading_day,
            "session_id": self.session_id,
            "source_time_raw": self.source_time_raw,
            "source_time_utc": self.source_time_utc,
            "received_mono_ns": self.received_mono_ns,
            "owner_consumed_mono_ns": self.owner_consumed_mono_ns,
            "last": self.last,
            "bid1": self.bid1,
            "ask1": self.ask1,
            "volume": self.volume,
            "quality": self.quality,
            "reject_reason": self.reject_reason,
        }


def normalize_ctp_depth(
    raw: Mapping[str, Any],
    *,
    contract_id: str,
    source_epoch: int,
    recv_seq: int,
    received_mono_ns: int,
    received_utc_ns: int | None = None,
    owner_consumed_mono_ns: int | None = None,
    tick_size: str | None = None,
    trading_day: str | None = None,
    session_id: str | None = None,
    source_time_utc: str | None = None,
    source_instance: str = "ctp-md",
    meta_revision: str | None = None,
) -> MarketQuoteSnapshot:
    """Normalize a copied CTP DepthMarketData payload with strict sentinel filtering.

    Never fabricates missing fields from another source or local wall dates.
    """
    action_day = str(raw.get("ActionDay") or "").strip()
    raw_trading_day = str(raw.get("TradingDay") or "").strip()
    update_time = str(raw.get("UpdateTime") or "").strip()
    update_ms = clean_nonneg_int(raw.get("UpdateMillisec"))
    source_time_raw = (
        f"{action_day}|{raw_trading_day}|{update_time}.{update_ms:03d}"
        if update_time and update_ms is not None
        else f"{action_day}|{raw_trading_day}|{update_time}"
        if update_time
        else None
    )

    last = clean_decimal_price(raw.get("LastPrice"))
    open_price = clean_decimal_price(raw.get("OpenPrice"))
    day_high = clean_decimal_price(raw.get("HighestPrice"))
    day_low = clean_decimal_price(raw.get("LowestPrice"))
    bid1 = clean_decimal_price(raw.get("BidPrice1"))
    ask1 = clean_decimal_price(raw.get("AskPrice1"))
    lower_limit = clean_decimal_price(raw.get("LowerLimitPrice"))
    upper_limit = clean_decimal_price(raw.get("UpperLimitPrice"))

    quality = "VALID"
    reject_reason = None
    if last is None and bid1 is None and ask1 is None:
        quality = "INVALID"
        reject_reason = "CTP_NO_VALID_PRICE"
    elif not update_time:
        quality = "INVALID"
        reject_reason = "CTP_UPDATE_TIME_MISSING"
    elif lower_limit is not None and upper_limit is not None and Decimal(lower_limit) > Decimal(upper_limit):
        quality = "INVALID"
        reject_reason = "CTP_LIMITS_INVERTED"
    elif day_high is not None and day_low is not None and Decimal(day_low) > Decimal(day_high):
        quality = "INVALID"
        reject_reason = "CTP_HIGH_LOW_INVERTED"

    normalized_raw_day = (
        f"{raw_trading_day[:4]}-{raw_trading_day[4:6]}-{raw_trading_day[6:8]}"
        if len(raw_trading_day) == 8 and raw_trading_day.isdigit()
        else (raw_trading_day or None)
    )

    resolved_source_time_utc = normalize_utc_z(source_time_utc)
    if resolved_source_time_utc is None and quality == "VALID":
        resolved_source_time_utc = _derive_ctp_source_time_utc(action_day, raw_trading_day, update_time, update_ms)

    return MarketQuoteSnapshot(
        contract_id=contract_id,
        source="CTP",
        source_instance=source_instance,
        source_epoch=int(source_epoch),
        recv_seq=int(recv_seq),
        trading_day=trading_day or normalized_raw_day,
        session_id=session_id,
        source_time_raw=source_time_raw,
        source_time_utc=resolved_source_time_utc,
        source_precision_ns=1_000_000 if update_ms is not None else 1_000_000_000,
        received_mono_ns=int(received_mono_ns),
        received_utc_ns=received_utc_ns,
        last=last,
        day_high=day_high,
        day_low=day_low,
        bid1=bid1,
        ask1=ask1,
        tick_size=clean_decimal_price(tick_size),
        lower_limit=lower_limit,
        upper_limit=upper_limit,
        bid_volume1=clean_nonneg_int(raw.get("BidVolume1")),
        ask_volume1=clean_nonneg_int(raw.get("AskVolume1")),
        volume=clean_nonneg_int(raw.get("Volume")),
        turnover=clean_decimal_price(raw.get("Turnover"), allow_zero=True),
        open_interest=clean_nonneg_int(raw.get("OpenInterest")),
        open=open_price,
        candle_id=None,
        native_candle_ns=None,
        quality=quality,
        reject_reason=reject_reason,
        meta_revision=meta_revision,
        owner_consumed_mono_ns=owner_consumed_mono_ns,
    )
