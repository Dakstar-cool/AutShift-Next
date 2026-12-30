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
                    for root in (self.repo, self.worker, self.repo, self.worker):
                        self.assertEqual(wt.base(root), self.head)
                commands = [call.args[0] for call in calls.call_args_list]
                self.assertEqual(sum("config" in argv for argv in commands), 1)
                self.assertEqual(sum("status" in argv for argv in commands), 4)
                roots = [Path(argv[argv.index("-C") + 1]) for argv in commands if "rev-parse" in argv]
                self.assertEqual(roots, [self.repo, self.worker])
                inspected = [Path(argv[argv.index("-C") + 1]) for argv in commands if "ls-files" in argv]
                self.assertEqual(inspected, [self.repo, self.worker])

    def test_linked_index_flag_change_is_not_hidden_by_unchanged_common_index(self):
        self.git("worktree", "add", "-q", "--detach", str(self.worker), self.head)
        with wt.inspection_scope():
            self.assertEqual(wt.base(self.repo), self.head)
            self.assertEqual(wt.base(self.worker), self.head)
            self.git("update-index", "--skip-worktree", "file", cwd=self.worker)
            self.assertEqual(wt.base(self.repo), self.head)
            with self.assertRaisesRegex(ValueError, "hides"):
                wt.base(self.worker)

    def test_index_bytes_rechecked_even_at_same_size_and_mtime(self):
        index = self.repo / ".git/index"
        # Invalidate any cache-tree extension before comparing the two sizes.
        self.git("update-index", "--assume-unchanged", "file")
        hidden = index.read_bytes()
        self.git("update-index", "--no-assume-unchanged", "file")
        original = index.read_bytes()
        self.assertTrue(original.startswith(b"DIRC\x00\x00\x00\x02"))
        info = index.stat()
        with wt.inspection_scope():
            self.assertEqual(wt.base(self.repo), self.head)
            # Replay a genuine Git index in place, preserving even the file ID.
            index.write_bytes(hidden)
            os.utime(index, ns=(info.st_atime_ns, info.st_mtime_ns))
            self.assertNotEqual(index.read_bytes(), original)
            self.assertTrue(os.path.samestat(index.stat(), info))
            self.assertEqual(index.stat().st_size, info.st_size)
            self.assertEqual(index.stat().st_mtime_ns, info.st_mtime_ns)
            with self.assertRaisesRegex(ValueError, "hides"):
                wt.base(self.repo)

    def test_warm_index_still_checks_head_after_status(self):
        self.git("commit", "--allow-empty", "-qm", "other")
        other = self.git("rev-parse", "HEAD")
        self.git("update-ref", "HEAD", self.head, other)

        def intervene(argv, **kwargs):
            result = self.run_git(argv, **kwargs)
            if "status" in argv:
                self.git("update-ref", "HEAD", other, self.head)
            return result

        with wt.inspection_scope():
            self.assertEqual(wt.base(self.repo), self.head)
            with patch.object(subprocess, "run", side_effect=intervene) as calls, \
                    self.assertRaisesRegex(ValueError, "HEAD changed"):
                wt.base(self.repo)
            self.assertFalse(any("ls-files" in c.args[0] for c in calls.call_args_list))

    def test_index_changed_after_listing_is_never_certified(self):
        def intervene(argv, **kwargs):
            result = self.run_git(argv, **kwargs)
            if "ls-files" in argv:
                self.git("update-index", "--assume-unchanged", "file")
            return result

        with wt.inspection_scope():
            with patch.object(subprocess, "run", side_effect=intervene), \
                    self.assertRaisesRegex(ValueError, "index"):
                wt.base(self.repo)
            with self.assertRaisesRegex(ValueError, "hides"):
                wt.base(self.repo)

    def assert_repeated_listing(self, root):
        with wt.inspection_scope(), patch.object(subprocess, "run", wraps=self.run_git) as calls:
            for _ in range(2):
                self.assertEqual(wt.base(root), self.head)
        self.assertEqual(sum("ls-files" in c.args[0] for c in calls.call_args_list), 2)

    def test_unscoped_checks_do_not_use_previous_index(self):
        with wt.inspection_scope():
            self.assertEqual(wt.base(self.repo), self.head)
        with patch.object(subprocess, "run", wraps=self.run_git) as calls:
            self.assertEqual(wt.base(self.repo), self.head)
            self.assertEqual(wt.base(self.repo), self.head)
        self.assertEqual(sum("ls-files" in c.args[0] for c in calls.call_args_list), 2)

    def test_split_index_and_version_four_always_use_git(self):
        index = self.repo / ".git/index"
        self.git("update-index", "--split-index")
        self.assertIn(b"link", index.read_bytes())
        self.assertTrue(any(index.parent.glob("sharedindex.*")))
        self.assert_repeated_listing(self.repo)
        self.git("update-index", "--no-split-index", "--index-version=4")
        self.assertTrue(index.read_bytes().startswith(b"DIRC\x00\x00\x00\x04"))
        self.assert_repeated_listing(self.repo)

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
        self.assert_repeated_listing(self.repo)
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
        self.assert_repeated_listing(self.worker)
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
