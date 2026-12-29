# SPDX-License-Identifier: Apache-2.0
"""Single-coordinator boundaries with a real ledger and a scripted App Server."""

from contextlib import contextmanager
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

SCRIPTS = Path(__file__).resolve().parents[1] / "skills/autshift/scripts"
with patch.object(sys, "path", [str(SCRIPTS), *sys.path]):
    import dispatcher
    import dispatch_queue as queue
    import edit_cycle as cycle
    import integration
    import ledger
    import worktrees


class CycleTests(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch.object(sys, "path", [str(SCRIPTS), *sys.path]))
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.repo = self.root / "source"
        self.repo.mkdir()
        (self.repo / "value.py").write_bytes(b"N = 0\n")
        self.db = self.root / "queue.db"
        self.plan = self.root / "plan.json"
        self.plan.write_text(json.dumps(dict(v=1, plan=3, goal="one", tasks=[
            dict(id=k, priority=1, required=["test"], resources={}, depends_on=[]) for k in ("one", "two")])),
            encoding="utf-8")
        brief = self.root / "brief"
        brief.write_bytes(b"Set N to 2.")
        binary = self.root / ("codex.exe" if os.name == "nt" else "codex")
        binary.touch(mode=0o700)
        self.argv = ["--db", str(self.db), "--plan-file", str(self.plan), "--task", "one",
                     "--attempt", "edit", "--branch", "trial", "--cwd", str(self.repo),
                     "--codex", str(binary), "--prompt-file", str(brief), "--allow-edits",
                     "--allow-file", "value.py", "--check", "tests/test_value.py", "--compact",
                     "--context-lines", "value.py:1-1", *(["--portable"] if os.name == "posix" else [])]
        self.client = Mock()
        self.client.catalog_model.return_value = "test"
        self.client.open.return_value = "thread"
        self.client.start.return_value = "turn"
        self.client.wait.return_value = {"status": "completed", "text": "edited"}
        self.closed = False
        self.enterContext(patch.object(dispatcher, "worker", self.worker))

    @contextmanager
    def worker(self, args):
        self.assertNotEqual(args.cwd, self.repo)
        proc = SimpleNamespace(limits={}, stdin=Mock(), wait=Mock())
        try:
            yield proc, self.client
        finally:
            self.closed = True

    def fake_checkout(self):
        self.enterContext(patch.object(worktrees, "base", return_value="a" * 40))
        self.branch = self.enterContext(patch.object(worktrees, "branch_head", return_value=None))
        self.enterContext(patch.object(worktrees, "create"))
        check = self.enterContext(patch.object(dispatcher.edit_jobs, "check"))
        check.return_value = dict(stage="passed", snapshot="b" * 40, files=["value.py"],
                                  checks=dict(passed=True, reason="passed", count=1, skipped=0))
        return check

    def test_existing_ledger_or_ref_must_not_consume_a_turn(self):
        self.fake_checkout()
        self.branch.return_value = "c" * 40
        with self.assertRaisesRegex(ledger.Conflict, "branch"):
            cycle.run(cycle.cli(self.argv))
        self.assertFalse(self.db.exists())
        self.db.write_bytes(b"preserve")
        with self.assertRaisesRegex(ledger.Conflict, "ledger"):
            cycle.run(cycle.cli(self.argv))
        self.assertEqual(self.db.read_bytes(), b"preserve")
        self.client.start.assert_not_called()

    def test_preflight_validates_input_before_creating_a_ledger(self):
        self.fake_checkout()
        for key, bad in (("--task", "missing"), ("--db", str(self.repo / "inside.db")),
                         ("--allow-file", "../outside.py"), ("--check", "untrusted"),
                         ("--context-lines", "value.py:2-3")):
            args = self.argv.copy()
            args[args.index(key) + 1] = bad
            with self.subTest(key=key), self.assertRaises(ValueError):
                cycle.run(cycle.cli(args))
            self.assertFalse(self.db.exists())
        args = cycle.cli(self.argv)
        args.allow_edits = False
        with self.assertRaises(ValueError):
            cycle.run(args)
        self.client.start.assert_not_called()

    def test_cycle_cannot_edit_its_own_approved_check(self):
        self.fake_checkout()
        for name in ("tests/test_value.py", "Tests/TEST_VALUE.py"):
            with self.subTest(path=name), self.assertRaisesRegex(ValueError, "check input"):
                cycle.run(cycle.cli([*self.argv, "--allow-file", name]))
            self.assertFalse(self.db.exists())
        self.client.start.assert_not_called()

    def test_parallel_preflight_rejects_mixed_checks_and_undersized_budget_before_model(self):
        self.fake_checkout()
        for extra in (["--check", "go"], ["--check", "tests/test_type.py", "--cpu-percent", "1"]):
            with self.subTest(extra=extra), self.assertRaises(ValueError):
                cycle.run(cycle.cli([*self.argv, "--effort", "auto", "--test-jobs", "2", *extra]))
            self.assertFalse(self.db.exists())
        self.assertEqual(self.client.mock_calls, [])

    def test_invalid_budget_leaves_no_queued_attempt_or_prompt(self):
        self.fake_checkout()
        plan = json.loads(self.plan.read_text(encoding="utf-8"))
        for resources in ({"cpu": 2**30}, {"memory_mib": 1024}):
            plan["tasks"][0]["resources"] = resources
            self.plan.write_text(json.dumps(plan), encoding="utf-8")
            with self.subTest(resources=resources), self.assertRaisesRegex(ledger.Conflict, "caps"):
                cycle.run(cycle.cli([*self.argv, "--memory-mib", "512"]))
            self.assertFalse(self.db.exists())
        self.client.start.assert_not_called()

    def test_lost_start_response_stops_without_another_turn_or_branch(self):
        self.fake_checkout()
        self.client.start.side_effect = TimeoutError("private transport")
        with patch.object(integration, "integrate_locked") as publish:
            with self.assertRaisesRegex(RuntimeError, "start/TimeoutError"):
                cycle.run(cycle.cli(self.argv))
            with self.assertRaises(ledger.Conflict):
                cycle.run(cycle.cli(self.argv))
            publish.assert_not_called()
        self.client.start.assert_called_once()
        with ledger.session(self.db, readonly=True) as store:
            result = queue.show(store, "edit")
            self.assertEqual(result["state"], "uncertain")
            self.assertNotIn("private transport", str(result))

    def test_late_completed_turn_leaves_tested_snapshot_for_operator(self):
        self.fake_checkout()
        self.client.wait.return_value["timed_out"] = True
        with patch.object(integration, "integrate_locked", side_effect=AssertionError):
            reply = cycle.run(cycle.cli(self.argv))
        self.assertEqual(reply["service"]["exit_reason"], "shutdown")
        self.assertIsNone(reply["integration"])
        with ledger.session(self.db, readonly=True) as store:
            self.assertEqual(queue.service(store)["error"], "turn_timeout")

    def test_failure_does_not_integrate(self):
        check = self.fake_checkout()
        check.return_value = dict(stage="failed", error="test_failed", checks={"passed": False})
        with patch.object(integration, "integrate_locked", side_effect=AssertionError):
            reply = cycle.run(cycle.cli(self.argv))
        self.assertIsNone(reply["integration"])
        self.assertEqual(reply["result"]["edit"]["error"], "test_failed")

    def test_pending_control_prevents_automatic_publication(self):
        self.fake_checkout()

        def during_turn(*args):
            with ledger.session(self.db) as store:
                queue.request(store, "edit", "stop")
            return {"status": "completed", "text": "edited"}

        self.client.wait.side_effect = during_turn
        with patch.object(integration, "integrate_locked", side_effect=AssertionError):
            reply = cycle.run(cycle.cli(self.argv))
        self.assertEqual(reply["result"]["delivery"], "unconfirmed")
        self.assertIsNone(reply["integration"])

    def test_late_shutdown_is_rechecked_in_the_integration_transaction(self):
        self.fake_checkout()
        original = integration.integrate_locked

        def shutdown(args, repo):
            with ledger.session(args.db) as store:
                store.db.execute("UPDATE dispatcher SET shutdown=1")
            return original(args, repo)

        with (patch.object(integration, "integrate_locked", side_effect=shutdown),
              patch.object(worktrees, "integrate", side_effect=AssertionError),
              self.assertRaisesRegex(ledger.Conflict, "cycle stopped")):
            cycle.run(cycle.cli(self.argv))

    def test_replaced_assignment_before_dispatch_never_runs(self):
        self.fake_checkout()
        actual = dispatcher.serve_locked

        def replace(args):
            with ledger.session(args.db) as store:
                queue.request(store, "edit")
                queue.submit(store, "two", 3, "other", None, "foreign")
            return actual(args)

        with patch.object(dispatcher, "serve_locked", side_effect=replace), self.assertRaises(ledger.Conflict):
            cycle.run(cycle.cli(self.argv))
        self.client.start.assert_not_called()
        with ledger.session(self.db, readonly=True) as store:
            self.assertEqual(queue.job(store, "other")["state"], "queued")

    @unittest.skipUnless(shutil.which("git"), "requires Git")
    def test_real_clean_cycle_retests_under_one_lock(self):
        env = {k: v for k, v in os.environ.items() if not k.upper().startswith("GIT_")}
        env.update(GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL=os.devnull, GIT_ALLOW_PROTOCOL="")

        def git(*args):
            return subprocess.check_output(
                ["git", "-c", "core.hooksPath=" + os.devnull, "-c", "user.name=Tester",
                 "-c", "user.email=test@example.invalid", *args], cwd=self.repo, env=env, timeout=30,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0)).decode().strip()

        git("init", "-q", "-b", "main")
        tests = self.repo / "tests"
        tests.mkdir()
        (tests / "test_value.py").write_bytes(
            b"import value, unittest\nclass Test(unittest.TestCase):\n"
            b"    def test_result(self): self.assertEqual(value.N, 2)\n")
        (tests / "test_type.py").write_bytes(
            b"import value, unittest\nclass Test(unittest.TestCase):\n"
            b"    def test_type(self): self.assertIs(type(value.N), int)\n")
        git("add", ".")
        git("commit", "-qm", "base")
        base = git("rev-parse", "HEAD")

        def start(thread, text, *, effort):
            self.assertEqual(effort, "low")
            cwd = Path(self.client.open.call_args.args[0])
            self.assertIn("Set N to 2.", text)
            self.assertIn("N = 0", text)
            (cwd / "value.py").write_bytes(b"N = 2\n")
            return "turn"

        self.client.start.side_effect = start
        self.client.catalog_effort.return_value = ("test", "low")
        seen = []
        test = cycle.test_runner.run

        def observe(cwd, tests, *args, **kwargs):
            self.assertTrue(self.closed)
            with self.assertRaises(ledger.Conflict), queue.exclusive(self.db):
                self.fail()
            self.assertEqual(tests, ["tests/test_value.py", "tests/test_type.py"])
            self.assertEqual(kwargs.get("test_jobs"), 2)
            seen.append(cwd)
            return test(cwd, tests, *args, **kwargs)

        with patch.object(cycle.test_runner, "run", side_effect=observe):
            reply = cycle.run(cycle.cli([*self.argv, "--check", "tests/test_type.py",
                                         "--test-jobs", "2", "--effort", "auto"]))
        self.client.catalog_effort.assert_called_once_with(None, preferred="low")
        execution = reply["result"]["execution"]
        self.assertEqual((execution["effort"], execution["test_jobs"]), ("auto", 2))
        self.assertEqual(execution["effort_decision"]["selected"], "low")
        self.assertEqual(reply["result"]["edit"]["stage"], "passed")
        self.assertEqual(reply["integration"]["stage"], "integrated")
        for stage in (reply["result"]["edit"], reply["integration"]):
            self.assertEqual(stage["checks"]["count"], 2)
        self.assertEqual(len(seen), 2)
        self.assertEqual(len(set(seen)), 2)
        self.assertEqual(git("rev-parse", "HEAD"), base)
        self.assertEqual(git("status", "--porcelain"), "")
        self.assertEqual(git("show", "autshift/trial:value.py"), "N = 2")
        self.assertEqual(git("rev-parse", "autshift/trial^"), base)
        self.client.start.assert_called_once()
