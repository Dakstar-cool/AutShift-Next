# SPDX-License-Identifier: Apache-2.0
"""Check the complete worker tree before Git can inspect or stage paths."""

import os
from pathlib import Path
import stat
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch


SCRIPTS = Path(__file__).resolve().parents[1] / "skills/autshift/scripts"
with patch.object(sys, "path", [str(SCRIPTS), *sys.path]):
    import worktrees as wt


class SnapshotFileTests(unittest.TestCase):
    def setUp(self):
        self.top = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.target = self.top / "worker"
        (self.target / "src").mkdir(parents=True)
        (self.target / ".git").write_bytes(b"worktree pointer")

    def test_serial_and_parallel_walk_include_ignored_files_and_partial_batch(self):
        names = {f"src/item {i}" for i in range(133)}
        names.update((".gitignore", "src/result.tmp", "tracked"))
        for name in names:
            (self.target / name).write_bytes(b"*.tmp\n" if name == ".gitignore" else b"data")
        for workers in (1, 4):
            with self.subTest(workers=workers):
                self.assertCountEqual(wt._files(self.target, workers=workers), names)

        before = dict.fromkeys(names - {"src/result.tmp"} | {"removed"})
        with patch.object(wt, "_worker_index", return_value=before), \
                patch.object(wt, "_git", return_value=b"tracked\0removed\0") as git:
            self.assertEqual(wt._unstaged(self.target, "a" * 40, before),
                             {"tracked", "removed", "src/result.tmp"})
            self.assertIn("diff", git.call_args.args)

    def test_last_batch_error_stops_snapshot_before_diff_and_add(self):
        # Control enumeration order explicitly. The last, short batch is
        # outstanding when the producer finishes, even with a bounded queue.
        names = [f"file{i}" for i in range(1025)]
        before = dict.fromkeys(names)
        failure = ValueError("invalid final entry")

        def check(batch):
            result = [name for _, name in batch]
            if names[-1] in result:
                raise failure
            return result

        with (patch.object(sys, "platform", "win32"),
              patch.object(os, "process_cpu_count", return_value=4, create=True),
              patch.object(wt, "_source", return_value=self.top),
              patch.object(wt, "_linked"),
              patch.object(wt, "_manifest", return_value=before),
              patch.object(wt, "_worker_index", return_value=before),
              patch.object(wt, "_walk_files", return_value=[(n, n) for n in names]),
              patch.object(wt, "_check_files", check),
              patch.object(wt, "_files", wraps=wt._files) as walk,
              patch.object(wt, "_git") as git):
            with self.assertRaises(ValueError) as raised:
                wt.snapshot(self.top, self.target, "a" * 40, [names[0]])
            self.assertIs(raised.exception, failure)
            walk.assert_called_once_with(self.target, workers=4)
            git.assert_not_called()

    def test_disappearing_last_file_is_not_omitted(self):
        valid = self.target / "tracked"
        valid.touch()
        entries = [(str(valid), str(i)) for i in range(130)]
        missing = str(self.target / "missing")
        entries.append((missing, "missing"))
        with patch.object(wt, "_walk_files", return_value=entries):
            for workers in (1, 4):
                with self.subTest(workers=workers), self.assertRaises(FileNotFoundError) as raised:
                    list(wt._files(self.target, workers=workers))
                self.assertEqual(raised.exception.filename, missing)

    def reject_entry(self, message):
        for workers in (1, 4):
            with self.subTest(workers=workers), self.assertRaisesRegex(ValueError, message):
                list(wt._files(self.target, workers=workers))

    def test_embedded_repository_is_rejected(self):
        marker = self.target / "src" / ".GiT"
        marker.touch()
        self.reject_entry("unsafe worktree entry")
        marker.unlink()
        marker.mkdir()
        self.reject_entry("unsafe worktree entry")

    def test_hard_link_is_rejected(self):
        original = self.top / "original"
        original.touch()
        try:
            os.link(original, self.target / "src" / "link")
        except (NotImplementedError, OSError) as exc:
            self.skipTest(f"hard links unavailable: {exc}")
        self.reject_entry("regular, unlinked")

    def test_directory_symlink_is_rejected(self):
        outside = self.top / "outside"
        outside.mkdir()
        try:
            (self.target / "src" / "link").symlink_to(outside, target_is_directory=True)
        except (NotImplementedError, OSError) as exc:
            self.skipTest(f"symlink creation unavailable: {exc}")
        self.reject_entry("unsafe worktree entry")

    def test_reparse_directory_is_never_descended(self):
        directory = self.target / "src"
        (directory / "secret").touch()
        lstat = os.lstat

        def redirected(path):
            if Path(path) == directory:
                return SimpleNamespace(st_mode=stat.S_IFDIR, st_file_attributes=stat.FILE_ATTRIBUTE_REPARSE_POINT)
            return lstat(path)

        with patch.object(os, "lstat", redirected), patch.object(os, "scandir", wraps=os.scandir) as scan:
            self.reject_entry("unsafe worktree entry")
            self.assertEqual([Path(c.args[0]) for c in scan.call_args_list], [self.target, self.target])
