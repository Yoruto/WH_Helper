# 测试与验收指南

---

## 1. 日常只读静态检查

```powershell
$env:PYTHONPATH = "src"
python -X utf8 -m compileall -q src scripts tools tests
python -X utf8 -c "import contracts, strategy_core, bridges.mock, bridges.wh6, workbench; print('OK')"
```

### 代码规范与格式化（本地可选工具链）

项目在 [pyproject.toml](../pyproject.toml)、[.editorconfig](../.editorconfig) 与 [.pre-commit-config.yaml](../.pre-commit-config.yaml) 中配置了 Ruff、Mypy 与 pre-commit（当前未接入 CI，按需本地运行）。首次使用可安装开发依赖并启用提交钩子：

```powershell
python -X utf8 -m pip install -e ".[dev]"
pre-commit install
```

日常检查与格式化命令（仅对本任务涉及文件或全仓只读核查使用，避免无意义全仓重排）：

```powershell
# 缺陷基线检查（与 OnlineTrader 对齐）
python -X utf8 -m ruff check src scripts tools tests

# 格式检查 / 针对指定文件格式化（line-length = 120，双引号，line-ending = auto）
python -X utf8 -m ruff format --check src scripts tools tests
python -X utf8 -m ruff format <path>

# 可选：渐进式规则检查（如 import 排序 / 未使用导入）
python -X utf8 -m ruff check --select I,F401,F541,F841 <path>

# 类型检查（宽松基线配置）
python -X utf8 -m mypy src
```

---

## 2. 离线自动化测试套件

使用 `pytest` 或 `unittest` 运行（按需指定目录或文件）：

```powershell
$env:PYTHONPATH = "src"
python -X utf8 -m pytest -q
```

### 测试文件与覆盖映射

| 领域 | 测试文件 | 覆盖重点 |
| --- | --- | --- |
| 自动运行能力重建 | [tests/test_v01_auto_recovery.py](../tests/test_v01_auto_recovery.py) | 只读超时不生成 `UNKNOWN`、暂停不阻塞恢复循环、重连退避、局部 `UNKNOWN`、自动协调解除 |
| v0.1 M1 / 复审回归 | [tests/test_m1_v01_fixes.py](../tests/test_m1_v01_fixes.py)、[tests/test_review_regressions.py](../tests/test_review_regressions.py)、[tests/test_round2_fixes.py](../tests/test_round2_fixes.py) | 账户门禁、发送边界、复审修复回归 |
| 打包与拆分配置 | [tests/test_m4_packaging_and_config.py](../tests/test_m4_packaging_and_config.py) | App Root 锚定、拆分配置读写、`mock`/`wh6` 状态隔离、打包清单与审计规则 |
| 工作台实盘/账户检查 | [tests/test_workbench_live_and_account_checks.py](../tests/test_workbench_live_and_account_checks.py) | 账户身份校验、启动门禁与状态显示 |
| Mock 桥接 | [tests/bridges/test_mock_bridge.py](../tests/bridges/test_mock_bridge.py) | 离线桥接基本撮合与回报 |
| WH6 桥接与 UI 树 | [tests/bridges/test_wh6_mapping.py](../tests/bridges/test_wh6_mapping.py)、[tests/bridges/test_wh6_ui_tree.py](../tests/bridges/test_wh6_ui_tree.py)、[tests/bridges/test_wh6_operation_recovery.py](../tests/bridges/test_wh6_operation_recovery.py)、[tests/bridges/test_wh6_recovery_and_watchdog.py](../tests/bridges/test_wh6_recovery_and_watchdog.py) | 控件映射、弹窗分类、分步回退恢复（含平仓行重置 `'对手价'` 防循环、确认弹窗扩展标题与渲染重试、无弹窗快速短路）、Watchdog 与 RecoveryManager |
| 策略核心与对齐 | [tests/strategy_core/test_strategy_core.py](../tests/strategy_core/test_strategy_core.py)、[tests/strategy_core/test_online_trader_parity.py](../tests/strategy_core/test_online_trader_parity.py)、[tests/strategy_core/test_onlinetrader_fakedata_parity.py](../tests/strategy_core/test_onlinetrader_fakedata_parity.py)、[tests/strategy_core/test_night_session_bugfixes.py](../tests/strategy_core/test_night_session_bugfixes.py) | DSV 核心逻辑、与 OnlineTrader 同输入对齐、夜盘边界修复 |
| 工作台架构与服务 | [tests/workbench/test_architecture_boundaries.py](../tests/workbench/test_architecture_boundaries.py)、[tests/workbench/test_view_state.py](../tests/workbench/test_view_state.py)、[tests/workbench/test_services.py](../tests/workbench/test_services.py)、[tests/workbench/test_engine_controller.py](../tests/workbench/test_engine_controller.py)、[tests/workbench/test_symbol_editor_and_io.py](../tests/workbench/test_symbol_editor_and_io.py) | 分层守卫、纯视图投影、服务逻辑、合约编辑与 CSV/XLSX 导入导出 |
| 集成测试 | [tests/integration/test_workbench_mock.py](../tests/integration/test_workbench_mock.py) | 工作台 + Mock 桥接端到端联调 |
| FakeData 回放与故障恢复 | [tests/fakedata/test_fakedata_suite.py](../tests/fakedata/test_fakedata_suite.py) | `FD-01`–`FD-08`：全市场回放、微结构极端行情、只读超时、发送前失败、丢回报迟到绑定、部分成交撤单、局部 `UNKNOWN` 隔离、夜盘跨午夜重启 |

### FakeData 离线回放与故障注入命令

```powershell
$env:PYTHONPATH = "src"

# 1. 使用 OnlineTrader 的 synthetic SQLite fixture（默认优先自动探测 sibling online-trader）
python -X utf8 tests/fakedata/run_fakedata.py --fixture E:\online-trader\qa\fixtures\market\synthetic\2026-11-25-fullmarket-v1\market_fixture.sqlite3

# 2. 使用本地确定性生成器（不依赖外部目录）
python -X utf8 tests/fakedata/run_fakedata.py --generate --seed 20261219 --minutes 20
```

报告输出至 `.local/fakedata-reports/<timestamp>/summary.json`（包含 Git `SHA`、fixture 来源与 SHA-256、种子及 `FD-01`–`FD-08` 明细）。

---

## 3. 验收隔离与报告规范

- **范围隔离**：离线单测、Mock 集成测试、WH6 模拟版实机测试、便携包/EXE 实际启动验收必须分别报告，**严禁将离线通过混写为模拟盘或最终制品通过**。
- **验收声明要素**：记录完整 Git `SHA`、测试命令/场景、运行环境、以及 `PASS / FAIL / SKIP / NOT_RUN` 计数。
- **实机清单**：发布前需核对 [docs/v0.1/review-release-checklist.md](v0.1/review-release-checklist.md) 与 [docs/v0.1/automatic-runtime-recovery.md §11](v0.1/automatic-runtime-recovery.md#11-测试矩阵与验收标准)（T01–T24）。
- **最近记录（2026-12-21）**：
  - 离线：`tests/bridges` 43/43 `OK`（含新增 3 条回归）、`tests/workbench/test_architecture_boundaries.py` 2/2 `OK`、`compileall` 与导入检查通过。
  - WH6 模拟盘上午实测（修复前 `28c7c4d` 基线，`10:18–11:30`）：`au2702` +40 成交、`sc2702` +47 成交，共 +87 笔模拟成交、`0` `STATE_DRIFT`、`0` 崩溃；发现的 `S04_PRICE:PRICE_DRIFT:actual='对手价'`（13 次）与确认弹窗/无弹窗快路径已在当前提交修复，**待实机复验**。
