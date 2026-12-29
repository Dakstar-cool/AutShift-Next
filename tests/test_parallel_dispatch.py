# SPDX-License-Identifier: Apache-2.0
"""Drive the dispatcher without a Codex account. All repositories are temporary."""

from contextlib import contextmanager
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
from threading import Barrier, Lock
from types import SimpleNamespace
import unittest
from unittest.mock import patch

SCRIPTS = Path(__file__).resolve().parents[1] / "skills/autshift/scripts"
with patch.object(sys, "path", [str(SCRIPTS), *sys.path]):
    import dispatcher as cli
    import dispatch_queue as queue
    import edit_jobs
    import integration
    import ledger
    import worktrees


BASE = "a" * 40


class DispatchCase(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.db = self.root / "shift.db"
        self.repo = self.root / "source"
        self.repo.mkdir()
        self.args = SimpleNamespace(action="serve", db=self.db, cwd=self.repo, token=None,
                                    cpu_percent=41, memory_mib=1025, timeout=30, idle=1,
                                    jobs=2, allow_edits=True)
        plan = {"v": 1, "plan": 1, "goal": "left", "tasks": [
            {"id": key, "priority": 1, "resources": {}, "required": ["review"], "depends_on": []}
            for key in ("left", "right", "after")]}
        with ledger.session(self.db, initialize=True) as store:
            store.apply(plan)
            queue.setup(store, self.repo)

    def submit(self, name, revision=BASE):
        args = SimpleNamespace(db=self.db, task=name, attempt=name, plan=1, model=None,
                               allow_file=[name + ".py"], test=["tests/test_" + name + ".py"])
        with ledger.session(self.db) as store:
            return edit_jobs.submit(store, args, name, revision)

    def merge(self, *attempts, branch="quality", extra=None):
        return SimpleNamespace(action="integrate", db=self.db, attempt=list(attempts), branch=branch,
                               test=extra or [], timeout=30, cpu_percent=40, memory_mib=1024)


class ParallelTests(DispatchCase):
    def test_edit_opt_in_migration_attempt_fencing_and_cancellation(self):
        with ledger.session(self.db) as store:
            self.assertEqual(store.db.execute("PRAGMA user_version").fetchone()[0], 2)
        self.submit("left")
        with ledger.session(self.db) as store:
            self.assertEqual(store.db.execute("PRAGMA user_version").fetchone()[0], 3)
            queue.reserve(store, "worker")
            queue.begin(store, "worker")
            with self.assertRaises(ledger.Conflict):
                queue.take(store, "worker", 25, 512)
            with self.assertRaises(ledger.Conflict):
                store.stop("left")
            self.assertEqual(queue.request(store, "left")["state"], "cancelled")
            self.assertEqual(store.edit("left")["stage"], "cancelled")

    def test_crashed_pair_recovered_individually_without_replay(self):
        for name in ("left", "right", "after"):
            self.submit(name)
        with ledger.session(self.db) as store:
            queue.reserve(store, "old")
            queue.begin(store, "old")
            for name in ("left", "right"):
                self.assertEqual(queue.take(store, "old", 20, 512, 2, True)["attempt"], name)
            self.assertIsNone(queue.take(store, "old", 20, 512, 2, True))
            queue.uncertain(store, "left", "start/TimeoutError")
            queue.recover(store, "left")
            with self.assertRaises(ledger.Conflict):
                queue.reserve(store, "new")
            queue.recover(store, "right")
            queue.reserve(store, "new")
            queue.begin(store, "new")
            self.assertEqual(queue.take(store, "new", 20, 512, 2, True)["attempt"], "after")

    def test_same_chat_cannot_be_scheduled_twice(self):
        with ledger.session(self.db) as store:
            edit_jobs.enable(store)
            queue.submit(store, "left", 1, "a", None, "read")
            queue.reserve(store, "host")
            queue.begin(store, "host")
            queue.take(store, "host", 10, 512)
            queue.opened(store, "a", "chat", {}, "model")
            queue.bind(store, "a", "chat", "one")
            queue.finish(store, "a", "chat", "one", "completed", "done")
            queue.submit(store, "right", 1, "b", None, "read", "a")
            with self.assertRaises(ledger.Conflict):
                queue.submit(store, "after", 1, "c", None, "read", "a")

    def test_scope_rejection_never_runs_tests_or_accepts_answer(self):
        self.submit("left")
        with ledger.session(self.db) as store:
            queue.reserve(store, "host")
            queue.begin(store, "host")
            work = queue.take(store, "host", 10, 512, 2, True)
            queue.opened(store, "left", "chat", {}, "model")
            queue.bind(store, "left", "chat", "turn")
        with patch.object(worktrees, "snapshot", side_effect=ValueError("private path")), \
                patch.object(edit_jobs.test_runner, "run") as test:
            outcome = edit_jobs.check(self.args, work, {"status": "completed"})
            test.assert_not_called()
        with ledger.session(self.db) as store:
            queue.finish(store, "left", "chat", "turn", "completed", "success")
            edit_jobs.record(store, "left", outcome)
            self.assertEqual(store.edit("left")["error"], "snapshot_rejected")
            with self.assertRaises(ledger.Conflict):
                store.accept("left", BASE, {}, {})
            with self.assertRaises(ledger.Conflict):
                queue.previous(store, "left")
            self.assertEqual(queue.take(store, "host", 10, 512, 2, True), "shutdown")

    def test_branch_recovery_reads_ref_and_never_reissues_publish(self):
        self.submit("left")
        with ledger.session(self.db) as store:
            store.db.execute("UPDATE edits SET stage='integrating',integration='quality'")
            store.db.execute(
                """INSERT INTO integrations(branch,revision,attempts,tests,worktree,stage,candidate,checks)
                   VALUES('quality',?,?,'[]','isolated','publishing',?,?)""",
                (BASE, json.dumps(["left"]), "b" * 40, '{"passed":true}'))
        args = self.merge("left")
        status = cli.run(SimpleNamespace(action="status", db=self.db))
        self.assertTrue(status["recovery_needed"])
        self.assertEqual(status["pending_integrations"], [{"branch": "quality", "stage": "publishing"}])
        with ledger.session(self.db) as store, self.assertRaises(ledger.Conflict):
            queue.reserve(store, "cannot-restart")
        args.action = "recover-integration"
        with patch.object(worktrees, "branch_head", return_value="b" * 40), \
                patch.object(worktrees, "publish") as publish:
            self.assertEqual(integration.run(args)["stage"], "integrated")
            self.assertEqual(integration.run(args)["stage"], "integrated")
            publish.assert_not_called()
        with ledger.session(self.db) as store, self.assertRaisesRegex(ledger.Conflict, "commit"):
            store.accept("left", BASE, {}, {})

    def test_interrupted_checks_retry_snapshot_without_another_turn(self):
        self.submit("left")
        with ledger.session(self.db) as store:
            queue.reserve(store, "host")
            queue.begin(store, "host")
            work = queue.take(store, "host", 20, 512, 2, True)
            queue.opened(store, "left", "chat", {"cpu_percent": 20, "memory_mib": 512}, "model")
            queue.bind(store, "left", "chat", "turn")
        snap = {"commit": "b" * 40, "files": ["left.py"]}
        with patch.object(worktrees, "snapshot", return_value=snap), \
                patch.object(edit_jobs.test_runner, "run", side_effect=KeyboardInterrupt):
            with self.assertRaises(KeyboardInterrupt):
                edit_jobs.check(self.args, work, {"status": "completed", "text": "finished"})
        with ledger.session(self.db) as store:
            queue.uncertain(store, "left", "checks/KeyboardInterrupt")
            self.assertEqual(queue.show(store, "left")["answer"], "finished")
            self.assertEqual(store.edit("left")["snapshot"], snap["commit"])
        args = SimpleNamespace(db=self.db, attempt="left", timeout=10)
        with patch.object(worktrees, "base", return_value=BASE), self.assertRaises(ledger.Conflict):
            edit_jobs.retry(args)
        with patch.object(worktrees, "base", side_effect=[snap["commit"], BASE] * 2), \
                patch.object(edit_jobs.test_runner, "run", return_value={"passed": True}) as run:
            self.assertEqual(edit_jobs.retry(args)["stage"], "passed")
            self.assertEqual(run.call_args.args[1:], (["tests/test_left.py"], 20, 512, 10))
        with ledger.session(self.db, readonly=True) as store:
            self.assertEqual(store.current("left")["state"], "review")
            self.assertEqual(len([e for e in store.history(0, 100)["events"]
                                  if e["action"] == "start"]), 1)
        with self.assertRaises(ledger.Conflict):
            edit_jobs.retry(args)

    def test_lock_excludes_integration_during_service(self):
        self.submit("left")
        with queue.exclusive(self.db), self.assertRaises(ledger.Conflict):
            integration.run(self.merge("left"))


@unittest.skipUnless(os.name == "nt" and shutil.which("git"), "requires Windows and Git")
class EndToEndTests(DispatchCase):
    def test_overlap_caps_joint_failure_and_success_with_real_tests_and_git(self):
        env = {k: v for k, v in os.environ.items() if not k.upper().startswith("GIT_")}
        env.update(GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL=os.devnull, GIT_ALLOW_PROTOCOL="")

        def git(*args):
            subprocess.run(["git", "-c", "core.hooksPath=" + os.devnull, "-c", "user.name=Test",
                            "-c", "user.email=test@example.invalid", *args], cwd=self.repo,
                           env=env, check=True, capture_output=True, timeout=20)

        git("init", "--quiet", "-b", "main")
        tests = self.repo / "tests"
        tests.mkdir()
        for name in ("left", "right"):
            (self.repo / f"{name}.py").write_bytes(b"VALUE = 0\n")
            (tests / f"test_{name}.py").write_text(
                f"import unittest, {name}\nclass Test(unittest.TestCase):\n"
                f"    def test_value(self): self.assertEqual({name}.VALUE, 1)\n", encoding="utf-8")
        (tests / "test_joint.py").write_text(
            "import unittest, left, right\nclass Joint(unittest.TestCase):\n"
            "    def test_joint(self): self.assertLess(left.VALUE + right.VALUE, 2)\n",
            encoding="utf-8")
        git("add", ".")
        git("commit", "-qm", "base")
        base = worktrees.base(self.repo)
        mapping = {Path(self.submit(key, base)["worktree"]): key for key in ("left", "right")}
        rendezvous = Barrier(2, timeout=40)
        observed = []
        guard = Lock()

        @contextmanager
        def local_worker(args):
            name = mapping[args.cwd]
            with guard:
                observed.append((args.cpu_percent, args.memory_mib))
            proc = SimpleNamespace(limits={}, stdin=SimpleNamespace(close=lambda: None),
                                   wait=lambda timeout: 0)

            def open_thread(cwd, thread, *, model, writable):
                self.assertEqual(Path(cwd), args.cwd)
                self.assertTrue(writable)
                self.assertIsNone(thread)
                return "thread-" + name

            def respond(thread, turn, timeout, control, ack):
                rendezvous.wait()
                (args.cwd / f"{name}.py").write_bytes(b"VALUE = 1\n")
                return {"status": "completed", "text": "ready"}

            yield proc, SimpleNamespace(open=open_thread, catalog_model=lambda _: "test",
                                        start=lambda *_: "turn-" + name, wait=respond)

        with patch.object(cli, "worker", local_worker):
            cli.serve(self.args)
        self.assertEqual(observed, [(20, 512), (20, 512)])
        self.assertEqual(worktrees.base(self.repo), base)
        with ledger.session(self.db, readonly=True) as store:
            for name in ("left", "right"):
                edit = queue.show(store, name)["edit"]
                self.assertEqual(edit["stage"], "passed", edit)
                self.assertEqual(edit["files"], [name + ".py"])
                self.assertEqual(edit["checks"]["count"], 1)
        failed = integration.run(self.merge("left", "right", branch="blocked",
                                            extra=["tests/test_joint.py"]))
        self.assertEqual((failed["stage"], failed["error"]), ("failed", "test_failed"))
        self.assertIsNone(worktrees.branch_head(self.repo, "blocked"))
        # Simulate the process disappearing after a successful ref creation.
        with patch.object(integration, "_reconcile", side_effect=KeyboardInterrupt):
            with self.assertRaises(KeyboardInterrupt):
                integration.run(self.merge("left", "right"))
        args = self.merge("left", "right")
        args.action = "recover-integration"
        result = integration.run(args)
        self.assertEqual(result["stage"], "integrated")
        self.assertEqual(result["checks"]["count"], 2)
        self.assertEqual(worktrees.branch_head(self.repo, "quality"), result["candidate"])
        self.assertEqual(worktrees.base(self.repo), base)
        with ledger.session(self.db, readonly=True) as store:
            self.assertEqual(store.current("left")["state"], "review")
            self.assertEqual(store.edit("right")["stage"], "integrated")
        with ledger.session(self.db) as store:
            with self.assertRaises(ledger.Conflict):
                store.accept("left", base, {}, {})
            identity = dict(task="left", plan=1, attempt="left", epoch=1, candidate=result["candidate"])
            report = dict(identity, v=1, checks=[{"criterion": "review", "evidence": "qa"}])
            record = dict(identity, id="qa", criterion="review", outcome="passed")
            verdict = store.accept("left", result["candidate"], report, {"v": 1, "records": [record]})
            self.assertEqual(verdict["status"], "verified")
        with self.assertRaises(ledger.Conflict):
            integration.run(self.merge("left", "right"))


if __name__ == "__main__":
    unittest.main()
