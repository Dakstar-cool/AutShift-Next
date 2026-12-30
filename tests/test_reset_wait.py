# SPDX-License-Identifier: Apache-2.0
"""Run the actual dispatcher loop against SQLite, with a synthetic clock and no Codex process."""

from concurrent.futures import Future
from contextlib import nullcontext
import os
from pathlib import Path
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch


SCRIPTS = Path(__file__).resolve().parents[1] / "skills/autshift/scripts"
with patch.object(sys, "path", [str(SCRIPTS), *sys.path]):
    import account_budget
    import dispatch_queue as queue
    import dispatcher
    import ledger
    import operations
    import shift_budget
    import shift_control


class Clock:
    def __init__(self):
        self.elapsed = 0
        self.wall_offset = 0
        self.after_sleep = None
        self.sleeps = 0

    def monotonic(self):
        return 10 + self.elapsed

    def time(self):
        return 1000 + self.elapsed + self.wall_offset

    def sleep(self, seconds):
        self.sleeps += 1
        if self.sleeps > 32 or seconds <= 0:
            raise AssertionError("waiting loop made no progress")
        self.elapsed += seconds
        if self.after_sleep:
            callback, self.after_sleep = self.after_sleep, None
            callback()


class InlinePool:
    def submit(self, fn, *args):
        future = Future()
        future.set_result(fn(*args))
        return future


def reply(left, reset, *, model=None):
    buckets = {"codex": {"primary": dict(usedPercent=100 - left, resetsAt=reset)}}
    if model is not None:
        buckets["fast"] = {"primary": dict(usedPercent=100, resetsAt=model)}
    return {"rateLimitsByLimitId": buckets}


class ResetWaitTests(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch.object(sys, "path", [str(SCRIPTS), *sys.path]))
        self.clock = Clock()
        for module in (dispatcher, shift_control, shift_budget):
            self.enterContext(patch.object(module, "time", self.clock))
        self.enterContext(patch.object(os, "sched_getaffinity", return_value=set(range(8)), create=True))
        self.enterContext(patch.object(dispatcher, "ThreadPoolExecutor", return_value=nullcontext(InlinePool())))
        self.enterContext(patch.object(dispatcher, "execute", self.complete))
        self.enterContext(patch.object(operations, "snapshot", side_effect=lambda *a: dict(
            time_utc=operations.stamp(), logical_cpus=8, cpu_busy_percent_samples=[5, 6, 8],
            memory_mib={"available": 12000, "total": 16000})))
        root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        repo = root / "repo"
        repo.mkdir()
        args = self.args = SimpleNamespace(
            db=root / "queue.db", cwd=repo, profile="night", jobs=1, check_jobs=1,
            cpu_percent=25, reserve_mib=None, codex_reserve_percent=None, memory_mib=2048,
            allow_edits=False, drain=True, idle=1, wait_reset=7)
        shift_budget.configure(args)
        args._budget = shift_budget.Budget(args, SimpleNamespace(summary=dict))
        # Skip only the telemetry writer. Keep real admission, parking, queue claims and outcomes.
        self.enterContext(patch.object(args._budget, "publish"))
        with ledger.session(args.db, initialize=True) as db:
            db.apply(dict(v=1, plan=1, goal="review", tasks=[
                dict(id="review", required=["proof"], depends_on=[], resources={}, priority=2)]))
            dispatcher.prepare_queue(db, args)
            queue.submit(db, "review", 1, "original", None, "one prompt", model="fast")
            queue.reserve(db, "service", adaptive=True)
            queue.begin(db, "service")
        self.events = []

    def complete(self, args, work):
        key = work["attempt"]
        self.events.append(("send", self.clock.elapsed, key, work["prompt"]))
        with ledger.session(args.db) as db:
            self.assertTrue(queue.opened(db, key, "thread", {}, work["model"]))
            queue.bind(db, key, "thread", "turn")
            operations.finish(db, key, "completed")
            queue.finish(db, key, "thread", "turn", "completed", "done")

    def dispatch(self, *replies):
        responses = iter(replies)

        def probe(_):
            self.events.append(("probe", self.clock.elapsed))
            return account_budget.normalize(next(responses), now=self.clock.time())

        with patch.object(account_budget, "read", side_effect=probe):
            return dispatcher.dispatch_loop(self.args, "service")

    def assert_pending(self):
        with ledger.session(self.args.db, readonly=True) as db:
            row = queue.job(db, "original")
            self.assertEqual((row["state"], row["prompt"]), ("queued", "one prompt"))
            self.assertEqual(db.db.execute("SELECT COUNT(*) FROM dispatch_operations").fetchone()[0], 0)

    def test_wait_outlives_idle_and_resume_claims_same_attempt_once_after_fresh_read(self):
        self.assertEqual(self.dispatch(reply(20, 1005), reply(83, 2000)), "empty")
        self.assertEqual(self.events, [("probe", 0), ("probe", 5), ("send", 5, "original", "one prompt")])
        self.assertIsNone(self.args._budget.reset.end)
        with ledger.session(self.args.db, readonly=True) as db:
            self.assertEqual(queue.job(db, "original")["state"], "completed")
            self.assertEqual(db.db.execute("SELECT COUNT(*) FROM dispatch_operations").fetchone()[0], 1)

    def test_model_only_reset_rechecks_even_while_shared_window_is_fresh(self):
        self.assertEqual(self.dispatch(reply(85, 2000, model=1004), reply(84, 2000)), "empty")
        self.assertEqual(self.events, [("probe", 0), ("probe", 4), ("send", 4, "original", "one prompt")])

    def test_wait_targets_the_constraining_window(self):
        limited = reply(90, 1002)
        limited["rateLimitsByLimitId"]["codex"]["secondary"] = dict(usedPercent=90, resetsAt=1006)
        self.assertEqual(self.dispatch(limited, reply(85, 2000)), "empty")
        self.assertEqual(self.events, [("probe", 0), ("probe", 6), ("send", 6, "original", "one prompt")])

    def test_unknown_after_reset_keeps_attempt_queued(self):
        self.assertEqual(self.dispatch(reply(0, 1003), {}), "idle")
        self.assertEqual(self.events, [("probe", 0), ("probe", 3)])
        self.assert_pending()

    def test_repeated_denial_cannot_extend_original_monotonic_wait_limit(self):
        self.assertEqual(self.dispatch(reply(0, 1004), reply(0, 1008)), "idle")
        self.assertEqual(self.events, [("probe", 0), ("probe", 4)])
        self.assertLess(self.clock.elapsed, 7)
        self.assert_pending()

    def test_clock_rollback_never_extends_park_beyond_monotonic_bound(self):
        self.clock.after_sleep = lambda: setattr(self.clock, "wall_offset", -100)
        self.assertEqual(self.dispatch(reply(0, 1007), reply(0, 1007)), "idle")
        self.assertEqual(self.events, [("probe", 0), ("probe", 7)])
        self.assertAlmostEqual(self.clock.elapsed, 7 + self.args.idle)
        self.assert_pending()

    def test_no_reset_time_does_not_extend_idle(self):
        self.assertEqual(self.dispatch(reply(0, None)), "idle")
        self.assertEqual(self.events, [("probe", 0)])
        self.assertAlmostEqual(self.clock.elapsed, self.args.idle)
        self.assert_pending()

    def test_opt_out_keeps_normal_idle_even_with_known_reset(self):
        self.args._budget.reset = shift_control.ResetWait(None)
        self.assertEqual(self.dispatch(reply(0, 1005)), "idle")
        self.assertEqual(self.events, [("probe", 0)])
        self.assertAlmostEqual(self.clock.elapsed, self.args.idle)
        self.assert_pending()

    def test_shutdown_interrupts_park_without_new_request(self):
        def stop():
            with ledger.session(self.args.db) as db:
                db.db.execute("UPDATE dispatcher SET shutdown=1")

        self.clock.after_sleep = stop
        self.assertEqual(self.dispatch(reply(0, 1006)), "shutdown")
        self.assertLess(self.clock.elapsed, 6)
        self.assertEqual(self.events, [("probe", 0)])
        self.assert_pending()

    def test_queue_change_requires_recheck_even_before_scheduled_reset(self):
        def reprioritize():
            with ledger.session(self.args.db) as db:
                operations.control(db, queue.job(db, "original"), "priority", 1)

        self.clock.after_sleep = reprioritize
        self.assertEqual(self.dispatch(reply(10, 1007), reply(90, 2000)), "empty")
        self.assertLess(self.clock.elapsed, 7)
        self.assertEqual(self.events, [("probe", 0), ("probe", self.clock.elapsed),
                                       ("send", self.clock.elapsed, "original", "one prompt")])
