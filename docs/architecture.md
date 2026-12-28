# 系统架构与模块边界

## 1. 整体分层

`WH_Helper` 采用**策略核心、终端桥接、桌面工作台**三层解耦的单机 Windows 架构，通过统一的 `contracts` 协议协作：

```text
用户 (Windows 交互桌面)
  │
  ▼
Workbench (PySide6, src/workbench/)
  ├── app.py / factory.py                 ──► 壳层装配、引擎启停、配置热加载与弹窗/告警呈现
  ├── view_state.py / reasons.py          ──► 纯状态投影（无 Qt 依赖）：4 类用户状态与原因文案
  ├── instrument_identity.py              ──► 合约代码标准化、品种元数据、交割月与到期日校验
  ├── services/                           ──► account_service / config_service / engine_controller /
  │                                           params_schema / symbol_io / update_service /
  │                                           diagnostics_bundle / ai_supervisor (纯标准库, 无 Qt 依赖)
  └── views/                              ──► 纯渲染视图（header_bar / workspace_view / orders_view /
                                              strategy_view / diagnostics_view / symbol_dialog）
  │
  ▼  控制与快照查询（同进程控制器线程）
Strategy Core (src/strategy_core/)
  ├── runtime/runner.py + bars.py         ──► MultiSymbolRunner 主循环、K 线聚合、定时时钟任务
  ├── dsv/                                ──► 终端无关 DSV 规则（entry / sizing / price / protection /
  │                                           transition / business_statistics）
  ├── execution/                          ──► order_risk / close_routes / policy / types
  ├── scheduling/                         ──► 交易时段（sessions.py）与交易日历（calendar.py）
  ├── state/reconcile.py + store.py       ──► 自动协调与单写者原子持久化 (StateStore)
  └── market/ctp_market.py + ctp_worker.py ◄── 隔离只读子进程（--ctp-worker，仅 MdApi，无 TraderApi）
  │
  ▼  TradingBridge 接口 (src/contracts/bridge.py)
Bridges (src/bridges/)
  ├── wh6/                                ──► 文华财经 6 模拟终端桥接（RPA 单线程 STA Actor 架构）
  │     ├── bridge.py                     ──► 统一接口、身份绑定、三类操作超时分类与轻量 _map_lock
  │     ├── rpa_actor.py                  ──► 单线程 STA COM 工作者、优先级命令队列与 P5 轮询合并去重
  │     ├── rpa_preflight.py              ──► 有界 SendMessageTimeout、窗口活性探测与 STA UIA 初始化
  │     ├── reader.py                     ──► 资金/持仓/委托/成交/当前合约读取（区分 None 与 []）
  │     ├── executor.py                   ──► 分步 UI 执行、读回校验与发送边界判定
  │     ├── watchdog.py + recovery.py     ──► 心跳检测、TerminalPhase 单一枚举生命周期 FSM 与退避重连
  │     ├── launcher.py + window.py       ──► 终端启动、登录、窗口定位与防假死恢复
  │     ├── guard.py + watchlist.py       ──► 模拟身份门禁与自选列表同步
  │     └── ui_tree/                      ──► schema / win32_adapter / classifier / popup_guard /
  │                                           router / wh6_ui_map.json
  └── mock/                               ──► 离线模拟桥接（--bridge mock，状态路径隔离）
```

---

## 2. 执行路径

| 路径 | 入口与桥接 | 适用合同 |
| --- | --- | --- |
| **WH6 模拟版（默认生产路径）** | `scripts/run_wh6_workbench.py` / `WH_Helper.exe` + `bridges/wh6/` | 连接真实文华 6 模拟终端与 CTP 只读行情；强制校验模拟身份与绑定账号；状态写入 `.local/wh6-bridge/state.json`。 |
| **离线 Mock 诊断路径** | `--bridge mock` + `bridges/mock/` | 不连接文华 6；状态隔离写入 `.local/mock-bridge/state.json`；用于离线调试与集成测试。 |
| **只读行情子进程** | `--ctp-worker`（`strategy_core/market/ctp_worker.py`） | 仅创建 CTP `MdApi`，崩溃/阻塞不影响主进程；严禁创建 `TraderApi` 或访问交易状态。 |

---

## 3. 模块边界导航

| 模块领域 | 核心源码入口 | 负责职责 (`owns`) | 禁止越权 (`must_not_own`) |
| --- | --- | --- | --- |
| **跨层协议与路径锚定** | [contracts/bridge.py](../src/contracts/bridge.py)、[contracts/models.py](../src/contracts/models.py)、[contracts/instruments.py](../src/contracts/instruments.py)、[contracts/market.py](../src/contracts/market.py)、[contracts/paths.py](../src/contracts/paths.py) | `TradingBridge` 抽象、标准快照/委托/持仓/成交模型、共享合约规格与节假日到期日规则、`app_root()` / `bundle_root()` 与拆分配置原子读写 | 依赖 Qt、Win32/UIA 或 CTP 原生库 |
| **DSV 策略规则（纯逻辑）** | `src/strategy_core/dsv/`（`entry_rules.py`、`sizing_rules.py`、`price_rules.py`、`protection_rules.py`、`transition.py`、`business_statistics.py`）、`src/strategy_core/domain/` | 信号评估、手数计算、价格规则、保护状态机、日内业务统计 | 访问 UI、Win32、文件 I/O、bridge 实现 |
| **执行风控与调度** | `src/strategy_core/execution/`（`order_risk.py`、`close_routes.py`、`policy.py`、`types.py`）、`src/strategy_core/scheduling/`（`calendar.py`、`sessions.py`） | 风险校验、平仓路由、交易时段与日历判定 | 直接操控终端控件或绕过 Runner 发单 |
| **策略运行时与状态** | `src/strategy_core/runtime/`（`runner.py`、`bars.py`）、`src/strategy_core/state/`（`reconcile.py`、`store.py`） | 多合约主循环、K 线聚合、`UNKNOWN` 自动协调、`StateStore` 单写者原子持久化 | 依赖文华 UI 控件、以空表推断未发送 |
| **CTP 只读行情** | `src/strategy_core/market/`（`ctp_worker.py`、`ctp_market.py`、`ctp_adapter.py`、`market_data.py`） | 隔离进程行情连接、登录、订阅、断线重连与 ASCII flow 目录管理 | 创建 `TraderApi`、下单/撤单、假定行情连接具备交易查询权限 |
| **WH6 模拟终端桥接** | `src/bridges/wh6/`（`bridge.py`、`reader.py`、`executor.py`、`watchdog.py`、`recovery.py`、`launcher.py`、`window.py`、`guard.py`、`watchlist.py`、`status.py`）与 `ui_tree/` | 终端启停/登录/窗口恢复、串行 UI 操作、快照读取、PopupGuard 安全弹窗关闭、三类超时分类 | 重新定义策略规则、在可能发送后盲目重试、绕过身份认证 |
| **Mock 离线桥接** | [bridges/mock/bridge.py](../src/bridges/mock/bridge.py) | 离线撮合与测试仿真实现 | 读写 `wh6` 状态文件或接入实盘 |
| **工作台壳层与服务** | [workbench/app.py](../src/workbench/app.py)、[factory.py](../src/workbench/factory.py)、[view_state.py](../src/workbench/view_state.py)、[instrument_identity.py](../src/workbench/instrument_identity.py)、`src/workbench/services/` | 窗口装配、引擎启停、配置校验与保存、合约 CSV 导入导出、状态投影 | 直接覆写 `state.json`、绕过 Core/Bridge 发单；纯逻辑模块严禁导入 `PySide6` |
| **工作台纯渲染视图** | `src/workbench/views/`（`header_bar.py`、`workspace_view.py`、`orders_view.py`、`strategy_view.py`、`diagnostics_view.py`、`symbol_dialog.py`、`common.py`） | 仅基于投影视图状态渲染 UI 与派发用户意图 | 导入 `bridges`、`contracts`、`strategy_core.state`、`workbench.services` |
| **发行与工具** | `release/`（`build_green.py`、`requirements-green.lock`、`entry.py`、`build_portable.py`、`WH_Helper.spec`、`WH_Helper.iss`）、`tools/wh6_inspector/` | 绿色免安装客户包与审计、PyInstaller 统一引导（含 `--ctp-worker` / `--verify-runtime` / `--smoke-test`）与脱敏便携打包、可选安装器与只读 UI 探测器 | 修改交易策略语义、在脱敏包夹带 `.local/` 隐私或纳入实盘凭证 |

上述工作台分层边界由 [tests/workbench/test_architecture_boundaries.py](../tests/workbench/test_architecture_boundaries.py) 自动校验。
