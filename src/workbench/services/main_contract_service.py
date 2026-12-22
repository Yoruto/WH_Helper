"""Public futures quote lookup for resolving a product's current dominant (main) contract.

Pure standard library, zero Qt dependencies. Fetches read-only public quotes from Sina
Futures (`hq.sinajs.cn`) and resolves the concrete active delivery-month contract code
(e.g. ``SHFE.ag`` -> ``SHFE.ag2702``, ``CZCE.OI`` -> ``CZCE.OI705``).
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime, timedelta
import re
import threading
import time
from typing import Callable
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen

from workbench.instrument_identity import (
    CHINA_TIME,
    is_contract_expired,
    parse_contract,
    resolve_product,
)

SINA_FUTURES_QUOTE_URL = "https://hq.sinajs.cn/list="
_DEFAULT_TIMEOUT_SECONDS = 4.0
_DEFAULT_CACHE_TTL_SECONDS = 600.0
_UPCOMING_MONTHS = 13

_SINA_LINE_RE = re.compile(r'var\s+hq_str_nf_([A-Za-z0-9]+)\s*=\s*"([^"]*)";?')
_PRODUCT_KEY_RE = re.compile(r"([A-Za-z]{2,8})\.([A-Za-z]{1,16})\Z")


class MainContractLookupError(RuntimeError):
    """Raised when querying the current dominant contract from public quotes fails."""


@dataclass(frozen=True)
class _ParsedQuote:
    sina_code: str
    contract_id: str
    is_main: bool
    trade_date: str
    open_interest: float
    volume: float


def _to_float(raw: str) -> float:
    try:
        return float(raw.strip())
    except (TypeError, ValueError):
        return 0.0


def _parse_valid_trade_date(raw: str, *, reference: date) -> str | None:
    text = (raw or "").strip()
    if not text:
        return None
    try:
        parsed = date.fromisoformat(text)
    except ValueError:
        return None
    if parsed.isoformat() != text:
        return None
    # Reject implausibly far-future dates while permitting night-session next-day rollover.
    if parsed > reference + timedelta(days=2):
        return None
    return text


def _upcoming_year_months(reference: date, count: int = _UPCOMING_MONTHS) -> list[tuple[int, int]]:
    items: list[tuple[int, int]] = []
    year, month = reference.year, reference.month
    for _ in range(count):
        items.append((year, month))
        month += 1
        if month > 12:
            month = 1
            year += 1
    return items


def build_sina_candidate_codes(
    exchange: str,
    product: str,
    *,
    today: date | None = None,
    months: int = _UPCOMING_MONTHS,
) -> list[str]:
    """Return Sina ``nf_`` suffixes: ``<PROD>0`` plus upcoming ``<PROD><YYMM>`` months."""
    del exchange  # Sina uses 4-digit YYMM for all domestic exchanges including CZCE.
    ref = today or datetime.now(CHINA_TIME).date()
    prefix = product.upper()
    codes = [f"{prefix}0"]
    for year, month in _upcoming_year_months(ref, count=months):
        codes.append(f"{prefix}{year % 100:02d}{month:02d}")
    return codes


def parse_sina_main_contract(
    payload: str,
    exchange: str,
    product: str,
    *,
    today: date | None = None,
) -> str | None:
    """Select the concrete dominant delivery-month contract from a Sina futures batch response."""
    if not payload or not isinstance(payload, str):
        return None
    ref = today or datetime.now(CHINA_TIME).date()
    prefix = product.upper()
    ref_code = f"{prefix}0"

    raw_rows: dict[str, list[str]] = {}
    for match in _SINA_LINE_RE.finditer(payload):
        code = match.group(1).upper()
        body = match.group(2).strip()
        if not body:
            continue
        raw_rows[code] = body.split(",")

    if not raw_rows:
        return None

    ref_fields = raw_rows.get(ref_code)
    is_cffex = exchange.upper() == "CFFEX"

    candidates: list[_ParsedQuote] = []
    for sina_code, fields in raw_rows.items():
        if sina_code == ref_code or not sina_code.startswith(prefix):
            continue
        digits = sina_code[len(prefix) :]
        if not digits.isascii() or not digits.isdecimal() or len(digits) != 4:
            continue
        parsed = parse_contract(f"{exchange}.{product}{digits}", today=ref)
        if parsed is None or is_contract_expired(parsed.code, today=ref):
            continue

        if is_cffex:
            if len(fields) < 37:
                continue
            volume = _to_float(fields[4])
            open_interest = _to_float(fields[6])
            trade_date = _parse_valid_trade_date(fields[36], reference=ref)
            if trade_date is None:
                continue
            ref_date = (
                _parse_valid_trade_date(ref_fields[36], reference=ref)
                if ref_fields is not None and len(ref_fields) >= 37
                else None
            )
            exact_match = (
                ref_fields is not None
                and len(ref_fields) >= 37
                and fields[0] == ref_fields[0]
                and fields[1] == ref_fields[1]
                and fields[2] == ref_fields[2]
                and fields[3] == ref_fields[3]
                and fields[4] == ref_fields[4]
                and fields[6] == ref_fields[6]
                and ref_date == trade_date
            )
            is_main = exact_match
        else:
            if len(fields) < 19:
                continue
            open_interest = _to_float(fields[13])
            volume = _to_float(fields[14])
            trade_date = _parse_valid_trade_date(fields[17], reference=ref)
            if trade_date is None:
                continue
            ref_date = (
                _parse_valid_trade_date(ref_fields[17], reference=ref)
                if ref_fields is not None and len(ref_fields) >= 19
                else None
            )
            flag_main = fields[18].strip() == "1"
            exact_match = (
                ref_fields is not None
                and len(ref_fields) >= 19
                and fields[2] == ref_fields[2]
                and fields[3] == ref_fields[3]
                and fields[4] == ref_fields[4]
                and fields[5] == ref_fields[5]
                and fields[13] == ref_fields[13]
                and fields[14] == ref_fields[14]
                and ref_date == trade_date
            )
            is_main = flag_main or exact_match

        if open_interest <= 0 and volume <= 0 and not is_main:
            continue
        candidates.append(
            _ParsedQuote(
                sina_code=sina_code,
                contract_id=parsed.code,
                is_main=is_main,
                trade_date=trade_date,
                open_interest=open_interest,
                volume=volume,
            )
        )

    if not candidates:
        return None

    # Validate freshness first: restrict selection to the latest valid trading date across candidates
    # (works on weekends/holidays/pre-open while preventing stale is_main flags from beating newer quotes).
    latest_date = max(item.trade_date for item in candidates)
    fresh_candidates = [item for item in candidates if item.trade_date == latest_date]

    # Within the latest trading day, prefer is_main, then open_interest, volume, tie-break earliest contract_id.
    best = max(
        fresh_candidates,
        key=lambda item: (
            item.is_main,
            item.open_interest,
            item.volume,
            _ReverseStr(item.contract_id),
        ),
    )
    return best.contract_id


class _ReverseStr:
    """Wrapper reversing string ordering so max() picks the earliest contract code on ties."""

    __slots__ = ("value",)

    def __init__(self, value: str) -> None:
        self.value = value

    def __lt__(self, other: _ReverseStr) -> bool:
        return self.value > other.value

    def __eq__(self, other: object) -> bool:
        return isinstance(other, _ReverseStr) and self.value == other.value


def _default_http_get(url: str, timeout: float) -> str:
    req = Request(
        url,
        headers={
            "User-Agent": "Mozilla/5.0",
            "Referer": "https://finance.sina.com.cn",
        },
    )
    with urlopen(req, timeout=timeout) as resp:
        return resp.read().decode("gbk", errors="replace")


def _normalize_product_key(product_or_alias: str) -> tuple[str, str]:
    resolved = resolve_product(product_or_alias)
    if resolved is not None:
        return resolved
    match = _PRODUCT_KEY_RE.fullmatch(product_or_alias.strip())
    if match is not None:
        return match.group(1).upper(), match.group(2)
    raise MainContractLookupError(f"无法识别期货品种：{product_or_alias}")


class MainContractResolver:
    """Thread-safe TTL-cached resolver for concrete dominant futures contracts."""

    def __init__(
        self,
        *,
        fetcher: Callable[[str, float], str] = _default_http_get,
        timeout_seconds: float = _DEFAULT_TIMEOUT_SECONDS,
        cache_ttl_seconds: float = _DEFAULT_CACHE_TTL_SECONDS,
        clock: Callable[[], float] = time.monotonic,
        today_fn: Callable[[], date] | None = None,
    ) -> None:
        self._fetcher = fetcher
        self._timeout = float(timeout_seconds)
        self._ttl = float(cache_ttl_seconds)
        self._clock = clock
        self._today_fn = today_fn
        self._lock = threading.Lock()
        self._cache: dict[tuple[str, str, str], tuple[float, str]] = {}

    def resolve(self, product_or_alias: str, *, today: date | None = None) -> str:
        """Resolve a product key/alias (e.g. ``SHFE.ag`` or ``ag``) to its current main contract."""
        exchange, product = _normalize_product_key(product_or_alias)
        ref = today or (self._today_fn() if self._today_fn is not None else datetime.now(CHINA_TIME).date())
        cache_key = (exchange, product, ref.isoformat())
        now = self._clock()
        with self._lock:
            cached = self._cache.get(cache_key)
            if cached is not None and (now - cached[0]) < self._ttl:
                return cached[1]

        codes = build_sina_candidate_codes(exchange, product, today=ref)
        url = SINA_FUTURES_QUOTE_URL + ",".join(f"nf_{code}" for code in codes)
        try:
            payload = self._fetcher(url, self._timeout)
        except (HTTPError, URLError, TimeoutError, OSError) as exc:
            raise MainContractLookupError(f"查询主力合约失败：{exc}") from exc

        main_cid = parse_sina_main_contract(payload, exchange, product, today=ref)
        if not main_cid:
            raise MainContractLookupError(f"未能从行情接口确定 {exchange}.{product} 的当前主力合约")

        with self._lock:
            self._cache[cache_key] = (self._clock(), main_cid)
        return main_cid


_DEFAULT_RESOLVER = MainContractResolver()


def resolve_main_contract(product_or_alias: str, *, today: date | None = None) -> str:
    """Resolve a product key/alias to its current dominant contract using the shared cached resolver."""
    return _DEFAULT_RESOLVER.resolve(product_or_alias, today=today)
