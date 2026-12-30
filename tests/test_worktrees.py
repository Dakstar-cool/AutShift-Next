# SPDX-License-Identifier: Apache-2.0
"""Use real Git in disposable local repositories, with no network or user config."""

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


class PathTests(unittest.TestCase):
    def test_batch_checks_order_framing_and_full_objects(self):
        first, second = "a" * 40, "b" * 40
        body = b"tree " + b"c" * 40 + b"\n\nmessage\n\nparent fake\n"

        def frame(oid):
            return f"{oid} commit {len(body)}\n".encode() + body + b"\n"

        left, right = frame(first), frame(second)
        with patch.object(wt, "_git", return_value=left + right) as read:
            self.assertTrue(wt.same_tree(Path.cwd(), first, second))
            self.assertEqual(read.call_count, 1)
        for bad in (right + left, left, left + right[:-1], left + right + left,
                    left + right.replace(b"commit", b"blob")):
            with self.subTest(frame=bad), patch.object(wt, "_git", return_value=bad), self.assertRaises(ValueError):
                wt.same_tree(Path.cwd(), first, second)

    def test_exact_paths_only(self):
        names = ["src/file.py", "docs/Δ release.md", ".gitignore"]
        self.assertEqual(wt.validate_paths(names), names)
        for value in ("", ".", "..", "a/../b", "/abs", "C:/abs", "a//b", "a/./b", "src/",
                      "a\\b", "a:stream", "*.txt", "foo?", "[ab]", ".git", "a/.GIT/config",
                      ".git./hooks", ".gitmodules", "git~1/config", "nul.txt", "a/CON", "LPT2",
                      "a/COM¹.txt", "a. ", "foo\nbar", "--help", None):
            with self.subTest(path=value), self.assertRaises(ValueError):
                wt.validate_paths([value])
        for paths in ([], "a", ["a", "a"], ["a", "A"]):
            with self.subTest(paths=paths), self.assertRaises(ValueError):
                wt.validate_paths(paths)


@unittest.skipUnless(shutil.which("git"), "requires Git")
class WorktreeTests(unittest.TestCase):
    def bounded(self, maximum, operation, *args):
        """Count real coordinator launches without asserting host-dependent timings."""
        with patch.object(subprocess, "run", wraps=subprocess.run) as launches:
            result = operation(*args)
        self.assertLessEqual(launches.call_count, maximum, operation.__name__)
        return result

    def git(self, *args, cwd=None):
        result = subprocess.run(
            ["git", "-c", "core.hooksPath=" + os.devnull, "-c", "user.name=Tester",
             "-c", "user.email=tests@example.invalid", *args],
            cwd=cwd or self.repo, env=self.env, check=True, timeout=30,
            stdin=subprocess.DEVNULL, capture_output=True,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        return result.stdout.strip().decode("utf-8")

    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.top = Path(temp.name)
        self.repo = self.top / "source repo"
        self.worker = self.top / "detached worker"
        self.candidate = self.top / "combined tree"
        self.env = {k: v for k, v in os.environ.items() if not k.upper().startswith("GIT_")}
        self.env.update(GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL=os.devnull,
                        GIT_ALLOW_PROTOCOL="", GIT_TERMINAL_PROMPT="0")
        self.repo.mkdir()
        self.git("init", "--quiet", "-b", "main")
        (self.repo / "main.txt").write_bytes(b"baseline\n")
        (self.repo / ".gitignore").write_bytes(b"ignored.*\n")
        self.git("add", ".")
        self.git("commit", "-qm", "base")
        self.rev = self.git("rev-parse", "HEAD")

    @unittest.skipUnless(os.name == "nt", "Windows short path aliases")
    def test_short_temp_path_and_long_git_back_pointer(self):
        import ctypes

        parent = self.top / "temporary folder with long name"
        parent.mkdir()
        buffer = ctypes.create_unicode_buffer(32768)
        size = ctypes.windll.kernel32.GetShortPathNameW(str(parent), buffer, len(buffer))
        self.assertTrue(0 < size < len(buffer))
        short = Path(buffer.value)
        if short == parent.resolve():
            self.skipTest("8.3 aliases disabled on this volume")
        checkout = short / "worker"
        wt.create(self.repo, checkout, self.rev)
        self.assertEqual(wt.base(parent / "worker"), self.rev)
        self.assertEqual(wt._plain(checkout), (parent / "worker").resolve())

    def save(self, target, name, body):
        self.bounded(14, wt.create, self.repo, target, self.rev)
        path = target / name
        path.parent.mkdir(exist_ok=True, parents=True)
        path.write_bytes(body)
        result = self.bounded(27, wt.snapshot, self.repo, target, self.rev, [name])
        self.assertEqual(result["files"], [name])
        self.assertEqual(self.bounded(5, wt.base, target), result["commit"])
        return result["commit"]

    def test_detached_workers_integration_and_create_only_publication(self):
        index = self.repo / ".git/index"
        before = index.read_bytes(), index.stat().st_mtime_ns
        self.git("config", "commit.gpgSign", "true")
        with patch.dict(os.environ, {"GIT_DIR": str(self.top / "bogus"),
                                    "GIT_AUTHOR_NAME": "private name"}):
            first = self.save(self.worker, "main.txt", b"changed\n")
            second = self.save(self.top / "other", "src/new file.txt", b"new\n")
            self.bounded(14, wt.verify_saved, self.repo, self.worker, self.rev, first)
            commit = self.bounded(39, wt.integrate, self.repo, self.candidate, self.rev, [first, second])
            self.assertEqual(wt.base(self.candidate), commit)
            self.assertEqual((self.candidate / "main.txt").read_bytes(), b"changed\n")
            self.assertEqual((self.candidate / "src/new file.txt").read_bytes(), b"new\n")
            self.assertEqual(self.git("show", "-s", "--format=%an %P", commit), "AutShift " + self.rev)
            self.assertIsNone(wt.branch_head(self.repo, "demo"))
            self.assertEqual(self.bounded(18, wt.publish, self.repo, self.candidate, self.rev, commit, "demo"),
                             "refs/heads/autshift/demo")
            self.assertEqual(wt.branch_head(self.repo, "demo"), commit)
            self.assertEqual(wt.confirm_descendant(self.candidate, self.rev, commit), self.rev)
            with self.assertRaises(ValueError):
                wt.confirm_descendant(self.repo, commit, self.rev)
            with self.assertRaises(ValueError):
                wt.publish(self.repo, self.candidate, self.rev, commit, "demo")
        self.assertEqual(self.git("symbolic-ref", "HEAD"), "refs/heads/main")
        self.assertEqual(self.git("rev-parse", "HEAD"), self.rev)
        self.assertEqual((self.repo / "main.txt").read_bytes(), b"baseline\n")
        self.assertEqual((index.read_bytes(), index.stat().st_mtime_ns), before)

    def test_reject_existing_location_dirty_source_and_untrusted_revision(self):
        self.worker.mkdir()
        sentinel = self.worker / "keep"
        sentinel.write_bytes(b"original")
        for target, rev in [(self.worker, self.rev), (self.repo / "nested", self.rev),
                            (self.candidate, "HEAD"), (self.candidate, "0" * 40)]:
            with self.subTest(target=target), self.assertRaises(ValueError):
                wt.create(self.repo, target, rev)
        self.assertEqual(sentinel.read_bytes(), b"original")
        (self.repo / "local").write_bytes(b"preserve")
        with self.assertRaises(ValueError):
            wt.create(self.repo, self.candidate, self.rev)
        self.assertFalse(self.candidate.exists())

    def test_linked_source_uses_git_for_the_shared_directory(self):
        wt.create(self.repo, self.worker, self.rev)
        with patch.object(wt, "_git", wraps=wt._git) as calls:
            wt.create(self.worker, self.candidate, self.rev)
        self.assertIn((wt._plain(self.worker), "rev-parse", "--path-format=absolute", "--git-common-dir"),
                      [call.args for call in calls.call_args_list])
        self.assertEqual(self.git("rev-parse", "HEAD", cwd=self.candidate), self.rev)
        self.assertEqual(self.git("status", "--porcelain", cwd=self.worker), "")

    def test_primary_checkout_validates_both_pointers_without_a_second_git_process(self):
        wt.create(self.repo, self.worker, self.rev)
        root = wt._plain(self.repo)
        with patch.object(wt, "_git", wraps=wt._git) as calls:
            wt._linked(root, self.worker, self.rev)
        self.assertEqual(calls.call_count, 1)
        self.assertIn("--absolute-git-dir", calls.call_args.args)
        admin = Path(self.git("rev-parse", "--absolute-git-dir", cwd=self.worker))
        back = admin / "gitdir"
        original = back.read_bytes()
        try:
            back.write_bytes(str(self.repo / ".git").encode("utf-8"))
            with self.assertRaisesRegex(ValueError, "back-pointer"):
                wt._linked(root, self.worker, self.rev)
        finally:
            back.write_bytes(original)

    def test_clean_linked_read_rejects_moved_or_attached_target_at_same_commit(self):
        wt.create(self.repo, self.worker, self.rev)
        root = wt._plain(self.repo)
        with wt.inspection_scope():
            wt._linked(root, self.worker, self.rev, clean=True)
            with self.assertRaises(ValueError):
                wt._linked(root, self.worker, "0" * 40, clean=True)
            self.git("switch", "-qc", "attached", cwd=self.worker)
            self.assertEqual(self.git("rev-parse", "HEAD", cwd=self.worker), self.rev)
            with self.assertRaisesRegex(ValueError, "detached"):
                wt._linked(root, self.worker, self.rev, clean=True)

    def test_recheck_back_pointer_before_creating_branch(self):
        commit = self.save(self.worker, "main.txt", b"changed")
        admin = Path(self.git("rev-parse", "--absolute-git-dir", cwd=self.worker))
        back = admin / "gitdir"
        original, inspect = back.read_bytes(), wt.sources._linked_head

        def change(*args):
            result = inspect(*args)
            back.write_bytes(str(self.repo / ".git").encode("utf-8"))
            return result

        try:
            with patch.object(wt.sources, "_linked_head", side_effect=change) as read:
                with self.assertRaisesRegex(ValueError, "detached"):
                    wt.publish(self.repo, self.worker, self.rev, commit, "late")
                read.assert_called_once()
            self.assertIsNone(wt.branch_head(self.repo, "late"))
        finally:
            back.write_bytes(original)

    def test_reject_empty_untracked_ignored_and_staged_changes(self):
        wt.create(self.repo, self.worker, self.rev)
        def capture():
            return wt.snapshot(self.repo, self.worker, self.rev, ["main.txt"])
        with self.assertRaises(ValueError):
            capture()
        (self.worker / "main.txt").write_bytes(b"new")
        for name in ("extra", "ignored.txt"):
            extra = self.worker / name
            extra.write_bytes(b"outside")
            with self.subTest(name=name), self.assertRaises(ValueError):
                capture()
            self.assertEqual(extra.read_bytes(), b"outside")
            extra.unlink()
        self.git("add", "main.txt", cwd=self.worker)
        with self.assertRaises(ValueError):
            capture()
        self.assertEqual(self.git("rev-parse", "HEAD", cwd=self.worker), self.rev)

    def test_reject_hard_links(self):
        wt.create(self.repo, self.worker, self.rev)
        linked = self.worker / "shortcut"
        try:
            os.link(self.repo / "main.txt", linked)
        except PermissionError:
            self.skipTest("host prohibits creating the test hard link")
        with self.assertRaises(ValueError):
            wt.snapshot(self.repo, self.worker, self.rev, ["shortcut"])

    def test_reject_hidden_index_and_gitlinks(self):
        wt.create(self.repo, self.worker, self.rev)
        self.git("update-index", "--skip-worktree", "main.txt", cwd=self.worker)
        (self.worker / "new").write_bytes(b"new")
        with self.assertRaises(ValueError):
            wt.snapshot(self.repo, self.worker, self.rev, ["new"])
        self.git("update-index", "--no-skip-worktree", "main.txt", cwd=self.worker)
        for mode, obj in (("160000", self.rev), ("120000", self.git("rev-parse", "HEAD:main.txt"))):
            self.git("update-index", "--add", "--cacheinfo", f"{mode},{obj},link", cwd=self.worker)
            with self.subTest(mode=mode), self.assertRaises(ValueError):
                wt.snapshot(self.repo, self.worker, self.rev, ["new", "link"])

    def test_directory_link_cannot_redirect_an_allowed_file(self):
        wt.create(self.repo, self.worker, self.rev)
        link = self.worker / "redirect"
        try:
            if os.name == "nt":
                import _winapi
                _winapi.CreateJunction(str(self.repo), str(link))
            else:
                link.symlink_to(self.repo, target_is_directory=True)
        except PermissionError:
            self.skipTest("host prohibits creating the test directory link")
        with self.assertRaises(ValueError):
            wt.snapshot(self.repo, self.worker, self.rev, ["redirect/main.txt"])
        self.assertEqual((self.repo / "main.txt").read_bytes(), b"baseline\n")

    def test_attached_or_other_worktree_cannot_be_snapshotted(self):
        wt.create(self.repo, self.worker, self.rev)
        self.git("switch", "-qc", "local", cwd=self.worker)
        (self.worker / "main.txt").write_bytes(b"changed")
        with self.assertRaises(ValueError):
            wt.snapshot(self.repo, self.worker, self.rev, ["main.txt"])
        self.assertEqual(self.git("rev-parse", "local"), self.rev)
        other = self.top / "unrelated"
        other.mkdir()
        self.git("init", "-q", cwd=other)
        with self.assertRaises(ValueError):
            wt.snapshot(self.repo, other, self.rev, ["main.txt"])

    def test_wrong_parent_and_cherry_pick_conflict_preserve_source(self):
        left = self.save(self.worker, "main.txt", b"left\n")
        right = self.save(self.top / "other", "main.txt", b"right\n")
        for commits in ([], [self.rev], [left, self.rev], [left, left], ["HEAD"]):
            with self.subTest(commits=commits), self.assertRaises(ValueError):
                wt.integrate(self.repo, self.candidate, self.rev, commits)
        self.assertFalse(self.candidate.exists())
        with self.assertRaises(ValueError):
            wt.integrate(self.repo, self.candidate, self.rev, [left, right])
        self.assertTrue(self.git("ls-files", "-u", cwd=self.candidate))
        self.assertEqual(wt.base(self.repo), self.rev)
        self.assertEqual((self.worker / "main.txt").read_bytes(), b"left\n")

    def test_candidate_or_source_change_and_invalid_branch_stop_publication(self):
        commit = self.save(self.worker, "main.txt", b"prepared")
        for branch in ("../local", "name/part", "bad name", "bad\nname", ""):
            with self.subTest(branch=branch), self.assertRaises(ValueError):
                wt.publish(self.repo, self.worker, self.rev, commit, branch)
        (self.worker / "after-test").write_bytes(b"dirty")
        with self.assertRaises(ValueError):
            wt.publish(self.repo, self.worker, self.rev, commit, "demo")
        (self.worker / "after-test").unlink()
        self.git("commit", "--allow-empty", "-qm", "new source")
        with self.assertRaises(ValueError):
            wt.publish(self.repo, self.worker, self.rev, commit, "demo")
        self.assertIsNone(wt.branch_head(self.repo, "demo"))
