# DSV 策略规则与对齐基准

`WH_Helper` 的策略核心位于 `src/strategy_core/`，终端无关，语义以参考 OnlineTrader 基线为准（SHA 记录于 [release/build_portable.py](../release/build_portable.py) 的 `ONLINE_TRADER_REF_SHA`：`dde3f10148a11b7e8507a871ce0e46f686e1149d`）。

---

## 1. 模块布局

| 模块 | 职责 |
| --- | --- |
| [strategy_core/dsv/entry_rules.py](../src/strategy_core/dsv/entry_rules.py) | 开仓信号评估、首分钟跳空/滞回、开盘/收盘前禁开、几何过滤等 |
| [strategy_core/dsv/sizing_rules.py](../src/strategy_core/dsv/sizing_rules.py) | 风险预算、保证金上限、单笔风险比例、最小一手回退与最大手数 |
| [strategy_core/dsv/price_rules.py](../src/strategy_core/dsv/price_rules.py) | 被动/主动入场价、滑点比率、涨跌停回退 |
| [strategy_core/dsv/protection_rules.py](../src/strategy_core/dsv/protection_rules.py) | 保护触发（`protect_80`）、半仓平仓（`half_close` / `half_stage2` / `half_pullback_close`）、移动止盈（`trailing`） |
| [strategy_core/dsv/transition.py](../src/strategy_core/dsv/transition.py) | 策略状态机迁移 |
| [strategy_core/dsv/business_statistics.py](../src/strategy_core/dsv/business_statistics.py) | 日内业务统计与净亏损止损计数 |
| [strategy_core/execution/order_risk.py](../src/strategy_core/execution/order_risk.py) | 风险度、每日委托上限、最大同时持仓品种数 |
| [strategy_core/execution/close_routes.py](../src/strategy_core/execution/close_routes.py) | 平今/平昨与交易所分桶平仓路由 |
| [strategy_core/scheduling/calendar.py](../src/strategy_core/scheduling/calendar.py) | 交易日与交割到期日计算 |
| [strategy_core/scheduling/sessions.py](../src/strategy_core/scheduling/sessions.py) | 日盘 / 夜盘交易时段与收盘强平窗口 |
| [strategy_core/runtime/bars.py](../src/strategy_core/runtime/bars.py) | 行情 Tick 到分钟 K 线聚合 |
| [strategy_core/runtime/runner.py](../src/strategy_core/runtime/runner.py) | `MultiSymbolRunner` 多合约调度、行情评估、状态同步与定时撤单/退出 |

---

## 2. 全局策略参数（`config/trade.json`）

工作台「保存参数」将以下参数原子写回 `config/trade.json`（与 [config/trade.json](../config/trade.json) 保持一致，字段校验由 [params_schema.py](../src/workbench/services/params_schema.py) 负责）：

| 分组 | 主要参数 |
| --- | --- |
| 执行模式 | `aggressive_mode`、`passive_entry_first`、`limit_fallback_ratio`、`entry_slip_ratio`、`pending_cancel_seconds` |
| 风险与仓位 | `max_risk_ratio`、`total_margin_cap`、`risk_per_trade_ratio`、`max_volume`、`min_one_lot_fallback`、`max_daily_orders`、`max_net_loss_stops`、`max_symbols_enabled`、`max_symbols_on` |
| 时段与行情门禁 | `participate_auction`、`no_open_after_open`、`no_open_after_open_minutes`、`no_open_before_close_minutes`、`close_before_seconds`、`max_quote_age_seconds`、`min_days_to_expiry` |
| 过滤与防追单 | `geometry_filter_enabled`、`first_minute_jump_block_enabled`、`first_minute_hysteresis_enabled`、`stop_cooldown_enabled`、`require_trigger_update`、`no_chase_after_act`、`no_chase_tolerance`、`chase_base_now`、`chase_slip_ratio`、`chase_window_minutes`、`open_jump_block_ratio`、`open_gap_max_ratio` |
| 保护与平仓 | `protect_80_enabled`、`protect_80_ratio`、`protect_keep_ratio`、`half_close_enabled`、`half_stage2`、`half_stage2_trigger_ratio`、`half_pullback_close`、`trailing_activate_ratio`、`trailing_pullback_ratio` |

---

## 3. 合约级参数（`config/symbols.json` / `symbols_night.json`）

每条监控合约包含：`name`（品种名）、`contract_id`（如 `SHFE.rb2705`）、`open_offset`、`stop_offset`、`profit_offset`、`order_volume`、`half_close_ratio`、`hysteresis_points`、`code_new`（候选换月合约）、`tick_size`、`multiplier`、`wh6_code`、`enabled`。

可通过工作台合约编辑器或 CSV 批量导入导出维护（详见 [workbench.md](workbench.md)）。

---

## 4. WH_Helper 策略契约修订与一致性验证

### 4.1 相对 OnlineTrader 基线的已确认契约修订

- **分钟 K 线机会仅在真正出手报单时消耗（`last_signal_bar`）**：
  - 保留 1 分钟 K 线作为开仓频率上限（单合约每分钟最多真正出手开仓 1 次，**同时约束 `CONTINUATION_ENTRY` 与 `NORMAL_ENTRY`**）；
  - 仅在 `CONTINUATION_ENTRY` / `NORMAL_ENTRY` 通过全部发送前本地校验（含 `min_days_to_expiry` 临期禁开与行情准入门禁）并真正发出委托时写入 `last_signal_bar`（遇到 `dry_run` 或未越过发送边界的 `PRE_SEND_*` 本地阻断时原子回滚，不白耗本分钟）；
  - 所有未实际出手的临时拦截（包括 `CHASE_CAP_EXCEEDED` 超出追价上限、`ENTRY_THROTTLED` 1 秒同向节流、`HYSTERESIS_NOT_READY`、`NO_CHASE_AFTER_ACT`、`STOP_COOLDOWN`、`QUOTE_NEAR_LIMIT`、`INSUFFICIENT_MARGIN` 等）**不再消耗当前 1 分钟 K 线**。因此只要价格在同一分钟内回到未超追价上限的合法开仓区间且满足其余过滤，立即允许下单。
- **策略主动超时撤单不计入拒单冷却/熔断**：
  - 对策略主动发起撤单（`cancel_status` 已进入发送边界）后异步对账确认 0 成交 `CANCELED` 的开仓委托，与同步撤单保持一致，不触发 `record_open_reject`（30s 指数退避与 5 次当日熔断）；交易所拒单/废单（`REJECTED`）及非主动外部撤单仍严格计入拒单冷却与熔断。
- **交易所最小开仓手数保底与运行时自动学习（`MIN_OPEN_VOLUME` / `learned_min_open_qty`）**：
  - [instruments.py](../src/contracts/instruments.py) 中 `MIN_OPEN_VOLUME` 维护已核实的最小开仓手数（目前包含 `GFEX.ps: 5`、`GFEX.lc: 2`）；配置诊断会提示低于下限的固定手数，`transition.py` 在资金与 `max_volume` 允许时自动抬升至最小开仓手数。
  - 若遇到未预置或交易所动态上调的合约（开仓被交易所/WH6 拒单且提示“委托数量超过允许委托下限”/“最小开仓”等），运行时自动解析显式手数或每次 `+1` 步进学习 `learned_min_open_qty`（盲步进严格封顶 `10` 手，且仍受 `max_volume` 与可用保证金约束），次日换日自动清空以适应交易所回调下限。
- **开盘追价上限至少保留 1 个最小变动价位（`cap_distance`）**：
  - `ordinary_entry` 计算 `cap_distance` 时改为 `max(1, tick_size, round(open_offset × ratio))`（`tick_size` 优先取行情 `tick.tick_size`，缺失时回退合约 `spec.tick_size`，再缺省 `1.0`）；
  - 避免大跳价品种（如红枣 `CZCE.CJ705`，`tick_size=5`、`open_offset=66`、`entry_slip_ratio=0.03` 时原算得 `2 < 5`）出现 `[4947, 4949]` 无合法报价档位的 `CHASE_CAP_EXCEEDED` 死区，同时保持 `< 1` 跳价品种原有 `max(1, ...)` 下限不收缩。
- **开盘首分钟跳空日停改为同侧方向性突破并当帧阻断（`FIRST_MINUTE_JUMP_DAY_STOP`）**：
  - 仅在 `opening_session=True` 且处于首分钟观察窗口（`0 <= seconds <= first_minute_observation_seconds`、未锁入贴线滞回）时评估；
  - 跳空判定改为严格的**同侧方向性超额突破**：做多侧 `last >= LONG + profit_offset × open_jump_block_ratio` 或做空侧 `last <= SHORT - profit_offset × open_jump_block_ratio`（修复旧基线 `abs(last - line)` 导致平开未突破或远离反侧线即全天误杀的问题）；
  - 评估顺序**前置到 `NO_CHASE_AFTER_ACT` 与 `GEOMETRY_BLOCK` 之前**（避免默认配置下同为 `0.8 × profit_offset` 被提前短路），命中时**当帧直接返回 `FIRST_MINUTE_JUMP_DAY_STOP` 阻断开仓**并置 `day_stop=True`（不再穿透到 `_ordinary_target`）；有夜盘品种在次日日盘 09:00 仍保留同侧方向性跳空日停。

### 4.2 一致性验证与夜盘修复

- **OnlineTrader 对齐测试**：
  - [tests/strategy_core/test_online_trader_parity.py](../tests/strategy_core/test_online_trader_parity.py)
  - [tests/strategy_core/test_onlinetrader_fakedata_parity.py](../tests/strategy_core/test_onlinetrader_fakedata_parity.py)
- **策略核心单测**：[tests/strategy_core/test_strategy_core.py](../tests/strategy_core/test_strategy_core.py)
- **夜盘修复回归**：[tests/strategy_core/test_night_session_bugfixes.py](../tests/strategy_core/test_night_session_bugfixes.py)（覆盖跨午夜时段、交易日归属、夜盘浸泡发现的边界问题）。

> [!NOTE]
> 修复 Bridge 或 UI 恢复异常时不得改变策略参数含义或既有 DSV 规则语义。任何策略规则变更均须同步核对并更新文档与对齐测试。
