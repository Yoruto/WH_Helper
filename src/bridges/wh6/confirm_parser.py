"""Pure WH6 confirmation dialog parsing and order baseline matching helpers."""

from __future__ import annotations

from collections import Counter
from decimal import Decimal
import re
import time
from typing import Any, Sequence

from bridges.wh6.executor_models import (
    _ACTION_EXPECTATIONS,
    _PRICE_MODE_LABELS,
    ConfirmDialogFields,
    OperationStep,
    OrderIntent,
    _parse_decimal_exact,
    _prices_equal,
)
from bridges.wh6.status import parse_wh6_nonneg_int

_CONTRACT_LABEL_RE = re.compile(r"(?:合约(?:代码)?)\s*[:：]?\s*([A-Za-z]{1,4}\d{3,4})(?![A-Za-z0-9])")
_CONTRACT_TOKEN_RE = re.compile(r"(?<![A-Za-z0-9])([A-Za-z]{1,3}\d{3,4})(?![A-Za-z0-9])")
_LOTS_LABEL_RE = re.compile(r"(?:手数|数量|委托量|委托数量)\s*[:：]?\s*(\d+)\s*手?(?!\d)")
_LOTS_UNIT_RE = re.compile(r"(?<!\d)(\d+)\s*手")
_PRICE_LABEL_RE = re.compile(r"(?:价格|委托价|委托价格|出价)\s*[:：]?\s*([^\s,，;；]+)")
_LIMIT_PRICE_RE = re.compile(r"限价\s*[:：]?\s*([0-9]+(?:\.[0-9]+)?)(?![0-9.])")
_DIR_LABEL_RE = re.compile(r"(?:买卖|方向)\s*[:：]?\s*(买(?:多|入)?|卖(?:空|出)?)")
_OFFSET_LABEL_RE = re.compile(r"开平\s*[:：]?\s*(开仓?|平(?:今|昨|仓)?)")
_COMBINED_ACTION_RE = re.compile(r"(买|卖)(?:入|出)?(开|平)(?:仓|今|昨)?")
_ORDER_ID_LABEL_RE = re.compile(r"(?:合同号|委托号)\s*[:：]?\s*([A-Za-z0-9_-]+)")
# Real WH6 Ver6.8.964 confirm dialog line: "sc2701, 588.8, 买, 开, 1手" or "IF2701, 对手价, 卖, 平今, 2手"
_WH6_CSV_CONFIRM_RE = re.compile(
    r"^\s*([A-Za-z]{1,4}\d{3,4})\s*[,，]\s*([^,，]+?)\s*[,，]\s*(买|卖)(?:入|出|多|空)?\s*[,，]\s*(开仓?|平(?:今|昨|仓)?)\s*[,，]\s*(\d+)\s*手?\s*$"
)


def parse_confirm_dialog_fields(texts: Sequence[str]) -> ConfirmDialogFields:
    """Parse WH6 confirmation dialog fields strictly by label/token (never naive substring)."""
    cleaned = [str(t).strip() for t in texts if str(t).strip()]
    title = cleaned[0] if cleaned else ""
    body = cleaned[1:] if len(cleaned) > 1 else list(cleaned)
    body_lines: list[str] = []
    for item in body:
        for sub in item.splitlines():
            s = sub.strip()
            if s:
                body_lines.append(s)

    mode_labels = set(_PRICE_MODE_LABELS.values())
    found_modes: set[str] = set()
    found_prices: set[Decimal] = set()

    def _consume_price_token(raw_val: str) -> None:
        val = raw_val.strip()
        for lbl in mode_labels:
            if lbl in val:
                found_modes.add(lbl)
        # Support pure decimal or wrapped e.g. '对手价(3520.0)' or '限价3520.0'
        num_m = re.search(r"(?<![A-Za-z0-9.])(\d+(?:\.\d+)?)(?![A-Za-z0-9.])", val)
        if num_m:
            dec = _parse_decimal_exact(num_m.group(1))
            if dec is not None:
                found_prices.add(dec)

    # 0) Exact positional match for real WH6 Ver6.8.964 confirm line:
    #    "<contract>, <price_or_mode>, <买|卖>, <开|平|平今|平昨>, <lots>手"
    csv_contracts: set[str] = set()
    csv_dirs: set[str] = set()
    csv_offsets: set[str] = set()
    csv_lots: set[int] = set()
    for line in body_lines:
        m = _WH6_CSV_CONFIRM_RE.match(line)
        if m:
            csv_contracts.add(m.group(1))
            _consume_price_token(m.group(2))
            csv_dirs.add(m.group(3))
            csv_offsets.add("开" if m.group(4).startswith("开") else "平")
            csv_lots.add(int(m.group(5)))

    # 1) Label-value pairs across adjacent Static controls
    pair_map: dict[str, str] = {}
    for idx in range(len(body) - 1):
        key = body[idx].rstrip(":：").strip()
        val = body[idx + 1].strip()
        if key in {
            "合约",
            "合约代码",
            "买卖",
            "方向",
            "开平",
            "手数",
            "数量",
            "委托量",
            "委托数量",
            "价格",
            "委托价",
            "委托价格",
            "出价",
            "合同号",
            "委托号",
        }:
            pair_map.setdefault(key, val)

    # 2) Contract
    contract: str | None = next(iter(csv_contracts)) if len({c.upper() for c in csv_contracts}) == 1 else None
    if contract is None:
        for k in ("合约", "合约代码"):
            if k in pair_map:
                m = _CONTRACT_TOKEN_RE.fullmatch(pair_map[k])
                if m:
                    contract = m.group(1)
                    break
    if contract is None:
        found_contracts: set[str] = set()
        for line in body_lines:
            for m in _CONTRACT_LABEL_RE.finditer(line):
                found_contracts.add(m.group(1).upper())
        if len(found_contracts) == 1:
            contract = next(iter(found_contracts))
    if contract is None:
        token_matches: set[str] = set()
        for line in body_lines:
            if line in {"确定", "取消", "不再提示"}:
                continue
            for m in _CONTRACT_TOKEN_RE.finditer(line):
                token_matches.add(m.group(1))
        if len({t.upper() for t in token_matches}) == 1:
            contract = next(iter(token_matches))

    # 3) Direction & Offset
    dirs: set[str] = set(csv_dirs)
    offsets: set[str] = set(csv_offsets)
    for k in ("买卖", "方向"):
        if k in pair_map:
            v = pair_map[k]
            if v.startswith("买"):
                dirs.add("买")
            elif v.startswith("卖"):
                dirs.add("卖")
    if "开平" in pair_map:
        v = pair_map["开平"]
        if v.startswith("开"):
            offsets.add("开")
        elif v.startswith("平"):
            offsets.add("平")
    for line in body_lines:
        for m in _DIR_LABEL_RE.finditer(line):
            dirs.add("买" if m.group(1).startswith("买") else "卖")
        for m in _OFFSET_LABEL_RE.finditer(line):
            offsets.add("开" if m.group(1).startswith("开") else "平")
        for m in _COMBINED_ACTION_RE.finditer(line):
            dirs.add(m.group(1))
            offsets.add(m.group(2))
    direction = next(iter(dirs)) if len(dirs) == 1 else None
    offset = next(iter(offsets)) if len(offsets) == 1 else None

    # 4) Lots (strict integer, never matches '1' inside '10' or contract/price)
    lots_candidates: set[int] = set(csv_lots)
    for k in ("手数", "数量", "委托量", "委托数量"):
        if k in pair_map:
            m = re.fullmatch(r"(\d+)\s*手?", pair_map[k])
            if m:
                lots_candidates.add(int(m.group(1)))
    for line in body_lines:
        for m in _LOTS_LABEL_RE.finditer(line):
            lots_candidates.add(int(m.group(1)))
        for m in _LOTS_UNIT_RE.finditer(line):
            lots_candidates.add(int(m.group(1)))
    lots = next(iter(lots_candidates)) if len(lots_candidates) == 1 else None

    # 5) Price mode and numeric price
    price_mode: str | None = None
    price_value: Decimal | None = None

    for k in ("价格", "委托价", "委托价格", "出价"):
        if k in pair_map:
            _consume_price_token(pair_map[k])
    for line in body_lines:
        for m in _PRICE_LABEL_RE.finditer(line):
            _consume_price_token(m.group(1))
        for m in _LIMIT_PRICE_RE.finditer(line):
            dec = _parse_decimal_exact(m.group(1))
            if dec is not None:
                found_prices.add(dec)
        for lbl in mode_labels:
            if lbl in line:
                found_modes.add(lbl)

    if len(found_modes) == 1:
        price_mode = next(iter(found_modes))
    if len(found_prices) == 1:
        price_value = next(iter(found_prices))

    # 6) Optional order_id (for cancel confirm dialogs)
    order_id: str | None = None
    for k in ("合同号", "委托号"):
        if k in pair_map and pair_map[k]:
            order_id = pair_map[k]
            break
    if order_id is None:
        for line in body:
            m = _ORDER_ID_LABEL_RE.search(line)
            if m:
                order_id = m.group(1)
                break

    return ConfirmDialogFields(
        title=title,
        contract=contract,
        direction=direction,
        offset=offset,
        lots=lots,
        price_mode=price_mode,
        price_value=price_value,
        order_id=order_id,
    )


def verify_confirm_dialog(
    texts: Sequence[str],
    intent: OrderIntent,
) -> tuple[bool, OperationStep | None, str, ConfirmDialogFields]:
    """Strictly validate all critical fields of an order confirmation dialog.

    Returns ``(ok, earliest_mismatch_step, reason, parsed_fields)``.
    """
    fields = parse_confirm_dialog_fields(texts)
    if "撤单" in fields.title:
        return False, OperationStep.S01_PREPARE, "CONFIRM_DIALOG_IS_CANCEL", fields

    if not fields.contract or fields.contract.upper() != intent.contract.upper():
        return (
            False,
            OperationStep.S02_CONTRACT,
            f"CONFIRM_CONTRACT_MISMATCH:expected={intent.contract},actual={fields.contract}",
            fields,
        )

    if fields.lots is None or fields.lots != intent.lots:
        return (
            False,
            OperationStep.S03_QUANTITY,
            f"CONFIRM_LOTS_MISMATCH:expected={intent.lots},actual={fields.lots}",
            fields,
        )

    if intent.price_mode == "LIMIT":
        exp_price = _parse_decimal_exact(intent.price)
        if exp_price is None or fields.price_value is None or fields.price_value != exp_price:
            return (
                False,
                OperationStep.S04_PRICE,
                f"CONFIRM_PRICE_MISMATCH:expected={intent.price},actual={fields.price_value}",
                fields,
            )
    else:
        exp_label = _PRICE_MODE_LABELS.get(intent.price_mode)
        if fields.price_mode is not None:
            if fields.price_mode != exp_label:
                return (
                    False,
                    OperationStep.S04_PRICE,
                    f"CONFIRM_PRICE_MODE_MISMATCH:expected={exp_label},actual={fields.price_mode}",
                    fields,
                )
        elif fields.price_value is None or fields.price_value <= 0:
            return (
                False,
                OperationStep.S04_PRICE,
                f"CONFIRM_PRICE_UNPARSEABLE:expected_mode={exp_label}",
                fields,
            )

    exp_dir, exp_offset = _ACTION_EXPECTATIONS[intent.action]
    if fields.direction != exp_dir or fields.offset != exp_offset:
        return (
            False,
            OperationStep.S05_ACTION,
            f"CONFIRM_ACTION_MISMATCH:expected={exp_dir}{exp_offset},actual={fields.direction}{fields.offset}",
            fields,
        )

    return True, None, "VERIFIED", fields


def verify_cancel_confirm_dialog(texts: Sequence[str], contract_no: str) -> tuple[bool, str]:
    """Validate a cancel confirmation dialog belongs strictly to canceling the target order."""
    fields = parse_confirm_dialog_fields(texts)
    title_text = str(texts[0]).strip() if texts else ""
    joined = " ".join(str(t).strip() for t in texts if str(t).strip())
    for forbidden_title in ("下单", "平仓", "改单", "开仓"):
        if forbidden_title in title_text:
            return False, f"CANCEL_DIALOG_WRONG_TITLE:{title_text}"
    if fields.offset == "开":
        return False, "CANCEL_DIALOG_IS_OPEN_ORDER"
    if fields.offset == "平":
        return False, "CANCEL_DIALOG_IS_CLOSE_ORDER"
    target_no = contract_no.strip()
    if fields.order_id and fields.order_id.strip() != target_no:
        return False, f"CANCEL_DIALOG_ORDER_MISMATCH:expected={contract_no},actual={fields.order_id}"
    has_cancel_marker = ("撤" in title_text) or ("撤" in joined)
    has_matching_id = bool(fields.order_id and fields.order_id.strip() == target_no)
    if not (has_cancel_marker or has_matching_id):
        return False, "CANCEL_DIALOG_UNVERIFIED_CONTENT"
    return True, "VERIFIED"


def _order_row_side_token(row: dict[str, str]) -> str:
    raw = str(row.get("买卖") or row.get("方向") or "").strip()
    if "买" in raw or raw.upper() == "BUY":
        return "买"
    if "卖" in raw or raw.upper() == "SELL":
        return "卖"
    return ""


def _order_row_offset_token(row: dict[str, str]) -> str:
    raw = str(row.get("开平") or "").strip()
    if "开" in raw or raw.upper() == "OPEN":
        return "开"
    if "平" in raw or "CLOSE" in raw.upper():
        return "平"
    return ""


def _order_row_qty(row: dict[str, str]) -> int | None:
    for key in ("委托量", "委托数量", "手数", "数量"):
        raw = row.get(key)
        if raw is None:
            continue
        cleaned = str(raw).replace(",", "").strip()
        if not cleaned:
            continue
        try:
            return int(float(cleaned))
        except ValueError:
            return None
    return None


def _unassigned_row_signature(row: dict[str, str]) -> str:
    contract = str(row.get("合约") or "").strip().upper()
    side = _order_row_side_token(row)
    offset = _order_row_offset_token(row)
    qty = _order_row_qty(row)
    return f"{contract}|{side}|{offset}|{qty if qty is not None else ''}"


def build_order_baseline(orders: list[dict[str, str]] | None) -> dict[str, Any]:
    """Capture tight S06 pre-submit baseline of known 合同号 IDs and unassigned row counts."""
    known_ids: set[str] = set()
    unassigned_counts: Counter[str] = Counter()
    for row in orders or []:
        cno = str(row.get("合同号") or "").strip()
        if cno:
            known_ids.add(cno)
        else:
            unassigned_counts[_unassigned_row_signature(row)] += 1
    return {
        "known_ids": sorted(known_ids),
        "unassigned_counts": dict(unassigned_counts),
        "captured_at": time.time(),
    }


def _row_matches_intent(row: dict[str, str], contract: str, intent: OrderIntent | None) -> bool:
    if (row.get("合约") or "").strip().upper() != contract.strip().upper():
        return False
    if intent is None:
        return True
    exp_dir, exp_offset = _ACTION_EXPECTATIONS.get(intent.action, ("", ""))
    row_side = _order_row_side_token(row)
    if exp_dir and row_side and row_side != exp_dir:
        return False
    row_offset = _order_row_offset_token(row)
    if exp_offset and row_offset and row_offset != exp_offset:
        return False
    row_qty = _order_row_qty(row)
    if intent.lots > 0 and row_qty is not None and row_qty != intent.lots:
        return False
    return True


def _find_new_matching_rows(
    orders: list[dict[str, str]],
    *,
    contract: str,
    baseline: dict[str, Any],
    intent: OrderIntent | None = None,
) -> tuple[list[dict[str, str]], list[dict[str, str]]]:
    """Return (new_assigned_rows, excess_unassigned_rows) relative to an S06 baseline."""
    before_ids = set(baseline.get("known_ids") or ())
    before_unassigned: Counter[str] = Counter(baseline.get("unassigned_counts") or {})
    assigned_rows: list[dict[str, str]] = []
    seen_unassigned: Counter[str] = Counter()
    excess_unassigned: list[dict[str, str]] = []

    for row in orders:
        cno = str(row.get("合同号") or "").strip()
        if cno:
            if cno not in before_ids and _row_matches_intent(row, contract, intent):
                assigned_rows.append(row)
        else:
            sig = _unassigned_row_signature(row)
            seen_unassigned[sig] += 1
            if seen_unassigned[sig] > before_unassigned.get(sig, 0):
                if _row_matches_intent(row, contract, intent):
                    excess_unassigned.append(row)
    return assigned_rows, excess_unassigned
