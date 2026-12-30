# SPDX-License-Identifier: Apache-2.0
"""Bounded read hints for a newly populated Windows worktree."""

import hashlib
import os
from pathlib import Path
import stat
import struct
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import mock_open, patch


SCRIPTS = Path(__file__).resolve().parents[1] / "skills/autshift/scripts"
with patch.object(sys, "path", [str(SCRIPTS), *sys.path]):
    import worktrees as wt


class PrefetchTests(unittest.TestCase):
    def setUp(self):
        self.target = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.admin = self.target / "admin"
        self.admin.mkdir()
        (self.target / "src").mkdir()
        self.index = self.admin / "index"
        self.stamp = 1700000000

    def populate(self, recent, count=1024, folder="src"):
        raw = bytearray(b"DIRC" + struct.pack(">II", 2, count))
        files = {}
        for i in range(count):
            path = f"{folder}/{i:05d}"
            files[path] = (b"100644", b"78" * 20)
            # Include both equal and future timestamps. ctime is deliberately unrelated.
            mtime = self.stamp + (i % 2 if i < recent else -1)
            name = path.encode()
            entry = struct.pack(">8xI12xI12x20sH", mtime, 0o100644, b"x" * 20, len(name)) + name
            raw.extend(entry + bytes(8 - len(entry) % 8))
        self.index.write_bytes(raw + hashlib.sha1(raw, usedforsecurity=False).digest())
        os.utime(self.index, (self.stamp, self.stamp))
        return files

    def hints(self, files, cpus=4, platform="win32"):
        result = []
        with patch.object(sys, "platform", platform), \
                patch.object(os, "process_cpu_count", return_value=cpus, create=True), \
                patch.object(wt, "_read_prefix", result.append):
            wt._prefetch_checkout(self.target, self.admin, files)
        return sorted(result)

    def test_only_recent_entries_in_an_exact_matching_tree(self):
        files = self.populate(64)
        self.assertEqual(self.hints(files), [str(self.target / path) for path in list(files)[:64]])
        files["src/00999"] = (b"100755", b"78" * 20)
        self.assertEqual(self.hints(files), [])
        files = self.populate(64)
        self.index.write_bytes(self.index.read_bytes()[:-1])
        self.assertEqual(self.hints(files), [])

    def test_do_not_schedule_small_or_unsupported_checkouts(self):
        self.assertEqual(self.hints(self.populate(63)), [])
        self.assertEqual(self.hints(self.populate(100, 1023)), [])
        files = self.populate(256)
        self.assertEqual(self.hints(files, platform="linux"), [])
        self.assertEqual(self.hints(files, cpus=1), [])

    def test_no_hints_under_a_redirected_or_unsafe_directory(self):
        for folder in ("NUL", ".git", "../outside", "missing"):
            with self.subTest(folder=folder):
                self.assertEqual(self.hints(self.populate(64, folder=folder)), [])
        files = self.populate(64)
        original = Path.lstat

        def redirected(path):
            if path == self.target / "src":
                return SimpleNamespace(st_mode=stat.S_IFDIR, st_file_attributes=stat.FILE_ATTRIBUTE_REPARSE_POINT)
            return original(path)

        with patch.object(Path, "lstat", redirected):
            self.assertEqual(self.hints(files), [])

    def test_read_budget_is_capped_even_with_spare_cpus(self):
        files = self.populate(4100, 4100)
        self.assertEqual(len(self.hints(files, cpus=32)), 4096)

    def test_unsafe_files_are_skipped_and_read_errors_are_optional(self):
        for mode, links, size, flags in (
                (stat.S_IFLNK, 1, 1, 0), (stat.S_IFREG, 2, 1, 0), (stat.S_IFREG, 1, 65537, 0),
                (stat.S_IFREG, 1, 1, stat.FILE_ATTRIBUTE_REPARSE_POINT),
                (stat.S_IFREG, 1, 1, stat.FILE_ATTRIBUTE_OFFLINE)):
            info = SimpleNamespace(st_mode=mode, st_nlink=links, st_size=size, st_file_attributes=flags)
            with self.subTest(info=info), patch.object(os, "lstat", return_value=info), \
                    patch("builtins.open") as opened:
                wt._read_prefix("unsafe")
                opened.assert_not_called()
        path = self.target / "file"
        path.write_bytes(b"test")
        with patch("builtins.open", mock_open()) as opened:
            wt._read_prefix(path)
            opened().read.assert_called_once_with(4096)
        with patch("builtins.open", side_effect=PermissionError):
            wt._read_prefix(path)
        wt._read_prefix(self.target / "missing")
