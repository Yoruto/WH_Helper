# v0.1 实施与发布验收

返回 [开发规范](README.md) · [架构](architecture.md) · [运行时](runtime.md) · [Bridge 恢复](bridge-recovery.md) · [自动运行能力重建方案](automatic-runtime-recovery.md)。

> **自动运行验收补充（V01-AUTO-RECOVERY）**：发布验收须同时满足 [automatic-runtime-recovery.md](automatic-runtime-recovery.md) 第 11 节测试矩阵（T01–T28）与发布门槛：正常交易日及可自动恢复故障人工干预 0 次、无关异常全局误暂停 0 次、人工修改 `state.json` 0 次、重复报单/错账户/错合约/成交重复应用 0 次，并完成两小时冒烟、完整日盘与完整夜盘模拟盘实机连续运行验收。

本文是开发任务与验收清单，不是测试报告。现有代码和测试只能作为基础；所有状态默认待验证。每项只做到满足个人使用需求，不进行无关重构。

## 1. 代码整改清单

基线 fe1636f（含 `8ea8dd0` 工作台重构）。下列定位用于指导开发，行号可能随提交变化；为避免与历史 Round-2 `FIX-03..07` 编号冲突，本规范统一采用 `V01-FIX-*`。

| ID | 必须处理的实际问题 | 最小实现 | 代码入口 |
| --- | --- | --- | --- |
| V01-FIX-01 | PARTIAL 或没有实际快照时可能启动策略；`check_account_connection` 无锁清理绑定；运行期手工单并发 | trading_ready 门禁覆盖 GUI、CLI、auto-start；绑定状态变更纳入 `WH6_UI_LOCK`；策略运行期间锁定工作台手工平仓/撤单 | workbench/services/account_service.py、workbench/app.py、scripts/run_wh6_sim.py、bridges/wh6/bridge.py |
| V01-FIX-02 | 委托无合同号时匹配历史相似订单；`_prepare()` 过早采集 `before_orders` | 在 S06 紧贴 S07 前采集基线（合同号集合 + 无合同号行签名 + 时间戳），仅唯一有证据的新增记录绑定，否则 UNKNOWN | bridges/wh6/executor.py、strategy_core/state/reconcile.py |
| V01-FIX-03 | 可能发送前未落盘（拖到 `step()` 末尾）；边界后异常视作拒单；读表即解除隔离；工作台无暂停告警与解除入口 | Core 在 S07 边界前原子落盘 `SEND_POSSIBLE`；按正向白名单区分未发送与可能发送；确认结果后才解除隔离；工作台显著展示 `paused`/`UNKNOWN`/`UNTRACKED_POS` 并提供人工核对后 `reset_recovery_pause` 入口 | executor.py、bridge.py、recovery.py、runtime/runner.py、workbench/app.py、workbench/view_state.py |
| V01-FIX-04 | 用户操作导致焦点或参数失效；确认框子串匹配；恢复耗时与 Watchdog 15s 超时冲突 | Check/Execute/Verify、最早失效点回退、精确标签解析确认框；单一单调截止点并与 Watchdog `operation_timeout_seconds` 配套对齐 | executor.py、ui_tree、recovery.py、config/symbols_sim.json |
| V01-FIX-05 | 多品种共用旧资金/持仓快照；`runner.py` 将不可读 `risk_ratio`/`margin`/`frozen_margin` 静默兜底为 `"0"` | 风险增加前刷新或保留未确认占用；禁止将 `None` 伪装为零风险；优先处理可确认安全的退出 | strategy_core/runtime/runner.py、bridges/wh6/bridge.py |
| V01-FIX-06 | 已启用策略配置缺少运行期输入（`morning_open_gap_block_enabled` 缺 `OpenPrice`、`min_days_to_expiry` 无输入）；SHFE/INE 平今/平昨在 WH6 被塌缩 | 接入 CTP `OpenPrice`/`morning_open_price`；明确补齐或显式关闭 `min_days_to_expiry`（杜绝有配置无执行）；闭环或显式限定 SHFE/INE 平今/平昨路由语义，防止拆分意图重复点击同一平仓按钮 | strategy_core/market/ctp_worker.py、ctp_adapter.py、runtime/runner.py、bridges/wh6/bridge.py、executor.py |
| V01-FIX-07 | 打包依赖开发机路径、CWD 相对路径、CTP `python -c` 子进程、中文用户名 `%TEMP%` 路径与未声明资源 | 应用根目录锚定路径、移除硬编码 `D:\wh6模拟版\mytrader_wh.exe`、独立子模式/共享依赖 Worker、CTP ASCII/短路径 flow 目录、资源与依赖完整声明 | pyproject.toml、ctp_adapter.py、ctp_worker.py、bridges/wh6/bridge.py、scripts、发布构建配置 |

保留 2026-12-18 已完成的部分成交保护、PID 重绑定、统一状态解析、交易日切换、时钟禁开、线程退出修复，加入回归，不无理由重写。V01-FIX-01 至 V01-FIX-06 与 [Bridge 恢复合同](bridge-recovery.md) 的所有安全要求共同构成代码最低线。

## 2. 策略一致性

使用现有 tests/strategy_core/test_online_trader_parity.py、test_onlinetrader_fakedata_parity.py 和回归用例。现有 fakedata 测试固定参考 SHA 为 dde3f10148a11b7e8507a871ce0e46f686e1149d；发布时确认该 SHA 是否是使用者要求的基准。如升级，应明确记录新基准及差异，而非静默跟随最新 main。

- 使用 ONLINE_TRADER_ROOT 或其他明确 fixture 路径；不依赖 E 盘默认路径。核心对照数据缺失、参考 SHA 不符或关键用例 skip 均不得算通过。
- 相同策略参数、行情、时间、初始账户及订单事实；对比决策原因、信号消费、订单方向/开平（包括平今平昨）、数量、价格/模式、成交后的保护状态。
- 覆盖普通开仓、夜盘参考与延续开仓、开盘/收盘限制、几何及首分钟过滤、止损/止盈/保护/分阶段退出、挂单取消、部分成交、日内停、交易日切换、多合约。关闭功能无需在默认配置触发，但测试开启时必须触发相应分支。仅比较最终收益或测试数量不足以证明一致性。
- 至少验证一次真实运行入口使用同一策略路径，避免单元测试只覆盖直接调用 run_once 而 Workbench/MultiSymbolRunner 没有接入功能。
- 纯策略与 Mock 回归可在隔离环境执行，不接入真实交易账户。Windows 专项和 WH6 模拟验收单列。

## 3. Bridge 故障注入矩阵

优先在现有测试框架增加 tests/bridges/test_wh6_operation_recovery.py（建议文件名），以模拟控件状态、快照、时钟和调用计数验证。无需构建复杂 UI 模拟器。测试应断言最终结果、发送次数、状态与错误路径，不能只检查日志。

| ID | 输入/故障 | 必须观察到 |
| --- | --- | --- |
| R01 | 鼠标移动但 UI 状态未变 | 不重置已正确步骤 |
| R02 | 输入前焦点转移至其他窗口 | 重新定位；不向错误窗口发送全局按键 |
| R03 | 合约代码被 Delete 清空，面板可能仍显示原合约 | 重新输入并验证输入与面板 |
| R04 | 手数被改成其他值 | 恢复原手数，最终整体复核 |
| R05 | 价格或出价方式被改动 | 恢复并精确读回 |
| R06 | 合约/持仓行切换自动重置手数和价格 | 回退并重验所有受影响字段 |
| R07 | 账户窗口关闭/最小化，旧句柄失效 | 打开/还原，重新定位并读取实际状态 |
| R08 | 已知安全公告或提示弹窗 | 按规则关闭后重新观察 |
| R09 | 确认框 1/10 手、方向、合约或限价不符 | 不确认；仅在明确未发送时回退 |
| R10 | 确认框消失但委托已提交 | 关联实际委托，发送次数为 1 |
| R11 | 超时、无合同号或延迟回报；有同方向历史订单 | UNKNOWN 不误绑、不重复提交；迟到证据可协调 |
| R12 | 持续焦点干扰、合法恢复耗时或重试耗尽 | 单一截止点有界返回或暂停，不无限循环，合法恢复不触发 Watchdog 误隔离 |
| R13 | 恢复期间普通开仓信号过期/策略停止 | 不提交旧意图；Core 重新评估 |
| R14 | 用户改变撤单目标行；原委托已全成/部分成交 | 精确合同号复核；正确终态及累计成交 |
| R15 | 终端退出/PID 变化，恢复时账户不同或快照不可读 | 不恢复交易；原责任保留 |
| R16 | 超时后账户列表可读但未知委托未确定 | 保留未知标记，工作台显著展示暂停告警，不因可读解除暂停；仅在核对后允许人工解除 |
| R17 | 多合约同轮触发且第一笔占用未回报，或风险字段为 None | 第二笔不使用无效/零值伪装风险数据 |
| R18 | 用户停止、S07 边界前落盘后程序崩溃或退出重启 | 未知发送责任可从磁盘恢复；不重复提交；旧线程未退出不得新发送 |
| R19 | 部分成交后撤单、迟到成交、重复快照 | 累计量不回退、不重复入账，保护状态不丢失 |
| R20 | 部分就绪或未取得快照、auto-start、错误账户调用、运行期误点手工平撤 | 不开启交易/不执行错误账户委托；运行期手工平撤被锁定 |

Windows 模拟盘现场最低验证：R02、R03、R04/R05、R07、R08、R09、R10/R11（使用可控模拟或故障注入，禁止真实账户）、R14、R15、R19。其他用例允许用可复现 Mock/回归完成。对于现场难以安全制造的条件，记录替代验证及局限，不能假报实机通过。

## 4. Windows 便携打包

推荐 PyInstaller onedir（不是强制选定具体工具），Windows x64，手动构建即可，不要求 CI/CD 或安装器。

```text
WH_Helper_v0.1.0/
  WH_Helper.exe
  _internal/      # Qt、Win32/UIA、CTP 及 Worker 运行依赖
  config/         # 可编辑示例配置，保留实际策略参数的明确来源
  data/           # 状态，首次运行可创建
  logs/           # 首次运行可创建
  README.txt
```

目录是建议结构，可采用现有 .local 等统一相对路径，只要从资源管理器、快捷方式和不同工作目录启动时行为一致。不要为了改目录迁移不必要的状态格式。

- 明确 Python、PySide6、pywin32、uiautomation/comtypes、psutil、Pillow、openctp_ctp 等实际运行依赖与兼容版本；构建时冻结依赖清单。
- 打包并验证 wh6_ui_map.json、Qt 插件、CTP 原生库和其他运行资源；缺失应清晰报错。
- 解决 ctp_adapter.py 对 `E:\online-trader\.venv` 和 `python -c` 启动模式的依赖：优先采用同一 `_internal/` 下的主 exe 子模式（如 `WH_Helper.exe --ctp-worker`）或 PyInstaller 共享依赖双入口，避免复制两份运行环境或随包塞入完整 Python 解释器，且冻结主 exe 不直接假装 Python 解释器。行情 Worker 继续仅提供 MdApi。注意 Windows 中文用户名会导致 `%TEMP%` 含非 ASCII 字符，CTP C++ `CreateFtdcMdApi` 建流目录须使用纯 ASCII 路径或 Windows 短路径（`GetShortPathNameW`）兜底。
- 文华6本体由用户单独安装；启动路径、模拟账户和本地凭证可配置，移除 `bridge.py` / 默认配置中硬编码的 `D:\wh6模拟版\mytrader_wh.exe`，并将 `.local/`、`config/` 等相对路径统一锚定到便携包根目录（冻结态为 `sys.executable` 所在目录）而非进程当前工作目录（CWD）。包中不得包含私人凭证、真实账户配置、个人运行状态或日志。
- 默认启动工作台，显式启动策略；保留 Mock 离线诊断。版本标记统一为 v0.1.0-rc.N 或 v0.1.0，并记录构建 commit SHA；发布前统一仓库版本号（当前 `pyproject.toml` 为 0.2.0）并核对根 README 启动说明。
- 打包前确认 config/symbols_sim.json 的策略参数（最新提交调整过开仓偏移与撤单时间）；将其视为使用者配置，不擅自改策略。
- 在无开发环境的 Windows 目标环境检查解压、启动、行情、配置、日志、状态保存；建议至少验证一个含空格/中文的路径。允许依赖已安装的 WH6 模拟版与系统运行库，不允许隐式依赖 OnlineTrader 工作目录或本机 Python。

## 5. 发布门槛（9 项）

- [ ] A01 便携包在目标 Windows 环境解压并启动，无开发机依赖。
- [ ] A02 可验证同一 WH6 模拟账户，资金/持仓/委托实际可读，未就绪不启动交易。
- [ ] A03 CTP 行情正常，断开/无新行情不产生错误新开仓，必要时钟任务运行。
- [ ] A04 确认的 OnlineTrader 基准与核心策略一致性通过，关键测试无跳过；已启用策略配置均具备真实运行期输入（无有配置无执行），SHFE/INE 平今/平昨行为与规范一致。
- [ ] A05 配置合约同步、正常开仓/平仓、止损/止盈、撤单、部分成交及委托状态协调可用；策略运行期间手工报撤单受控锁定。
- [ ] A06 R01-R20 的核心恢复与安全测试通过，操作异常不误报、不重复报撤单。
- [ ] A07 已知弹窗处理、终端恢复及无法处理时的安全暂停、工作台显著告警与人工核对后解除暂停可用。
- [ ] A08 停止、退出、重启及状态恢复符合运行时合同，不重放旧委托。
- [ ] A09 包内配置、资源、依赖及说明完整，无私人凭证；版本与构建 SHA 可追溯。

发布证据最小格式：构建 SHA、参考 OnlineTrader SHA、OS/Python/WH6 版本、测试命令、通过/失败/跳过数量、关键用例结果、模拟终端操作证据、包文件名/校验值及尚存限制。关键测试失败或跳过、错误账户/重复委托/漏执行保护等明确问题、无法独立启动均阻止正式发布。

不要求跑遍所有市场、所有终端、所有异常弹窗或连续 7×24 小时无人值守；日盘/夜盘规则需有回放证据，现场覆盖实际配置涉及的关键行为即可。只使用 Mock 与 WH6 模拟账户，不进行真实委托。没有实际证据的项目维持待验收，不因文档 PR 合并就标记通过。
