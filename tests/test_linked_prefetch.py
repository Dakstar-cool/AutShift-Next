# SPDX-License-Identifier: Apache-2.0
"""Exercise the checkout boundary with real Git and a controlled prefetch."""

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
class LinkedPrefetchTests(unittest.TestCase):
    def setUp(self):
        self.top = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.repo = self.top / "source"
        self.repo.mkdir()
        wt._git(self.repo, "-c", "init.defaultRefFormat=files", "init", "-q", "-b", "main")
        self.name = "src/file.txt"
        (self.repo / "src").mkdir()
        (self.repo / self.name).write_bytes(b"original\n")
        wt._git(self.repo, "add", self.name)
        wt._git(self.repo, "commit", "-qm", "base")
        self.rev = wt._id_at(self.repo, "rev-parse", "HEAD")
        self.enterContext(patch.object(os, "process_cpu_count", return_value=4, create=True))

    def test_only_new_checkouts_receive_their_own_tree(self):
        worker, combined = self.top / "worker", self.top / "combined"
        observed = []

        def capture(target, admin, files):
            self.assertEqual(admin.parent, self.repo / ".git/worktrees")
            back = (admin / "gitdir").read_text(encoding="utf-8").strip()
            self.assertEqual((admin / back).resolve(), target / ".git")
            self.assertEqual(files, wt._manifest(target))
            observed.append((target, dict(files)))

        with wt.inspection_scope(), patch.object(wt, "_prefetch_checkout", side_effect=capture):
            wt.create(self.repo, worker, self.rev)
            (worker / self.name).write_bytes(b"edited\n")
            saved = wt.snapshot(self.repo, worker, self.rev, [self.name])["commit"]
            wt.verify_saved(self.repo, worker, self.rev, saved)
            self.assertEqual(wt.base(worker), saved)
            candidate = wt.integrate(self.repo, combined, self.rev, [saved])
            self.assertEqual(wt.base(combined), candidate)
            wt.publish(self.repo, combined, self.rev, candidate, "verified")

        def expected(commit):
            blob = wt._git(self.repo, "rev-parse", commit + ":" + self.name).strip()
            return {self.name: (b"100644", blob)}

        self.assertEqual(observed, [(worker, expected(self.rev)), (combined, expected(saved))])
        self.assertEqual(wt.branch_head(self.repo, "verified"), candidate)
        self.assertEqual(wt.base(self.repo), self.rev)

    def test_serial_policy_skips_prefetch(self):
        wt._git(self.repo, "config", "checkout.workers", "1")
        with wt.inspection_scope(), patch.object(wt, "_prefetch_checkout") as prefetch:
            wt.create(self.repo, self.top / "serial", self.rev)
            prefetch.assert_not_called()

    def test_changes_during_prefetch_are_checked_by_git(self):
        for kind in ("tracked", "untracked", "hidden", "attached"):
            def intervene(target, admin, files):
                self.assertEqual(target, self.top / kind)
                if kind == "tracked":
                    (target / self.name).write_bytes(b"changed outside the checkout\n")
                elif kind == "untracked":
                    (target / "extra").write_bytes(b"unexpected\n")
                elif kind == "hidden":
                    wt._git(target, "update-index", "--assume-unchanged", self.name)
                else:
                    # Preserve the commit ID while losing the detached identity.
                    wt._git(target, "symbolic-ref", "HEAD", "refs/heads/main")

            target = self.top / kind
            with (self.subTest(kind=kind), wt.inspection_scope(),
                  patch.object(wt, "_prefetch_checkout", side_effect=intervene) as prefetch,
                  patch.object(subprocess, "run", wraps=subprocess.run) as calls):
                with self.assertRaises(ValueError):
                    wt.create(self.repo, target, self.rev)
                prefetch.assert_called_once()
                statuses = [c.args[0] for c in calls.call_args_list if "status" in c.args[0]
                            and Path(c.args[0][c.args[0].index("-C") + 1]) == target]
                self.assertEqual(len(statuses), 1)
                self.assertIn("--untracked-files=all", statuses[0])
                self.assertIn("--ignore-submodules=none", statuses[0])
