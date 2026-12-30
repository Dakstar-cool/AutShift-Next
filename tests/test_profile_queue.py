# SPDX-License-Identifier: Apache-2.0
"""Exercise profiled queue admission with SQLite and synthetic account windows."""

import os
from pathlib import Path
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch


SCRIPTS = Path(__file__).resolve().parents[1] / "skills/autshift/scripts"
with patch.object(sys, "path", [str(SCRIPTS), *sys.path]):
    import dispatch_queue as queue
    import dispatcher
    import edit_jobs
    import ledger
    import operations
    import shift_budget


class ProfileQueueTests(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch.object(sys, "path", [str(SCRIPTS), *sys.path]))
        self.enterContext(patch.object(os, "sched_getaffinity", return_value=set(range(8)), create=True))
        root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        repo = root / "repo"
        repo.mkdir()
        self.args = SimpleNamespace(db=root / "queue.db", cwd=repo, profile="autonomous",
                                    jobs=None, check_jobs=1, allow_edits=True, cpu_percent=None,
                                    memory_mib=3072, reserve_mib=None, codex_reserve_percent=None)
        shift_budget.configure(self.args)
        self.args._budget = shift_budget.Budget(self.args, None)
        tasks = [dict(id=task, priority=2, resources={"memory_mib": 512}, depends_on=[],
                      required=["proof"]) for task in ("review", "saved", "edit")]
        with ledger.session(self.args.db, initialize=True) as db:
            db.apply(dict(v=1, plan=1, goal="review", tasks=tasks))
            dispatcher.prepare_queue(db, self.args)
            queue.reserve(db, "worker", adaptive=True)
            queue.begin(db, "worker")

    def account(self, remaining):
        reply = {"rateLimits": {"primary": {"usedPercent": 100 - remaining}}}
        client = SimpleNamespace(_rpc=lambda *a, **kw: reply)
        self.assertTrue(self.args._budget.after_turn(client, {"status": "completed"}))

    def take(self, db):
        readings = dict(time_utc=operations.stamp(), logical_cpus=8,
                        cpu_busy_percent_samples=[0, 0, 0],
                        memory_mib={"available": 12000, "total": 16000})
        return queue.take(db, "worker", 20, 1024, self.args.jobs, True,
                          adaptive=self.args, readings=readings)

    def edit(self, db, task):
        args = SimpleNamespace(task=task, plan=1, attempt=task, model=None, db=self.args.db,
                               allow_file=["src.py"], test=["ctest"])
        edit_jobs.submit(db, args, "brief", "a" * 40)

    def saved(self, db):
        self.account(80)
        self.edit(db, "saved")
        self.assertEqual(self.take(db)["attempt"], "saved")
        queue.opened(db, "saved", "first", {"cpu_percent": 60, "memory_mib": 3072}, "model")
        queue.bind(db, "saved", "first", "turn")
        operations.finish(db, "saved", "completed")
        db.db.execute("UPDATE edits SET stage='waiting',snapshot=? WHERE attempt='saved'", ("b" * 40,))
        db.db.execute("UPDATE dispatch_jobs SET answer='ready' WHERE attempt='saved'")

    def assert_deferred(self, db, key, reason):
        self.assertEqual(queue.job(db, key)["state"], "queued")
        schedule = operations.describe(db, key)
        self.assertEqual(schedule["decision"]["reasons"], [reason])
        self.assertEqual(schedule["operations"], [])
        self.assertEqual(schedule["skips"], 0)

    def test_contended_shared_budget_frees_single_slot_for_local_tests(self):
        with ledger.session(self.args.db) as db:
            self.saved(db)
            self.args.jobs = 1
            self.args._budget.pool = SimpleNamespace(acquire=lambda *a, **k: "shared_busy")
            queue.submit(db, "review", 1, "review", None, "brief")
            self.assertTrue(self.take(db)["checks_only"])
            self.assert_deferred(db, "review", "shared_busy")

    def test_wait_for_reset_cannot_park_local_checks_under_memory_pressure(self):
        import shift_control
        import time
        with ledger.session(self.args.db) as db:
            self.saved(db)
            queue.submit(db, "review", 1, "review", None, "brief")
            self.args.memory_mib = 256
            data = {"rateLimits": {"primary": {"usedPercent": 95, "resetsAt": int(time.time()) + 360}}}
            client = SimpleNamespace(_rpc=lambda *a, **k: data)
            self.args._budget.after_turn(client, {"status": "completed"})
            self.assertIsNone(self.take(db))
            reset = shift_control.ResetWait(600)
            reset.defer(db, self.args._budget)
            self.assertIsNone(reset.until)
            self.args.memory_mib = 3072
            self.assertTrue(self.take(db)["checks_only"])

    def test_account_reserve_blocks_new_turns_but_allows_saved_build_tests(self):
        with ledger.session(self.args.db) as db:
            self.saved(db)
            queue.submit(db, "review", 1, "review", None, "brief")
            self.edit(db, "edit")
            self.account(30)
            check = self.take(db)
            self.assertTrue(check["checks_only"])
            self.assertEqual(check["edit"]["snapshot"], "b" * 40)
            self.assertEqual(db.edit("saved")["stage"], "checking")
            self.assertIsNone(self.take(db))
            for key in ("review", "edit"):
                self.assert_deferred(db, key, "codex_reserve")

    def test_serial_gate_shares_slots_with_checks_but_never_two_chats(self):
        with ledger.session(self.args.db) as db:
            self.saved(db)
            queue.submit(db, "review", 1, "review", None, "brief")
            self.edit(db, "edit")
            self.account(35)
            review = self.take(db)
            self.assertEqual(review["attempt"], "review")
            # A reserved turn counts even before opening the chat.
            check = self.take(db)
            self.assertTrue(check["checks_only"])
            self.assertEqual(check["attempt"], "saved")
            queue.opened(db, "review", "second", {"cpu_percent": review["cpu_percent"],
                                                  "memory_mib": review["memory_mib"]}, "model")
            queue.bind(db, "review", "second", "turn")
            self.assertIsNone(self.take(db))
            self.assertEqual(operations.describe(db, "edit")["decision"]["reasons"], ["codex_serial"])
            operations.finish(db, "review", "completed")
            queue.finish(db, "review", "second", "turn", "completed", "done")
            self.assertEqual(db.edit("saved")["stage"], "checking")
            self.assertEqual(self.take(db)["attempt"], "edit")

    def test_unmeasured_then_exhausted_account_keeps_original_assignment_until_recheck(self):
        with ledger.session(self.args.db) as db:
            queue.submit(db, "review", 1, "review", None, "same prompt")
            self.assertIsNone(self.take(db))
            self.assert_deferred(db, "review", "codex_unmeasured")
            self.account(0)
            self.assertIsNone(self.take(db))
            self.assert_deferred(db, "review", "codex_denied")
        with ledger.session(self.args.db) as db:
            self.assertTrue(queue.outstanding(db))
            self.account(75)
            review = self.take(db)
            self.assertEqual((review["attempt"], review["prompt"]), ("review", "same prompt"))
            self.assertEqual(len(operations.describe(db, "review")["operations"]), 1)
