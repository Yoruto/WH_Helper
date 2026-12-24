# 瘦身验收与故障复现

[返回实施总览](README.md) · [现有测试合同](../testing.md) · [实机与发布检查](../v0.1/review-release-checklist.md)

本文分别标记既有仓库用例、独立复现结果和待补测试。S01 只要求同一批输入保持行为。S02 至 S05 的产品变更与修复必须写明预期差异。已有缺陷不因两次结果相同而算作修复。

## 1. 已完成的 S01 对照

基线 `ffd1250de02286a11c1ea250533c01e20a0241b7`，候选为基于该提交导出的独立临时副本，净删 760 行，未提交到此分支。归档目录无 Git 元数据，候选的回放报告会显示 `commit=unknown`。复验时同时记录母提交和实际差异。没有验证发行包或真实 WH6 窗口。

| 项目 | 基线 | 试删副本 | 解释 |
| --- | --- | --- | --- |
| Python 文件编译、当前 Ruff 规则 | 通过 | 通过 | 不替代导入和运行检查 |
| 可移植子集 | 145 通过，159 个子测试通过 | 相同 | 覆盖策略、Mock、控制器、视图和回放 |
| 合成全市场样本 FD | 8/8 | 8/8 | OnlineTrader 合成数据 |
| 读取项目真实参数的 RV | 7/7，0 WARN | 7/7，0 WARN | Mock 账户，不能据此宣称实机通过 |
| Linux 全量 pytest，严格差分，允许继续收集 | 242 通过，16 失败，20 个收集错误，171 个子测试通过 | 同名失败与收集错误一致 | 12 项依赖 Windows 执行环境，另 4 项及 20 个收集错误涉及 win32api |
| 独立故障注入 | 16 个方法，3 个方法全通过，13 个方法有失败，17 条失败断言 | 同名失败一致 | 见下列编号，含多个输入变体。独立脚本不随文档 PR 提交 |

各组存在重叠，不得将通过数相加。独立测试仅对缺少的 Windows 导入提供占位，使用真实纯数据转换和 Mock 动作。它没有验证 UIA 刷新概率、窗口句柄、真实点击、账户连接或原生 CTP。

## 2. 可重复运行的离线检查

在仓库根目录使用已准备好的隔离环境。下方试删记录的 Linux 基线为 Linux x86_64、CPython 3.13.5、pytest 9.2.0、Ruff 0.17.8 与 Qt offscreen，依赖参考 [pyproject.toml](../../pyproject.toml)。Linux 示例使用 Bash，故意列出精确测试文件，避免把不同选择集的通过数相互比较；**Windows（目标运行与交付平台）PowerShell 5.1 等效执行方式见 §2.5，且 Windows 全量回归必须直接运行完整 `pytest`，不得使用 `--continue-on-collection-errors` 掩盖错误。**

### 2.1 规模与导入

```bash
export PYTHONPATH=src:.
export QT_QPA_PLATFORM=offscreen
python -X utf8 -m compileall -q src scripts tools tests
ruff check src scripts tools tests
python -X utf8 - <<'PY'
import ast
from collections import Counter
from pathlib import Path
import subprocess
from strategy_core.runtime import MultiSymbolRunner, default_symbol_spec, default_trade_settings
import contracts
import bridges.mock
import workbench

files, lines = Counter(), Counter()
names = subprocess.check_output(["git", "ls-files", "src/*.py", "tests/*.py"], text=True)
for name in names.splitlines():
    path = Path(name)
    data = path.read_text(encoding="utf-8-sig")
    group = path.parts[1] if path.parts[0] == "src" else "tests"
    files[group] += 1
    lines[group] += len(data.splitlines())
    for node in ast.walk(ast.parse(data)):
        if isinstance(node, ast.FunctionDef) and node.name in {"run_once", "reconcile_symbol_state"}:
            print(name, node.name, node.end_lineno - node.lineno + 1)
for group in sorted(files):
    print(group, files[group], lines[group])
PY
```

### 2.2 可移植回归子集

```bash
export PYTHONPATH=src:.
export QT_QPA_PLATFORM=offscreen
core=(
  auto_sizing_and_partial_fill batch2_open_alignment_and_startup_freeze
  batch3_first_minute_jump_contract batch4_adoption_and_out_of_list_convergence
  close_reconciliation_invariance entry_bar_consumption_contract
  m6_runner_scheduling online_trader_parity strategy_core
  ttl_expiry_and_convergence v031_m1_p0 v031_m1_s4_s6 v031_m2
  v040_review_9c0b57e_regressions v040_root_cause_fixes
)
cases=()
for name in "${core[@]}"; do
  cases+=("tests/strategy_core/test_${name}.py")
done
python -X utf8 -m pytest -q --tb=short "${cases[@]}" \
  tests/workbench/test_{architecture_boundaries,engine_controller,view_state}.py \
  tests/bridges/test_mock_bridge.py tests/fakedata/test_fakedata_suite.py
```

### 2.3 回放与严格差分

使用 [OnlineTrader 基线](https://github.com/Yoruto/OnlineTrader/commit/dde3f10148a11b7e8507a871ce0e46f686e1149d) 的合成 SQLite 样本。默认示例假设两个仓库为同级目录。目录不同可替换根路径。先确认文件已实际下载，不能使用 Git LFS 指针。可在两份工作树分别执行相同命令。

```bash
export PYTHONPATH=src:.
export QT_QPA_PLATFORM=offscreen
export ONLINE_TRADER_ROOT="$(cd ../online-trader && pwd)"
export ONLINE_TRADER_FIXTURE_DB="$ONLINE_TRADER_ROOT/qa/fixtures/market/synthetic/2026-11-25-fullmarket-v1/market_fixture.sqlite3"
git -C "$ONLINE_TRADER_ROOT" rev-parse HEAD
sha256sum "$ONLINE_TRADER_FIXTURE_DB"
python -X utf8 tests/fakedata/run_fakedata.py --fixture "$ONLINE_TRADER_FIXTURE_DB"
python -X utf8 tests/fakedata/run_real_validation.py --fixture "$ONLINE_TRADER_FIXTURE_DB"
```

这份样本的 SHA-256 为 `0af17e8714531ed33f13979aee592a1e2d67bea8543b8ec1c8419184d651b2df`。无该样本时可额外运行本地合成数据。本地 FD 无法替代完整跨时段 RV-04 或 OnlineTrader 差分。缺样本出现 WARN 时记录未完成项。

```bash
python -X utf8 tests/fakedata/run_fakedata.py --generate --seed 20261219 --minutes 20 --no-report
```

以下是全量诊断命令。Linux 基线有未通过项，保留退出码和失败节点。Windows 环境按 [测试规范](../testing.md) 补齐依赖并正常运行全量，不可用继续收集参数掩盖错误。

```bash
export PYTHONPATH=src:.
export QT_QPA_PLATFORM=offscreen
WH_REQUIRE_PARITY=1 python -X utf8 -m pytest --continue-on-collection-errors --tb=short -q -ra
```

### 2.4 结果比较

为每次修改留存基线 SHA、候选 SHA 或差异、样本摘要、配置摘要、执行命令和退出码。仅使用脱敏样本。对照时可以归一化临时目录、随机本地 ID 和运行耗时，须保留订单之间的对应关系、事件先后与业务时间。比较以下输出。

- 按合约记录每个时点的原因、方向、开平、价格、数量、被拦截动作和真实模拟写次数。
- 记录每帧的待核对身份、累计成交、已记增量、仓位上限、目标余量、平仓预留、停开标记和信号分钟。至少在发送前保存、终态后、重启后三处取样。
- 对比失败用例 ID、错误原因、跳过和收集错误。测试总数相同不能证明覆盖相同。对暂未覆盖的分支明确标记“未验证”。

### 2.5 Windows PowerShell 5.1 常用检查命令

在目标运行平台 Windows 上复验时，可直接使用以下 PowerShell 命令（路径与样本位置按本机调整）：

```powershell
$env:PYTHONPATH = "src;."
$env:QT_QPA_PLATFORM = "offscreen"

# 编译、导入与静态检查
python -X utf8 -m compileall -q src scripts tools tests
ruff check src scripts tools tests
python -X utf8 -c "import contracts, strategy_core, bridges.mock, bridges.wh6, workbench; print('OK')"

# 校验 OnlineTrader fixture 并执行 FD / RV 回放
$env:ONLINE_TRADER_ROOT = (Resolve-Path "..\online-trader").Path
$env:ONLINE_TRADER_FIXTURE_DB = Join-Path $env:ONLINE_TRADER_ROOT "qa\fixtures\market\synthetic\2026-11-25-fullmarket-v1\market_fixture.sqlite3"
(Get-FileHash $env:ONLINE_TRADER_FIXTURE_DB -Algorithm SHA256).Hash.ToLower()
python -X utf8 tests/fakedata/run_fakedata.py --fixture $env:ONLINE_TRADER_FIXTURE_DB
python -X utf8 tests/fakedata/run_real_validation.py --fixture $env:ONLINE_TRADER_FIXTURE_DB

# Windows 全量回归（不跳过收集错误）
$env:WH_REQUIRE_PARITY = "1"
python -X utf8 -m pytest --tb=short -q -ra
```

## 3. 需要纳入仓库的定向用例

以下为独立复现和目标断言，可据此直接在仓库构造测试，不依赖个人脚本。优先使用 [FaultMockBridge](../../tests/fakedata/fault_mock_bridge.py)、[真实参数场景](../../tests/fakedata/real_config_matrix.py) 中的手动行情与时钟工具。每个场景单独开临时目录。只有重启组共享各自的临时状态文件。时间均为北京时间。

### 3.1 交易行为

共用关键输入为 SHFE.ao2702，开盘 2675，日高 2677，初始日低 2655，最新价 2657。日盘日期 2026-12-23。夜盘 t0 为前一日 23:21:03，交易日仍为 2026-12-23。夜盘组固定 7 手、模拟权益 100 万、可用 85 万、首次部成 3 手。追加行情时维护真实的日内高低边界。

| 编号 | 注入与步骤 | 基线结果 | 合并对应修复的条件 |
| --- | --- | --- | --- |
| A1 | [S05 的五次拒单](S05-state.md)，分别直启、同日切出再切回 | 后者发出第 6 笔 | 两组均停开，累计尝试 5。另测确认换日后按原规则恢复 |
| A2 | 同一标准 ID 的清单外 7 手空单，分别有、无本地管理历史。10:00:03、10:00:09、10:02:00 无行情调度 | 有历史时仍有 7 手，无历史时已平 | 获准执行且满足收敛条件时两组均只平 7 手。停止态零动作 |
| B0 | 14:49:59 立即发送，或 14:50:01 当场决策，或延迟至 15:00:01 | 三组通过 | 分别为 1、0、0 次开仓，保留对照 |
| B1 | 14:49:59 决策，在 Bridge 最后授权回调把时钟移到 14:50:01 | 发出 1 笔 | 零发送，无虚假 pending、拒单、信号消耗或计数 |
| B2 | 最大行情年龄 2 秒，10:01:00 决策，6 秒后授权 | 发出 1 笔 | 拦截陈旧行情。关闭限制与未超时另测 |
| E1 | t0+2 秒核对部成。+32 秒触发超时撤单，在回报前补成交 4 手，原单全成。分别返回 7、空白和旧值 3，之后每 2 秒核对至 +40 秒 | 后两组误平 4 手 | 各组均持有 7 手，额外平仓 0，已记累计 7 |
| E5 | 不撤单。+2 秒确认部成，冻结 2412 一次，补成 4 手。2411 全成而数量为 7、未知或 3，+4 秒观察，+6 秒起恢复全部表 | 后两组误平 4 手 | 与 E1 相同。另测部成已撤仅成 3 手时不得补成 7 |
| E2 | 余下 4 手全成，2410 在 3 手处延迟 0、1、2 次读取。价格 2665，每 2 秒输入一次，共 5 帧 | 均平完 | 总量 7、最终 0，保留已有止损修复 |
| E3 | 同 E2，开启第一阶段半仓，价格改为 2647 | 无延迟留 3，延迟留 1 | 三组均共平 4、留 3。另测人工减仓后不可重复扣减 |
| E4 | 在账本插入已成交 4 手的旧减仓单，其 ID 为当前号后追加 0。当前开仓单已记 3，撤单时全成 7 | 当帧上限 7，当前单仅记 3 | 新单只增加 4，历史单不变。对照使用完全无关编号 |

E1、E5 要在原单全成时分别断言当帧状态和后续动作，否则下帧补账可能掩盖错误。再把重启点插入“只保存发送责任”“已记 3 手”“已确认 7 手、明细未齐”三处，重复同一成交明细，最终累计始终为 7。订单有多候选或跨日同号时必须先解歧，不能套用可信原单量。

### 3.2 表格不完整、订阅和退出

| 编号 | 场景与注入 | 现状与目标 |
| --- | --- | --- |
| C1 | 构造 1 手多仓、活动卖平今委托，2411 有“开平”列且值为空 | 已通过。保持原委托，不自动撤 |
| C3 | 同 C1，删除 `2411` 的“开平”表头（或表头为空且值为“平今”），行数正确；另扩展覆盖 `2411`（委托表）与 `2412`（成交表）缺失“买卖/方向”“开平”“委托量/成交量”任一必要表头 | 现状缺列时会静默回退默认值（`_parse_offset(None)->OPEN` 导致平仓单误撤，`_parse_side(None)->SELL`，缺数量列回退 `0`）。要求 `2411`/`2412` 缺任一必要业务列时统一标记该表不可用，恢复完整后再判断 |
| C2 | 2410 总仓 1、今仓为空、没有昨仓列，对照今仓为 0 和 1 | 现状把未知当成今仓接管。目标为保留未知、自动补读，不据此直接接管或强平 |
| D1 | 给临时 StateStore 的最后一次 save 注入 OSError，记录行情 close 调用次数 | 当前为 0。要求清理恰好一次，保存异常仍可见 |
| F1 | y2705、p2705 两个合约，注入缺少合约编号的整批订阅失败。退避期内只有 y2705 来行情，推进监督时钟 | 现状 READY 且无重试。要求 p2705 被重订阅或有明确成功回执，另测两者都无行情与清单移除 |
| F2 | 用本地标准库假 worker 读取 INIT，回复登录失败后保持管道打开。连续 4 代，替换 3 次，最终 close | 基线旧写线程仍有 3 个。目标为各代进程退出、写线程均终结，旧代消息不影响新代次 |

C 组需要真实表格转化链路。用合成行经 [reader](../../src/bridges/wh6/reader.py)、[Bridge](../../src/bridges/wh6/bridge.py) 的归一化再交给 Core。动作仅发往 Mock。F2 使用测试专属进程与队列，按持有引用计数，在 finally 中清理残留，不接入 CTP。

## 4. 提高回放的判错能力

[RV-04](../../tests/fakedata/real_config_matrix.py) 原判定主要检查是否出现开盘跳变停开。独立实验用同一份样本，正常 581 批输入、8 笔委托、8 笔成交，主动令 `drain_snapshots` 始终返回空列表后仍统计 581 批、0 委托、0 成交，两组均为 PASS。该结果只说明现有判定无法识别此故障。

建议在改动交易核心前增加下列检查。

1. 分开统计输入批次、实际消费行情、有效行情、执行过决策的合约和覆盖时段。固定样本必须至少覆盖约定的夜盘和日盘，避免只断言输入循环跑完。
2. 对固定版本、固定参数和固定样本维护少量代表性事件。行情全丢必须失败，只有一个时段时也应失败。独立构造合法无信号样本，允许零委托通过。不要把 8 笔硬编码成所有回放的要求。
3. 分开“固定历史参数复现”和“当前清单边界”。[白银日盘配置](../../config/symbols.json) 已采用开仓距离 164。日低 9676 对应 9840，原始样例的 9858 来自距离 182。RV-05a 验证接管，不能代替新开仓边界验证。
4. 失败报告只保留定位所需的合约、业务时间、决策、快照完整性和脱敏标识。不能附客户状态、凭据、环境目录或原始账户截图。

## 5. Windows 验收与撤回

先在 Windows 隔离环境运行离线导入、单元测试和 Qt 测试。补齐依赖后应清除平台相关收集错误。以下实际终端和交付检查仅说明后续执行范围，遵守 [授权约束](../../AGENTS.md)。本次没有在真实终端报撤单，没有构建包或发布版本。

| 阶段 | 重点测试 | 实机或补充检查 |
| --- | --- | --- |
| S01 | [策略核心](../../tests/strategy_core/test_strategy_core.py)、[架构边界](../../tests/workbench/test_architecture_boundaries.py) | 源码导入、冷启动、无策略授权时零交易动作、行情进程入口不丢失 |
| S02 | [工作台服务](../../tests/workbench/test_services.py)、[编辑器与导入导出](../../tests/workbench/test_symbol_editor_and_io.py)、[到期日](../../tests/workbench/test_expiry_and_instrument_meta.py) | 双清单、不同选中行、失败保存、离线录入、异常断开和恢复提示 |
| S03 | [Mock](../../tests/bridges/test_mock_bridge.py)、[操作恢复](../../tests/bridges/test_wh6_operation_recovery.py)、[表格映射](../../tests/bridges/test_wh6_mapping.py) | 只读核实表头、焦点漂移和阻塞处理。真实终端报撤单另行授权 |
| S04 | [平仓不变量](../../tests/strategy_core/test_close_reconciliation_invariance.py)、[开仓滞后](../../tests/strategy_core/test_batch2_open_alignment_and_startup_freeze.py)、[信号消耗](../../tests/strategy_core/test_entry_bar_consumption_contract.py) | 三表顺序、部分成交、重启与终态反例，按需要补模拟盘证据 |
| S05 | [停机与锁](../../tests/workbench/test_shutdown_and_instance_lock.py)、[控制器](../../tests/workbench/test_engine_controller.py)、[TTL 与收敛](../../tests/strategy_core/test_ttl_expiry_and_convergence.py) | 旧状态迁移、PID 复用、窗口句柄、双启动、账户线程交错退出与强退锁保留 |

**撤回条件。** 新增重复发送、误撤、漏平、日停丢失、账号混用、锁提前释放、未解释的测试减少或状态不可恢复时，停止推进相关批次。保留证据，回退该批代码。涉及交易状态时优先核对当前账户与最新持久化责任，禁止用清空状态或回放原意图消除故障。

## 6. 收口验收记录（`cf7c277`，2026-12-24，Windows）

以下分别记录离线回归、真实样本回放、本机 WH6 模拟盘只读启动验收以及尚未执行的项目（严禁混为一谈）：

| 验收层级 | 状态 | 实测结果（提交 `cf7c277`） |
| --- | --- | --- |
| 编译、导入与静态检查 | 已通过 | `compileall`、`import contracts, strategy_core, bridges.mock, bridges.wh6, workbench`、`pre-commit`（AST / `ruff check` / `ruff format`）全绿 |
| Windows 全量离线 `pytest`（`WH_REQUIRE_PARITY=1`） | 已通过 | **`501 passed, 258 subtests passed`**（0 failed, 0 skipped, 0 collection errors），含 8 个新增 v0.5.0 专项回归测试文件覆盖 A1/A2/B1/B2/C2/C3/D1/E1/E3/E4/E5/F1/F2、S02/S03、RV-04 |
| OnlineTrader 合成 SQLite 回放（`SHA-256: 0af17e87...1b2df`） | 已通过 | FD **`8/8 PASS`**；RV **`7/7 PASS, 0 WARN`**（`commit=cf7c277`） |
| 本机 WH6 模拟终端只读启动与工作台 UI 验收 | 已通过（仅只读） | `WH6Bridge.launch_and_login()` 自动登录模拟账号 `131***959`；`StrategyWorkbench(wh6)` 策略停机态下展示只读 `文华6模拟` 徽标、无 `bridge_combo` / 无 `candles_widget`、含 `行情时间` / `刷新账户` / `检测并尝试连接` / `导出 CSV 清单`，实读账户 `CONNECTED (trading_ready=True)` 并干净退出（`closed_cleanly=True, active_threads=False`）；`--bridge mock` 独立临时目录验收显示醒目 `离线模拟 (MOCK)` 且状态路径隔离 |
| 模拟盘实单报撤单 / 交易时段无人值守验收 | **未执行** | 须用户另行明确授权并在模拟交易时段单独验收 |
| 版本号升级（`0.4.1 -> 0.5.0`）与顶层文档同步 | **已完成** | 已同步 `src/contracts/paths.py`、`pyproject.toml`、`release/WH_Helper.iss` 与 `README.md`/`docs/*.md` |
| 绿色包构建审计与干净环境解压实测 | **未执行** | 须用户另行明确授权后经 `release/build_green.py --tag v0.5.0` 执行与自检 |

## 7. 后续实现 PR 的最小记录

- 基线、候选、关联 S 编号及本次明确不改的行为。
- 删除的入口、原使用者、保留的替代路径、是否有外部调用或迁移影响。
- 允许发生差异的用例 ID 和新旧预期，其余输入的差异摘要。
- 平台、依赖、样本来源、命令、通过/失败/跳过/收集错误、首个有效错误及复现步骤。
- Windows 项、实机项、制品项分别标出已验证、未验证或不适用。
- 状态兼容与回滚办法。保留可恢复责任，不提交运行目录、报告原件或敏感配置。
