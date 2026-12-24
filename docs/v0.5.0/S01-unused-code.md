# S01 · 清理没有在项目内使用的代码

[返回实施总览](README.md) · [执行验收](acceptance.md)

**这一步的约束是结果等价。** 相同配置、账户、时钟和行情输入，委托动作、目标数量、风控计数、恢复责任和可见操作都应相同。若发现生产调用、外部工具依赖或会改变用户行为，把该项移出 S01 单独评审。

## 1. 试删依据

在 `ffd1250` 上核对 `src`、`scripts`、`release`、`tools`、`tests`、配置与文档中的符号引用，检查真实启动路径和包的再导出，在 Git 归档副本中删除候选，运行 [前后对照](acceptance.md)。这些操作只能证明本仓库和本次检查覆盖的用法。客户私有扩展、动态注册和其他项目直接导入内部模块的情况还需单独确认。

| 文件 | 试删净减 | 候选和保留边界 |
| --- | ---: | --- |
| [market_data.py](../../src/strategy_core/market/market_data.py) | 318 | 去除 TQ 数据转换、双源比较、录制和独立行情文件解析。保留只读 CTP 配置、快照、报价与时间标准化 |
| [ctp_market.py](../../src/strategy_core/market/ctp_market.py) | 0 | 只更正与 TQ 相关的说明，保留有界队列、worker、监督与退避 |
| [policy.py](../../src/strategy_core/execution/policy.py) | 171 | 去除未接入的 SDK 动作选择和手动定价。保留实际调用的 `select_price` 及价格约束 |
| [types.py](../../src/strategy_core/execution/types.py) | 90 | 去除五个无项目消费者的类型，保留执行状态和风险读取的字段 |
| [codec.py](../../src/strategy_core/domain/codec.py) | 84 | 去除未接入的 OTIP 二进制帧和专用消息摘要。日历解析及平仓路由使用的规范 JSON 与摘要保留 |
| [order_dispatch.py](../../src/strategy_core/runtime/order_dispatch.py) | 57 | 去除旧活动平仓收集函数和随之失去用途的导入。实际平仓继续使用去重预留 |
| [runner.py](../../src/strategy_core/runtime/runner.py) | 29 | 去除旧的全账户布尔判断，保留计算未确认开仓占用的现行路径 |
| [order_risk.py](../../src/strategy_core/execution/order_risk.py) | 11 | 去除孤立的未确认判定，保留实际风控结果计算 |
| **合计** | **760** | 8 个源码文件，另有 2 处文档引用同步调整，试验差异共新增 12 行、删除 772 行 |

前期仅删函数和相关导入时净减 745 行。上表采用清理附属导入、类型说明和过期注释后的最终版本。数字用于判断是否选中了同一批候选，无须为了复现行数删除额外代码。此文档 PR 未应用试删补丁。

## 2. 分三组执行

### A. 行情入口

从 [create_ctp_market_client](../../src/strategy_core/market/ctp_adapter.py) 逆向追踪。它直接构造 `CtpFeedConfig`，源码模式指向 `strategy_core.market.ctp_worker`，冻结程序走 `--ctp-worker`。两条路径都需要 `SubprocessCtpMarketClient`。

1. 删除 `normalize_tq_tick`、`load_market_data_config`、`parse_market_data_section`、`_parse_recording_section`、`_parse_ctp_section`、`MarketDataConfig` 和 `DualFeedRecordingConfig`。后者组装的是独立双源配置，和生产入口直接实例化的 `CtpFeedConfig` 分开处理。
2. 重新检查 `MARKET_DATA_CONFIG_SCHEMA`、`MARKET_DATA_CONFIG_FILENAME`、`_MAX_CONFIG_BYTES`、`FEED_MODES` 和 `CTP_ISOLATION_MODES`。只在其消费者一并移除后清理。删除模块说明里的失效配置入口。
3. 保留 `MarketQuoteSnapshot`、`normalize_ctp_depth`、`derive_ctp_source_time_utc`、`snapshot_to_dsv_tick`、行情有效性与时间戳字段。保留按测试注入行情的能力，尤其是 `InMemoryAuxMarketFeedClient`。
4. 验证禁用行情时不会启动原生 worker，启用时仍传递合约、行情前置与只读配置。用合成行情覆盖日盘、跨午夜、停牌或缺行情、价格异常和订阅切换。原生绑定加载另在 Windows 验证。

若发现其他分发版本确实读取 `market-data.json`，先列出其入口、样例键和迁移办法。禁止静默忽略一份正在生效的配置。

### B. 定价、类型和域内工具

| 模块 | 计划清除的符号 | 必须保留的使用路径 |
| --- | --- | --- |
| 定价 | `close_price_context`、`select_manual_price`、`decide_order_action`、`committed_limit_is_safe` | `select_price`、实际使用的 `strategy_price`、买卖方向、限价区间、步长校验、价格上下文时效 |
| 类型 | `CloseBucket`、`LocalOrderFactRecord`、`BrokerOrderFactRecord`、`BrokerTradeFactRecord`、`PreparedEffectRecord` | `SendState`、`CancelStatus`、`CancelCapability`、`BrokerOrderState`、`ChildOrderRecord` |
| 编解码 | `payload_hash`、`encode_frame`、`FrameDecoder`、`HEADER`、`MAGIC`、`MAX_FRAME_BYTES`、`_HASHED_TYPES` | `canonical_bytes`、`content_hash`、`strict_loads` 及其完整校验，见 [close_routes](../../src/strategy_core/execution/close_routes.py) 和 [calendar](../../src/strategy_core/scheduling/calendar.py) |

删除 `policy.py` 中的旧手动定价函数不影响工作台手动平仓功能。验收仍要覆盖手动平仓和撤单的可达性。CTP 子进程使用按行传输的 JSON，不能连同 OTIP 一起删除其解析、版本、长度、worker 代次和来源检查。不要对持久化状态做字段迁移。

### C. 运行时的旧判断

| 清理对象 | 当前调用证据 | 回归反例 |
| --- | --- | --- |
| `_collect_active_close_orders` | `_plan_close_offsets` 调用 [collect_deduplicated_close_reservations](../../src/strategy_core/state/close_plan.py) | 同一子单在本地和委托表各出现一次，预留只计算一次 |
| `_has_unconfirmed_open_occupancy` | `MultiSymbolRunner.step` 调用 `_compute_unconfirmed_open_occupancy` | A 合约未知且占用可算，B 在额度内可以继续。占用不能确定时不得当成零 |
| `is_unconfirmed_local_order` | 执行分支使用 `order_risk` 等当前计算 | 已有真实委托号的未决订单不能按无编号 TTL 归档 |

同步 [M1 平仓入口](../v0.3.1/M1-runtime.md) 和 [自动运行合同中的历史背景](../v0.1/automatic-runtime-recovery.md) 时，由于两者均属已落地的阶段性/高优先级合同文档，仅补充“已于某提交移除并由现行实现替代”的注记，不删改历史问题描述以保留审计追溯链。不得把历史上讨论过的风险判断重新接回主链。

## 3. 如何判断“没有使用者”

在仓库根目录运行，优先使用 Git 跟踪文件，避免把构建目录、备份或私有运行数据当作证据。

```bash
git grep -n -E 'load_market_data_config|parse_market_data_section|normalize_tq_tick|DualFeedRecordingConfig'
git grep -n -E 'decide_order_action|select_manual_price|close_price_context|committed_limit_is_safe'
git grep -n -E 'FrameDecoder|encode_frame|payload_hash|_collect_active_close_orders|_has_unconfirmed_open_occupancy'
git grep -n -E 'default_symbol_spec|default_trade_settings|collect_deduplicated_close_reservations|_compute_unconfirmed_open_occupancy' -- src tests
```

逐条将结果分成定义、调用、再导出、文档、测试、字符串注册。文档提及不能证明生产调用。只出现一个定义也不足以证明可删，特别是以下反例。

- **包再导出。** 试验中对整个 `runner.py` 自动清理未使用导入，造成 `default_symbol_spec` 无法导入，15 个测试模块收集失败。原因是 [runtime/__init__.py](../../src/strategy_core/runtime/__init__.py) 通过 `runner` 再导出 [context_helpers](../../src/strategy_core/runtime/context_helpers.py) 中的函数。已恢复这些导入并重新验证。后续要简化，应让包从真实定义处导入，同时检查旧路径的调用者。
- **框架回调。** Qt 控件覆写、信号槽、CTP SPI 回调如 `OnRspSubMarketData` 可能由框架调用。先核对基类与连接代码。
- **测试接口和启动入口。** Mock 的 `seed_position`、故障注入、发行入口、`--ctp-worker` 和只读探测器具有独立用途。不能依据桌面主路径没有引用就裁掉。
- **业务风险。** 旧的直接清除 UNKNOWN 服务仍有测试依赖并绕过 Core，按 [S02](S02-workbench.md) 处理。不要混入无行为差异的提交。

## 4. 交付与撤回

- 每组提交包含删除清单、保留对象、前后检查结果和必要的文档导航更新。跑 [验收文档](acceptance.md) 的导入、可移植测试、回放和已知缺陷对照。
- 若出现 import 错误、反射调用丢失、现有功能不可达或回放出现未约定差异，恢复该组到父提交并补一个能捕获差异的测试。其他通过的组可独立保留。
- 这一步不修改配置、状态、依赖版本或发行清单。出问题时仅撤回对应源码提交，禁止恢复旧账户状态来配合试验。
