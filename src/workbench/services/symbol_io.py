"""Batch CSV and XLSX import/export for WH_Helper symbol lists (pure stdlib, zero Qt)."""

from __future__ import annotations

import csv
from datetime import date
from decimal import Decimal, InvalidOperation
from io import BytesIO, StringIO
from pathlib import Path
import re
from typing import Any, Mapping, Sequence
from xml.etree import ElementTree as ET
from zipfile import BadZipFile, ZipFile, ZIP_DEFLATED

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
MAX_WORKBOOK_BYTES = 2_097_152
MAX_PART_BYTES = 4_194_304
MAX_COLUMNS = 32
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

_MAIN_NS = "http://schemas.openxmlformats.org/spreadsheetml/2006/main"
_MAIN = "{" + _MAIN_NS + "}"
_REL_NS = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
_OFFICE_REL = "{" + _REL_NS + "}"
_PKG_NS = "http://schemas.openxmlformats.org/package/2006/relationships"
ET.register_namespace("", _MAIN_NS)
ET.register_namespace("r", _REL_NS)


class SymbolIoError(ValueError):
    """Structured error raised during CSV/XLSX symbol import or export."""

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


# --- Minimal stdlib XLSX reader & writer ---


def _xlsx_part(archive: ZipFile, path: str) -> ET.Element:
    part = archive.getinfo(path)
    if part.file_size > MAX_PART_BYTES:
        raise ValueError("工作表体积超出限制")
    text = archive.read(part).decode("utf-8-sig")
    if "<!DOCTYPE" in text or "<!ENTITY" in text:
        raise ValueError("工作表包含不支持的 XML 实体")
    return ET.fromstring(text)


def _xlsx_inline_text(parent: ET.Element) -> str:
    return "".join(node.text or "" for node in parent.iter(_MAIN + "t"))


def _xlsx_cell_text(cell: ET.Element, strings: list[str]) -> str:
    if cell.find(_MAIN + "f") is not None:
        raise ValueError("请使用纯数值/文本单元格（不支持公式）")
    kind = cell.get("t", "n")
    if kind == "inlineStr":
        return _xlsx_inline_text(cell)
    text = cell.findtext(_MAIN + "v", "")
    if not text or kind == "str":
        return text
    if kind == "s" and re.fullmatch(r"0|[1-9][0-9]{0,8}", text):
        return strings[int(text)]
    if kind == "b":
        return "true" if text == "1" else "false"
    if kind != "n" or len(text) > 48:
        raise ValueError("存在不支持的单元格类型")
    val = Decimal(text)
    if not val.is_finite():
        raise ValueError("数值单元格无效")
    return _decimal_text(val)


def _read_xlsx_rows(archive: ZipFile) -> list[tuple[int, list[str]]]:
    names = archive.namelist()
    if len(names) > 128 or len(names) != len(set(names)):
        raise ValueError("工作簿结构异常")
    workbook = _xlsx_part(archive, "xl/workbook.xml")
    sheet = workbook.find(f"{_MAIN}sheets/{_MAIN}sheet")
    if sheet is None:
        raise ValueError("工作簿中未找到工作表")
    relations = _xlsx_part(archive, "xl/_rels/workbook.xml.rels")
    relation = next((item for item in relations if item.get("Id") == sheet.get(_OFFICE_REL + "id")), None)
    if relation is None:
        raise ValueError("工作表关系缺失")
    target = relation.get("Target", "")
    if (
        relation.get("TargetMode") == "External"
        or not relation.get("Type", "").endswith("/worksheet")
        or not re.fullmatch(r"(?:/xl/)?worksheets/[A-Za-z0-9_.-]+\.xml", target)
    ):
        raise ValueError("工作表路径不合法")
    sheet_path = target.lstrip("/") if target.startswith("/") else "xl/" + target
    strings: list[str] = []
    if "xl/sharedStrings.xml" in names:
        strings = [
            _xlsx_inline_text(item) for item in _xlsx_part(archive, "xl/sharedStrings.xml").findall(_MAIN + "si")
        ]
    data = _xlsx_part(archive, sheet_path).find(_MAIN + "sheetData")
    if data is None:
        return []
    rows: list[tuple[int, list[str]]] = []
    previous_row = 0
    for row in data.findall(_MAIN + "row"):
        row_number = int(row.get("r", "0"))
        if not previous_row < row_number <= MAX_IMPORT_SYMBOLS + 2:
            raise ValueError("工作表行号超出支持范围")
        previous_row = row_number
        cells: dict[int, str] = {}
        for cell in row.findall(_MAIN + "c"):
            ref = re.fullmatch(r"([A-Z]{1,2})([1-9][0-9]{0,4})", cell.get("r", ""))
            if ref is None or int(ref[2]) != row_number:
                raise ValueError("工作表单元格地址无效")
            col = 0
            for ch in ref[1]:
                col = 26 * col + ord(ch) - 64
            if col > MAX_COLUMNS or col in cells:
                raise ValueError("工作表列索引异常")
            cells[col] = _xlsx_cell_text(cell, strings)
        if any(cells.values()):
            rows.append((row_number, [cells.get(c, "") for c in range(1, max(cells) + 1)]))
    return rows


def _col_letter(index: int) -> str:
    result = ""
    while index:
        index, rem = divmod(index - 1, 26)
        result = chr(65 + rem) + result
    return result


def _xml_bytes(element: ET.Element) -> bytes:
    return ET.tostring(element, encoding="utf-8", xml_declaration=True)


def export_symbols_xlsx_bytes(symbols: Sequence[Mapping[str, Any]]) -> bytes:
    """Build a minimal valid XLSX workbook containing the configured symbol list."""
    rows: list[list[str]] = [list(EXPORT_HEADERS)]
    for sym in symbols:
        cid = resolve_contract_id(dict(sym))
        vol = int(sym.get("order_volume", 1) or 0)
        rows.append(
            [
                str(sym.get("name", "")),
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

    widths = [16, 16, 11, 11, 11, 11, 11, 10, 14, 12, 10, 12, 10, 13]
    sheet = ET.Element(_MAIN + "worksheet")
    cols_count = len(EXPORT_HEADERS)
    ET.SubElement(sheet, _MAIN + "dimension", {"ref": f"A1:{_col_letter(cols_count)}{max(1, len(rows))}"})
    views = ET.SubElement(sheet, _MAIN + "sheetViews")
    view = ET.SubElement(views, _MAIN + "sheetView", {"workbookViewId": "0"})
    ET.SubElement(
        view, _MAIN + "pane", {"ySplit": "1", "topLeftCell": "A2", "activePane": "bottomLeft", "state": "frozen"}
    )
    cols_el = ET.SubElement(sheet, _MAIN + "cols")
    for idx, w in enumerate(widths, 1):
        ET.SubElement(cols_el, _MAIN + "col", {"min": str(idx), "max": str(idx), "width": str(w), "customWidth": "1"})
    data_el = ET.SubElement(sheet, _MAIN + "sheetData")
    for r_idx, row_vals in enumerate(rows, 1):
        row_el = ET.SubElement(data_el, _MAIN + "row", {"r": str(r_idx)})
        for c_idx, val in enumerate(row_vals, 1):
            cell_el = ET.SubElement(row_el, _MAIN + "c", {"r": f"{_col_letter(c_idx)}{r_idx}", "t": "inlineStr"})
            is_el = ET.SubElement(cell_el, _MAIN + "is")
            t_el = ET.SubElement(is_el, _MAIN + "t", {"{http://www.w3.org/XML/1998/namespace}space": "preserve"})
            t_el.text = val
    ET.SubElement(sheet, _MAIN + "autoFilter", {"ref": f"A1:{_col_letter(cols_count)}{max(1, len(rows))}"})

    content_types = (
        b'<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        b'<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
        b'<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>'
        b'<Default Extension="xml" ContentType="application/xml"/>'
        b'<Override PartName="/xl/workbook.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet.main+xml"/>'
        b'<Override PartName="/xl/worksheets/sheet1.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.worksheet+xml"/>'
        b"</Types>"
    )
    root_rels = (
        b'<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        b'<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
        b'<Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument" Target="xl/workbook.xml"/>'
        b"</Relationships>"
    )
    workbook_xml = (
        b'<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        b'<workbook xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main" '
        b'xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships">'
        b'<sheets><sheet name="\xe5\x93\x81\xe7\xa7\x8d\xe5\x88\x97\xe8\xa1\xa8" sheetId="1" r:id="rId1"/></sheets>'
        b"</workbook>"
    )
    wb_rels = (
        b'<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        b'<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
        b'<Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/worksheet" Target="worksheets/sheet1.xml"/>'
        b"</Relationships>"
    )

    buf = BytesIO()
    with ZipFile(buf, "w", compression=ZIP_DEFLATED) as zf:
        zf.writestr("[Content_Types].xml", content_types)
        zf.writestr("_rels/.rels", root_rels)
        zf.writestr("xl/workbook.xml", workbook_xml)
        zf.writestr("xl/_rels/workbook.xml.rels", wb_rels)
        zf.writestr("xl/worksheets/sheet1.xml", _xml_bytes(sheet))
    return buf.getvalue()


def load_symbols_file(
    path: str | Path,
    existing_symbols: Sequence[Mapping[str, Any]],
    *,
    mode: str = "replace",
    today: date | None = None,
) -> list[dict[str, Any]]:
    """Load and validate a symbol list from either .csv or .xlsx."""
    target = Path(path)
    suffix = target.suffix.lower()
    if suffix == ".xlsx":
        try:
            with target.open("rb") as fh:
                if fh.seek(0, 2) > MAX_WORKBOOK_BYTES:
                    raise ValueError("XLSX 文件超过 2 MB 上限")
                fh.seek(0)
                with ZipFile(fh) as archive:
                    rows = _read_xlsx_rows(archive)
            if not rows or rows[0][0] != 1:
                raise ValueError("工作表首行必须为表头")
            width = len(rows[0][1])
            stream = StringIO(newline="")
            writer = csv.writer(stream)
            prev_row = 0
            for row_num, cells in rows:
                writer.writerows([[]] * (row_num - prev_row - 1))
                writer.writerow(cells + [""] * (width - len(cells)))
                prev_row = row_num
        except (
            OSError,
            BadZipFile,
            ET.ParseError,
            UnicodeError,
            InvalidOperation,
            ValueError,
            KeyError,
            IndexError,
        ) as exc:
            raise SymbolIoError(f"无法读取 XLSX 品种表：{exc}") from exc
        return parse_symbols_csv_text(
            stream.getvalue(),
            existing_symbols,
            mode=mode,
            escaped_names=False,
            today=today,
        )

    try:
        with target.open("rb") as fh:
            raw = fh.read(MAX_CSV_BYTES + 1)
    except OSError as exc:
        raise SymbolIoError(f"无法读取文件：{exc}") from exc
    return parse_symbols_csv_text(raw, existing_symbols, mode=mode, today=today)


def save_symbols_file(symbols: Sequence[Mapping[str, Any]], path: str | Path) -> Path:
    """Export symbols to .xlsx or .csv based on file extension."""
    target = Path(path)
    data = export_symbols_xlsx_bytes(symbols) if target.suffix.lower() == ".xlsx" else export_symbols_csv_bytes(symbols)
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_bytes(data)
    return target
