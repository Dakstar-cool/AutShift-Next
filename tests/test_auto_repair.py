# SPDX-License-Identifier: Apache-2.0
"""Only a recorded test failure can hand a fresh chat an approved snapshot."""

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
from unittest.mock import patch


SCRIPTS = Path(__file__).resolve().parents[1] / "skills/autshift/scripts"
with patch.object(sys, "path", [str(SCRIPTS), *sys.path]):
    import dispatcher
    import dispatch_queue as queue
    import edit_jobs
    import ledger
    import operations
    import repair
    import test_runner
    import worktrees


TEST = "tests/test_value.py"
TYPE_TEST = "tests/test_type.py"
SPEC = """import unittest
import value

class Behavior(unittest.TestCase):
    def test_value(self):
        self.assertEqual(value.N, 2, 'private test output')
"""
PORTABLE = ["--portable"] if os.name == "posix" else []


@unittest.skipUnless(shutil.which("git"), "requires Git")
class Repairs(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch.object(sys, "path", [str(SCRIPTS), *sys.path]))
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.repo = self.root / "source"
        self.db = self.root / "queue.db"
        self.brief = self.root / "initial.txt"
        self.brief.write_bytes(b"Implement requested API.")
        self.hint = self.root / "hint.txt"
        self.hint.write_bytes(b"Preserve API and fix the numeric value.")
        (self.repo / "tests").mkdir(parents=True)
        (self.repo / TEST).write_text(SPEC, encoding="utf-8")
        (self.repo / TYPE_TEST).write_bytes(
            b"import value, unittest\nclass Test(unittest.TestCase):\n"
            b"    def test_type(self): self.assertIs(type(value.N), int)\n")
        (self.repo / "value.py").write_bytes(b"N = 0\n")
        env = {k: v for k, v in os.environ.items() if not k.upper().startswith("GIT_")}
        env.update(GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL=os.devnull, GIT_ALLOW_PROTOCOL="")
        for argv in (["init", "-q", "-b", "main"], ["add", "."], ["commit", "-qm", "base"]):
            subprocess.run(["git", "-c", "core.hooksPath=" + os.devnull, "-c", "user.name=Test",
                            "-c", "user.email=test@example.invalid", *argv], cwd=self.repo, env=env,
                           capture_output=True, check=True, timeout=20)
        self.base = worktrees.base(self.repo)
        with ledger.session(self.db, initialize=True) as store:
            store.apply(dict(v=1, plan=1, goal="value", tasks=[
                dict(id="value", priority=2, resources={"memory_mib": 512},
                     required=["check"], depends_on=[])]))

    def parse(self, *args):
        with patch.object(sys, "argv", ["dispatcher.py", "--db", str(self.db), *args]):
            return dispatcher.cli()

    def submit(self, *options):
        return dispatcher.run(self.parse(
            "submit-edit", "--task", "value", "--attempt", "first", "--model", "test",
            "--plan", "1", "--cwd", str(self.repo), "--allow-file", "value.py",
            "--prompt-file", str(self.brief), "--check", TEST, *options))

    def result(self, key="first"):
        return dispatcher.run(self.parse("result", "--attempt", key))

    def run_workers(self, values, adaptive=True):
        turns = []
        self.efforts = []

        @contextmanager
        def worker(args):
            index = len(turns)
            proc = SimpleNamespace(limits=dict(cpu_percent=args.cpu_percent, memory_mib=args.memory_mib),
                                   stdin=SimpleNamespace(close=lambda: None), wait=lambda timeout: 0)

            def start(thread, prompt, *, effort=None):
                self.efforts.append(effort)
                src = args.cwd / "value.py"
                turns.append((args.cwd, prompt, src.read_text()))
                src.write_bytes(f"N = {values[index]}\n".encode())
                return "turn-" + str(index)

            yield proc, SimpleNamespace(catalog_model=lambda m: m, start=start,
                                        catalog_effort=lambda m, *, preferred: (m, preferred),
                                        open=lambda *a, **kw: "thread-" + str(index),
                                        wait=lambda *a: {"status": "completed", "text": "edited"})

        args = self.parse("serve", "--cwd", str(self.repo), "--codex", str(self.root / "unused"),
                          "--allow-edits", "--idle", "1", "--timeout", "45", *PORTABLE,
                          *(["--adaptive", "--check-jobs", "1"] if adaptive else []))
        dispatcher.check_limits(args)
        with patch.object(dispatcher, "worker", worker), patch.object(
                operations, "snapshot", side_effect=lambda *a: dict(
                    time_utc=operations.stamp(), logical_cpus=os.cpu_count() or 1,
                    cpu_busy_percent_samples=[0, 0, 0], memory_mib={"available": 7000, "total": 8192})):
            dispatcher.serve(args)
        self.assertEqual(len(values), len(turns))
        return turns

    def test_real_failure_new_checkout_full_retest_and_integration(self):
        self.submit("--max-repairs", "1", "--repair-file", str(self.hint), "--check-memory-mib", "1024",
                    "--check", TYPE_TEST, "--test-jobs", "2", "--effort", "auto")
        dispatcher.run(self.parse("priority", "--attempt", "first", "--level", "3"))
        with patch.object(test_runner, "run", wraps=test_runner.run) as checks:
            first, second = self.run_workers([1, 2])
        self.assertEqual(self.efforts, ["low", "medium"])
        self.assertEqual([call.kwargs.get("test_jobs") for call in checks.call_args_list], [2, 2])
        self.assertNotEqual(first[0], second[0])
        self.assertEqual(first[2], "N = 0\n")
        self.assertEqual(second[2], "N = 1\n")
        self.assertEqual((first[0] / "value.py").read_text(), "N = 1\n")
        self.assertIn(self.hint.read_text(), second[1])
        for private in ("private test output", self.brief.read_text()):
            self.assertNotIn(private, second[1])
        old = self.result()
        self.assertEqual(old["edit"]["checks"]["failed_check"], TEST)
        self.assertEqual(old["edit"]["error"], "test_failed")
        self.assertEqual(old["repair"]["reason"], "superseded")
        key = old["repair"]["latest"]
        latest = self.result(key)
        for item, level in zip((old, latest), self.efforts, strict=True):
            execution = item["execution"]
            self.assertEqual((execution["effort"], execution["test_jobs"]), ("auto", 2))
            self.assertEqual(execution["effort_decision"]["selected"], level)
            self.assertEqual(item["edit"]["checks"]["count"], 2)
        self.assertIn("repair", latest["execution"]["effort_decision"]["signals"])
        self.assertEqual(latest["edit"]["stage"], "passed")
        self.assertEqual(latest["repair"]["reason"], "passed")
        self.assertEqual(latest["repair"]["attempts"], ["first", key])
        self.assertNotEqual(latest["thread"], old["thread"])
        self.assertEqual(latest["schedule"]["priority"], 3)
        self.assertEqual(latest["schedule"]["check_memory"], 1024)
        edit, test = latest["schedule"]["operations"]
        self.assertEqual(old["schedule"]["operations"][0]["phase"], "development")
        self.assertEqual((edit["kind"], edit["phase"], edit["forecast"]["phase"]),
                         ("edit", "repair", "repair"))
        self.assertEqual(edit["forecast"]["samples"], 0)
        self.assertIsNone(edit["forecast"]["estimate_seconds"])
        self.assertIsNone(test["forecast"]["phase"])
        self.assertEqual(test["forecast"]["basis"], "cold_start")
        with ledger.session(self.db, readonly=True) as store:
            self.assertFalse(store.db.execute("SELECT 1 FROM edit_repairs WHERE brief IS NOT NULL").fetchone())
        report = dispatcher.run(self.parse("forecast"))
        self.assertEqual(report["scored"], 0)
        self.assertEqual({g["phase"] for g in report["groups"] if g["kind"] == "edit"},
                         {"development", "repair"})
        result = dispatcher.run(self.parse("integrate", "--attempt", key, "--branch", "fix", *PORTABLE))
        self.assertEqual(result["stage"], "integrated")
        self.assertEqual(worktrees.base(self.repo), self.base)

    def test_fifo_repeating_snapshot_stops_before_new_checks(self):
        self.submit("--max-repairs", "3")
        _, second = self.run_workers([1, 1], adaptive=False)
        self.assertIn(self.brief.read_text(), second[1])
        last = self.result(self.result()["repair"]["latest"])
        self.assertEqual(last["edit"]["error"], "repeated_snapshot")
        self.assertEqual(last["repair"]["reason"], "ineligible")
        self.assertIsNone(last["edit"]["checks"])

    def test_reject_ambiguous_permissions_before_assignment(self):
        for options in (["--repair-file", str(self.hint)],
                        ["--max-repairs", "2", "--allow-file", TEST.upper()],
                        ["--test-jobs", "2", "--check", "go", "--effort", "auto"],
                        ["--max-repairs", "1", "--check", "go"]):
            with self.subTest(options=options), self.assertRaises(ValueError):
                self.submit(*options)
        self.submit()
        with ledger.session(self.db) as store:
            self.finish(store, "first")
            self.assertIsNone(repair.describe(store, "first"))
            self.assertTrue(queue.service(store)["shutdown"])

    def finish(self, store, key, *, error="test_failed", control=False, stop=False):
        queue.reserve(store, "worker")
        work = queue.take(store, "worker", 25, 2048, allow_edits=True)
        self.assertEqual(work["attempt"], key)
        thread = "thread-" + key
        queue.opened(store, key, thread, {}, "test")
        queue.bind(store, key, thread, "turn")
        if control:
            queue.request(store, key, "new direction")
        if stop:
            store.db.execute("UPDATE dispatcher SET shutdown=1")
        queue.finish(store, key, thread, "turn", "completed", "done")
        checks = dict(reason=error, passed=False, failed_check=TEST, count=1, skipped=0)
        edit_jobs.record(store, key, dict(stage="failed", checks=checks, error=error,
                                          snapshot="a" * 40, files=["value.py"]))
        return repair.describe(store, key)

    def test_limit_and_no_replay(self):
        self.submit("--max-repairs", "1")
        with ledger.session(self.db) as store:
            first = self.finish(store, "first")
            self.assertFalse(queue.service(store)["shutdown"])
            child = first["latest"]
            final = self.finish(store, child)
            self.assertEqual(final["attempts"], ["first", child])
            self.assertEqual(final["reason"], "limit_reached")
            self.assertTrue(queue.service(store)["shutdown"])
            self.assertFalse(repair.after_checks(store, "first", {"stage": "failed"}))
            queue.reserve(store, "again")
            self.assertIsNone(queue.take(store, "again", 25, 2048, allow_edits=True))

    def test_three_generations_are_atomic_and_queued_repair_can_be_vetoed(self):
        self.submit("--max-repairs", "3")
        with ledger.session(self.db) as store:
            keys = ["first"]
            for generation in range(3):
                old = self.finish(store, keys[-1])
                self.assertEqual(old["generation"], generation)
                self.assertEqual(old["reason"], "superseded")
                keys.append(old["latest"])
                self.assertEqual(repair.describe(store, keys[-1])["attempts"], keys)
            self.assertEqual(queue.request(store, keys[-1]), {"state": "cancelled"})
            self.assertEqual(repair.describe(store, keys[-1])["reason"], "cancelled")
            self.assertIsNone(queue.take(store, "worker", 25, 2048, allow_edits=True))
            self.assertFalse(store.db.execute("SELECT 1 FROM edit_repairs WHERE brief IS NOT NULL").fetchone())

    def test_failure_during_handoff_rolls_back_both_receipt_and_successor(self):
        self.submit("--max-repairs", "1")
        with self.assertRaisesRegex(RuntimeError, "simulated"), ledger.session(self.db) as store:
            log = store.log

            def stop_before_commit(event, *args, **kwargs):
                if event == "repair_queued":
                    raise RuntimeError("simulated failure")
                log(event, *args, **kwargs)

            with patch.object(store, "log", side_effect=stop_before_commit):
                self.finish(store, "first")
        with ledger.session(self.db) as store:
            self.assertEqual(queue.job(store, "first")["state"], "queued")
            self.assertEqual(repair.describe(store, "first")["attempts"], ["first"])
            self.assertEqual(store.db.execute("SELECT count(*) FROM dispatch_jobs").fetchone()[0], 1)

    def test_unexpected_success_never_requests_a_repair(self):
        (self.repo / TEST).write_text(
            "import unittest\nclass Case(unittest.TestCase):\n"
            "    @unittest.expectedFailure\n    def test_fixed(self): pass\n", encoding="utf-8")
        receipt = test_runner.run(self.repo, [TEST], 25, 512, 30, identify_failure=True)
        self.assertEqual(receipt["reason"], "test_error")
        self.assertNotIn("failed_check", receipt)

    def test_operator_control_timeout_and_ambiguity_stop_the_chain(self):
        self.submit("--max-repairs", "3")
        for options in (dict(control=True), dict(stop=True), dict(error="runner_error"),
                        dict(error="timeout"), dict(error="checkout_changed"), dict(error="test_error")):
            with self.subTest(options=options), ledger.session(self.db) as store:
                store.db.execute("SAVEPOINT single_case")
                state = self.finish(store, "first", **options)
                self.assertEqual(state["attempts"], ["first"])
                self.assertIn(state["reason"], ("operator_control", "ineligible"))
                self.assertTrue(queue.service(store)["shutdown"])
                store.db.execute("ROLLBACK TO single_case")
        with ledger.session(self.db) as store:
            queue.reserve(store, "worker")
            queue.take(store, "worker", 25, 2048, allow_edits=True)
            queue.uncertain(store, "first", "wait/TimeoutError")
            self.assertEqual(repair.describe(store, "first")["reason"], "uncertain")
            with self.assertRaises(ledger.Conflict):
                queue.reserve(store, "again")
            queue.recover(store, "first")
            self.assertEqual(repair.describe(store, "first")["latest"], "first")

    def test_restart_requires_original_constraints_and_shutdown_vetoes_start(self):
        self.submit("--max-repairs", "1")
        with ledger.session(self.db) as store:
            child = self.finish(store, "first")["latest"]
            store.db.execute("SAVEPOINT constraints")
            store.db.execute("""INSERT INTO dispatch_operations
                (attempt,kind,state,started,ended,cpu_percent,memory_mib,limit_mode,reserve_mib)
                VALUES('first','test','failed','a','b',25,1024,'linux_cgroup_v2',512)""")
            with self.assertRaises(ledger.Conflict):
                repair.sources(store, child, None, adaptive=True)
            with self.assertRaises(ledger.Conflict):
                repair.sources(store, child, Path("/group"), adaptive=False)
            self.assertEqual(repair.sources(store, child, Path("/group"), adaptive=True), ["a" * 40])
            store.db.execute("ROLLBACK TO constraints")
            queue.take(store, "worker", 25, 2048, allow_edits=True)
            store.db.execute("UPDATE dispatcher SET shutdown=1")
            self.assertFalse(queue.opened(store, child, "fresh", {}, "test"))
            self.assertEqual(repair.describe(store, child)["reason"], "cancelled")

    def test_earlier_pass_does_not_turn_tool_failure_into_an_assertion(self):
        with patch.object(test_runner, "_one", return_value=("passed", 5, 0)), patch.object(
                test_runner.build_profiles, "run", return_value=("test_failed", 0, 0)):
            receipt = test_runner.run(self.repo, [TEST, "pytest:value.py"], 25, 512, 10, identify_failure=True)
        self.assertEqual(receipt["count"], 5)
        self.assertNotIn("failed_check", receipt)


if __name__ == "__main__":
    unittest.main()
