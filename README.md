# WH_Helper

独立的 Windows 文华财经 6（WH6）模拟交易工作台、DSV 策略核心与桌面 UI 桥接项目（`v0.4.0`）。采用**策略核心、终端桥接与桌面工作台解耦**架构，默认仅面向 WH6 模拟版账户与 CTP 只读行情。

---

## 快速启动

### 1. 便携版 / 安装版

配置好模拟凭证后，直接双击 `WH_Helper.exe`。程序会：
1. 将所有相对路径锚定到程序根目录（支持含中文/空格路径）；
2. 读取拆分配置 `config/runtime.json`、`config/trade.json`、`config/symbols.json`（不依赖开发环境或本机硬编码路径）；
3. 启动 PySide6 策略工作台，默认**不自动开启策略交易**（需显式传入 `--auto-start` 或在界面点击「启动策略」）。

### 2. 源码开发入口（Windows / Python ≥ 3.11）

```powershell
$env:PYTHONPATH = "src"

# 启动策略工作台（默认读取 config/runtime.json，不自动开启策略交易）
python -X utf8 scripts/run_wh6_workbench.py

# 使用夜盘合约清单启动
python -X utf8 scripts/run_wh6_workbench.py --symbols config/symbols_night.json

# 离线 Mock 诊断模式（不连接文华6）
python -X utf8 scripts/run_wh6_workbench.py --bridge mock

# CLI 运行器与控件探测
python -X utf8 scripts/run_wh6_sim.py
python -X utf8 scripts/probe_wh6_fast_input.py
```

日常源码改动后的只读静态检查：

```powershell
$env:PYTHONPATH = "src"
python -X utf8 -m compileall -q src scripts tools tests
python -X utf8 -c "import contracts, strategy_core, bridges.mock, bridges.wh6, workbench; print('OK')"
```

### 3. Windows 便携打包（PyInstaller onedir）与安装器

在安装了 `PySide6`、`pywin32`、`comtypes`、`psutil`、`openctp-ctp` 与 `pyinstaller` 的独立虚拟环境中执行：

```powershell
python -X utf8 release/build_portable.py --tag v0.4.0
```

产出位于 `dist/WH_Helper_v0.4.0/` 及 `dist/WH_Helper_v0.4.0-win64.zip`（附 `.sha256` 校验文件），不包含任何 `.local/` 凭证、状态或开发机路径。如需打包 Inno Setup 安装器，可使用 [release/WH_Helper.iss](release/WH_Helper.iss)。

---

## 文档导航

| 文档 | 核心职责 |
| --- | --- |
| [HANDOVER.md](docs/HANDOVER.md) | 启动入口、任务导航、未决事项与版本核实 |
| [v0.5.0 工程瘦身提案](docs/v0.5.0/README.md) | 遗留代码清理、工作台功能取舍、Bridge 协议、交易与状态治理、回归验收（待评审） |
| [v0.3.1 开发实施计划](docs/v0.3.1/README.md) | 待实现的交易执行、账户协调、配置修复及回归验收 |
| [AGENTS.md](AGENTS.md) | AI 与工程师开发规范、安全红线、授权门禁与交付约束 |
| [architecture.md](docs/architecture.md) | 系统分层、执行路径（`wh6` / `mock`）、完整模块边界地图 |
| [runtime.md](docs/runtime.md) | 自动连接/心跳/恢复、三类操作超时、`UNKNOWN` 自动协调、Runner 主循环与风险控制 |
| [strategy.md](docs/strategy.md) | DSV 策略规则、OnlineTrader 对齐基准、参数定义、日历与夜盘修复 |
| [workbench.md](docs/workbench.md) | PySide6 工作台分层、纯视图状态、服务层、合约编辑与 CSV/XLSX 批量导入导出 |
| [storage.md](docs/storage.md) | App Root 路径锚定、拆分配置、模拟凭证模板、`StateStore` 单写者持久化与状态隔离 |
| [testing.md](docs/testing.md) | 静态检查、回归测试矩阵、OnlineTrader 差分对照、架构边界测试与独立验收规范 |
| [delivery.md](docs/delivery.md) | PyInstaller 便携包、Inno Setup 安装器、自检子模式（`--verify-runtime` / `--smoke-test`）与安全审计 |
| [diagnostics.md](docs/diagnostics.md) | WH6 只读探测器、运行日志、弹窗与 UI 树诊断及常见排障链路 |
| [v0.1/README.md](docs/v0.1/README.md) | 自动运行能力重建方案、Bridge 自恢复规范与发布复审清单（已合并重复草稿） |
| [wh6-operation-manual.md](docs/wh6-operation-manual.md) | WH6 Ver6.8.964 模拟版现场操作手册 |
| [wh6-ui-tree.md](docs/wh6-ui-tree.md) | WH6 模拟版 UI 空间树与控件映射依据 |
| [tools/wh6_inspector/README.md](tools/wh6_inspector/README.md) | WH6 只读 Win32 / UIA 控件树探测与连续监控工具 |
