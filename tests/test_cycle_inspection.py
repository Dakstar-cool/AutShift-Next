# SPDX-License-Identifier: Apache-2.0
"""Recheck mutable Git state while sharing verified inputs within one edit cycle."""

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
class InspectionTests(unittest.TestCase):
    def setUp(self):
        self.top = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.repo = self.top / "source"
        self.repo.mkdir()
        self.worker = self.top / "work tree"
        self.env = {k: v for k, v in os.environ.items() if not k.upper().startswith("GIT_")}
        self.env.update(GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL=os.devnull, GIT_ALLOW_PROTOCOL="")
        self.run_git = subprocess.run
        self.git("init", "-q", "-b", "main")
        (self.repo / "file").write_bytes(b"original\n")
        self.git("add", "file")
        self.git("commit", "-qm", "base")
        self.head = self.git("rev-parse", "HEAD")

    def git(self, *args, cwd=None):
        argv = ["git", "-c", "core.hooksPath=" + os.devnull, "-c", "user.name=Test",
                "-c", "user.email=test@example.invalid", *args]
        result = self.run_git(argv, cwd=cwd or self.repo, env=self.env, check=True, timeout=30,
                              stdin=subprocess.DEVNULL, capture_output=True,
                              creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        return result.stdout.strip().decode("ascii")

    def test_share_plain_config_across_worktrees_only_in_one_cycle(self):
        self.git("worktree", "add", "-q", "--detach", str(self.worker), self.head)
        with patch.object(subprocess, "run", wraps=self.run_git) as calls:
            for _ in range(2):
                calls.reset_mock()
                with wt.inspection_scope():
                    for root in (self.repo, self.worker, self.repo):
                        self.assertEqual(wt.base(root), self.head)
                commands = [call.args[0] for call in calls.call_args_list]
                self.assertEqual(sum("config" in argv for argv in commands), 1)
                for command in ("status", "ls-files", "rev-parse"):
                    self.assertEqual(sum(command in argv for argv in commands), 3)

    def test_same_size_and_mtime_cannot_hide_new_driver(self):
        config = self.repo / ".git/config"
        self.git("config", "xilter.test.clean", "unused")
        original = config.read_bytes()
        info = config.stat()
        with wt.inspection_scope():
            self.assertEqual(wt.base(self.repo), self.head)
            changed = original.replace(b"xilter", b"filter")
            self.assertNotEqual(changed, original)
            config.write_bytes(changed)
            os.utime(config, ns=(info.st_atime_ns, info.st_mtime_ns))
            self.assertEqual(config.stat().st_size, info.st_size)
            self.assertEqual(config.stat().st_mtime_ns, info.st_mtime_ns)
            with self.assertRaisesRegex(ValueError, "filters"):
                wt.base(self.repo)

    def test_conditional_include_reobserves_branch_and_included_file(self):
        extra = self.repo / ".git/extra.config"
        extra.write_bytes(b"")
        self.git("config", "includeIf.onbranch:alternate.path", extra.name)
        with wt.inspection_scope():
            self.assertEqual(wt.base(self.repo), self.head)
            self.git("switch", "-qc", "alternate")
            self.assertEqual(wt.base(self.repo), self.head)
            extra.write_bytes(b'[filter "test"]\n\tsmudge = unused\n')
            with self.assertRaisesRegex(ValueError, "filters"):
                wt.base(self.repo)
            self.git("switch", "-q", "main")
            self.assertEqual(wt.base(self.repo), self.head)

    def test_worktree_config_is_never_covered_by_main_checkout(self):
        self.git("config", "extensions.worktreeConfig", "true")
        self.git("worktree", "add", "-q", "--detach", str(self.worker), self.head)
        with wt.inspection_scope():
            self.assertEqual(wt.base(self.repo), self.head)
            self.assertEqual(wt.base(self.worker), self.head)
            self.git("config", "--worktree", "merge.test.driver", "unused", cwd=self.worker)
            with self.assertRaisesRegex(ValueError, "drivers"):
                wt.base(self.worker)
            self.assertEqual(wt.base(self.repo), self.head)

    def test_commit_manifests_expire_even_after_exception_and_index_is_live(self):
        with patch.object(wt, "_git", wraps=wt._git) as calls:
            with self.assertRaisesRegex(ValueError, "flags"), wt.inspection_scope():
                before = wt._manifest(self.repo, self.head)
                self.assertEqual(wt._manifest(self.repo), before)
                self.assertEqual(wt._manifest(self.repo, self.head), before)
                self.git("update-index", "--skip-worktree", "file")
                wt._manifest(self.repo)
            with wt.inspection_scope():
                self.assertEqual(wt._manifest(self.repo, self.head), before)
            self.assertEqual([c.args[1] for c in calls.call_args_list],
                             ["ls-tree", "ls-files", "ls-files", "ls-tree"])

    def test_dirty_hidden_and_moved_head_remain_visible(self):
        with wt.inspection_scope():
            self.assertEqual(wt.base(self.repo), self.head)
            source = self.repo / "file"
            source.write_bytes(b"unexpected change\n")
            with self.assertRaisesRegex(ValueError, "not clean"):
                wt.base(self.repo)
            self.git("update-index", "--assume-unchanged", "file")
            with self.assertRaisesRegex(ValueError, "hides"):
                wt.base(self.repo)
            self.git("update-index", "--no-assume-unchanged", "file")
            self.git("commit", "-qam", "changed")
            self.assertEqual(wt.base(self.repo), self.git("rev-parse", "HEAD"))
            with self.assertRaisesRegex(ValueError, "revision has changed"):
                wt.create(self.repo, self.worker, self.head)
            self.assertFalse(self.worker.exists())

    def test_reserved_integration_rechecks_the_source_before_checkout(self):
        target = self.top / "candidate"
        with wt.inspection_scope():
            wt.create(self.repo, self.worker, self.head)
            (self.worker / "file").write_bytes(b"edited\n")
            saved = wt.snapshot(self.repo, self.worker, self.head, ["file"])
            self.assertEqual(wt.base(self.repo), self.head)
            children = wt._direct_children

            def intervene(*args):
                trees = children(*args)
                (self.repo / "late").write_bytes(b"preserve")
                return trees

            with patch.object(wt, "_direct_children", side_effect=intervene), \
                    self.assertRaisesRegex(ValueError, "not clean"):
                wt.integrate(self.repo, target, self.head, [saved["commit"]], reserved=True)
            self.assertFalse(target.exists())
            self.assertEqual((self.repo / "late").read_bytes(), b"preserve")
            self.assertEqual(self.git("rev-parse", "HEAD"), self.head)
