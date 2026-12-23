# v0.4.0 离线复现与修复验收

[审查报告](README.md) · [建议的修改顺序](remediation.md) · [仓库测试指南](../testing.md)

建议先运行第 2 节折叠代码中的 01、02，确认开仓和撤单确实执行。再跑其余用例。每次保留决策原因、实际交给 Bridge 的操作、账户回报与落盘状态，避免只凭一条 `NORMAL_ENTRY` 或 `EXIT_RETRY` 日志判定成功。

## 1. 已执行的基线

审查日期为 2026-12-23。Linux，Python 3.13.5，使用隔离目录和 Mock。两个 WH_Helper 版本的 `config/trade.json` 和 `config/symbols.json` 一致。

| 项目 | PASS | FAIL | SKIP | 说明 |
| --- | ---: | ---: | ---: | --- |
| 14 项专项，`8d8a8f23b89856721134ab89e1af39120a7c38d7` | 1 | 13 | 0 | 仅 03 通过，旧版误冷却阻止了第二笔 |
| 14 项专项，`ae56e15d42495ea498232fc6c77a947701251822` | 2 | 12 | 0 | 01、02 通过，03–14 与期望不符，无执行错误 |
| 下列 3 个已有测试文件，`ae56e15` | 10 | 0 | 0 | Linux 原生运行 |
| FakeData 本地生成，`ae56e15` | 8 | 0 | 0 | 种子 20261219，20 分钟。FD-01 报单 0、成交 0 |
| FakeData 固定行情样本，`ae56e15` | 8 | 0 | 0 | OnlineTrader `dde3f10148a11b7e8507a871ce0e46f686e1149d`。FD-01 报单 5、成交 5 |

此前在同一提交执行全仓 `python -X utf8 -m pytest -q --continue-on-collection-errors`，Linux 原生 169 通过、16 失败、另有 16 个收集错误、0 跳过，另 19 个子测试通过。失败和收集错误涉及缺少 win32api 及 OnlineTrader 的 Windows 执行锁。仅在测试进程提供 Win32、COM、Windows 路径及离线执行锁替身后，359 项通过、0 失败、0 跳过，另 75 个子测试通过，含 7 项工作台 Mock 集成测试。这是补充证据，不能替代 Windows 原生回归。

**NOT_RUN**　Windows 原生全仓复验、WH6 模拟终端实机验证、打包与制品启动均未执行。上表各组独立计数，已有测试可能包含相同场景，不累加为总通过率。

从仓库根目录执行已有测试。最后一条命令要求相邻的 `online-trader` 工作树已取到 Git LFS 的 SQLite 实体文件，无样本时单列为未运行。

```powershell
$env:PYTHONPATH = "src"
python -X utf8 -m pytest -q tests/strategy_core/test_entry_bar_consumption_contract.py tests/bridges/test_mock_bridge.py tests/fakedata/test_fakedata_suite.py
python -X utf8 tests/fakedata/run_fakedata.py --generate --seed 20261219 --minutes 20
python -X utf8 tests/fakedata/run_fakedata.py --fixture ../online-trader/qa/fixtures/market/synthetic/2026-11-25-fullmarket-v1/market_fixture.sqlite3
```

[跨仓对照中的 bu2701](https://github.com/Yoruto/WH_Helper/blob/ae56e15d42495ea498232fc6c77a947701251822/tests/strategy_core/test_onlinetrader_fakedata_parity.py#L1387)明确预期第 15 个采样点 WH_Helper 开仓、OnlineTrader 返回 `BAR_CONSUMED`。应保留有意的策略差异，并检查两侧真实提交序列。

## 2. 专项验收矩阵

使用北京时间、`SHFE.ru2705` 和相互独立的初始状态。03、04 按[建议 A](remediation.md)验收，06、09、13 含审查提出的约束。09、14 为合成冲突。若决定改变策略语义，先写明新规则，再调整相应断言。代码块用来复现基线差异，表格中的额外正反例需在修复时补入正式测试。

| 编号 | 输入与操作 | 修复后应观察到 |
| --- | --- | --- |
| 01 | 09:51:00 超过追价限制，09:51:20 回到可开区间 | 首次无委托，第二次仅 1 单。首轮不占用分钟 |
| 02 | 策略主动撤销未成交开仓，下一帧读到已撤 | 连续拒单不增加。另测真实拒单，仍保留冷却 |
| 03 | 夜盘参考后 09:00:05 延续开多，09:00:36 请求撤，09:00:38 异步确认已撤并再次触发普通信号 | 09:00 共报 1 单，无拒单冷却。下一分钟有合格新信号可重新评估 |
| 04 | 与 03 相同，改为撤单调用同步返回已撤 | 与 03 的报单数、已用分钟及拒单数一致 |
| 05 | S01 准备失败且明确未发送。保存，重载，两秒后恢复 | 内存与磁盘不保留本次预占，拒单和目标计数不增加，恢复后有效信号可执行 |
| 06 | 12-23 09:51:10 输入 12-22 同时刻的行情，默认延迟限制为 0 | 零开仓，旧报价不能更新有效缓存、K 线或分钟标记 |
| 07 | 多仓理论价 20150，止损 40，最新价 20085。报价质量有效但缺源时间 | 不触发新的止损，不更新缓存或净损。补充有效报价对照应能触发保护 |
| 08 | 固定 21:01:10、TradingDay 20261223、ActionDay 缺失，仅改变电脑日期 | 输出不随电脑日期变化。无法唯一归属时保留未知 |
| 09 | 同一笔 T47、12-21 21:10，向 12-22 和 12-23 各同步一次 | 只能归属 12-22，账内共 1 行。另测两天确有不同成交但号码相同 |
| 10 | 去掉本地在途记录，保留可撤量为 0 的活动开仓单 | Bridge 撤单调用为 0。补一张可撤单，第一张不可撤时仍应处理下一张 |
| 11 | 委托 2 手，部成已撤，已撤 1 手，持仓 1 手，成交列不可读 | 不累计拒单。补读 2412 后只应用一次真实成交 |
| 12 | 今昨各 1 手、总可用 1、今可用 0，有匹配记录，要求减 1 手 | 计划 `[("CLOSE", 1)]`。补测已有委托覆盖时零新增 |
| 13 | 2027-05-12，配置到期日 05-17，阈值 5 天，触发延续信号 | 两类开仓均应拦截。补测距到期 6 天且其他条件满足 |
| 14 | 昨日橡胶卖开 1 手仍在途，今日同号豆油买开 2 手全成 | 原记录保留，橡胶持仓与成交流水不变。补测同号且身份确实匹配时正常核对 |

<details>
<summary>展开 14 项可运行的离线用例</summary>

将以下 Python 代码另存为工作树外的 `review_v040.py`。从对应版本的仓库根目录运行，示例假设脚本放在上一级。也可以通过 `--repo` 指定另一个已检出的工作树。只用标准库、项目源码、仓库配置、临时状态目录和 Mock。不会启动工作台、行情进程或交易终端。脚本中的 S01 返回值是对准备失败结果的重放。若改过配置，先用对应版本的干净检出复测。

```powershell
python -X utf8 ../review_v040.py Review.test_01_chase_then_rebound Review.test_02_async_cancel_is_not_rejection
python -X utf8 ../review_v040.py
python -X utf8 ../review_v040.py --repo ../WH_Helper-8d8a8f2
```

断言失败返回 1。对 `ae56e15` 运行全部用例预期返回 1，第 1 节记录了基线。未将这些提议中的断言加入默认测试发现范围。

```python
from __future__ import annotations

import argparse
from dataclasses import replace
from datetime import date, datetime, timedelta
from decimal import Decimal
import json
from pathlib import Path
import sys
import time
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

sys.dont_write_bytecode = True
parser = argparse.ArgumentParser(description="WH_Helper v0.4.0 离线复现")
parser.add_argument("--repo", type=Path, default=Path.cwd(), help="WH_Helper 源码根目录")
args, tests = parser.parse_known_args()
root = args.repo.resolve()
if not (root / "src/strategy_core/runtime/runner.py").is_file():
    parser.error("请用 --repo 指定包含 src/strategy_core 的 WH_Helper 根目录")
sys.path.insert(0, str(root / "src"))

from bridges.mock import MockBridge
from contracts import ExecutionResult, Order, OrderStatus, Trade
from strategy_core.market import ctp_worker
from strategy_core.market.market_data import normalize_ctp_depth
from strategy_core.runtime import MultiSymbolRunner, run_once
from strategy_core.runtime.order_dispatch import _plan_close_offsets
from strategy_core.state import StateStore, default_symbol_state, reconcile_symbol_state
from strategy_core.state.reconcile import sync_account_trades

CID = "SHFE.ru2705"
DAY = "2026-12-23"
CONFIG = json.loads((root / "config/trade.json").read_text(encoding="utf-8-sig"))
SYMBOLS = json.loads((root / "config/symbols.json").read_text(encoding="utf-8-sig"))["symbols"]
SPEC = next(item for item in SYMBOLS if item["contract_id"] == CID)


def clock(hms, day=DAY):
    return datetime.fromisoformat(f"{day}T{hms}+08:00")


def quote(dt, *, trading_day=None, last=20085, **overrides):
    raw = dict(
        InstrumentID="ru2705", ExchangeID="SHFE", ActionDay=dt.strftime("%Y%m%d"),
        TradingDay=(trading_day or dt.date().isoformat()).replace("-", ""),
        UpdateTime=dt.strftime("%H:%M:%S"), UpdateMillisec=0,
        LastPrice=last, BidPrice1=last - 5, AskPrice1=last, OpenPrice=20200,
        HighestPrice=20245, LowestPrice=20050, LowerLimitPrice=18000, UpperLimitPrice=22000,
    )
    raw.update(overrides)
    return normalize_ctp_depth(
        raw, contract_id=CID, source_epoch=1, recv_seq=1, received_mono_ns=time.monotonic_ns(), tick_size="5",
    )


class Feed:
    def __init__(self, batches):
        self.batches = iter(batches)

    def drain_snapshots(self):
        return next(self.batches, [])

    def poll_supervision(self):
        pass

    def status(self):
        return {"state": "CONNECTED"}

    def start(self, contracts):
        pass

    def close(self):
        pass


class AsyncCancel(MockBridge):
    """先报告请求已发出，下一次读取账户前才确认零成交已撤。"""

    def cancel_order(self, order_id, *, before_cancel_boundary=None, check_execution_allowed=None):
        if check_execution_allowed and not check_execution_allowed()[0]:
            raise AssertionError("意外失去执行授权")
        if before_cancel_boundary:
            before_cancel_boundary()
        self.awaiting = order_id
        return ExecutionResult(
            ok=False, status=OrderStatus.UNKNOWN, reason="CANCEL_REQUESTED",
            order_id=order_id, raw_details={"cancel_state": "CANCEL_REQUESTED"},
        )

    def settle(self):
        return super().cancel_order(self.awaiting)


class PreparationFailure(MockBridge):
    """复现 WH6 S01 重试耗尽时的 Bridge 结果。不会调用发送边界。"""

    def submit_order(self, intent, *, before_send_boundary=None, check_execution_allowed=None):
        return ExecutionResult(
            ok=False, status=OrderStatus.REJECTED,
            reason="RECOVERY_EXHAUSTED:S01_PREPARE:当前未处于持仓页，无法确认持仓与按钮映射",
            client_order_id=intent.client_order_id, contract=intent.contract,
            raw_details={"dry_run": False, "definitely_not_sent": True, "send_possible": False},
        )


def connected(cls=MockBridge):
    bridge = cls(auto_fill=False)
    bridge.connect()
    return bridge


def evaluate(bridge, state, *, when=None, snap=None, account=None, spec=SPEC, **options):
    dt = when or clock("09:51:10")
    with patch("time.time", return_value=dt.timestamp()):
        return run_once(
            state=state, snapshot=snap or quote(dt), account=account or bridge.get_account(),
            frame={"wall_time": dt.isoformat()}, spec=dict(spec), settings=dict(CONFIG),
            bridge=bridge, candle_id=dt.strftime("%Y-%m-%d %H:%M"), **options,
        )


class Review(unittest.TestCase):
    def runner(self, bridge, quotes):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        return MultiSymbolRunner(
            symbols=[dict(SPEC)], settings=dict(CONFIG), bridge=bridge,
            market_feed=Feed([[q] for q in quotes]), state_path=Path(temp.name) / "state.json",
        )

    def morning(self, asynchronous, day=DAY, steps=4):
        previous = (date.fromisoformat(day) - timedelta(days=1)).isoformat()
        points = [
            (clock("22:59:55", previous), 20200), (clock("09:00:05", day), 20160),
            (clock("09:00:36", day), 20160), (clock("09:00:38", day), 20160),
        ][:steps]
        quotes = [
            quote(dt, trading_day=day, last=price, HighestPrice=20230, LowestPrice=20000, OpenPrice=20160)
            for dt, price in points
        ]
        bridge = connected(AsyncCancel if asynchronous else MockBridge)
        runner = self.runner(bridge, quotes)
        trace = []
        for dt, _ in points:
            with patch("time.time", return_value=dt.timestamp()):
                event = runner.step(now=dt)[0]
                reason = event["outcome"]["decision"]["reason"]
                trace.append((dt.strftime("%H:%M:%S"), reason, len(bridge.submitted_intents)))
                if reason == "PENDING_TIMEOUT_CANCEL" and asynchronous:
                    self.assertEqual(bridge.settle().status, OrderStatus.CANCELED)
        return trace, runner.state_by_symbol[CID], bridge

    def test_01_chase_then_rebound(self):
        """对照 · 普通信号超追价后同一分钟回到合法价格，允许报一单。"""
        b, st = connected(), default_symbol_state()
        t = clock("09:51:00")
        a, _ = evaluate(b, st, when=t, snap=quote(t, last=20070, BidPrice1=20070, AskPrice1=20075))
        c, _ = evaluate(b, st, when=clock("09:51:20"))
        self.assertEqual((a["decision"]["reason"], c["decision"]["reason"], len(b.submitted_intents)),
                         ("CHASE_CAP_EXCEEDED", "NORMAL_ENTRY", 1))

    def test_02_async_cancel_is_not_rejection(self):
        """对照 · 策略请求撤单后异步确认已撤，不记一次拒单。"""
        trace, st, _ = self.morning(True)
        self.assertEqual(trace[1][1:], ("CONTINUATION_ENTRY", 1), trace)
        self.assertEqual(trace[2][1], "PENDING_TIMEOUT_CANCEL", trace)
        self.assertEqual(st.get("consecutive_rejects", 0), 0, trace)

    def check_budget(self, asynchronous):
        trace, _, b = self.morning(asynchronous)
        self.assertEqual([x[1] for x in trace[1:3]], ["CONTINUATION_ENTRY", "PENDING_TIMEOUT_CANCEL"], trace)
        self.assertEqual(sum(x.offset == "OPEN" for x in b.submitted_intents), 1, trace)

    def test_03_async_open_budget(self):
        """限频 · 延续单异步撤销后，同分钟普通开仓不能再报第二单。"""
        self.check_budget(True)

    def test_04_sync_open_budget(self):
        """限频 · 同步撤销与异步撤销使用同一上限。"""
        self.check_budget(False)

    def test_05_local_recovery_failed(self):
        """未发单 · 预检失败不应消耗分钟、开仓次数或拒单次数，重启前后应一致。"""
        b, st = connected(PreparationFailure), default_symbol_state()
        with TemporaryDirectory() as d:
            store = StateStore(Path(d) / "state.json")
            _, res = evaluate(b, st, store=store, all_states={CID: st})
            self.assertTrue(res.raw_details["definitely_not_sent"])
            self.assertFalse(res.raw_details["send_possible"])
            self.assertFalse(b.submitted_intents)
            self.assertEqual(st.get("daily_orders_count", 0), 0)
            on_disk = store.load().get(CID, default_symbol_state())
            for key in ("last_signal_bar", "target_count", "consecutive_rejects"):
                self.assertEqual(on_disk.get(key, 0), st.get(key, 0), key)
            retry, _ = evaluate(connected(), on_disk.copy(), when=clock("09:51:12"))
            observed = (st["last_signal_bar"], st["target_count"], st.get("consecutive_rejects", 0),
                        on_disk.get("last_signal_bar"), retry["decision"]["reason"])
            self.assertEqual(observed, (None, 0, 0, None, "NORMAL_ENTRY"))

    def test_06_previous_day_quote(self):
        """建议 · 昨日同一时刻的行情，不能驱动今日的新开仓。"""
        b = connected()
        runner = self.runner(b, [quote(clock("09:51:10", "2026-12-22"))])
        ev = runner.step(now=clock("09:51:10"))[0]
        st = runner.state_by_symbol[CID]
        self.assertFalse(b.submitted_intents, (ev["outcome"]["decision"]["reason"],
                                             st["trading_day"], st["last_signal_bar"]))
        self.assertNotIn(CID, runner._last_snapshots)
        self.assertIsNone(runner.aggregators[CID].current)
        self.assertIsNone(st.get("last_signal_bar"))

    def test_07_missing_source_time(self):
        """行情 · 无源时间的报价不应触发新止损或替换最新有效快照。"""
        b = connected()
        b.seed_position(CID, "LONG", today_qty=1, avg_price=20150)
        dt = clock("21:05:00")
        q = replace(quote(dt, trading_day="2026-12-24"), source_time_utc=None, source_time_raw=None)
        runner = self.runner(b, [q])
        st = runner.state_by_symbol[CID]
        st["position"] = dict(direction="LONG", actual_qty=1, target_max_qty=1, theory="20150",
                              stop="40", profit="145", peak="0", protected=False, half_stage=0, exit_target=None)
        ev = runner.step(now=dt)[0]
        self.assertEqual((len(b.submitted_intents), CID in runner._last_snapshots, st["net_loss"]),
                         (0, False, "0"), ev["outcome"]["decision"])

    def test_08_worker_clock(self):
        """行情 · 固定夜盘原始字段，切换电脑日期不能改变交易所源时间。"""
        stamps = []
        for day in (22, 23):
            class LocalClock(datetime):
                @classmethod
                def now(cls, tz=None, day=day):
                    return cls(2026, 12, day, 21, 1, 20, tzinfo=tz)

            with patch.object(ctp_worker, "datetime", LocalClock):
                stamps.append(ctp_worker.ctp_time_to_utc_z("", "20261223", "21:01:10", 0))
        self.assertEqual(stamps[0], stamps[1])

    def test_09_night_fill_idempotence(self):
        """建议 · 旧表跨日重读，同一笔带完整日期的成交只能归属一个交易日。"""
        b, st = connected(), default_symbol_state()
        tr = Trade(trade_id="T47", order_id="O147", contract=CID, side="SELL", offset="OPEN",
                   quantity=1, price=Decimal("20085"), traded_at="2026-12-21T21:10:00+08:00")
        acct = replace(b.get_account(), trades=[tr])
        for day in ("2026-12-22", "2026-12-23"):
            sync_account_trades(st, CID, acct, trading_day=day)
        self.assertEqual([x["trading_day"] for x in st["fills"]], ["2026-12-22"])

    def test_10_zero_cancelable(self):
        """撤单 · 重启后本地无 pending，明确可撤为零的委托也应等待刷新。"""
        b = connected()
        _, res = evaluate(b, default_symbol_state())
        self.assertEqual(res.status, OrderStatus.SUBMITTED)
        acct = b.get_account()
        acct = replace(acct, orders=[replace(acct.orders[0], cancelable_quantity=0)])
        with patch.object(b, "cancel_order", wraps=b.cancel_order) as cancel:
            outcome, _ = evaluate(b, default_symbol_state(), account=acct)
            self.assertEqual(cancel.call_count, 0, outcome["decision"])

    def test_11_unknown_fill_is_not_zero(self):
        """对账 · 2 手部成已撤，持仓 1 手，已撤 1 手，成交量列不可读，不能认作零成交拒单。"""
        b, st = connected(), default_symbol_state()
        _, res = evaluate(b, st, spec=SPEC | {"order_volume": 2})
        self.assertEqual(res.status, OrderStatus.SUBMITTED)
        self.assertEqual(st["pending_order"]["original_qty"], 2)
        b.seed_position(CID, "SHORT", today_qty=1, avg_price=20085)
        acct = b.get_account()
        order = replace(acct.orders[0], status=OrderStatus.CANCELED, raw_status="部成已撤",
                        filled_quantity_known=False, filled_quantity=0, canceled_quantity=1, cancelable_quantity=0)
        acct = replace(acct, orders=[order], trades=None, extra=acct.extra | {"trades_complete": False})
        warnings = reconcile_symbol_state(st, CID, acct, trading_day=DAY)
        self.assertEqual(st.get("consecutive_rejects", 0), 0, warnings)

    def test_12_close_available_history(self):
        """平仓 · 今昨各 1 手，今可用 0，总可用 1，平 1 手应能使用有记录的昨仓。"""
        b, st = connected(), default_symbol_state()
        b.seed_position(CID, "LONG", today_qty=1, yesterday_qty=1, available_qty=1, today_available_qty=0)
        for i, day in enumerate(("2026-12-22", DAY), 1):
            st["fills"].append(dict(event_seq=i, contract_id=CID, direction="LONG", trade_key=f"t{i}",
                                    trading_day=day, quantity=1, effect="OPEN"))
        routes = _plan_close_offsets(state=st, contract_id=CID, direction="LONG",
                                     trading_day=DAY, account=b.get_account(), close_lots=1)
        self.assertEqual(routes, [("CLOSE", 1)])

    def test_13_continuation_expiry(self):
        """建议 · 使用项目中 ru2705 的配置到期日，距离到期 5 天时延续开仓也需执行禁开检查。"""
        self.assertEqual(SPEC["expiry_date"], "2027-05-17")
        self.assertEqual(int(CONFIG["min_days_to_expiry"]), 5)
        trace, _, b = self.morning(True, day="2027-05-12", steps=2)
        self.assertFalse(b.submitted_intents, trace)

    def test_14_conflicting_order_id(self):
        """对账 · 次日另一合约的同号委托不能清除旧记录或生成虚假持仓。"""
        b, st = connected(), default_symbol_state()
        _, res = evaluate(b, st, when=clock("09:51:10", "2026-12-22"))
        self.assertEqual(res.status, OrderStatus.SUBMITTED)
        other = Order(order_id=res.order_id, contract="DCE.y2705", side="BUY", offset="OPEN",
                      quantity=2, filled_quantity=2, status=OrderStatus.FILLED,
                      submitted_at=clock("09:51:10").isoformat())
        acct = replace(b.get_account(), orders=[other])
        warnings = reconcile_symbol_state(st, CID, acct, trading_day=DAY)
        self.assertEqual((st["pending_order"] is not None, st["position"], len(st["fills"])),
                         (True, None, 0), warnings)


if __name__ == "__main__":
    unittest.main(argv=[sys.argv[0], *tests], verbosity=2)
```

</details>

## 3. 补充对照与正式回归

下列对照在 `ae56e15` 做过补测，未计入上面的 14 条断言。建议按右栏落到现有测试文件，保留可独立运行的正向对照。

| 关联用例 | 如何补测 | 应加入的测试 |
| --- | --- | --- |
| 05 | 首次失败后分别在 2 秒、31 秒和下一分钟用正常 Bridge 评估。另起状态按[报告](README.md)的五个时刻重复失败，10:06:01 恢复 | [分钟与撤单](../../tests/strategy_core/test_entry_bar_consumption_contract.py)验证无假冷却、无假停开、不会重放旧意图。[WH6 操作恢复](../../tests/bridges/test_wh6_operation_recovery.py)验证 S01 失败时发送回调未发生 |
| 06–08 | 调整内存中的延迟阈值至 3 秒。分别注入前一天、未来一天、时刻正确但 TradingDay 冲突、延迟 10 秒的普通与延续行情 | [事实同步](../../tests/strategy_core/test_fact_sync_phase1.py)验证不污染缓存、分钟线及持仓保护。跨午夜、节前后补入[夜盘回归](../../tests/strategy_core/test_night_session_bugfixes.py) |
| 12 | 在 `run_once` 下对有、无成交历史各做三组。多仓 2 手，理论价 20150，止损 40，止盈 145。显式开启分段止盈并输入 20245，或预设退出目标 1 输入 20150，或输入 20085 触发全部止损 | [减仓与预留](../../tests/strategy_core/test_v031_m1_p0.py)核对三组均能报可用的 1 手。另测已预留、总可用 0、字段未知和跨周期冲突 |

修复时另加三种反向测试。下列项目尚待实施。

- 已越过发送边界再丢回报，或持久化失败。不得按明确未发回滚，重启后核对原责任，防止二次报单。
- 价格不可信但已有退出目标或进入尾盘。账户、时段、授权和执行条件满足时应继续处理。用户已停止则新增报撤单均为 0。
- 只给一个合约注入数据冲突，另一个合约提供完整的有效账户与行情。在已知占用和风险限额允许时，后者继续运行。

## 4. 交付记录

每批记录完整提交 SHA、环境、配置差异、用例编号、输入时序、预期与实测、实际报撤单数、确认成交量、持仓变化、重启后状态及 PASS／FAIL／SKIP／NOT_RUN。失败保留最短复现和脱敏错误。日历缺失、平台依赖或样本不可用要单独记录。

在 Windows 上按[测试指南](../testing.md)运行原生套件。若另获 WH6 模拟终端报撤单授权，再按[实机清单](../v0.1/review-release-checklist.md)核对 2410、2411、2412 与实际点击、回报和重启状态。异常输入在离线环境制造。实机未覆盖的情况继续标为未验证。
