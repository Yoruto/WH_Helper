"""Unified WH6 order status and filled-quantity parsing shared by Executor and Bridge."""

from __future__ import annotations

import re
from typing import Any, Mapping

from contracts import OrderStatus

_EXACT_STATUS_MAP: dict[str, OrderStatus] = {
    "部成已撤": OrderStatus.CANCELED,
    "部成部撤": OrderStatus.CANCELED,
    "全撤": OrderStatus.CANCELED,
    "已撤": OrderStatus.CANCELED,
    "已撤单": OrderStatus.CANCELED,
    "部撤": OrderStatus.CANCELED,
    "废单": OrderStatus.REJECTED,
    "已拒绝": OrderStatus.REJECTED,
    "全成": OrderStatus.FILLED,
    "全部成交": OrderStatus.FILLED,
    "部成": OrderStatus.PARTIAL,
    "部挂": OrderStatus.PARTIAL,
    "部分成交": OrderStatus.PARTIAL,
    "已报": OrderStatus.SUBMITTED,
    "已发": OrderStatus.SUBMITTED,
    "报送": OrderStatus.SUBMITTED,
    "全挂": OrderStatus.SUBMITTED,
    "待报": OrderStatus.SUBMITTED,
    "未成交": OrderStatus.SUBMITTED,
    "排队中": OrderStatus.SUBMITTED,
    "已排队": OrderStatus.SUBMITTED,
}

FILLED_QTY_COLUMNS: tuple[str, ...] = (
    "已成交",
    "成交手数",
    "成交数量",
    "已成",
    "成交",
)

_NONNEG_INT_RE = re.compile(r"^\d+(?:\.0+)?$")


def parse_wh6_order_status(raw_status: str | None) -> OrderStatus:
    """Parse a WH6 Chinese order status string (or ``ORDER:<status>:<id>``) strictly."""
    text = (raw_status or "").strip()
    if not text:
        return OrderStatus.UNKNOWN
    if text.startswith("ORDER:"):
        parts = text.split(":", 2)
        text = parts[1].strip() if len(parts) >= 2 else ""
        if not text:
            return OrderStatus.UNKNOWN
        mapped = _EXACT_STATUS_MAP.get(text, OrderStatus.UNKNOWN)
        order_id = parts[2].strip() if len(parts) >= 3 else ""
        if mapped != OrderStatus.REJECTED and not order_id:
            return OrderStatus.UNKNOWN
        return mapped
    return _EXACT_STATUS_MAP.get(text, OrderStatus.UNKNOWN)


def parse_wh6_nonneg_int(raw: Any) -> int | None:
    """Strictly parse a non-negative integer count without concatenating unrelated digits."""
    if raw is None or isinstance(raw, bool):
        return None
    if isinstance(raw, int):
        return raw if raw >= 0 else None
    text = str(raw).replace(",", "").strip()
    if not text or not _NONNEG_INT_RE.fullmatch(text):
        return None
    return int(text.split(".", 1)[0])


def parse_row_filled_qty(row: Mapping[str, Any] | None) -> int | None:
    """Extract cumulative filled quantity from a WH6 order row; return None if missing or invalid."""
    if not row:
        return None
    for key in FILLED_QTY_COLUMNS:
        if key not in row:
            continue
        raw = row.get(key)
        if raw is None or not str(raw).strip():
            continue
        return parse_wh6_nonneg_int(raw)
    return None
