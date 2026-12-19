# 运行时与自动恢复合同

本文汇总 `WH_Helper` 的运行时执行合同与自动恢复机制。详细重建背景、现场案例与整改项见 [docs/v0.1/automatic-runtime-recovery.md](v0.1/automatic-runtime-recovery.md) 及 [docs/v0.1/bridge-recovery.md](v0.1/bridge-recovery.md)。

---

## 1. 核心运行不变量

1. **启动授权与连接准备分离**：工作台默认启动时不开启策略交易。用户点击「启动策略」（或传入 `--auto-start`）后即进入自动连接/准备/恢复流程，不要求所有账户字段一次性完整才允许启动引擎；用户主动停止后，心跳可维持只读状态但不得自动重新授权报撤单。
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

---

## 4. `UNKNOWN` 自动协调与局部限制

涉及源码：[reconcile.py](../src/strategy_core/state/reconcile.py)、[runner.py](../src/strategy_core/runtime/runner.py)。

| 查询事实 | 自动动作 |
| --- | --- |
| 唯一确认的活动委托 | 绑定真实委托 ID，更新状态与累计成交量，退出 `UNKNOWN` 进入正常管理 |
| 已部分成交仍活动 | 按累计量幂等同步，保留剩余责任与已成交持仓保护 |
| 已全部成交 / 已撤销 / 已拒绝 | 先同步真实成交与持仓变化，再结束对应 `pending_order` |
| 有可靠证据明确未发送 | 自动清理该 `pending_order`，后续按最新策略条件重新评估 |
| 未查到 / 查询不完整 / 多候选歧义 | 保留 `UNKNOWN`，持续自动查询；**不以空表、单次未查到或超时强制清理** |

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
- 交易确认框由当前 `Executor` 负责处理，通用清理器严禁自动确认交易弹窗。
- 未知且阻断操作的弹窗不盲目点击“确定”，保持受影响 UI 操作受限并持续保留恢复监控。
