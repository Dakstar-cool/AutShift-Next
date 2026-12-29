# SPDX-License-Identifier: Apache-2.0
"""Finite batches, phase selection and lightweight control polling."""

from contextlib import contextmanager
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
    import ledger
    import mac_guest
    import operations
    import worktrees


class BatchTests(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch.object(sys, "path", [str(SCRIPTS), *sys.path]))
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.source = self.root / "source"
        self.source.mkdir()
        self.db = self.root / "batch.db"
        self.prompt = self.root / "brief.txt"
        self.prompt.write_text("Task", encoding="utf-8")
        self.cwd = ["--cwd", str(self.source)]
        self.worker = [*self.cwd, "--codex", str(self.root / "unused"), "--idle", "1",
                       *(["--portable"] if os.name == "posix" else [])]
        with ledger.session(self.db, initialize=True) as store:
            store.apply(dict(v=1, plan=1, goal="value", tasks=[
                dict(id="value", priority=1, resources={"memory_mib": 512},
                     required=["check"], depends_on=[])]))

    def args(self, *args):
        with patch.object(sys, "argv", ["dispatcher.py", "--db", str(self.db), *args]):
            return dispatcher.cli()

    def submit(self, *args):
        with patch.object(worktrees, "base", return_value="a" * 40):
            return dispatcher.run(self.args(
                "submit-edit", *self.cwd, "--plan", "1", "--task", "value", "--attempt", "edit",
                "--prompt-file", str(self.prompt), "--allow-file", "src.py",
                "--check", "tests/test_file.py", *args))

    def test_explicit_repair_phase_is_not_permission_to_retry(self):
        self.assertEqual(self.submit("--phase", "repair")["phase"], "repair")
        detail = dispatcher.run(self.args("result", "--attempt", "edit"))
        self.assertEqual(detail["edit"]["phase"], "repair")
        self.assertNotIn("repair", detail)
        self.assertEqual(dispatcher.run(self.args("status"))["jobs"][0]["phase"], "repair")
        queued, = dispatcher.run(self.args("forecast"))["queued"]
        self.assertEqual(queued["phase"], "repair")
        self.assertIsNone(queued["forecast"]["estimate_seconds"])

    def test_development_default_and_guest_options(self):
        self.assertEqual(self.submit("--max-repairs", "1")["phase"], "development")
        detail = dispatcher.run(self.args("result", "--attempt", "edit"))
        self.assertEqual(detail["edit"]["phase"], "development")
        self.assertEqual(detail["repair"]["generation"], 0)
        prefix = ["--db", "/tmp/file"]
        opts = ["--cwd", "/project", "--codex", "/bin/codex", "--cgroup-root", "/cg", "--drain"]
        for action in ("start", "serve"):
            self.assertEqual(mac_guest._validate([*prefix, action, *opts], False, False), action)
        self.assertEqual(mac_guest._validate(
            [*prefix, "submit-edit", "--cwd", "/project", "--plan", "1", "--task", "fix",
             "--attempt", "edit", "--prompt-file", "/brief", "--allow-file", "src.py",
             "--check", "tests/test_file.py", "--phase", "repair"], False, False), "submit-edit")

    def test_empty_exits_without_idle_delay_or_resource_sampling(self):
        for options in ([], ["--adaptive", "--check-jobs", "1"]):
            args = self.args("serve", *self.worker, "--drain", *options)
            with (patch.object(dispatcher.time, "sleep", side_effect=AssertionError),
                  patch.object(operations, "snapshot", side_effect=AssertionError)):
                self.assertEqual(dispatcher.serve(args), {"state": "stopped", "exit_reason": "empty"})

    @contextmanager
    def clock(self):
        current = [0.0]

        def sleep(seconds):
            current[0] += seconds

        with patch.object(dispatcher, "time", SimpleNamespace(monotonic=lambda: current[0], sleep=sleep)):
            yield current

    def test_ordinary_service_still_waits_for_new_jobs(self):
        with self.clock() as now:
            self.assertEqual(dispatcher.serve(self.args("serve", *self.worker)), {"state": "stopped"})
        self.assertEqual(now[0], 1)

    def test_paused_or_resource_limited_queue_is_not_empty(self):
        self.submit()
        dispatcher.run(self.args("pause", "--attempt", "edit"))
        with self.clock() as now:
            outcome = dispatcher.serve(self.args("serve", *self.worker, "--allow-edits", "--drain"))
        self.assertEqual((now[0], outcome["exit_reason"]), (1, "idle"))
        dispatcher.run(self.args("resume", "--attempt", "edit"))
        sample = dict(time_utc=operations.stamp(), logical_cpus=4, cpu_busy_percent_samples=[0] * 3,
                      memory_mib={"available": 10, "total": 4096})
        with self.clock() as now, patch.object(operations, "snapshot", return_value=sample):
            outcome = dispatcher.serve(self.args(
                "serve", *self.worker, "--allow-edits", "--adaptive", "--check-jobs", "1", "--drain"))
        self.assertEqual((now[0], outcome["exit_reason"]), (1, "idle"))
        job, = dispatcher.run(self.args("status"))["jobs"]
        self.assertEqual(job["state"], "queued")
        self.assertIn("insufficient_memory_mib", job["decision"]["reasons"])

    def test_background_acknowledgement_of_a_fast_exit_requires_receipt(self):
        args = self.args("start", *self.worker, "--drain")
        exited = SimpleNamespace(poll=lambda: 0, returncode=0)

        def finish(*argv, **kw):
            self.assertTrue(kw["drain"])
            dispatcher.serve(self.args("serve", *self.worker, "--drain", "--token", argv[7]))
            return exited

        with patch.object(background, "launch", side_effect=finish):
            self.assertEqual(dispatcher.launch(args), {"state": "stopped", "exit_reason": "empty"})
        # The previous launch's receipt must not confirm this one.
        with patch.object(background, "launch", return_value=exited), self.assertRaises(RuntimeError):
            dispatcher.launch(args)

    def test_drain_reaches_worker_arguments(self):
        args = ("db", "codex", "work", 25, 1024, 30, 60, "c" * 32)
        with patch.object(background, "_path", side_effect=lambda value, **kw: value):
            self.assertNotIn("--drain", background._arguments(*args))
            self.assertEqual(background._arguments(*args, drain=True).count("--drain"), 1)
            with self.assertRaises(ValueError):
                background._arguments(*args, drain=1)

    def test_poll_reuses_one_connection_and_does_not_block_control_writes(self):
        with ledger.session(self.db) as store:
            queue.setup(store, self.source)
            queue.submit(store, "value", 1, "a", None, "review", model="test")
            queue.reserve(store, "host")
            queue.take(store, "host", 25, 512)
            queue.opened(store, "a", "thread", {}, "test")
            queue.bind(store, "a", "thread", "turn")
        with patch.object(ledger, "session", wraps=ledger.session) as session:
            with queue.control_reader(self.db, "a") as poll:
                for _ in range(50):
                    self.assertIsNone(poll())
                self.assertEqual(session.call_count, 1)
                with ledger.session(self.db) as store:
                    queue.request(store, "a", "focus")
                self.assertEqual(poll(), {"steer": "focus"})
                self.assertIsNone(poll())
                queue.acknowledge(self.db, "a", "steer")
                with ledger.session(self.db) as store:
                    queue.request(store, "a")
                self.assertEqual(poll(), "interrupt")
                self.assertIsNone(poll())
