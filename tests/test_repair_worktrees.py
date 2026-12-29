# SPDX-License-Identifier: Apache-2.0
"""Reproduce a failed candidate using only disposable, local Git objects."""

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
class RepairTests(unittest.TestCase):
    def git(self, *args, cwd=None):
        result = subprocess.run(
            ["git", "-c", "core.hooksPath=" + os.devnull, "-c", "user.name=Tester",
             "-c", "user.email=tests@example.invalid", *args],
            cwd=cwd or self.repo, env=self.env, check=True, timeout=30,
            stdin=subprocess.DEVNULL, capture_output=True,
        )
        return result.stdout.decode("utf-8").rstrip()

    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        root = Path(temp.name)
        self.repo, self.failed, self.target = root / "repo", root / "failed", root / "repair worker"
        self.env = {k: v for k, v in os.environ.items() if not k.upper().startswith("GIT_")}
        self.env.update(GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL=os.devnull,
                        GIT_ALLOW_PROTOCOL="", GIT_TERMINAL_PROMPT="0")
        self.repo.mkdir()
        self.git("init", "--quiet", "-b", "main")
        (self.repo / "edit.txt").write_bytes(b"old\n")
        (self.repo / "delete.txt").write_bytes(b"remove\n")
        self.git("add", ".")
        self.git("commit", "-qm", "base")
        self.rev = self.git("rev-parse", "HEAD")
        self.git("worktree", "add", "-q", "--detach", str(self.failed), self.rev)
        (self.failed / "edit.txt").write_bytes(b"first try\n")
        (self.failed / "delete.txt").unlink()
        (self.failed / "src").mkdir()
        (self.failed / "src/new.bin").write_bytes(b"\x00\xff")
        self.paths = ["delete.txt", "edit.txt", "src/new.bin"]
        self.git("add", "-A", cwd=self.failed)
        self.git("commit", "-qm", "failed snapshot", cwd=self.failed)
        self.commit = self.git("rev-parse", "HEAD", cwd=self.failed)
        self.tree = self.git("rev-parse", "HEAD^{tree}", cwd=self.failed)

    def repair(self, **kw):
        args = dict(repo=self.repo, target=self.target, revision=self.rev, commit=self.commit,
                    paths=self.paths)
        return wt.create_repair(**(args | kw))

    def test_restores_only_committed_files_unstaged_and_resnapshots_on_original_base(self):
        (self.failed / "edit.txt").write_bytes(b"later mutation")
        (self.failed / "test.log").write_bytes(b"retain")
        with patch.dict(os.environ, {"GIT_DIR": str(self.failed / ".git"),
                                     "GIT_INDEX_FILE": str(self.repo / ".git/index")}):
            self.assertIsNone(self.repair(paths=[*self.paths, "another.txt"]))
        self.assertEqual(self.git("rev-parse", "HEAD", cwd=self.target), self.rev)
        self.assertEqual(self.git("diff", "--cached", "--name-only", cwd=self.target), "")
        self.assertEqual(self.git("status", "--porcelain", "--untracked-files=all", cwd=self.target),
                         " D delete.txt\n M edit.txt\n?? src/new.bin")
        self.assertEqual((self.target / "edit.txt").read_bytes(), b"first try\n")
        self.assertEqual((self.target / "src/new.bin").read_bytes(), b"\x00\xff")
        self.assertFalse((self.target / "test.log").exists())
        (self.target / "edit.txt").write_bytes(b"second try\n")
        result = wt.snapshot(self.repo, self.target, self.rev, self.paths)
        self.assertEqual(result["files"], self.paths)
        self.assertEqual(self.git("show", "-s", "--format=%P", result["commit"]), self.rev)
        self.assertFalse(wt.same_tree(self.repo, self.commit, result["commit"]))
        self.assertEqual(wt.base(self.repo), self.rev)
        self.assertEqual(self.git("rev-parse", "HEAD", cwd=self.failed), self.commit)
        self.assertEqual((self.failed / "edit.txt").read_bytes(), b"later mutation")
        self.assertEqual((self.failed / "test.log").read_bytes(), b"retain")

    def test_unchanged_retry_has_identical_tree_despite_distinct_commit(self):
        with patch.object(subprocess, "run", wraps=subprocess.run) as launches:
            self.repair()
        self.assertLessEqual(launches.call_count, 28)
        copy = wt.snapshot(self.repo, self.target, self.rev, self.paths)["commit"]
        self.assertNotEqual(copy, self.commit)
        with patch.object(subprocess, "run", wraps=subprocess.run) as launches:
            self.assertTrue(wt.same_tree(self.repo, copy, self.commit))
        self.assertEqual(launches.call_count, 1)
        for invalid in ("HEAD", self.commit[:8], "0" * len(copy), self.tree):
            with self.subTest(invalid=invalid), self.assertRaises(ValueError):
                wt.same_tree(self.repo, copy, invalid)

    def test_rejects_empty_out_of_scope_unrelated_and_merge_commits_before_checkout(self):
        other = self.git("commit-tree", self.tree, "-m", "unrelated")
        child = self.git("commit-tree", self.tree, "-p", self.commit, "-m", "grandchild")
        merged = self.git("commit-tree", self.tree, "-p", self.rev, "-p", other, "-m", "merge")
        empty = self.git("commit-tree", "HEAD^{tree}", "-p", self.rev, "-m", "empty")
        candidates = [dict(commit=c) for c in (self.rev, other, child, merged, empty, self.tree, "HEAD")]
        candidates.extend((dict(paths=self.paths[1:]), dict(paths=self.paths[:-1]),
                           dict(paths=[*self.paths, "../outside"]), dict(revision=other)))
        for kwargs in candidates:
            with self.subTest(kwargs=kwargs), self.assertRaises(ValueError):
                self.repair(**kwargs)
            self.assertFalse(self.target.exists())

    def test_refuses_link_entries_even_when_listed(self):
        for mode, obj in (("120000", self.git("rev-parse", "HEAD:edit.txt")), ("160000", self.rev)):
            self.git("update-index", "--add", "--cacheinfo", f"{mode},{obj},link", cwd=self.failed)
            tree = self.git("write-tree", cwd=self.failed)
            bad = self.git("commit-tree", tree, "-p", self.rev, "-m", "link")
            with self.subTest(mode=mode), self.assertRaises(ValueError):
                self.repair(commit=bad, paths=[*self.paths, "link"])
            self.assertFalse(self.target.exists())

    def test_existing_targets_dirty_sources_and_filters_cannot_redirect_a_repair(self):
        for path in (self.failed, self.failed / "nested", self.repo / "nested"):
            with self.subTest(path=path), self.assertRaises(ValueError):
                self.repair(target=path)
        self.assertEqual(wt.base(self.failed), self.commit)
        (self.repo / "extra").write_bytes(b"untracked")
        with self.assertRaises(ValueError):
            self.repair()
        (self.repo / "extra").unlink()
        self.git("config", "filter.custom.smudge", "unsupported")
        with self.assertRaises(ValueError):
            self.repair()
        self.assertFalse(self.target.exists())

    def test_checkout_conflict_preserves_incoming_file(self):
        git = wt._git

        def inject(directory, command, *args, **kwargs):
            if command == "checkout-index":
                (self.target / "edit.txt").write_bytes(b"keep")
            return git(directory, command, *args, **kwargs)

        with patch.object(wt, "_git", inject), self.assertRaises(ValueError):
            self.repair()
        self.assertEqual((self.target / "edit.txt").read_bytes(), b"keep")
        self.assertEqual(wt.base(self.failed), self.commit)
        self.assertEqual(wt.base(self.repo), self.rev)


if __name__ == "__main__":
    unittest.main()
