"""Batch CSV import/export for WH_Helper symbol lists (pure stdlib, zero Qt)."""

from __future__ import annotations

import csv
from datetime import date
from decimal import Decimal, InvalidOperation
from io import StringIO
from pathlib import Path
import re
from typing import Any, Mapping, Sequence

from strategy_core.runtime import default_symbol_spec, resolve_contract_id
from workbench.instrument_identity import (
    ContractIdentityError,
    default_expiry_date,
    default_tick_and_multiplier,
    product_display_name,
    validate_configured_contract,
    validate_iso_expiry_date,
)

MAX_CSV_BYTES = 262_144
MAX_IMPORT_SYMBOLS = 60

EXPORT_FIELDS = (
    "name",
    "contract_id",
    "open_offset",
    "stop_offset",
    "profit_offset",
    "order_volume",
    "half_close_ratio",
    "hysteresis_points",
    "code_new",
    "tick_size",
    "multiplier",
    "wh6_code",
    "enabled",
    "expiry_date",
)
EXPORT_HEADERS = (
    "品种名",
    "合约代码",
    "开仓偏移",
    "止损偏移",
    "止盈偏移",
    "下单手数",
    "半仓比例",
    "滞回点",
    "候选换月合约",
    "最小变动价位",
    "合约乘数",
    "WH6代码",
    "启用开仓",
    "到期日",
)

_HEADER_ALIASES: dict[str, str] = {
    **dict(zip(EXPORT_HEADERS, EXPORT_FIELDS)),
    **{k: k for k in EXPORT_FIELDS},
    # OnlineTrader / DSV header aliases
    "code": "contract_id",
    "标准合约": "contract_id",
    "品种名称": "name",
    "品种": "name",
    "开仓": "open_offset",
    "止损": "stop_offset",
    "止盈": "profit_offset",
    "手数": "order_volume",
    "固定手数": "order_volume",
    "半仓%": "half_close_ratio",
    "半仓参数": "half_close_ratio",
    "hyst_pts": "hysteresis_points",
    "滞回点数": "hysteresis_points",
    "候选换月": "code_new",
    "开关": "enabled",
    "到期日期": "expiry_date",
    "最后交易日": "expiry_date",
}
_REQUIRED_FIELDS = frozenset({"contract_id", "open_offset", "stop_offset", "profit_offset"})
_NUMBER_RE = re.compile(r"(?:0|[1-9][0-9]{0,17})(?:\.[0-9]{1,12})?\Z")


class SymbolIoError(ValueError):
    """Structured error raised during CSV symbol import or export."""

    def __init__(self, message: str, *, line: int | None = None, field: str | None = None) -> None:
        super().__init__(message)
        self.line = line
        self.field = field
        self.message = message


def _decimal_text(value: Decimal) -> str:
    normalized = value.normalize()
    text = format(normalized, "f")
    if "." in text:
        text = text.rstrip("0").rstrip(".")
    return text or "0"


def _parse_nonneg_decimal(raw: str, line: int, field: str, *, default: str | None = None) -> str:
    text = raw.strip()
    if not text and default is not None:
        return default
    if not _NUMBER_RE.fullmatch(text):
        raise SymbolIoError(f"第 {line} 行「{field}」需要填写大于等于 0 的数字", line=line, field=field)
    try:
        val = Decimal(text)
    except InvalidOperation:
        raise SymbolIoError(f"第 {line} 行「{field}」数字格式无效", line=line, field=field) from None
    return _decimal_text(val)


def _parse_positive_decimal(raw: str, line: int, field: str, *, default: str) -> str:
    text = raw.strip()
    if not text:
        return default
    parsed = _parse_nonneg_decimal(text, line, field)
    if Decimal(parsed) <= 0:
        raise SymbolIoError(f"第 {line} 行「{field}」必须大于 0", line=line, field=field)
    return parsed


def _parse_half_ratio(raw: str, line: int, default: str) -> str:
    text = raw.strip()
    if not text:
        return default
    is_percent = text.endswith("%")
    num_text = text[:-1].strip() if is_percent else text
    val_str = _parse_nonneg_decimal(num_text, line, "half_close_ratio")
    val = Decimal(val_str)
    if is_percent or val > 1:
        if val > 100:
            raise SymbolIoError(
                f"第 {line} 行「半仓比例」必须在 0~1（或 0%~100%）之间", line=line, field="half_close_ratio"
            )
        val = val / Decimal("100")
    return _decimal_text(val)


def _parse_bool(raw: str, default: bool = True, *, line: int | None = None) -> bool:
    text = raw.strip().casefold()
    if not text:
        return default
    if text in {"1", "true", "yes", "y", "启用", "开", "on", "是"}:
        return True
    if text in {"0", "false", "no", "n", "停用", "禁用", "关闭", "停止", "关", "off", "否"}:
        return False
    prefix = f"第 {line} 行" if line is not None else ""
    raise SymbolIoError(
        f"{prefix}「启用状态」无法识别: {raw!r}（仅支持 启用/停用/是/否/true/false/1/0）",
        line=line,
        field="enabled",
    )


def parse_symbols_csv_text(
    raw: str | bytes,
    existing_symbols: Sequence[Mapping[str, Any]],
    *,
    mode: str = "replace",
    escaped_names: bool = True,
    today: date | None = None,
) -> list[dict[str, Any]]:
    """Parse CSV text/bytes into a normalized WH_Helper symbol list (replace or merge)."""
    if mode not in {"replace", "merge"}:
        raise SymbolIoError("导入模式仅支持 replace（替换）或 merge（合并）")
    try:
        text = raw.decode("utf-8-sig", "strict") if isinstance(raw, bytes) else raw.removeprefix("\ufeff")
    except UnicodeError as exc:
        raise SymbolIoError("文件编码不是有效的 UTF-8 CSV") from exc
    if len(text.encode("utf-8")) > MAX_CSV_BYTES:
        raise SymbolIoError("CSV 文件大小超过限制（最大 256 KB）")

    reader = csv.reader(StringIO(text, newline=""), strict=True)
    header = next(reader, None)
    if not header:
        raise SymbolIoError("CSV 缺少表头行", line=1, field="header")

    fields = [_HEADER_ALIASES.get(cell.strip()) for cell in header]
    if any(f is None for f in fields):
        unknown = [cell.strip() for cell, f in zip(header, fields) if f is None]
        raise SymbolIoError(f"表头存在无法识别的列：{', '.join(unknown)}", line=1, field="header")
    if len(set(fields)) != len(fields):
        raise SymbolIoError("表头存在重复列", line=1, field="header")
    if not _REQUIRED_FIELDS <= set(fields):
        missing = sorted(_REQUIRED_FIELDS - set(fields))
        raise SymbolIoError(f"表头缺少必填列：{', '.join(missing)}", line=1, field="header")

    defaults = default_symbol_spec()
    existing_by_cid = {resolve_contract_id(dict(item)): dict(item) for item in existing_symbols}
    parsed_rows: list[dict[str, Any]] = []
    seen_cids: set[str] = set()

    for cells in reader:
        line = reader.line_num
        if not any(cell.strip() for cell in cells):
            continue
        if len(cells) != len(fields):
            raise SymbolIoError(
                f"第 {line} 行列数与表头不一致（期望 {len(fields)} 列，实际 {len(cells)} 列）", line=line
            )
        if len(parsed_rows) >= MAX_IMPORT_SYMBOLS:
            raise SymbolIoError(f"单次最多导入 {MAX_IMPORT_SYMBOLS} 个合约", line=line)

        values = dict(zip(fields, cells))
        raw_code = values["contract_id"].strip()
        try:
            cid = validate_configured_contract(raw_code, today=today)
        except ContractIdentityError as exc:
            raise SymbolIoError(
                f"第 {line} 行合约代码无效（{raw_code}）：{exc.message}", line=line, field="contract_id"
            ) from None

        if cid in seen_cids:
            raise SymbolIoError(f"第 {line} 行存在重复合约：{cid}", line=line, field="contract_id")
        seen_cids.add(cid)

        prev = existing_by_cid.get(cid, {})
        raw_name = values.get("name", "")
        if escaped_names and raw_name.startswith("'"):
            rest = raw_name[1:]
            if rest[:1] in {"=", "+", "-", "@", "'"} or rest != rest.strip():
                raw_name = rest
        name = raw_name.strip() or str(prev.get("name") or "") or product_display_name(cid) or cid

        open_offset = _parse_nonneg_decimal(values["open_offset"], line, "open_offset")
        stop_offset = _parse_nonneg_decimal(values["stop_offset"], line, "stop_offset")
        profit_offset = _parse_nonneg_decimal(values["profit_offset"], line, "profit_offset")
        half_ratio = _parse_half_ratio(
            values.get("half_close_ratio", ""),
            line,
            default=str(prev.get("half_close_ratio", defaults["half_close_ratio"])),
        )
        hyst = _parse_nonneg_decimal(
            values.get("hysteresis_points", ""),
            line,
            "hysteresis_points",
            default=str(prev.get("hysteresis_points", defaults["hysteresis_points"])),
        )

        vol_raw = values.get("order_volume", "").strip()
        if not vol_raw:
            order_volume = int(prev.get("order_volume", defaults["order_volume"]))
        elif vol_raw == "自动":
            order_volume = 0
        elif re.fullmatch(r"0|[1-9][0-9]{0,6}", vol_raw):
            order_volume = int(vol_raw)
        else:
            raise SymbolIoError(
                f"第 {line} 行「下单手数」请填写大于等于 0 的整数或“自动”", line=line, field="order_volume"
            )

        code_new = ""
        if "code_new" in values:
            raw_new = values["code_new"].strip()
            if raw_new:
                try:
                    code_new = validate_configured_contract(raw_new, today=today)
                except ContractIdentityError as exc:
                    raise SymbolIoError(
                        f"第 {line} 行候选换月合约无效（{raw_new}）：{exc.message}",
                        line=line,
                        field="code_new",
                    ) from None
        elif prev.get("code_new"):
            code_new = str(prev["code_new"])

        std_spec = default_tick_and_multiplier(cid)
        default_tick = str(prev.get("tick_size") or (std_spec[0] if std_spec else "1"))
        default_mult = str(prev.get("multiplier") or (std_spec[1] if std_spec else "10"))
        tick_size = _parse_positive_decimal(values.get("tick_size", ""), line, "tick_size", default=default_tick)
        multiplier = _parse_positive_decimal(values.get("multiplier", ""), line, "multiplier", default=default_mult)

        wh6_code = values.get("wh6_code", "").strip() or str(prev.get("wh6_code") or "") or cid.split(".", 1)[-1]
        enabled = _parse_bool(values.get("enabled", ""), default=bool(prev.get("enabled", True)), line=line)

        expiry_date = ""
        if "expiry_date" in values:
            raw_exp = values["expiry_date"].strip()
            if raw_exp:
                validated_exp = validate_iso_expiry_date(raw_exp)
                if validated_exp is None:
                    raise SymbolIoError(
                        f"第 {line} 行「到期日」格式无效（{raw_exp}），请使用 YYYY-MM-DD",
                        line=line,
                        field="expiry_date",
                    )
                expiry_date = validated_exp
        if not expiry_date:
            prev_exp = validate_iso_expiry_date(prev.get("expiry_date"))
            expiry_date = prev_exp or (default_expiry_date(cid, today=today) or "")

        row: dict[str, Any] = {
            "name": name,
            "contract_id": cid,
            "wh6_code": wh6_code,
            "enabled": enabled,
            "tick_size": tick_size,
            "multiplier": multiplier,
            "open_offset": open_offset,
            "stop_offset": stop_offset,
            "profit_offset": profit_offset,
            "half_close_ratio": half_ratio,
            "hysteresis_points": hyst,
            "order_volume": order_volume,
        }
        if code_new:
            row["code_new"] = code_new
        if expiry_date:
            row["expiry_date"] = expiry_date
        parsed_rows.append(row)

    if not parsed_rows:
        raise SymbolIoError("导入文件中没有有效的合约数据行")

    if mode == "merge":
        merged = dict(existing_by_cid)
        for row in parsed_rows:
            merged[row["contract_id"]] = row
        result = list(merged.values())
    else:
        result = parsed_rows

    if len(result) > MAX_IMPORT_SYMBOLS:
        raise SymbolIoError(f"合并后合约总数超过上限（最多 {MAX_IMPORT_SYMBOLS} 个）")
    return result


def export_symbols_csv_bytes(symbols: Sequence[Mapping[str, Any]]) -> bytes:
    """Serialize symbols to UTF-8-BOM CSV bytes."""
    stream = StringIO(newline="")
    writer = csv.writer(stream, lineterminator="\r\n")
    writer.writerow(EXPORT_HEADERS)
    for sym in symbols:
        cid = resolve_contract_id(dict(sym))
        name = str(sym.get("name", ""))
        if name and (name[0] in "=+-@'" or name != name.strip()):
            name = "'" + name
        vol = int(sym.get("order_volume", 1) or 0)
        writer.writerow(
            [
                name,
                cid,
                str(sym.get("open_offset", "0")),
                str(sym.get("stop_offset", "0")),
                str(sym.get("profit_offset", "0")),
                "自动" if vol == 0 else str(vol),
                str(sym.get("half_close_ratio", "0.4")),
                str(sym.get("hysteresis_points", "0")),
                str(sym.get("code_new", "")),
                str(sym.get("tick_size", "1")),
                str(sym.get("multiplier", "10")),
                str(sym.get("wh6_code") or cid.split(".", 1)[-1]),
                "启用" if bool(sym.get("enabled", True)) else "停用",
                str(sym.get("expiry_date") or ""),
            ]
        )
    return stream.getvalue().encode("utf-8-sig")


def load_symbols_file(
    path: str | Path,
    existing_symbols: Sequence[Mapping[str, Any]],
    *,
    mode: str = "replace",
    today: date | None = None,
) -> list[dict[str, Any]]:
    """Load and validate a symbol list from a UTF-8 CSV file."""
    target = Path(path)
    suffix = target.suffix.lower()
    if suffix in {".xlsx", ".xls"}:
        raise SymbolIoError(
            "当前仅支持 CSV (.csv) 合约清单；请先在 Excel 或 WPS 中将该文件另存为 CSV (UTF-8) 后再导入。"
        )
    try:
        with target.open("rb") as fh:
            raw = fh.read(MAX_CSV_BYTES + 1)
    except OSError as exc:
        raise SymbolIoError(f"无法读取文件：{exc}") from exc
    return parse_symbols_csv_text(raw, existing_symbols, mode=mode, today=today)


def save_symbols_file(symbols: Sequence[Mapping[str, Any]], path: str | Path) -> Path:
    """Export symbols to a UTF-8-BOM CSV file."""
    target = Path(path)
    if target.suffix.lower() in {".xlsx", ".xls"}:
        raise SymbolIoError("当前仅支持导出 CSV (.csv) 合约清单，请使用 .csv 文件名。")
    data = export_symbols_csv_bytes(symbols)
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_bytes(data)
    return target
