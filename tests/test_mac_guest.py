# SPDX-License-Identifier: Apache-2.0
"""Verify the Lima transport contract without opening a VM or reading credentials."""

from contextlib import redirect_stderr, redirect_stdout
from io import StringIO
import json
import os
from pathlib import Path
import subprocess
import sys
import unittest
from unittest.mock import patch


SCRIPTS = Path(__file__).resolve().parents[1] / "skills/autshift/scripts"
with patch.object(sys, "path", [str(SCRIPTS), *sys.path]):
    import mac_guest


HOST = ["--limactl", "/opt/homebrew/bin/limactl", "--instance", "test-guest"]
DISPATCH = [*HOST, "--guest-dispatcher", "/opt/Aut Shift/dispatcher.py", "--"]
PROBE = [*HOST, "--guest-probe", "/opt/Aut Shift/tests/probe_limits.py", "--"]
DB = ["--db", "/srv/private db/queue.db"]
QUOTA = ["--cgroup-root", "/sys/fs/cgroup/agent.slice"]
CWD = ["--cwd", "/srv/проект 'one' & $HOME"]
CHECK = ["check", *CWD, "--test", "tests/test_gate.py", *QUOTA]
LIMITS = {"hard_limits": True, "limit_mode": "linux_cgroup_v2"}
READY = subprocess.CompletedProcess([], 0, b"autshift-linux\n", b"")


def response(payload, rc=0):
    data = payload if isinstance(payload, bytes) else json.dumps(payload).encode()
    return subprocess.CompletedProcess([], rc, data, b"private diagnostic")


class MacGuestTests(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch.object(sys, "platform", "darwin"))
        self.enterContext(patch.object(os.path, "isfile", return_value=True))
        self.enterContext(patch.object(os.path, "realpath", return_value="/Cellar/lima/bin/limactl"))
        self.enterContext(patch.object(os, "access", return_value=True))
        self.run_lima = self.enterContext(patch.object(subprocess, "run"))

    def invoke(self, argv, reply=None):
        self.run_lima.reset_mock()
        if reply is not None:
            self.run_lima.side_effect = [READY, reply]
        out, err = StringIO(), StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            code = mac_guest.main(argv)
        self.assertNotIn("private", err.getvalue())
        self.assertNotIn("private diagnostic", out.getvalue())
        if not out.getvalue():
            self.assertTrue(err.getvalue())
        return code, json.loads(out.getvalue()) if out.getvalue() else None

    def test_guest_paths_are_single_literal_arguments_without_host_credentials(self):
        env = {"HOME": "/Users/me", "LIMA_HOME": "/Volumes/lima", "OPENAI_API_KEY": "private",
               "PATH": "/untrusted", "SSH_AUTH_SOCK": "private", "LIMA_SHELL_SSH": "private"}
        failure = {**LIMITS, "passed": False, "reason": "test_failed", "count": 2}
        with patch.dict(os.environ, env, clear=True):
            code, result = self.invoke([*DISPATCH, *CHECK], response(failure, 1))
        self.assertEqual(code, 1)
        self.assertEqual(result, {**failure, "guest_system": "Linux", "host_system": "Darwin"})
        first, second = self.run_lima.call_args_list
        prefix = [HOST[1], "shell", "--tty=false", "--workdir", "/", HOST[3], "--",
                  "/usr/bin/python3", "-I", "-B"]
        self.assertEqual(first.args[0], [*prefix, "-"])
        self.assertIn(b"sys.platform", first.kwargs["input"])
        self.assertIn(b"(3, 12)", first.kwargs["input"])
        self.assertEqual(second.args[0], [*prefix, DISPATCH[-2], *CHECK])
        self.assertEqual(second.kwargs["stdin"], subprocess.DEVNULL)
        for invocation in (first, second):
            options = invocation.kwargs
            self.assertFalse(options["shell"])
            self.assertTrue(options["capture_output"] and options["close_fds"])
            self.assertEqual(options["cwd"], "/")
            self.assertEqual(set(options["env"]), {"HOME", "LIMA_HOME", "PATH"})
            self.assertNotIn("/untrusted", options["env"]["PATH"])
            self.assertNotIn("private", repr(invocation))

    def test_all_queue_actions_keep_the_same_guest_ledger(self):
        attempt = ["--attempt", "edit-1"]
        prompt = ["--prompt-file", "/srv/job.txt"]
        submit = [*attempt, *CWD, *prompt, "--plan", "2", "--task", "task-1"]
        worker = [*CWD, "--codex", "/opt/bin/codex", "--jobs", "2", "--allow-edits"]
        branch = ["--branch", "trial"]
        for args in [
                ["submit", *submit], ["submit-edit", *submit, "--allow-file", "fix.py", "--check", "go"],
                ["status"], ["result", *attempt], ["steer", *attempt, *prompt], ["interrupt", *attempt],
                ["shutdown"], ["recover", *attempt, "--stopped"], ["integration", *branch],
                ["recover-integration", *branch], ["start", *worker, *QUOTA], ["serve", *worker, *QUOTA],
                ["retry-checks", *attempt, "--stopped", *QUOTA],
                ["integrate", *branch, *attempt, "--attempt", "edit-2", *QUOTA]]:
            with self.subTest(action=args[0]):
                body = LIMITS if "--cgroup-root" in args else {"state": "ok"}
                code, result = self.invoke([*DISPATCH, *DB, *args], response(body))
                self.assertEqual(code, 0)
                self.assertEqual(result, {**body, "host_system": "Darwin", "guest_system": "Linux"})
                command = self.run_lima.call_args.args[0]
                self.assertEqual(command[5], HOST[3])
                self.assertEqual(command[10:], [DISPATCH[-2], *DB, *args])
                if "--cgroup-root" in args:
                    self.assertEqual(self.invoke([*DISPATCH, *DB, *args[:-2]]), (2, None))
                    self.run_lima.assert_not_called()

    def test_probe_only_accepts_a_delegated_guest_path(self):
        code, result = self.invoke([*PROBE, *QUOTA], response({**LIMITS, "passed": True, "nr_throttled": 8}))
        self.assertEqual(code, 0)
        self.assertEqual(result["nr_throttled"], 8)
        self.assertEqual(result["guest_system"], "Linux")
        self.assertEqual(self.run_lima.call_args.args[0][-3:], [PROBE[-2], *QUOTA])
        failed = {**LIMITS, "passed": False, "hard_limits": False, "failed_stage": "cpu"}
        code, result = self.invoke([*PROBE, *QUOTA], response(failed, 1))
        self.assertEqual(code, 1)
        self.assertFalse(result["hard_limits"])
        self.assertEqual(result["failed_stage"], "cpu")
        self.assertEqual(self.invoke([*PROBE, *QUOTA], response(failed)), (4, None))
        for args in ([], CHECK, [*QUOTA, "--portable"], [*QUOTA, *QUOTA], ["--cgroup-root", "local"]):
            self.assertEqual(self.invoke([*PROBE, *args]), (2, None))
            self.run_lima.assert_not_called()

    def test_invalid_or_ambiguous_routes_never_contact_lima(self):
        for args in [
                [*DISPATCH[:-1], *CHECK], [*DISPATCH, "status"], [*DISPATCH, *DB, *CHECK],
                [*DISPATCH, *DB, "exec", "/bin/sh"], [*DISPATCH, *CHECK[:-2]],
                [*DISPATCH, *CHECK, "--portable"], [*DISPATCH, *CHECK, "--portable=true"],
                [*DISPATCH, *DB, "status", *QUOTA], [*DISPATCH, *CHECK, *QUOTA],
                [*DISPATCH, *CHECK, "--token", "private"], [*DISPATCH, *CHECK, "--", "private"],
                [*DISPATCH, "check", "--cwd", "../local", "--check", "go", *QUOTA],
                [*DISPATCH, "--db", "host.db", "status"], [*DISPATCH, *CHECK[:-1], "//host/dir"],
                [*DISPATCH, *CHECK[:-1], "/a/../b"], [*DISPATCH, *CHECK[:-1], "/bad\npath"],
                [*HOST, "--guest-dispatcher", "/tmp/script.py", "--", *CHECK],
                [*HOST, "--guest-dispatcher", "dispatcher.py", "--", *CHECK],
                [*HOST, "--guest-probe", "/tmp/dispatcher.py", "--", *QUOTA],
                [*HOST, "--preserve-env", "private", *DISPATCH[4:], *CHECK],
                [*HOST, "--instance=other", *DISPATCH[4:], *CHECK],
                ["--limactl", "/bin/bash", *DISPATCH[2:], *CHECK],
                ["--limactl", "limactl", *DISPATCH[2:], *CHECK],
                *[[*HOST[:3], bad, *DISPATCH[4:], *CHECK] for bad in ("--start", "../bad", "x;id", "a b")]]:
            with self.subTest(argv=args):
                self.assertEqual(self.invoke(args), (2, None))
                self.run_lima.assert_not_called()
        with patch.object(sys, "platform", "linux"):
            self.assertEqual(self.invoke([*DISPATCH, *CHECK]), (2, None))
            self.run_lima.assert_not_called()
        with patch.object(os.path, "realpath", return_value="/bin/sh"):
            self.assertEqual(self.invoke([*DISPATCH, *CHECK]), (4, None))
            self.run_lima.assert_not_called()

    def test_transport_failure_never_replays_a_submission(self):
        for failure in (response(b"", 255), response(b"not Linux"), OSError("private"),
                        subprocess.TimeoutExpired(["private"], 30)):
            self.run_lima.side_effect = [failure]
            expected = 255 if getattr(failure, "returncode", 0) else 4
            self.assertEqual(self.invoke([*DISPATCH, *CHECK]), (expected, None))
            self.run_lima.assert_called_once()
        for code in (2, 3, 4, 255):
            self.assertEqual(self.invoke([*DISPATCH, *CHECK], response(b"", code)), (code, None))
            self.assertEqual(self.run_lima.call_count, 2)

    def test_unconfirmed_or_downgraded_result_never_passes(self):
        for body in (b"private", b"", b"{}\n{}", [], {}, {"passed": True},
                     {**LIMITS, "hard_limits": 1}, {**LIMITS, "limit_mode": "portable"},
                     {**LIMITS, "host_system": "Darwin"}, {**LIMITS, "guest_system": "Linux"},
                     b'{"hard_limits":false,"hard_limits":true,"limit_mode":"linux_cgroup_v2"}'):
            with self.subTest(body=body):
                self.assertEqual(self.invoke([*DISPATCH, *CHECK], response(body)), (4, None))


if __name__ == "__main__":
    unittest.main()
