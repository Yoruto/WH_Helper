# v0.1 架构与数据流

返回 [开发规范](README.md) · [自动运行能力重建方案](automatic-runtime-recovery.md)。

> **自动运行与责任边界补充**：用户启动许可与当前交易可用性分离；Watchdog / RecoveryManager 持续负责自连接与自恢复，不因可恢复故障或交易通道受限而停摆；Bridge 负责串行 UI 访问、操作分类（只读不产生交易 UNKNOWN）与快照缓存复用；Core 为策略状态唯一写入者，自动协调实际账户事实并反向同步解除 Bridge 恢复标记。

## 1. 最小架构

工作台负责展示和控制；Strategy Core 负责策略；TradingBridge 是唯一终端操作接口；WH6 是实际委托与账户事实来源。三者保持独立。CTP Worker 只读取行情，不具有交易权限。无需复制 OnlineTrader 的 IPC、Owner 服务、SQLite Journal 或历史结算模块。

参考 OnlineTrader [architecture.md](https://github.com/Yoruto/OnlineTrader/blob/39f403d036f4e951eed9e67b58d7dac78a45c651/docs/architecture.md) 和 [runtime.md](https://github.com/Yoruto/OnlineTrader/blob/39f403d036f4e951eed9e67b58d7dac78a45c651/docs/runtime.md) 的分层、唯一发送者、发送不确定性及开仓/平仓语义，而非照搬其规模。参考文档版本与策略差分基准是不同概念。

```mermaid
flowchart TD
    U[用户] --> W[Workbench]
    F[配置文件] --> W
    W -->|启动 停止 配置| C[Strategy Core]
    M[CTP 只读行情 Worker] -->|行情快照| C
    T[时钟任务] --> C
    C -->|OrderIntent 或撤单标识| B[TradingBridge]
    B -->|WH6 实现| E[Executor]
    E -->|控件操作| H[文华6 模拟终端]
    H -->|资金 持仓 委托 成交| R[Reader]
    R --> B
    B -->|AccountSnapshot / ExecutionResult| C
    C -->|决策 状态 日志| W
    C <-->|读取和保存| S[本地策略状态文件]
    E <-->|界面导航 弹窗分类| P[UIRouter / PopupGuard]
    B <-->|终端恢复及隔离| G[RecoveryManager / Watchdog]
```

## 2. 职责与现有代码映射

| 组件 | 现有入口 | 负责 | 不负责 |
| --- | --- | --- | --- |
| Workbench | [app.py](../../src/workbench/app.py)、[factory.py](../../src/workbench/factory.py)、[view_state.py](../../src/workbench/view_state.py)、[services/](../../src/workbench/services)、[views/](../../src/workbench/views) | 用户控制、配置、账户门禁、引擎生命周期、状态与异常告警展示、人工解除暂停、诊断（`views/` 与 `view_state.py` 保持纯渲染/零 Qt 投影） | 决定策略信号；策略运行期间绕过 Core 发起并发手工报撤单 |
| Strategy Core | [runner.py](../../src/strategy_core/runtime/runner.py)、[reconcile.py](../../src/strategy_core/state/reconcile.py) | 策略评估、风险、订单状态、保护、恢复后重新评估 | WH6 HWND、鼠标键盘、弹窗 |
| 行情 | [ctp_adapter.py](../../src/strategy_core/market/ctp_adapter.py)、[ctp_worker.py](../../src/strategy_core/market/ctp_worker.py) | 行情订阅与标准化 | 交易 |
| Contracts | [models.py](../../src/contracts/models.py) | 统一意图、结果、账户快照 | 终端细节 |
| WH6 Bridge | [bridge.py](../../src/bridges/wh6/bridge.py) | 映射、身份检查、串行执行、结果归一 | 修改策略意图 |
| Executor | [executor.py](../../src/bridges/wh6/executor.py) | 控件读写、单次操作恢复、确认、结果探测 | 决定是否追单 |
| Reader / UI Tree | [reader.py](../../src/bridges/wh6/reader.py)、[ui_tree](../../src/bridges/wh6/ui_tree) | 账户事实、界面识别、导航、弹窗规则 | 擅自提交交易 |
| 终端恢复 | [recovery.py](../../src/bridges/wh6/recovery.py)、[watchdog.py](../../src/bridges/wh6/watchdog.py) | 重连、重绑、超时隔离 | 与 Executor 同时操作 UI |

## 3. 数据合同

| 数据 | 写入/产生者 | 主要消费者 | 权威与约束 |
| --- | --- | --- | --- |
| 合约配置、策略参数 | 工作台 | Core、Bridge | 合约映射明确；配置变更按现有安全热更新机制 |
| 行情快照 | CTP | Core | 使用来源时间判断新鲜度；旧行情不产生新开仓 |
| OrderIntent | Core | Bridge | 同一执行尝试内不可变；合约、买卖、开平、数量、价格方式、限价、client ID |
| AccountSnapshot | Reader/Bridge | Core、工作台 | 文华实际可读数据为准；不可读为 None，不得伪装成空列表或零风险（含 `risk_ratio`、`margin`、`frozen_margin`，Core 构建上下文时亦不得将 `None` 静默兜底为 `"0"`） |
| ExecutionResult | Bridge | Core | 确认发送不等于成交；未知不等于拒绝；保留实际委托标识和证据 |
| pending / position / protection | Core | Core、工作台 | 由 Strategy Core 独占写入本地状态文件；进入可能发送边界前须先原子落盘，重启先核对终端 |
| UI 步骤上下文 | Executor | Executor | 仅当前操作临时数据，Executor 不直接写策略状态文件；可能发送责任通过 Core 边界前回调或前置落盘由现有状态文件记录 |

策略状态与实际持仓不一致时，不得用本地历史记录覆盖文华事实。保护阈值等策略元数据仍由 Core 保存；无法匹配的持仓（如 `UNTRACKED_POS`）、未知委托（`UNKNOWN`）及 Bridge 暂停隔离状态必须在工作台显著可见，不能静默当作无仓/无单或仅写入日志。只自动处理配置范围及可确认属于本策略执行的责任，不因恢复去操作无关合约。

## 4. 串行与依赖边界

复用现有 WH6_UI_LOCK：账户读取涉及页面切换、报撤单、恢复、合约同步等互斥 UI 操作均使用同一锁；连接探测（如 `check_account_connection`）不得在未持锁时修改或置空 `_process` / `_executor` 绑定状态；后台 Watchdog 不得在正常 Executor 操作时并发修改界面。用户不是锁的参与者，须依靠读回和焦点检查识别干扰。锁等待有界，不强杀持锁线程后立即启动第二发送者。

工作台可继续后台显示信息；策略执行路径仍是单发送者。策略运行期间，工作台必须锁定直接调用 Bridge 的手动平仓/手动撤单入口（需先停止策略再手工操作），避免阻塞 Qt 主线程或绕过 Core 破坏 `pending_order` 与状态文件一致性。仅 Bridge 内持有终端细节，Core 通过统一合同处理不同实现。Mock 与 WH6 共用策略路径，避免策略测试成功但生产路径没有调用同一逻辑。
