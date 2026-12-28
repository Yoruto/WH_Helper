# 诊断、探测工具与排障指南

---

## 1. 常用诊断入口与工具

| 工具 / 文件 | 用途 |
| --- | --- |
| `.local/workbench_runtime.log*` | 工作台、策略循环、Bridge 恢复与异常滚动日志（10 MB × 5，自动脱敏） |
| `.local/ctp_worker.log*` / `.local/crash.log` | CTP 行情子进程独立滚动日志与 `faulthandler` / 异常钩子崩溃现场 |
| 工作台「导出脱敏诊断包」 | 一键导出 ZIP（脱敏配置、状态摘要、诊断快照、日志尾部、UI Map 元数据；严格排除凭证与密钥） |
| 工作台「钉钉通知」标签页 | 参考 OnlineTrader 实现的钉钉机器人推送（加签、节流、Windows 凭据管理器存储、非阻塞发送） |
| 工作台「软件更新」标签页 | 受控绿色包后台检查、断点续传下载与安全重启更新入口（非受控/开发模式自动只读跳过） |
| 工作台「AI 自治运维」标签页 | DeepSeek 自治运维代理（`disabled` / `diagnose_only` / `dry_run` / `active_safe` / `active_full`，支持 `deepseek-chat`/`deepseek-reasoner` 分层诊断、交互问答、配置备份一键回滚与需改码自动导出 `.local/ai_reports/` 脱敏诊断包，详见 [v0.7 设计文档](v0.7/deepseek-autonomy.md)） |
| [tools/wh6_inspector/README.md](../tools/wh6_inspector/README.md) | WH6 只读 Win32 / UIA 控件树探测与连续监控工具（输出至 `.local/wh6-inspector/<timestamp>/`） |
| [scripts/probe_wh6_fast_input.py](../scripts/probe_wh6_fast_input.py) | 快速输入控件定位探测 |
| `WH_Helper.exe --verify-runtime` | 核验打包资源、依赖、配置及 CTP ASCII flow 目录 |
| `WH_Helper.exe --smoke-test` | 离线加载冒烟自检 |

---

## 2. 常见故障排查链路

### 2.1 出现 `UNKNOWN` 未确认委托告警
1. 不要手动编辑或删除 `.local/wh6-bridge/state.json`，也不要盲目重发同一笔意图。
2. 查看告警涉及的具体合约与 `client_id`：系统会自动周期查询 `get_orders/get_trades/get_positions` 并尝试协调。
3. 若单合约存在 `UNKNOWN`，其他无关合约在条件满足时应继续正常执行；可在工作台点击「立即核对 / 处理未确认委托」触发一次立即查询。
4. 若持续无法匹配，检查 WH6 模拟端实际委托与成交列表、账户连接状态以及 `.local/workbench_runtime.log`。

### 2.2 只读查询超时或界面暂不可读
- 只读超时**不会**产生交易 `UNKNOWN`，Watchdog 与 RecoveryManager 会自动恢复窗口与重试查询。
- 检查文华 6 模拟端是否被最小化/关闭、是否弹出未知阻断弹窗、或是否出现登录失效。

### 2.3 反复出现“通知”类弹窗
- 使用 [tools/wh6_inspector/](../tools/wh6_inspector/README.md) 采集弹窗脱敏正文、按钮与控件类名。
- 确认属非交易通知/公告后，在 [wh6_ui_map.json](../src/bridges/wh6/ui_tree/wh6_ui_map.json) / [popup_guard.py](../src/bridges/wh6/ui_tree/popup_guard.py) 添加精确 `SAFE_DISMISS` 规则；**严禁**按标题“通知”无条件点击“确定”。

### 2.4 CTP 行情无更新或 Worker 断开
- 先区分休市/非活跃合约与真正断线。
- 检查 `config/runtime.json` 中 `ctp_front` 与 `broker_id` 是否可达。
- 若含中文/空格路径，确认 `--verify-runtime` 中 `ascii_flow` 检查通过（`ctp_worker.py` 自动创建 ASCII flow 目录）。

### 2.5 账户身份不匹配或无法登录
- 核对 `.local/wh6_credentials.json` 与 `config/runtime.json` 中 `bridges.wh6.expected_account` 是否与当前打开的文华 6 模拟账户一致。
- 若触发验证码或服务端认证要求，由用户在 WH6 模拟端手动完成认证，程序不会绕过。

### 2.6 WH6 模拟端实机高频常见现象（`2026-12-21` 上午盘记录）
- **`S04_PRICE:PRICE_DRIFT:actual='对手价'`**：止盈平仓首次执行时，WH6 点击持仓行会将价格框重置为 `'对手价'`。已在 `executor.py` `S05_ACTION` 增加“已选中则跳过重复点击”修复（待下午盘实机复验）。
- **下单/平仓确认弹窗响应慢或 `UNKNOWN_NO_CONFIRM_DIALOG`**：已在 `S07_CONFIRM` 将轮询降至 `15ms`、移除固定 `0.15s` 等待、补全 `下单确认/平仓确认/委托确认` 标题并增加无弹窗委托表快速探测（待下午盘实机复验）。
- **`UNKNOWN_NO_ORDER_ID:已发`**：`au2702` / `sc2702` 实机报单后常先落入该瞬态，再由自动协调在数秒内绑定为 `SUBMITTED` / `FILLED`（无重复单、无卡死）；后续可结合 `reconcile_after_submit` 采样窗口继续优化。
