# SPDX-License-Identifier: Apache-2.0
"""Compare in-process index checks to Git on real linked checkouts."""

import hashlib
from pathlib import Path
import shutil
import struct
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch


SCRIPTS = Path(__file__).resolve().parents[1] / "skills/autshift/scripts"
with patch.object(sys, "path", [str(SCRIPTS), *sys.path]):
    import worktrees as wt


def index(*names, flags=0, mode=0o100644, extension=b""):
    raw = b"DIRC" + struct.pack(">II", 2, len(names))
    for name in names:
        entry = struct.pack(">24xI12x20sH", mode, b"x" * 20, flags | len(name)) + name
        raw += entry + bytes(8 - len(entry) % 8)
    raw += extension
    return raw + hashlib.sha1(raw, usedforsecurity=False).digest()


class IndexTests(unittest.TestCase):
    def test_exact_name_padding_lengths_and_modes(self):
        names = [b"a" * n for n in range(1, 21)]
        parse = wt.sources._plain_index
        self.assertEqual(list(parse(index(*names))), [name.decode() for name in names])
        self.assertEqual(parse(index(b"bin/x", mode=0o100755))["bin/x"], (b"100755", b"78" * 20))

    def test_unsupported_or_corrupt_data_never_proves_visibility(self):
        parse = wt.sources._plain_index
        good = index(b"file")
        cases = [None, b"", good[:-1], good + b"x", good[:-1] + bytes([good[-1] ^ 1]),
                 index(b"file", mode=0o120000), index(b"file", mode=0o160000),
                 index(b"z", b"a"), index(b"a", b"a"), index(b"../escape"), index(b".git/config"),
                 index(b"a/\0b"), index(b"a" * 4095), index(b"file", extension=b"TREE\0\0\0\x01"),
                 index(b"file", extension=b"link\0\0\0\0"), index(b"file", extension=b"sdir\0\0\0\0")]
        for flag in (0x1000, 0x2000, 0x3000, 0x4000, 0x8000):
            cases.append(index(b"file", flags=flag))
        for i, raw in enumerate(cases):
            with self.subTest(case=i):
                self.assertIsNone(parse(raw))


@unittest.skipUnless(shutil.which("git"), "requires Git")
class LinkedIndexTests(unittest.TestCase):
    def setUp(self):
        self.top = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.repo = self.top / "source"
        self.worker = self.top / "worker"
        self.repo.mkdir()
        self.git = lambda *args: wt._git(self.repo, *args)
        self.git("-c", "init.defaultRefFormat=files", "init", "-q", "-b", "main")
        self.git("config", "index.version", "2")
        folder = self.repo / "links"
        folder.mkdir()
        for i in range(140):
            (folder / f"part {i}.txt").write_bytes(f"value {i}\n".encode())
        self.git("add", "links")
        self.git("commit", "-qm", "base")
        self.revision = wt._id_at(self.repo, "rev-parse", "HEAD")

    def checkout(self):
        self.enterContext(wt.inspection_scope())
        wt.create(self.repo, self.worker, self.revision)

    def test_large_index_matches_git_even_with_link_in_path(self):
        expected = wt._manifest(self.repo)
        with patch.object(subprocess, "run", wraps=subprocess.run) as calls:
            self.checkout()
            self.assertEqual(wt._worker_index(self.worker), expected)
        commands = [call.args[0] for call in calls.call_args_list]
        self.assertFalse(any("ls-files" in cmd for cmd in commands))
        self.assertEqual(sum("status" in cmd for cmd in commands), 2)
        self.assertEqual(wt._manifest(self.worker), expected)

    def test_fresh_status_and_local_directory_cache_override(self):
        for configured in (False, True):
            if configured:
                self.git("config", "core.fsCache", "false")
            with wt.inspection_scope(), patch.object(subprocess, "run", wraps=subprocess.run) as calls:
                self.assertEqual(wt.base(self.repo), self.revision)
                extra = self.repo / "links" / "untracked"
                extra.write_bytes(b"new")
                with self.assertRaisesRegex(ValueError, "not clean"):
                    wt.base(self.repo)
                extra.unlink()
            commands = [call.args[0] for call in calls.call_args_list if "status" in call.args[0]]
            self.assertEqual(len(commands), 2)
            for cmd in commands:
                self.assertEqual("core.fscache=true" in cmd, sys.platform == "win32" and not configured)
                self.assertIn("core.fsmonitor=false", cmd)
                self.assertIn("core.untrackedCache=false", cmd)

    def test_new_staged_data_and_flags_are_never_hidden(self):
        self.checkout()
        name = "links/part 9.txt"
        (self.worker / name).write_bytes(b"edited\n")
        wt._git(self.worker, "add", name)
        self.assertEqual(wt._worker_index(self.worker), wt._manifest(self.worker))
        with self.assertRaisesRegex(ValueError, "worker changed"):
            wt.snapshot(self.repo, self.worker, self.revision, [name])
        wt._git(self.worker, "update-index", "--assume-unchanged", name)
        with self.assertRaisesRegex(ValueError, "flags"):
            wt._worker_index(self.worker)

    def test_mutation_while_reading_index_aborts(self):
        self.checkout()
        parse = wt.sources._plain_index
        changed = False

        def intervene(data):
            nonlocal changed
            files = parse(data)
            if not changed:
                changed = True
                wt._git(self.worker, "update-index", "--assume-unchanged", "links/part 1.txt")
            return files

        with patch.object(wt.sources, "_plain_index", side_effect=intervene), self.assertRaises(ValueError):
            wt._worker_index(self.worker)
        self.assertTrue(changed)

    def test_compressed_paths_and_changed_config_fall_back_to_git(self):
        self.checkout()
        expected = wt._manifest(self.worker)
        wt._git(self.worker, "update-index", "--index-version=4")
        with patch.object(wt, "_manifest", wraps=wt._manifest) as fallback:
            self.assertEqual(wt._worker_index(self.worker), expected)
            wt._git(self.worker, "update-index", "--index-version=2")
            self.git("config", "user.name", "Changed")
            self.assertEqual(wt._worker_index(self.worker), expected)
            self.assertEqual(fallback.call_count, 2)
