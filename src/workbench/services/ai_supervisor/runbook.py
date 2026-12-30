"""Built-in troubleshooting runbook, dynamic SOP card builder, and error-code lookup (zero Qt)."""

from __future__ import annotations

from typing import Any, Iterable, Mapping

from workbench.error_catalog import ERROR_CODES, ErrorInfo

VALID_RUNBOOK_TOPICS: tuple[str, ...] = (
    "popup",
    "ctp",
    "wh6_ui",
    "state",
    "config",
    "crash",
    "modules",
)

_MODULE_QUICK_MAP = (
    "- WH6 弹窗/窗口/读表(2410持仓/2411委托/2412自选): `src/bridges/wh6/` (`bridge.py`, `reader.py`, `executor.py`, `recovery.py`, `ui_tree/popup_guard.py`)\n"
    "- CTP 只读行情(MdApi/flow缓存/前置切换): `src/strategy_core/market/` (`ctp_worker.py`, `ctp_adapter.py`)\n"
    "- 策略状态/对账/单写者修复: `src/strategy_core/state/` (`store.py`, `reconcile.py`, `repair.py`, `close_plan.py`)\n"
    "- 策略调度与交易规则: `src/strategy_core/runtime/runner.py`, `src/strategy_core/dsv/`\n"
    "- 工作台装配/引擎与AI宿主: `src/workbench/app.py`, `src/workbench/services/engine_controller.py`"
)

_DYNAMIC_SOP_SNIPPETS: dict[str, str] = {
    "popup": (
        "【弹窗阻塞 SOP】先 `get_blocking_dialogs` 查看完整标题/正文/按钮 -> "
        "确认不属于交易/风控/认证三类后，以保证程序持续正常运行为目标选择最合适的确认或关闭按钮调 `dismiss_non_trading_dialog`（含提示/重连/强制版本升级弹窗）-> "
        "调 `refresh_account_snapshot` 复检确认弹窗已消失且终端可读。"
    ),
    "ctp": (
        "【CTP 行情异常 SOP】先 `probe_ctp_connectivity` 探测主前置与备用前置延迟 -> "
        "若主前置可达，调 `restart_ctp_worker(clear_flow_cache=True)` 重建行情子进程与 flow 缓存；"
        "若主前置不可达且白名单备用前置可达，调 `switch_ctp_front` 切换并重启行情 -> 复检 `get_runtime_health`。"
    ),
    "wh6_ui": (
        "【WH6 读表降级/超时/进程异常 SOP】先并行或依次 `get_blocking_dialogs` + `inspect_wh6_environment` -> "
        "有非交易弹窗先清窗；窗口最小化或失焦调 `reset_wh6_ui_focus`；发现无响应/多余进程调 `cleanup_hung_or_duplicate_wh6`；"
        "仍异常按阶梯升级：`run_wh6_recovery_step` -> `restart_wh6_terminal` -> 最终兜底 `request_workbench_restart`（策略运行中会自动续跑）。"
    ),
    "state": (
        "【状态对账/卡死 SOP】先 `inspect_strategy_and_symbols` + `trigger_reconcile_now` -> "
        "仅当确认 `state.json` 损坏或无真实委托号的 `pending_order` 长期卡死/僵尸持仓且账户快照明确核实后，调 `repair_strategy_state`（单写者执行并自动备份）；"
        "严禁跳过已绑定真实 `order_id` 的活动挂单。"
    ),
    "config": (
        "【配置/合约/磁盘异常 SOP】先 `inspect_config_health` / `inspect_strategy_and_symbols` -> "
        "WH6 路径失效调 `repair_wh6_exe_path`；确认已过期/非法合约调 `disable_invalid_or_expired_symbols`；"
        "磁盘空间不足调 `cleanup_stale_local_artifacts`；若变更后反而恶化立即 `rollback_last_ai_config_change`。"
    ),
    "crash": (
        "【引擎崩溃/代码异常 SOP】先 `get_recent_logs(source='crash')` 与 `get_recent_logs(source='workbench', level='ERROR')` -> "
        "若为 `state.json` 损坏导致，可先 `repair_strategy_state(action='restore_corrupted_state')`；"
        "若为未捕获 Python 堆栈、UI 控件漂移或反复自愈无效，调 `export_code_fix_report` 并输出 `[TRIAGE:NEEDS_CODE_FIX]`。"
    ),
    "auth": (
        "【认证/身份阻断 SOP】账号不匹配、非模拟盘、凭证无效、验证码、磁盘满或 `STATE_PERSIST_FAILED` 严禁重启，"
        "直接调用 `notify_operator` 给出明确中文处理步骤，输出 `[TRIAGE:NEEDS_OPERATOR]`。"
    ),
}

_RUNBOOK_SECTIONS: dict[str, dict[str, Any]] = {
    "popup": {
        "title": "WH6 弹窗分类与安全处置手册",
        "summary": "除交易、风控、认证三类弹窗物理硬拦截外，其余未知弹窗（含公告、断线提示、强制版本升级）均允许在 active_full 下选择确认或关闭以保证程序持续正常运行。",
        "steps": [
            "1. 调用 `get_blocking_dialogs` 读取目标弹窗 `hwnd`、标题、脱敏正文、按钮列表与 `PopupGuard` 分类。",
            "2. 若正文或标题涉及交易（下单/平仓/撤单/手数/委托）、风控（资金不足/保证金/强平）、认证（验证码/密码/异地登录/实盘），严禁点击，改为 `notify_operator` 并输出 `[TRIAGE:NEEDS_OPERATOR]`。",
            "3. 对其余未知弹窗（如网络重连提示、服务器切换通知、强制版本升级弹窗）：解析按钮语义后，以“保证程序继续正常运行”为目标调用 `dismiss_non_trading_dialog`（优先 `click_button`，若弹窗只有「查看详情」和右上角关闭叉号等无合适确认/关闭按钮，直接使用 `method='wm_close'`，切勿误点「查看详情」）。",
            "4. 若为强制升级且升级后导致 WH6 重启/断开，后续可按 `wh6_ui` 手册重连或拉起 WH6 模拟终端。",
            "5. 关闭后必须调用 `refresh_account_snapshot` 或 `get_runtime_health` 验证恢复；若弹窗反复重现或无法关闭，转人工或导出改码工单。",
        ],
        "keywords": ["弹窗", "popup", "DEGRADED_POPUP", "升级", "确定", "关闭", "TOCTOU", "hwnd"],
    },
    "ctp": {
        "title": "CTP 只读行情与夜盘排障手册",
        "summary": "CTP 行情运行在独立只读 `--ctp-worker` 子进程（仅 MdApi，零下单权限），支持日盘及夜盘（20:50-02:35）。",
        "steps": [
            "1. 调用 `probe_ctp_connectivity` 检查主前置与 `config/runtime.json` 中 `ctp_front_fallbacks` 白名单的 TCP 连通性和延迟，同时查看 ASCII flow 目录读写状态。",
            "2. 主前置 TCP 可达但行情断流/无 Tick/卡在 RECONNECTING：调用 `restart_ctp_worker(clear_flow_cache=True)` 清理损坏的 flow 缓存并重启只读行情子进程。",
            "3. 主前置 TCP 不可达且备用前置可达（active_full）：调用 `switch_ctp_front(front_url=<已测通地址>, reason=...)` 备份并切换前置，随后验证 `feed_state` 恢复为 `RUNNING`/`SUBSCRIBED`。",
            "4. 若全部前置 TCP 均不可达：属于本机外网或模拟前置全线维护（非交易时段 02:35-08:50 / 15:20-20:50 属正常现象），勿盲目重启，调用 `notify_operator` 说明外网/前置状态。",
        ],
        "keywords": ["ctp", "行情", "MdApi", "flow", "前置", "fallback", "DISCONNECTED", "夜盘", "Tick"],
    },
    "wh6_ui": {
        "title": "WH6 模拟终端 UI 控件与分级恢复手册",
        "summary": "WH6 关键表格：2410=持仓表、2411=委托表（需全部委托筛选）、2412=自选合约表；所有 UI 动作经单线程 STA `rpa_actor` 串行执行。",
        "steps": [
            "1. 先调用 `get_blocking_dialogs` 与 `inspect_wh6_environment`，核实进程 PID、是否无响应（hung）、是否多开以及主窗口状态。",
            "2. 存在非交易阻断弹窗：优先按 `popup` 手册处理。",
            "3. 窗口最小化、被遮挡或读表返回空/2411 筛选失败（`OCCLUDED` / `filter probe failed`）：调用 `reset_wh6_ui_focus` 复位窗口焦点和页签，再 `refresh_account_snapshot` 验证。",
            "4. 合约定位失败或自选列表缺失（2412）：调用 `sync_wh6_watchlist` 同步已启用合约。",
            "5. 检测到多余未绑定或无响应（hung）的 `mytrader_wh.exe`：在 active_full 下调用 `cleanup_hung_or_duplicate_wh6`。",
            "6. 轻量动作无效时按梯队升级：`run_wh6_recovery_step` -> `restart_wh6_terminal`（15 分钟限 1 次）-> 最终兜底 `request_workbench_restart`（30 分钟限 1 次、每日限 3 次；策略运行中会自动签发续跑令牌）。",
            "7. 任何时候处于 `WRITE_SEND` 发单边界内，禁止中断、复位或重启。",
        ],
        "keywords": [
            "2410",
            "2411",
            "2412",
            "WH6",
            "焦点",
            "最小化",
            "多开",
            "无响应",
            "hung",
            "自选",
            "读表",
            "OCCLUDED",
        ],
    },
    "state": {
        "title": "策略状态、对账与单写者修复手册",
        "summary": "`strategy_core` 为 `.local/wh6-bridge/state.json` 唯一写入者；日常先对账，仅极端损坏或长期死锁时才调用受控工具 `repair_strategy_state`。",
        "steps": [
            "1. 调用 `inspect_strategy_and_symbols` 查看各合约 `pending_order`、`day_stop`、`position`、`close_plan` 与拒单原因。",
            "2. 首选无破坏性对账：调用 `trigger_reconcile_now`，随后检查 `pending_order` 是否已自然收敛。",
            "3. 若 `state.json` JSON 损坏无法启动/加载：调用 `repair_strategy_state(action='restore_corrupted_state', reason=...)` 从 `.bak` 恢复或基于新鲜完整账户快照重建。",
            "4. 若某合约 `pending_order` 无已绑定真实 `order_id`、持续超过 60s 且 WH6 账户快照确认无活动委托：调用 `repair_strategy_state(action='archive_stuck_pending_order', contract_id=..., reason=...)` 安全归档（未确认 OPEN 自动置 `day_stop=True` 防追开）。",
            "5. 若本地持仓/平仓计划与账户快照长期失步且无在途挂单：调用 `repair_strategy_state(action='resync_symbol_from_snapshot', contract_id=..., reason=...)` 对齐。",
            "6. 若存在已停用合约的孤儿条目或跨交易日残留脏标记（空仓无挂单）：调用 `repair_strategy_state(action='prune_orphan_or_stale_state', reason=...)`。",
            "7. 绝对红线：已绑定真实 `order_id` 的活动挂单严禁跳过；当日真实风控触发的 `day_stop`/`month_stop` 严禁清除。",
        ],
        "keywords": [
            "state",
            "state.json",
            "pending_order",
            "UNKNOWN",
            "day_stop",
            "close_plan",
            "对账",
            "损坏",
            "孤儿",
            "持仓",
        ],
    },
    "config": {
        "title": "配置、合约校验、磁盘清理与回滚手册",
        "summary": "配置拆分为 `config/runtime.json`、`config/trade.json`、`config/symbols.json`；AI 每次自动改配置前均自动写入 `.local/ai_backups/`。",
        "steps": [
            "1. 调用 `inspect_config_health` 与 `inspect_strategy_and_symbols` 检查配置完整性、WH6 路径、磁盘余量及到期合约。",
            "2. WH6 `exe_path` 失效（如 `E203`）：调用 `repair_wh6_exe_path` 自动探测本机合法 `mytrader_wh.exe` 并修复。",
            "3. 存在已过期/格式非法/重复合约导致报错：调用 `disable_invalid_or_expired_symbols`（本地代码会硬拒绝停用正常有效合约）。",
            "4. 磁盘空间不足或临时文件堆积：调用 `cleanup_stale_local_artifacts`（物理保护 `state.json`、凭据与活动日志）。",
            "5. 若 AI 修改配置后健康度未改善或变差：立即调用 `rollback_last_ai_config_change` 原子回滚。",
        ],
        "keywords": [
            "config",
            "runtime.json",
            "symbols.json",
            "trade.json",
            "过期",
            "路径",
            "exe_path",
            "磁盘",
            "回滚",
            "backup",
        ],
    },
    "crash": {
        "title": "异常堆栈分析与改码工单规范",
        "summary": "遇到无法通过运维修复的程序缺陷、未捕获异常或 WH6 改版控件漂移时，应果断分流为 `NEEDS_CODE_FIX`，避免死循环重试。",
        "steps": [
            "1. 调用 `get_recent_logs(source='crash', limit=60)` 与 `get_recent_logs(source='workbench', level='ERROR', limit=60)` 获取完整异常堆栈与前置上下文。",
            "2. 若错误为 `StateStoreError` / JSON 损坏，先按 `state` 手册尝试 `restore_corrupted_state`。",
            "3. 若为代码异常（TypeError/AttributeError/KeyError/断言失败）、WH6 UI 改版控件找不到、或同指纹连续 2 轮多路径自愈仍未恢复：调用 `export_code_fix_report`。",
            "4. 填写 `suspected_modules` 时请参考 `modules` 速查表精确列出疑似源码路径，随后在最终回复首行输出 `[TRIAGE:NEEDS_CODE_FIX]`。",
        ],
        "keywords": ["crash", "traceback", "堆栈", "崩溃", "BUG", "UI_DRIFT", "改码", "工单", "NEEDS_CODE_FIX"],
    },
    "modules": {
        "title": "WH_Helper 源码模块快速定位表",
        "summary": "用于日志溯源及填写 `export_code_fix_report(suspected_modules=...)`。",
        "steps": [
            "WH6 桥接与恢复：`src/bridges/wh6/bridge.py`、`recovery.py`、`watchdog.py`、`launcher.py`、`rpa_actor.py`",
            "WH6 读表与下单执行：`src/bridges/wh6/reader.py`、`executor.py`、`ui_input.py`、`confirm_parser.py`、`watchlist.py`",
            "WH6 弹窗分类与控件树：`src/bridges/wh6/ui_tree/popup_guard.py`、`classifier.py`、`wh6_ui_map.json`",
            "CTP 只读行情：`src/strategy_core/market/ctp_worker.py`、`ctp_adapter.py`、`ctp_market.py`",
            "策略状态与对账：`src/strategy_core/state/store.py`、`reconcile.py`、`close_plan.py`、`repair.py`",
            "策略主循环与 DSV 规则：`src/strategy_core/runtime/runner.py`、`reconcile_coordinator.py`、`src/strategy_core/dsv/`",
            "工作台装配与服务：`src/workbench/app.py`、`src/workbench/services/engine_controller.py`、`account_service.py`、`config_service.py`",
            "AI 自治运维：`src/workbench/services/ai_supervisor/`（`supervisor.py`、`guardrails.py`、`remediators.py`、`runbook.py`）",
        ],
        "keywords": ["module", "模块", "源码", "路径", "src", "定位"],
    },
}


def lookup_error_codes(query: str, *, limit: int = 12) -> list[dict[str, str]]:
    """Lookup error codes dynamically from `workbench.error_catalog.ERROR_CODES`."""
    q = str(query or "").strip()
    if not q:
        return []
    q_upper = q.upper()
    q_lower = q.lower()

    exact: list[dict[str, str]] = []
    partial: list[dict[str, str]] = []
    seen: set[tuple[str, str]] = set()

    for key, info in ERROR_CODES.items():
        if not isinstance(info, ErrorInfo):
            continue
        k_upper = key.upper()
        c_upper = info.code.upper()
        row = {
            "key": key,
            "code": info.code,
            "title": info.title,
            "advice": info.advice,
        }
        sig = (key, info.code)
        if k_upper == q_upper or c_upper == q_upper:
            if sig not in seen:
                seen.add(sig)
                exact.append(row)
        elif (
            q_upper in k_upper or q_upper in c_upper or q_lower in info.title.lower() or q_lower in info.advice.lower()
        ):
            if sig not in seen:
                seen.add(sig)
                partial.append(row)

    combined = exact + partial
    return combined[: max(1, min(20, int(limit)))]


def lookup_troubleshooting_guide(
    *,
    topic: str = "",
    error_code: str = "",
    keyword: str = "",
) -> dict[str, Any]:
    """On-demand read-only troubleshooting guide & error-code catalog lookup."""
    clean_topic = str(topic or "").strip().lower()
    clean_code = str(error_code or "").strip()
    clean_kw = str(keyword or "").strip()

    if not clean_topic and not clean_code and not clean_kw:
        return {
            "ok": True,
            "available_topics": list(VALID_RUNBOOK_TOPICS),
            "topic_summaries": {k: v["title"] for k, v in _RUNBOOK_SECTIONS.items()},
            "hint": "请传入 topic（如 popup/ctp/wh6_ui/state/config/crash/modules）、error_code（如 E208/E642）或 keyword（如 2411/flow/day_stop）进行精准查询。",
        }

    matched_sections: list[dict[str, Any]] = []
    matched_errors: list[dict[str, str]] = []

    if clean_topic:
        sec = _RUNBOOK_SECTIONS.get(clean_topic)
        if sec is None:
            return {
                "ok": False,
                "code": "E_RUNBOOK_TOPIC_INVALID",
                "available_topics": list(VALID_RUNBOOK_TOPICS),
                "message": f"未知排障主题 {topic!r}，可选主题: {', '.join(VALID_RUNBOOK_TOPICS)}",
            }
        matched_sections.append({"topic": clean_topic, **sec})

    if clean_code:
        matched_errors.extend(lookup_error_codes(clean_code, limit=12))

    if clean_kw:
        kw_lower = clean_kw.lower()
        seen_topics = {s["topic"] for s in matched_sections}
        for t_key, sec in _RUNBOOK_SECTIONS.items():
            if t_key in seen_topics:
                continue
            haystack = " ".join(
                [
                    t_key,
                    str(sec["title"]),
                    str(sec["summary"]),
                    " ".join(sec["steps"]),
                    " ".join(sec["keywords"]),
                ]
            ).lower()
            if kw_lower in haystack:
                matched_sections.append({"topic": t_key, **sec})
                seen_topics.add(t_key)

        seen_err = {(e["key"], e["code"]) for e in matched_errors}
        for row in lookup_error_codes(clean_kw, limit=10):
            if (row["key"], row["code"]) not in seen_err:
                matched_errors.append(row)
                seen_err.add((row["key"], row["code"]))

    return {
        "ok": True,
        "query": {"topic": clean_topic, "error_code": clean_code, "keyword": clean_kw},
        "sections": matched_sections[:4],
        "error_codes": matched_errors[:12],
        "found": bool(matched_sections or matched_errors),
    }


def _select_sop_topics(
    trigger_reason: str,
    health: Mapping[str, Any],
    active_error_codes: Iterable[str],
) -> list[str]:
    upper = str(trigger_reason or "").upper()
    codes = {str(c).strip().upper() for c in active_error_codes if str(c).strip()}
    topics: list[str] = []

    def _add(t: str) -> None:
        if t not in topics:
            topics.append(t)

    if health.get("auth_blocked") or (codes & {"E101", "E103", "E104", "E105", "E106", "ACCOUNT_MISMATCH"}):
        _add("auth")
    if health.get("blocking_popup_detected") or "POPUP" in upper or "弹窗" in trigger_reason:
        _add("popup")
    if health.get("engine_crashed") or "CRASH" in upper or "TRACEBACK" in upper:
        _add("crash")
    if "CTP" in upper or "FEED" in upper or str(health.get("feed_state") or "").upper() in {"ERROR", "DISCONNECTED"}:
        _add("ctp")
    if (
        health.get("operation_timed_out")
        or health.get("read_degraded")
        or health.get("launch_exhausted")
        or "ACCOUNT_REFRESH" in upper
        or "BRIDGE_ERROR" in upper
        or "WH6" in upper
    ):
        _add("wh6_ui")
    pending_list = health.get("pending_order_contracts")
    if (
        (isinstance(pending_list, list) and len(pending_list) > 0)
        or "STATE" in upper
        or "RECONCILE" in upper
        or any("STATE" in c for c in codes)
    ):
        _add("state")
    disk_mb = health.get("disk_free_mb")
    if (
        (isinstance(disk_mb, (int, float)) and disk_mb < 512)
        or bool(codes & {"E203", "E204", "E_WH6_EXE_NOT_FOUND", "E_WH6_DISK_SPACE"})
        or "SYMBOL" in upper
        or "CONFIG" in upper
    ):
        _add("config")

    return topics[:2]


def build_dynamic_sop_card(
    trigger_reason: str,
    health: Mapping[str, Any],
    active_error_codes: Iterable[str] = (),
    *,
    mode: str = "active_full",
) -> str:
    """Build a concise, fault-targeted SOP + error-code decoding card for the incident prompt."""
    codes = [str(c).strip() for c in active_error_codes if str(c).strip()]
    selected = _select_sop_topics(trigger_reason, health, codes)
    clean_mode = str(mode or "active_full").strip().lower()

    parts: list[str] = [f"【快速定位手册（动态匹配 SOP｜当前模式：{clean_mode}）】"]
    if clean_mode == "diagnose_only":
        parts.append(
            "【权限约束】当前为 `diagnose_only` 仅诊断模式，仅允许只读观察工具，禁止任何恢复、修改或重启动作；"
            "若问题可自动修复但缺少执行权限，请直接分流并说明需切换至 `active_safe` 或 `active_full`。"
        )
    elif clean_mode != "active_full":
        parts.append(
            f"【权限约束】当前为 `{clean_mode}` 模式，以下 `active_full` 专用工具不可用："
            "`dismiss_non_trading_dialog`、`close_order_small_windows`、`switch_ctp_front`、"
            "`cleanup_hung_or_duplicate_wh6`、`repair_wh6_exe_path`、`disable_invalid_or_expired_symbols`、"
            "`repair_strategy_state`、`cleanup_stale_local_artifacts`、`rollback_last_ai_config_change`。"
            "若问题确实需要上述工具，请勿盲目重试，直接分流并明确指出缺少的权限/接口。"
        )
    if selected:
        for topic in selected:
            snippet = _DYNAMIC_SOP_SNIPPETS.get(topic)
            if snippet:
                parts.append(snippet)
    else:
        parts.append(
            "通用排障顺序：先按症状选用 1-2 个只读观察工具定位根因 -> 选最短有效修复动作 -> "
            "执行后复检验证；遇不熟悉错误码或控件/状态细节可调用 `lookup_troubleshooting_guide` 速查。"
        )

    decoded_lines: list[str] = []
    seen_codes: set[str] = set()
    for raw_code in codes[:6]:
        matches = lookup_error_codes(raw_code, limit=1)
        if matches:
            m = matches[0]
            sig = f"{m['code']}:{m['title']}"
            if sig not in seen_codes:
                seen_codes.add(sig)
                decoded_lines.append(f"- {raw_code} ({m['code']}): {m['title']}｜建议：{m['advice']}")
    if decoded_lines:
        parts.append("【当前错误码速查】\n" + "\n".join(decoded_lines))

    parts.append("【核心源码模块速查】\n" + _MODULE_QUICK_MAP)
    parts.append("提示：如需更细分的排障条目或其它错误码释义，可调用只读工具 `lookup_troubleshooting_guide`。")
    return "\n".join(parts)
