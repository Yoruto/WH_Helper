"""Chinese translations and badge mapping for Strategy Core decision reasons."""

from __future__ import annotations

ENTRY_MESSAGES: dict[str, str] = {
    "NORMAL_ENTRY": "普通开仓信号成立",
    "CONTINUATION_ENTRY": "早盘延续开仓信号成立",
    "GEOMETRY_BLOCK": "日内振幅超出开仓上限 (振幅 ≥ 2×开仓偏移 − 止损偏移)",
    "WAITING_FRESH_QUOTE": "等待实时行情",
    "OPENING_WAIT": "处于开盘后禁开观察期",
    "AUCTION_DISABLED": "集合竞价期间暂停普通开仓",
    "CLOSE_ENTRY_WINDOW": "临近收盘，停止新增开仓",
    "OUTSIDE_SESSION": "当前不在交易时段",
    "QUOTE_AGE": "报价年龄超过配置上限，暂停开新仓",
    "QUOTE_UNAVAILABLE": "缺少有效行情报价",
    "MORNING_OPEN_PRICE_UNAVAILABLE": "缺少早盘开盘价，等待有效开盘行情",
    "MORNING_OPEN_GAP_BLOCK": "早盘开盘跳空超过配置阈值，本次跳过开仓",
    "OFFSETS_UNAVAILABLE": "开仓、止损或止盈偏移无效",
    "TAKE_PROFIT_OUTSIDE_LIMIT": "理论止盈价超出涨跌停范围",
    "QUOTE_NEAR_LIMIT": "最新价接近涨跌停板，暂停开仓",
    "ENTRY_THROTTLED": "同向开仓触发间隔过短 (1 秒节流)",
    "BAR_CONSUMED": "当前分钟的开仓机会已消耗",
    "CHASE_CAP_EXCEEDED": "报单价超出追价上限",
    "NO_CHASE_AFTER_ACT": "行情已越过不追价线，本次跳过开仓",
    "TRIGGER_NOT_REACHED": "价格尚未到达多/空触发线",
    "POSITION_OR_ENTRY_PENDING": "已有策略持仓或开仓委托待确认",
    "DAY_STOP": "当日已停止开仓",
    "DAILY_TARGET_LIMIT": "已达当日开仓目标次数上限，当日停开",
    "DAILY_ORDER_LIMIT_REACHED": "已达每日最大报单次数上限",
    "EXPIRY_ENTRY_BLOCK": "合约临近到期，停止开新仓",
    "HYSTERESIS_NOT_READY": "首分钟贴线滞回未就绪，等待反向回撤确认",
    "STOP_COOLDOWN": "止损后同向冷却中，本次不开仓",
    "STOP_TRIGGER_UNCHANGED": "触发价未更新，跳过同向再次开仓",
    "ACTIVE_SYMBOL_LIMIT": "已达同时持仓品种数上限，跳过开仓",
    "FUNDS_UNAVAILABLE": "资金或保证金字段不足，无法计算手数",
    "INSUFFICIENT_MARGIN": "可用资金或保证金不足，跳过开仓",
    "ORDER_QUANTITY_UNSUPPORTED": "下单手数不符合合约委托要求",
    "OPEN_LIMIT_EXCEEDED": "超出交易所日内开仓限额",
    "SYMBOL_DISABLED": "该合约当前已停用开仓",
    "PENDING_ORDER_ACTIVE": "存在在途委托等待成交或确认",
    "PENDING_TIMEOUT_CANCEL": "挂单超时，正在自动撤单",
    "HOLD_PROTECT": "持仓保护监控中（未触发止损/止盈/移动止盈）",
    "PROTECTION_ACTIVATED": "80% 利润保护已激活，锁定最低留利线",
    "PROTECTED_FLOOR": "触发 80% 利润保护留利线，平仓锁利",
    "STOP_LOSS": "触发止损线，执行平仓",
    "TAKE_PROFIT": "触发止盈线，执行平仓",
    "TRAILING_STOP": "触发移动回撤止盈，执行平仓",
    "PARTIAL_STAGE_1": "触发第一档半仓减仓",
    "PARTIAL_STAGE_2": "触发第二档半仓减仓",
    "SCHEDULED_CLOSE": "到达收盘强平窗口，执行自动平仓",
    "CONVERGE_EXCESS_POS": "事实持仓与目标不一致，正在收敛平仓",
    "TTL_OPEN_COOLDOWN": "未确认开仓超时释放后防重冷却中",
    "EXIT_RETRY": "保护平仓剩余目标继续重试",
    "EXIT_RETRY_COOLDOWN": "平仓重试冷却中，稍后继续",
    "TRADING_BREAK": "当前处于休盘时段，暂停发单",
    "REJECT_COOLDOWN": "连续拒单/废单冷却中，暂停开仓",
    "PENDING_OCCUPANCY_UNCONFIRMED": "前笔开仓委托尚未反映至账户，暂缓新开仓",
    "ACCOUNT_NOT_READY": "账户资金/风险度/持仓/委托未完整可读，暂停开仓",
    "CLOCK_TASK_NO_FRESH_TICK": "时钟检查无新行情，仅处理退出与撤单",
    "CALENDAR_COVERAGE_UNKNOWN": "交易日历覆盖无效或不完整，禁止开仓",
}


def format_reason_text(reason: str | None) -> str:
    """Translate an internal strategy reason code into clear Chinese."""
    if not reason:
        return "等待行情驱动策略计算"
    return ENTRY_MESSAGES.get(reason, reason)


def status_badge_for_decision(
    *,
    enabled: bool,
    engine_running: bool,
    reason: str | None,
    has_position: bool,
    has_pending: bool,
    day_stop: bool,
    protected: bool = False,
) -> tuple[str, str]:
    """Return (badge_label, tone) for the market table and strategy explanation header."""
    if not enabled and not has_position and not has_pending:
        return ("已停用", "idle")
    if has_pending or reason in {"PENDING_ORDER_ACTIVE", "PENDING_TIMEOUT_CANCEL", "EXIT_RETRY", "CONVERGE_EXCESS_POS"}:
        return ("平仓待确认" if has_position else "委托待确认", "warn")
    if has_position:
        if protected or reason == "PROTECTION_ACTIVATED":
            return ("价格保护中", "protect")
        return ("保护中" if engine_running else "持仓待启动", "protect" if engine_running else "warn")
    if day_stop or reason in {"DAY_STOP", "DAILY_TARGET_LIMIT", "DAILY_ORDER_LIMIT_REACHED", "EXPIRY_ENTRY_BLOCK"}:
        return ("当日停开", "warn")
    if not engine_running:
        return ("等待启动", "idle")
    if reason in {"GEOMETRY_BLOCK", "OPENING_WAIT", "AUCTION_DISABLED", "CLOSE_ENTRY_WINDOW", "OUTSIDE_SESSION"}:
        return ("窗口/过滤", "idle")
    if reason in {"NORMAL_ENTRY", "CONTINUATION_ENTRY"}:
        return ("触发开仓", "protect")
    return ("等待触发", "wait")
