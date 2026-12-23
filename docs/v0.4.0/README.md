# WH_Helper v0.4.0 执行一致性审查

2026-12-23 · [修复建议](remediation.md) · [复现与验收](acceptance.md) · [项目交接](../HANDOVER.md)

**建议保留追价回落后重新评估、策略主动撤单免拒单冷却这两项改动。** 下一步优先修复两处问题。文华控件准备失败五次，实际报单为零，策略却停止了当天该合约的开仓。策略还会用前一交易日的价格开仓，也能用缺失源时间的价格触发止损。

本报告审查 [12 月 22 日至 23 日的 10 个提交](https://github.com/Yoruto/WH_Helper/compare/2ac816a6ec6830aed23ed5bcbabc2a7797b964ea...ae56e15d42495ea498232fc6c77a947701251822)，涉及 76 个文件。使用相同配置对照 [`8d8a8f2` 版本号变更](https://github.com/Yoruto/WH_Helper/commit/8d8a8f23b89856721134ab89e1af39120a7c38d7) 和 [`ae56e15` 策略变更](https://github.com/Yoruto/WH_Helper/commit/ae56e15d42495ea498232fc6c77a947701251822)。下文时间均为北京时间。报撤单均在隔离环境复现，未操作 WH6 终端。建议尚未实施，合并本文档不会改变策略、配置或版本号。

## 1. 哪些行为随最后一次提交改变了

| 用例 | 对照条件 | 8d8a8f2 | ae56e15 |
| --- | --- | --- | --- |
| 01 | 普通信号先超出追价上限，同分钟回到合法价格 | 分钟已用，0 单 | 重新评估，报 1 单 |
| 02 | 策略请求超时撤单，下一次账户快照确认零成交已撤 | 连续拒单加 1 | 连续拒单保持 0 |
| 03 | 延续开仓异步撤销，同分钟又满足普通开仓 | 误冷却挡住第二单 | 同分钟报 2 单 |
| 04 | 同样行情，撤单调用同步返回已撤 | 同分钟报 2 单 | 同分钟报 2 单 |
| 05–14 | 发送前失败、行情、平仓、对账等 | 10 项均未满足预期 | 同样 10 项未满足预期 |

按每合约每分钟最多报一次开仓的解释，14 项中有 2 项修复、1 项行为回退、11 项在两版均可复现。03 在旧版通过的原因是误冷却。部分用例共用根因，另有建议性约束和故障注入，不能把 12 条失败断言视为 12 个独立现场故障。各项输入和判断标准见[验收矩阵](acceptance.md)。

## 2. 明确未发单，仍扣掉机会并累计拒单

**影响 · 用例 05**　临时 UI 故障恢复后，策略仍可能整分钟甚至整天不再为该合约开仓。

复现时让文华准备步骤 S01 无法确认持仓页，直至有限重试耗尽。通过 Executor 和 Bridge 的转换逻辑核实返回值，再用 Mock 重放相同结果。未进入发送步骤，返回 `RECOVERY_EXHAUSTED:S01_PREPARE`、`definitely_not_sent=True`、`send_possible=False`。

| 时刻 | 操作及实测结果 |
| --- | --- |
| 09:51:10 | 普通信号成立，S01 失败。实际报单 0，`target_count=1`，`consecutive_rejects=1`，内存及磁盘都保留 09:51 分钟标记 |
| 09:51:12 | 读取恢复，重载状态后仍返回 `REJECT_COOLDOWN` |
| 09:51:41 | 30 秒冷却已过，仍返回 `BAR_CONSUMED` |
| 09:52:01 | 进入下一分钟，正常报出 1 单 |

再用独立状态，在 09:51:10、09:52:20、09:53:30、09:55:40、09:59:50 连续注入五次失败，每次均已越过上一次冷却。第五次后 `daily_orders_count=0`、`target_count=5`、`consecutive_rejects=5`、`day_stop=True`。10:06:01 换回正常 Bridge，仍返回 `DAY_STOP`。

**原因**　[Executor 返回未发送证据][prepare]。[报单计数][count]采信了这个结果，但[本地阻断判断][classify]还要求错误码或原因文本命中白名单。S01 重试耗尽未命中，于是[拒单计数][reject]增加，[分钟和目标回滚][rollback]跳过。状态落盘后重启仍然有效。应让三个地方使用同一次发送判定。

## 3. 行情已有日期，策略没有统一核对

**影响 · 用例 06–08**　行情的交易日、源时间与策略的当前交易时段可能互相矛盾。

在 12 月 23 日 09:51:10，注入 12 月 22 日 09:51:10 的报价。最高 20245，开仓间距 160，最新价 20085，恰好达到做空触发价。默认配置下 Mock 收到卖开 1 手。策略状态的交易日是 12 月 23 日，`last_signal_bar` 却是 12 月 22 日 09:51。

| 仅改变行情时间或交易日 | 默认延迟阈值 0 | 临时设为 3 秒 |
| --- | --- | --- |
| 当前有效行情，普通开仓 | 报 1 单 | 报 1 单 |
| 普通开仓，延迟 10 秒或整整一天 | 报 1 单 | `QUOTE_AGE`，0 单 |
| 普通开仓，源时间正确但 TradingDay 在前一日 | 报 1 单 | 报 1 单 |
| 普通开仓，源时间在次日 | 报 1 单 | 报 1 单 |
| 延续开仓，延迟 10 秒或整整一天 | 报 1 单 | 报 1 单 |

[Runner 写缓存并按报价时间生成分钟键][cache]，再按当前时钟解析会话。[普通开仓][age]仅在阈值大于零时检查过旧报价，未来时间的差值为负。[延续开仓][cont]缺少同一检查。3 秒仅用于对照，修改默认阈值无法覆盖这些分支。

> [!WARNING]
> **CONFLICT / NEEDS_REVIEW**　[运行时约定][runtime]要求缺失真实源时间的报价不能覆盖缓存或触发新的价格保护。给已有多仓注入 `quality=VALID`、`source_time_utc=None` 的报价，理论价 20150、止损距离 40、最新价 20085。[保护分支][protect]触发 `STOP_LOSS`，Mock 收到平今 1 手，策略净亏损计数增加 40 点，报价也被缓存。该计数不代表账户已实现亏损。

另一路径中，夜盘 21:01:10、TradingDay 为 20261223、ActionDay 缺失，[Worker][worker]用本机日期补值。仅把电脑日期从 22 日改成 23 日，输出源时间相差 24 小时。[父进程][normalize]优先使用该时间。这个测试与缺失源时间测试分别注入，不能推断所有缺 ActionDay 的报价都会得到空时间。

## 4. 有可平量，部分减仓仍生成空计划

**影响 · 用例 12**　`SHFE.ru2705` 同方向今昨各 1 手，今可用 0，总可用 1，无其他活动平仓委托。下面只改变本地是否有两笔匹配的开仓记录。

| 决策 | 无成交历史 | 有匹配历史 |
| --- | --- | --- |
| 开启分阶段止盈，从 2 手减到 1 手 | 平昨 1 手 | 0 单 |
| 已有退出目标 1 手，当前仍有 2 手，进入重试 | 平昨 1 手 | 0 单，仍更新重试时间 |
| 止损要求全部平 2 手 | 先报可用的 1 手 | 先报可用的 1 手 |

[今昨分配][split]先根据持仓数量将 1 手需求分给今仓。[执行层][cap]再按今可用量裁成 0，没有继续分配给可用昨仓。无历史时走另一条路径，先算可用量。[退出重试][retry]会留下 `EXIT_RETRY`，但没有委托。默认配置关闭分阶段止盈，测试显式开启了该选项。全平对照说明此例不能外推为所有止损均失败。

## 5. 同一分钟内两次报单的边界

> [!WARNING]
> **CONFLICT / NEEDS_REVIEW**　[策略 §4.1][rules]同时规定单合约每分钟最多实际报一次开仓、仅 `NORMAL_ENTRY` 写入分钟标记。建议两类开仓共享一次报单机会。是否允许零成交撤单后同分钟再报，仍需明确。

**用例 03、04**　夜盘最低 20000、最高 20230、末价 20200，开仓间距 160。早盘开盘价和最新价均为 20160，正好达到 20000 + 160 的开多触发价。两个入口都能产生开多信号。

| 时刻 | 事件 | 累计报单 |
| --- | --- | --- |
| 12-22 22:59:55 | 记录夜盘参考，处于尾盘禁开时段 | 0 |
| 12-23 09:00:05 | 延续开多 1 手，`continuation_attempted=True`，`last_signal_bar` 仍为空 | 1 |
| 09:00:36 | 超过 30 秒未成交，策略请求撤销 | 1 |
| 09:00:38 | 账户确认首单已撤、成交 0 手，普通入口再次开多 1 手 | 2 |

[延续入口][cont]只记录该类机会已尝试，没有返回 `consume`。[Runner][consume]仅在返回该字段时写入分钟标记。后续[普通入口][bar]看不到第一笔。实测为两次报单，首单零成交，不能据此认定重复成交。恢复错误冷却会误伤正常撤单，仍遗漏同步路径。

**用例 13**　同一入口还绕开了普通开仓的临期检查。沿用仓库合约配置的到期日 2027-05-17，测试日 05-12，`min_days_to_expiry=5`，延续单仍能报出。建议两类入口共享这一限制。此例只验证配置是否生效。

## 6. 撤单、成交与跨日对账

| 用例 | 注入条件 | 观察到的结果 |
| --- | --- | --- |
| 10 | 相同活动开仓单，可撤量明确为 0 | 有本地在途记录时[跳过撤单][owned]。去掉本地记录后[自动撤单][unmatched]调用 Bridge 一次。没有验证真实点击 |
| 11 | 委托 2 手，部成已撤，已撤 1 手，同向持仓 1 手，成交量不可读，2412 暂不可用，未标记策略主动撤单 | [对账][unknown]报告成交量未知，又把它按零成交撤单累计一次拒单 |
| 09 | 将带完整时间 12-21 21:10、成交号 T47 的同一行分别交给 12-22、12-23 两次同步 | [夜盘日期判断][night]接受两个目标日，按不同目标日生成[去重键][dedup]，最终写入两行 |
| 14 | 昨日橡胶卖开 1 手待核对，次日注入同合同号、另一合约豆油买开 2 手全成 | [已绑定合同号分支][id]只比较号码，清掉橡胶的待核对记录，并在本地为橡胶写入多仓 2 手 |

09、14 是冲突输入下的故障注入。没有现场证据说明文华实际重发过旧表或复用了这些合同号。对两项的建议是先做局部一致性校验并自动重读，保留其他合约的正常运行能力。

下一步按[建议的实施次序](remediation.md)拆分修复，并用[验收文档](acceptance.md)中的正反例核对每次修改。

[prepare]: https://github.com/Yoruto/WH_Helper/blob/ae56e15d42495ea498232fc6c77a947701251822/src/bridges/wh6/executor.py#L1098
[count]: https://github.com/Yoruto/WH_Helper/blob/ae56e15d42495ea498232fc6c77a947701251822/src/strategy_core/runtime/order_dispatch.py#L219
[classify]: https://github.com/Yoruto/WH_Helper/blob/ae56e15d42495ea498232fc6c77a947701251822/src/strategy_core/runtime/order_dispatch.py#L80
[reject]: https://github.com/Yoruto/WH_Helper/blob/ae56e15d42495ea498232fc6c77a947701251822/src/strategy_core/runtime/order_dispatch.py#L277
[cap]: https://github.com/Yoruto/WH_Helper/blob/ae56e15d42495ea498232fc6c77a947701251822/src/strategy_core/runtime/order_dispatch.py#L573
[rollback]: https://github.com/Yoruto/WH_Helper/blob/ae56e15d42495ea498232fc6c77a947701251822/src/strategy_core/runtime/runner.py#L1485
[cache]: https://github.com/Yoruto/WH_Helper/blob/ae56e15d42495ea498232fc6c77a947701251822/src/strategy_core/runtime/runner.py#L2443
[protect]: https://github.com/Yoruto/WH_Helper/blob/ae56e15d42495ea498232fc6c77a947701251822/src/strategy_core/runtime/runner.py#L952
[retry]: https://github.com/Yoruto/WH_Helper/blob/ae56e15d42495ea498232fc6c77a947701251822/src/strategy_core/runtime/runner.py#L1049
[consume]: https://github.com/Yoruto/WH_Helper/blob/ae56e15d42495ea498232fc6c77a947701251822/src/strategy_core/runtime/runner.py#L1452
[owned]: https://github.com/Yoruto/WH_Helper/blob/ae56e15d42495ea498232fc6c77a947701251822/src/strategy_core/runtime/runner.py#L616
[unmatched]: https://github.com/Yoruto/WH_Helper/blob/ae56e15d42495ea498232fc6c77a947701251822/src/strategy_core/runtime/runner.py#L137
[age]: https://github.com/Yoruto/WH_Helper/blob/ae56e15d42495ea498232fc6c77a947701251822/src/strategy_core/dsv/transition.py#L296
[cont]: https://github.com/Yoruto/WH_Helper/blob/ae56e15d42495ea498232fc6c77a947701251822/src/strategy_core/dsv/transition.py#L173
[bar]: https://github.com/Yoruto/WH_Helper/blob/ae56e15d42495ea498232fc6c77a947701251822/src/strategy_core/dsv/transition.py#L354
[runtime]: https://github.com/Yoruto/WH_Helper/blob/ae56e15d42495ea498232fc6c77a947701251822/docs/runtime.md#L90
[worker]: https://github.com/Yoruto/WH_Helper/blob/ae56e15d42495ea498232fc6c77a947701251822/src/strategy_core/market/ctp_worker.py#L168
[normalize]: https://github.com/Yoruto/WH_Helper/blob/ae56e15d42495ea498232fc6c77a947701251822/src/strategy_core/market/market_data.py#L573
[split]: https://github.com/Yoruto/WH_Helper/blob/ae56e15d42495ea498232fc6c77a947701251822/src/strategy_core/execution/close_routes.py#L233
[rules]: https://github.com/Yoruto/WH_Helper/blob/ae56e15d42495ea498232fc6c77a947701251822/docs/strategy.md#L52
[unknown]: https://github.com/Yoruto/WH_Helper/blob/ae56e15d42495ea498232fc6c77a947701251822/src/strategy_core/state/reconcile.py#L1335
[night]: https://github.com/Yoruto/WH_Helper/blob/ae56e15d42495ea498232fc6c77a947701251822/src/strategy_core/state/reconcile.py#L20
[dedup]: https://github.com/Yoruto/WH_Helper/blob/ae56e15d42495ea498232fc6c77a947701251822/src/strategy_core/state/reconcile.py#L384
[id]: https://github.com/Yoruto/WH_Helper/blob/ae56e15d42495ea498232fc6c77a947701251822/src/strategy_core/state/reconcile.py#L722
