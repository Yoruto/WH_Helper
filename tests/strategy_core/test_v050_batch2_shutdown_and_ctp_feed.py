"""Regression tests for v0.5.0 Batch 2: D1 (stop cleanup), F1 (batch sub retry), F2 (worker replacement cleanup)."""

from __future__ import annotations

import json
import os
from pathlib import Path
import queue
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import MagicMock

from bridges.mock import MockBridge
from strategy_core.market.ctp_market import (
    CtpFeedConfig,
    InMemoryAuxMarketFeedClient,
    SubprocessCtpMarketClient,
    _IPC_PROTOCOL_VERSION,
)
from strategy_core.market.ctp_worker import OpenCtpMdDriver
from strategy_core.runtime import MultiSymbolRunner, default_symbol_spec, default_trade_settings


def _quote_line(boot_id: str, epoch: int, contract_id: str, inst_id: str, last_price: float = 8000.0) -> str:
    return json.dumps(
        {
            "protocol": _IPC_PROTOCOL_VERSION,
            "kind": "QUOTE",
            "boot_id": boot_id,
            "worker_epoch": epoch,
            "contract_id": contract_id,
            "source_time_utc": "2026-12-23T02:00:00Z",
            "raw": {
                "InstrumentID": inst_id,
                "ExchangeID": contract_id.split(".")[0],
                "ActionDay": "20261223",
                "TradingDay": "20261223",
                "UpdateTime": "10:00:00",
                "UpdateMillisec": 0,
                "LastPrice": last_price,
                "BidPrice1": last_price - 2.0,
                "AskPrice1": last_price,
                "OpenPrice": last_price,
                "HighestPrice": last_price + 20.0,
                "LowestPrice": last_price - 20.0,
                "LowerLimitPrice": 6000.0,
                "UpperLimitPrice": 10000.0,
            },
        }
    )


class TestBatch2ShutdownAndCtpFeed(unittest.TestCase):
    # ------------------------------------------------------------------
    # D1: MultiSymbolRunner.stop() save failure must still close client
    # ------------------------------------------------------------------
    def test_d1_runner_stop_closes_market_client_when_state_save_fails(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            bridge = MockBridge(auto_fill=True)
            bridge.connect()
            feed = InMemoryAuxMarketFeedClient()
            close_calls = 0
            orig_close = feed.close

            def _counting_close(*, timeout_seconds: float = 2.0) -> None:
                nonlocal close_calls
                close_calls += 1
                orig_close(timeout_seconds=timeout_seconds)

            feed.close = _counting_close  # type: ignore[method-assign]
            runner = MultiSymbolRunner(
                symbols=[default_symbol_spec() | {"contract_id": "DCE.y2705", "tick_size": "2", "multiplier": "10"}],
                settings=default_trade_settings(),
                bridge=bridge,
                market_feed=feed,
                state_path=Path(tmp) / "state.json",
            )

            def _boom_save(*_args, **_kwargs) -> None:
                raise OSError("simulated disk full")

            runner.store.save = _boom_save  # type: ignore[method-assign]
            with self.assertRaises(OSError) as ctx:
                runner.stop()
            self.assertIn("simulated disk full", str(ctx.exception))
            self.assertEqual(close_calls, 1)
            self.assertEqual(feed.status()["state"], "STOPPED")

    def test_d1_runner_stop_preserves_both_errors_when_save_and_close_fail(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            bridge = MockBridge(auto_fill=True)
            bridge.connect()
            feed = InMemoryAuxMarketFeedClient()

            def _boom_close(*, timeout_seconds: float = 2.0) -> None:
                del timeout_seconds
                raise RuntimeError("simulated close failure")

            feed.close = _boom_close  # type: ignore[method-assign]
            runner = MultiSymbolRunner(
                symbols=[default_symbol_spec() | {"contract_id": "DCE.y2705", "tick_size": "2", "multiplier": "10"}],
                settings=default_trade_settings(),
                bridge=bridge,
                market_feed=feed,
                state_path=Path(tmp) / "state.json",
            )

            def _boom_save(*_args, **_kwargs) -> None:
                raise OSError("simulated disk full")

            runner.store.save = _boom_save  # type: ignore[method-assign]
            with self.assertRaises(OSError) as ctx:
                runner.stop()
            self.assertIn("simulated disk full", str(ctx.exception))
            notes = getattr(ctx.exception, "__notes__", [])
            self.assertTrue(any("simulated close failure" in str(n) for n in notes))

    def test_d1_runner_stop_normal_baseline(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            bridge = MockBridge(auto_fill=True)
            bridge.connect()
            feed = InMemoryAuxMarketFeedClient()
            runner = MultiSymbolRunner(
                symbols=[default_symbol_spec() | {"contract_id": "DCE.y2705", "tick_size": "2", "multiplier": "10"}],
                settings=default_trade_settings(),
                bridge=bridge,
                market_feed=feed,
                state_path=Path(tmp) / "state.json",
            )
            runner.stop()
            self.assertEqual(feed.status()["state"], "STOPPED")
            self.assertTrue((Path(tmp) / "state.json").is_file())

    # ------------------------------------------------------------------
    # F1: Batch subscription failure must not clear on single-symbol quote
    # ------------------------------------------------------------------
    def _make_connected_client(self, contracts: set[str], now_ns: list[int]) -> SubprocessCtpMarketClient:
        cfg = CtpFeedConfig(
            enabled=True,
            front_url="tcp://127.0.0.1:0",
            reconnect_backoff_seconds=(2, 5),
        )
        client = SubprocessCtpMarketClient(cfg, boot_id="boot-f1", clock_mono_ns=lambda: now_ns[0])
        proc = MagicMock()
        proc.poll.return_value = None
        client._proc = proc
        client._ctrl_queue = queue.Queue(maxsize=16)
        client._worker_epoch = 1
        client._contracts = set(contracts)
        client._state = "WAITING_FIRST_QUOTE"
        return client

    def test_f1_batch_sub_failure_single_quote_keeps_retrying_other_contract(self) -> None:
        now_ns = [1_000_000_000]
        client = self._make_connected_client({"DCE.y2705", "DCE.p2705"}, now_ns)

        # Batch failure without InstrumentID
        client._handle_worker_line(
            json.dumps(
                {
                    "protocol": _IPC_PROTOCOL_VERSION,
                    "kind": "STATE",
                    "boot_id": "boot-f1",
                    "worker_epoch": 1,
                    "state": "DEGRADED",
                    "reason": "CTP_MD_SUB_FAILED:99:temporary busy",
                }
            ),
            epoch=1,
        )
        self.assertEqual(client.status()["state"], "DEGRADED")

        # Only y2705 receives a valid quote within backoff window
        client._handle_worker_line(_quote_line("boot-f1", 1, "DCE.y2705", "y2705"), epoch=1)
        self.assertEqual(
            client.status()["state"],
            "DEGRADED",
            "Single-contract quote must NOT mark batch failure READY while p2705 is unconfirmed",
        )

        # Advance supervision clock past first backoff (2s) -> must enqueue SUBSCRIBE for remaining contract
        now_ns[0] += 2_500_000_000
        client.poll_supervision(now_ns[0])
        self.assertFalse(client._ctrl_queue.empty(), "Expected resubscribe command for unconfirmed p2705")
        cmd = client._ctrl_queue.get_nowait()
        self.assertEqual(cmd["kind"], "SUBSCRIBE")
        self.assertIn("DCE.p2705", cmd["contracts"])

        # Explicit SUB_ACK for p2705 clears batch failure and transitions to READY
        client._handle_worker_line(
            json.dumps(
                {
                    "protocol": _IPC_PROTOCOL_VERSION,
                    "kind": "SUB_ACK",
                    "boot_id": "boot-f1",
                    "worker_epoch": 1,
                    "instrument_id": "p2705",
                }
            ),
            epoch=1,
        )
        self.assertEqual(client.status()["state"], "READY")
        self.assertIsNone(client.status()["reason"])
        now_ns[0] += 10_000_000_000
        client.poll_supervision(now_ns[0])
        self.assertTrue(client._ctrl_queue.empty())

    def test_f1_batch_sub_failure_no_quotes_backs_off_and_removal_stops_retry(self) -> None:
        now_ns = [1_000_000_000]
        client = self._make_connected_client({"DCE.y2705", "DCE.p2705"}, now_ns)

        client._handle_worker_line(
            json.dumps(
                {
                    "protocol": _IPC_PROTOCOL_VERSION,
                    "kind": "STATE",
                    "boot_id": "boot-f1",
                    "worker_epoch": 1,
                    "state": "DEGRADED",
                    "reason": "CTP_MD_SUB_FAILED:99:temporary busy",
                }
            ),
            epoch=1,
        )

        # Neither contract receives a quote: first retry at +2s, second backed off to +5s
        now_ns[0] += 2_000_000_000
        client.poll_supervision(now_ns[0])
        first_cmd = client._ctrl_queue.get_nowait()
        self.assertEqual(first_cmd["kind"], "SUBSCRIBE")
        self.assertEqual(first_cmd["contracts"], ["DCE.p2705", "DCE.y2705"])

        # Within second backoff window (only +2s), no spam retry
        now_ns[0] += 2_000_000_000
        client.poll_supervision(now_ns[0])
        self.assertTrue(client._ctrl_queue.empty())

        # After full 5s backoff, retries again
        now_ns[0] += 3_000_000_000
        client.poll_supervision(now_ns[0])
        second_cmd = client._ctrl_queue.get_nowait()
        self.assertEqual(second_cmd["kind"], "SUBSCRIBE")

        # Now y2705 gets a quote, and p2705 is removed from watchlist -> no more retries for p2705
        client._handle_worker_line(_quote_line("boot-f1", 1, "DCE.y2705", "y2705"), epoch=1)
        self.assertEqual(client.status()["state"], "DEGRADED")
        client.update_subscriptions(["DCE.y2705"])
        # Drain the SUBSCRIBE emitted by update_subscriptions
        sub_update = client._ctrl_queue.get_nowait()
        self.assertEqual(sub_update["contracts"], ["DCE.y2705"])
        self.assertEqual(client.status()["state"], "READY")

        # Advance far in the future: no further retries
        now_ns[0] += 30_000_000_000
        client.poll_supervision(now_ns[0])
        self.assertTrue(client._ctrl_queue.empty())

    def test_f1_worker_driver_emits_sub_ack_on_success(self) -> None:
        emitted: list[dict] = []
        driver = OpenCtpMdDriver(
            mdapi_module=object(),
            boot_id="boot-ack",
            worker_epoch=2,
            front_url="tcp://127.0.0.1:1",
            emit_fn=emitted.append,
        )
        try:
            spec = type("Spec", (), {"InstrumentID": b"p2705"})()
            rsp_ok = type("Rsp", (), {"ErrorID": 0, "ErrorMsg": b""})()
            driver._on_rsp_sub_market_data(spec, rsp_ok)
            acks = [m for m in emitted if m.get("kind") == "SUB_ACK"]
            self.assertEqual(len(acks), 1)
            self.assertEqual(acks[0]["instrument_id"], "p2705")
            self.assertEqual(acks[0]["worker_epoch"], 2)
        finally:
            driver.close()

    # ------------------------------------------------------------------
    # F2: Worker replacement must terminate old procs & writer threads
    # ------------------------------------------------------------------
    def test_f2_worker_replacement_reaps_old_processes_and_writer_threads(self) -> None:
        fake_worker_code = (
            "import json, sys, time\n"
            "line = sys.stdin.readline()\n"
            "msg = json.loads(line)\n"
            "out = {\n"
            "    'protocol': msg['protocol'],\n"
            "    'kind': 'STATE',\n"
            "    'boot_id': msg['boot_id'],\n"
            "    'worker_epoch': msg['worker_epoch'],\n"
            "    'state': 'DEGRADED',\n"
            "    'reason': 'CTP_MD_LOGIN_FAILED:7:not initialized',\n"
            "}\n"
            "sys.stdout.write(json.dumps(out) + '\\n')\n"
            "sys.stdout.flush()\n"
            "time.sleep(60)\n"
        )
        now_ns = [10_000_000_000]
        tag = f"boot-f2-{os.getpid()}-{time.monotonic_ns()}"
        cfg = CtpFeedConfig(
            enabled=True,
            front_url="tcp://127.0.0.1:0",
            reconnect_backoff_seconds=(1, 1, 1, 1),
        )
        client = SubprocessCtpMarketClient(
            cfg,
            boot_id=tag,
            worker_command_override=[sys.executable, "-X", "utf8", "-c", fake_worker_code],
            clock_mono_ns=lambda: now_ns[0],
        )
        spawned_procs: list[object] = []
        writer_threads: list[threading.Thread] = []
        try:
            client.start(["DCE.y2705"])
            for gen in range(1, 5):
                # Wait until current worker emits login failure and client enters RECONNECTING
                deadline = time.monotonic() + 5.0
                while time.monotonic() < deadline:
                    if client.status()["state"] == "RECONNECTING" and client.status()["source_epoch"] == gen:
                        break
                    time.sleep(0.02)
                self.assertEqual(client.status()["source_epoch"], gen)
                self.assertEqual(client.status()["state"], "RECONNECTING")
                if client._proc is not None:
                    spawned_procs.append(client._proc)
                if client._writer_thread is not None:
                    writer_threads.append(client._writer_thread)

                if gen < 4:
                    # Also test full queue resilience on generation 2
                    if gen == 2 and client._ctrl_queue is not None:
                        while not client._ctrl_queue.full():
                            try:
                                client._ctrl_queue.put_nowait({"kind": "SUBSCRIBE", "contracts": []})
                            except queue.Full:
                                break
                    now_ns[0] += 2_000_000_000
                    client.poll_supervision(now_ns[0])
                    # Old writer threads from prior generations must already have terminated
                    alive_old_writers = [t for t in writer_threads if t.is_alive()]
                    self.assertEqual(
                        len(alive_old_writers),
                        0,
                        f"Leaked old writer threads after replacement {gen}: {[t.name for t in alive_old_writers]}",
                    )
        finally:
            client.close(timeout_seconds=2.0)

        # After close, all 4 processes and all writer threads must be terminated
        for idx, p in enumerate(spawned_procs, start=1):
            self.assertIsNotNone(p.poll(), f"Generation {idx} worker process still alive")  # type: ignore[attr-defined]
        alive_writers = [t for t in writer_threads if t.is_alive()]
        self.assertEqual(alive_writers, [], f"Leaked writer threads after close: {[t.name for t in alive_writers]}")


if __name__ == "__main__":
    unittest.main()
