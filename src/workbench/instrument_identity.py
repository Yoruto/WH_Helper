"""Unified China futures instrument identity registry, contract parser, and offline catalog."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
import re
from types import MappingProxyType
from typing import Iterable, Sequence

CHINA_TIME = timezone(timedelta(hours=8))

EXCHANGE_LABELS = MappingProxyType(
    {
        "CFFEX": "中金所",
        "SHFE": "上期所",
        "DCE": "大商所",
        "CZCE": "郑商所",
        "INE": "上期能源",
        "GFEX": "广期所",
    }
)

# Core domestic futures aliases (ported from OnlineTrader / DSV).
_GROUPS = (
    ("SHFE", "cu", "铜", "CU"),
    ("SHFE", "al", "铝", "AL"),
    ("SHFE", "zn", "锌", "ZN"),
    ("SHFE", "pb", "铅", "PB"),
    ("SHFE", "ni", "镍", "NI"),
    ("SHFE", "sn", "锡", "SN"),
    ("SHFE", "au", "黄金", "AU"),
    ("SHFE", "ag", "白银", "AG"),
    ("SHFE", "rb", "螺纹钢", "螺纹", "RB"),
    ("SHFE", "hc", "热卷", "HC"),
    ("SHFE", "bu", "沥青", "BU"),
    ("SHFE", "fu", "燃料油", "FU"),
    ("SHFE", "ru", "橡胶", "RU"),
    ("SHFE", "sp", "纸浆", "SP"),
    ("SHFE", "ss", "不锈钢", "SS"),
    ("SHFE", "ao", "氧化铝", "AO"),
    ("DCE", "a", "豆一", "A"),
    ("DCE", "b", "豆二", "B"),
    ("DCE", "m", "豆粕", "M"),
    ("DCE", "y", "豆油", "Y"),
    ("DCE", "p", "棕榈油", "棕榈", "P"),
    ("DCE", "c", "玉米", "C"),
    ("DCE", "cs", "淀粉", "CS"),
    ("DCE", "jd", "鸡蛋", "JD"),
    ("DCE", "lh", "生猪", "LH"),
    ("DCE", "l", "塑料", "L"),
    ("DCE", "v", "PVC", "V"),
    ("DCE", "pp", "聚丙烯", "PP"),
    ("DCE", "eg", "乙二醇", "EG"),
    ("DCE", "eb", "苯乙烯", "EB"),
    ("DCE", "pg", "液化石油气", "PG"),
    ("DCE", "j", "焦炭", "J"),
    ("DCE", "jm", "焦煤", "JM"),
    ("DCE", "i", "铁矿石", "I"),
    ("DCE", "lg", "原木", "LG"),
    ("CZCE", "TA", "PTA", "精对苯二甲酸", "TA"),
    ("CZCE", "OI", "菜油", "菜籽油", "OI"),
    ("CZCE", "SR", "白糖", "SR"),
    ("CZCE", "CF", "棉花", "CF"),
    ("CZCE", "CY", "棉纱", "CY"),
    ("CZCE", "MA", "甲醇", "MA"),
    ("CZCE", "FG", "玻璃", "FG"),
    ("CZCE", "SA", "纯碱", "SA"),
    ("CZCE", "ZC", "动力煤", "ZC"),
    ("CZCE", "RM", "菜粕", "RM"),
    ("CZCE", "AP", "苹果", "AP"),
    ("CZCE", "CJ", "红枣", "CJ"),
    ("CZCE", "PK", "花生", "PK"),
    ("CZCE", "SF", "硅铁", "SF"),
    ("CZCE", "SM", "锰硅", "SM"),
    ("CZCE", "UR", "尿素", "UR"),
    ("CZCE", "PF", "短纤", "PF"),
    ("CZCE", "SH", "烧碱", "SH"),
    ("CZCE", "PX", "对二甲苯", "PX"),
    ("CFFEX", "IF", "沪深300", "300股指", "股指300", "IF"),
    ("CFFEX", "IH", "上证50", "50股指", "股指50", "IH"),
    ("CFFEX", "IC", "中证500", "500股指", "股指500", "IC"),
    ("CFFEX", "IM", "中证1000", "1000股指", "股指1000", "IM"),
    ("CFFEX", "T", "十年国债", "T"),
    ("CFFEX", "TF", "五年国债", "TF"),
    ("CFFEX", "TS", "二年国债", "TS"),
    ("CFFEX", "TL", "三十国债", "TL"),
    ("INE", "sc", "原油", "SC"),
    ("INE", "nr", "20号胶", "NR"),
    ("INE", "lu", "低硫燃油", "LU"),
    ("INE", "bc", "国际铜", "BC"),
    ("INE", "ec", "集运指数", "EC"),
    ("GFEX", "si", "工业硅", "SI"),
    ("GFEX", "lc", "碳酸锂", "LC"),
    ("GFEX", "ps", "多晶硅", "PS"),
)

_EXTENDED_GROUPS = (
    ("SHFE", "wr", "线材", "WR"),
    ("SHFE", "br", "丁二烯橡胶", "合成橡胶", "BR"),
    ("SHFE", "ad", "铸造铝合金", "铝合金", "AD"),
    ("SHFE", "op", "胶版印刷纸", "胶版纸", "OP"),
    ("SHFE", "cm", "瓦楞原纸", "CM"),
    ("DCE", "rr", "粳米", "RR"),
    ("DCE", "fb", "纤维板", "FB"),
    ("DCE", "bb", "胶合板", "BB"),
    ("DCE", "bz", "纯苯", "BZ"),
    ("CZCE", "PR", "瓶片", "PR"),
    ("CZCE", "PL", "丙烯", "PL"),
    ("CZCE", "SO", "葵花籽油", "SO"),
    ("CZCE", "RS", "菜籽", "油菜籽", "RS"),
    ("CZCE", "WH", "强麦", "WH"),
    ("CZCE", "PM", "普麦", "PM"),
    ("CZCE", "RI", "早籼稻", "RI"),
    ("CZCE", "JR", "粳稻", "JR"),
    ("CZCE", "LR", "晚籼稻", "LR"),
    ("GFEX", "pt", "铂", "PT"),
    ("GFEX", "pd", "钯", "PD"),
    ("GFEX", "li", "氢氧化锂", "LI"),
)

_EXTRA_ALIASES = (
    ("SHFE", "cu", "沪铜"),
    ("SHFE", "al", "沪铝"),
    ("SHFE", "zn", "沪锌"),
    ("SHFE", "pb", "沪铅"),
    ("SHFE", "ni", "沪镍"),
    ("SHFE", "sn", "沪锡"),
    ("SHFE", "hc", "热轧卷板"),
    ("SHFE", "ru", "天然橡胶"),
    ("SHFE", "bu", "石油沥青"),
    ("DCE", "cs", "玉米淀粉"),
    ("DCE", "l", "聚乙烯"),
    ("DCE", "v", "聚氯乙烯"),
    ("CZCE", "RM", "菜籽粕"),
    ("INE", "lu", "低硫燃料油"),
    ("INE", "ec", "集运欧线", "欧线"),
    ("CFFEX", "T", "10年国债", "10年期国债"),
    ("CFFEX", "TF", "5年国债", "5年期国债"),
    ("CFFEX", "TS", "2年国债", "2年期国债"),
    ("CFFEX", "TL", "30年国债", "30年期国债"),
)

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

_ALL_GROUPS = _GROUPS + _EXTENDED_GROUPS
EXCHANGES = frozenset(row[0] for row in _ALL_GROUPS)
_UPPERCASE_PRODUCT_EXCHANGES = frozenset({"CFFEX", "CZCE"})

ALL_ALIASES = MappingProxyType(
    {name.casefold(): (exchange, product) for exchange, product, *names in _ALL_GROUPS for name in names}
    | {name.casefold(): (exchange, product) for exchange, product, *names in _EXTRA_ALIASES for name in names}
)
PRODUCT_NAMES = MappingProxyType({f"{exchange}.{product}": names[0] for exchange, product, *names in _ALL_GROUPS})
PRODUCT_EXCHANGES = MappingProxyType({product.upper(): exchange for exchange, product in ALL_ALIASES.values()})

_QUALIFIED_CONTRACT = re.compile(r"([A-Za-z]{2,8})\.([A-Za-z]{1,16})([0-9]{3,4})\Z")


class ContractIdentityError(ValueError):
    """Structured error for invalid or expired futures contract codes."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


@dataclass(frozen=True)
class ParsedContract:
    """Normalized identity and delivery year-month for a futures contract."""

    exchange: str
    product: str
    year: int
    month: int
    code: str

    @property
    def product_key(self) -> str:
        return f"{self.exchange}.{self.product}"

    @property
    def wh6_code(self) -> str:
        return self.code.split(".", 1)[-1]


def normalize_product(exchange: str, raw_product: str) -> str:
    return raw_product.upper() if exchange in _UPPERCASE_PRODUCT_EXCHANGES else raw_product.lower()


def _infer_czce_year(y_digit: int, reference: date) -> int:
    base = (reference.year // 10) * 10 + y_digit
    candidates = (base - 10, base, base + 10)
    return min(candidates, key=lambda candidate: (abs(candidate - reference.year), candidate < reference.year))


def resolve_delivery_ym(exchange: str, digits: str, *, today: date | None = None) -> tuple[int, int] | None:
    if not digits.isascii() or not digits.isdecimal():
        return None
    month = int(digits[-2:])
    if not 1 <= month <= 12:
        return None
    reference = today or datetime.now(CHINA_TIME).date()
    if exchange == "CZCE":
        if len(digits) == 3:
            return _infer_czce_year(int(digits[0]), reference), month
        if len(digits) == 4:
            explicit_year = 2000 + int(digits[:2])
            if explicit_year != _infer_czce_year(int(digits[1]), reference):
                return None
            return explicit_year, month
        return None
    if len(digits) != 4:
        return None
    return 2000 + int(digits[:2]), month


def _format_contract(exchange: str, product: str, digits: str) -> str:
    month_code = digits[-3:] if exchange == "CZCE" and len(digits) == 4 else digits
    return f"{exchange}.{product}{month_code}"


def parse_contract(code: str, *, today: date | None = None) -> ParsedContract | None:
    if not isinstance(code, str):
        return None
    match = _QUALIFIED_CONTRACT.fullmatch(code.strip())
    if match is None:
        return None
    exchange = match.group(1).upper()
    if exchange not in EXCHANGES:
        return None
    raw_product, digits = match.group(2), match.group(3)
    ym = resolve_delivery_ym(exchange, digits, today=today)
    if ym is None:
        return None
    product = normalize_product(exchange, raw_product)
    expected_exchange = PRODUCT_EXCHANGES.get(product.upper())
    if expected_exchange is not None and expected_exchange != exchange:
        return None
    year, month = ym
    return ParsedContract(
        exchange=exchange,
        product=product,
        year=year,
        month=month,
        code=_format_contract(exchange, product, digits),
    )


def future_product(code: str) -> tuple[str, str] | None:
    parsed = parse_contract(code)
    return (parsed.exchange, parsed.product) if parsed is not None else None


def contract_delivery_ym(code: str, *, today: date | None = None) -> tuple[int, int] | None:
    parsed = parse_contract(code, today=today)
    return (parsed.year, parsed.month) if parsed is not None else None


def is_contract_expired(code: str, *, today: date | None = None) -> bool:
    reference = today or datetime.now(CHINA_TIME).date()
    ym = contract_delivery_ym(code, today=reference)
    if ym is None:
        return True
    year, month = ym
    if (year, month) < (reference.year, reference.month):
        return True
    if year > reference.year + 2:
        return True
    return False


def filter_active_contracts(contracts: Iterable[str] | None, *, today: date | None = None) -> list[str]:
    if not contracts:
        return []
    reference = today or datetime.now(CHINA_TIME).date()
    return sorted(
        {code for code in contracts if isinstance(code, str) and not is_contract_expired(code, today=reference)}
    )


def resolve_product(value: str) -> tuple[str, str] | None:
    """Resolve an exact product alias, code, exchange.product, or Chinese name to (exchange, product)."""
    if not isinstance(value, str):
        return None
    cleaned = value.strip()
    if not cleaned:
        return None
    exchange_raw, dot, tail = cleaned.partition(".")
    token = (tail if dot else cleaned).strip()
    if not token:
        return None
    resolved = ALL_ALIASES.get(token.casefold())
    if resolved is None:
        return None
    exchange, product = resolved
    if dot and exchange_raw.strip().upper() != exchange:
        return None
    return exchange, product


def match_product_candidates(value: str, *, limit: int = 8) -> list[tuple[str, str]]:
    """Return distinct (exchange, product) candidates matching a partial code or Chinese name."""
    if not isinstance(value, str) or limit <= 0:
        return []
    term = value.strip().casefold()
    if not term:
        return []
    exact = resolve_product(value)
    if exact is not None:
        return [exact]
    exchange_raw, dot, tail = term.partition(".")
    sub = (tail if dot else term).strip()
    if not sub:
        return []
    seen: set[tuple[str, str]] = set()
    matches: list[tuple[str, str]] = []
    for exchange, product, *names in _ALL_GROUPS:
        if dot and exchange_raw.strip().upper() != exchange:
            continue
        key = (exchange, product)
        if key in seen:
            continue
        name_text = " ".join(n.casefold() for n in names)
        if product.casefold().startswith(sub) or sub in name_text:
            seen.add(key)
            matches.append(key)
            if len(matches) >= limit:
                break
    return matches


def resolve_contract(value: str, *, today: date | None = None) -> str:
    """Resolve a Chinese alias, short code (y2705), or exchange-qualified code (DCE.y2705)."""
    if not isinstance(value, str):
        raise ContractIdentityError("E_SYMBOL_CODE", "请输入有效的合约代码")
    cleaned = value.strip()
    if not cleaned:
        raise ContractIdentityError("E_SYMBOL_CODE", "请输入带月份的合约代码，例如 y2705 或 DCE.y2705")
    exchange_raw, dot, tail = cleaned.partition(".")
    code = tail if dot else cleaned
    matches: set[str] = set()
    for size in (3, 4):
        if len(code) <= size:
            continue
        alias, month = code[:-size], code[-size:]
        resolved = ALL_ALIASES.get(alias.casefold())
        if resolved is None:
            continue
        exchange, product = resolved
        if dot and exchange_raw.upper() != exchange:
            continue
        if resolve_delivery_ym(exchange, month, today=today) is None:
            continue
        matches.add(_format_contract(exchange, product, month))
    if len(matches) == 1:
        return matches.pop()
    if dot:
        parsed = parse_contract(cleaned, today=today)
        if parsed is not None and parsed.product.casefold() not in ALL_ALIASES:
            return parsed.code
    raise ContractIdentityError("E_SYMBOL_CODE", "请填写带月份的合约代码，例如 y2705、豆油2705 或 DCE.y2705")


def validate_configured_contract(value: str, *, today: date | None = None) -> str:
    """Resolve and reject expired / out-of-range contract codes."""
    resolved = resolve_contract(value, today=today)
    if is_contract_expired(resolved, today=today):
        raise ContractIdentityError(
            "E_SYMBOL_EXPIRED",
            f"合约 {resolved} 已过期或到期月份不合法，请选择未到期的期货合约。",
        )
    return resolved


def product_display_name(code: str) -> str:
    """Return '品种名(交易所)' for a normalized contract code, or '' if unknown."""
    parsed = parse_contract(code)
    if parsed is None:
        return ""
    base = PRODUCT_NAMES.get(parsed.product_key, "")
    if not base:
        return ""
    ex_label = EXCHANGE_LABELS.get(parsed.exchange, parsed.exchange)
    return f"{base}({ex_label})"


def default_tick_and_multiplier(code: str) -> tuple[str, str] | None:
    """Return standard (tick_size, multiplier) for a contract code, or None if unknown."""
    parsed = parse_contract(code)
    if parsed is None:
        return None
    return PRODUCT_SPECS.get(parsed.product_key)


def default_active_catalog(*, today: date | None = None) -> tuple[str, ...]:
    """Generate an offline catalog of upcoming active delivery months for all known products."""
    ref = today or datetime.now(CHINA_TIME).date()
    # Build upcoming 12 months from reference month
    upcoming: list[tuple[int, int]] = []
    y, m = ref.year, ref.month
    for _ in range(13):
        upcoming.append((y, m))
        m += 1
        if m > 12:
            m = 1
            y += 1

    # Priority active months by exchange/category
    commodity_months = {1, 3, 5, 9}
    cffex_quarter_months = {3, 6, 9, 12}
    near_two = set(upcoming[:2])

    catalog: list[str] = []
    for exchange, product, *_names in _GROUPS:
        for yr, mo in upcoming:
            if exchange == "CFFEX":
                if mo not in cffex_quarter_months and (yr, mo) not in near_two:
                    continue
            elif product in {"cu", "al", "zn", "pb", "ni", "sn", "au", "ag", "sc"}:
                if mo not in {1, 2, 3, 4, 5, 6, 8, 9, 10, 12}:
                    continue
            else:
                if mo not in commodity_months:
                    continue
            yy = yr % 100
            digits = f"{yy % 10}{mo:02d}" if exchange == "CZCE" else f"{yy:02d}{mo:02d}"
            catalog.append(f"{exchange}.{product}{digits}")
    return tuple(sorted(set(catalog)))


def match_contract_catalog(
    value: str,
    contracts: Sequence[str],
    *,
    limit: int = 100,
    today: date | None = None,
) -> list[str]:
    """Filter a futures contract catalog by code, product alias, or Chinese name."""
    if not isinstance(value, str) or not contracts:
        return []
    term = value.strip().casefold()
    if not term:
        return []
    exchange_part, dot, tail = term.partition(".")
    raw_prefix = (tail if dot else term).rstrip("0123456789")
    num_part = (tail if dot else term)[len(raw_prefix) :]
    alias = ALL_ALIASES.get(raw_prefix)
    if dot and alias is not None and exchange_part.upper() != alias[0]:
        alias = None
    matches: list[str] = []
    for code in filter_active_contracts(contracts, today=today):
        product = future_product(code)
        if product is None:
            continue
        symbol = ".".join(product)
        name = PRODUCT_NAMES.get(symbol, "").casefold()
        suffix = code[len(symbol) :]
        if (
            term in code.casefold()
            or term in name
            or (alias == product and (not num_part or suffix.startswith(num_part) or suffix.endswith(num_part)))
        ):
            matches.append(code)
            if len(matches) >= limit:
                break
    return matches


def suggest_contracts(
    value: str,
    contracts: Sequence[str] | None = None,
    *,
    limit: int = 8,
    today: date | None = None,
) -> tuple[list[str], bool]:
    """Return up to ``limit`` matching contracts from an active catalog."""
    if not isinstance(value, str) or limit <= 0:
        return [], False
    pool = contracts if contracts is not None else default_active_catalog(today=today)
    matched = match_contract_catalog(value, sorted(dict.fromkeys(pool)), limit=limit, today=today)
    return matched, bool(matched)
