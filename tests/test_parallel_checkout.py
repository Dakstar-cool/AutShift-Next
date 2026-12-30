# SPDX-License-Identifier: Apache-2.0
"""Verify command-local checkout settings with disposable detached worktrees."""

import os
from pathlib import Path
import shutil
import sys
import tempfile
import unittest
from unittest.mock import patch


SCRIPTS = Path(__file__).resolve().parents[1] / "skills/autshift/scripts"
with patch.object(sys, "path", [str(SCRIPTS), *sys.path]):
    import worktrees as wt


@unittest.skipUnless(shutil.which("git"), "requires Git")
class ParallelCheckoutTests(unittest.TestCase):
    def setUp(self):
        self.top = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.repo = self.top / "source"
        self.repo.mkdir()
        wt._git(self.repo, "-c", "init.defaultRefFormat=files", "init", "-q", "-b", "main")
        (self.repo / "file").write_bytes(b"original\n")
        wt._git(self.repo, "add", "file")
        wt._git(self.repo, "commit", "-qm", "base")
        self.rev = wt._id_at(self.repo, "rev-parse", "HEAD")
        self.cpus = self.enterContext(patch.object(os, "process_cpu_count", return_value=8, create=True))

    def test_only_verified_config_and_available_cpus_enable_parallelism(self):
        self.assertEqual(wt._checkout_options(self.repo), ())
        with wt.inspection_scope():
            self.assertEqual(wt._checkout_options(self.repo), ())
            self.assertEqual(wt.base(self.repo), self.rev)
            for count, workers in ((None, 0), (1, 0), (2, 2), (3, 3), (4, 4), (32, 4)):
                with self.subTest(count=count):
                    self.cpus.return_value = count
                    expected = ("-c", f"checkout.workers={workers}",
                                "-c", "checkout.thresholdForParallelism=1024") if workers else ()
                    self.assertEqual(wt._checkout_options(self.repo), expected)
            wt._git(self.repo, "config", "example.changed", "yes")
            self.assertEqual(wt._checkout_options(self.repo), ())
        self.assertEqual(wt._checkout_options(self.repo), ())

    def test_large_windows_checkout_also_respects_capacity_and_configuration(self):
        def workers(files):
            return wt._checkout_options(self.repo, files)[1]

        with wt.inspection_scope():
            self.assertEqual(wt.base(self.repo), self.rev)
            self.assertEqual(workers(4095), "checkout.workers=4")
            self.assertEqual(workers(4096), "checkout.workers=8" if sys.platform == "win32"
                             else "checkout.workers=4")
            with patch.object(sys, "platform", "win32"):
                for cpus in (2, 4, 6, 8, 24):
                    self.cpus.return_value = cpus
                    self.assertEqual(workers(8192), f"checkout.workers={min(cpus, 8)}")
        wt._git(self.repo, "config", "checkout.workers", "2")
        with wt.inspection_scope():
            self.assertEqual(wt.base(self.repo), self.rev)
            self.assertEqual(wt._checkout_options(self.repo, 8192), ())

    def test_local_worker_or_threshold_settings_are_preserved(self):
        for key in ("CheckOut.workers", "checkout.thresholdForParallelism"):
            with self.subTest(key=key), wt.inspection_scope():
                wt._git(self.repo, "config", key, "1")
                self.assertEqual(wt.base(self.repo), self.rev)
                self.assertEqual(wt._checkout_options(self.repo), ())
                wt._git(self.repo, "config", "--unset", key)

    def test_included_checkout_policy_is_preserved(self):
        (self.repo / ".git/policy").write_bytes(b"[checkout]\n\tworkers = 1\n")
        wt._git(self.repo, "config", "include.path", "policy")
        with wt.inspection_scope():
            self.assertEqual(wt.base(self.repo), self.rev)
            self.assertEqual(wt._checkout_options(self.repo), ())
            self.assertEqual(wt._git(self.repo, "config", "checkout.workers").strip(), b"1")

    def test_checkout_options_apply_only_to_add_and_keep_both_copies_detached(self):
        config = self.repo / ".git/config"
        original = config.read_bytes()
        copies = [self.top / "worker", self.top / "integration"]
        with wt.inspection_scope(), patch.object(wt, "_git", wraps=wt._git) as calls:
            for target in copies:
                wt.create(self.repo, target, self.rev)
            commands = [c.args for c in calls.call_args_list if "checkout.workers=4" in c.args]
            self.assertEqual(commands, [
                (self.repo, "-c", "checkout.workers=4", "-c", "checkout.thresholdForParallelism=1024",
                 "worktree", "add", "--quiet", "--detach", "--", str(target), self.rev)
                for target in copies
            ])
        self.assertEqual(config.read_bytes(), original)
        for target in copies:
            self.assertEqual(wt.base(target), self.rev)
            self.assertIsNone(wt._git(target, "symbolic-ref", "--quiet", "HEAD", missing=True))
        (copies[0] / "file").write_bytes(b"edited\n")
        for target in (self.repo, copies[1]):
            self.assertEqual((target / "file").read_bytes(), b"original\n")
            self.assertEqual(wt.base(target), self.rev)
