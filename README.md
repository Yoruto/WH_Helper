# WH_Helper

独立的文华财经 6（WH6）模拟交易工作台、DSV 策略核心与桌面 UI 桥接项目。

## 目录结构

- `src/contracts/`：统一跨层协议与数据模型（`TradingBridge`、`MarketFeed`、`OrderIntent`、`ExecutionResult`、`AccountSnapshot`、`AccountConnectionReport`）。
- `src/strategy_core/`：终端无关的 DSV 策略核心（`dsv/` 规则层、`execution/` 风控与平仓路由、`market/` CTP 只读行情子进程、`runtime/` 执行器与 K 线聚合、`scheduling/` 交易时段与日历、`state/` 状态持久化与协调）。
- `src/bridges/`：交易终端桥接实现（`wh6/` 文华 6 模拟终端 Win32/UIA 执行、UI 空间树、Watchdog 与自恢复；`mock/` 离线模拟桥接）。
- `src/workbench/`：PySide6 策略工作台（`app.py` 壳层、`view_state.py` 纯状态投影、`services/` 账户门禁/配置/引擎控制、`views/` 纯渲染视图）。
- `scripts/`：运行入口（`run_wh6_workbench.py` 图形工作台、`run_wh6_sim.py` CLI 运行器、`probe_wh6_fast_input.py` 控件探测脚本）。
- `tools/wh6_inspector/`：WH6 只读 Win32 / UIA 控件树探测与连续监控工具（说明见 [README](tools/wh6_inspector/README.md)）。
- `docs/wh6-operation-manual.md` 与 `docs/wh6-ui-tree.md`：WH6 Ver6.8.964 模拟版现场操作手册与 UI 空间树。

## 快速验证与启动

```powershell
$env:PYTHONPATH = "src"
python -X utf8 -m compileall -q src scripts tools
python -X utf8 -c "import contracts, strategy_core, bridges.mock, bridges.wh6, workbench; print('OK')"

# 启动策略工作台（默认不自动开启策略交易）
python -X utf8 scripts/run_wh6_workbench.py --config config/symbols_sim.json
```

## v0.1 开发与发布规范

参见 [v0.1 开发规范与发布计划](docs/v0.1/README.md)，包含架构、关键数据流、交易时序、Bridge 自恢复及打包验收要求（待实现和验收）。
