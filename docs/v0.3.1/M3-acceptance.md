# M3 · 回归用例与模拟终端验收

[实施计划](README.md) · [执行与恢复](M1-runtime.md) · [协调与配置](M2-recovery.md)

**状态 · 待开发、待验收。** 下表描述期望结果。R01～R27 是本次 v0.3.1 计划的场景编号，引用时带版本号，避免同早期 Bridge 的 R 编号混淆。部分场景已有正向用例，扩展缺失的输入和断言即可。下文没有宣称这些修复已完成。

## 1. 固定输入与复现方式

- 用例显式构造合约、配置和北京时间，不依赖发行版合约顺序、当前电脑时间或开发机目录。使用 [MockBridge](../../src/bridges/mock/bridge.py)、[FaultMockBridge](../../tests/fakedata/fault_mock_bridge.py)、临时 `StateStore` 和可控时钟。模拟状态、凭据和日志均与用户工作目录隔离。
- 价格与恢复基础样本采用 `SHFE.ru2705`，最小价位 5、乘数 10、开仓偏移 160、止损 40、止盈 145、固定 1 手。`entry_slip_ratio=0.03`，净亏损及连亏阈值均为 2，权益与可用满足普通开仓。基准行情取 2026-12-22 10:00:01，最新 20020、买一 20015、卖一 20020、日高 20070、日低 19860、涨跌停 21510 和 18695。
- 两轮亏损样本用 09:10 开 1 手 20020、09:11 平今 1 手 19980，09:12 和 09:13 再做一轮。四个唯一成交号，不同轮次使用不同合同号。输入同时包含交易日和脱敏的测试账户标识。
- 每轮记录 `decision.reason`、Bridge 收到的报撤单数量和字段、`pending_order`、`fills` 数量和总手数、目标与实际量、冷却和停开值。涉及重启时必须写入临时文件后重新构建 Runner。涉及两次观察时提供不同采样标识，并另测同一采样重复消费。
- 下表的终端动作都先用 Mock 或替身验证。对正常应下单的用例，先断言意图数量，再检查类型、手数和价格。禁止用“遍历空列表未报错”或仅检查日志替代结果。

## 2. 核心场景

| 编号 | 准备与动作 | 必须观察到的结果 |
| --- | --- | --- |
| R01 | `au2702` 11:30:25 无号未知开仓，13:36:00、03、06 依次得到真实全量空表，2412 暂不可读 | 第一次保留，第二次归档且进入 60 秒开仓冷却。第三次不重复归档。无自动重放，不影响其他安全合约 |
| R02 | `sc2702` 本地空仓、账户孤立多 1 手，周期同步时无 Tick，分运行和停止两组 | 运行时对受管理合约按 `CONVERGE_EXCESS_POS` 卖平 1 手，停止时零发送。已有平仓覆盖时也零新增 |
| R03 | `al2702` 在 14:59:59 形成有效意图，模拟排队到 15:00:01 再到 S06。另测午休跨界、点击后才收到回报 | 跨界未点击的动作不发出。已点击或无法排除发送时继续协调。可从时间点区分延迟点击和延迟回报 |
| R04 | 多 1 手，14:59:00 有 12 秒前的未知平今，14:59:02 第二次全量确认缺失 | 归档当轮仍剩 8 秒冷却，至 14:59:09.9 零新单。14:59:10 取得新快照后仍需退出才允许一次。若迟到成交已平则零次 |
| R05 | 同一手委托先出现 2411 全成再出现 2412，交换顺序，再重复读和重启。补一组同单两笔成交 | 一手事实总量始终为 1，两手分笔最终为 2，每次只补新增量，不重复改变目标 |
| R06 | 本地多 2 手，人工平至 1，下一次确认空仓。无活动开仓 | `actual_qty` 和 `target_max_qty` 缩小，再结束该持仓周期。无新信号时零补仓，其他方向不受影响 |
| R07 | 发送前无号行计数为 0，之后两轮出现同合约、同向、同量、空合同号的“已发”行，第三轮出现稳定号 | 前两轮不累计缺失、不撤无号单、不重发。第三轮唯一匹配时绑定。再测发送前已有同形行及多候选 |
| R08 | 相同两轮亏损和基准 Tick，分别从空目录、昨日空文件、今日已恢复文件启动 | 三组均为 `DAY_STOP`、连亏 2、净损 80、零开仓。重复核对数值不变 |
| R09 | 已撤筛选显示零行，或刚登录只有表头。随后切回全部，出现匹配活动委托 | 筛选和加载阶段不释放。自动重读后绑定。范围恢复失败时保持核对，非冲突合约按已知风险继续运行 |
| R10 | 基准行情只把卖一改为 20040。理论价 20020，买入上限 20025 | 生成 1 笔 `BUY OPEN LIMIT`，价格 20025、数量 1。补空头镜像，卖价不得低于对应下限 |
| R11 | 本地同向实际和上限均为 1，账户为 2，连续三轮无 Tick，无活动开仓 | 第一轮核对并保留上限 1，第二次确认只平多出的 1 手。第三次已有责任时不重复发送。插入不完整读取要重新确认 |
| R12 | 在初始 `connect()` 内触发停止后抛错。再测等待重启、S06 之前和分腿之间停止 | 停止后零自动拉起、零新增报撤单，已越界的旧责任保留。不由心跳恢复授权 |

## 3. 边界、对照与配置

| 编号 | 输入变化 | 验收断言 |
| --- | --- | --- |
| R13 | 同一轮 2 手 20020 开，19980 平。分别给一行 2 手、同号两行 1 手及乱序重复行 | 三组净损 40、连亏 1、目标数 1。另测不同价分笔的数量加权和两次独立退出 |
| R14 | 2412 初次不可读，2411 回退为空或部分，随后完整 2412 到达。另测跨夜连续运行、上日旧表和同日已确认状态 | 补足两轮亏损，不双计、不抹掉本地停开。空回退不封死当天，旧日成交不导入新日，跨午夜不误清零 |
| R15 | 同一方向切换 CAP、PASSIVE、ACTIVE，改变价格步长、上下限、缺失报价、上下文年龄 90 秒和 90 秒后 | 有效受限报价不越界，PASSIVE 对齐理论价。非法报价不会无约束回退。明确记录与 OnlineTrader 的过期行为对照 |
| R16 | 已持 3 手、目标保留 1 手，活动平仓剩余依次为 0、1、2。分别带和不带本地成交历史 | 允许新增上限依次为 2、1、0。核对 `_plan_close_offsets` 和最终意图总量，支持分腿与单按钮的 Bridge 结果一致 |
| R17 | 对止损、止盈、减半、移动保护、尾盘、重试和超额退出分别注入未确认减仓、冷却或可用不足 | 每条路径均禁止冲突提交。冷却期间不重复计损、不更新成已发，补齐证据后重算剩余量 |
| R18 | 旧无号开仓已归档 75 秒，新开仓绑定 `new`，同方向同手数。仅 `new` 全成 1 手，2412 隐藏。另测真正唯一迟到开仓 | 新单只记 1 手，不得被旧单再次认领或误停开。真实迟到开仓只重绑一次、禁追开、保留退出能力 |
| R19 | 2411 缺行，已绑定合同号，2412 唯一明细确认开仓 1/1，账户多 1 手，处于尾盘。对照部分成交 1/2 | 全成时不撤已成交开仓，在其他前提满足时可当轮平 1 手。部分成交只管理剩余 1 手，保护已成交仓位 |
| R20 | 只读超时、S06 前失败、发送前落盘失败、点击后丢回报、已绑定号暂不可见、重复使用同一缓存 | 前三种不新增交易未知，落盘失败无点击。可能越界后有可恢复责任且不重放。已绑定号无 TTL 释放，同一快照不算两次 |
| R21 | 停止状态三次立即核对，并在前两次之间重新加载临时状态。另测失败写盘和损坏文件 | 第一次确认进度可读回，第二次符合条件时归档，第三次无副作用。全程零报撤单，失败不写空状态覆盖原件 |
| R22 | 用默认和自定义 WH6 状态路径分别切换 Mock。GUI 与 CLI 尝试持有同一终端或同一文件锁 | 两模式状态隔离。第二个执行者进不了写入或交易路径，启动异常后锁能释放。Windows 系统互斥必须原生复验 |
| R23 | 09:00:10 在开盘 5 分钟禁开与 1 分钟追价窗口内。覆盖 09:01、09:05 边界、无夜盘参考和显式豁免 | 默认禁开期零开仓，观察按时更新。提示延续窗口无交集。显式豁免只影响约定路径，记录参考策略差异 |
| R24 | 日历缺失、已配置但加载失败、四个连续有效交易日均触发日停。到期日 12 月 28 日，22 日切换至 23 日 | 无日历能解释月停未生效，错误日历保持原保护，完整日历第四日月停。到期剩余天数从 6 更新为 5，普通开仓触发 `EXPIRY_ENTRY_BLOCK` |
| R25 | 外部参数 200、内嵌覆盖 80、保存 20，分别热更新、重启、更新终端路径。再模拟写入失败和旧配置升级 | 成功后均为 20，失败时沿用原值且有错误。升级不覆盖用户明确值，隐藏字段往返保留 |
| R26 | GUI 与 CLI 用相同配置和日历，替换真实 Bridge 与行情工厂，分别选合约查询和多合约 Runner | 读取相同日历、状态路径和合约映射。只读路径不报撤单，模拟策略入口必须经过互斥。测试进程无外部连接 |
| R27 | 固定 1 手与自动量分别输入 84.99%、85%、90% 风险度，其他条件一致。另做 `total_margin_cap` 独立限制组 | 对比双方手数、拒绝原因和界面说明。隔离风险比率时将其他预算设为非限制值，不能把另一阈值的作用归给风险上限。未决规则不偷偷改动 |

### R16 最小复现

在仓库根目录设置 `PYTHONPATH=src` 后执行以下 Python。只调用 Mock 和路由函数，不写运行状态。基线 `f9ea1c3` 返回 `[2, 2, 1]`，末行断言预期失败。修复后应返回 `[2, 1, 0]`。这里验证无本地成交明细的回退路径，集成回归还需核验最终发单次数。

```python
from dataclasses import replace

from bridges.mock import MockBridge
from contracts import Order, OrderStatus
from strategy_core.runtime.order_dispatch import _plan_close_offsets
from strategy_core.state import default_symbol_state

cid = "SHFE.ru2705"
bridge = MockBridge(auto_fill=False)
bridge.connect()
bridge.seed_position(cid, "LONG", today_qty=3)
planned = []
for reserved in (0, 1, 2):
    orders = []
    if reserved:
        orders.append(Order("test-1", cid, "SELL", "CLOSE_TODAY", reserved, 0, OrderStatus.SUBMITTED))
    routes = _plan_close_offsets(
        state=default_symbol_state(),
        contract_id=cid,
        direction="LONG",
        trading_day="2026-12-22",
        account=replace(bridge.get_account(), orders=orders),
        close_lots=2,
    )
    planned.append(sum(qty for _, qty in routes))
bridge.disconnect()
assert planned == [2, 1, 0], planned
```

## 4. 测试落点与维护范围

| 用例 | 优先扩展的现有测试 |
| --- | --- |
| R01、R02、R04、R07、R09、R11 | [TTL 与收敛](../../tests/strategy_core/test_ttl_expiry_and_convergence.py)、[调度](../../tests/strategy_core/test_m6_runner_scheduling.py)、[WH6 映射](../../tests/bridges/test_wh6_mapping.py) |
| R03、R12、R20 | [操作恢复](../../tests/bridges/test_wh6_operation_recovery.py)、[Watchdog](../../tests/bridges/test_wh6_recovery_and_watchdog.py)、[引擎控制](../../tests/workbench/test_engine_controller.py) |
| R05、R06、R16～R19 | [事实协调](../../tests/strategy_core/test_m2_m3_fact_sync.py)、[平仓预留](../../tests/strategy_core/test_p0_fact_sync_fixes.py) |
| R08、R13、R14 | [启动推断](../../tests/strategy_core/test_startup_inference.py) |
| R10、R15、R23、R24、R27 | [策略对照](../../tests/strategy_core/test_online_trader_parity.py)、[固定参考回放](../../tests/strategy_core/test_onlinetrader_fakedata_parity.py)、[算量](../../tests/strategy_core/test_auto_sizing_and_partial_fill.py) |
| R21、R22、R25、R26 | [工作台服务](../../tests/workbench/test_services.py)、[Mock 集成](../../tests/integration/test_workbench_mock.py)、[配置读写](../../tests/test_m4_packaging_and_config.py) |

当前版的模板依赖也要单独修正。旧测试依赖 IM2703、固定 6 行、默认清单尚未包含 ag2702，分别改成固定样例、与输入清单数量比较、显式测试新增和重复拒绝。告警用例分别验证稳定错误码与中文提示。09:00:15 的测试显式指定等待开关，避免弱化默认禁开保护。

维护项独立提交。核对 [ctp_market.py](../../src/strategy_core/market/ctp_market.py) 中的三处 `_schedule_reconnect_locked`，只保留实际子进程客户端需要的实现。确认内存行情、协议导入与真实重连调度测试仍通过。避免全仓重排格式。

## 5. 执行与记录

### 5.1 Linux 可移植子集

从仓库根目录运行，使用独立 Python 环境及项目开发依赖。下列命令排除一项依赖 Win32 的启动回退用例，不能替代 Windows 全量测试。

```bash
export PYTHONPATH="$PWD/src"
export QT_QPA_PLATFORM=offscreen
python -X utf8 -m pytest -q -ra \
  tests/bridges/test_mock_bridge.py \
  tests/strategy_core/test_ttl_expiry_and_convergence.py \
  tests/strategy_core/test_m2_m3_fact_sync.py \
  tests/strategy_core/test_m6_runner_scheduling.py \
  tests/strategy_core/test_auto_sizing_and_partial_fill.py \
  tests/workbench/test_architecture_boundaries.py \
  tests/strategy_core/test_startup_inference.py \
  -k 'not test_orders_fill_fallback_uses_actual_fill_price_when_2412_unavailable'
python -X utf8 tests/fakedata/run_fakedata.py --generate --seed 20261219 --minutes 20
```

### 5.2 Windows 原生与固定参考对照

在 Windows 的独立开发环境中，按 [测试指南](../testing.md) 准备依赖。`ONLINE_TRADER_ROOT` 指向已检出固定提交的 OnlineTrader，含 Git LFS 实体文件。终端互斥测试使用空闲的专用测试环境，不终止用户工作台。

```powershell
$env:PYTHONPATH = "src"
$env:WH_REQUIRE_PARITY = "1"
$ref = git -C $env:ONLINE_TRADER_ROOT rev-parse HEAD
if ($ref -ne "dde3f10148a11b7e8507a871ce0e46f686e1149d") { throw "参考版本不符" }
$db = Join-Path $env:ONLINE_TRADER_ROOT "qa/fixtures/market/synthetic/2026-11-25-fullmarket-v1/market_fixture.sqlite3"
if ((Get-FileHash -Algorithm SHA256 -Path $db).Hash -ne "0af17e8714531ed33f13979aee592a1e2d67bea8543b8ec1c8419184d651b2df") { throw "样例内容不符" }
python -X utf8 -m compileall -q src scripts tools tests
python -X utf8 -c "import contracts, strategy_core, bridges.mock, bridges.wh6, workbench"
python -m ruff check src scripts tools tests
python -m ruff format --check src scripts tools tests
python -m mypy --platform win32 src
python -X utf8 -m pytest -q -ra
python -X utf8 tests/fakedata/run_fakedata.py --fixture $db
```

逐条记录退出码和日志，后续命令通过不能覆盖前一条失败。两套 FD-01 的行情来源不同，FD-02～08 有重合，分别报数。差分验证应到达最终意图，特别记录过期定价、首分钟观察、延续开仓与到期边界的差异。参考项目不可用时标注未执行，不用 Mock 成绩替代。

### 5.3 WH6 模拟终端与回退

1. 仅在获得当次模拟终端报撤单授权后，依照 [运行验收合同](../v0.1/automatic-runtime-recovery.md) 和 [现场清单](../v0.1/review-release-checklist.md) 分开完成两小时冒烟、完整日盘、完整夜盘。核对模拟身份、工作目录、单终端锁、合约和版本。禁止正式账户、实际资金和绕过认证。
2. 覆盖可见确认与无弹窗两条路径、窗口或焦点变化、断线恢复、午休、收盘、跨午夜、带仓重启、停止和人工平仓。现场难以触发的分笔、丢回报和极端时序用受控故障注入补测，分列证据。不可用手动清状态、重启引擎或人工解锁掩盖自动恢复失败。
3. 若出现越价、冲突重发、错误结束未决责任、停后新增交易或持仓失去保护，停止本轮验收并保留脱敏证据。先核对账户与在途动作，确认旧执行者已退出。按独立提交回退，保留最新状态及配置备份。旧版无法解释新状态时留在只读核对模式，不直接恢复陈旧状态文件或重放操作。
4. 独立记录每组环境、完整提交 SHA、WH6 版本、脱敏配置摘要、起止时间、通过/失败/跳过/未执行、原因和证据位置。记录每次人工介入及恢复耗时。资料不足的场景保持待验，制品启动与发布另行授权。

| 证据组 | 提交与环境 | 结果和未覆盖项 | 证据位置 |
| --- | --- | --- | --- |
| 可移植单测及 Mock | 待填写 | 待执行 | 测试摘要 |
| Windows 全量与固定参考 | 待填写 | 待执行 | 日志与差分结果 |
| 本地生成回放 / SQLite 回放 | 待填写 | 待执行，分列 | 各自摘要 |
| WH6 冒烟 / 日盘 / 夜盘 | 待填写 | 待执行，分列 | 脱敏时间线与最终核对 |

验收时核对各合约目标、实际持仓、活动委托、待确认责任与成交增量是否能相互解释。允许瞬态未知和可恢复的锁等待，任何未解释的交易动作或人工恢复都需记录并追因。
