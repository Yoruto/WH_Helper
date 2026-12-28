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
    "QUOTE_INVALID": "行情质量无效，暂停新增开仓",
    "QUOTE_SOURCE_TIME_MISSING": "行情缺少源时间戳，暂停新增开仓",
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
    "SCHEDULED_CLOSE_COOLDOWN": "尾盘强平处于未确认减仓防重冷却中，暂缓重发",
    "CONVERGE_EXCESS_POS": "事实持仓与目标不一致，正在收敛平仓",
    "TTL_OPEN_COOLDOWN": "未确认开仓超时释放后防重冷却中",
    "EXIT_TTL_COOLDOWN": "保护平仓处于未确认减仓防重冷却中，暂缓重发",
    "EXIT_RETRY": "保护平仓剩余目标继续重试",
    "EXIT_RETRY_WAITING_AVAILABLE": "保护平仓等待终端可平数量恢复",
    "EXIT_RETRY_COOLDOWN": "平仓重试冷却中，稍后继续",
    "EXIT_RETRY_TTL_COOLDOWN": "平仓重试处于未确认减仓防重冷却中，暂缓重发",
    "EXECUTION_STOPPED": "策略未处于运行授权状态，已阻止报撤单",
    "ENTRY_PRICE_CONTEXT_EXPIRED": "开仓限价上下文已过期，已放弃本次意图等待重算",
    "ENTRY_PRICE_BLOCKED": "开仓限价条件不满足（报价/步长/涨跌停或行情状态异常），禁止回退对手价",
    "TRADING_BREAK": "当前处于休盘时段，暂停发单",
    "REJECT_COOLDOWN": "连续拒单/废单冷却中，暂停开仓",
    "PRE_SEND_COOLDOWN": "发单前终端异常冷却中，稍后自动重试",
    "PENDING_OCCUPANCY_UNCONFIRMED": "前笔开仓委托尚未反映至账户，暂缓新开仓",
    "ACCOUNT_NOT_READY": "账户资金/风险度/持仓/委托未完整可读，暂停开仓",
    "CLOCK_TASK_NO_FRESH_TICK": "时钟检查无新行情，仅处理退出与撤单",
    "CALENDAR_COVERAGE_UNKNOWN": "交易日历覆盖无效或不完整，禁止开仓",
    "ACTIVE_OPEN_ORDER_EXISTS": "已存在活动开仓挂单，暂不重复开仓",
    "CLOSED": "行情连接已关闭",
    "CTP_FRONT_URL_MISSING": "缺少行情前置地址配置",
    "CTP_HIGH_LOW_INVERTED": "行情最高价低于最低价，已丢弃异常报价",
    "CTP_LIMITS_INVERTED": "行情涨停价低于跌停价，已丢弃异常报价",
    "CTP_NO_VALID_PRICE": "行情无有效价格，已丢弃异常报价",
    "CTP_UPDATE_TIME_MISSING": "行情缺少时间戳，已丢弃异常报价",
    "FIRST_MINUTE_JUMP_DAY_STOP": "首分钟大幅跳空，触发当日停开",
    "MANUAL_LIMIT_FALLBACK_TOO_FAR": "限价后备价偏离过远，已拦截发单",
    "MANUAL_PRICE_UNAVAILABLE": "缺少有效定价依据，暂无法生成限价单",
    "PENDING_EXIT_CANCEL_OPEN": "持仓触发退出条件，先撤除未成开仓挂单",
    "RECONCILE_NOW": "正在执行账户与委托即时核对",
    "STOP_REQUESTED": "已收到停止指令，正在安全退出",
    "UNMATCHED_OPEN_CANCEL": "已对未匹配的开仓挂单发起撤单",
    "HOLD_POSITIONS_SUSPECT": "持仓快照疑似异常/残缺，本帧暂缓清仓与交易",
    "HOLD_POS_ABSENT_CONFIRMING": "持仓首次缺失，等待下一独立快照确认",
    "HOLD_ACCOUNT_STALE": "账户快照过期或持仓不完整，已保留退出目标并等待重读",
    "HOLD_CLOSE_RESIDUAL_CONFLICT": "全平委托已成交但持仓表仍有残留，已暂缓收敛并等待刷新",
    "HOLD_CLOSE_PLAN_UNALIGNED": "减仓计划已达标但持仓表尚未同步刷新，已暂缓新增平仓并等待核对",
    "HOLD_CLOSE_CONFLICT": "减仓计划或可用数量存在冲突，已暂缓平仓并自动重查",
    "HOLD_NO_AVAILABLE_QTY": "当前终端可平数量不足，已保留退出目标并等待可用量刷新",
    "HOLD_ORDERS_UNAVAILABLE": "委托列表暂不可读，已保留退出目标并等待刷新",
    "HOLD_IDENTITY_CONFLICT": "在途委托存在身份冲突，已暂缓操作并继续核对",
    "HOLD_POST_DRIFT_UNTRACKED_CONFIRMING": "漂移后持仓重现，等待二次确认后处理",
    "HOLD_ADOPT_WAITING_QUOTE": "检测到监控合约未托管持仓，等待实时行情以核验是否符合策略",
    "POSITIONS_SUSPECT_MASS_DROP": "多合约持仓同时缺失且无平仓成交，已暂缓处理",
    "POSITIONS_SUSPECT_MARGIN_MISMATCH": "持仓表为空但仍存在未解释保证金占用，已暂缓处理",
}


# Stable user-facing error/warning codes: internal prefix -> (code, label, hint)
WARNING_CODES: dict[str, tuple[str, str, str]] = {
    "UNTRACKED_POS": (
        "W101",
        "未托管持仓",
        "模拟账户存在该合约持仓，但当前软件无对应记录。常见原因：此前遗留未平仓、切换/重装软件目录，或外部开仓。",
    ),
    "PENDING_AMBIGUOUS": (
        "W102",
        "委托匹配存在歧义",
        "账户里有多笔相似的候选委托，策略正在等待重新核对确认。",
    ),
    "PENDING_UNCONFIRMED": (
        "W103",
        "委托回报尚未确认",
        "策略正在自动查询账户核对，请勿重复手工下单。",
    ),
    "PENDING_UNKNOWN": (
        "W104",
        "委托状态暂不明朗",
        "策略正在自动查询核对委托最终状态。",
    ),
    "STATE_PERSIST_FAILED": (
        "E101",
        "本地状态保存失败",
        "已暂停新开仓以防重复下单，请检查磁盘剩余空间或文件夹写入权限。",
    ),
    "STATE_DRIFT_NO_POS": (
        "W105",
        "本地持仓记录与账户不一致",
        "账户当前已无该方向持仓，策略已同步清理本地记录。",
    ),
    "STATE_DRIFT_NO_POS_PENDING": (
        "W117",
        "持仓首次缺失待二次确认",
        "为防止快照抖动误清空，等待下一张独立快照确认。",
    ),
    "POSITIONS_SUSPECT_MASS_DROP": (
        "W118",
        "持仓快照疑似大面积缺失",
        "已暂缓清仓、新开仓与收敛平仓，将在下一拍自动重读核对。",
    ),
    "POSITIONS_SUSPECT_MARGIN_MISMATCH": (
        "W119",
        "空仓但存在未解释保证金占用",
        "已暂缓清仓、新开仓与收敛平仓，将在下一拍自动重读核对。",
    ),
    "SAME_DIR_EXCESS": (
        "W106",
        "账户持仓多于策略目标",
        "连续确认后策略将按规则自动处理多余部分。",
    ),
    "QTY_SYNC": ("W107", "持仓数量已同步", "已按账户实际持仓数量更新本地显示。"),
    "TARGET_MAX_SHRUNK": ("W108", "持仓目标上限已下调", "已随实际持仓减少而下调，不会自动补开。"),
    "ORDERS_UNAVAILABLE": ("W109", "委托列表暂不可读", "稍后将自动重试读取。"),
    "ACCOUNT_READ_FAILED": ("W110", "账户快照读取失败", "稍后将自动重试读取。"),
    "PENDING_LATE_REBOUND": ("W111", "超时委托出现迟到回报", "已重新绑定到该委托并继续对账跟踪。"),
    "PENDING_TTL_EXPIRED": ("W112", "未确认委托超时已归档", "已进入防重冷却，防止重复下单。"),
    "PENDING_TRADE_SEEN_BLOCK_TTL": ("W113", "发现匹配成交，暂缓释放", "等待账户快照进一步确认。"),
    "UNMATCHED_OPEN_CANCEL": ("W114", "已撤除未匹配的开仓委托", "避免孤立开仓挂单残留。"),
    "ORDER_FILLED_QUANTITY_UNKNOWN": ("W115", "委托已成交数量暂不可读", "已保留未知状态并等待后续快照核对。"),
    "CANCEL_SKIPPED_ZERO_CANCELABLE": ("W116", "委托当前可撤数量为 0，暂缓撤单", "等待柜台状态刷新完成对账。"),
    "CLOSE_RESIDUAL_POS_CONFLICT": (
        "W120",
        "全平后持仓表仍有残留",
        "全平委托已确认成交，但持仓表尚未归零；已暂缓重复平仓并等待终端刷新对齐。",
    ),
    "CLOSE_PLAN_UNALIGNED": (
        "W121",
        "减仓计划待持仓表对齐",
        "本阶段减仓额度已完成，持仓表滞后期间不重复发单，等待自动刷新对齐。",
    ),
    "CLOSE_PLAN_QTY_CONFLICT": (
        "W122",
        "减仓计划数量异常冲突",
        "委托或成交进度与基准仓量存在冲突，已暂缓新增平仓并自动补查委托与成交。",
    ),
    "POSITIONS_UNAVAILABLE": (
        "W123",
        "持仓表暂不可读",
        "持仓表暂未完整可读，稍后将自动重试或切回持仓页读取，期间暂缓开仓与清仓判定。",
    ),
    "ORDER_ID_IDENTITY_CONFLICT": (
        "W124",
        "委托合同号身份冲突",
        "柜台返回委托的合约/买卖/开平与本地记录不一致，已暂缓撤单与平仓并持续核对。",
    ),
    "ORDERS_FILTER_NOT_ALL": (
        "W125",
        "委托筛选未处于「显示全部」",
        "当前未确认委托缺失判定已暂停，待切换显示全部后核对。",
    ),
    "PENDING_UNNUMBERED_VISIBLE": (
        "W126",
        "检测到未编号活动委托",
        "终端可见同向未分配合同号的委托行，已暂缓超时释放并继续等待编号刷新。",
    ),
    "PENDING_TERMINAL_FILL_UNKNOWN": (
        "W127",
        "终态委托成交量不可读",
        "终态委托的已成交手数暂不可读，已保留核对记录且未计入拒单冷却。",
    ),
    "CLOSE_RESERVATION_UNKNOWN": (
        "W128",
        "平仓预留数量暂不明确",
        "存在未明原委托量的在途平仓单，已暂缓新增平仓并等待委托/成交表刷新。",
    ),
    "PENDING_TERMINAL": ("I101", "委托已确认终态", "无需人工操作。"),
    "PENDING_BOUND": ("I102", "委托已绑定合同号", "已进入正常跟踪。"),
    "PENDING_CLEARED_NOT_SENT": ("I103", "委托确认未发出，已清理", "无需人工操作。"),
    "TRADE_SYNCED": ("I104", "成交记录已同步", "无需人工操作。"),
    "STARTUP_INFERRED": ("I105", "已按当日成交恢复风控计数", "启动期已完成当日成交核对。"),
    "PENDING_TERMINAL_BY_TRADES": ("I106", "已通过成交表确认委托终态", "委托表未见该合同号，但成交表已确认全额成交。"),
    "PENDING_PARTIAL_BY_TRADES": (
        "I107",
        "已通过成交表同步部分成交",
        "委托表暂未见该合同号，已按成交表同步部分成交进度。",
    ),
    "OPEN_POS_2410_LAG": (
        "I108",
        "开仓成交后等待持仓表刷新对齐",
        "开仓委托已确认成交但持仓表尚未同步到最新手数，已暂缓下调持仓上限并等待终端刷新。",
    ),
    "UNTRACKED_POS_ADOPTED": (
        "I109",
        "已接管符合策略的监控持仓",
        "启动前已存在的监控合约持仓符合当日策略条件，已按当日触发线接管并纳入止损/止盈保护。",
    ),
}

RECOVERY_ACTION_MESSAGES: dict[str, str] = {
    "IDLE_WAIT_STRATEGY_START": "等待启动策略后自动连接终端",
    "IDLE_NON_TRADING": "当前非交易时段，静默待机中",
    "READ_TIMEOUT_DEGRADED": "账户只读查询超时，正在自动重试",
    "OPERATION_TIMEOUT_RECONCILING": "交易操作超时，正在自动核对账户",
    "DISCONNECT_RETRY_SCHEDULED": "终端连接中断，正在排队自动重连",
    "RELAUNCH_FAILED": "自动拉起终端未成功，稍后自动重试",
    "RETRY_SCHEDULED": "正在排队自动重试",
    "LAUNCH_EXHAUSTED": "自动拉起终端已达失败上限，请手动检查终端后重启工作台",
    "LAUNCH_LOGIN_OK": "终端启动并登录成功",
    "CONNECTED": "已连接到已验证的模拟终端",
    "SAFE_DISMISS_FAILED": "安全弹窗未能自动关闭，正在退避重试",
    "NONE": "正在自动恢复连接与账户状态",
    "BLOCK_AND_ALERT": "检测到阻断弹窗，已停下并告警",
    "CANCEL_BOUNDARY_EXCEPTION": "撤单越过发送边界后异常，已转入自动核对",
    "CANCEL_UNKNOWN_RECONCILING": "撤单结果待确认，正在自动核对",
    "COOLDOWN": "等待重试冷却结束",
    "CORE_RECONCILED": "已完成账户与委托核对",
    "CRITICAL_ALERT_LOGGED": "已记录终端重要告警弹窗",
    "DISCONNECT_RECOVERING": "终端连接中断，正在自动恢复",
    "DISMISS": "已自动关闭安全提示弹窗",
    "HEALTHY": "终端连接与状态正常",
    "LEAVE_FOR_CONFIRM": "保留交易确认弹窗交由下单流程处理",
    "LOCK_BUSY_DEFERRED": "终端界面繁忙，本次操作稍后重试",
    "NAV_RECOVERY_FAILED": "终端界面恢复失败，稍后自动重试",
    "OPERATION_TIMEOUT": "终端操作超时，正在自动检查并核对",
    "PAUSED": "已暂停等待人工处理",
    "REBOUND_AWAITING_SNAPSHOT": "已重新绑定终端，等待刷新完整账户快照",
    "RECONNECTED": "终端已重新连接",
    "RELAUNCHED_AND_LOGGED_IN": "已自动重新启动并登录终端",
    "SNAPSHOT_RECOVERED": "账户快照已恢复正常",
    "SUBMIT_BOUNDARY_EXCEPTION": "报单越过发送边界后异常，已转入自动核对",
    "SUBMIT_UNKNOWN_RECONCILING": "报单结果待确认，正在自动核对",
    "UNEXPECTED_CONFIRM_OBSERVED": "检测到非预期残留交易确认弹窗，已拦截等待处理",
    "UNKNOWN_POPUP_OBSERVED": "检测到未识别弹窗，等待人工查看",
}

ACCOUNT_STATE_SHORT_LABELS: dict[str, str] = {
    "CONNECTED": "已连接",
    "PARTIAL": "部分就绪",
    "NOT_LOGGED_IN": "未登录账户",
    "ACCOUNT_MISMATCH": "账号不匹配",
    "DISCONNECTED": "未连接",
    "UNHEALTHY": "连接异常",
}


def format_recovery_detail(raw: str | None) -> str:
    """Translate internal watchdog last_action / error codes into plain Chinese."""
    text = str(raw or "").strip()
    if not text:
        return "正在自动恢复连接与账户状态"
    if text.startswith("未知弹窗阻塞:"):
        import re

        m = re.search(r"['\"]title['\"]\s*:\s*['\"]([^'\"]+)['\"]", text)
        if m and m.group(1).strip():
            return f"检测到未识别弹窗（{m.group(1).strip()}）"
        return RECOVERY_ACTION_MESSAGES["UNKNOWN_POPUP_OBSERVED"]
    return RECOVERY_ACTION_MESSAGES.get(text, text)


def format_account_state_label(state_value: str | None) -> str:
    """Translate AccountConnectionState value into short Chinese label."""
    text = str(state_value or "").strip().upper()
    return ACCOUNT_STATE_SHORT_LABELS.get(text, text or "未知状态")


def format_warning_text(
    contract_id: str,
    raw_warning: str,
    *,
    is_market_closed: bool = False,
) -> tuple[str, str]:
    """Translate an internal reconciliation/runtime warning into (display_text, tooltip_detail)."""
    raw = str(raw_warning or "").strip()
    prefix = raw.split(":", 1)[0].split("(", 1)[0].strip()
    parts = raw.split(":")
    cid = str(contract_id or "").strip()

    meta = WARNING_CODES.get(prefix)
    if meta is None:
        msg = f"[W999] {cid} 出现未分类告警，请查看日志了解详情" if cid else "[W999] 出现未分类告警，请查看日志了解详情"
        return msg, f"[W999] 原始信息：{cid}({raw})" if cid else f"[W999] 原始信息：{raw}"

    code, label, hint = meta
    if prefix == "UNTRACKED_POS":
        count = parts[2].strip() if len(parts) >= 3 and parts[2].strip() else ""
        qty_desc = f"{count} 条" if count.isdigit() else (parts[1].strip() if len(parts) >= 2 else "")
        qty_part = f" {qty_desc}" if qty_desc else ""
        if is_market_closed:
            display = (
                f"[{code}] {cid} 存在{qty_part}未托管持仓"
                "（当前已休盘/收盘，策略无记录且不会自动处理），请在下个开盘时段到交易终端核对处理"
            )
        else:
            display = (
                f"[{code}] {cid} 存在{qty_part}未托管持仓"
                "（策略无记录；策略运行中将按规则自动收敛平仓，停止时不自动处理，也可在交易终端核对处理）"
            )
    elif prefix == "PENDING_AMBIGUOUS":
        cnt = parts[2].strip() if len(parts) >= 3 else ""
        cnt_part = f"（{cnt} 笔候选）" if cnt else ""
        display = f"[{code}] {cid} {label}{cnt_part}，正在等待自动重新核对"
    elif prefix == "PENDING_UNCONFIRMED":
        display = f"[{code}] {cid} {label}，正在自动查询核对，请勿重复下单"
    elif prefix == "PENDING_UNKNOWN":
        oid = parts[1].strip() if len(parts) >= 2 else ""
        oid_part = f"（合同号 {oid}）" if oid else ""
        display = f"[{code}] {cid} {label}{oid_part}，正在自动核对"
    elif prefix == "STATE_PERSIST_FAILED":
        display = f"[{code}] {cid} {label}，已暂停新开仓，请检查磁盘空间或权限"
    elif prefix == "STATE_DRIFT_NO_POS":
        display = f"[{code}] {cid} {label}，已清理本地记录"
    elif prefix == "SAME_DIR_EXCESS":
        detail = parts[1].strip() if len(parts) >= 2 else ""
        detail_part = f"（{detail}）" if detail else ""
        display = f"[{code}] {cid} {label}{detail_part}，将在确认后自动收敛"
    elif prefix in {"QTY_SYNC", "TARGET_MAX_SHRUNK"}:
        detail = parts[1].strip() if len(parts) >= 2 else ""
        detail_part = f"（{detail}）" if detail else ""
        display = f"[{code}] {cid} {label}{detail_part}"
    elif prefix == "PENDING_TERMINAL":
        oid = parts[1].strip() if len(parts) >= 2 else ""
        status = parts[2].strip() if len(parts) >= 3 else ""
        extra = f"（{oid}: {status}）" if oid and status else (f"（{oid}）" if oid else "")
        display = f"[{code}] {cid} {label}{extra}"
    elif prefix == "PENDING_BOUND":
        oid = parts[1].strip() if len(parts) >= 2 else ""
        status = parts[2].strip() if len(parts) >= 3 else ""
        extra = f"（{oid}: {status}）" if oid and status else (f"（{oid}）" if oid else "")
        display = f"[{code}] {cid} {label}{extra}"
    elif prefix == "STARTUP_INFERRED":
        display = f"[{code}] {cid} {label}（{raw.split(':', 1)[1] if ':' in raw else raw}）"
    elif prefix == "UNMATCHED_OPEN_CANCEL":
        oid = parts[1].strip() if len(parts) >= 2 else ""
        oid_part = f"（合同号 {oid}）" if oid else ""
        cancel_status = parts[2].strip().upper() if len(parts) >= 3 else ""
        if cancel_status == "REJECTED":
            display = f"[{code}] {cid} 尝试撤除未匹配的开仓委托被拒绝{oid_part}"
        elif cancel_status == "UNKNOWN":
            display = f"[{code}] {cid} 未匹配的开仓委托撤单结果待核对{oid_part}"
        elif cancel_status == "FILLED":
            display = f"[{code}] {cid} 未匹配的开仓委托已成交，无需撤单{oid_part}"
        elif cancel_status == "CANCELED":
            display = f"[{code}] {cid} {label}{oid_part}"
        else:
            display = f"[{code}] {cid} {label}{oid_part}" if cid else f"[{code}] {label}{oid_part}"
    else:
        display = f"[{code}] {cid} {label}" if cid else f"[{code}] {label}"

    tooltip = (
        f"[{code} {prefix}] {hint} | 原始信息：{cid}({raw})" if cid else f"[{code} {prefix}] {hint} | 原始信息：{raw}"
    )
    return display, tooltip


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
