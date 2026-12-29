# WH_Helper v0.7 规划方案：DeepSeek 全能受控自治运维体系

> **状态**：M1–M5 已全部落地并通过离线回归、DeepSeek 实网连通及本机只读巡检验收  
> **前置基线**：`v0.6.3`（[v0.6.0 自动更新与可选 AI 运维基线](../v0.6.0/auto-update-and-ai-supervisor.md)）

返回 [项目交接](../HANDOVER.md) · [系统架构](../architecture.md) · [诊断指南](../diagnostics.md) · [打包与交付](../delivery.md)。

---

## 1. 目标定位与能力跃迁

`v0.7` 将 `WH_Helper` 内置的 DeepSeek 模块从 `v0.6` 的“低频轮询 + 10 个基础重启按钮”升级为**事件驱动、深度可观察、全自动闭环修复、可精准分流**的自治运维代理（Autonomous Ops Agent）：

- **能修的非代码问题全部自动闭环修复并验证**（包括未知非交易弹窗、WH6 窗口/焦点/进程假死与多开、CTP 断连/缓存损坏/主前置故障、路径失效、确定性过期/无效合约、磁盘临时文件堆积）；
- **确实需要修改代码或人工现场介入的问题绝不死循环重试**：明确分流为 `NEEDS_OPERATOR` 或 `NEEDS_CODE_FIX`，并在判定需改代码时自动打包脱敏诊断包与结构化改码工单。

| 维度 | v0.6.3 现状 | v0.7 目标 |
| --- | --- | --- |
| **观察深度** | 仅 40 行最近日志 + 布尔健康标志 | 7 个深度只读观察工具（多源日志检索、策略/合约/到期状态、完整脱敏弹窗正文、WH6 进程/窗口/控件可达性、CTP 连通性、配置健康度） |
| **执行闭环** | 多项动作发 Qt 信号即返回 `ok: True`（Fire-and-Forget） | 主线程同步回执桥 + OODA 闭环（每步验证 Before/After Diff） |
| **处置工具箱** | 10 个工具，遇未知弹窗/CTP 前置故障/过期合约无抓手 | 5 大域 **24 个白名单工具** + 配置自动备份与一键回滚 |
| **模型与分流** | 单一 `deepseek-chat`，无指纹去重，无交互问答 | `deepseek-chat` + `deepseek-reasoner` 分层调度 + 故障指纹记忆 + 三态精准分流 + 工作台交互排障问答 |
| **开箱即用** | 默认关闭，需用户自备 Key | 私有客户绿色包支持内嵌 `.local/ai_supervisor_release.json` → `.local/ai_supervisor.json`（默认 `active_full`），配套每日调用熔断与脱敏隔离 |

---

## 2. 不可违背的安全红线与契约声明

以下边界由本地代码层（`src/workbench/services/ai_supervisor/guardrails.py` 与 `src/bridges/wh6/`）物理锁死，任何 Prompt 或模型输出均无法突破：

1. **物理缺席（永不开放工具）**：下单、撤单、改单、修改策略核心规则/参数、绕过单写者直接覆写 `.local/wh6-bridge/state.json` 跳过已绑定真实委托号的 `UNKNOWN` 挂单、接入实盘、绕过验证码/服务端认证。
2. **全局优先级仲裁**：`自动更新安装/重启` > `用户主动停止/关闭` > `交易发送边界 (WRITE_SEND)` > `确定性恢复` > `AI 自治运维`。
3. **单终端串行铁律**：所有触碰 WH6 窗口/弹窗/UI 的操作必须经由 `WH6Bridge` 单线程 STA `rpa_actor` 串行排队。
4. **模块分层与零阻塞**：
   - `contracts`、`strategy_core`、`bridges` 严禁依赖 `workbench.services.ai_supervisor`（由 `tests/workbench/test_architecture_boundaries.py` 强制校验）；
   - `ai_supervisor` 保持纯 Python 标准库、零 `PySide6`、零新增第三方依赖；
   - 无 Key、断网、DeepSeek 超时或达到每日熔断额度时必须静默降级，绝不阻塞工作台、策略执行、确定性恢复或自动更新。
5. **变更可回滚与隐私脱敏**：自动修改任何配置文件前强制写入 `.local/ai_backups/<timestamp>/`；发往 DeepSeek 的一切上下文、本地审计日志与诊断包均强制脱敏。

> [!WARNING]
> **契约修订声明（v0.7 夜间自治增强）**：
> - [docs/v0.1/bridge-recovery.md](../v0.1/bridge-recovery.md) §6 修订为：交易、风控、认证三类弹窗继续由本地双重硬护栏（黑名单词校验 + 交易按钮拦截 + `hwnd` 实时重读校验）100% 物理拦截；其余未知弹窗（含提示、公告、断线重连、强制版本升级弹窗）在 `active_full` 模式下允许 AI 解析后以“保证程序持续正常运行”为目标自主选择确认或关闭按钮（或 `WM_CLOSE`），并在 `DEGRADED_POPUP` 出现时秒级实时唤醒 AI。
> - 策略状态修复仅允许在 `active_full` 模式下通过受控工具 `repair_strategy_state` 经由 `strategy_core` 单写者通道执行（改前强制写入 `.local/ai_backups/` 备份 + 强制核验新鲜完整 WH6 账户快照，严禁跳过已绑定真实 `order_id` 的活动挂单或清除当日真实风控）。
> - `AISupervisorConfig` 默认启用 `non_trading_silent=True`（与 WH6 Watchdog 一致，覆盖日盘与夜盘 `20:50–02:35`，非交易时段自动巡检与自动事件静默免打扰，人工交互诊断不受影响）。

---

## 3. 核心架构：事件驱动 OODA 闭环 + 分层模型调度

```mermaid
flowchart TD
    T1["实时事件触发\n(未知弹窗/引擎崩溃/CTP断流/批量拒单/超时)"] --> FP["故障指纹与尝试记忆"]
    T2["低频兜底巡检 (10s / 30s持续卡死)"] --> FP
    T3["工作台交互式排障对话"] --> FP

    FP --> MR{"分层模型路由"}
    MR -->|常规诊断/首轮处置/日常问答| M1["Tier 1: deepseek-chat"]
    MR -->|2轮未愈/多源崩溃/改码裁决/深度排查| M2["Tier 2: deepseek-reasoner"]

    M1 & M2 --> GR["本地硬护栏\n(优先级/WRITE_SEND/黑白名单/熔断/备份)"]
    GR --> SB["主线程同步回执桥 (Future + 有界超时)"]
    SB --> ACT["执行白名单工具 (STA rpa_actor / Config / CTP)"]
    ACT --> VER["动作后自动复检 (Before/After Diff)"]

    VER -->|未消除且有预算| FP
    VER -->|验证恢复| O1["SELF_HEALED"]
    VER -->|认证/外网/账号| O2["NEEDS_OPERATOR"]
    VER -->|异常堆栈/UI漂移/多路径失效| O3["NEEDS_CODE_FIX\n(自动导出脱敏诊断包 + 改码报告)"]
```

### 3.1 分层模型路由
- **Tier 1 (`deepseek-chat`)**：默认入口，低延迟原生 Function Calling，处理约 80% 日常运维与普通问答。
- **Tier 2 (`deepseek-reasoner`)**：在以下条件自动升级：
  1. `deepseek-chat` 连续 2 步工具执行后故障指标仍未消除；
  2. 检测到 `crash.log` 未捕获异常堆栈或多子系统并发异常；
  3. 做出 `NEEDS_CODE_FIX` 最终裁决并撰写改码工单前；
  4. 用户在对话界面主动勾选「深度排查」。
- **协议兼容**：`client.py` 扩展支持 `chat_model` / `reasoner_model` 配置、解析脱敏 `reasoning_content` 写入本地审计日志，并在 `deepseek-reasoner` 不支持直接工具调用时回退为“Reasoner 规划 → Chat 执行”。

### 3.2 同步回执桥
- `_WorkbenchRemediationHost` 统一通过 `_invoke_on_main_thread(fn, timeout)` 与 `Future` / `Event` 获取同步执行结果（耗时 UI / I/O 仍运行在 `rpa_actor` 或独立工作线程，绝不卡死 Qt 事件循环），返回 `{ok, action, before, after, elapsed_ms, error_code}`。

---

## 4. 白名单工具箱（5 大域 · 24 个工具）

### 域 A：深度只读观察与快速定位手册（8 个）
1. `get_runtime_health`：增强版健康快照（含 `TerminalPhase`、各合约状态分布、磁盘剩余空间、系统时钟偏移、最近关键事件）。
2. `get_recent_logs`：按来源（`workbench` / `ctp_worker` / `crash` / `ai_remediation`）、关键字、级别截取脱敏日志。
3. `get_blocking_dialogs`：返回所有可见 WH6 弹窗脱敏元数据（`hwnd`、类名、标题、完整正文、按钮文字列表、是否模态、当前 `PopupGuard` 分类）。
4. `inspect_wh6_environment`：枚举 `mytrader_wh.exe` 进程状态（PID/存活/是否无响应/绑定状态）、主窗口状态、`exe_path` 有效性、本机安装探测及关键控件可达性。
5. `inspect_strategy_and_symbols`：只读查看各合约启用状态、到期日校验（复用 `contracts/instruments.py`）、交易时段、最近拒单/未开仓原因、`pending_order` 时长。
6. `probe_ctp_connectivity`：只读检测主前置与 `ctp_front_fallbacks` TCP 连通性/延迟、最近 Tick 时间、ASCII flow 目录读写状态。
7. `inspect_config_health`：检查 `runtime.json` / `symbols.json` / `trade.json` 结构与路径合法性、凭据存在性（绝不输出明文）。
8. `lookup_troubleshooting_guide(topic, error_code, keyword)`：按需查阅内置排障手册（`popup`/`ctp`/`wh6_ui`/`state`/`config`/`crash`/`modules`）与动态复用的 `workbench/error_catalog.py` 全量错误码字典；同时每轮诊断会自动按故障类型注入精炼动态 SOP 卡片与当前错误码速查。

### 域 B：未知非交易弹窗安全处置（1 个）
8. `dismiss_non_trading_dialog(hwnd, method, button_text, reason, suggested_rule)`：
   - 经 STA `rpa_actor` 串行执行，点击前按 `hwnd` **实时重读**标题、正文与进程 PID（防 TOCTOU 竞态）；
   - 标题或正文含任何交易/风控/认证黑名单词（`下单|平仓|撤单|改单|委托|成交|手数|开仓|卖开|买开|资金不足|保证金|强平|异地登录|验证码|密码|账号|实盘|登录失效`）或按钮含交易/认证动作词（`买入|卖出|平仓|撤单|下单|登录|验证`）→ **硬拒绝**；
   - 除交易/风控/认证外的其余未知弹窗（包括提示、公告、断线重连、强制版本升级等），允许 AI 以“保证程序持续正常运行”为目标自主选择弹窗上可见的确认或关闭按钮（或 `WM_CLOSE`）；
   - 关闭后校验 `hwnd` 消失，并将脱敏样本与 `PopupRule` 草案追加至 `.local/ai_popup_suggestions.jsonl`。

### 域 C：环境、进程与行情深度自愈（9 个）
9. `trigger_reconcile_now`（L1，同步回执）
10. `refresh_account_snapshot`（L1，同步回执）
11. `run_wh6_recovery_step`（L1）
12. `reset_wh6_ui_focus`（L1，还原窗口/复位标准交易面板焦点与筛选状态）
13. `sync_wh6_watchlist`（L1，触发 2412 自选列表同步）
14. `restart_ctp_worker(clear_flow_cache)`（L1，支持清理损坏 ASCII flow 缓存后重启只读 `MdApi` 子进程）
15. `switch_ctp_front(front_url, reason)`（L2，仅限切换至 `config/runtime.json` 中 `ctp_front_fallbacks` 白名单内已通过 TCP 探测的地址，备份后切换并验证行情恢复）
16. `cleanup_hung_or_duplicate_wh6`（L2，仅终止经 Win32 核验无响应或非绑定多余模拟终端进程）
17. `restart_wh6_terminal(reason)`（L2，同步等待登录与快照就绪结果）

### 域 D：配置、状态、合约与本地卫生全自动自修（5 个，强制备份可回滚）
18. `repair_wh6_exe_path(detected_path)`：核验本机 `mytrader_wh.exe` 合法性后备份并修复 `runtime.json`。
19. `disable_invalid_or_expired_symbols(contracts, reason)`：**仅允许**禁用经 `contracts/instruments.py` 确定性校验判定为“已过期 / 代码非法 / 重复”的合约（严禁模型凭主观禁用正常有效合约），备份 `symbols.json` 后热重载。
20. `repair_strategy_state(action, contract_id, reason)`：极端故障下经由 `strategy_core` 单写者通道受控修复策略状态（支持 `restore_corrupted_state` / `archive_stuck_pending_order` / `resync_symbol_from_snapshot` / `prune_orphan_or_stale_state`），执行前自动备份 `state.json` 并强制核验新鲜完整 WH6 账户快照，严禁跳过已绑定真实 `order_id` 的活动挂单或清除当日真实风控。
21. `cleanup_stale_local_artifacts`：仅清理超期诊断包与过期临时文件，物理排除 `state.json`、凭据与活动日志。
22. `rollback_last_ai_config_change(backup_id)`：原子回滚 AI 最近一次配置修改并热重载。

### 域 E：兜底、代码缺陷工单与人工协同（3 个）
22. `request_workbench_restart(reason)` / `request_workbench_shutdown(reason)`（保留退出码 `37`/`38` 与熔断；**运行态故障重启安全自动续跑**：仅当重启前策略处于用户已授权运行中时，签发 120s 一次性 `.local/recovery_resume_token.json`，支持受控绿色包 `bootstrap_updater.py` 及独立启动入口 `scripts/run_wh6_workbench.py` 自动拉起，重启后核验模拟终端并通过全部启动安全门禁后自动恢复策略运行；用户主动停止、正常冷启动或自动更新重启绝不自动开启策略）
23. `export_code_fix_report(...)`：自动调用 `diagnostics_bundle.py` 生成脱敏诊断包，并附带 `AI_CODE_FIX_REPORT.md`（故障指纹、已试步骤与回执、日志/堆栈片段、脱敏弹窗/UI 快照、疑似源码模块与修复方向），同步推送钉钉与工作台卡片。
24. `notify_operator(severity, category, summary, advice)`：区分 `SELF_HEALED_SUMMARY` / `NEEDS_OPERATOR` / `NEEDS_CODE_FIX`。

---

## 5. 交付配置、内置默认 Key 与成本熔断策略

1. **备用 CTP 行情前置**：在 `config/runtime.json` 新增 `ctp_front_fallbacks` 白名单列表，供 `probe_ctp_connectivity` / `switch_ctp_front` 使用。
2. **私有客户绿色包开箱即用默认 Key（沿用 `wh6_credentials_release.json` 同构机制）**：
   - **源码仓库零入库**：默认配置与分发专用 Key 存放在开发机 `.local/ai_supervisor_release.json`（已被 `.gitignore` 忽略，严禁提交 Git、严禁打印明文）；
   - **私有绿色包内嵌**：`release/build_green.py` 默认出包（`WH_Helper_v<version>-green-with-sim-account.zip`）检测到 `.local/ai_supervisor_release.json` 时校验并写入包内 `.local/ai_supervisor.json`（默认 `mode="active_full"`）；
   - **脱敏包与热更新隔离**：`build_green.py --without-credentials`、`build_portable.py` 继续排除 `ai_supervisor*.json`；`app-green` 热更新维持零覆盖 `.local/` 约束；
   - **读取优先级与防泄漏**：`AISupervisorConfigStore.load()` 按 `WindowsVault 用户保存 > 环境变量 WH_HELPER_DEEPSEEK_API_KEY > .local/ai_supervisor.json 内置默认 api_key` 解析；`diagnostics_bundle.py` 与 `redact_sensitive_text` 强制排除 `ai_supervisor*.json` 并对 `sk-[A-Za-z0-9_-]{16,}` 打码；
   - **客户端每日预算熔断**：`guardrails.py` 持久化每日调用配额（默认 `max_incidents_per_day = 30`、`max_llm_calls_per_day = 120`、`max_reasoner_calls_per_day = 20`），配合 DeepSeek 控制台月度额度上限将分发 Key 风险锁死在可控区间。

---

## 6. 工作台 UI 升级（保持 `views/` 纯渲染）

在 `src/workbench/views/diagnostics_view.py` 升级「AI 自治运维中心」：
- **模式选择**：`disabled` / `diagnose_only` / `dry_run` / `active_safe` / `active_full`（极致全自动）；
- **状态总览**：当前模式、活跃模型、今日自愈计数、今日 API 预算余量、最近事件分流徽章；
- **交互排障对话面板**：自然语言提问/修复指令 + 快捷问题胶囊 + 「深度排查（Reasoner）」开关；
- **审计时间线与快捷操作**：每次自动变更前后 Diff、配置修改「一键回滚」按钮、`NEEDS_CODE_FIX` 卡片一键打开诊断包与复制改码报告。

---

## 7. 分阶段实施路线图（M1 – M5）

| 里程碑 | 核心范围 | 关键验收点 |
| --- | --- | --- |
| **M1 闭环底座** | 同步回执桥、事件驱动队列、故障指纹记忆、`deepseek-chat`/`reasoner` 分层客户端、`active_full` 与 `.local/ai_backups/` 回滚、Key 三级读取与每日配额熔断 | 离线单测覆盖同步回执超时、Reasoner 升级、配额熔断、配置备份回滚与脱敏打码 |
| **M2 深度观察与弹窗自愈** | 域 A 7 个只读工具 + `WH6Bridge.dismiss_non_trading_dialog_safe` 双重硬校验 + `.local/ai_popup_suggestions.jsonl` 规则草案 | 故障注入验证：普通公告安全关闭；含下单/平仓/资金/验证码弹窗及 `确定` 按钮 100% 硬拦截 |
| **M3 环境/行情/配置自愈** | CTP 探测/清缓存/`ctp_front_fallbacks` 切换、WH6 焦点/自选/僵尸多开清理、`exe_path` 修复、确定性过期合约停用、磁盘清理 | 模拟主前置断开自动切备恢复；过期合约停用+回滚；正常有效合约拒绝对其禁用 |
| **M4 改码工单与交互 UI** | `export_code_fix_report` 集成 `diagnostics_bundle.py`、`diagnostics_view.py` 自治运维中心面板、`build_green.py` 默认 AI 配置内嵌与审计 | `test_architecture_boundaries.py` 全通过；脱敏包与诊断包零 Key 泄漏 |
| **M5 全量回归与实机验收** | 离线故障注入端到端测试、文档合同同步（修订 `bridge-recovery.md` 等）、WH6 模拟盘实机验证（与离线结果分别报告） | 离线回归全绿；WH6 模拟盘实测无交易误操作、无 UI 卡顿、三态分流准确 |
