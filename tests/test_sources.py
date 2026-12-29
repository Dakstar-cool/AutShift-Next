# SPDX-License-Identifier: Apache-2.0
"""Offline tests with synthetic notifications and disposable local Git repositories."""

import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch


ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "skills/autshift/scripts"))
try:
    import sources
finally:
    sys.path.pop(0)


class TurnTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.path = Path(temp.name) / "turn.json"
        self.example = ROOT / "examples/shift/turn.json"
        self.event = json.loads(self.example.read_text(encoding="utf-8"))
        self.item = self.event["params"]["turn"]

    def read(self, raw=None):
        self.path.write_bytes(json.dumps(self.event).encode() if raw is None else raw)
        return sources.read_turn(self.path, thread="thread-1", turn="turn-1")

    def test_terminal_status_and_forward_compatible_fields(self):
        self.assertEqual(sources.read_turn(self.example, thread="thread-1", turn="turn-1"), "completed")
        self.item["extra"] = {"untrusted": "ignored"}
        self.item["items"] = [{"type": "agentMessage", "text": "failed"}]
        self.assertEqual(self.read(), "completed")
        for status in ("interrupted", "failed"):
            self.item.update(status=status, error={"message": "private text"})
            self.assertEqual(self.read(), status)
            self.item["error"] = None
            self.assertEqual(self.read(), status)

    def test_wrong_identity_status_and_error(self):
        for obj, key, wrong in [
            (self.event, "method", "turn/started"), (self.event, "params", []),
            (self.event["params"], "threadId", "thread-2"), (self.event["params"], "turn", None),
            (self.item, "id", "turn-2"), (self.item, "status", "inProgress"),
            (self.item, "status", {}), (self.item, "error", {"message": "private text"}),
            (self.item, "error", False),
        ]:
            with self.subTest(key=key, wrong=wrong):
                old = obj[key]
                obj[key] = wrong
                with self.assertRaises(ValueError) as caught:
                    self.read()
                self.assertNotIn("private text", str(caught.exception))
                obj[key] = old
        self.event["id"] = None
        with self.assertRaises(ValueError):
            self.read()
        del self.event["id"]
        del self.item["id"]
        with self.assertRaises(ValueError):
            self.read()

    def test_malformed_documents_and_missing_file(self):
        with self.assertRaises(ValueError):
            sources.read_turn(self.path, thread="thread-1", turn="turn-1")
        raw = json.dumps(self.event).encode()
        duplicate = raw.replace(b'"status":', b'"status":"failed","status":')
        for bad in (b"[]", b"{", b"\xff", raw + b"\n" + raw, duplicate,
                    b'{"bad": NaN,' + raw[1:], raw.ljust(1024 * 1024 + 1)):
            with self.assertRaises(ValueError):
                self.read(bad)


@unittest.skipUnless(shutil.which("git"), "Git is required for checkout tests")
class CheckoutTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.top = Path(temp.name)
        self.root = self.top / "trusted checkout"
        self.env = {k: v for k, v in os.environ.items() if not k.upper().startswith("GIT_")}
        self.env.update(GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL=os.devnull,
                        GIT_ALLOW_PROTOCOL="file", GIT_TERMINAL_PROMPT="0")

    def git(self, *args, cwd=None):
        return subprocess.check_output(
            ["git", "-c", "user.name=AutShift test", "-c", "user.email=test@example.invalid",
             "-c", "core.hooksPath=" + os.devnull, *args],
            cwd=cwd or self.root, env=self.env, stderr=subprocess.PIPE,
            stdin=subprocess.DEVNULL, timeout=30,
        ).strip().decode("ascii")

    def repository(self, root):
        root.mkdir()
        self.git("init", "--quiet", cwd=root)
        (root / "file").write_text("baseline", encoding="utf-8")
        self.git("add", "file", cwd=root)
        self.git("commit", "--quiet", "-m", "baseline", cwd=root)

    def test_only_clean_root_returns_full_commit_and_leaves_index_unchanged(self):
        self.repository(self.root)
        head = self.git("rev-parse", "HEAD")
        index = self.root / ".git/index"
        before = index.read_bytes(), index.stat().st_mtime_ns
        with patch.dict(os.environ, {"GIT_DIR": str(self.top / "wrong")}):
            self.assertEqual(sources.git_candidate(self.root), head)
        self.assertEqual((index.read_bytes(), index.stat().st_mtime_ns), before)
        (self.root / "sub").mkdir()
        with self.assertRaises(ValueError):
            sources.git_candidate(self.root / "sub")
        self.git("config", "status.showUntrackedFiles", "no")
        (self.root / "sub" / "new").write_text("private", encoding="utf-8")
        with self.assertRaises(ValueError):
            sources.git_candidate(self.root)
        self.git("add", "sub/new")
        with self.assertRaises(ValueError):
            sources.git_candidate(self.root)

    def test_no_repository_and_unborn_head(self):
        self.root.mkdir()
        with self.assertRaises(ValueError):
            sources.git_candidate(self.root)
        self.git("init", "--quiet")
        with self.assertRaises(ValueError):
            sources.git_candidate(self.root)

    def test_unstaged_and_hidden_changes(self):
        self.repository(self.root)
        (self.root / "file").write_text("different content", encoding="utf-8")
        with self.assertRaises(ValueError):
            sources.git_candidate(self.root)
        self.git("update-index", "--assume-unchanged", "file")
        with self.assertRaises(ValueError):
            sources.git_candidate(self.root)

    def test_dirty_local_submodule_even_if_configured_to_ignore_it(self):
        self.repository(self.root)
        # A local worktree plus a gitlink exercises Git's submodule checks without
        # cloning, invoking git-submodule's shell wrapper or requiring transport.
        child = self.root / "dep"
        self.repository(child)
        (self.root / ".gitmodules").write_text(
            '[submodule "dep"]\n\tpath = dep\n\turl = ../dep\n', encoding="utf-8")
        self.git("add", ".gitmodules")
        oid = self.git("rev-parse", "HEAD", cwd=child)
        self.git("update-index", "--add", "--cacheinfo", "160000," + oid + ",dep")
        self.git("commit", "--quiet", "-m", "pin dependency")
        self.git("config", "submodule.dep.ignore", "all")
        self.assertEqual(sources.git_candidate(self.root), self.git("rev-parse", "HEAD"))
        (self.root / "dep" / "new").write_text("local only", encoding="utf-8")
        with self.assertRaises(ValueError):
            sources.git_candidate(self.root)

    def test_filter_configuration_and_timeouts_fail_closed(self):
        self.repository(self.root)
        self.git("config", "filter.custom.clean", "unused")
        with self.assertRaises(ValueError):
            sources.git_candidate(self.root)
        with patch("subprocess.run", side_effect=subprocess.TimeoutExpired("git", 15)):
            with self.assertRaises(ValueError):
                sources.git_candidate(self.root)

    def test_head_moved_between_observations(self):
        self.repository(self.root)
        run = subprocess.run

        def move_after_status(args, **kwargs):
            result = run(args, **kwargs)
            if "status" in args:
                run(["git", "-c", "user.name=AutShift test", "-c", "user.email=test@example.invalid",
                     "commit", "--quiet", "--allow-empty", "-m", "concurrent change"],
                    cwd=self.root, env=self.env, check=True, timeout=15)
            return result

        with patch("subprocess.run", side_effect=move_after_status):
            with self.assertRaisesRegex(ValueError, "HEAD changed"):
                sources.git_candidate(self.root)
