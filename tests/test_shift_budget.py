# SPDX-License-Identifier: Apache-2.0
"""Verify capacity previews, shift defaults and live admission across quota resets."""

from contextlib import nullcontext, redirect_stderr
from io import StringIO
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch


SCRIPTS = Path(__file__).resolve().parents[1] / "skills/autshift/scripts"
with patch.object(sys, "path", [str(SCRIPTS), *sys.path]):
    import account_budget
    import background
    import dispatcher
    import dispatch_queue
    import ledger
    import operations
    import shift_budget


def parse(*args):
    with patch.object(sys, "argv", ["dispatcher.py", *args]):
        return dispatcher.cli()


def worker(*args):
    return parse("--db", "test.db", "serve", "--cwd", ".", "--codex", "codex", *args)


def reading(remaining, reset=4000):
    return account_budget.normalize({"rateLimits": {"primary": {
        "usedPercent": 100 - remaining, "resetsAt": reset, "windowDurationMins": 300}}}, now=1000)


class ProfileTests(unittest.TestCase):
    def test_existing_defaults_unchanged(self):
        args = worker()
        self.assertEqual((args.jobs, args.cpu_percent, args.memory_mib), (1, 25, 2048))
        self.assertFalse(args.adaptive or args.usage)
        self.assertIsNone(args.profile)

    def test_profiles_enable_monitoring_and_usage(self):
        for name, defaults in [("night", (85, 2048, 4, 20)), ("autonomous", (60, 3072, 3, 30)),
                               ("hybrid", (30, 4096, 2, 50))]:
            args = worker("--profile", name)
            self.assertTrue(args.adaptive and args.usage)
            self.assertEqual((args.cpu_percent, args.reserve_mib, args.jobs, args.codex_reserve_percent), defaults)

    def test_unsafe_overrides_fail_at_parse_time(self):
        for key, value in [("--jobs", "3"), ("--cpu-percent", "31"), ("--reserve-mib", "2048"),
                           ("--codex-reserve-percent", "49"), ("--codex-reserve-percent", "101")]:
            with self.subTest(key=key, value=value), redirect_stderr(StringIO()), self.assertRaises(SystemExit):
                worker("--profile", "hybrid", key, value)
        with redirect_stderr(StringIO()), self.assertRaises(SystemExit):
            worker("--codex-reserve-percent", "60")

    def test_worker_launch_keeps_single_slot_and_stricter_limits(self):
        with patch.object(background, "_path", side_effect=lambda path, **kw: path):
            cmd = background._arguments("db", "codex", "repo", 20, 1024, 10, 4, "a" * 32,
                                        jobs=1, profile="hybrid", adaptive=True, reserve_mib=4200,
                                        codex_reserve_percent=76)
        args = parse(*cmd[cmd.index("--db"):])
        self.assertEqual((args.jobs, args.cpu_percent, args.reserve_mib, args.codex_reserve_percent),
                         (1, 20, 4200, 76))

    def test_readonly_preview_skips_all_ledger_and_chat_actions(self):
        args = parse("capacity", "--profile", "night", "--cwd", ".", "--codex", "unused")
        with patch.object(dispatcher, "check_worker"), patch.object(account_budget, "read",
                return_value=reading(78, 9999999999)), patch.object(operations, "snapshot", return_value={
                "time_utc": operations.stamp(), "memory_mib": {"available": 3000, "total": 4096},
                "logical_cpus": 8, "cpu_busy_percent_samples": [10, 15, 20]}), \
                patch.object(ledger, "session", side_effect=AssertionError), \
                patch.object(dispatcher, "execute", side_effect=AssertionError):
            result = dispatcher.run(args)
        self.assertEqual(result["available"]["memory_mib"], 952)
        self.assertEqual(result["account"]["remaining_percent"], 78)


class ProfileLoopTests(unittest.TestCase):
    def test_completed_turn_rechecks_account_and_preserves_next_job(self):
        self.enterContext(patch.object(sys, "path", [str(SCRIPTS), *sys.path]))
        self.enterContext(patch.object(os, "sched_getaffinity", return_value=set(range(8)), create=True))
        root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        args = worker("--profile", "hybrid", "--jobs", "1", "--check-jobs", "1", "--idle", "1", "--drain")
        args.cwd, args.db = root / "repo", root / "jobs.db"
        args.cwd.mkdir()
        with ledger.session(args.db, initialize=True) as db:
            db.apply(dict(v=1, plan=1, goal="first", tasks=[
                dict(id=k, priority=2, resources={}, required=["review"], depends_on=[])
                for k in ("first", "second")]))
            dispatcher.prepare_queue(db, args)
            for name in ("first", "second"):
                dispatch_queue.submit(db, name, 1, name, None, "review")
        client = Mock()
        client.catalog_model.return_value = "model"
        client.open.return_value = "chat"
        client.start.return_value = "turn"
        client.wait.return_value = {"status": "completed", "text": "reviewed"}
        client.usage.return_value = None
        client._rpc.return_value = {"rateLimits": {"primary": {"usedPercent": 55}}}
        proc = Mock(limits={"cpu_percent": 30, "memory_mib": 2048})
        watch = Mock()
        watch.summary.return_value = {"samples": 1, "stale": False}
        import host_watch
        with patch.object(host_watch, "Watch", return_value=nullcontext(watch)), \
                patch.object(dispatcher, "worker", return_value=nullcontext((proc, client))), \
                patch.object(operations, "snapshot", return_value={
                    "time_utc": operations.stamp(), "memory_mib": {"available": 7000, "total": 8192},
                    "logical_cpus": 8, "cpu_busy_percent_samples": [10, 15, 20]}), \
                patch.object(account_budget, "read", return_value=reading(78, 9999999999)) as probe:
            result = dispatcher.serve(args)
        self.assertEqual(result["exit_reason"], "idle")
        client.start.assert_called_once()
        client._rpc.assert_called_once()
        probe.assert_called_once()
        status = dispatcher.run(parse("--db", str(args.db), "status"))
        self.assertFalse(status["active"])
        self.assertEqual(status["capacity"]["account"]["remaining_percent"], 45)
        self.assertEqual([j["state"] for j in status["jobs"]], ["completed", "queued"])
        self.assertEqual(status["jobs"][1]["decision"]["reasons"], ["codex_reserve"])


class BudgetTests(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch.object(sys, "path", [str(SCRIPTS), *sys.path]))
        self.args = worker("--profile", "hybrid")
        self.watch = Mock()
        self.watch.summary.return_value = {"cpu_busy_percent": 30, "memory_available_mib": 4900}
        self.budget = shift_budget.Budget(self.args, self.watch)
        self.wall = self.enterContext(patch.object(shift_budget.time, "time", return_value=1000))
        self.clock = self.enterContext(patch.object(shift_budget.time, "monotonic", return_value=1))

    def test_thresholds_apply_to_new_chats(self):
        for i, (left, reason) in enumerate([(0, "codex_denied"), (50, "codex_reserve"),
                                            (51, "codex_serial"), (60, "codex_serial"), (61, None)]):
            self.budget._record(reading(left), i)
            self.assertEqual(self.budget.account()["gate"], reason)

    def test_unknown_stale_and_reset_do_not_grant_capacity(self):
        self.budget._record(account_budget.normalize({}), 1)
        self.assertEqual(self.budget.account()["gate"], "codex_unknown")
        self.clock.return_value += 30
        self.assertTrue(self.budget.account()["refresh_due"])
        self.budget._record(reading(90), 31)
        self.clock.return_value += 60
        self.assertEqual(self.budget.account()["gate"], "codex_stale")
        self.budget._record(reading(90, 1010), 91)
        self.wall.return_value = 1010
        self.assertEqual(self.budget.account()["gate"], "codex_stale")

    def test_observed_speed_resets_across_windows_and_slow_responses(self):
        self.budget._record(reading(78), 1)
        self.assertIsNone(self.budget.account()["percentage_points_per_hour"])
        self.budget._record(reading(76), 121)
        self.budget._record(reading(91), 91)
        self.assertEqual(self.budget.account()["percentage_points_per_hour"], 60.0)
        self.budget._record(reading(89, 5000), 301)
        self.assertIsNone(self.budget.account()["percentage_points_per_hour"])

    def test_explicit_turn_denial_beats_optimistic_reading(self):
        with patch.object(account_budget, "read_client", return_value=reading(88)):
            self.budget.after_turn(None, {"error": "usageLimitExceeded"})
        self.assertEqual(self.budget.account()["gate"], "codex_denied")

    def test_do_not_start_probe_while_busy_without_chats_or_when_under_pressure(self):
        snap = dict(logical_cpus=8, time_utc=operations.stamp(), cpu_busy_percent_samples=[5, 6, 7],
                    memory_mib={"available": 6000, "total": 8192})
        with patch.object(os, "sched_getaffinity", return_value=set(range(8)), create=True), \
                patch.object(operations, "snapshot", side_effect=lambda *a: dict(snap)), \
                patch.object(account_budget, "read", return_value=reading(75)) as probe:
            self.budget.sample(False, True, False)
            self.budget.sample(False, False, True)
            self.watch.summary.return_value["memory_available_mib"] = 4120
            self.budget.sample(False, True, True)
            self.assertEqual(self.budget.probe_wait, "insufficient_memory_mib")
            probe.assert_not_called()
            self.watch.summary.return_value["memory_available_mib"] = 4900
            sample = self.budget.sample(False, True, True)
            self.assertIsNone(self.budget.probe_wait)
            self.assertEqual(probe.call_args.args[0].memory_mib, 804)
            self.assertEqual(sample["memory_mib"]["available"], 4900)
            self.assertEqual(max(sample["cpu_busy_percent_samples"]), 30)
            self.budget.sample(False, True, True)
            probe.assert_called_once()

    def test_monitor_saves_bounded_report_and_hides_superseded_session(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.args.db, self.args.cwd = root / "queue.db", root
        self.args.check_jobs = 1
        with ledger.session(self.args.db, initialize=True) as db:
            db.apply(dict(v=1, plan=1, goal="work", tasks=[
                dict(id="work", priority=2, resources={}, required=["review"], depends_on=[])]))
            dispatcher.prepare_queue(db, self.args)
            dispatch_queue.reserve(db, "first", adaptive=True)
        with shift_budget.monitor(self.args):
            self.args._budget._record(reading(71), 1)
            self.args._budget.publish(force=True)
        self.wall.return_value = 1100
        with ledger.session(self.args.db) as db:
            self.assertEqual(db.db.execute("SELECT COUNT(*) FROM dispatch_capacity").fetchone()[0], 1)
            self.assertEqual(shift_budget.status(db)["account"]["gate"], "codex_stale")
            dispatch_queue.reserve(db, "second", adaptive=True)
            self.assertIsNone(shift_budget.status(db))
