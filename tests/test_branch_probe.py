# SPDX-License-Identifier: Apache-2.0
"""Verify exact local ref occupancy independently of commit recovery."""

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


class ProbeErrors(unittest.TestCase):
    def test_only_confirmed_absence_releases_the_name(self):
        for code, output, error in ((1, b"", b""), (128, b"", b"fatal"),
                                    (2, b"unexpected", b""), (2, b"", b"permission denied")):
            result = subprocess.CompletedProcess([], code, output, error)
            with self.subTest(result=result), patch.object(wt, "_git", return_value=result) as git:
                with self.assertRaisesRegex(ValueError, "availability"):
                    wt.branch_exists(Path.cwd(), "demo")
                git.assert_called_once()

    def test_unsafe_names_never_reach_git(self):
        with patch.object(wt, "_git") as git:
            for name in ("", "sub/branch", "bad\nname", "../ref"):
                with self.subTest(name=name), self.assertRaises(ValueError):
                    wt.branch_exists(Path.cwd(), name)
            git.assert_not_called()


@unittest.skipUnless(shutil.which("git"), "requires Git")
class LocalRefs(unittest.TestCase):
    def setUp(self):
        self.repo = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        wt._git(self.repo, "-c", "init.defaultRefFormat=files", "init", "-q", "-b", "main")
        self.ref = "refs/heads/autshift/demo"

    def verified_scope(self):
        wt._git(self.repo, "commit", "-qm", "base", "--allow-empty")
        self.enterContext(wt.inspection_scope())
        return wt.base(self.repo)

    def test_scoped_absence_requires_verified_config_and_rechecks_live_entries(self):
        with wt.inspection_scope(), patch.object(wt, "_git", wraps=wt._git) as calls:
            self.assertFalse(wt.branch_exists(self.repo, "demo"))
            self.assertEqual(calls.call_args_list[0].args[1], "show-ref")
        head = self.verified_scope()
        marker = self.repo / ".git" / self.ref
        with patch.object(wt, "_git", wraps=wt._git) as calls:
            self.assertFalse(wt.branch_exists(self.repo, "demo"))
            marker.parent.mkdir()
            (self.repo / ".git/packed-refs").write_bytes(b"# pack-refs with: peeled fully-peeled sorted \n")
            self.assertFalse(wt.branch_exists(self.repo, "demo"))
            calls.assert_not_called()
            marker.write_bytes(b"ref: refs/heads/missing\n")
            self.assertTrue(wt.branch_exists(self.repo, "demo"))
            marker.write_bytes(b"a" * 40 + b"\n")
            self.assertTrue(wt.branch_exists(self.repo, "demo"))
            marker.write_bytes(b"invalid\n")
            with self.assertRaises(ValueError):
                wt.branch_exists(self.repo, "demo")
            marker.write_bytes(head.encode("ascii") + b"\n")
            self.assertEqual(wt.branch_exists(self.repo, "DEMO"), marker.with_name("DEMO").exists())
            self.assertGreaterEqual(sum(c.args[1] == "show-ref" for c in calls.call_args_list), 3)

    def test_invalid_head_after_base_cannot_confirm_absence(self):
        self.verified_scope()
        (self.repo / ".git/HEAD").write_bytes(b"invalid\n")
        failure = subprocess.CompletedProcess([], 128, b"", b"fatal")
        with patch.object(wt, "_git", return_value=failure) as calls:
            with self.assertRaisesRegex(ValueError, "availability"):
                wt.branch_exists(self.repo, "demo")
            self.assertEqual(calls.call_args.args[1], "show-ref")

    def test_scoped_absence_falls_back_for_packed_refs(self):
        head = self.verified_scope()
        wt._git(self.repo, "update-ref", self.ref, head)
        wt._git(self.repo, "pack-refs", "--all")
        with patch.object(wt, "_git", wraps=wt._git) as calls:
            self.assertTrue(wt.branch_exists(self.repo, "demo"))
            self.assertFalse(wt.branch_exists(self.repo, "other"))
            self.assertEqual(sum(c.args[1] == "show-ref" for c in calls.call_args_list), 2)

    def test_changed_config_and_unreadable_refs_defer_to_git(self):
        self.verified_scope()
        config = self.repo / ".git/config"
        original = wt._loose_branch_missing

        def intervene(path):
            config.write_bytes(config.read_bytes() + b"\n")
            return original(path)

        with patch.object(wt, "_git", wraps=wt._git) as calls:
            with patch.object(wt, "_loose_branch_missing", side_effect=PermissionError):
                self.assertFalse(wt.branch_exists(self.repo, "demo"))
            with patch.object(wt, "_loose_branch_missing", side_effect=intervene) as probe:
                self.assertFalse(wt.branch_exists(self.repo, "demo"))
                probe.assert_called_once()
            self.assertFalse(wt.branch_exists(self.repo, "demo"))
            self.assertEqual(sum(c.args[1] == "show-ref" for c in calls.call_args_list), 3)

    def test_missing_and_dangling_symbolic_refs_are_distinct(self):
        with patch.object(wt, "_git", wraps=wt._git) as calls:
            self.assertFalse(wt.branch_exists(self.repo, "demo"))
            self.assertEqual(calls.call_args_list[0].args[1:], ("show-ref", "--exists", self.ref))
            if calls.call_count != 1:
                self.assertEqual([c.args[1] for c in calls.call_args_list],
                                 ["show-ref", "symbolic-ref", "rev-parse"])
        wt._git(self.repo, "symbolic-ref", self.ref, "refs/heads/missing")
        self.assertTrue(wt.branch_exists(self.repo, "demo"))
        with self.assertRaisesRegex(ValueError, "symbolic"):
            wt.branch_head(self.repo, "demo")

    def test_missing_object_and_corrupt_ref_are_never_available(self):
        marker = self.repo / ".git" / self.ref
        marker.parent.mkdir(parents=True)
        marker.write_bytes(b"a" * 40 + b"\n")
        self.assertTrue(wt.branch_exists(self.repo, "demo"))
        marker.write_bytes(b"invalid\n")
        with self.assertRaises(ValueError):
            wt.branch_exists(self.repo, "demo")

    def test_unsupported_option_uses_legacy_reads_without_peeling(self):
        run = wt._git

        def older_git(root, command, *args, **kwargs):
            if command == "show-ref":
                return subprocess.CompletedProcess([], 129, b"", b"unknown option")
            return run(root, command, *args, **kwargs)

        with patch.object(wt, "_git", side_effect=older_git) as calls:
            self.assertFalse(wt.branch_exists(self.repo, "demo"))
            self.assertEqual([c.args[1] for c in calls.call_args_list],
                             ["show-ref", "symbolic-ref", "rev-parse"])
            self.assertEqual(calls.call_args.args[-1], self.ref)
            run(self.repo, "symbolic-ref", self.ref, "refs/heads/missing")
            self.assertTrue(wt.branch_exists(self.repo, "demo"))
            marker = self.repo / ".git" / self.ref
            marker.write_bytes(b"b" * 40 + b"\n")
            self.assertTrue(wt.branch_exists(self.repo, "demo"))

    def test_packed_branch_still_resolves_to_the_exact_commit_on_recovery(self):
        wt._git(self.repo, "commit", "-qm", "base", "--allow-empty")
        head = wt._git(self.repo, "rev-parse", "HEAD").strip().decode("ascii")
        wt._git(self.repo, "update-ref", self.ref, head)
        wt._git(self.repo, "pack-refs", "--all")
        self.assertTrue(wt.branch_exists(self.repo, "demo"))
        self.assertFalse(wt.branch_exists(self.repo, "demo2"))
        self.assertEqual(wt.branch_head(self.repo, "demo"), head)
