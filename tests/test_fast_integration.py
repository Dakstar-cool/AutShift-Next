# SPDX-License-Identifier: Apache-2.0
"""Use disposable Git worktrees and local unittest checks, without a model."""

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
    import dispatch_queue as queue
    import edit_jobs
    import integration
    import ledger
    import worktrees as wt


@unittest.skipUnless(shutil.which("git"), "requires Git")
class FastIntegrationTests(unittest.TestCase):
    def git(self, *args, cwd=None):
        result = subprocess.run(
            ["git", "-c", "core.hooksPath=" + os.devnull, "-c", "user.name=Tester",
             "-c", "user.email=tests@example.invalid", *args],
            cwd=cwd or self.repo, env=self.env, check=True, timeout=30,
            stdin=subprocess.DEVNULL, capture_output=True,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        return result.stdout.decode("utf-8").rstrip()

    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.repo, self.target = self.root / "source", self.root / "combined"
        self.env = {k: v for k, v in os.environ.items() if not k.upper().startswith("GIT_")}
        self.env.update(GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL=os.devnull,
                        GIT_ALLOW_PROTOCOL="", GIT_TERMINAL_PROMPT="0")
        self.repo.mkdir()
        self.git("init", "--quiet", "-b", "main")
        (self.repo / "program").write_bytes(b"old\n")
        (self.repo / "removed").write_bytes(b"old\n")
        tests = self.repo / "tests"
        tests.mkdir()
        (tests / "test_worker.py").write_text(
            "from pathlib import Path\nimport unittest\n"
            "class Worker(unittest.TestCase):\n"
            "    def test_result(self):\n"
            "        self.assertEqual(Path('program').read_bytes(), b'new\\n')\n"
            "        self.assertFalse(Path('removed').exists())\n"
            "        self.assertEqual(Path('new.bin').read_bytes(), bytes([0, 255]))\n",
            encoding="utf-8")
        (tests / "test_block.py").write_text(
            "import unittest\nclass Block(unittest.TestCase):\n"
            "    def test_block(self): self.fail('joint check')\n", encoding="utf-8")
        self.git("add", ".")
        self.git("commit", "-qm", "base")
        self.rev = self.git("rev-parse", "HEAD")

    def test_single_candidate_reuses_tree_but_retests_before_publishing(self):
        db = self.root / "queue.db"
        args = SimpleNamespace(db=db, plan=1, task="job", attempt="first", model=None,
                               allow_file=["program", "removed", "new.bin"], test=["tests/test_worker.py"])
        with ledger.session(db, initialize=True) as store:
            store.apply(dict(v=1, plan=1, goal="job", tasks=[
                dict(id="job", priority=1, required=["checks"], depends_on=[], resources={})]))
            queue.setup(store, self.repo)
            worker = Path(edit_jobs.submit(store, args, "change", self.rev)["worktree"])
            queue.reserve(store, "service")
            queue.begin(store, "service")
            queue.take(store, "service", 25, 512, allow_edits=True)
            queue.opened(store, "first", "thread", {}, "test")
            queue.bind(store, "first", "thread", "turn")
        self.git("worktree", "add", "-q", "--detach", str(worker), self.rev)
        (worker / "program").write_bytes(b"new\n")
        (worker / "removed").unlink()
        (worker / "new.bin").write_bytes(bytes([0, 255]))
        if os.name != "nt":
            (worker / "program").chmod(0o755)
        self.git("add", "-A", cwd=worker)
        self.git("update-index", "--chmod=+x", "program", cwd=worker)
        self.git("commit", "-qm", "worker snapshot", cwd=worker)
        saved = self.git("rev-parse", "HEAD", cwd=worker)
        checks = integration.test_runner.run(worker, args.test, 25, 512, 30)
        self.assertTrue(checks["passed"], checks)
        with ledger.session(db) as store:
            queue.finish(store, "first", "thread", "turn", "completed", "done")
            edit_jobs.record(store, "first", dict(stage="passed", snapshot=saved,
                                                  files=args.allow_file, checks=checks))
        # A dirty worker after the receipt must never become the test directory.
        (worker / "program").write_bytes(b"preserve")
        merge = SimpleNamespace(action="integrate", db=db, attempt=["first"], branch="blocked",
                                test=["tests/test_block.py"], timeout=30, cpu_percent=25, memory_mib=512)
        failed = integration.run(merge)
        self.assertEqual((failed["stage"], failed["error"]), ("failed", "test_failed"))
        self.assertIsNone(wt.branch_head(self.repo, merge.branch))
        merge.branch, merge.test = "verified", []
        with patch.object(wt, "_git", wraps=wt._git) as calls:
            result = integration.run(merge)
        self.assertEqual(result["stage"], "integrated", result)
        self.assertEqual(result["checks"]["count"], 1)
        candidate, combined = result["candidate"], Path(result["worktree"])
        self.assertNotEqual(candidate, saved)
        self.assertNotIn(combined, (worker, self.repo, Path(failed["worktree"])))
        self.assertEqual(wt.branch_head(self.repo, "verified"), candidate)
        self.assertEqual(self.git("show", "-s", "--format=%P%n%s", candidate),
                         self.rev + "\nAutShift integrated candidate")
        self.assertEqual(self.git("rev-parse", candidate + "^{tree}"), self.git("rev-parse", saved + "^{tree}"))
        self.assertTrue(self.git("ls-files", "-s", "program", cwd=combined).startswith("100755 "))
        self.assertEqual(self.git("rev-parse", "--abbrev-ref", "HEAD", cwd=combined), "HEAD")
        self.assertEqual(self.git("rev-parse", "HEAD", cwd=combined), candidate)
        self.assertEqual(self.git("symbolic-ref", "HEAD"), "refs/heads/main")
        self.assertEqual(self.git("rev-parse", "HEAD"), self.rev)
        self.assertEqual((worker / "program").read_bytes(), b"preserve")
        commands = [call.args[1] for call in calls.call_args_list]
        self.assertNotIn("cherry-pick", commands)
        self.assertNotIn("write-tree", commands)
        self.assertEqual(commands.count("commit-tree"), 1)

    def test_rejects_bad_parent_empty_unsafe_path_and_link_before_checkout(self):
        worker = self.root / "temporary"
        self.git("worktree", "add", "-q", "--detach", str(worker), self.rev)
        blob = self.git("rev-parse", "HEAD:program")
        invalid = [self.git("commit-tree", "HEAD^{tree}", "-p", self.rev, "-m", "empty")]
        for mode, obj, name in (("100644", blob, "new"), ("120000", blob, "link"),
                                ("160000", self.rev, "link"), ("100644", blob, ".gitmodules")):
            self.git("update-index", "--add", "--cacheinfo", f"{mode},{obj},{name}", cwd=worker)
            tree = self.git("write-tree", cwd=worker)
            parent = invalid[0] if name == "new" else self.rev
            invalid.append(self.git("commit-tree", tree, "-p", parent, "-m", "invalid"))
            self.git("update-index", "--force-remove", "--", name, cwd=worker)
        for commit in invalid:
            with self.subTest(commit=commit), self.assertRaises(ValueError):
                wt.integrate(self.repo, self.target, self.rev, [commit])
            self.assertFalse(self.target.exists())

    def test_rechecks_changed_source_after_checkout(self):
        worker = self.root / "worker"
        self.git("worktree", "add", "-q", "--detach", str(worker), self.rev)
        (worker / "program").write_bytes(b"changed")
        self.git("commit", "-qam", "worker", cwd=worker)
        saved = self.git("rev-parse", "HEAD", cwd=worker)
        checkout = wt._checkout

        def intervene(*args):
            checkout(*args)
            (self.repo / "other").write_bytes(b"new work")

        with patch.object(wt, "_checkout", intervene), self.assertRaises(ValueError):
            wt.integrate(self.repo, self.target, self.rev, [saved])
        self.assertEqual((self.repo / "other").read_bytes(), b"new work")
        self.assertEqual(self.git("rev-parse", "HEAD"), self.rev)
