# SPDX-License-Identifier: Apache-2.0
"""Count Git inspections and check their boundaries using only disposable local repositories."""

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
    import sources
    import worktrees


@unittest.skipUnless(shutil.which("git"), "requires Git")
class CandidateTests(unittest.TestCase):
    def setUp(self):
        self.temp = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.root = self.temp / "trusted source"
        self.env = {k: v for k, v in os.environ.items() if not k.upper().startswith("GIT_")}
        self.env.update(GIT_OPTIONAL_LOCKS="0", GIT_NO_LAZY_FETCH="1", GIT_ALLOW_PROTOCOL="",
                        GIT_TERMINAL_PROMPT="0", GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL=os.devnull)
        self.run_git = subprocess.run
        self.head = self.init(self.root)

    def git(self, *args, cwd=None):
        cmd = ["git", "-c", "core.hooksPath=" + os.devnull, "-c", "user.name=Test",
               "-c", "user.email=test@example.invalid", *args]
        return self.run_git(cmd, cwd=cwd or self.root, env=self.env, check=True, timeout=30,
                            stdin=subprocess.DEVNULL, capture_output=True,
                            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0)).stdout.strip()

    def init(self, root, *options):
        root.mkdir()
        self.git("init", "-q", "-b", "main", *options, cwd=root)
        (root / "file").write_bytes(b"baseline\n")
        self.git("add", "file", cwd=root)
        self.git("commit", "-qm", "base", cwd=root)
        return self.git("rev-parse", "HEAD", cwd=root).decode("ascii")

    def observe(self, target, *, after=None, reject=None):
        commands = []

        def inspect(argv, **kwargs):
            name = next(arg for arg in argv if arg in ("config", "status", "ls-files", "rev-parse"))
            commands.append(name)
            self.assertIs(kwargs["shell"], False)
            self.assertEqual(kwargs["env"]["GIT_OPTIONAL_LOCKS"], "0")
            self.assertEqual(kwargs["env"]["GIT_ALLOW_PROTOCOL"], "")
            self.assertNotIn("GIT_DIR", kwargs["env"])
            if name == "status":
                for option in ("--branch", "--no-ahead-behind", "--porcelain=v2", "-z",
                               "--untracked-files=all", "--ignore-submodules=none"):
                    self.assertIn(option, argv)
            result = self.run_git(argv, **kwargs)
            if after:
                after(name, result)
            return result

        with patch.object(sources.subprocess, "run", side_effect=inspect):
            if reject is not None:
                with self.assertRaisesRegex(ValueError, reject):
                    worktrees.base(target)
            else:
                self.assertEqual(worktrees.base(target), self.head)
        return commands

    def test_four_processes_for_main_and_detached_linked_checkouts(self):
        linked = self.temp / "linked checkout"
        self.git("worktree", "add", "-q", "--detach", str(linked), "HEAD")
        for root in (self.root, linked):
            with self.subTest(root=root.name):
                index = root / os.fsdecode(self.git("rev-parse", "--git-path", "index", cwd=root))
                previous = index.read_bytes(), index.stat().st_mtime_ns
                with patch.dict(os.environ, GIT_DIR=str(self.temp / "wrong"), GIT_INDEX_FILE="wrong"):
                    commands = self.observe(root)
                self.assertEqual(commands, ["config", "status", "ls-files", "rev-parse"])
                self.assertEqual((index.read_bytes(), index.stat().st_mtime_ns), previous)

    def test_upstream_and_non_ascii_branch_need_no_history_walk(self):
        self.git("branch", "tracking")
        self.git("branch", "-m", "новая-ветка")
        self.git("branch", "--set-upstream-to", "tracking")
        self.git("commit", "--allow-empty", "-qm", "ahead")
        self.head = self.git("rev-parse", "HEAD").decode("ascii")
        self.git("config", "status.showStash", "true")
        self.assertEqual(len(self.observe(self.root)), 4)

    def test_sha256_commit_identity_if_supported_by_git(self):
        source = self.temp / "wide ids"
        source.mkdir()
        try:
            self.git("init", "-q", "--object-format=sha256", cwd=source)
        except subprocess.CalledProcessError:
            self.skipTest("Git lacks SHA-256 support")
        self.git("commit", "--allow-empty", "-qm", "empty tree", cwd=source)
        self.head = self.git("rev-parse", "HEAD", cwd=source).decode("ascii")
        self.assertEqual(len(self.head), 64)
        self.assertEqual(len(self.observe(source)), 4)

    def test_linked_worktree_specific_config_is_inspected(self):
        linked = self.temp / "worker"
        self.git("config", "extensions.worktreeConfig", "true")
        self.git("worktree", "add", "-q", "--detach", str(linked), "HEAD")
        self.git("config", "--worktree", "filter.example.smudge", "disabled", cwd=linked)
        self.assertEqual(self.observe(linked, reject="filters"), ["config"])
        self.assertEqual(len(self.observe(self.root)), 4)

    def test_dirty_local_submodule_cannot_be_ignored(self):
        child = self.root / "dep"
        oid = self.init(child)
        (self.root / ".gitmodules").write_bytes(b'[submodule "dep"]\n\tpath = dep\n\turl = ../dep\n')
        self.git("add", ".gitmodules")
        self.git("update-index", "--add", "--cacheinfo", "160000," + oid + ",dep")
        self.git("commit", "-qm", "pin dependency")
        self.git("config", "submodule.dep.ignore", "all")
        self.head = self.git("rev-parse", "HEAD").decode("ascii")
        self.assertEqual(len(self.observe(self.root)), 4)
        (child / "new").write_bytes(b"local change")
        self.observe(self.root, reject="not clean")

    def test_clean_worktree_with_explicit_equivalent_root_uses_extra_check(self):
        self.git("config", "core.worktree", "..")
        self.assertEqual(self.observe(self.root), ["config", "rev-parse", "status", "ls-files", "rev-parse"])

    def test_different_worktree_or_empty_git_marker_stops_before_status(self):
        nested = self.root / "subdirectory"
        nested.mkdir()
        marker = nested / ".git"
        marker.mkdir()
        self.assertNotIn("status", self.observe(nested, reject="."))
        marker.rmdir()
        marker.touch()
        self.assertNotIn("status", self.observe(nested, reject="."))
        other = self.temp / "other checkout"
        other.mkdir()
        self.git("config", "core.worktree", str(other))
        self.assertNotIn("status", self.observe(self.root, reject="."))

    def test_drivers_in_included_config_stop_before_worktree_access(self):
        self.git("config", "include.path", "extra.config")
        for key in ("filter.demo.smudge", "filter.demo.clean", "filter.demo.process", "merge.demo.driver"):
            with self.subTest(key=key):
                self.git("config", "--file", ".git/extra.config", key, "disabled")
                self.assertEqual(self.observe(self.root, reject="filters"), ["config"])
                self.git("config", "--file", ".git/extra.config", "--unset", key)

    def test_hidden_untracked_staged_and_unstaged_changes_never_pass(self):
        self.git("config", "status.showUntrackedFiles", "no")
        other = self.root / "untracked"
        other.write_bytes(b"new")
        self.observe(self.root, reject="not clean")
        other.unlink()
        for flag, unset in (("--skip-worktree", "--no-skip-worktree"),
                            ("--assume-unchanged", "--no-assume-unchanged")):
            self.git("update-index", flag, "file")
            self.observe(self.root, reject="hides")
            self.git("update-index", unset, "file")
        (self.root / "file").write_bytes(b"changed")
        self.observe(self.root, reject="not clean")
        self.git("add", "file")
        self.observe(self.root, reject="not clean")

    def test_head_moves_after_either_observation_input_are_rejected(self):
        for boundary in ("status", "ls-files"):
            def move(name, result):
                if name == boundary:
                    self.git("commit", "--allow-empty", "-qm", "concurrent change")

            with self.subTest(boundary=boundary):
                calls = self.observe(self.root, after=move, reject="HEAD changed")
                self.assertEqual(calls[-1], "rev-parse")

    def test_unexpected_index_output_cannot_confirm_clean_status(self):
        def corrupt(name, result):
            if name == "ls-files":
                result.stdout = b"H partial data"

        self.observe(self.root, after=corrupt, reject="hides")


class PorcelainTests(unittest.TestCase):
    def test_requires_full_oid_header_and_exact_nul_delimited_branch_records(self):
        for size in (40, 64):
            oid = b"a" * size
            header = b"# branch.oid " + oid + b"\0"
            clean = header + b"# branch.head main\0"
            for data in (clean, header + b"# branch.head (detached)\0",
                         clean + b"# branch.upstream origin/main\0",
                         clean + b"# branch.upstream origin/main\0# branch.ab +0 -0\0",
                         clean + b"# branch.upstream origin/main\0# branch.ab +? -?\0"):
                self.assertEqual(sources._CLEAN_STATUS.fullmatch(data)[1], oid)
            for data in (b"", header, clean[:-1], clean.replace(oid, b"(initial)"),
                         clean.replace(oid, oid[:20]), clean.replace(oid, b"g" * size),
                         clean.replace(header, b""), header + clean, clean + b"# extra\0",
                         clean + b"? # branch.oid hidden\0", clean + b"# branch.ab +0 -0\0",
                         clean + b"1 .M changed\0", clean + b"\0", clean + b"\n"):
                self.assertIsNone(sources._CLEAN_STATUS.fullmatch(data))
