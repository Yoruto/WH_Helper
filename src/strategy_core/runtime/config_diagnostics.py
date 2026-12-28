"""Pure configuration combination diagnostics (zero-Qt) for GUI and CLI."""

from __future__ import annotations

from decimal import Decimal, InvalidOperation
from typing import Any, Mapping, Sequence

from contracts.instruments import validate_symbol_metadata, validate_symbol_min_open_volume
from strategy_core.runtime.context_helpers import default_trade_settings
from strategy_core.scheduling.calendar import TradingCalendar


def _to_decimal(value: Any, default: Decimal = Decimal("0")) -> Decimal:
    if value is None or value == "":
        return default
    try:
        dec = Decimal(str(value))
    except (InvalidOperation, ValueError):
        return default
    return dec if dec.is_finite() else default


def _to_int(value: Any, default: int = 0) -> int:
    if value is None or value == "":
        return default
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def diagnose_config_combinations(
    trade: Mapping[str, Any],
    symbols: Sequence[Mapping[str, Any]],
    *,
    calendar: TradingCalendar | None = None,
    calendar_load_failed: bool = False,
) -> list[dict[str, Any]]:
    """Inspect valid config combinations and report non-blocking semantic diagnostics.

    Does not mutate inputs or alter any strategy execution rules.
    """
    diags: list[dict[str, Any]] = []
    effective_trade: dict[str, Any] = default_trade_settings() | dict(trade or {})

    # 1) Continuation/chase window completely shadowed by opening wait without exemption (R23).
    # In transition.py, continuation wait uses `0 <= wait < wait_sec` while chase window uses
    # `0 <= elapsed <= chase_sec`, so the intersection is empty strictly when wait_min > chase_min.
    cont_enabled = bool(effective_trade.get("continuation_entry", True))
    no_open_after = bool(effective_trade.get("no_open_after_open", False))
    exempt_cont = bool(effective_trade.get("continuation_ignore_no_open", False))
    wait_min = _to_decimal(effective_trade.get("no_open_after_open_minutes"), Decimal("5"))
    chase_min = _to_decimal(effective_trade.get("chase_window_minutes"), Decimal("1"))
    if cont_enabled and no_open_after and not exempt_cont and chase_min > 0 and wait_min > chase_min:
        diags.append(
            {
                "code": "CONTINUATION_WINDOW_UNREACHABLE",
                "level": "warning",
                "message": (
                    f"延续开仓在当前时间窗口内不会触发（开盘前 {wait_min} 分钟禁开，"
                    f"追价/延续窗口仅 {chase_min} 分钟且未设置豁免）"
                ),
                "contracts": [],
            }
        )

    # 2) month_stop_days enabled without a complete trading calendar (R24).
    month_stop_days = _to_int(effective_trade.get("month_stop_days"), 0)
    if month_stop_days > 0:
        if calendar_load_failed:
            diags.append(
                {
                    "code": "TRADING_CALENDAR_COVERAGE_INCOMPLETE",
                    "level": "warning",
                    "message": (
                        f"已开启月停规则 (month_stop_days={month_stop_days})，但配置的交易日历加载失败，"
                        "当前保持 fail-closed 保护"
                    ),
                    "contracts": [],
                }
            )
        elif calendar is None or not calendar.is_complete:
            reason = "未配置交易日历" if calendar is None else "交易日历覆盖不完整"
            diags.append(
                {
                    "code": "TRADING_CALENDAR_COVERAGE_INCOMPLETE",
                    "level": "warning",
                    "message": (f"已开启月停规则 (month_stop_days={month_stop_days})，但{reason}，月停规则暂未生效"),
                    "contracts": [],
                }
            )

    # 3) min_days_to_expiry enabled with contracts missing expiry metadata (R24).
    min_expiry_days = _to_int(effective_trade.get("min_days_to_expiry"), 0)
    if min_expiry_days > 0:
        missing_contracts: list[str] = []
        for sym in symbols:
            if not sym.get("enabled", True):
                continue
            cid = str(sym.get("contract_id") or sym.get("ctp_code") or "").strip()
            if not cid:
                continue
            if not sym.get("expiry_date") and sym.get("days_to_expiry") is None:
                missing_contracts.append(cid)
        if missing_contracts:
            diags.append(
                {
                    "code": "EXPIRY_DATA_MISSING",
                    "level": "warning",
                    "message": (
                        f"已开启临近交割禁开 (min_days_to_expiry={min_expiry_days})，"
                        f"以下合约缺少 expiry_date/days_to_expiry：{', '.join(missing_contracts)}"
                    ),
                    "contracts": missing_contracts,
                }
            )

    # 4) max_quote_age_seconds disabled (0).
    max_quote_age = _to_decimal(effective_trade.get("max_quote_age_seconds"), Decimal("0"))
    if max_quote_age <= 0:
        diags.append(
            {
                "code": "QUOTE_AGE_LIMIT_DISABLED",
                "level": "info",
                "message": "行情最大延迟限制未启用 (max_quote_age_seconds=0)",
                "contracts": [],
            }
        )

    # 5) Fixed lot vs max_risk_ratio scope clarification (R27).
    fixed_contracts: list[str] = []
    for sym in symbols:
        if not sym.get("enabled", True):
            continue
        cid = str(sym.get("contract_id") or sym.get("ctp_code") or "").strip()
        if _to_int(sym.get("order_volume"), 0) > 0 and cid:
            fixed_contracts.append(cid)
    if fixed_contracts:
        diags.append(
            {
                "code": "FIXED_LOT_RISK_RATIO_SCOPE",
                "level": "info",
                "message": (
                    "固定手数合约当前仅受可用资金、每手保证金与 max_volume 约束，"
                    "max_risk_ratio 与风险预算仅在自动算量 (order_volume=0) 时生效"
                ),
                "contracts": fixed_contracts,
            }
        )

    # 6) Instrument tick_size / multiplier mismatch against standard exchange specs (non-mutating warning).
    meta_mismatches: list[dict[str, Any]] = []
    for sym in symbols:
        if not sym.get("enabled", True):
            continue
        meta_mismatches.extend(validate_symbol_metadata(sym))
    if meta_mismatches:
        mismatch_contracts = sorted({str(m["contract_id"]) for m in meta_mismatches})
        details_text = "；".join(
            f"{m['contract_id']} {m['field']}(配置={m['configured']}, 标准={m['expected']})"
            for m in meta_mismatches[:6]
        )
        diags.append(
            {
                "code": "INSTRUMENT_META_MISMATCH",
                "level": "warning",
                "message": f"检测到合约规格与交易所标准不一致（已保留原配置，请核对）：{details_text}",
                "contracts": mismatch_contracts,
                "mismatches": meta_mismatches,
            }
        )

    # 7) Exchange minimum opening order volume check (e.g. GFEX.ps requires >= 5 lots to open).
    below_min_open: list[dict[str, Any]] = []
    for sym in symbols:
        if not sym.get("enabled", True):
            continue
        item = validate_symbol_min_open_volume(sym)
        if item is not None:
            below_min_open.append(item)
    if below_min_open:
        contracts = sorted({str(m["contract_id"]) for m in below_min_open})
        details_text = "；".join(
            f"{m['contract_id']}(配置={m['configured']}手, 最小开仓={m['min_open_volume']}手)" for m in below_min_open
        )
        diags.append(
            {
                "code": "ORDER_VOLUME_BELOW_EXCHANGE_MIN",
                "level": "warning",
                "message": (
                    f"以下合约固定开仓手数低于交易所最小开仓下限，开仓时将自动按最小开仓手数提交"
                    f"（请确认资金与风险上限充足）：{details_text}"
                ),
                "contracts": contracts,
            }
        )

    return diags
