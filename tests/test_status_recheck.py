# SPDX-License-Identifier: Apache-2.0
"""Reusing a clean inspection must not hide changes to a small checkout."""

import os
from pathlib import Path
import shutil
import stat
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch


SCRIPTS = Path(__file__).resolve().parents[1] / "skills/autshift/scripts"
with patch.object(sys, "path", [str(SCRIPTS), *sys.path]):
    import worktrees as wt


@unittest.skipUnless(shutil.which("git"), "requires Git")
class StatusRecheckTests(unittest.TestCase):
    def setUp(self):
        self.top = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.repo = self.top / "source"
        self.file = self.repo / "src" / "value.py"
        self.file.parent.mkdir(parents=True)
        self.env = {k: v for k, v in os.environ.items() if not k.upper().startswith("GIT_")}
        self.env.update(GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL=os.devnull, GIT_ALLOW_PROTOCOL="")
        self.git("init", "-q", "-b", "main")
        self.file.write_bytes(b"N = 1\n")

    def git(self, *args):
        result = subprocess.run(
            ["git", "-c", "core.hooksPath=" + os.devnull, "-c", "user.name=Test",
             "-c", "user.email=test@example.invalid", *args],
            cwd=self.repo, env=self.env, check=True, timeout=30, stdin=subprocess.DEVNULL,
            capture_output=True, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        return result.stdout.strip().decode("ascii")

    def inspect_clean(self):
        self.git("add", "src/value.py")
        self.git("commit", "-qm", "base")
        self.enterContext(wt.inspection_scope())
        revision = self.git("rev-parse", "HEAD")
        self.assertEqual(wt.base(self.repo), revision)
        wt._manifest(self.repo, revision)
        self.assertEqual(wt.base(self.repo), revision)

    def assert_rejected(self):
        with self.assertRaises(ValueError):
            wt.base(self.repo)

    def test_in_place_edit_with_unchanged_size_and_mtime(self):
        # Keep the file newer than the index so even Git builds without ctime
        # checks must read the contents on a fallback inspection.
        future = time.time_ns() + 120_000_000_000
        os.utime(self.file, ns=(future, future))
        self.inspect_clean()
        before = self.file.stat()
        self.file.write_bytes(b"N = 2\n")
        os.utime(self.file, ns=(before.st_atime_ns, before.st_mtime_ns))
        after = self.file.stat()
        self.assertTrue(os.path.samestat(before, after))
        self.assertEqual((before.st_size, before.st_mtime_ns), (after.st_size, after.st_mtime_ns))
        self.assert_rejected()

    def test_untracked_file_in_new_subdirectory(self):
        self.inspect_clean()
        nested = self.file.parent / "other" / "value.py"
        nested.parent.mkdir()
        nested.write_bytes(self.file.read_bytes())
        self.assert_rejected()

    def test_renamed_file_with_unchanged_contents(self):
        self.inspect_clean()
        self.file.rename(self.file.with_name("other.py"))
        self.assert_rejected()

    def test_deleted_tracked_file(self):
        self.inspect_clean()
        self.file.rename(self.top / "saved")
        self.assert_rejected()

    def test_only_staged_mode_changes(self):
        self.inspect_clean()
        self.git("update-index", "--chmod=+x", "src/value.py")
        self.assertEqual(self.file.read_bytes(), b"N = 1\n")
        self.assert_rejected()

    def test_info_exclude_change_exposes_unchanged_file(self):
        exclude = self.repo / ".git/info/exclude"
        exclude.parent.mkdir(exist_ok=True)
        exclude.write_bytes(b"local.log\n")
        (self.repo / "local.log").write_bytes(b"ignored\n")
        self.inspect_clean()
        before = exclude.stat()
        exclude.write_bytes(b"other.log\n")
        os.utime(exclude, ns=(before.st_atime_ns, before.st_mtime_ns))
        self.assert_rejected()

    @unittest.skipIf(os.name == "nt", "requires POSIX executable mode")
    def test_only_worktree_mode_changes(self):
        self.git("config", "core.filemode", "true")
        self.inspect_clean()
        before = self.file.stat().st_mode
        self.file.chmod(before ^ stat.S_IXUSR)
        if self.file.stat().st_mode == before:
            self.skipTest("filesystem does not support executable mode")
        self.assert_rejected()

    def test_symlink_to_the_same_contents(self):
        self.inspect_clean()
        saved = self.file.rename(self.top / "saved")
        try:
            self.file.symlink_to(saved)
        except (NotImplementedError, OSError):
            self.skipTest("filesystem or user cannot create symbolic links")
        self.assert_rejected()

    def test_only_plain_source_repeats_avoid_status_and_publication_forces_git(self):
        self.inspect_clean()
        revision = self.git("rev-parse", "HEAD")
        with patch.object(subprocess, "run", wraps=subprocess.run) as calls:
            self.assertEqual(wt.base(self.repo), revision)
            calls.assert_not_called()
            self.assertEqual(wt._source(self.repo, revision, full=True), self.repo)
            self.assertEqual(sum("status" in c.args[0] for c in calls.call_args_list), 1)
        # Worktrees must not inherit the main checkout's status.
        target = self.top / "different"
        wt.create(self.repo, target, revision)
        with patch.object(subprocess, "run", wraps=subprocess.run) as calls:
            self.assertEqual(wt.base(target), revision)
            self.assertTrue(any("status" in c.args[0] for c in calls.call_args_list))

    def test_recheck_head_after_file_scan(self):
        self.inspect_clean()
        revision = self.git("rev-parse", "HEAD")
        new = self.git("commit-tree", "HEAD^{tree}", "-p", revision, "-m", "other")
        match = wt._matches_files

        def intervene(*args):
            result = match(*args)
            self.assertTrue(result)
            self.git("update-ref", "HEAD", new, revision)
            return result

        with patch.object(wt, "_matches_files", side_effect=intervene) as check:
            self.assert_rejected()
            check.assert_called_once()

    def test_exceeding_byte_budget_uses_git(self):
        self.file.write_bytes(b"a" * (2**20 + 1))
        self.inspect_clean()
        with patch.object(subprocess, "run", wraps=subprocess.run) as calls:
            wt.base(self.repo)
            self.assertTrue(any("status" in c.args[0] for c in calls.call_args_list))

    def test_tree_disappears_or_attributes_change(self):
        self.inspect_clean()
        common = self.repo / ".git"
        (common / "info").mkdir(exist_ok=True)
        attributes = common / "info/attributes"
        attributes.write_bytes(b"*.py -text\n")
        with patch.object(subprocess, "run", wraps=subprocess.run) as calls:
            wt.base(self.repo)
            self.assertTrue(any("status" in c.args[0] for c in calls.call_args_list))
        attributes.rename(self.top / "attributes")
        oid = self.git("rev-parse", "HEAD:src")
        (common / "objects" / oid[:2] / oid[2:]).rename(self.top / "subtree")
        self.assertIsNone(wt._small_source(self.repo))

    def test_index_flags_and_changed_configuration_are_rechecked(self):
        self.inspect_clean()
        self.git("update-index", "--skip-worktree", "src/value.py")
        with self.assertRaisesRegex(ValueError, "hides"):
            wt.base(self.repo)
        self.git("update-index", "--no-skip-worktree", "src/value.py")
        self.git("config", "filter.local.clean", "unused")
        with self.assertRaisesRegex(ValueError, "filters"):
            wt.base(self.repo)
