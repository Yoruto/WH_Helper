"""Unit tests for Phase 4/5 resilience: calendar safety, CTP heartbeat/sub isolation, and updater guards."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from decimal import Decimal
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import MagicMock

from bridges.mock import MockBridge
from contracts import AccountSnapshot, Order, OrderStatus, Position
from release.bootstrap_updater import RESTART_FOR_RECOVERY, RESTART_FOR_UPDATE, launch_managed
from strategy_core.market.ctp_market import CtpFeedConfig, SubprocessCtpMarketClient, _IPC_PROTOCOL_VERSION
from strategy_core.market.market_data import MarketQuoteSnapshot
from strategy_core.runtime.runner import run_once
from strategy_core.scheduling import TradingCalendar
from strategy_core.state import default_symbol_state
from workbench.services.update_service import UpdateService, load_pending_candidate

_BJ = timezone(timedelta(hours=8))


def _mini_calendar() -> TradingCalendar:
    return TradingCalendar.from_record(
        {
            "schema_version": "TRADING_CALENDAR/1",
            "calendar_id": "test-cal",
            "calendar_version": "1",
            "complete": True,
            "coverage_from_utc": "2026-12-17T00:00:00Z",
            "coverage_to_utc": "2026-12-17T16:00:00Z",
            "contracts": [],
        }
    )


class TestCoreAndUpdaterResilience(unittest.TestCase):
    def test_calendar_query_handles_invalid_contract_id_without_crashing(self) -> None:
        cal = _mini_calendar()
        res = cal.query("无效 合约名", "2026-12-17T02:00:00Z")
        self.assertFalse(res["complete"])
        self.assertIsNone(res["session"])

    def test_calendar_unknown_blocks_new_entry_when_flat_but_allows_stop_loss_when_holding(self) -> None:
        cal = _mini_calendar()
        out_of_cov = datetime(2026, 12, 18, 10, 0, tzinfo=_BJ)
        spec = {
            "contract_id": "SHFE.ao2702",
            "tick_size": "1",
            "multiplier": "20",
            "open_offset": "20",
            "stop_offset": "6",
            "profit_offset": "18",
            "order_volume": 1,
            "enabled": True,
        }
        # Holding a LONG 1 at theory=2620, price drops to 2612 (below stop 2614) while calendar is expired
        bridge = MockBridge(auto_fill=True)
        bridge.connect()
        st = default_symbol_state()
        st["trading_day"] = "2026-12-17"
        st["position"] = {
            "direction": "LONG",
            "actual_qty": 1,
            "target_max_qty": 1,
            "theory": "2620",
            "stop": "6",
            "profit": "18",
            "peak": "0",
            "protected": False,
            "half_stage": 0,
            "exit_target": None,
        }
        acct = AccountSnapshot(
            captured_at=out_of_cov.isoformat(),
            equity=Decimal("100000"),
            available=Decimal("90000"),
            positions=[Position(contract="SHFE.ao2702", direction="LONG", total_qty=1, today_qty=1, yesterday_qty=0)],
            orders=[],
        )
        snap = MarketQuoteSnapshot(
            contract_id="SHFE.ao2702",
            source="CTP",
            source_instance="test",
            source_epoch=1,
            recv_seq=1,
            trading_day="20261218",
            session_id="day",
            source_time_raw="10:00:00.000",
            source_time_utc=out_of_cov.astimezone(timezone.utc).isoformat().replace("+00:00", "Z"),
            source_precision_ns=1_000_000,
            received_mono_ns=1,
            received_utc_ns=1,
            last="2612",
            day_high="2622",
            day_low="2600",
            bid1="2612",
            ask1="2613",
            tick_size="1",
            lower_limit="2400",
            upper_limit="2800",
            bid_volume1=10,
            ask_volume1=10,
            quality="VALID",
        )
        out, res = run_once(
            state=st,
            snapshot=snap,
            account=acct,
            frame={"wall_time": out_of_cov.isoformat()},
            spec=spec,
            settings={"block_trading_breaks": False, "geometry_filter_enabled": False},
            bridge=bridge,
            calendar=cal,
            contract_id="SHFE.ao2702",
        )
        self.assertIsNotNone(res)
        self.assertEqual(len(bridge.submitted_intents), 1)
        self.assertNotEqual(bridge.submitted_intents[0].offset, "OPEN")
        self.assertNotEqual(out["decision"]["reason"], "CALENDAR_COVERAGE_UNKNOWN")

    def test_ctp_invalid_contract_does_not_wipe_other_contract_retry_and_liveness_reconnects(self) -> None:
        clock_ns = {"t": 1_000_000_000}
        client = SubprocessCtpMarketClient(
            CtpFeedConfig(enabled=True, front_url="tcp://127.0.0.1:1", reconnect_backoff_seconds=(1.0,)),
            boot_id="boot-test",
            clock_mono_ns=lambda: clock_ns["t"],
        )
        client._contracts = {"SHFE.bad9999", "SHFE.ao2702"}
        client._worker_epoch = 1
        client._state = "WAITING_FIRST_QUOTE"
        fake_proc = MagicMock()
        fake_proc.poll.return_value = None
        client._proc = fake_proc

        # 1) Transient failure on ao2702 arms retry timer
        client._handle_worker_line(
            json.dumps(
                {
                    "protocol": _IPC_PROTOCOL_VERSION,
                    "kind": "STATE",
                    "boot_id": "boot-test",
                    "worker_epoch": 1,
                    "state": "DEGRADED",
                    "reason": "CTP_MD_SUB_FAILED:-1:ao2702:network busy",
                }
            ),
            1,
        )
        self.assertIsNotNone(client._next_sub_retry_mono_ns)
        self.assertIn("ao2702", client._failed_sub_insts)

        # 2) Non-retryable invalid contract on bad9999 must NOT wipe ao2702's retry timer
        client._handle_worker_line(
            json.dumps(
                {
                    "protocol": _IPC_PROTOCOL_VERSION,
                    "kind": "STATE",
                    "boot_id": "boot-test",
                    "worker_epoch": 1,
                    "state": "DEGRADED",
                    "reason": "CTP_MD_SUB_FAILED:-1:bad9999:invalid instrument",
                }
            ),
            1,
        )
        self.assertIn("bad9999", client._invalid_sub_insts)
        self.assertIn("ao2702", client._failed_sub_insts)
        self.assertIsNotNone(client._next_sub_retry_mono_ns)

        # 3) Heartbeat arms liveness monitor; silence beyond timeout spawns fresh worker
        client._handle_worker_line(
            json.dumps(
                {"protocol": _IPC_PROTOCOL_VERSION, "kind": "HEARTBEAT", "boot_id": "boot-test", "worker_epoch": 1}
            ),
            1,
        )
        self.assertTrue(client._worker_heartbeat_seen)
        client._liveness_timeout_seconds = 10.0
        spawned = {"n": 0}

        def _fake_spawn():
            spawned["n"] += 1
            client._worker_epoch += 1
            return None

        client._spawn_worker_locked = _fake_spawn  # type: ignore[method-assign]
        clock_ns["t"] += 15_000_000_000
        client.poll_supervision(clock_ns["t"])
        self.assertEqual(spawned["n"], 1)

    def test_update_service_handles_corrupt_active_and_missing_pending_zip(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "versions" / "0.5.0").mkdir(parents=True)
            (root / "active.json").write_text("{broken json", encoding="utf-8")
            svc = UpdateService(root, current_version="0.5.0")
            status = svc.get_local_status()
            self.assertEqual(status["stage"], "FAILED")
            readiness = svc.evaluate_restart_readiness(engine_running=False, active_threads=False)
            self.assertFalse(readiness.allowed)

            # Valid active.json + pending.json whose .zip archive is missing -> ignored cleanly
            (root / "active.json").write_text(json.dumps({"version": "0.5.0"}), encoding="utf-8")
            updates = root / "updates"
            updates.mkdir()
            (updates / "pending.json").write_text(
                json.dumps({"version": "0.5.1", "size": 1234, "sha256": "a" * 64}),
                encoding="utf-8",
            )
            self.assertIsNone(load_pending_candidate(root, "0.5.0"))

    def test_bootstrap_managed_restart_strips_auto_start_flag(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            ver_dir = root / "versions" / "0.5.0"
            (ver_dir / "scripts").mkdir(parents=True)
            (ver_dir / "scripts" / "run_wh6_workbench.py").write_text("print('ok')\n", encoding="utf-8")
            (root / "active.json").write_text(json.dumps({"version": "0.5.0"}), encoding="utf-8")

            invoked_cmds: list[list[str]] = []
            exit_codes = iter([RESTART_FOR_UPDATE, RESTART_FOR_RECOVERY, 0])

            class _FakeProc:
                def __init__(self, code: int) -> None:
                    self._code = code

                def poll(self):
                    return self._code

                def wait(self) -> int:
                    return self._code

            def _fake_popen(cmd, **_kwargs):
                invoked_cmds.append(list(cmd))
                return _FakeProc(next(exit_codes))

            rc = launch_managed(
                root,
                argv=["--bridge", "wh6", "--auto-start"],
                python_exe=Path("python"),
                popen_fn=_fake_popen,
            )
            self.assertEqual(rc, 0)
            self.assertEqual(len(invoked_cmds), 3)
            self.assertIn("--auto-start", invoked_cmds[0])
            self.assertNotIn("--auto-start", invoked_cmds[1])
            self.assertNotIn("--auto-start", invoked_cmds[2])
            self.assertIn("--bridge", invoked_cmds[2])

    def test_ctp_connecting_timeout_rotates_fallback_front_even_with_heartbeats(self) -> None:
        clock_ns = {"t": 1_000_000_000}
        client = SubprocessCtpMarketClient(
            CtpFeedConfig(
                enabled=True,
                front_url="tcp://182.254.243.31:30011",
                reconnect_backoff_seconds=(1.0,),
            ),
            boot_id="boot-failover",
            fallback_front_urls=(
                "tcp://182.254.243.31:30011",
                "tcp://182.254.243.31:30012",
                "tcp://182.254.243.31:30013",
            ),
            connect_timeout_seconds=15.0,
            clock_mono_ns=lambda: clock_ns["t"],
        )
        self.assertEqual(
            client._front_urls,
            [
                "tcp://182.254.243.31:30011",
                "tcp://182.254.243.31:30012",
                "tcp://182.254.243.31:30013",
            ],
        )
        fake_proc = MagicMock()
        fake_proc.poll.return_value = None
        client._proc = fake_proc
        client._worker_epoch = 1
        client._state = "CONNECTING"
        client._connect_started_mono_ns = clock_ns["t"]

        # Worker sends HEARTBEAT frames continuously while 30011 hangs before OnFrontConnected
        clock_ns["t"] += 10_000_000_000
        client._handle_worker_line(
            json.dumps(
                {
                    "protocol": _IPC_PROTOCOL_VERSION,
                    "kind": "HEARTBEAT",
                    "boot_id": "boot-failover",
                    "worker_epoch": 1,
                }
            ),
            1,
        )
        client.poll_supervision()
        self.assertEqual(client.config.front_url, "tcp://182.254.243.31:30011")

        # After 15s total in CONNECTING, must rotate to 30012 and respawn worker
        from unittest.mock import patch

        clock_ns["t"] += 6_000_000_000
        with patch.object(client, "_spawn_worker_locked", return_value=None) as spawn_mock:
            client.poll_supervision()
        spawn_mock.assert_called_once()
        self.assertEqual(client.config.front_url, "tcp://182.254.243.31:30012")

        # Once protocol handshake succeeds (WAITING_FIRST_QUOTE), connect timer is cleared
        client._worker_epoch = 2
        client._connect_started_mono_ns = clock_ns["t"]
        client._handle_worker_line(
            json.dumps(
                {
                    "protocol": _IPC_PROTOCOL_VERSION,
                    "kind": "STATE",
                    "boot_id": "boot-failover",
                    "worker_epoch": 2,
                    "state": "WAITING_FIRST_QUOTE",
                }
            ),
            2,
        )
        self.assertEqual(client._connect_started_mono_ns, 0)

    def test_supervisor_detects_persistent_connecting_and_reconnecting_feed(self) -> None:
        from workbench.services.ai_supervisor.supervisor import _detect_persistent_stall_reason

        for bad_state in ("ERROR", "DISCONNECTED", "CONNECTING", "RECONNECTING"):
            reason = _detect_persistent_stall_reason({"engine_running": True, "feed_state": bad_state, "healthy": True})
            self.assertIsNotNone(reason)
            self.assertIn(bad_state, str(reason))
        self.assertIsNone(
            _detect_persistent_stall_reason({"engine_running": True, "feed_state": "READY", "healthy": True})
        )
        self.assertIsNone(
            _detect_persistent_stall_reason({"engine_running": False, "feed_state": "CONNECTING", "healthy": True})
        )


if __name__ == "__main__":
    unittest.main()
