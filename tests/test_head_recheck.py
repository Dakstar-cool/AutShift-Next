# SPDX-License-Identifier: Apache-2.0
"""A prior inspection must not hide a change between status and the final HEAD read."""

import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch


SCRIPTS = Path(__file__).resolve().parents[1] / "skills/autshift/scripts"
with patch.object(sys, "path", [str(SCRIPTS), *sys.path]):
    import worktrees as wt


@unittest.skipUnless(shutil.which("git"), "requires Git")
class HeadRecheckTests(unittest.TestCase):
    def setUp(self):
        self.top = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.repo = self.top / "source"
        self.repo.mkdir()
        self.env = {k: v for k, v in os.environ.items() if not k.upper().startswith("GIT_")}
        self.env.update(GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL=os.devnull,
                        GIT_ALLOW_PROTOCOL="", GIT_TERMINAL_PROMPT="0")
        self.run_git = subprocess.run
        self.git("init", "-q", "-b", "main")
        (self.repo / "file").write_bytes(b"original\n")
        self.git("add", "file")
        self.git("commit", "-qm", "base")
        self.head = self.git("rev-parse", "HEAD")
        self.branch = self.repo / ".git/refs/heads/main"
        self.obj = self.repo / ".git/objects" / self.head[:2] / self.head[2:]

    def git(self, *args, cwd=None):
        result = self.run_git(
            ["git", "-c", "core.hooksPath=" + os.devnull, "-c", "user.name=Test",
             "-c", "user.email=test@example.invalid", *args],
            cwd=cwd or self.repo, env=self.env, check=True, timeout=30,
            stdin=subprocess.DEVNULL, capture_output=True,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        return result.stdout.strip().decode("ascii")

    def reject_after_status(self, mutate):
        triggered = False

        def intervene(argv, **kwargs):
            nonlocal triggered
            result = self.run_git(argv, **kwargs)
            if "status" in argv and not triggered:
                self.assertEqual(result.returncode, 0)
                mutate()
                triggered = True
            return result

        with wt.inspection_scope():
            self.assertEqual(wt.base(self.repo), self.head)
            with patch.object(subprocess, "run", side_effect=intervene), self.assertRaises(ValueError):
                wt.base(self.repo)
            self.assertTrue(triggered)

    def test_loose_ref_changes_in_place_with_same_size_and_timestamp(self):
        other = self.git("commit-tree", "HEAD^{tree}", "-p", self.head, "-m", "other")
        original = self.branch.read_bytes()
        info = self.branch.stat()

        def change():
            self.branch.write_bytes(original.replace(self.head.encode(), other.encode()))
            os.utime(self.branch, ns=(info.st_atime_ns, info.st_mtime_ns))
            after = self.branch.stat()
            self.assertTrue(os.path.samestat(info, after))
            self.assertEqual((info.st_size, info.st_mtime_ns), (after.st_size, after.st_mtime_ns))
            self.assertEqual(self.git("rev-parse", "HEAD"), other)

        self.reject_after_status(change)

    def test_head_redirected_to_a_different_branch(self):
        other = self.git("commit-tree", "HEAD^{tree}", "-p", self.head, "-m", "other")
        self.git("branch", "other", other)
        self.reject_after_status(lambda: self.git("symbolic-ref", "HEAD", "refs/heads/other"))

    def test_dangling_head(self):
        self.reject_after_status(lambda: self.git("symbolic-ref", "HEAD", "refs/heads/missing"))

    def test_new_ambiguous_head_even_when_both_refs_resolve_to_the_same_commit(self):
        self.reject_after_status(lambda: self.git("update-ref", "refs/tags/HEAD", self.head))

    def test_missing_commit_after_status(self):
        self.reject_after_status(lambda: self.obj.rename(self.top / "saved"))

    def test_commit_replaced_by_blob_after_status(self):
        blob = self.git("rev-parse", "HEAD:file")
        data = (self.repo / ".git/objects" / blob[:2] / blob[2:]).read_bytes()

        def replace():
            self.obj.rename(self.top / "saved")
            self.obj.write_bytes(data)

        self.reject_after_status(replace)

    def assert_git_rechecks(self, *command):
        with wt.inspection_scope():
            self.assertEqual(wt.base(self.repo), self.head)
            self.git(*command)
            with patch.object(subprocess, "run", wraps=self.run_git) as calls:
                for _ in range(2):
                    self.assertEqual(wt.base(self.repo), self.head)
            self.assertEqual(sum("rev-parse" in c.args[0] for c in calls.call_args_list), 2)

    def test_packed_branch_rechecked_by_git(self):
        self.assert_git_rechecks("pack-refs", "--all", "--prune")
        self.assertFalse(self.branch.exists())

    def test_packed_commit_rechecked_by_git(self):
        self.assert_git_rechecks("repack", "-a", "-d", "-q")
        self.assertFalse(self.obj.exists())

    def test_dirty_worker_cannot_be_attached_at_the_same_commit(self):
        target = self.top / "worker"
        with wt.inspection_scope():
            wt.create(self.repo, target, self.head)
            (target / "file").write_bytes(b"worker edits\n")
            with patch.object(subprocess, "run", wraps=self.run_git) as calls:
                wt._linked(self.repo, target, self.head)
                calls.assert_not_called()
            self.git("switch", "-qc", "attached", cwd=target)
            self.assertEqual(self.git("rev-parse", "HEAD", cwd=target), self.head)
            with self.assertRaisesRegex(ValueError, "detached"):
                wt._linked(self.repo, target, self.head)

    def test_only_a_linked_read_proves_identity_and_only_within_its_cycle(self):
        target = self.top / "worker"
        wt.create(self.repo, target, self.head)
        with wt.inspection_scope():
            self.assertEqual(wt.base(target), self.head)
            with patch.object(wt, "_git", wraps=wt._git) as calls:
                wt._linked(self.repo, target, self.head)
                self.assertEqual(calls.call_args.args[1], "rev-parse")
            wt._linked(self.repo, target, self.head, clean=True)
            with patch.object(wt.sources, "_linked_head", wraps=wt.sources._linked_head) as verify:
                wt._linked(self.repo, target, self.head, clean=True)
                verify.assert_called_once()
        with wt.inspection_scope(), patch.object(wt, "_git", wraps=wt._git) as calls:
            wt._linked(self.repo, target, self.head)
            self.assertEqual(calls.call_args.args[1], "rev-parse")

    def test_mutation_after_first_git_check_cannot_seed_a_proof(self):
        old = self.branch.read_bytes()
        other = self.git("commit-tree", "HEAD^{tree}", "-p", self.head, "-m", "other")

        def intervene(argv, **kwargs):
            result = self.run_git(argv, **kwargs)
            if "rev-parse" in argv:
                self.branch.write_bytes(other.encode() + b"\n")
            return result

        with wt.inspection_scope():
            with patch.object(subprocess, "run", side_effect=intervene), self.assertRaisesRegex(
                    ValueError, "HEAD changed"):
                wt.base(self.repo)
            self.branch.write_bytes(old)
            with patch.object(subprocess, "run", wraps=self.run_git) as calls:
                self.assertEqual(wt.base(self.repo), self.head)
                self.assertTrue(any("rev-parse" in c.args[0] for c in calls.call_args_list))
