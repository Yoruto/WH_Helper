# 桌面工作台（Workbench）

`WH_Helper` 工作台基于 `PySide6` 构建，位于 `src/workbench/`，严格遵循 **壳层（Shell） / 纯逻辑服务（Services & ViewState） / 纯渲染视图（Views）** 分层。

---

## 1. 模块分层

| 层级 | 文件 | 职责与边界 |
| --- | --- | --- |
| 壳层与装配 | [app.py](../src/workbench/app.py)、[factory.py](../src/workbench/factory.py)、[styles.py](../src/workbench/styles.py)、[widgets.py](../src/workbench/widgets.py) | 窗口生命周期、信号槽连接、引擎启停、配置热加载与告警展示 |
| 纯状态投影（无 Qt） | [view_state.py](../src/workbench/view_state.py)、[reasons.py](../src/workbench/reasons.py) | 将账户（含按需同步的当日柜台平仓盈亏/手续费）、连接、恢复与策略状态投影为面向用户的状态与原因文案 |
| 合约身份校验（无 Qt） | [instrument_identity.py](../src/workbench/instrument_identity.py) | 合约代码规范化、品种显示名、默认 `tick_size` / `multiplier`、交割月与节假日到期日规则校验（复用 `contracts.instruments`） |
| 服务层（无 Qt） | [account_service.py](../src/workbench/services/account_service.py)、[config_service.py](../src/workbench/services/config_service.py)、[engine_controller.py](../src/workbench/services/engine_controller.py)、[main_contract_service.py](../src/workbench/services/main_contract_service.py)、[params_schema.py](../src/workbench/services/params_schema.py)、[symbol_io.py](../src/workbench/services/symbol_io.py)、[models.py](../src/workbench/services/models.py) | 账户就绪检查（含按需 `2412` 成交同步）、配置校验与原子写回（含换月刷新 `expiry_date`）、引擎线程控制、主力合约日期优先排序、参数 Schema、CSV/XLSX 批量导入导出 |
| 纯渲染视图 | `views/`：[header_bar.py](../src/workbench/views/header_bar.py)、[workspace_view.py](../src/workbench/views/workspace_view.py)、[orders_view.py](../src/workbench/views/orders_view.py)、[strategy_view.py](../src/workbench/views/strategy_view.py)、[diagnostics_view.py](../src/workbench/views/diagnostics_view.py)、[symbol_dialog.py](../src/workbench/views/symbol_dialog.py)、[common.py](../src/workbench/views/common.py) | 仅渲染投影数据并向上派发用户操作意图；禁止导入 `bridges`、`contracts`、`strategy_core.state`、`workbench.services` |
| 面板组件 | [strategy_params_panel.py](../src/workbench/strategy_params_panel.py)、[symbols_panel.py](../src/workbench/symbols_panel.py) | 全局参数编辑面板与合约清单面板 |

架构边界由 [tests/workbench/test_architecture_boundaries.py](../tests/workbench/test_architecture_boundaries.py) 自动校验。

---

## 2. 用户状态呈现（四类状态）

按照 [automatic-runtime-recovery.md §8](v0.1/automatic-runtime-recovery.md#8-fix-06工作台状态与用户交互精简p1)，工作台以用户可理解的四类状态呈现：

| 状态 | 含义 | 用户操作 |
| --- | --- | --- |
| 正常运行 | 连接及必要交易事实可用，策略按授权运行 | 无需操作 |
| 自动恢复中 | 可自动处理的异常正在重试/重连/查询 | 无需操作 |
| 部分功能受限 | 明确列出受影响合约与操作，其他合约继续运行 | 通常无需操作 |
| 需要人工介入 | 凭证失效、身份不符、验证码或确实无法确认的阻断 | 按明确原因处理 |

独立展示：用户运行授权（未启动/已启动/已停止）、交易连接状态、行情连接状态与各合约执行状态。自动恢复成功后自动撤除对应告警，无需二次确认弹窗。

---

## 3. 参数与合约维护

- **全局参数**：在策略参数面板修改后点击「保存参数」，经 `params_schema.py` 校验后原子写回 `config/trade.json`。
- **合约清单**：支持在 `symbol_dialog.py` 中增删改合约（含 `expiry_date` 到期日期自动填充、校验与换月自动刷新），原子写回 `config/symbols.json`（或当前 `--symbols` 指定的文件）；配置规格与交易所标准不一致时通过 `config_diagnostics.py` 上报不修改配置的 `INSTRUMENT_META_MISMATCH` 告警。
- **批量导入 / 导出（`symbol_io.py`）**：
  - 纯 Python 标准库实现，零 Qt、零第三方表格依赖；
  - 支持 CSV（上限 `262,144` 字节）与 XLSX（上限 `2,097,152` 字节，最多 `60` 条合约、`32` 列）；
  - 导出的表头：`品种名`、`合约代码`、`开仓偏移`、`止损偏移`、`止盈偏移`、`下单手数`、`半仓比例`、`滞回点`、`候选换月合约`、`最小变动价位`、`合约乘数`、`WH6代码`、`启用开仓`、`到期日`；
  - 支持中文/英文别名识别、`instrument_identity.py` 校验及旧表缺省 `expiry_date` 自动按交易所规则补齐。

---

## 4. 应急与异常核对入口

- 工作台提供「立即核对 / 处理未确认委托」入口，默认仅触发立即自动查询与 Core 协调，不将人工清除作为常规流程。
- 工作台不得直接覆写 `state.json`，也不得以单次空表或确认点击作为“明确未发送”的证据。
