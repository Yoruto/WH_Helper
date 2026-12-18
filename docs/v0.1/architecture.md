# v0.1 架构与数据流

返回 [开发规范](README.md)。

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
| Workbench | [app.py](../../src/workbench/app.py)、[factory.py](../../src/workbench/factory.py) | 用户控制、配置、状态展示、诊断 | 直接发单、决定策略信号 |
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
| AccountSnapshot | Reader/Bridge | Core、工作台 | 文华实际可读数据为准；不可读为 None，不得伪装成空列表或零风险 |
| ExecutionResult | Bridge | Core | 确认发送不等于成交；未知不等于拒绝；保留实际委托标识和证据 |
| pending / position / protection | Core | Core、工作台 | 由已确认交易事实和策略历史协调；重启先核对终端 |
| UI 步骤上下文 | Executor | Executor | 仅当前操作临时数据；必要的未知发送信息由现有状态文件记录 |

策略状态与实际持仓不一致时，不得用本地历史记录覆盖文华事实。保护阈值等策略元数据仍由 Core 保存；无法匹配的持仓或委托必须可见，不能静默当作无仓/无单。只自动处理配置范围及可确认属于本策略执行的责任，不因恢复去操作无关合约。

## 4. 串行与依赖边界

复用现有 WH6_UI_LOCK：账户读取涉及页面切换、报撤单、恢复、合约同步等互斥 UI 操作均使用同一锁；后台 Watchdog 不得在正常 Executor 操作时并发修改界面。用户不是锁的参与者，须依靠读回和焦点检查识别干扰。锁等待有界，不强杀持锁线程后立即启动第二发送者。

工作台可继续后台显示信息；策略执行路径仍是单发送者。仅 Bridge 内持有终端细节，Core 通过统一合同处理不同实现。Mock 与 WH6 共用策略路径，避免策略测试成功但生产路径没有调用同一逻辑。
