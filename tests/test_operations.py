# SPDX-License-Identifier: Apache-2.0
"""Exercise admission, controls and restart protection without any external accounts."""

import os
from pathlib import Path
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

SCRIPTS = Path(__file__).resolve().parents[1] / "skills/autshift/scripts"
with patch.object(sys, "path", [str(SCRIPTS), *sys.path]):
    import background
    import dispatcher
    import dispatch_queue as queue
    import edit_jobs
    import ledger
    import mac_guest
    import operations
    import resources


class OperationTests(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.db = root / "jobs.db"
        self.repo = root / "repo"
        self.repo.mkdir()
        self.args = SimpleNamespace(db=self.db, cwd=self.repo, jobs=2, allow_edits=True, adaptive=True,
                                    check_jobs=1, cpu_percent=50, memory_mib=2048)
        self.sample = {"logical_cpus": 8, "cpu_busy_percent_samples": [0, 0, 0],
                       "time_utc": operations.stamp(), "memory_mib": {"total": 8192, "available": 4096}}
        self.enterContext(patch.object(os, "sched_getaffinity", return_value=set(range(8)), create=True))
        plan = {"v": 1, "plan": 1, "goal": "release", "tasks": [
            dict(id=k, priority=2, resources={"memory_mib": 512}, required=["proof"], depends_on=[])
            for k in ("release", "one", "two")]}
        with ledger.session(self.db, initialize=True) as db:
            db.apply(plan)
            dispatcher.prepare_queue(db, self.args)
            queue.reserve(db, "worker", adaptive=True)
            queue.begin(db, "worker")

    def take(self, db, readings=None):
        return queue.take(db, "worker", 25, 1024, 2, self.args.allow_edits,
                          adaptive=self.args, readings=self.sample if readings is None else readings)

    def edit(self, db, check_cpu=2, check_memory=1600):
        args = SimpleNamespace(task="release", plan=1, attempt="r", model=None,
                               allow_file=["src.py"], test=["ctest"], db=self.db,
                               check_cpu=check_cpu, check_memory_mib=check_memory)
        edit_jobs.submit(db, args, "brief", "a" * 40)

    def saved(self, db):
        self.edit(db)
        self.take(db)
        queue.opened(db, "r", "thread", {"cpu_percent": 50, "memory_mib": 2048}, "model")
        queue.bind(db, "r", "thread", "turn")
        operations.finish(db, "r", "completed")
        db.db.execute("UPDATE edits SET stage='waiting',snapshot=?", ("b" * 40,))
        db.db.execute("UPDATE dispatch_jobs SET answer='ready'")

    def test_priority_and_pause_override_queue_order_without_changing_plan(self):
        with ledger.session(self.db) as db:
            for task in ("release", "one", "two"):
                queue.submit(db, task, 1, task, None, "brief")
            operations.control(db, queue.job(db, "release"), "pause")
            operations.control(db, queue.job(db, "two"), "priority", 0)
            self.assertEqual(self.take(db)["attempt"], "two")
            self.assertEqual(db.tasks()["two"]["priority"], 2)
            with self.assertRaises(ledger.Conflict):
                operations.control(db, queue.job(db, "two"), "pause")
            self.assertEqual(operations.describe(db, "one")["skips"], 1)
            self.assertEqual(operations.describe(db, "release")["skips"], 0)
            self.assertEqual(operations.describe(db, "two")["operations"][0]["kind"], "review")

    def test_fifo_honors_pause_and_rejects_check_minima(self):
        with ledger.session(self.db) as db:
            self.edit(db)
            with self.assertRaises(ledger.Conflict):
                queue.take(db, "worker", 25, 1024, 2, True)
            operations.control(db, queue.job(db, "r"), "pause")
            self.assertIsNone(queue.take(db, "worker", 25, 1024, 2, True))
            queue.request(db, "r")
            self.assertEqual(queue.job(db, "r")["state"], "cancelled")

    def test_unknown_capacity_and_host_margin(self):
        with ledger.session(self.db) as db:
            queue.submit(db, "one", 1, "r", None, "brief")
            self.assertIsNone(self.take(db, {}))
            self.assertEqual(operations.describe(db, "r")["decision"]["decision"], "inspect")
            self.sample["memory_mib"]["available"] = 1100
            self.assertIsNone(self.take(db))
            self.args.reserve_mib = 512
            self.assertEqual(self.take(db)["memory_mib"], 588)

    def test_waiting_restart_is_explicit_and_needs_permission(self):
        with ledger.session(self.db) as db:
            self.saved(db)
            with self.assertRaises(ledger.Conflict):
                queue.reserve(db, "other")
            queue.reserve(db, "worker", adaptive=True)
            self.args.allow_edits = False
            self.assertIsNone(self.take(db))
            self.args.allow_edits = True
            self.sample["memory_mib"]["available"] = 2500
            self.assertIsNone(self.take(db))
            self.assertEqual(operations.describe(db, "r")["decision"]["kind"], "build-test")
            self.sample["memory_mib"]["available"] = 3500
            self.assertTrue(self.take(db)["checks_only"])
            self.assertEqual(queue.show(db, "r")["limits"]["memory_mib"], 2048)
            with self.assertRaises(ledger.Conflict):
                queue.request(db, "r")

    def test_retry_rechecks_current_affinity_and_host_memory(self):
        with ledger.session(self.db) as db:
            self.saved(db)
            self.take(db)
            queue.uncertain(db, "r", "checks/error")
            item = queue.show(db, "r")
        op = item["schedule"]["operations"][-1]
        with patch.object(operations, "snapshot", return_value=self.sample):
            self.assertEqual(operations.retry_budget(self.args, self.repo, item, op)["decision"], "start")
            with patch.object(os, "sched_getaffinity", return_value={0, 1}):
                with self.assertRaises(ledger.Conflict):
                    operations.retry_budget(self.args, self.repo, item, op)
            self.sample["memory_mib"]["available"] = 1600
            with self.assertRaises(ledger.Conflict):
                operations.retry_budget(self.args, self.repo, item, op)

    def test_waiting_cancellation_retains_snapshot_and_releases_assignment(self):
        with ledger.session(self.db) as db:
            self.saved(db)
            self.assertEqual(queue.request(db, "r")["state"], "cancelled")
            self.assertEqual(db.edit("r")["snapshot"], "b" * 40)
            self.assertTrue(db.current("r")["stopped"])
            self.assertIsNone(self.take(db))
            queue.reserve(db, "another")

    def test_measure_only_allowed_cpus(self):
        with patch.object(resources, "psutil") as sensors, patch.object(os, "sched_getaffinity", return_value={1}):
            sensors.cpu_percent.return_value = [0, 99, 0]
            self.assertEqual(resources.cpu_samples(0.1, affinity=True), [99] * 3)
            sensors.cpu_percent.return_value = [0]
            self.assertIsNone(resources.cpu_samples(0.1, affinity=True))

    def test_launch_and_guest_allowlist(self):
        with patch.object(background, "_path", side_effect=lambda path, **kw: str(path)):
            argv = background._arguments("db", "codex", "repo", 50, 2048, 60, 30, "a" * 32, jobs=2,
                                         adaptive=True, usage=True, reserve_mib=768, check_jobs=1)
        self.assertIn("--usage", argv)
        self.assertIn("--adaptive", argv)
        self.assertEqual(argv[argv.index("--reserve-mib") + 1], "768")
        self.assertEqual(argv[argv.index("--check-jobs") + 1], "1")
        self.assertEqual(mac_guest._validate(
            ["--db", "/lab/db", "serve", "--cwd", "/project", "--codex", "/bin/codex",
             "--adaptive", "--check-jobs", "1", "--usage", "--reserve-mib", "512"], False, True), "serve")
        self.assertEqual(mac_guest._validate(
            ["--db", "/lab/db", "priority", "--attempt", "r", "--level", "0"], False, False), "priority")
