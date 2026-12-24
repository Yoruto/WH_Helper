# S03 · 固定报撤单协议，减少逐层兼容

[返回实施总览](README.md) · [Bridge 恢复规则](../v0.1/bridge-recovery.md) · [执行规则](S04-execution.md)

目标是让接入另一个终端时，开发者只实现一个清晰的交易接口，核心无需识别终端品牌。保留现有 `TradingBridge`、`BridgeError` 和 `ExecutionResult`。不引入通用反射路由器。

## 1. 为什么现在不能直接删除反射

[TradingBridge](../../src/contracts/bridge.py) 和 [MockBridge](../../src/bridges/mock/bridge.py) 的报撤单只声明业务参数。[WH6Bridge](../../src/bridges/wh6/bridge.py) 另外接收发送前校验和落盘回调。调用方要先探测签名才能决定走哪条路径。

| 当前位置 | 调用 | 应收敛到 |
| --- | --- | --- |
| [order_dispatch](../../src/strategy_core/runtime/order_dispatch.py) 的 `_submit_order_with_boundary` | 探测 `bridge.submit_order` | 显式传递当前意图、授权和发送前回调 |
| [runner](../../src/strategy_core/runtime/runner.py) 的 `_auto_cancel_unmatched_open_orders` | 探测外部活动开仓单的撤单接口 | 与超时撤单共用发送调用，保留不同的责任记录 |
| 同文件 `run_once` | 探测已绑定委托的撤单接口 | 由调用者指定持久化哪个 pending |
| [WH6Bridge](../../src/bridges/wh6/bridge.py) 的两个写方法 | 分别探测 Executor 是否接收回调 | 固定调用 [WH6Executor](../../src/bridges/wh6/executor.py)，统一传递客户端编号和读回事实 |

共五处写操作的签名探测。`watchdog.py` 对串行执行器的探测用途不同，单独评估。`WatchlistBridge` 等可选能力保留独立协议，避免新终端为了实现报单被迫支持文华自选列表。

## 2. 提议的最小协议

下列为目标签名，尚未在仓库实现。参数名与现有 WH6 一致。可选默认值允许已有直接调用者逐步迁移。策略发起的真实执行路径应提供完整回调，并在构造阶段验证实现。不得靠捕获 `TypeError` 后去掉关键字再发一次。

```python
from typing import Any, Callable, Protocol

from contracts import ExecutionResult, OrderIntent

CheckAllowed = Callable[[], tuple[bool, str]]
BeforeSend = Callable[[dict[str, Any]], None]
BeforeCancel = Callable[[], None]


class TradingBridge(Protocol):
    # 连接、只读快照和其他已有方法保持不变。
    def submit_order(
        self, intent: OrderIntent, *,
        before_send_boundary: BeforeSend | None = None,
        check_execution_allowed: CheckAllowed | None = None,
    ) -> ExecutionResult: ...

    def cancel_order(
        self, order_id: str, *,
        before_cancel_boundary: BeforeCancel | None = None,
        check_execution_allowed: CheckAllowed | None = None,
    ) -> ExecutionResult: ...
```

| 契约 | 调用次数和责任 |
| --- | --- |
| `check_execution_allowed` | 可重复调用，无副作用。开始、排队恢复、最终操作前如需再次检查，取最新时间和运行意图。拒绝时返回稳定原因 |
| `before_send_boundary` | 准备就绪才调用，每个实际发送尝试最多一次。携带已知委托号、无号候选计数、S06 读取的数量等。Core 校验并原子持久化，异常必须阻止后续点击 |
| `before_cancel_boundary` | 目标委托号已复核、即将点击撤单时调用一次。若事先读到终态则不调用，直接返回终态 |
| `ExecutionResult` | 分别保留操作结果、原单状态、累计成交是否已知和是否可能已发送。撤单未发送与原委托已经全成可以同时成立 |
| `BridgeError` | 保留原因和发送可能性。跨过边界后，默认异常不能当成未发送证明 |

`runtime_checkable` 只能辅助检查成员存在。用合约测试实际传入关键字、校验顺序与次数。第三方适配器如暂不能提供发送前证据，明确拒绝该写操作并提供原因。可用的只读能力继续工作。

**内部实现与非策略调用边界。** [WH6Bridge](../../src/bridges/wh6/bridge.py) 到 [WH6Executor](../../src/bridges/wh6/executor.py) 的内部固定调用同步固化额外参数：`executor.submit_order` 固定接收 `client_order_id` 及两项回调，`executor.cancel_order` 固定接收 `dry_run` 及两项回调，不再探测其签名。工作台人工平仓/撤单等非策略直接调用路径可沿用可选回调默认值 `None`（由人工入口独立校验连接与确认），或显式传入当前窗口状态检查，须避免产生绕过身份核验或串行锁的第二套安全标准。

## 3. 正常发送与失败分支

```mermaid
sequenceDiagram
    participant C as Core
    participant B as Bridge
    participant E as Executor
    participant S as StateStore
    C->>B: 意图与回调
    B->>E: 串行准备并核验模拟身份
    E->>C: 读回后复核执行授权
    alt 拒绝或仅演练
        E-->>B: 原因与未发送证据
        B-->>C: 不新增委托责任
    else 准备发送
        E->>B: 传回发送前快照
        B->>C: 调用一次边界回调
        C->>S: 写入本次责任
        alt 保存失败
            S-->>C: 错误
            C-->>E: 中止操作
        else 保存成功
            S-->>C: 成功
            C-->>E: 允许继续
            E->>E: 尝试一次终端写操作
            E-->>B: 终态或发送可能性
            B-->>C: 统一结果
            C->>S: 更新或保留待核对责任
        end
    end
```

图中的回调为同步调用，Executor 经 Bridge 回传，不能另起线程同时操作终端。持有 UI 锁期间，Core 回调只读取已传入的快照和本地状态，不递归调用 Bridge 读取账户。S06 后若还存在显著阻塞，须复核授权。若已落盘且无法证明未发送，继续保留责任。

### 3.1 数据和失败语义

- 报单保留 `known_ids`、`unassigned_counts`、`baseline_empty_order_count`。缺失基线不得伪造为“完整读取且为空”。减仓前重新核对同方向持仓、可平量和活动预留，防止旧数量穿过最后一步。
- 选中撤单行后再次读回合同号。看到“全成”即转 [终态数量核对](S04-execution.md)，即使 `ok=False` 也不能按撤单失败忽略其成交。只看到请求返回时继续等待原单终态。
- 模拟演练 `dry_run` 在真实边界前返回。Mock 正常成交模式模拟同一组回调时序，在修改内部订单、资金或持仓之前执行。故障注入可以在明确阶段中断，不能绕过应被测试的阶段。
- 只读查询超时只降低相应数据的可用性。准备阶段焦点丢失、输入框被清空时，按现有步骤检查能否继续、退回重填或重新准备。已发送或不确定时不自动重放。
- 若边界落盘后本地出现异常且能证明没有发送，由 Core 按现有分类恢复临时子单与计数并持久化。无法证明时保留原责任，以新鲜快照核对。不得因取消请求失败而清除原始订单。

### 3.2 不合并的防护

身份核验、当前控件读回、策略时间授权和落盘各自回答不同问题。即使它们都可能返回“拒绝”，也不能合成单一的 `ready` 布尔值。保留终端串行锁、确认对话框比对、人工接管条件、发送后告警分类和超时后的单次核对。

[DispatchDisposition](../../src/strategy_core/runtime/order_dispatch.py) 已能区分演练、可恢复的发送前失败、安全拒绝、在途或未知、全成和终态失败。优先复用其边界分类。原单状态和撤单操作状态分开解释。

## 4. 落地次序与退出条件

1. **先补对照测试。** 枚举两种 Bridge、[故障 Mock](../../tests/fakedata/fault_mock_bridge.py)、仓库 `tests/` 下全部覆写 `submit_order` 或 `cancel_order` 的测试替身（基线 `ffd1250` 共 16 个测试文件、28 处定义，另含直接 mock `WH6Executor` 如 [test_review_regressions.py](../../tests/test_review_regressions.py) 的替身）。记录传入关键字、边界回调次数、模拟写次数和持久化顺序。升级测试替身时仅补齐协议参数签名，严禁放宽原有业务断言。
2. **对齐实现。** 同步协议、Mock、故障注入与 WH6。此阶段暂留现有探测，验证所有策略路径均进入完整回调分支。不要让兼容分支和实现各自落盘一次。
3. **清理转发。** 先去掉 WH6 到 Executor 的两处探测，再移除 Core 的三处。外部委托与本地 pending 的撤单责任仍放在各自所属数据中。旧接口签名错误应在接入测试暴露。
4. **验收并移除过渡代码。** 比较同一场景新旧 Bridge 的归类和后续 Core 动作。记录所有剩余签名探测的用途。若兼容期结束仍有直接调用者依赖旧行为，将该调用者迁移或明确拒绝。
5. **撤回。** 协议和实现同时回退至上一组相互匹配的版本。保留已落盘的真实责任，重启后先核对。不能以回滚为理由重新发送。

| 故障注入 | 边界回调次数 | 写操作次数 | 期望 |
| --- | ---: | ---: | --- |
| 排队后停止、账号不符或正式收盘 | 0 | 0 | 保留拒绝原因，不新增 UNKNOWN |
| 只读表格超时 | 0 | 0 | 已有未决记录保持不变 |
| `dry_run` | 0 | 0 | 不计为真实发送 |
| 原单在撤单前全成 | 0 | 0 次撤单 | 原单进入全成处理 |
| 边界写盘抛错 | 1 次尝试 | 0 | 无错误的活动子单，显示持久化失败 |
| 发送后无回报 | 1 | 1 次业务尝试 | 保留责任，只查询，直到证据足够 |
| 正常执行 | 1 | 1 次业务尝试 | 先有可恢复记录，后有发送动作，成交只记一次 |

“写操作次数”指可能产生该笔业务效果的尝试。输入合约、选择表格行、读取字段、检查弹窗不算另一笔委托。允许准备阶段多次授权检查。
