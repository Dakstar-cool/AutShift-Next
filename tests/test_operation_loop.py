# SPDX-License-Identifier: Apache-2.0
"""Exercise adaptive scheduling with real checkouts, SQLite and unittest workers."""

from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
from threading import Barrier, Event
import time
from types import SimpleNamespace
import unittest
from unittest.mock import patch


SCRIPTS = Path(__file__).resolve().parents[1] / "skills/autshift/scripts"
with patch.object(sys, "path", [str(SCRIPTS), *sys.path]):
    import dispatcher
    import ledger
    import operations
    import worktrees


CHECK = """
from pathlib import Path
import time
import unittest
import {name}

class Changes(unittest.TestCase):
    def test_change_in_isolation(self):
        self.assertEqual({name}.VALUE, 1)
        root = Path({directory!r})
        lock = root / "checking"
        lock.touch(exist_ok=False)
        try:
            (root / "{name}.started").touch(exist_ok=False)
            deadline = time.monotonic() + 30
            while (root / "{name}.hold").exists():
                self.assertLess(time.monotonic(), deadline)
                time.sleep(0.02)
        finally:
            lock.unlink()
"""


@unittest.skipUnless(shutil.which("git"), "requires Git")
class OperationLoopTests(unittest.TestCase):
    def setUp(self):
        # Match dispatcher.py's import path for modules loaded inside the loop.
        self.enterContext(patch.object(sys, "path", [str(SCRIPTS), *sys.path]))
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve(strict=True)
        self.db = self.root / "queue.db"
        self.repo = self.root / "source"
        tests = self.repo / "tests"
        tests.mkdir(parents=True)
        tasks = []
        for key in ("first", "second"):
            (self.repo / f"{key}.py").write_bytes(b"VALUE = 0\n")
            (tests / f"test_{key}.py").write_text(
                CHECK.format(name=key, directory=str(self.root)), encoding="utf-8")
            tasks.append(dict(id=key, priority=2, resources={"memory_mib": 512},
                              required=["review"], depends_on=[]))
        self.git("init", "--quiet", "-b", "main")
        self.git("add", ".")
        self.git("commit", "-qm", "base")
        self.base = worktrees.base(self.repo)
        with ledger.session(self.db, initialize=True) as store:
            store.apply(dict(v=1, plan=1, goal="first", tasks=tasks))
        self.worktrees = {}
        self.args = self.parse(
            "serve", "--cwd", str(self.repo), "--codex", str(self.root / "unused-codex"),
            "--adaptive", "--allow-edits", "--jobs", "2", "--check-jobs", "1",
            "--cpu-percent", "25", "--memory-mib", "2048", "--timeout", "45", "--idle", "1",
            *(["--portable"] if os.name == "posix" else []))
        dispatcher.check_limits(self.args)

    def git(self, *args):
        env = {k: v for k, v in os.environ.items() if not k.upper().startswith("GIT_")}
        env.update(GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL=os.devnull, GIT_ALLOW_PROTOCOL="")
        subprocess.run(["git", "-c", "core.hooksPath=" + os.devnull, "-c", "user.name=Test",
                        "-c", "user.email=test@example.invalid", *args], cwd=self.repo, env=env,
                       capture_output=True, check=True, timeout=20)

    def parse(self, *args):
        with patch.object(sys, "argv", ["dispatcher.py", "--db", str(self.db), *args]):
            return dispatcher.cli()

    def submit(self, key):
        prompt = self.root / f"{key}.txt"
        prompt.write_text("Set the value to one.", encoding="utf-8")
        result = dispatcher.run(self.parse(
            "submit-edit", "--task", key, "--attempt", key, "--plan", "1", "--cwd", str(self.repo),
            "--allow-file", f"{key}.py", "--prompt-file", str(prompt),
            "--check", f"tests/test_{key}.py", "--check-memory-mib", "1024"))
        self.worktrees[Path(result["worktree"])] = key

    def result(self, key):
        return dispatcher.run(self.parse("result", "--attempt", key))

    def serve(self, available, during_edit=None):
        def readings(args, gpu):
            return dict(time_utc=operations.stamp(), logical_cpus=os.cpu_count() or 1,
                        cpu_busy_percent_samples=[0, 0, 0],
                        memory_mib={"available": available(), "total": 8192})

        @contextmanager
        def worker(args):
            key = self.worktrees[args.cwd]
            self.assertIsNotNone(during_edit, "a saved edit must never open another chat")
            proc = SimpleNamespace(limits=dict(cpu_percent=args.cpu_percent, memory_mib=args.memory_mib),
                                   stdin=SimpleNamespace(close=lambda: None), wait=lambda timeout: 0)

            def respond(thread, turn, timeout, control, ack):
                during_edit(key)
                (args.cwd / f"{key}.py").write_bytes(b"VALUE = 1\n")
                return {"status": "completed", "text": "edited " + key}

            yield proc, SimpleNamespace(catalog_model=lambda _: "test", wait=respond,
                                        open=lambda *a, **kw: "thread-" + key,
                                        start=lambda *a, **kw: "turn-" + key)

        with patch.object(operations, "snapshot", readings), patch.object(dispatcher, "worker", worker):
            self.assertEqual(dispatcher.serve(self.args)["state"], "stopped")

    def test_parallel_edits_wait_for_capacity_then_serialize_real_checks(self):
        self.submit("second")
        self.submit("first")
        pressure = Event()
        together = Barrier(2, action=pressure.set, timeout=40)
        self.serve(lambda: 1800 if pressure.is_set() else 2500, lambda key: together.wait())
        edits = [self.result(key) for key in ("first", "second")]
        for item in edits:
            self.assertEqual(item["edit"]["stage"], "waiting")
            self.assertIn("insufficient_memory_mib", item["schedule"]["decision"]["reasons"])
            self.assertFalse((self.root / (item["task"] + ".started")).exists())
        turns = [item["schedule"]["operations"][0] for item in edits]
        self.assertLess(turns[0]["id"], turns[1]["id"])
        self.assertGreater(turns[0]["memory_mib"], turns[1]["memory_mib"])
        self.assertEqual(sum(turn["memory_mib"] for turn in turns), 2500 - 1024)
        self.assertEqual(sum(turn["cpu_percent"] for turn in turns), 25)

        # Hold the first real child at a file gate while the dispatcher has a
        # free worker slot. The second check must remain queued by --check-jobs.
        hold = self.root / "first.hold"
        hold.touch()
        with ThreadPoolExecutor(max_workers=1) as pool:
            service = pool.submit(self.serve, lambda: 4096)
            try:
                deadline = time.monotonic() + 35
                while True:
                    if service.done():
                        service.result()
                        self.fail("service stopped before the first check ran")
                    second = self.result("second")
                    if ((self.root / "first.started").exists()
                            and "check_jobs" in second["schedule"]["decision"]["reasons"]):
                        break
                    self.assertLess(time.monotonic(), deadline)
                    time.sleep(0.05)
                self.assertEqual(second["edit"]["stage"], "waiting")
                self.assertFalse((self.root / "second.started").exists())
            finally:
                hold.unlink()
            service.result(timeout=45)

        for prior in edits:
            item = self.result(prior["task"])
            self.assertEqual(item["edit"]["snapshot"], prior["edit"]["snapshot"])
            self.assertEqual(item["edit"]["stage"], "passed", item)
            self.assertEqual(item["edit"]["checks"]["count"], 1)
            turn, check = item["schedule"]["operations"]
            self.assertEqual((turn["kind"], check["kind"]), ("edit", "test"))
            self.assertEqual((check["cpu_percent"], check["memory_mib"]), (25, 2048))
            self.assertGreater(check["memory_mib"], turn["memory_mib"])
        self.assertEqual(worktrees.base(self.repo), self.base)

    def test_pause_during_turn_then_resume_saved_snapshot_without_new_chat(self):
        self.submit("first")
        pause = self.parse("pause", "--attempt", "first")
        self.serve(lambda: 4096, lambda key: self.assertTrue(dispatcher.run(pause)["paused"]))
        held = self.result("first")
        self.assertEqual((held["state"], held["edit"]["stage"]), ("running", "waiting"))
        self.assertEqual(held["answer"], "edited first")
        self.assertTrue(held["edit"]["snapshot"])
        self.assertEqual(held["schedule"]["decision"]["reasons"], ["paused"])
        self.assertFalse(dispatcher.run(self.parse("status"))["recovery_needed"])
        self.assertFalse((self.root / "first.started").exists())
        self.assertFalse(dispatcher.run(self.parse("resume", "--attempt", "first"))["paused"])
        self.serve(lambda: 4096)
        done = self.result("first")
        self.assertEqual((done["state"], done["edit"]["stage"]), ("completed", "passed"))
        self.assertTrue((self.root / "first.started").is_file())
        self.assertEqual(done["edit"]["snapshot"], held["edit"]["snapshot"])
        for field in ("answer", "thread", "turn"):
            self.assertEqual(done[field], held[field])
        self.assertEqual([o["kind"] for o in done["schedule"]["operations"]], ["edit", "test"])
        with ledger.session(self.db, readonly=True) as store:
            self.assertEqual(store.current("first")["state"], "review")
            self.assertEqual(sum(e["action"] == "start" for e in store.history(0, 100)["events"]), 1)

    def test_ignored_input_added_during_pause_blocks_checks(self):
        self.submit("first")
        self.serve(lambda: 4096, lambda key: dispatcher.run(self.parse("pause", "--attempt", key)))
        held = self.result("first")
        target = Path(held["edit"]["worktree"])
        (self.repo / ".git/info/exclude").write_text("extra.py\n", encoding="utf-8")
        (target / "extra.py").write_text("VALUE = 1\n", encoding="utf-8")
        self.assertEqual(worktrees.base(target), held["edit"]["snapshot"])
        dispatcher.run(self.parse("resume", "--attempt", "first"))
        self.serve(lambda: 4096)
        done = self.result("first")
        self.assertEqual(done["edit"]["error"], "checkout_changed")
        self.assertFalse((self.root / "first.started").exists())
