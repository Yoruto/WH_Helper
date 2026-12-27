"""Unit tests for WH6UiActor priority queue, coalescing, STA thread confinement, and timeouts."""

from __future__ import annotations

import threading
import time
import unittest

from bridges.wh6.rpa_actor import UiPriority, WH6UiActor
from contracts import BridgeError


class TestWH6UiActor(unittest.TestCase):
    def test_priority_ordering_and_sta_thread_confinement(self) -> None:
        lock = threading.Lock()
        actor = WH6UiActor(ui_lock=lock, default_timeout=2.0)
        gate = threading.Event()
        entered_blocker = threading.Event()
        order: list[str] = []
        thread_ids: set[int] = set()

        def _blocker() -> str:
            entered_blocker.set()
            thread_ids.add(threading.get_ident())
            gate.wait(timeout=2.0)
            order.append("blocker")
            return "blocker"

        t_block = threading.Thread(
            target=lambda: actor.execute(UiPriority.RECOVERY, "blocker", _blocker, wait_timeout=3.0)
        )
        t_block.start()
        self.assertTrue(entered_blocker.wait(timeout=2.0))

        results: dict[str, str] = {}

        def _submit(prio: UiPriority, label: str) -> threading.Thread:
            def _run() -> None:
                def _work() -> str:
                    thread_ids.add(threading.get_ident())
                    order.append(label)
                    return label

                results[label] = actor.execute(prio, label, _work, wait_timeout=3.0)

            th = threading.Thread(target=_run)
            th.start()
            return th

        t_poll = _submit(UiPriority.LIGHT_POLL, "poll")
        time.sleep(0.03)
        t_open = _submit(UiPriority.OPEN, "open")
        time.sleep(0.03)
        t_cancel = _submit(UiPriority.CANCEL, "cancel")
        time.sleep(0.03)
        t_close = _submit(UiPriority.URGENT_CLOSE, "urgent_close")
        time.sleep(0.05)

        gate.set()
        for th in (t_block, t_poll, t_open, t_cancel, t_close):
            th.join(timeout=3.0)
        self.assertTrue(actor.stop(timeout=2.0))

        self.assertEqual(order, ["blocker", "urgent_close", "cancel", "open", "poll"])
        self.assertEqual(len(thread_ids), 1)
        self.assertEqual(results["urgent_close"], "urgent_close")

    def test_light_poll_coalescing_deduplicates_queued_reads(self) -> None:
        lock = threading.Lock()
        actor = WH6UiActor(ui_lock=lock, default_timeout=2.0)
        gate = threading.Event()
        entered = threading.Event()
        poll_runs = {"n": 0}

        t_block = threading.Thread(
            target=lambda: actor.execute(
                UiPriority.RECOVERY,
                "block",
                lambda: (entered.set(), gate.wait(2.0)),
                wait_timeout=3.0,
            )
        )
        t_block.start()
        self.assertTrue(entered.wait(timeout=2.0))

        outs: list[int] = []

        def _poll_call() -> None:
            def _fn() -> int:
                poll_runs["n"] += 1
                return poll_runs["n"]

            outs.append(
                actor.execute(
                    UiPriority.LIGHT_POLL,
                    "get_account",
                    _fn,
                    coalesce_key="get_account",
                    wait_timeout=3.0,
                )
            )

        t1 = threading.Thread(target=_poll_call)
        t2 = threading.Thread(target=_poll_call)
        t1.start()
        time.sleep(0.03)
        t2.start()
        time.sleep(0.05)
        gate.set()
        for th in (t_block, t1, t2):
            th.join(timeout=3.0)
        stats = actor.stats()
        self.assertTrue(actor.stop(timeout=2.0))

        self.assertEqual(poll_runs["n"], 1)
        self.assertEqual(outs, [1, 1])
        self.assertGreaterEqual(stats["coalesced_count"], 1)

    def test_bounded_timeout_prevents_caller_deadlock_and_preserves_send_possible_semantics(self) -> None:
        lock = threading.Lock()
        actor = WH6UiActor(ui_lock=lock, default_timeout=0.15)
        # External holder simulates wedged lock -> queued task times out before starting (send_possible=False)
        lock.acquire()
        try:
            with self.assertRaises(BridgeError) as ctx:
                actor.execute(UiPriority.LIGHT_POLL, "get_account", lambda: "ok", wait_timeout=0.15)
            self.assertEqual(ctx.exception.code, "E_WH6_LOCK_TIMEOUT")
            self.assertFalse(ctx.exception.send_possible)
        finally:
            lock.release()

        # Re-entrant call from inside STA thread executes inline without deadlock
        val = actor.execute(
            UiPriority.RECOVERY,
            "outer",
            lambda: actor.execute(UiPriority.LIGHT_POLL, "inner", lambda: 42),
            wait_timeout=1.0,
        )
        self.assertEqual(val, 42)
        self.assertTrue(actor.stop(timeout=2.0))


if __name__ == "__main__":
    unittest.main()
