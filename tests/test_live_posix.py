# SPDX-License-Identifier: Apache-2.0
"""Verify the opt-in POSIX review offline. Replace login, process launch and RPCs."""

from contextlib import nullcontext, redirect_stderr, redirect_stdout
from io import StringIO
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch


with patch.object(sys, "path", [str(Path(__file__).resolve().parent), *sys.path]):
    import live_posix as live
    import codex_api
    import process_host


class LivePosixTests(unittest.TestCase):
    def setUp(self):
        self.login = self.enterContext(patch.object(subprocess, "run"))
        self.spawn = self.enterContext(patch.object(subprocess, "Popen", side_effect=AssertionError))
        self.proc = Mock(limits={"cpu_percent": 25, "memory_mib": 2048,
                                 "cpu_hard_cap": False, "memory_enforced": False})
        self.proc.wait.return_value = 0
        self.start = self.enterContext(patch.object(process_host, "limited_process",
                                                    return_value=nullcontext(self.proc)))
        self.enterContext(patch.object(live.dispatcher, "check_worker"))
        self.enterContext(patch.object(sys, "platform", "linux"))
        self.enterContext(patch.object(live.platform, "machine", return_value="aarch64"))
        self.enterContext(patch.dict(os.environ, OPENAI_API_KEY="private-key", CODEX_API_KEY="private-key"))
        self.client = self.enterContext(patch.object(codex_api, "Client")).return_value
        self.client.enabled_servers.return_value = []
        self.client.catalog_model.return_value = "catalog-model"
        self.client.open.return_value = "private-thread"
        self.client.start.return_value = "private-turn"
        self.expected = live.review_case()[1]
        self.answer = json.dumps(self.expected)
        self.client.wait.return_value = {"status": "completed", "text": self.answer}
        self.items = [{"type": "userMessage"}, {"type": "reasoning"},
                      {"type": "agentMessage", "phase": "final_answer", "text": self.answer}]
        self.client.read.return_value = {"id": "private-thread", "turns": [
            {"id": "private-turn", "status": "completed", "items": self.items}]}
        self.base = ["--live", "--codex", "/local/private-bin/codex"]

    def call(self, *args):
        out, err = StringIO(), StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            try:
                status = live.main(list(args))
            except SystemExit as exc:
                status = exc.code
        text = out.getvalue() + err.getvalue()
        self.spawn.assert_not_called()
        for forbidden in ("private-", "planning.py", "insufficient_memory_mib"):
            self.assertNotIn(forbidden, text)
        return status, text

    def test_explicit_opt_in_and_mode_required_before_login(self):
        for args in (self.base, [*self.base[1:], "--portable"], ["--liv", *self.base[1:], "--portable"],
                     [*self.base, "--portable", "--cgroup-root", "/private-value"],
                     [*self.base, "--portable", "--private-argument"]):
            with self.subTest(args=args):
                self.assertEqual(self.call(*args)[0], 2)
        self.login.assert_not_called()
        self.start.assert_not_called()

    def test_unexpected_platform_or_architecture_stops_before_login(self):
        for system, mode in (("win32", ["--portable"]), ("darwin", ["--cgroup-root", "/tmp"]),
                             ("linux", ["--portable", "--expect-arch", "x86_64"])):
            with self.subTest(system=system), patch.object(sys, "platform", system):
                self.assertEqual(self.call(*self.base, *mode)[0], 1)
        self.login.assert_not_called()

    def test_source_pin_and_failed_login_prevent_chat(self):
        with patch.object(live, "SOURCE_SHA256", "0" * 64):
            self.assertEqual(self.call(*self.base, "--portable")[0], 1)
            self.login.assert_not_called()
        self.login.side_effect = subprocess.CalledProcessError(1, ["private-login"])
        status, text = self.call(*self.base, "--portable")
        self.assertEqual((status, json.loads(text)["stage"]), (1, "login_status"))
        self.start.assert_not_called()
        self.client.open.assert_not_called()

    def test_isolated_review_and_output_on_macos(self):
        def inspect_login(argv, **kwargs):
            self.assertEqual(argv, [str(Path(self.base[-1])), "login", "status"])
            self.assertTrue(kwargs["check"])
            self.assertFalse(kwargs["shell"])
            for stream in ("stdin", "stdout", "stderr"):
                self.assertEqual(kwargs[stream], subprocess.DEVNULL)
            self.assertNotIn("OPENAI_API_KEY", os.environ)
            self.assertNotIn("CODEX_API_KEY", os.environ)
            self.assertEqual([p.name for p in kwargs["cwd"].iterdir()], ["planning.py"])

        self.login.side_effect = inspect_login
        with patch.object(sys, "platform", "darwin"):
            status, text = self.call(*self.base, "--portable", "--expect-arch", "arm64", "--timeout", "45")
        self.assertEqual((status, json.loads(text)), (0, {
            "passed": True, "os": "macOS", "arch": "arm64", "review_cases": 2,
            "limit_mode": "portable", "hard_limits": False,
        }))
        self.assertEqual(os.environ["OPENAI_API_KEY"], "private-key")
        cwd = self.login.call_args.kwargs["cwd"]
        self.assertFalse(cwd.exists())
        argv = self.start.call_args.args[0]
        self.assertEqual(argv[argv.index("shell_tool") - 1], "--disable")
        self.client.require_chatgpt.assert_called_once_with()
        self.client.open.assert_called_once_with(str(cwd), model="catalog-model", writable=False)
        self.client.start.assert_called_once()
        prompt = self.client.start.call_args.args[1]
        self.assertIn((live.SCRIPTS / "planning.py").read_text(encoding="utf-8"), prompt)
        self.assertNotIn("private-", prompt)
        self.assertNotIn(str(cwd), prompt)
        self.client.wait.assert_called_once_with("private-thread", "private-turn", 45)
        self.proc.stdin.close.assert_called_once()
        self.proc.wait.assert_called_once_with(timeout=10)

    def test_linux_hard_limits_must_be_effective_before_open(self):
        with tempfile.TemporaryDirectory() as root, patch.object(live.platform, "machine", return_value="x86_64"), \
                patch.object(live.dispatcher, "worker", wraps=live.dispatcher.worker) as worker:
            argv = [*self.base, "--cgroup-root", root, "--expect-arch", "x86_64"]
            status, text = self.call(*argv)
            self.assertEqual((status, json.loads(text)["stage"]), (1, "limits"))
            self.client.open.assert_not_called()
            self.proc.limits.update(cpu_hard_cap=True, memory_enforced=True)
            status, text = self.call(*argv)
            self.assertEqual((status, json.loads(text)["hard_limits"]), (0, True))
            job = worker.call_args.args[0]
            self.assertEqual((job.portable, job.cgroup_root), (False, Path(root)))

    def test_refuse_tool_use_or_mismatched_history(self):
        self.items.append({"type": "commandExecution", "command": "private-command"})
        self.assertEqual(self.call(*self.base, "--portable")[0], 1)
        self.items.pop()
        self.client.read.return_value["turns"][0]["id"] = "private-other-turn"
        self.assertEqual(self.call(*self.base, "--portable")[0], 1)

    def test_exact_answer_required_and_no_untrusted_text_in_errors(self):
        for answer in ("private-error", "{}", self.answer.replace("true", "1", 1),
                       self.answer.replace("start", "wait", 1), '{"fresh":[],' + self.answer[1:]):
            with self.assertRaises((ValueError, RuntimeError)):
                live.verify_answer(answer, self.expected)
        self.client.wait.return_value["text"] = self.items[-1]["text"] = "private-error"
        status, text = self.call(*self.base, "--portable")
        self.assertEqual((status, json.loads(text)["stage"]), (1, "review"))


if __name__ == "__main__":
    unittest.main()
