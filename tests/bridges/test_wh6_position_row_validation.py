"""WH6 2410 position row validation & timeout-safe ListView count regressions (9c0b57e review)."""

from __future__ import annotations

from datetime import datetime, timedelta
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import time
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from bridges.mock import MockBridge
from bridges.wh6.bridge import WH6Bridge, normalize_wh6_positions
from bridges.wh6.guard import WH6ProcessInfo, WH6SafetyError
from bridges.wh6.reader import AccountSnapshot as RawAccountSnapshot, _extract_table, _query_listview_item_count
from strategy_core.market.market_data import normalize_ctp_depth
from strategy_core.runtime import MultiSymbolRunner

DAY = "2026-12-23"
CID = "SHFE.ru2705"
_REPO_ROOT = Path(__file__).resolve().parents[2]
_CONFIG = json.loads((_REPO_ROOT / "config/trade.json").read_text(encoding="utf-8-sig"))
_SPECS = json.loads((_REPO_ROOT / "config/symbols.json").read_text(encoding="utf-8-sig"))["symbols"]
_SYMS = {s["contract_id"]: s for s in _SPECS}
_T = datetime.fromisoformat(f"{DAY}T09:51:10+08:00")


def _quote(dt: datetime, price: int = 20150):
    raw = {
        "InstrumentID": "ru2705",
        "ExchangeID": "SHFE",
        "ActionDay": dt.strftime("%Y%m%d"),
        "TradingDay": dt.strftime("%Y%m%d"),
        "UpdateTime": dt.strftime("%H:%M:%S"),
        "UpdateMillisec": 0,
        "LastPrice": price,
        "BidPrice1": price - 5,
        "AskPrice1": price,
        "OpenPrice": 20200,
        "HighestPrice": 20245,
        "LowestPrice": 20050,
        "LowerLimitPrice": 18000,
        "UpperLimitPrice": 22000,
    }
    return normalize_ctp_depth(
        raw,
        contract_id=CID,
        source_epoch=1,
        recv_seq=1,
        received_mono_ns=time.monotonic_ns(),
        tick_size="5",
    )


def _row_snapshots():
    source = WH6Bridge(
        contract_map={CID: "ru2705"},
        auto_start_watchdog=False,
        auto_relaunch_enabled=False,
        dry_run=True,
    )
    proc = WH6ProcessInfo(
        pid=17,
        exe_path="offline",
        main_hwnd=1,
        wh6_version="offline",
        masked_account="mock",
        caption="mock",
    )
    uia = SimpleNamespace(
        UIA_HeaderControlTypeId=1,
        UIA_HeaderItemControlTypeId=2,
        UIA_ListItemControlTypeId=3,
        UIA_TextControlTypeId=4,
    )

    def el(kind: int, text: str = "", children=()):
        seq = SimpleNamespace(Length=len(children), GetElement=children.__getitem__)
        return SimpleNamespace(
            CachedControlType=kind,
            CachedName=text,
            GetCachedChildren=lambda: seq if children else None,
        )

    keys = "品种 合约 方向 总仓 可用 今仓 今可用 开仓均价 盈利价差 逐笔浮盈 浮盈比例 损盈 价值 保证金 资金占比 持仓均价 盯市浮盈 投保".split()
    header = el(1, children=[el(2, k) for k in keys])
    values = [
        "橡胶",
        "ru2705",
        "多",
        "1",
        "1",
        "1",
        "1",
        "20150",
        "0",
        "0",
        "0",
        "0",
        "201500",
        "18000",
        "18%",
        "20150",
        "0",
        "投机",
    ]
    results = []
    for total in ("", "1", "1"):
        values[3] = total
        row = el(3, children=[el(4, x) for x in values])
        rows, valid = _extract_table(uia, el(0, children=[header, row]), expected_item_count=1)
        raw = RawAccountSnapshot(
            captured_at=_T.isoformat(),
            process=proc,
            account_hwnd=3,
            account_window_minimized=False,
            current_contract="ru2705",
            funds={"equity": "100000", "available": "82000", "risk_ratio": "0.18"},
            positions=rows,
            orders=[],
            trades=None,
            positions_complete=valid,
            orders_complete=True,
        )
        results.append(source._build_account_snapshot(raw, orders_filter_mode="ALL"))
    return results


class _Feed:
    def __init__(self) -> None:
        self.batch: list = []

    def drain_snapshots(self) -> list:
        batch, self.batch = self.batch, []
        return batch

    def poll_supervision(self) -> None:
        pass

    def close(self) -> None:
        pass

    def status(self) -> dict:
        return {"state": "READY"}


class WH6PositionRowValidationTests(unittest.TestCase):
    def test_06_blank_total_in_2410_does_not_shrink_cap_or_close(self) -> None:
        with TemporaryDirectory() as tmp:
            bridge = MockBridge(auto_fill=False)
            bridge.connect()
            bridge.seed_position(CID, "LONG", today_qty=1, avg_price="20150")
            feed = _Feed()
            runner = MultiSymbolRunner(
                symbols=[dict(_SYMS[CID])],
                settings=dict(_CONFIG),
                bridge=bridge,
                market_feed=feed,
                state_path=Path(tmp) / "state.json",
            )
            st = runner.state_by_symbol[CID]
            st.update(
                trading_day=DAY,
                position={
                    "direction": "LONG",
                    "actual_qty": 1,
                    "target_max_qty": 1,
                    "theory": "20150",
                    "stop": "40",
                    "profit": "145",
                    "peak": "0",
                    "protected": False,
                    "half_stage": 0,
                    "exit_target": None,
                },
            )
            caps = []
            for idx, acct in enumerate(_row_snapshots()):
                dt = _T + timedelta(seconds=2 * idx)
                feed.batch = [_quote(dt)]
                runner._last_pending_reconcile_mono = -10.0
                with (
                    patch.object(bridge, "get_account", return_value=acct),
                    patch("time.time", return_value=dt.timestamp()),
                ):
                    runner.step(now=dt)
                caps.append((st.get("position") or {}).get("target_max_qty"))
            self.assertEqual(caps, [1, 1, 1])
            self.assertEqual(bridge.submitted_intents, [])

    def test_invalid_or_inconsistent_rows_return_none(self) -> None:
        rev = {"ru2705": CID}
        bad_cases = [
            [{"合约": "", "方向": "多", "总仓": "1"}],
            [{"合约": "ru2705", "方向": "", "总仓": "1"}],
            [{"合约": "ru2705", "方向": "未知", "总仓": "1"}],
            [{"合约": "ru2705", "方向": "多", "总仓": ""}],
            [{"合约": "ru2705", "方向": "多", "总仓": "1", "可用": "2"}],
            [{"合约": "ru2705", "方向": "多", "总仓": "2", "今仓": "1", "昨仓": "2"}],
            [{"合约": "ru2705", "方向": "多", "总仓": "1", "今可用": "2"}],
        ]
        for rows in bad_cases:
            with self.subTest(rows=rows):
                self.assertIsNone(normalize_wh6_positions(rows, reverse_map=rev))

    def test_valid_zero_row_remains_accepted(self) -> None:
        pos = normalize_wh6_positions(
            [{"合约": "ru2705", "方向": "多", "总仓": "0", "可用": "0", "今仓": "0", "今可用": "0"}],
            reverse_map={"ru2705": CID},
        )
        self.assertIsNotNone(pos)
        assert pos is not None
        self.assertEqual(pos[0].total_qty, 0)
        self.assertEqual(pos[0].direction, "LONG")

    def test_query_listview_item_count_uses_timeout_and_returns_none_on_hang(self) -> None:
        with patch("bridges.wh6.reader._send_message_timeout", return_value=4) as smto:
            self.assertEqual(_query_listview_item_count(123), 4)
            self.assertEqual(smto.call_args.kwargs.get("timeout_ms"), 1000)
        with patch("bridges.wh6.reader._send_message_timeout", side_effect=WH6SafetyError("timeout")):
            self.assertIsNone(_query_listview_item_count(123))


if __name__ == "__main__":
    unittest.main()
