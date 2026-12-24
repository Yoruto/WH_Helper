# M1 · 交易执行与启动恢复

[实施计划](README.md) · [下一阶段](M2-recovery.md) · [用例和验收](M3-acceptance.md)

以下为拟实施的改动。测试使用固定交易日、显式行情、MockBridge 和临时状态目录。每项先用当前代码重现，再改动对应函数。优先实现前三节。

## 1. 冷启动、连续换日和亏损统计

**入口**　[runner.py](../../src/strategy_core/runtime/runner.py) 的 `run_once`、`MultiSymbolRunner.reconcile_now`，[context_helpers.py](../../src/strategy_core/runtime/context_helpers.py) 的 `_roll_day_if_needed`，[startup_inference.py](../../src/strategy_core/state/startup_inference.py) 的 `select_startup_trades`、`summarize_today_trades`、`apply_startup_trade_inference`。验收 R08、R13、R14。

同样的两轮当日亏损，空目录启动得到 `DAY_STOP`，加载昨日空状态却得到 `NORMAL_ENTRY`。旧文件触发换日后提前写入 `startup_inferred_day`，导致当天尚未核对就被跳过。

### 1.1 先确认当日，再写完成标记

1. Runner 对每个合约区分本进程首次处理与运行中跨日。首次标识只在内存中维护，不能通过“磁盘上有昨天的日期”推断本进程一直在运行。`step` 和 `reconcile_now` 复用同一个日期判断。
2. 交易日未确认、休盘禁止换日或日历覆盖不明时，沿用现有保护，保留未决责任。确认进入新交易日后再清理日内计数和到期缓存。旧日待确认项按原交易日管理，不得拿新日同号委托认领。
3. 冷启动读到昨日状态时，允许恢复今天的统计。连续运行跨日时，保留原有防止旧表回灌的约束。只有时分秒的成交要结合已确认的账户当日表、夜盘归属和刷新时点，无法判定时自动重读。跨午夜不按自然日清零。
4. 优先使用完整 2412。2412 不可读时，仅用已证明范围为全部的 2411 和其中的实际成交价。委托限价不能充当成交价。回退表为空时不写最终完成标记。非空回退结果可临时采用，完整 2412 首次可用时允许替换推断部分。优先用现有标记和一次来源判断实现，避免逐 Tick 全表重算。
5. 已有同日可靠状态时，保留已确认的停开理由、持仓保护及在线统计。完整表补算采用从头计算后合并，禁止将全日汇总直接加到本地汇总。交易日、来源或覆盖范围相同的重复读取必须幂等。不可确定的风险仅限制相关新增开仓，已知持仓仍可保护。
6. `startup_inferred_day` 只表示相应交易日的可靠核对已完成。兼容旧状态中缺字段、标记提前写入的情况，进程首轮核验来源。即使日期相同也不能只凭旧标记跳过缺失证据。只读协调调用同一逻辑并由 Core 保存，不触发交易。

### 1.2 平仓分笔等价

先按稳定成交号去重，再按账户、交易日、合约、方向和明确的平仓意图归并。优先采用已有持仓周期和退出目标，最低要求同一平仓合同的拆分等价。保留夜盘排序、今昨仓区分和现有开仓配对顺序。没有关联依据时，不把同一秒或同方向的所有交易合并。

对同一次已确认退出，把各分笔匹配到的有符号价差乘以匹配手数，求和后除以总匹配手数。多头用平价减开价，空头相反。按现有点数口径更新 `net_loss` 和 `stop_streak` 一次。在线已有 `_apply_protect_event_side_effects` 处理过的同一退出不得再累加。部分成交、减半退出与最终平仓用在线策略作对照，不自行改写止损、止盈和交易次数定义。

例如开 2 手 20020，同一合同平 2 手 19980。无论一行 2 手还是两行各 1 手，均应得 `target_count=1`、`net_loss=40`、`stop_streak=1`，默认参数下不触发第二次连亏停开。两次独立往返亏损必须仍然算两次。

## 2. 将策略限价传到最终开仓意图

**入口**　[transition.py](../../src/strategy_core/dsv/transition.py) 生成 `target`，[runner.py](../../src/strategy_core/runtime/runner.py) 的 `run_once` 组装 `OrderIntent`，[policy.py](../../src/strategy_core/execution/policy.py) 的 `select_price` 和 [price_rules.py](../../src/strategy_core/dsv/price_rules.py) 执行定价。验收 R10、R15。

当前调用 `select_price(side, policy_market)` 未带上下文，默认走 `ACTIVE`。保留已有定价函数。调用点按 [OnlineTrader 定价规则](https://github.com/Yoruto/OnlineTrader/blob/dde3f10148a11b7e8507a871ce0e46f686e1149d/src/online_trader/dsv_runtime/controller.py#L526-L541) 传入单个当前模式的 `contexts`，不要同时填多个模式再依赖遍历顺序。

| 模式 | 输入与约束 | 接受条件 |
| --- | --- | --- |
| `CAP` | `contexts["CAP"]` 带 `side`、`age_ms`、对齐后的 `cap` | 买价不高于上限，卖价不低于下限 |
| `PASSIVE` | `contexts["PASSIVE"]` 带 `side`、`age_ms`、由 `target["theory"]` 对齐得到的 `level` | 使用理论价对应的合法价位，不能误用 CAP 边界 |
| `ACTIVE` | 沿用主动定价和原本的行情前提 | 不将普通 CAP 规则强加给主动或延续模式 |

- 以 `Decimal(str(value))` 对齐参考价。买入向下，卖出向上。使用 `context_at` 到定价时刻的真实毫秒差，不能把秒数当作毫秒。保留 90 秒有效期的边界测试。
- `_canonical_policy_market` 传递能确认的行情质量与时效。参考价、价格步长、涨跌停或执行前提不满足时，返回具体原因。受限开仓定价失败不得无条件退到 `OPPONENT`。在更新 `target_count`、节流时间及发送责任之前完成可执行性检查，失败不重复消耗额度。
- **CONFLICT / NEEDS_REVIEW**　参考控制器允许过期的挂单定价上下文切到 `ACTIVE`。WH6 正在排队且尚未发送的原意图若已过期，建议放弃并用新行情重新评估。将该执行时序差异写入对照结果，禁止悄悄放宽仍有效的 CAP。紧急平仓保留其现有价格策略。
- 对照点包括信号、`target.mode`、参考价、最终 `price_type/price/quantity` 和 Mock 调用次数。只断言 `NORMAL_ENTRY` 无法发现越价。

## 3. 所有减仓共用一次防重与数量检查

**入口**　[runner.py](../../src/strategy_core/runtime/runner.py) 各退出分支，[order_dispatch.py](../../src/strategy_core/runtime/order_dispatch.py) 的 `_dispatch_close`、`_plan_close_offsets`、`_collect_active_close_orders`（注：该旧收集函数已于 v0.5.0 S01 清理，现行去重预留实现见 [close_plan.py](../../src/strategy_core/state/close_plan.py) 的 `collect_deduplicated_close_reservations`），[close_routes.py](../../src/strategy_core/execution/close_routes.py) 和 [executor.py](../../src/bridges/wh6/executor.py) 的 S06。验收 R04、R16、R17。

继续复用 `actual_qty`、`target_max_qty`、`exit_target` 和 `pending_order`。止损、止盈、移动保护、半仓、尾盘、重试和超额收敛各自计算退出目标。统一由现有派发入口检查能否发出本次减仓。`urgent` 只改变优先级与退出价格，不能跳过授权、数量或防重条件。

```mermaid
flowchart TD
    A["收到退出目标"] --> B{"授权、时段和账户证据有效"}
    B -- 否 --> C["保留目标并等待恢复"]
    B -- 是 --> D{"有冲突责任或仍在冷却"}
    D -- 是 --> E["自动核对并等待新证据"]
    D -- 否 --> F["计算未覆盖的退出数量"]
    F --> G{"仍需平仓"}
    G -- 否 --> H["区分已达目标与已有挂单覆盖"]
    G -- 是 --> I["规划今昨仓并复查可平量"]
    I --> J["按现有发送边界持久化并执行"]
    J --> K["按下一次账户事实更新剩余量"]
```

### 3.1 时间与责任

- `reconcile_symbol_state` 释放无号减仓时已设置 `ttl_reduce_cooldown_until`。所有出口在派发前比较同一时基的 `now_ts`。早于截止时不提交，不假装已经发出，也不推进 `last_exit_retry_at` 或 `last_converge_retry_at`。保留退出目标，继续读表。原有失败退避与 TTL 冷却分别满足后才可重新评估。
- `14:59:02` 归档后，`14:59:10` 之前本轮及后续轮次都不能重发。同一时间抵达迟到成交时先核对最新仓位。到点仅恢复评估资格，不能重放旧委托。
- 将调用方里分散的冷却判断收敛到共用路径。保留 `check_execution_allowed` 在每个分腿和 S06 的复查。拒绝、等待、已挂单覆盖和实际发送在结果中可区分。一次退出事件的统计不能因反复等待而重复记账。

### 3.2 数量与分腿

`A` 为可信同方向实际量，`T` 为本次应保留量，`R` 为已确认、同方向可归属的活动平仓剩余量。未确认且无法确定占用的冲突平仓先协调。以下为验收等式，只有一个地方负责减掉预留量。

```text
gross = max(0, A - T)
uncovered = max(0, gross - R)
```

1. 调用方向 `_dispatch_close` 传入扣预留**前**的 `gross`。现有 `close_routes(target_quantity=...)` 的参数含义是请求减掉的数量，内部已经扣减预留。逐一检查三个收敛分支，清理预先减过一次又交给路由扣减的路径。
2. 无历史成交的回退路径也按 `uncovered` 限制，不能只取 `min(gross, A - R)`。已有规划器判定持仓归属冲突、预留不明或已覆盖时，不能通过通用 `CLOSE` 绕过。查不到对应持仓先重读，不生成无依据的平仓。
3. 标准 `Position` 只有今、昨、总量。终端可用量由 WH6 在 S06 核对。若可用量已扣冻结，将其作为独立上限，不能再扣一次 `R`。可用量缺失时不得把总仓当成已确认可平量。量不足则本次不点，刷新后重算。
4. 保留显式平今、平昨路由。WH6 只有单一平仓按钮时仍合并一次操作。支持分腿的 Bridge 若上一腿未终结或权限撤销，停止后续腿。

| 实际 A | 保留 T | 活动剩余 R | 计划最多新增 | 期望 |
| ---: | ---: | ---: | ---: | --- |
| 3 | 0 | 3 | 0 | 已覆盖，等待回报 |
| 3 | 1 | 1 | 1 | 无论有无本地成交明细都相同 |
| 3 | 1 | 2 | 0 | 不能多平最后要保留的 1 手 |
| 2 | 0 | 0 | 2 | 需要先有旧单终态、冷却结束、可用量充足 |
| 1 | 2 | 0 | 0 | 禁止为补齐旧目标而新开仓 |

## 4. 同一原生委托只认领一次

**入口**　[reconcile.py](../../src/strategy_core/state/reconcile.py) 的 `sync_account_trades`、`_match_order_to_pending`、`_reconcile_late_expired_orders` 和 `reconcile_symbol_state`。验收 R05、R18、R19。

1. 先限定已绑定账户、原交易日、规范化合约、方向、开平范围。按真实订单号、可验证客户端号、发送前基线差分的顺序匹配。已绑定真实号不能改认另一笔。先分配强身份再看弱候选，保留本轮已认领 ID，即使当前责任刚转为终态也不丢弃。
2. 去重沿用 `build_trade_key` 和稳定成交号。2411 的累计成交和 2412 的去重明细表示同一笔时，已证实数量取可比较的累计量较大值，扣除本地已应用量后只应用正差。明细随后补齐可完善关联信息，不能将两张表相加。超过原量或身份冲突则重读，禁止推造剩余量。
3. 归档重绑排除已认领记录。跨轮和重启还要核对既有 `fills`、已绑定 ID 和累计量，不能只靠本轮集合或不同的 `trade_key` 前缀。新旧意图无法唯一归属时，记录唯一的成交事实，保留有争议的剩余责任。只有确认真实迟到开仓才执行既有禁追开规则。
4. 已知合同号的稳定成交全量覆盖，且无冲突时，先同步持仓并结束该笔剩余责任。2411 缺行也能继续当轮退出检查。部分成交仍保护实际仓位，触发退出时只撤未成交的余量，确认撤销或成交后再算需平数量。仓位变化本身不证明某一笔全成。

## 5. 无行情时按新账户快照调度

[MultiSymbolRunner.step](../../src/strategy_core/runtime/runner.py) 已有周期同步。遍历已管理合约时，对比本次 2410 同方向总量与本地 `actual_qty`、`target_max_qty`。只要数量发生变化、确认中的超额仍存在或仓位消失，就把合约加入本轮核对。继续使用已有 `due_contracts`，同一合约同一轮只处理一次。

由 `reconcile_symbol_state` 更新实际量。人工减仓在无活动开仓且资料完整时缩小目标。新出现的同向超额需两次独立完整快照确认，排除活动开仓并通过第 3 节检查。孤立和反向持仓沿用既有规则。无新 Tick 时不执行新开仓。尾盘优先级、停止时零发单和读失败退避保持不变。验收 R02、R06、R11。

## 6. 停止与时段边界

- [EngineWorker](../../src/workbench/services/engine_controller.py) 在 `connect()` 抛错之后、调用 `launch_and_login()` 之前和 `runner.start()` 之前复查停止请求及自动拉起许可。停止时撤销自动重启，旧线程未退出前不再生成第二个执行者。人工显式拉起与后台恢复仍然分开。
- [时段判断](../../src/strategy_core/scheduling/sessions.py) 沿用既有交易日历、品种和边界定义。让 Core 为本次动作提供执行许可回调，生产读取当前北京时间，测试使用可控时钟。排队后和 [WH6 S06](../../src/bridges/wh6/executor.py) 最后核验时复查，避免整轮复用旧时间。开仓检查有效期与禁开窗口，平仓按退出规则，撤单按撤单规则。
- 明确尚未发送时撤回本次未发送占用。已落盘 `SEND_POSSIBLE` 后如不能确定点击结果，保留责任、继续只读协调，绝不重放。停止期间禁止自动报撤单和自动拉起，允许读取。验收 R03、R12、R20。
