"""Shared China futures instrument specs, holiday-aware expiry rules, and metadata validation.

Zero Qt or bridge dependencies. Provides a single source of truth usable by both
``strategy_core`` and ``workbench`` without reverse layering dependencies.
"""

from __future__ import annotations

import calendar
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation
import re
from types import MappingProxyType
from typing import Any, Mapping

CHINA_TIME = timezone(timedelta(hours=8))

# Standard exchange tick_size and contract multiplier defaults: (tick_size, multiplier)
PRODUCT_SPECS: MappingProxyType[str, tuple[str, str]] = MappingProxyType(
    {
        # SHFE
        "SHFE.cu": ("10", "5"),
        "SHFE.al": ("5", "5"),
        "SHFE.zn": ("5", "5"),
        "SHFE.pb": ("5", "5"),
        "SHFE.ni": ("10", "1"),
        "SHFE.sn": ("10", "1"),
        "SHFE.au": ("0.02", "1000"),
        "SHFE.ag": ("1", "15"),
        "SHFE.rb": ("1", "10"),
        "SHFE.hc": ("1", "10"),
        "SHFE.bu": ("1", "10"),
        "SHFE.fu": ("1", "10"),
        "SHFE.ru": ("5", "10"),
        "SHFE.sp": ("2", "10"),
        "SHFE.ss": ("5", "5"),
        "SHFE.ao": ("1", "20"),
        "SHFE.br": ("5", "5"),
        "SHFE.wr": ("1", "10"),
        # DCE
        "DCE.a": ("1", "10"),
        "DCE.b": ("1", "10"),
        "DCE.m": ("1", "10"),
        "DCE.y": ("2", "10"),
        "DCE.p": ("2", "10"),
        "DCE.c": ("1", "10"),
        "DCE.cs": ("1", "10"),
        "DCE.jd": ("1", "10"),
        "DCE.lh": ("5", "16"),
        "DCE.l": ("1", "5"),
        "DCE.v": ("1", "5"),
        "DCE.pp": ("1", "5"),
        "DCE.eg": ("1", "10"),
        "DCE.eb": ("1", "5"),
        "DCE.pg": ("1", "20"),
        "DCE.j": ("0.5", "100"),
        "DCE.jm": ("0.5", "60"),
        "DCE.i": ("0.5", "100"),
        "DCE.lg": ("0.5", "90"),
        "DCE.rr": ("1", "10"),
        # CZCE
        "CZCE.TA": ("2", "5"),
        "CZCE.OI": ("1", "10"),
        "CZCE.SR": ("1", "10"),
        "CZCE.CF": ("5", "5"),
        "CZCE.CY": ("5", "5"),
        "CZCE.MA": ("1", "10"),
        "CZCE.FG": ("1", "20"),
        "CZCE.SA": ("1", "20"),
        "CZCE.ZC": ("0.2", "100"),
        "CZCE.RM": ("1", "10"),
        "CZCE.AP": ("1", "10"),
        "CZCE.CJ": ("5", "5"),
        "CZCE.PK": ("2", "5"),
        "CZCE.SF": ("2", "5"),
        "CZCE.SM": ("2", "5"),
        "CZCE.UR": ("1", "20"),
        "CZCE.PF": ("2", "5"),
        "CZCE.SH": ("1", "30"),
        "CZCE.PX": ("2", "5"),
        "CZCE.PR": ("2", "15"),
        # CFFEX
        "CFFEX.IF": ("0.2", "300"),
        "CFFEX.IH": ("0.2", "300"),
        "CFFEX.IC": ("0.2", "200"),
        "CFFEX.IM": ("0.2", "200"),
        "CFFEX.T": ("0.005", "10000"),
        "CFFEX.TF": ("0.005", "10000"),
        "CFFEX.TS": ("0.002", "20000"),
        "CFFEX.TL": ("0.01", "10000"),
        # INE
        "INE.sc": ("0.1", "1000"),
        "INE.nr": ("5", "10"),
        "INE.lu": ("1", "10"),
        "INE.bc": ("10", "5"),
        "INE.ec": ("0.1", "50"),
        # GFEX
        "GFEX.si": ("5", "5"),
        "GFEX.lc": ("20", "1"),
        "GFEX.ps": ("5", "3"),
    }
)

# Verified official China futures market weekday closures (Saturdays/Sundays are always closed).
CHINA_FUTURES_HOLIDAYS_BY_YEAR: MappingProxyType[int, frozenset[date]] = MappingProxyType(
    {
        2026: frozenset(
            {
                date(2026, 1, 1),
                date(2026, 1, 2),
                date(2026, 2, 16),
                date(2026, 2, 17),
                date(2026, 2, 18),
                date(2026, 2, 19),
                date(2026, 2, 20),
                date(2026, 2, 23),
                date(2026, 4, 6),
                date(2026, 5, 1),
                date(2026, 5, 4),
                date(2026, 5, 5),
                date(2026, 6, 19),
                date(2026, 9, 25),
                date(2026, 10, 1),
                date(2026, 10, 2),
                date(2026, 10, 5),
                date(2026, 10, 6),
                date(2026, 10, 7),
            }
        ),
        2027: frozenset(
            {
                date(2027, 1, 1),
                date(2027, 2, 5),
                date(2027, 2, 8),
                date(2027, 2, 9),
                date(2027, 2, 10),
                date(2027, 2, 11),
                date(2027, 2, 12),
                date(2027, 4, 5),
                date(2027, 5, 3),
                date(2027, 5, 4),
                date(2027, 5, 5),
                date(2027, 6, 9),
                date(2027, 9, 15),
                date(2027, 10, 1),
                date(2027, 10, 4),
                date(2027, 10, 5),
                date(2027, 10, 6),
                date(2027, 10, 7),
            }
        ),
    }
)

_QUALIFIED_CONTRACT_RE = re.compile(r"([A-Za-z]{2,8})\.([A-Za-z]{1,16})([0-9]{3,4})\Z")
_UNQUALIFIED_CONTRACT_RE = re.compile(r"([A-Za-z]{1,16})([0-9]{3,4})\Z")
_UNIQUE_PRODUCT_TO_EXCHANGE: MappingProxyType[str, tuple[str, str]] = MappingProxyType(
    {
        key.split(".", 1)[1].lower(): (key.split(".", 1)[0], key.split(".", 1)[1])
        for key in PRODUCT_SPECS
        if sum(1 for other in PRODUCT_SPECS if other.split(".", 1)[1].lower() == key.split(".", 1)[1].lower()) == 1
    }
)
_SUPPORTED_EXCHANGES = frozenset({"CFFEX", "SHFE", "DCE", "CZCE", "INE", "GFEX"})
_UPPER_EXCHANGES = frozenset({"CFFEX", "CZCE"})
_CFFEX_INDEX_PRODUCTS = frozenset({"IF", "IH", "IC", "IM"})
_CFFEX_BOND_PRODUCTS = frozenset({"T", "TF", "TS", "TL"})
_PREV_MONTH_LAST_TRADING_DAY_PRODUCTS = frozenset({"SHFE.fu", "INE.sc", "INE.lu"})


def qualify_contract_id(raw_code: str) -> str:
    """Infer ``EXCHANGE.productYYMM`` for an unambiguous bare futures contract code (e.g. ``y2705 -> DCE.y2705``)."""
    text = str(raw_code or "").strip()
    if not text or "." in text:
        return text
    m = _UNQUALIFIED_CONTRACT_RE.fullmatch(text)
    if m is None:
        return text
    raw_prod, digits = m.group(1), m.group(2)
    resolved = _UNIQUE_PRODUCT_TO_EXCHANGE.get(raw_prod.lower())
    if resolved is None:
        return text
    exchange, canonical_product = resolved
    return f"{exchange}.{canonical_product}{digits}"


def validate_iso_expiry_date(raw: Any) -> str | None:
    """Validate an exact ``YYYY-MM-DD`` expiry date string, returning canonical text or None."""
    if not isinstance(raw, str):
        return None
    text = raw.strip()
    if not text:
        return None
    try:
        parsed = date.fromisoformat(text)
    except ValueError:
        return None
    return text if parsed.isoformat() == text else None


def _infer_czce_year(y_digit: int, reference: date) -> int:
    base = (reference.year // 10) * 10 + y_digit
    candidates = (base - 10, base, base + 10)
    return min(candidates, key=lambda candidate: (abs(candidate - reference.year), candidate < reference.year))


def parse_contract_identity(
    contract_id: str,
    *,
    today: date | None = None,
) -> tuple[str, str, int, int] | None:
    """Parse ``EXCHANGE.productYYMM`` into ``(exchange, canonical_product, year, month)``."""
    if not isinstance(contract_id, str):
        return None
    m = _QUALIFIED_CONTRACT_RE.fullmatch(contract_id.strip())
    if m is None:
        return None
    exchange = m.group(1).upper()
    if exchange not in _SUPPORTED_EXCHANGES:
        return None
    raw_prod, digits = m.group(2), m.group(3)
    month = int(digits[-2:])
    if not 1 <= month <= 12:
        return None
    ref = today or datetime.now(CHINA_TIME).date()
    if exchange == "CZCE":
        if len(digits) == 3:
            year = _infer_czce_year(int(digits[0]), ref)
        elif len(digits) == 4:
            year = 2000 + int(digits[:2])
        else:
            return None
    else:
        if len(digits) != 4:
            return None
        year = 2000 + int(digits[:2])
    product = raw_prod.upper() if exchange in _UPPER_EXCHANGES else raw_prod.lower()
    return exchange, product, year, month


def _is_trading_day(day: date, holidays: frozenset[date]) -> bool:
    return day.weekday() < 5 and day not in holidays


def _month_trading_days(year: int, month: int, holidays: frozenset[date]) -> list[date]:
    days_in_month = calendar.monthrange(year, month)[1]
    return [
        date(year, month, d) for d in range(1, days_in_month + 1) if _is_trading_day(date(year, month, d), holidays)
    ]


def _next_trading_day_on_or_after(start: date, holidays: frozenset[date]) -> date:
    cur = start
    while not _is_trading_day(cur, holidays):
        cur += timedelta(days=1)
    return cur


def _nth_weekday(year: int, month: int, weekday: int, nth: int) -> date:
    first_wd, _ = calendar.monthrange(year, month)
    offset = (weekday - first_wd) % 7
    day = 1 + offset + (nth - 1) * 7
    return date(year, month, day)


def _last_weekday(year: int, month: int, weekday: int) -> date:
    days_in_month = calendar.monthrange(year, month)[1]
    last_day = date(year, month, days_in_month)
    back = (last_day.weekday() - weekday) % 7
    return last_day - timedelta(days=back)


def estimate_contract_expiry_date(
    contract_id: str,
    *,
    today: date | None = None,
    holidays: frozenset[date] | None = None,
) -> tuple[str | None, str]:
    """Resolve contract last trading day from exchange rules and verified China futures holidays.

    Returns ``(iso_date, source_kind)`` where ``source_kind`` is one of:
    - ``EXCHANGE_RULE_WITH_HOLIDAYS``: computed with verified exchange holiday table for the target year
    - ``EXCHANGE_RULE_WEEKDAYS_ONLY``: target year lacks explicit holiday table (weekday-only fallback)
    - ``UNKNOWN``: unrecognized contract code or exchange rule
    """
    parsed = parse_contract_identity(contract_id, today=today)
    if parsed is None:
        return None, "UNKNOWN"
    exchange, product, year, month = parsed
    product_key = f"{exchange}.{product}"

    target_year = year - 1 if (product_key in _PREV_MONTH_LAST_TRADING_DAY_PRODUCTS and month == 1) else year
    if holidays is not None:
        eff_holidays = holidays
        source = "EXCHANGE_RULE_WITH_HOLIDAYS"
    elif target_year in CHINA_FUTURES_HOLIDAYS_BY_YEAR:
        eff_holidays = CHINA_FUTURES_HOLIDAYS_BY_YEAR[target_year]
        source = "EXCHANGE_RULE_WITH_HOLIDAYS"
    else:
        eff_holidays = frozenset()
        source = "EXCHANGE_RULE_WEEKDAYS_ONLY"

    result_day: date | None = None
    if product_key in _PREV_MONTH_LAST_TRADING_DAY_PRODUCTS:
        prev_year, prev_month = (year - 1, 12) if month == 1 else (year, month - 1)
        tdays = _month_trading_days(prev_year, prev_month, eff_holidays)
        result_day = tdays[-1] if tdays else None
    elif exchange == "CFFEX":
        if product in _CFFEX_INDEX_PRODUCTS:
            result_day = _next_trading_day_on_or_after(_nth_weekday(year, month, 4, 3), eff_holidays)
        elif product in _CFFEX_BOND_PRODUCTS:
            result_day = _next_trading_day_on_or_after(_nth_weekday(year, month, 4, 2), eff_holidays)
    elif exchange == "SHFE":
        result_day = _next_trading_day_on_or_after(date(year, month, 15), eff_holidays)
    elif exchange == "INE":
        if product == "ec":
            result_day = _next_trading_day_on_or_after(_last_weekday(year, month, 0), eff_holidays)
        else:
            result_day = _next_trading_day_on_or_after(date(year, month, 15), eff_holidays)
    elif exchange == "DCE":
        tdays = _month_trading_days(year, month, eff_holidays)
        if product == "jd":
            result_day = tdays[-4] if len(tdays) >= 4 else (tdays[0] if tdays else None)
        else:
            result_day = tdays[9] if len(tdays) >= 10 else (tdays[-1] if tdays else None)
    elif exchange in {"CZCE", "GFEX"}:
        tdays = _month_trading_days(year, month, eff_holidays)
        result_day = tdays[9] if len(tdays) >= 10 else (tdays[-1] if tdays else None)

    if result_day is None:
        return None, "UNKNOWN"
    return result_day.isoformat(), source


def _dec_equal(a: Any, b: Any) -> bool:
    try:
        return Decimal(str(a).strip()) == Decimal(str(b).strip())
    except (InvalidOperation, ValueError, AttributeError):
        return False


# Verified exchange minimum opening order volumes (lots).
MIN_OPEN_VOLUME: MappingProxyType[str, int] = MappingProxyType(
    {
        "GFEX.ps": 5,
        # Verified per GFEX announcement [2026] No. 53 (effective 2026-09-22):
        # LC2610-LC2709 minimum opening order volume is 2 lots (close remains 1).
        "GFEX.lc": 2,
    }
)

_MIN_OPEN_REJECT_KEYWORDS: tuple[str, ...] = (
    "委托数量超过允许委托下限",
    "最小开仓",
    "最低开仓",
    "最小委托数量",
    "最小下单",
    "低于最小",
    "小于最小",
    "超过允许委托下限",
)
_MIN_OPEN_EXPLICIT_QTY_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"(?:最小|最低)(?:开仓|下单|委托)(?:下单)?(?:数量|手数)\D{0,6}(\d+)"),
    re.compile(r"不得(?:小于|低于)\s*(\d+)\s*手"),
    re.compile(r"允许委托下限\D{0,4}(\d+)"),
)


def parse_min_open_volume_reject(reason: str | None) -> tuple[bool, int | None]:
    """Classify a broker reject message as a minimum-opening-volume rejection.

    Returns ``(is_min_open_reject, explicit_min_lots)`` where ``explicit_min_lots``
    is extracted only when the reject text states an explicit integer >= 2.
    """
    text = str(reason or "").strip()
    if not text:
        return False, None
    for pattern in _MIN_OPEN_EXPLICIT_QTY_PATTERNS:
        match = pattern.search(text)
        if match is not None:
            qty = int(match.group(1))
            if qty >= 2:
                return True, qty
            return True, None
    if any(keyword in text for keyword in _MIN_OPEN_REJECT_KEYWORDS):
        return True, None
    return False, None


def get_min_open_volume(contract_id: str | None) -> int:
    """Return verified exchange minimum opening order volume in lots (default 1)."""
    if not isinstance(contract_id, str):
        return 1
    cid = contract_id.strip()
    if not cid:
        return 1
    parsed = parse_contract_identity(cid)
    if parsed is None:
        return 1
    exchange, product, _year, _month = parsed
    return int(MIN_OPEN_VOLUME.get(f"{exchange}.{product}", 1))


def validate_symbol_min_open_volume(spec: Mapping[str, Any]) -> dict[str, Any] | None:
    """Return a non-mutating warning dict when configured positive fixed order_volume is below exchange minimum."""
    cid = str(spec.get("contract_id") or spec.get("ctp_code") or "").strip()
    if not cid:
        return None
    raw_vol = spec.get("order_volume")
    if raw_vol is None or raw_vol == "":
        return None
    try:
        vol = int(raw_vol)
    except (TypeError, ValueError):
        return None
    if vol <= 0:
        return None
    parsed = parse_contract_identity(cid)
    if parsed is None:
        return None
    exchange, product, _year, _month = parsed
    product_key = f"{exchange}.{product}"
    min_open = MIN_OPEN_VOLUME.get(product_key)
    if min_open is None or vol >= min_open:
        return None
    return {
        "contract_id": cid,
        "product_key": product_key,
        "configured": vol,
        "min_open_volume": min_open,
    }


def validate_symbol_metadata(spec: Mapping[str, Any]) -> list[dict[str, Any]]:
    """Validate configured tick_size/multiplier against standard exchange specs without mutating config."""
    cid = str(spec.get("contract_id") or spec.get("ctp_code") or "").strip()
    if not cid:
        return []
    parsed = parse_contract_identity(cid)
    if parsed is None:
        return []
    exchange, product, _year, _month = parsed
    product_key = f"{exchange}.{product}"
    expected = PRODUCT_SPECS.get(product_key)
    if expected is None:
        return []
    exp_tick, exp_mult = expected
    mismatches: list[dict[str, Any]] = []
    cfg_tick = spec.get("tick_size")
    if cfg_tick is not None and str(cfg_tick).strip() and not _dec_equal(cfg_tick, exp_tick):
        mismatches.append(
            {
                "contract_id": cid,
                "field": "tick_size",
                "configured": str(cfg_tick),
                "expected": exp_tick,
                "product_key": product_key,
            }
        )
    cfg_mult = spec.get("multiplier")
    if cfg_mult is not None and str(cfg_mult).strip() and not _dec_equal(cfg_mult, exp_mult):
        mismatches.append(
            {
                "contract_id": cid,
                "field": "multiplier",
                "configured": str(cfg_mult),
                "expected": exp_mult,
                "product_key": product_key,
            }
        )
    return mismatches
