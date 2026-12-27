# 运行时与自动恢复合同

本文汇总 `WH_Helper` 的运行时执行合同与自动恢复机制。详细重建背景、现场案例与整改项见 [docs/v0.1/automatic-runtime-recovery.md](v0.1/automatic-runtime-recovery.md) 及 [docs/v0.1/bridge-recovery.md](v0.1/bridge-recovery.md)。

---

## 1. 核心运行不变量

1. **启动授权与连接准备分离**：工作台默认启动时不开启策略交易，且**不会在未启动策略时自动拉起/登录 WH6**（仅定时连接账号与同步交易软件状态；工作台通过 `auto_relaunch_enabled=False` 门控 `Watchdog` / `RecoveryManager` 的自动拉起与断线重连）。用户点击「启动策略」（或传入 `--auto-start`）后开启 `auto_relaunch_enabled=True` 并进入自动连接/准备/恢复流程，不要求所有账户字段一次性完整才允许启动引擎；自动拉起连续失败达到 `max_launch_failures`（默认 `3` 次）后，抛出 `E_WH6_LAUNCH_EXHAUSTED` 并锁存 `launch_exhausted=True`，**当前工作台生命周期内不再重试拉起**（关闭并重新打开工作台后重置计数；若用户手动打开 WH6，只读监控与同步仍可恢复）。用户主动停止后关闭 `auto_relaunch_enabled=False`，心跳可维持只读状态但不得自动拉起终端或重新授权报撤单。
2. **单终端串行 UI 访问**：同一 WH6 模拟终端任一时刻最多执行一个可能操作交易 UI 的动作。操作超时**不是**旧操作已退出的证据，新操作不得与其并发。
3. **`StateStore` 单写者**：只有 `strategy_core` 通过统一协调路径写入 `state.json`；工作台与应急入口不得直接覆写状态文件。
4. **自动恢复优先**：可恢复的故障（读取失败、窗口最小化、普通已验证通知弹窗、网络波动等）由程序自动退避重试并在条件恢复后自动解除告警，不升级为永久人工暂停。

---

## 2. 自动连接、心跳与退避恢复

涉及源码：[watchdog.py](../src/bridges/wh6/watchdog.py)、[recovery.py](../src/bridges/wh6/recovery.py)、[launcher.py](../src/bridges/wh6/launcher.py)、[window.py](../src/bridges/wh6/window.py)、[ctp_market.py](../src/strategy_core/market/ctp_market.py)。

| 检查项 | 机制 | 恢复方式 |
| --- | --- | --- |
| WH6 进程 / 操作进度 | `Watchdog` 按 `check_interval_seconds`（默认 2.0s）巡检 | 进程退出时自动重启动/重发现 PID、核验模拟账户并重绑窗口与 Executor |
| 交易连接 / 快照 | 周期快照查询 + 恢复后强制刷新 | 窗口最小化或关闭时自动恢复；短暂不可读进入冷却重试 |
| CTP 行情连接 | `--ctp-worker` 回调优先 + 存活巡检 | 断线自动登录、重订阅，必要时重启失效 worker；区分休市/无活跃 Tick 与真正断线 |
| 活动 / 未确认委托 | `MultiSymbolRunner` 时钟任务 + 交易事件触发 | 无新行情 Tick 时仍继续协调与必要撤单/退出任务 |

`config/runtime.json` 中默认恢复配置：

```json
"recovery": {
  "enabled": true,
  "check_interval_seconds": 2.0,
  "max_retries": 3,
  "retry_cooldown_seconds": 5.0,
  "operation_timeout_seconds": 25.0,
  "non_trading_silent": true
}
```

- 单轮重试预算耗尽后进入冷却退避，下一轮继续自动尝试；不将“重试耗尽”作为永久人工暂停的默认终态。
- 遇到明确凭证无效、账户身份不符或验证码等认证阻断时，停止重复认证动作并明确告警，不绕过认证。

---

## 3. 三类操作与超时分级

涉及源码：[bridge.py](../src/bridges/wh6/bridge.py)、[executor.py](../src/bridges/wh6/executor.py)。

| 操作类别 | 超时 / 失败处理 | 是否创建 `UNKNOWN` |
| --- | --- | --- |
| 只读操作（资金、持仓、委托、成交、连接检查） | 标记读取暂不可用，等待旧调用结束并重新查询 | **否**；且不得清除已有未知责任 |
| 明确尚未越过发送边界 | 恢复当前步骤、有限重试或放弃本次意图，下个有效周期重新评估 | **否** |
| 已越过或无法确定是否越过发送边界 | 持久化保留 `pending_order` 责任，自动查询协调，**严禁重放** | **是**（仅限相关操作/合约） |

`Executor` 正常路径：定位目标 → 输入合约 → 输入手数/价格 → 必要读回验证 → 发送 → 获取结果。恢复分支仅在读回校验失败时触发，常见干扰（焦点丢失、合约/手数被修改、剪贴板失败、窗口失效、已知安全通知弹窗）自动修复。

- **平仓持仓行重选保护（`S05_ACTION`）**：WH6 模拟版每次点击持仓行都会将价格框重置为 `'对手价'`；`S05_ACTION` 在调用 `_select_list_row` 前先读取当前选中行，若目标合约与方向已选中则跳过重复点击（`S06_VERIFY` 仍严格复核选中行），防止 `S04_PRICE ↔ S05_ACTION` 循环回退耗尽重试预算。
- **下单/平仓确认弹窗快速核验（`S07_CONFIRM`）**：
  - `order_confirm` 规则覆盖 `操作确认` / `下单确认` / `平仓确认` / `委托确认` / `撤单确认` / `改单确认`，**仍须通过 `verify_confirm_dialog` 全字段精确校验后才点击 `确定`**，绝不盲点且不修改用户“不再提示”设置；
  - 弹窗轮询间隔 `15ms`，命中后立即读回校验（取消固定 `0.15s` 等待），仅在控件尚未渲染完（文本空、缺 `确定` 或目标字段为 `None`）时以 `20ms` 间隔最多重试 `0.25s`；已填充内容的真实不匹配立即点击 `取消`；
  - 用户勾选“不再提示”无弹窗时，`0.25s` 后每 `0.20s` 并发探测委托表（每轮仍先扫弹窗），一旦确认唯一新单已挂出或拒单立即返回 `CONFIRMED_NO_DIALOG`。

---

## 4. `UNKNOWN` 自动协调、短 TTL 释放与目标/事实持仓收敛

涉及源码：[reconcile.py](../src/strategy_core/state/reconcile.py)、[runner.py](../src/strategy_core/runtime/runner.py)、[order_dispatch.py](../src/strategy_core/runtime/order_dispatch.py)。

| 查询事实 | 自动动作 |
| --- | --- |
| 唯一确认的活动委托 | 绑定真实委托 ID，更新状态与累计成交量，退出 `UNKNOWN` 进入正常管理 |
| 已部分成交仍活动 | 按累计量幂等同步，保留剩余责任与已成交持仓保护 |
| 已全部成交 / 已撤销 / 已拒绝 | 先同步真实成交与持仓变化，再结束对应 `pending_order` |
| 有可靠证据明确未发送 | 自动清理该 `pending_order`，后续按最新策略条件重新评估 |
| 无 `order_id` 未确认委托在完整快照下超时不可见 | 满足 `not oid`、无歧义、无新增同向孤立持仓（对 `OPEN`）、（若成交表可读且含 `baseline_order_ids`）无匹配新成交、**连续 2 次完整快照确认**（防登录后短暂空表假阳性；`2412` 隐藏未读时不永久阻塞）且达到短 TTL（未确认/`REDUCE` `8s`，`CALL_RETURNED OPEN` `30s`）时，以 `local_ttl_expiry=True` 归档并进入防重冷却（`OPEN` `60s` / `REDUCE` `8s`）；**严禁伪造 `DEFINITELY_NOT_SENT`** |
| 已绑定真实 `order_id` 但暂未查到 / 查询不完整 / 多候选歧义 | 保留 `pending_order` / `UNKNOWN`，持续自动查询；**不得 TTL 释放** |
| 归档后出现迟到委托或成交 | 立即撤销 `local_ttl_expiry` 并重绑（`PENDING_LATE_REBOUND`），按增量成交幂等更新；对迟到 `OPEN` 置 `day_stop=True`（禁追开，保留止损/止盈/强平保护） |

- **目标持仓 vs 事实持仓分离收敛与持久化减仓计划（`close_plan` / `CONVERGE_EXCESS_POS`）**：
  - 涉及源码：[close_plan.py](../src/strategy_core/state/close_plan.py)、[reconcile.py](../src/strategy_core/state/reconcile.py)、[order_dispatch.py](../src/strategy_core/runtime/order_dispatch.py)、[runner.py](../src/strategy_core/runtime/runner.py)。
  - **三表职责彻底解耦**：`2410` 持仓观察仅更新 `position.actual_qty`（严禁在任何 `REDUCE` 成交、撤单或终态分支中二次扣减 `actual_qty`）；`2411`/`2412`/同步全成/撤单回报/迟到重绑全部通过 `record_close_child_progress()` 单调推进 `close_plan.child_orders` 与 `fills`；策略退出目标通过同周期持久化 `close_plan`（固定基准 `B`、单调收紧目标 `T`、跨子单去重累计成交 `F`、核实外部缩量 `X` 及子单派发仓量上界 `E_ceil`）统一仲裁。
  - **唯一平仓数量公式**：`E = min(max(0, B - F - X), E_ceil)`、`G = max(0, min(E, P) - T)`、`N = min(A, max(0, G - R))`（`R` 按单子单 `orig - max(prev_filled, 2411_filled, 2412_filled)` 跨本地 `pending_order`/`2411`/`expired_pending_orders` 去重）。尾盘强平、保护退出、`EXIT_RETRY` 与异常仓收敛全部经 `evaluate_close_decision()` / `evaluate_excess_convergence()` 授权；路由层传入毛需求 `G` 并硬校验 `sum(routes) <= N`（含 `close_routes` 回退路径与 WH6 `S06` 读回预检）。
  - **全平残仓冲突与旧值回显边界**：全平刚确认（`T == 0, E == 0`）且 `2410` 从未观察到对齐（`0`）时，连续回显旧残仓保持 `HOLD_CLOSE_RESIDUAL_CONFLICT` 只读追查而不盲平；仅在独立新开仓成交或观察到对齐后再出现净增量时触发 `CONVERGE_EXCESS_POS`。
  - **常规异常收敛与 `OPEN` 2410 对齐护栏**：策略持仓显式分离 `target_max_qty`（策略允许持有上限，人工平仓后自动缩减且绝不自动补仓）与 `actual_qty`（账户事实持仓，绝不放大 `target_max_qty`）。每当自有 `OPEN` 成交（同步全成、`2411` 部成/全成、部成撤单、`2412` 终态或迟到重绑）抬高 `target_max_qty` 时，置 `open_aligned_in_2410=False`；在 `2410` 首次追平该期望量之前，严禁因 `2410` 滞后触发 `TARGET_MAX_SHRUNK` 或 `record_external_reduce(inferred=True)`（仅在 `2412` 出现核实的外部平仓成交时立即解除，或超过 `15s` 宽限并连续 2 次独立完整快照确认后放行）。在策略运行（允许执行、非休盘）且持仓/委托表完整、无未对齐减仓冲突时，反向/孤立持仓与连续 2 次完整快照确认的同方向超额持仓（无在途 `OPEN`）扣除活动平仓预留后自动收敛（策略停止时零发单）。
  - **启动期未托管持仓策略匹配接管与非监控合约自动平仓**：
    - 监控清单内存在无本地记录的账户持仓时，在策略运行态先通过 `evaluate_untracked_position_adoption()` 核验是否符合当日策略：须同时满足单向今仓无昨仓（`yesterday_qty == 0`）、合约启用且非 `day_stop`、无漂移/`close_plan`/活动平仓委托、非收盘强平窗口、当日行情已触及该方向触发线且 `|avg_price - theory| <= stop_offset`；启动首拍尚未收到行情时最多等待 `10s`（`HOLD_ADOPT_WAITING_QUOTE`）。符合则以当日触发线为 `theory` 自动接管并立即纳入 `protect()` 保护（`UNTRACKED_POS_ADOPTED`，超出固定手数的部分走 `SAME_DIR_EXCESS` 收敛）；不符合则直接 `CONVERGE_EXCESS_POS` 自动平仓。
    - 非监控清单的账户持仓不再阻止启动策略（仅本地 `state.json` 存在清单外未终结 `pending_order` 时拦截）；策略运行后由 `MultiSymbolRunner.step()` 直接通过 `CONVERGE_EXCESS_POS`（对手价，不依赖 CTP 行情）自动平仓，停止时零发单。
  - **`STARTUP_INFERRED` 冷启动与盘中账本隔离**：当日一旦进入盘中实时记账态（存在当日策略本地成交、持仓或在途委托），严格冻结实时 `net_loss` / `stop_streak` / `target_count`（标记 `startup_inferred_source="live_ledger"`），禁止后续迟到 `2412` 覆写盘中风控账本；冷启动空账本仍保留 `orders_fill_fallback -> trades` 升级能力。
- **独立活动委托与成交同步（`ebbe2a2`）**：
  - 账户级所有活动 `OPEN` 委托（含无本地归属 `pending_order`）均计入占用与风险预留，新开仓前发现同合约活动 `OPEN` 直接阻断（`ACTIVE_OPEN_ORDER_EXISTS`）；策略运行时对受管理合约的无归属活动 `OPEN` 委托按写盘边界与次数上限自动撤单（停止或 `STATE_PERSIST_DIRTY` 时严格返回 `EXECUTION_STOPPED:*`）。
  - 部分成交 `OPEN` 在持有实际仓位时仍实时评估尾盘强平与 `protect()`；触发退出立即先撤剩余活动 `OPEN`（`PENDING_EXIT_CANCEL_OPEN`），确认终态后立即平仓。
  - 真实成交仅在具有稳定唯一 `trade_id`（过滤 `wh6-trd-*` 行号回退；WH6 实测对应 `2412` 表 `主场号`）时独立幂等导入，并与 `ord-{order_id}` 合成键双向防双重记账。
- **M6 调度顺序与周期账户同步**：`MultiSymbolRunner.step()` 复用 `_pending_reconcile_interval`（默认 `2.0s`），无新 Tick 且空仓时仍周期性同步账户快照；读失败时保留上次有效快照仅作 `stale=True, *_complete=False` 参考（禁用新开仓）并指数退避 `2s → 4s → 8s → 15s`（`E_WH6_ACCOUNT_MISMATCH` 仍硬阻断）。执行顺序严格为：**尾盘强平（无 Tick → 有 Tick） → 已有持仓保护/退出/活动委托/收敛（有 Tick → 无 Tick `due_contracts`） → 空仓新开仓候选**。
- **外部事实无损传递与防伪造约束**：
  - **模型扩展**：`Position` 保留 `available_qty` / `today_available_qty` / `margin`；`Order` 保留 `canceled_quantity` / `cancelable_quantity` / `filled_quantity_known`；`Trade` 保留 `close_profit_by_trade` / `close_profit_by_mark` / `commission`（并提供按稳定 `trade_id` 去重的 `summarize_broker_trade_pnl()`，与策略点数亏损统计解耦）。
  - **平仓可用量与撤单核验**：平仓将柜台 `available_qty` / `today_available_qty` 作为硬约束直接传入 `close_routes()` 一次性分配（当今可用为 `0` 且昨仓可用时自动分配至昨仓，且不双重扣减已冻结量）；自有在途与无本地归属活动委托共用 `_is_order_cancelable()`，`Order.cancelable_quantity == 0` 时暂缓撤单点击（`CANCEL_SKIPPED_ZERO_CANCELABLE`）并继续检查后续候选；无法确认已成交量时标记 `filled_quantity_known=False` 并上报 `ORDER_FILLED_QUANTITY_UNKNOWN` / `PENDING_TERMINAL_FILL_UNKNOWN`，不伪装为 `0` 或误计零成交拒单；已绑定 `order_id` 匹配须核对合约/方向/开平不可变身份，冲突时报 `ORDER_ID_IDENTITY_CONFLICT` 并拒绝污染状态。
  - **派发裁决单一契约**：`_submit_order_with_boundary()` 统一输出 `DispatchDisposition`（`DRY_RUN` / `PRE_SEND_RECOVERABLE` / `PRE_SEND_FATAL_SAFETY` / `IN_FLIGHT_OR_UNKNOWN` / `FILLED` / `BROKER_TERMINAL_FAIL`）；未越过发送边界且 `definitely_not_sent=True, send_possible=False` 时（含 `S01`–`S06` 恢复耗尽）在落盘前原子回滚预占且不计拒单，已越界点击后弹窗拒单（`send_possible=True`）仍计 `BROKER_TERMINAL_FAIL`。
  - **行情质量与源时间唯一门禁**：`ctp_worker` 与父进程共用 `market_data.derive_ctp_source_time_utc()`（严禁用本机时钟拼夜盘日期；缺 `ActionDay` 时按 `TradingDay` 反推上一交易日自然日）。`MultiSymbolRunner.step()` 与 `run_once()` 共用 `evaluate_quote_admissibility()` 统一核验 `quality`、`reject_reason`、`source_time_utc`、`trading_day` 对齐、未来时间偏差与可选 `max_quote_age_seconds`；未过门禁的行情不覆盖有效缓存、不喂给 `BarAggregator`、不更新 `night_reference`、不触发 `protect()` 或新开仓（仍不阻断 `SCHEDULED_CLOSE`、`EXIT_RETRY` 与持仓收敛）。
  - **夜盘成交归属与去重**：`reconcile_symbol_state()` 与 `sync_account_trades()` 支持可选 `TradingCalendar`/`holidays`，按成交自身时间解析唯一交易日（`resolve_trade_trading_day()`）后再生成 `trade_key`，防止旧表跨日重读导致重复记账。
  - **保证金传递与 `2412` 按需同步**：常规 1–2s 轮询保持驻留 `2410` 不切页；由独立的纯协调模块 [reconcile_coordinator.py](../src/strategy_core/runtime/reconcile_coordinator.py)（`plan_reconciliation()`）统一调度 `step()`、`reconcile_now()` 与 `reconcile_pending_orders_once()`：
    - 存在无 `order_id` 的待确认委托时，触发 `2411 ALL` 筛选核验与切换（`reader.py` 复用 `restore_and_focus()`、右键前校验前台归属与 `WindowFromPoint` 未遮挡，操作后恢复用户原窗口与鼠标位置；失败按 `3s → 6s → 12s → 15s` 短退避自愈并记录明确原因），并在超过 `3s` 仍未命中时同时按冷却补拉 `2412`（`get_full_orders_account(include_trades=True, urgent=True)`，同锁内保留已抓 `2412` 成交）。
    - 存在已绑定 `order_id` 且 `sync_missing=True`、`UNKNOWN` 或撤单态未明的待确认委托时，按 `5s` 冷却自动补拉 `2412` 以便 `PENDING_TERMINAL_BY_TRADES` 自动结清。
    - `_has_matching_trade_for_pending()` 排除带完整时间戳且早于 `pending.submitted_at - 2s` 的历史旧成交及已归属其他 `client_order_id` 的成交，避免当日旧平仓误挡 TTL；裸时间/缺失时间戳仍保守阻断。
    - 撤单进入 `SEND_POSSIBLE` 后短期内（`< 120s`）严格禁止盲目重撤；仅当超过 `CANCEL_RECOVERY_PROBE_INTERVAL_SECONDS`（`120s`）且新快照仍确认原委托 `ALIVE` 可撤时，降级为 `CALL_RETURNED` 恢复重试；达到 `MAX_CANCEL_ATTEMPTS`（4 次）后按 `120s` 低频继续探测。
    - 单合约实测保证金传入 `symbol_margin` 与 `margin_per_lot`；`2410` 缺少保证金列时明确置 `margin=None, frozen_margin=None`（在 `extra["total_occupied_margin"]` 保留总占用），不将冻结保证金伪造为 `0`。
- **局部限制而非全局冻结**：存在 `UNKNOWN` 开仓委托的合约按最大可能剩余占用计入风控并限制冲突动作；无关合约在账户身份、必要数据与风险额度明确时继续正常执行。
- **Bridge 与 Core 恢复同步**：Core 完成协调后通知 Bridge 自动清除对应恢复标记，无需用户点击二次确认或重启软件。

---

## 5. 按操作需求判断就绪

| 操作 | 必要前提 | 缺失时处理 |
| --- | --- | --- |
| 启动引擎、连接与查询 | 用户运行授权与有效配置 | 允许进入自动准备/恢复，明确显示当前状态 |
| 新开仓 | 可靠账户身份、交易时段、有效行情、参数及风险/资金/持仓占用 | 仅限制不满足前提的开仓 |
| 平仓、止损、止盈 | 可靠账户身份、实际可平数量、目标合约与无冲突在途操作 | 继续同步；可安全执行则执行，否则明确提示保护受限 |
| 撤单 | 可靠账户身份、目标委托及可撤状态 | 自动重查，不因无关字段缺失否决 |
| 只读查询 / 恢复 | 目标身份及允许的访问条件 | 退避重试，不生成交易 `UNKNOWN` |

---

## 6. 弹窗防护（PopupGuard）

涉及源码：[popup_guard.py](../src/bridges/wh6/ui_tree/popup_guard.py)、[classifier.py](../src/bridges/wh6/ui_tree/classifier.py)、[wh6_ui_map.json](../src/bridges/wh6/ui_tree/wh6_ui_map.json)。

- 已验证的非交易通知、公告类弹窗按精确 `SAFE_DISMISS` 规则安全关闭并验证消失。
- 交易确认框由当前 `Executor` 负责严格核验与快速处理（含撤单确认框 `cancel_order` 同款渲染重试），通用清理器严禁自动确认交易弹窗。
- 未知且阻断操作的弹窗不盲目点击“确定”，保持受影响 UI 操作受限并持续保留恢复监控。
