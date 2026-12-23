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
| WH6 桥接与 UI 树 | [tests/bridges/test_wh6_mapping.py](../tests/bridges/test_wh6_mapping.py)、[tests/bridges/test_wh6_ui_tree.py](../tests/bridges/test_wh6_ui_tree.py)、[tests/bridges/test_wh6_operation_recovery.py](../tests/bridges/test_wh6_operation_recovery.py)、[tests/bridges/test_wh6_recovery_and_watchdog.py](../tests/bridges/test_wh6_recovery_and_watchdog.py)、[tests/bridges/test_wh6_trades_sync.py](../tests/bridges/test_wh6_trades_sync.py) | 控件映射、弹窗分类、分步回退恢复（含平仓行重置 `'对手价'` 防循环、确认弹窗扩展标题与渲染重试、无弹窗快速短路）、Watchdog 与 RecoveryManager、按需 `2412` 成交盈亏/手续费同步与冷却门控 |
| 策略核心与对齐 | [tests/strategy_core/test_strategy_core.py](../tests/strategy_core/test_strategy_core.py)、[tests/strategy_core/test_online_trader_parity.py](../tests/strategy_core/test_online_trader_parity.py)、[tests/strategy_core/test_onlinetrader_fakedata_parity.py](../tests/strategy_core/test_onlinetrader_fakedata_parity.py)、[tests/strategy_core/test_night_session_bugfixes.py](../tests/strategy_core/test_night_session_bugfixes.py)、[tests/strategy_core/test_ttl_expiry_and_convergence.py](../tests/strategy_core/test_ttl_expiry_and_convergence.py)、[tests/strategy_core/test_fact_sync_phase1.py](../tests/strategy_core/test_fact_sync_phase1.py)、[tests/strategy_core/test_close_reconciliation_invariance.py](../tests/strategy_core/test_close_reconciliation_invariance.py) | DSV 核心逻辑、与 OnlineTrader 同输入对齐、夜盘边界修复、短 TTL 释放与迟到重绑、`CONVERGE_EXCESS_POS` 目标/事实持仓收敛、尾盘强平优先调度、外部事实无损传递、持仓对账与减仓不变量（150 组三表刷新顺序矩阵 + A01–A14 + 未入账人工缩量 `lag_repeat` + `schema v2` 迁移） |
| 工作台架构与服务 | [tests/workbench/test_architecture_boundaries.py](../tests/workbench/test_architecture_boundaries.py)、[tests/workbench/test_view_state.py](../tests/workbench/test_view_state.py)、[tests/workbench/test_services.py](../tests/workbench/test_services.py)、[tests/workbench/test_engine_controller.py](../tests/workbench/test_engine_controller.py)、[tests/workbench/test_symbol_editor_and_io.py](../tests/workbench/test_symbol_editor_and_io.py)、[tests/workbench/test_expiry_and_instrument_meta.py](../tests/workbench/test_expiry_and_instrument_meta.py) | 分层守卫、纯视图投影、服务逻辑、合约编辑与 CSV/XLSX 导入导出、节假日到期日规则与合约规格校验 |
| 集成测试 | [tests/integration/test_workbench_mock.py](../tests/integration/test_workbench_mock.py) | 工作台 + Mock 桥接端到端联调 |
| FakeData 回放与故障恢复 | [tests/fakedata/test_fakedata_suite.py](../tests/fakedata/test_fakedata_suite.py) | `FD-01`–`FD-08`：全市场回放、微结构极端行情、只读超时、发送前失败、丢回报迟到绑定、部分成交撤单、局部 `UNKNOWN` 隔离与 TTL 释放防重、夜盘跨午夜重启 |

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
  - 离线（工作树基于 `c09d3a2` + 未提交 OnlineTrader 对齐改动）：`compileall` 与核心模块导入 `IMPORT_OK`；`pytest -q` 为 `216 passed, 53 subtests passed, 1 failed`（唯一失败 `test_b05_wh6_terminal_fixed_lock_blocks_copied_dir` 仅因运行中的模拟工作台持有真实 Windows `wh6_terminal` 互斥锁）。`tests/strategy_core/test_ttl_expiry_and_convergence.py` 与 `FD-07` 均通过。
  - WH6 模拟盘全天实测（`soak_02`，`文华模拟 - 131*****959`，**不包含**上述未提交 TTL/收敛改动）：
    - 上午（`28c7c4d`，`10:18–11:30`）：`au2702` +40 成交、`sc2702` +47 成交（共 +87 笔），`0` `STATE_DRIFT`、`0` 崩溃；发现 `S04_PRICE:PRICE_DRIFT:actual='对手价'`（13 次）、确认弹窗/无弹窗超时（14 次）与 `UNKNOWN_NO_ORDER_ID`（82 次）。
    - 下午（`c09d3a2`，`13:36–15:00:47`）：+121 笔成交记录（`sc2702` +120、`al2702` +1），**`CONFIRMED_NO_DIALOG` `128/128`（100%）**、交易时段 `UNKNOWN_NO_ORDER_ID` `0`（仅 `15:00:30` 闭市后 `al2702` 平仓 1 次）、`S04_PRICE:PRICE_DRIFT:actual='对手价'` `0`、`STATE_DRIFT` `0`；`WH6 UI 锁等待超时 (5.00s)` 10 次（7 只读 + 3 发送前 `REJECTED`，零虚假 `UNKNOWN`，全部自愈）。遗留问题：`SHFE.au2702` 上午 `11:30:25` 的 `UNKNOWN` 冻结全下午且 WH6 为空；`INE.sc2702` 遗留孤立 `LONG×1 @ 576.90`（`2L3H736029`）；可见确认弹窗点击分支因勾选“不再提示”**未实机命中**。
