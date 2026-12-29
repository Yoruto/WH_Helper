"""Unified user-facing error code catalog and Chinese translators (zero Qt dependencies).

Code ranges:
- E1xx: Account, credentials, login, and terminal identity
- E2xx: WH6 terminal process, UI navigation, popups, and locks
- E3xx: Market data (CTP) and trading calendar
- E4xx: Order execution, cancellation, position, and risk checks
- E5xx: Local config, state persistence, IO, and internal schema
"""

from __future__ import annotations

from dataclasses import dataclass
import json
import re
from typing import Any
from urllib.error import HTTPError, URLError


@dataclass(frozen=True)
class ErrorInfo:
    code: str
    title: str
    advice: str


ERROR_CODES: dict[str, ErrorInfo] = {
    # --- E1xx: Account / credentials / login / connection ---
    "ACCOUNT_MISMATCH": ErrorInfo("E101", "交易账号不匹配", "请确认 WH6 模拟版当前登录的账号与绑定账号一致。"),
    "E_WH6_ACCOUNT_MISMATCH": ErrorInfo("E101", "交易账号不匹配", "请确认 WH6 模拟版当前登录的账号与绑定账号一致。"),
    "E_WH6_NOT_LOGGED_IN": ErrorInfo("E102", "交易终端尚未登录", "请等待自动登录完成，或在 WH6 模拟版中手动登录。"),
    "E_WH6_NOT_SIMULATION": ErrorInfo(
        "E103", "非 WH6 模拟版终端", "本工具仅支持文华财经 6 模拟版，请切换至模拟版终端。"
    ),
    "E_CREDENTIALS_MISSING": ErrorInfo("E104", "缺少模拟账号凭证文件", "请检查 .local/wh6_credentials.json 是否存在。"),
    "E_CREDENTIALS_INVALID": ErrorInfo("E105", "模拟账号凭证格式无效", "请确认凭证文件中已正确填写账号和密码。"),
    "E_INVALID_CREDENTIALS": ErrorInfo("E105", "模拟账号凭证无效", "请检查账号和密码是否正确。"),
    "E_CAPTCHA_REQUIRED": ErrorInfo("E106", "登录需要验证码", "请在 WH6 登录窗口手动完成验证码并登录。"),
    "E_WH6_LOGIN_FAILED": ErrorInfo("E107", "WH6 模拟版登录失败", "请检查账号、密码、网络及终端弹窗提示。"),
    "E_WH6_LOGIN_TRANSIENT": ErrorInfo("E113", "WH6 登录遭遇临时网络/服务异常", "稍后将自动重试登录，无需手动重启。"),
    "E_WH6_LOGIN_TIMEOUT": ErrorInfo("E108", "WH6 模拟版登录超时", "请检查终端窗口是否卡住或网络是否异常，稍后重试。"),
    "E_NOT_CONNECTED": ErrorInfo("E109", "交易连接未建立", "请先确认交易终端已启动并连接成功。"),
    "E_WH6_PAUSED": ErrorInfo("E110", "终端需要人工确认后恢复", "请先处理登录/账号/弹窗提示后再继续。"),
    "E_BRIDGE_SWITCH_BLOCKED": ErrorInfo(
        "E111", "当前无法切换交易通道", "请先停止策略并等待后台刷新完全退出后再切换。"
    ),
    "E_UNKNOWN_BRIDGE": ErrorInfo("E112", "未知的交易通道类型", "请检查 config/runtime.json 中的 bridge 配置。"),
    "E_BRIDGE": ErrorInfo("E113", "交易通道异常", "请检查终端状态及运行日志。"),
    "IDENTITY_UNAVAILABLE": ErrorInfo("E114", "账户或委托身份信息缺失", "暂无法确认归属，已停止危险操作等待核对。"),
    # --- E2xx: WH6 process / UI navigation / popups / locks ---
    "E_WH6_NO_PROCESS": ErrorInfo("E201", "未找到运行中的 WH6 模拟版进程", "点击启动策略或一键启动终端即可自动拉起。"),
    "E_WH6_AMBIGUOUS_PROCESS": ErrorInfo("E202", "检测到多个 WH6 进程", "请关闭多余的文华 6 模拟版窗口，只保留一个。"),
    "E_WH6_EXE_NOT_FOUND": ErrorInfo(
        "E203", "未找到 WH6 模拟版安装路径", "请先安装文华 6 模拟版，或在 config/runtime.json 指定路径。"
    ),
    "E_WH6_DISK_SPACE": ErrorInfo("E204", "磁盘空间不足", "请清理磁盘可用空间后重试。"),
    "E_WH6_LAUNCH_EXHAUSTED": ErrorInfo(
        "E205", "自动拉起终端已达失败上限", "请手动检查 WH6 模拟版能否正常打开，然后重启工作台。"
    ),
    "LAUNCH_EXHAUSTED": ErrorInfo(
        "E205", "自动拉起终端已达失败上限", "请手动检查 WH6 模拟版能否正常打开，然后重启工作台。"
    ),
    "RELAUNCH_FAILED": ErrorInfo("E206", "自动拉起终端失败", "系统将在冷却后自动重试，若持续失败请检查终端。"),
    "E_WH6_LOCK_TIMEOUT": ErrorInfo("E207", "终端界面繁忙（等待超时）", "上一笔界面操作尚未完成，稍后自动重试。"),
    "OPERATION_TIMEOUT": ErrorInfo("E208", "终端操作超时", "系统将自动检查终端状态并重新核对。"),
    "E_WH6_SAFETY": ErrorInfo("E209", "WH6 安全校验未通过", "为保障账户安全已拦截操作，请查看日志详情。"),
    "E_INTENT_EXPIRED": ErrorInfo("E401", "交易意图发送前已失效", "当前已过可交易时段或策略已停止，本次未发单。"),
    "E_UI_BLOCKING_POPUP": ErrorInfo("E210", "终端出现阻断弹窗", "请查看 WH6 窗口中的提示弹窗并手动处理。"),
    "E_UI_NAV_FAILED": ErrorInfo("E211", "终端界面切换失败", "系统将自动重试或等待界面恢复。"),
    "E_UI_NO_PATH": ErrorInfo("E212", "无法定位终端目标界面", "请确认 WH6 模拟版界面布局为默认状态。"),
    "E_UI_UNKNOWN_NODE": ErrorInfo("E213", "未识别的终端界面节点", "请检查 WH6 版本是否受支持。"),
    "E_UI_UNKNOWN_SCREEN": ErrorInfo("E214", "无法识别当前 WH6 界面", "请将 WH6 模拟版切换到主界面并打开账户窗口。"),
    "NAV_FAILED": ErrorInfo("E211", "终端界面切换失败", "系统将自动重试或等待界面恢复。"),
    "NAV_RECOVERY_FAILED": ErrorInfo("E215", "终端界面恢复失败", "系统将自动重试，若持续出现请重启 WH6。"),
    "BUDGET_EXHAUSTED": ErrorInfo("E216", "单次界面操作耗时耗尽", "已停止继续操作并转入自动核对。"),
    "RETRIES_EXHAUSTED": ErrorInfo("E217", "界面操作重试次数耗尽", "请检查 WH6 模拟版窗口是否卡顿或被遮挡。"),
    # --- E3xx: Market data (CTP) / calendar / quotes ---
    "CTP_BINDING_UNAVAILABLE": ErrorInfo("E301", "行情组件不可用", "请确认运行环境已包含 openctp-ctp 行情依赖。"),
    "CTP_FRONT_URL_MISSING": ErrorInfo("E302", "缺少行情前置地址", "请检查 config/runtime.json 中的 ctp_front 配置。"),
    "CTP_UPDATE_TIME_MISSING": ErrorInfo("E303", "行情缺少时间戳", "已丢弃异常报价，等待下一笔有效行情。"),
    "MARKET_DATA_CONFIG_INVALID": ErrorInfo("E304", "行情配置无效", "请检查 config/runtime.json 中的行情参数。"),
    "MARKET_DATA_CONFIG_PATH_INVALID": ErrorInfo("E305", "行情配置文件路径无效", "请检查行情配置文件路径是否正确。"),
    "WORKER_IPC_WRITE_FAILED": ErrorInfo("E306", "行情子进程通信写入失败", "行情子进程可能已退出，系统将自动重启。"),
    "CALENDAR_COVERAGE_UNKNOWN": ErrorInfo("E307", "交易日历覆盖未知", "暂无法确认交易时段，已暂停开新仓。"),
    "CONTRACT_COVERAGE_UNKNOWN": ErrorInfo("E308", "合约交易日历覆盖未知", "暂无法确认该合约交易时段，已暂停开新仓。"),
    "E_CALENDAR_INCOMPLETE": ErrorInfo("E309", "交易日历不完整", "无法安全判断休市/交易时段，请补全交易日历。"),
    "E_CALENDAR_INPUT": ErrorInfo("E310", "交易日历输入格式错误", "请检查交易日历文件格式。"),
    "QUOTE_UNAVAILABLE": ErrorInfo("E311", "行情报价不可用", "等待实时有效报价到达。"),
    "MORNING_OPEN_PRICE_UNAVAILABLE": ErrorInfo("E312", "缺少早盘开盘价", "等待早盘有效开盘行情到达。"),
    "OFFSETS_UNAVAILABLE": ErrorInfo("E313", "开仓/止损/止盈偏移无效", "请检查该合约参数配置。"),
    "PRICE_UNAVAILABLE": ErrorInfo("E314", "价格不可用", "当前无有效报价，暂不发单。"),
    "PRICE_LIMITS_UNKNOWN": ErrorInfo("E315", "涨跌停价格未知", "当前报价缺少涨跌停限制，已暂缓发单。"),
    "PRICE_LIMITS_INVALID": ErrorInfo("E316", "涨跌停价格异常", "当前涨跌停范围无效，已暂缓发单。"),
    "TICK_SIZE_UNKNOWN": ErrorInfo("E317", "最小变动价位未知", "请检查该合约的 tick_size 配置。"),
    "MANUAL_PRICE_UNAVAILABLE": ErrorInfo("E318", "手动定价依据不可用", "请确认当前合约有最新有效行情。"),
    "LEGAL_REPLACEMENT_PRICE_UNAVAILABLE": ErrorInfo("E319", "无可用合规替代价格", "暂无法生成合法限价单。"),
    # --- E4xx: Execution / order / position / risk ---
    "E_WH6_PRE_SEND": ErrorInfo("E401", "下单前校验未通过（未发出）", "本次未向终端发出委托，不会产生未知单。"),
    "PRE_SEND_REJECTED": ErrorInfo("E401", "下单前校验未通过（未发出）", "本次未向终端发出委托。"),
    "E_WH6_SEND_UNCERTAIN": ErrorInfo(
        "E402", "报撤单结果待确认", "请求可能已发出，系统正在持续自动核对，请勿重复下单。"
    ),
    "SEND_RESULT_UNKNOWN": ErrorInfo("E402", "报撤单结果待确认", "系统正在自动核对账户委托与持仓。"),
    "UNKNOWN_TIMEOUT": ErrorInfo("E403", "等待委托结果超时", "系统将自动查询账户核对最终状态。"),
    "ENTRY_TIMEOUT": ErrorInfo("E404", "开仓委托等待超时", "已按超时规则处理。"),
    "E_UNSUPPORTED_INTENT": ErrorInfo("E405", "不支持的买卖/开平组合", "已拦截该委托请求。"),
    "E_ORDER_NOT_FOUND": ErrorInfo("E406", "未找到对应委托", "请刷新账户委托列表确认最新状态。"),
    "E_ORDER_TERMINAL": ErrorInfo("E407", "委托已结束", "该委托已成交、撤单或拒单，无法再次操作。"),
    "E_INVALID_FILL": ErrorInfo("E408", "成交数量异常", "已拦截异常成交更新，请查看日志。"),
    "E_RECONCILE_REQUIRED": ErrorInfo("E409", "尚有未确认委托待核对", "请等待自动核对完成。"),
    "E_CORE_RECONCILE_PENDING": ErrorInfo("E410", "策略内核核对尚未完成", "请等待核对完成后再试。"),
    "E_RECONCILE_UNREADABLE": ErrorInfo("E411", "账户状态不可读，暂无法核对", "稍后将自动重试读取。"),
    "ACCOUNT_READ_FAILED": ErrorInfo("E412", "账户快照读取失败", "稍后将自动重试读取。"),
    "ORDERS_UNAVAILABLE": ErrorInfo("E413", "委托列表暂不可读", "稍后将自动重试读取。"),
    "POSITIONS_UNAVAILABLE": ErrorInfo("E414", "持仓列表暂不可读", "稍后将自动重试读取。"),
    "FUNDS_UNAVAILABLE": ErrorInfo("E415", "账户资金字段不足", "暂无法计算开仓手数，等待完整资金数据。"),
    "PENDING_UNKNOWN": ErrorInfo("E416", "委托状态暂不明朗", "系统正在自动核对账户。"),
    "E_FACT_BARRIER": ErrorInfo("E417", "缺少完整事实数据，已拦截危险操作", "等待完整账户与成交快照后再处理。"),
    "FACT_CONFLICT": ErrorInfo("E418", "账户事实数据存在冲突", "已暂缓操作，等待重新读取核对。"),
    "E_OWNERSHIP": ErrorInfo("E419", "持仓/委托归属校验未通过", "为避免误操作已拦截该动作。"),
    "E_RISK": ErrorInfo("E420", "风控校验未通过", "已按风控规则拦截本次委托。"),
    "E_EXECUTION_INPUT": ErrorInfo("E421", "执行参数不合法", "已拦截该执行请求，请查看日志。"),
    "E_SCOPE": ErrorInfo("E422", "操作超出允许范围", "已拦截越界操作。"),
    # --- E5xx: Config / state / IO / schema ---
    "E_STATE_PERSIST_FAILED": ErrorInfo("E501", "本地状态保存失败", "已暂停新开仓防重复下单，请检查磁盘空间与写权限。"),
    "STATE_PERSIST_FAILED": ErrorInfo("E501", "本地状态保存失败", "已暂停新开仓防重复下单，请检查磁盘空间与写权限。"),
    "E_SYMBOL_CODE": ErrorInfo("E502", "合约代码格式无效", "请输入带月份的合法合约代码（如 ag2702、OI705）。"),
    "E_SYMBOL_EXPIRED": ErrorInfo("E503", "合约已过期", "请改为当前未到期的活跃主力合约。"),
    "E_DECIMAL": ErrorInfo("E504", "数值格式无效", "请检查输入的数字格式。"),
    "E_PRICE_ALIGNMENT": ErrorInfo("E505", "价格未按最小变动价位对齐", "请按合约最小变动价位（tick）调整价格。"),
    "E_QUANTITY": ErrorInfo("E506", "手数不合法", "下单手数必须为正整数。"),
    "E_ID": ErrorInfo("E507", "标识符格式无效", "请检查配置或内部记录。"),
    "E_SEQUENCE": ErrorInfo("E508", "数据序号异常", "请查看运行日志详情。"),
    "E_FRAME": ErrorInfo("E509", "内部数据帧校验失败", "请查看运行日志详情。"),
    "E_SCHEMA": ErrorInfo("E510", "配置或数据结构不兼容", "请检查配置文件格式是否完整。"),
    "E_VERSION": ErrorInfo("E511", "数据版本不受支持", "请检查状态文件版本或升级软件。"),
    # --- E6xx: Optional AI supervisor & controlled remediation guardrails ---
    "E_AI_DISABLED": ErrorInfo("E601", "AI 运维模块未启用", "如需使用请在「AI 运维(可选)」标签页切换运行模式。"),
    "E_API_KEY_MISSING": ErrorInfo("E602", "未配置 DeepSeek API Key", "请在「AI 运维(可选)」保存有效的 API Key。"),
    "E_BUSY": ErrorInfo("E603", "AI 诊断任务正在执行中", "请等待当前诊断完成后再试。"),
    "E_TOOL_NOT_ALLOWED": ErrorInfo("E604", "请求的工具不在白名单内", "已按安全边界硬拦截未授权工具调用。"),
    "E_SHUTTING_DOWN": ErrorInfo("E605", "工作台正在安全退出", "退出阶段禁止执行 AI 恢复或重启动作。"),
    "E_UPDATE_IN_PROGRESS": ErrorInfo("E606", "自动更新优先进行中", "更新阶段已静音 AI 恢复与重启动作。"),
    "E_DIAGNOSE_ONLY": ErrorInfo("E607", "当前为仅诊断模式", "仅允许只读观察，禁止执行恢复或重启。"),
    "E_BUSY_IN_FLIGHT": ErrorInfo("E608", "存在在途发单边界", "为防止制造未知挂单，已拦截中断或重启动作。"),
    "E_NON_RESTARTABLE_ERROR": ErrorInfo(
        "E609", "当前故障不可通过重启修复", "请按告警提示人工处理认证、账号或磁盘/落盘问题。"
    ),
    "E_COOLDOWN": ErrorInfo("E610", "AI 处置动作处于冷却期", "短时间内不重复执行同一恢复动作。"),
    "E_CIRCUIT_BREAKER": ErrorInfo("E611", "AI 自动重启已触发熔断上限", "已停止自动重启，请人工检查现场日志。"),
    "E_TOOL_ERROR": ErrorInfo("E612", "AI 处置工具执行失败", "已安全隔离错误，不影响主程序运行。"),
    "E_CTP_RESTART_UNAVAILABLE": ErrorInfo(
        "E613", "当前无法单独重启行情子进程", "引擎未运行或行情客户端不支持单独重启。"
    ),
    "E_RECOVERY_UNAVAILABLE": ErrorInfo("E614", "当前通道不支持单独恢复步骤", "仅 WH6 通道支持确定性终端恢复步骤。"),
    "E_LAUNCH_UNAVAILABLE": ErrorInfo("E615", "当前通道不支持重启终端", "仅支持可启动的 WH6 模拟终端。"),
    "E_REQUIRES_FULL_AUTONOMY": ErrorInfo(
        "E616", "该工具需要极致全自动模式", "请将 AI 运维模式切换为 Active Full 后再允许该操作。"
    ),
    "E_DAILY_INCIDENT_BUDGET": ErrorInfo(
        "E617", "AI 运维今日事件处置次数已达上限", "已自动静默降级以控制成本，次日自动恢复。"
    ),
    "E_DAILY_LLM_BUDGET": ErrorInfo(
        "E618", "DeepSeek 今日总调用次数已达上限", "已自动静默降级以控制成本，次日自动恢复。"
    ),
    "E_DAILY_REASONER_BUDGET": ErrorInfo("E619", "DeepSeek 深度推理今日次数已达上限", "已自动降级为常规模型继续诊断。"),
    "E_MAIN_THREAD_TIMEOUT": ErrorInfo("E620", "主线程同步回执超时", "工作台界面可能正忙，AI 已安全中止本次同步等待。"),
    "E_SNAPSHOT_FAILED": ErrorInfo("E621", "同步刷新账户快照失败", "终端可能暂不可读，请查看账户连接状态与日志。"),
    "E_SKIPPED": ErrorInfo("E622", "操作已跳过", "工作台正在退出或已有同类操作在进行中。"),
    "E_LAUNCH_FAILED": ErrorInfo("E623", "重启 WH6 模拟终端失败", "请检查 WH6 路径、凭据配置或是否出现人工验证码。"),
    "E_UNKNOWN_ACTION": ErrorInfo("E624", "未知的主线程调度动作", "已安全拦截未识别的内部动作请求。"),
    "E_LOG_SOURCE_INVALID": ErrorInfo("E625", "不支持的日志来源", "仅允许读取受控白名单运行日志文件。"),
    "E_DIALOG_FORBIDDEN": ErrorInfo(
        "E626", "受保护弹窗禁止自动关闭", "命中交易确认或重要风控告警弹窗，严禁 AI 自动关闭。"
    ),
    "E_DIALOG_TRADING_KEYWORD": ErrorInfo(
        "E627", "弹窗包含交易/风控/认证关键词", "为防止误触下单或认证流程，已硬拦截自动关闭。"
    ),
    "E_DIALOG_BUTTON_NOT_ALLOWED": ErrorInfo(
        "E628", "目标弹窗按钮不允许自动点击", "按钮不存在或命中交易/风控/认证动作关键词，已硬拦截。"
    ),
    "E_DIALOG_METHOD_INVALID": ErrorInfo("E629", "不支持的弹窗关闭方式", "仅允许 click_button 或 wm_close。"),
    "E_DIALOG_DISMISS_FAILED": ErrorInfo("E630", "安全关闭弹窗后窗口仍存在", "请人工核对或等待下一轮诊断。"),
    "E_DIALOG_UNAVAILABLE": ErrorInfo("E631", "当前通道不支持安全弹窗关闭", "仅绑定 WH6 模拟终端时可执行弹窗处置。"),
    "E_FRONT_NOT_WHITELISTED": ErrorInfo(
        "E632", "目标行情前置不在白名单内", "仅允许切换至 config/runtime.json 预置的 ctp_front_fallbacks 地址。"
    ),
    "E_FRONT_UNREACHABLE": ErrorInfo("E633", "目标备用行情前置不可达", "TCP 连通性探测失败，已取消切换以防断流。"),
    "E_INVALID_WH6_EXE": ErrorInfo(
        "E634", "未检测到合法的 WH6 模拟端可执行文件", "仅允许配置本机存在的 mytrader_wh.exe。"
    ),
    "E_SYMBOL_STILL_VALID": ErrorInfo(
        "E635", "目标合约仍有效且未过期，禁止 AI 自动停用", "AI 仅允许停用经确定性校验判定为已过期或非法的合约。"
    ),
    "E_BACKUP_NOT_FOUND": ErrorInfo("E636", "未找到可回滚的配置备份", "当前暂无 AI 自动变更备份记录。"),
    "E_BACKUP_RESTORE_FAILED": ErrorInfo("E637", "配置备份回滚失败", "备份校验未通过或路径越界，请检查本地备份目录。"),
    "E_WATCHLIST_UNAVAILABLE": ErrorInfo("E638", "当前通道不支持自选列表同步", "仅 WH6 模拟通道支持同步自选合约列表。"),
    "E_STATE_REPAIR_INVALID_ACTION": ErrorInfo(
        "E639", "不支持的策略状态修复动作", "仅允许调用白名单内的受控单写者状态修复动作。"
    ),
    "E_STATE_SNAPSHOT_REQUIRED": ErrorInfo(
        "E640", "缺少新鲜完整的账户快照，拒绝修改状态", "请先恢复 WH6 账户快照读取后再执行受控状态修复。"
    ),
    "E_STATE_CONTRACT_NOT_FOUND": ErrorInfo("E641", "状态文件中未找到目标合约", "请核对合约代码后再执行状态修复。"),
    "E_STATE_REAL_ORDER_BOUND": ErrorInfo(
        "E642", "挂单已绑定真实委托号，严禁跳过", "请通过正常撤单与对账流程推进该笔委托至终态。"
    ),
    "E_STATE_ACTIVE_ORDER_EXISTS": ErrorInfo(
        "E643", "账户快照中仍存在活动委托，禁止覆盖状态", "请等待或撤销账户中的活动委托后再同步状态。"
    ),
    "E_STATE_PENDING_TOO_FRESH": ErrorInfo(
        "E644", "挂单待确认时间未满安全阈值，暂不允许归档", "请等待对账窗口充分确认后再决定是否归档。"
    ),
    "E_STATE_PENDING_PRESENT": ErrorInfo(
        "E645", "目标合约仍存在在途挂单，暂不允许重置持仓", "请先完成挂单对账或归档后再同步持仓状态。"
    ),
    "E_STATE_AMBIGUOUS_POSITION": ErrorInfo(
        "E646", "账户同时存在双向持仓，拒绝自动覆写状态", "请人工核对 WH6 持仓方向后再处理。"
    ),
    "E_STATE_NO_BACKUP_OR_SNAPSHOT": ErrorInfo(
        "E647", "无可用状态备份且缺少完整账户快照，拒绝重建", "为防止丢失真实持仓跟踪，已阻止空初始化 state.json。"
    ),
    "E_STATE_CORRUPTED": ErrorInfo(
        "E648", "状态文件损坏无法加载", "请先执行 restore_corrupted_state 从备份或新鲜快照恢复。"
    ),
    "E_ENGINE_NOT_RUNNING": ErrorInfo("E649", "策略引擎当前未在运行", "请使用停机模式状态修复或在启动引擎后重试。"),
    "E_TIMEOUT": ErrorInfo("E650", "受控状态修复执行超时", "策略线程当前较忙，请稍后重试并检查运行日志。"),
    "E_ENGINE_STOPPED": ErrorInfo("E651", "策略引擎已退出，状态修复未执行", "可在停机状态下重新发起状态修复。"),
    "E_RUNBOOK_TOPIC_INVALID": ErrorInfo(
        "E652", "未知的排障手册主题", "仅支持 popup/ctp/wh6_ui/state/config/crash/modules 主题查询。"
    ),
}

EXEC_REASON_MESSAGES: dict[str, str] = {
    "CONFIRMED": "已确认",
    "CONFIRMED_NO_DIALOG": "已确认，无二次弹窗",
    "CONFIRMED_AFTER_CANCEL_CHECK": "撤单检查后已确认",
    "CANCELED": "已撤单",
    "CANCEL_REQUESTED": "已提交撤单请求",
    "UNKNOWN_NO_CONFIRM_DIALOG": "未检测到确认弹窗，结果待核对",
    "ok": "正常",
}

ORDER_STATUS_LABELS: dict[str, str] = {
    "FILLED": "已成交",
    "PARTIAL": "部分成交",
    "SUBMITTED": "已报单",
    "PENDING_SUBMIT": "待报送",
    "CANCEL_REQUESTED": "撤单中",
    "CANCELED": "已撤单",
    "REJECTED": "已拒单",
    "UNKNOWN": "待核对",
    "DRY_RUN": "模拟演练",
}

SIDE_LABELS: dict[str, str] = {
    "BUY": "买",
    "SELL": "卖",
    "LONG": "多",
    "SHORT": "空",
}

OFFSET_LABELS: dict[str, str] = {
    "OPEN": "开仓",
    "CLOSE": "平仓",
    "CLOSE_TODAY": "平今",
    "CLOSE_YESTERDAY": "平昨",
    "CLOSETODAY": "平今",
    "CLOSEYESTERDAY": "平昨",
}

FEED_STATE_LABELS: dict[str, str] = {
    "READY": "就绪",
    "RUNNING": "运行中",
    "CONNECTED": "已连接",
    "SUBSCRIBED": "已订阅",
    "STARTING": "连接中",
    "RECONNECTING": "重连中",
    "STOPPED": "已停止",
    "IDLE": "待机",
    "DEGRADED": "受限",
    "DISCONNECTED": "未连接",
    "ERROR": "异常",
    "UNKNOWN": "未知",
}

_ENGLISH_MSG_PATTERNS: list[tuple[re.Pattern[str], str, str]] = [
    (re.compile(r"Credentials file must define", re.I), "E105", "模拟账号凭证格式无效（缺少账号或密码）"),
    (re.compile(r"Timed out waiting for WH6 simulation login", re.I), "E108", "WH6 模拟版登录超时，请检查窗口或网络"),
    (re.compile(r"Unsupported side/offset combination", re.I), "E405", "不支持的买卖/开平组合"),
    (re.compile(r"Cannot classify current WH6 screen", re.I), "E214", "无法识别当前 WH6 界面"),
    (re.compile(r"Unknown popup encountered", re.I), "E210", "终端出现未识别弹窗"),
    (re.compile(r"Critical alert matched", re.I), "E210", "终端出现重要告警弹窗"),
    (re.compile(r"Navigation expected .* landed on", re.I), "E211", "终端界面切换未到达目标页"),
    (re.compile(r"No UI navigation path", re.I), "E212", "无法定位终端目标界面"),
    (re.compile(r"Unknown UI node", re.I), "E213", "未识别的终端界面节点"),
    (re.compile(r"process PID not found", re.I), "E201", "WH6 进程已退出"),
]


def _has_cjk(text: str) -> bool:
    return any("\u4e00" <= ch <= "\u9fff" for ch in text)


def translate_error_code(code: str | None) -> ErrorInfo | None:
    """Look up structured ErrorInfo by internal code."""
    if not code:
        return None
    return ERROR_CODES.get(str(code).strip())


def translate_exception(exc: BaseException, *, default_code: str = "E599") -> str:
    """Format any exception into user-friendly Chinese with a stable error code."""
    raw_code = getattr(exc, "code", None)
    raw_msg = str(exc).strip()
    if raw_code:
        info = translate_error_code(str(raw_code))
        if info is not None:
            if raw_msg and _has_cjk(raw_msg):
                return f"[{info.code}] {info.title}：{raw_msg}"
            return f"[{info.code}] {info.title}（{info.advice}）"
    if isinstance(exc, PermissionError):
        return f"[E512] 没有访问或写入权限，请检查目录权限或文件是否被占用"
    if isinstance(exc, FileNotFoundError):
        return f"[E513] 未找到所需文件，请检查路径是否存在"
    if isinstance(exc, json.JSONDecodeError):
        return f"[E514] 配置文件 JSON 格式损坏（第 {exc.lineno} 行）"
    if isinstance(exc, (TimeoutError,)):
        return f"[E208] 操作超时，请检查网络或终端是否响应"
    if isinstance(exc, HTTPError):
        return f"[E320] 网络请求失败（HTTP {exc.code}），请稍后重试"
    if isinstance(exc, URLError):
        return f"[E321] 无法连接行情/网络接口，请检查网络"
    if isinstance(exc, OSError):
        return f"[E515] 系统文件或网络错误：{raw_msg or type(exc).__name__}"
    for pattern, code, cn_msg in _ENGLISH_MSG_PATTERNS:
        if pattern.search(raw_msg):
            return f"[{code}] {cn_msg}"
    if raw_msg and _has_cjk(raw_msg):
        return raw_msg
    return f"[{default_code}] 操作异常，请查看诊断日志（{type(exc).__name__}）"


def translate_order_status(status: Any) -> str:
    """Translate OrderStatus enum or string into Chinese."""
    val = str(getattr(status, "value", status) or "").strip().upper()
    return ORDER_STATUS_LABELS.get(val, val or "未知")


def translate_side(side: Any) -> str:
    val = str(side or "").strip().upper()
    return SIDE_LABELS.get(val, str(side or "--"))


def translate_offset(offset: Any) -> str:
    val = str(offset or "").strip().upper()
    return OFFSET_LABELS.get(val, str(offset or "--"))


def translate_feed_state(state: Any) -> str:
    val = str(state or "").strip().upper()
    return FEED_STATE_LABELS.get(val, val or "未知")


def translate_exec_reason(reason: str | None) -> str:
    """Translate execution/cancel result reason strings into clear Chinese."""
    raw = str(reason or "").strip()
    if not raw:
        return ""
    if raw in EXEC_REASON_MESSAGES:
        return EXEC_REASON_MESSAGES[raw]
    if raw.startswith("UNKNOWN_STATUS:"):
        detail = raw.split(":", 1)[1].strip()
        return f"返回未识别状态「{detail}」，转入自动核对" if detail else "返回未识别状态，转入自动核对"
    if raw.startswith("UNKNOWN_POPUP:"):
        detail = raw.split(":", 1)[1].strip()
        if "title=" in detail:
            title = detail.split("title=", 1)[1].strip()
            return f"终端出现未识别弹窗「{title}」"
        return "终端出现未识别弹窗，请查看 WH6 窗口"
    if raw.startswith("INTENT_EXPIRED:"):
        return "操作前意图已过期，未向终端发出"
    for pattern, _code, cn_msg in _ENGLISH_MSG_PATTERNS:
        if pattern.search(raw):
            return cn_msg
    return raw


def translate_exec_result(status: Any, reason: str | None) -> str:
    """Format execution status + reason into readable Chinese."""
    st_cn = translate_order_status(status)
    r_cn = translate_exec_reason(reason)
    return f"{st_cn}（{r_cn}）" if r_cn else st_cn
