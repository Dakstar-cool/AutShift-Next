# SPDX-License-Identifier: Apache-2.0
"""Verify bounded loose object reads and the normal Git fallback."""

import hashlib
from pathlib import Path
import shutil
import sys
import tempfile
import unittest
from unittest.mock import patch
import zlib


SCRIPTS = Path(__file__).resolve().parents[1] / "skills/autshift/scripts"
with patch.object(sys, "path", [str(SCRIPTS), *sys.path]):
    import worktrees as wt


class ObjectFormatTests(unittest.TestCase):
    def setUp(self):
        self.common = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()

    def store(self, raw, transform=lambda data: data):
        oid = hashlib.sha1(raw, usedforsecurity=False).hexdigest()
        path = self.common / "objects" / oid[:2] / oid[2:]
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(transform(zlib.compress(raw)))
        return oid

    def test_require_exact_header_type_and_size_even_with_matching_hash(self):
        for raw in (b"commit 0", b"commit 1\0", b"tree 0\0", b"commit 00\0", b"commit 1\0ab"):
            with self.subTest(raw=raw), self.assertRaises(ValueError):
                wt._loose_object(self.common, self.store(raw), b"commit")

    def test_truncated_damaged_or_concatenated_streams_fail_closed(self):
        for transform in (lambda data: data[:-1], lambda data: b"bad", lambda data: data * 2):
            oid = self.store(b"tree 0\0", transform)
            with self.assertRaises(ValueError):
                wt._loose_object(self.common, oid, b"tree")

    def test_bounded_inflation_and_empty_tree(self):
        empty = self.store(b"tree 0\0")
        self.assertEqual(wt._loose_object(self.common, empty, b"tree"), b"")
        big = self.store(b"commit 131072\0" + b"x" * 131072)
        self.assertIsNone(wt._loose_object(self.common, big, b"commit"))
        with self.assertRaises(ValueError):
            wt._loose_object(self.common, "../" + "0" * 37, b"tree")


@unittest.skipUnless(shutil.which("git"), "requires Git")
class CommitReadTests(unittest.TestCase):
    def setUp(self):
        self.top = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.repo = self.top / "source"
        self.repo.mkdir()
        self.common = self.repo / ".git"
        wt._git(self.repo, "-c", "init.defaultRefFormat=files", "init", "-q", "-b", "main")
        (self.repo / "file").write_bytes(b"content\n")
        wt._git(self.repo, "add", "file")
        wt._git(self.repo, "commit", "-qm", "base")
        self.base = wt._id_at(self.repo, "rev-parse", "HEAD")
        self.tree = wt._id_at(self.repo, "rev-parse", "HEAD^{tree}")
        self.child = wt._id_at(self.repo, "commit-tree", self.tree, "-p", self.base,
                               "-m", "message\n\nparent fake")
        self.path = self.common / "objects" / self.child[:2] / self.child[2:]

    def verify(self):
        self.enterContext(wt.inspection_scope())
        self.assertEqual(wt.base(self.repo), self.base)

    def assert_batched(self, *commits):
        with patch.object(wt, "_git", wraps=wt._git) as calls:
            result = wt._direct_children(self.repo, self.base, commits)
        self.assertEqual(result, [self.tree] * len(commits))
        calls.assert_called_once()
        self.assertEqual(calls.call_args.args[1:], ("cat-file", "--batch"))

    def test_same_commit_and_binary_tree_as_git_with_no_process_for_one_child(self):
        self.assert_batched(self.child)
        self.verify()
        expected = wt._git(self.repo, "cat-file", "tree", self.tree)
        self.assertEqual(wt._loose_object(self.common, self.tree, b"tree"), expected)
        merge = wt._id_at(self.repo, "commit-tree", self.tree, "-p", self.base, "-p", self.child, "-m", "merge")
        with patch.object(wt, "_git") as calls:
            self.assertEqual(wt._direct_children(self.repo, self.base, [self.child]), [self.tree])
            with self.assertRaisesRegex(ValueError, "parent"):
                wt._direct_children(self.repo, self.base, [merge])
            calls.assert_not_called()

    def test_replacement_by_another_valid_commit_and_missing_object(self):
        self.verify()
        self.assertEqual(wt._direct_children(self.repo, self.base, [self.child]), [self.tree])
        self.path.rename(self.top / "saved")
        with self.assertRaises(ValueError):
            wt._commit_info(self.repo, [self.child])
        other = self.common / "objects" / self.base[:2] / self.base[2:]
        self.path.write_bytes(other.read_bytes())
        with self.assertRaisesRegex(ValueError, "identity"):
            wt._commit_info(self.repo, [self.child])

    def test_unverified_changed_config_multiple_and_large_commits_use_git(self):
        with wt.inspection_scope():
            self.assert_batched(self.child)
        self.verify()
        large = wt._git(self.repo, "commit-tree", self.tree, "-p", self.base,
                        data=b"x" * 131072).strip().decode("ascii")
        self.assert_batched(large)
        self.assert_batched(self.child, large)
        wt._git(self.repo, "config", "example.key", "changed")
        self.assert_batched(self.child)

    def test_repack_between_reads(self):
        self.verify()
        self.assertEqual(wt._direct_children(self.repo, self.base, [self.child]), [self.tree])
        wt._git(self.repo, "update-ref", "refs/heads/worker", self.child)
        wt._git(self.repo, "repack", "-q", "-a", "-d")
        self.assertFalse(self.path.exists())
        self.assert_batched(self.child)
