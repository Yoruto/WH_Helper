"""Regression tests for Batch 3: directional FIRST_MINUTE_JUMP_DAY_STOP contract under production defaults."""

from __future__ import annotations

from dataclasses import dataclass
import json
from pathlib import Path
import sys
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "src"))

from bridges.mock import MockBridge
from strategy_core.dsv.entry_rules import opening_jump_block
from strategy_core.runtime import run_once
from strategy_core.scheduling import SessionWindow
from strategy_core.state import default_symbol_state

_REPO_ROOT = Path(__file__).resolve().parents[2]


@dataclass(frozen=True)
class _Quote:
    contract_id: str
    last: str
    bid1: str
    ask1: str
    day_high: str
    day_low: str
    upper_limit: str
    lower_limit: str
    tick_size: str
    source_time_utc: str
    trading_day: str
    quality: str = "VALID"


def _load_prod_configs() -> tuple[dict, list[dict]]:
    trade = json.loads((_REPO_ROOT / "config" / "trade.json").read_text(encoding="utf-8"))
    symbols = json.loads((_REPO_ROOT / "config" / "symbols.json").read_text(encoding="utf-8"))["symbols"]
    return trade, symbols


def _quote(
    cid: str,
    *,
    last: float,
    day_high: float,
    day_low: float,
    ts_utc: str,
    tick_size: str = "1",
    trading_day: str = "2026-12-23",
) -> _Quote:
    return _Quote(
        contract_id=cid,
        last=str(last),
        bid1=str(last),
        ask1=str(last),
        day_high=str(day_high),
        day_low=str(day_low),
        upper_limit=str(day_high + 10000),
        lower_limit=str(max(1.0, day_low - 10000)),
        tick_size=tick_size,
        source_time_utc=ts_utc,
        trading_day=trading_day,
        quality="VALID",
    )


class Batch3FirstMinuteJumpContractTests(unittest.TestCase):
    def test_entry_rule_directional_opening_jump_block(self) -> None:
        # LONG line = 3520, profit = 30, ratio = 0.8 -> threshold = 24 -> LONG jump iff last >= 3544
        self.assertFalse(opening_jump_block(3500.0, 3520.0, 30.0, 0.8, direction="LONG"))
        self.assertFalse(opening_jump_block(3543.9, 3520.0, 30.0, 0.8, direction="LONG"))
        self.assertTrue(opening_jump_block(3544.0, 3520.0, 30.0, 0.8, direction="LONG"))
        # SHORT line = 3480, profit = 30, ratio = 0.8 -> SHORT jump iff last <= 3456
        self.assertFalse(opening_jump_block(3500.0, 3480.0, 30.0, 0.8, direction="SHORT"))
        self.assertFalse(opening_jump_block(3456.1, 3480.0, 30.0, 0.8, direction="SHORT"))
        self.assertTrue(opening_jump_block(3456.0, 3480.0, 30.0, 0.8, direction="SHORT"))

    def test_all_11_production_symbols_flat_open_never_triggers_jump_day_stop(self) -> None:
        trade, symbols = _load_prod_configs()
        self.assertTrue(trade["first_minute_jump_block_enabled"])
        self.assertTrue(trade["no_chase_after_act"])
        self.assertTrue(trade["geometry_filter_enabled"])

        bridge = MockBridge(equity="1000000", available="850000", risk_ratio="0.15", auto_fill=True)
        bridge.connect()

        for spec in symbols:
            cid = spec["contract_id"]
            is_cffex = cid.startswith("CFFEX.")
            sess_open = "2026-12-23T09:30:00+08:00" if is_cffex else "2026-12-23T09:00:00+08:00"
            wall_iso = "2026-12-23T09:30:10+08:00" if is_cffex else "2026-12-23T09:00:10+08:00"
            utc_iso = "2026-12-23T01:30:10Z" if is_cffex else "2026-12-23T01:00:10Z"
            sess = SessionWindow("2026-12-23", sess_open, "2026-12-23T15:00:00+08:00", True, True)

            st = default_symbol_state()
            base_px = 5000.0
            out, res = run_once(
                state=st,
                snapshot=_quote(
                    cid,
                    last=base_px,
                    day_high=base_px,
                    day_low=base_px,
                    ts_utc=utc_iso,
                    tick_size=str(spec["tick_size"]),
                ),
                account=bridge.get_account(),
                frame={"wall_time": wall_iso},
                spec=spec,
                settings=trade,
                bridge=bridge,
                contract_id=cid,
                session_window=sess,
            )
            self.assertIsNone(res, cid)
            self.assertFalse(st["day_stop"], f"{cid} flat open falsely latched day_stop: {st.get('day_stop_reason')}")
            self.assertNotEqual(out["decision"]["reason"], "FIRST_MINUTE_JUMP_DAY_STOP", cid)

    def test_ag2702_next_day_morning_high_open_not_killed_by_far_opposite_short_line(self) -> None:
        """Reproduce ag2702 09:00 incident: night [9693, 9962], open=164, profit=144, last=9930."""
        trade, _ = _load_prod_configs()
        spec = {
            "contract_id": "SHFE.ag2702",
            "tick_size": "1",
            "multiplier": "15",
            "open_offset": "164",
            "stop_offset": "40",
            "profit_offset": "144",
            "half_close_ratio": "0.5",
            "order_volume": 1,
        }
        bridge = MockBridge(equity="1000000", available="850000", risk_ratio="0.15", auto_fill=True)
        bridge.connect()
        sess = SessionWindow("2026-12-23", "2026-12-23T09:00:00+08:00", "2026-12-23T15:00:00+08:00", True, True)
        st = default_symbol_state()
        st["trading_day"] = "2026-12-23"
        # LONG = 9693 + 164 = 9857; SHORT = 9962 - 164 = 9798; 0.8 * 144 = 115.2
        # last = 9930 -> distance to SHORT is 132 >= 115.2 (old bug killed it!),
        # but distance above LONG is only 73 < 115.2 -> MUST NOT latch FIRST_MINUTE_JUMP_DAY_STOP!
        out, _ = run_once(
            state=st,
            snapshot=_quote("SHFE.ag2702", last=9930.0, day_high=9962.0, day_low=9693.0, ts_utc="2026-12-23T01:00:10Z"),
            account=bridge.get_account(),
            frame={"wall_time": "2026-12-23T09:00:10+08:00"},
            spec=spec,
            settings=trade,
            bridge=bridge,
            contract_id="SHFE.ag2702",
            session_window=sess,
        )
        self.assertFalse(st["day_stop"], st.get("day_stop_reason"))
        self.assertNotEqual(out["decision"]["reason"], "FIRST_MINUTE_JUMP_DAY_STOP")

    def test_true_directional_jump_triggers_before_no_chase_and_geometry_and_blocks_same_frame(self) -> None:
        """Under production defaults (no_chase=True, geometry=True), ao2702 true jump blocks same frame."""
        trade, symbols = _load_prod_configs()
        ao_spec = next(s for s in symbols if s["contract_id"] == "SHFE.ao2702")
        # ao2702: open=20, stop=6, profit=18 -> geometry_limit=34, 0.8*profit=14.4
        # LONG = 2645 + 20 = 2665; LONG jump >= 2665 + 14.4 = 2679.4 (amplitude 35 >= 34!)
        bridge = MockBridge(equity="1000000", available="850000", risk_ratio="0.15", auto_fill=True)
        bridge.connect()
        sess = SessionWindow("2026-12-23", "2026-12-23T09:00:00+08:00", "2026-12-23T15:00:00+08:00", True, True)

        # Case A: True LONG jump -> immediate FIRST_MINUTE_JUMP_DAY_STOP, zero orders even with wide slip
        st_long = default_symbol_state()
        st_long["trading_day"] = "2026-12-23"
        out_l, res_l = run_once(
            state=st_long,
            snapshot=_quote("SHFE.ao2702", last=2680.0, day_high=2680.0, day_low=2645.0, ts_utc="2026-12-23T01:00:10Z"),
            account=bridge.get_account(),
            frame={"wall_time": "2026-12-23T09:00:10+08:00"},
            spec=ao_spec,
            settings=trade | {"chase_slip_ratio": "2.0", "entry_slip_ratio": "2.0"},
            bridge=bridge,
            contract_id="SHFE.ao2702",
            session_window=sess,
        )
        self.assertIsNone(res_l)
        self.assertEqual(bridge.submitted_intents, [])
        self.assertEqual(out_l["decision"]["reason"], "FIRST_MINUTE_JUMP_DAY_STOP")
        self.assertTrue(st_long["day_stop"])
        self.assertEqual(st_long["day_stop_reason"], "FIRST_MINUTE_JUMP_DAY_STOP")

        # Next minute stays blocked with DAY_STOP
        out_l2, res_l2 = run_once(
            state=st_long,
            snapshot=_quote("SHFE.ao2702", last=2666.0, day_high=2680.0, day_low=2645.0, ts_utc="2026-12-23T01:01:10Z"),
            account=bridge.get_account(),
            frame={"wall_time": "2026-12-23T09:01:10+08:00"},
            spec=ao_spec,
            settings=trade,
            bridge=bridge,
            contract_id="SHFE.ao2702",
            session_window=sess,
        )
        self.assertIsNone(res_l2)
        self.assertEqual(out_l2["decision"]["reason"], "DAY_STOP")

        # Case B: True SHORT jump (SHORT = 2680 - 20 = 2660; SHORT jump <= 2660 - 14.4 = 2645.6)
        st_short = default_symbol_state()
        st_short["trading_day"] = "2026-12-23"
        out_s, res_s = run_once(
            state=st_short,
            snapshot=_quote("SHFE.ao2702", last=2645.0, day_high=2680.0, day_low=2645.0, ts_utc="2026-12-23T01:00:15Z"),
            account=bridge.get_account(),
            frame={"wall_time": "2026-12-23T09:00:15+08:00"},
            spec=ao_spec,
            settings=trade | {"chase_slip_ratio": "2.0", "entry_slip_ratio": "2.0"},
            bridge=bridge,
            contract_id="SHFE.ao2702",
            session_window=sess,
        )
        self.assertIsNone(res_s)
        self.assertEqual(out_s["decision"]["reason"], "FIRST_MINUTE_JUMP_DAY_STOP")
        self.assertTrue(st_short["day_stop"])

    def test_non_opening_session_or_after_first_minute_does_not_trigger_jump_day_stop(self) -> None:
        trade, symbols = _load_prod_configs()
        ao_spec = next(s for s in symbols if s["contract_id"] == "SHFE.ao2702")
        bridge = MockBridge(equity="1000000", available="850000", risk_ratio="0.15", auto_fill=True)
        bridge.connect()

        # Non-opening session
        sess_non_open = SessionWindow(
            "2026-12-23", "2026-12-23T13:30:00+08:00", "2026-12-23T15:00:00+08:00", False, True
        )
        st1 = default_symbol_state()
        st1["trading_day"] = "2026-12-23"
        out1, _ = run_once(
            state=st1,
            snapshot=_quote("SHFE.ao2702", last=2680.0, day_high=2680.0, day_low=2645.0, ts_utc="2026-12-23T05:30:10Z"),
            account=bridge.get_account(),
            frame={"wall_time": "2026-12-23T13:30:10+08:00"},
            spec=ao_spec,
            settings=trade,
            bridge=bridge,
            contract_id="SHFE.ao2702",
            session_window=sess_non_open,
        )
        self.assertFalse(st1["day_stop"])
        self.assertNotEqual(out1["decision"]["reason"], "FIRST_MINUTE_JUMP_DAY_STOP")

        # After 60s window
        sess_open = SessionWindow("2026-12-23", "2026-12-23T09:00:00+08:00", "2026-12-23T15:00:00+08:00", True, True)
        st2 = default_symbol_state()
        st2["trading_day"] = "2026-12-23"
        out2, _ = run_once(
            state=st2,
            snapshot=_quote("SHFE.ao2702", last=2680.0, day_high=2680.0, day_low=2645.0, ts_utc="2026-12-23T01:01:05Z"),
            account=bridge.get_account(),
            frame={"wall_time": "2026-12-23T09:01:05+08:00"},
            spec=ao_spec,
            settings=trade,
            bridge=bridge,
            contract_id="SHFE.ao2702",
            session_window=sess_open,
        )
        self.assertFalse(st2["day_stop"])
        self.assertEqual(out2["decision"]["reason"], "NO_CHASE_AFTER_ACT")


if __name__ == "__main__":
    unittest.main()
