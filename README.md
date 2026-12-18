# WH_Helper

独立的文华财经 6（WH6）模拟交易工作台、DSV 策略核心与桌面 UI 桥接项目（`v0.1.0`）。

## 目录结构

- `config/`：拆分后的可编辑配置：
  - `runtime.json`：运行环境、CTP 行情前置、恢复策略、状态路径与 WH6 终端设置（无本机硬编码路径与密码）。
  - `trade.json`：DSV 全局策略参数（工作台「保存参数」独立原子写回）。
  - `symbols.json` / `symbols_night.json`：日盘与夜盘默认监控合约清单（工作台增删改合约独立原子写回）。
  - `wh6_credentials.example.json`：本机模拟凭证脱敏模板（实际凭证放 `.local/wh6_credentials.json`，已 gitignore）。
- `src/contracts/`：统一跨层协议、数据模型与 App Root 路径/拆分配置加载器（`paths.py`）。
- `src/strategy_core/`：终端无关的 DSV 策略核心（`dsv/` 规则层、`execution/` 风控与平仓路由、`market/` CTP 只读行情子进程、`runtime/` 执行器与 K 线聚合、`scheduling/` 交易时段与日历、`state/` 状态持久化与协调）。
- `src/bridges/`：交易终端桥接实现（`wh6/` 文华 6 模拟终端 Win32/UIA 分步恢复执行器、UI 空间树、Watchdog 与自恢复；`mock/` 离线模拟桥接）。
- `src/workbench/`：PySide6 策略工作台（`app.py` 壳层、`view_state.py` 纯状态投影、`services/` 账户门禁/配置/引擎控制、`views/` 纯渲染视图）。
- `scripts/`：源码运行入口（`run_wh6_workbench.py` 图形工作台、`run_wh6_sim.py` CLI 运行器、`probe_wh6_fast_input.py` 控件探测脚本）。
- `release/`：Windows x64 便携打包入口与构建脚本（`entry.py`、`WH_Helper.spec`、`build_portable.py`、`README_PORTABLE.txt`）。
- `tools/wh6_inspector/`：WH6 只读 Win32 / UIA 控件树探测与连续监控工具（说明见 [README](tools/wh6_inspector/README.md)）。
- `docs/wh6-operation-manual.md` 与 `docs/wh6-ui-tree.md`：WH6 Ver6.8.964 模拟版现场操作手册与 UI 空间树。

## 快速验证与启动

```powershell
$env:PYTHONPATH = "src"
python -X utf8 -m compileall -q src scripts tools tests
python -X utf8 -c "import contracts, strategy_core, bridges.mock, bridges.wh6, workbench; print('OK')"

# 启动策略工作台（默认读取 config/runtime.json，不自动开启策略交易）
python -X utf8 scripts/run_wh6_workbench.py

# 使用夜盘合约清单启动
python -X utf8 scripts/run_wh6_workbench.py --symbols config/symbols_night.json

# 离线 Mock 诊断模式
python -X utf8 scripts/run_wh6_workbench.py --bridge mock
```

## Windows 便携打包（PyInstaller onedir）

在安装了 `PySide6`、`pywin32`、`comtypes`、`psutil`、`openctp-ctp` 与 `pyinstaller` 的独立虚拟环境中执行：

```powershell
python -X utf8 release/build_portable.py --tag v0.1.0
```

产出位于 `dist/WH_Helper_v0.1.0/` 及 `dist/WH_Helper_v0.1.0-win64.zip`（附 `.sha256` 校验文件），不包含任何 `.local/` 凭证、状态或开发机路径。

## v0.1 开发与发布规范

参见 [v0.1 开发规范与发布计划](docs/v0.1/README.md)，包含架构、关键数据流、交易时序、Bridge 自恢复及打包验收要求。
