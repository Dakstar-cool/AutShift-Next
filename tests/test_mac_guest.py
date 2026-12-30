# SPDX-License-Identifier: Apache-2.0
"""Verify the Lima transport contract without opening a VM or reading credentials."""

from contextlib import nullcontext, redirect_stderr, redirect_stdout
from io import BytesIO, StringIO
import json
import os
from pathlib import Path, PurePosixPath
import subprocess
import sys
import unittest
from unittest.mock import patch


SCRIPTS = Path(__file__).resolve().parents[1] / "skills/autshift/scripts"
with patch.object(sys, "path", [str(SCRIPTS), *sys.path]):
    import linux_quota
    import mac_guest


HOST = ["--limactl", "/opt/homebrew/bin/limactl", "--instance", "test-guest"]
DISPATCH = [*HOST, "--guest-dispatcher", "/opt/Aut Shift/dispatcher.py", "--"]
PROBE = [*HOST, "--guest-probe", "/opt/Aut Shift/tests/probe_limits.py", "--"]
DB = ["--db", "/srv/private db/queue.db"]
QUOTA = ["--cgroup-root", "/sys/fs/cgroup/agent.slice"]
CWD = ["--cwd", "/srv/проект 'one' & $HOME"]
CHECK = ["check", *CWD, "--test", "tests/test_gate.py", *QUOTA]
CAPACITY = ["capacity", *CWD, "--codex", "/opt/bin/codex", "--profile", "hybrid", *QUOTA]
LIMITS = {"hard_limits": True, "limit_mode": "linux_cgroup_v2"}
PASSED = {"passed": True, "reason": "passed", "count": 2, "skipped": 0}
FAILED = {"passed": False, "reason": "test_failed", "count": 2, "skipped": 0}
RETRY = [*DB, "retry-checks", "--attempt", "edit", "--stopped", *QUOTA]
MERGE = [*DB, "integrate", "--attempt", "edit", "--branch", "trial", *QUOTA]
SUCCESSES = {
    "check": {**LIMITS, **PASSED},
    "capacity": {**LIMITS, "profile": "hybrid", "codex_reserve_percent": 50,
                 "account": {"known": False, "allowed": False}, "host": {}, "available": {}},
    "integrate": {**LIMITS, "stage": "integrated", "checks": PASSED, "error": None},
    "retry-checks": {**LIMITS, "stage": "passed", "checks": PASSED},
    "start": {**LIMITS, "state": "started", "pid": 42},
    "serve": {**LIMITS, "state": "stopped"},
    "probe": {**LIMITS, "passed": True},
}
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
        failure = {**LIMITS, **FAILED}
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
                body = SUCCESSES.get(args[0], {"state": "ok"})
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

    def test_execution_routes_forward_literal_modes_without_bypassing_guest_cgroups(self):
        for action in ("start", "serve"):
            for mode in ("auto", "direct", "orchestrated"):
                with self.subTest(action=action, mode=mode):
                    args = [*DB, action, *CWD, "--codex", "/opt/bin/codex",
                            "--execution", mode, *QUOTA]
                    self.assertEqual(self.invoke([*DISPATCH, *args], response(SUCCESSES[action]))[0], 0)
                    self.assertEqual(self.run_lima.call_args.args[0][10:], [DISPATCH[-2], *args])
                    self.assertEqual(self.invoke([*DISPATCH, *args, "--reuse-process"]), (2, None))
                    self.run_lima.assert_not_called()
                    if action == "serve":
                        code, _ = self.invoke(["--systemd-user", *DISPATCH, *args[:-2]], response(SUCCESSES[action]))
                        self.assertEqual(code, 0)
                        self.assertEqual(self.run_lima.call_args.args[0][-len(args[:-2]):], args[:-2])
                        self.assertEqual(self.invoke(["--systemd-user", *DISPATCH, *args[:-2],
                                                      "--reuse-process"]), (2, None))
                        self.run_lima.assert_not_called()

    def test_profiles_keep_explicit_or_delegated_guest_quotas(self):
        for action in ("start", "serve", "capacity"):
            for profile in ("night", "autonomous", "hybrid"):
                with self.subTest(action=action, profile=profile):
                    options = [action, *CWD, "--codex", "/opt/bin/codex", "--codex-reserve-percent", "65",
                               "--profile", profile, "--jobs", "1", "--reserve-mib", "5120"]
                    args = options if action == "capacity" else [*DB, *options]
                    receipt = SUCCESSES[action].copy()
                    if action == "capacity":
                        receipt.update(profile=profile, codex_reserve_percent=65)
                    self.assertEqual(self.invoke([*DISPATCH, *args, *QUOTA], response(receipt))[0], 0)
                    self.assertEqual(self.run_lima.call_args.args[0][10:], [DISPATCH[-2], *args, *QUOTA])
                    self.assertEqual(self.invoke([*DISPATCH, *args]), (2, None))
                    self.run_lima.assert_not_called()
                    if action != "start":
                        rc, _ = self.invoke(["--systemd-user", *DISPATCH, *args], response(receipt))
                        self.assertEqual(rc, 0)
                        self.assertEqual(self.run_lima.call_args.args[0][-len(args):], args)

    def test_reject_ambiguous_profiles_before_guest_access(self):
        base = [*DB, "serve", *CWD, "--codex", "/opt/bin/codex", *QUOTA]
        for args in ([*DB, *CAPACITY], [*CAPACITY[:-4], *QUOTA], [*CAPACITY, "--adaptive"],
                     [*CAPACITY, "--token", "private"], [*CAPACITY, "--portable"],
                     [*CAPACITY, "--profile", "night"], [*CHECK, "--profile", "hybrid"],
                     [*base, "--profile", "hybrid --portable"], [*base, "--codex-reserve-percent", "50"],
                     *[[*CAPACITY, "--codex-reserve-percent", value] for value in ("49", "101", "1.5", "1 5")]):
            with self.subTest(args=args):
                self.assertEqual(self.invoke([*DISPATCH, *args]), (2, None))
                self.run_lima.assert_not_called()

    def test_capacity_requires_successful_matching_profile_and_hard_limits(self):
        body = SUCCESSES["capacity"]
        argv = [*DISPATCH, *CAPACITY]
        for change in ({"profile": "night"}, {"codex_reserve_percent": 49}, {"hard_limits": False},
                       {"limit_mode": "portable"}, {"account": {}}, {"host": None}, {"available": None}):
            with self.subTest(change=change):
                self.assertEqual(self.invoke(argv, response(body | change)), (4, None))
        self.assertEqual(self.invoke(argv, response(body, 3)), (3, None))
        self.assertEqual(self.invoke([*argv, "--codex-reserve-percent", "70"], response(body)), (4, None))

    def test_drain_receipts_require_a_real_stop_reason_or_a_live_start_pid(self):
        stopped = {**LIMITS, "state": "stopped"}
        for action in ("start", "serve"):
            argv = [*DISPATCH, *DB, action, *CWD, "--codex", "/opt/bin/codex", *QUOTA]
            for reason in ("empty", "idle", "shutdown", "pending"):
                with self.subTest(action=action, reason=reason):
                    body = {**stopped, "exit_reason": reason}
                    code, receipt = self.invoke([*argv, "--drain"], response(body))
                    self.assertEqual((code, receipt["state"], receipt["exit_reason"]), (0, "stopped", reason))
                    self.assertEqual(self.invoke(argv, response(body)), (4, None))
                    self.assertEqual(self.invoke([*argv, "--drain"], response(body, 3)), (3, None))
            for bad in (stopped, {**stopped, "exit_reason": None}, {**stopped, "exit_reason": "error"},
                        {**stopped, "exit_reason": "empty", "pid": 42},
                        {**SUCCESSES["start"], "exit_reason": "pending"}):
                self.assertEqual(self.invoke([*argv, "--drain"], response(bad)), (4, None))
            if action == "start":
                self.assertEqual(self.invoke([*argv, "--drain"], response(SUCCESSES[action]))[0], 0)

    def test_context_selectors_remain_guest_relative_and_repeatable(self):
        submit = [*CWD, "--prompt-file", "/srv/task.txt", "--plan", "1", "--task", "job", "--attempt", "edit"]
        context = ["--context-file", "src/a b.py", "--context-lines", "src/a b.py:1-3",
                   "--context-lines", "src/a b.py:2-5", "--context-symbol", "src/a b.py:Order.ready",
                   "--context-symbol", "src/другой.py:check", "--context-file", "docs/note.md"]
        edit = ["--allow-file", "src/a b.py", "--test", "tests/test_work.py", "--phase", "repair", "--compact"]
        for action, extra in (("submit", []), ("submit-edit", edit)):
            args = [*DB, action, *submit, *context, *extra]
            with self.subTest(action=action), patch.object(
                    mac_guest.brief_context, "_read", side_effect=AssertionError("read a guest file on Mac")):
                code, _ = self.invoke([*DISPATCH, *args], response({"state": "ok"}))
                self.assertEqual(code, 0)
                self.assertEqual(self.run_lima.call_args.args[0][10:], [DISPATCH[-2], *args])

    def test_unsafe_selectors_and_misplaced_worker_switches_never_reach_lima(self):
        submit = [*CWD, "--prompt-file", "/srv/job.txt", "--plan", "1", "--task", "task", "--attempt", "a"]
        edit = ["submit-edit", *submit, "--allow-file", "a.py", "--test", "tests/test_x.py"]
        worker = ["serve", *CWD, "--codex", "/opt/bin/codex", *QUOTA]
        cases = [
            [*worker, "--execution", "auto --portable"], [*worker, "--execution", "AUTO"],
            [*worker, "--execution", "direct", "--execution", "auto"],
            [*worker, "--reuse-process", "--reuse-process"], [*worker, "--reuse-process", "false"],
            [*worker, "--compact"], [*worker, "--context-file", "a.py"],
            ["submit", *submit, "--compact"], ["submit", *submit, "--reuse-process"],
            [*edit, "--execution", "auto"], [*edit, "--compact", "--compact"],
            [*edit, "--allow-file", "../private"], [*edit, "--check", "pytest:/private.py"],
            [*edit, "--context-file", "x.py", "--context-lines", "X.py:2-3"],
            [*edit, *(["--context-file", "x.py"] * 65)],
        ]
        for key, value in (("--context-file", "/private"), ("--context-file", ".env"),
                           ("--context-file", "a/../private"), ("--context-lines", "a.py:0-2"),
                           ("--context-lines", "../private:1-2"), ("--context-lines", "C:/private:1-2"),
                           ("--context-symbol", ".git/settings.py:private"),
                           ("--context-symbol", "src/a.py:call()"), ("--context-symbol", "a.txt:func")):
            cases.extend([["submit", *submit, key, value], [*edit, key, value]])
        for args in cases:
            with self.subTest(args=args):
                self.assertEqual(self.invoke([*DISPATCH, *DB, *args]), (2, None))
                self.run_lima.assert_not_called()

    def test_transient_user_service_only_wraps_foreground_execution(self):
        names = set()
        for route, args in (
                (PROBE, []), (DISPATCH, CHECK[:-2]), (DISPATCH, CAPACITY[:-2]),
                (DISPATCH, [*DB, "serve", *CWD, "--codex", "/opt/bin/codex"]),
                (DISPATCH, [*DB, "integrate", "--attempt", "edit", "--branch", "trial"]),
                (DISPATCH, [*DB, "retry-checks", "--attempt", "edit", "--stopped"])):
            with self.subTest(args=args):
                action = "probe" if not args else args[2] if args[0] == "--db" else args[0]
                result = self.invoke(["--systemd-user", *route, *args], response(SUCCESSES[action]))
                self.assertEqual(result[0], 0)
                self.assertIs(result[1]["hard_limits"], True)
                command = self.run_lima.call_args.args[0]
                self.assertEqual(command[7:13], ["/usr/bin/systemd-run", "--user", "--quiet",
                                                 "--collect", "--wait", "--pipe"])
                for option in ("--property=Delegate=yes", "--property=DelegateSubgroup=manager",
                               "--expand-environment=no", "--working-directory=/"):
                    self.assertIn(option, command)
                unit, = [arg[7:] for arg in command if arg.startswith("--unit=")]
                self.assertRegex(unit, r"^autshift-[0-9a-f]{32}\.service$")
                self.assertNotIn(unit, names)
                names.add(unit)
                self.assertNotIn("--cgroup-root", command)
                index = command.index("-c")
                self.assertEqual(command[index - 4:index], ["--", "/usr/bin/python3", "-I", "-B"])
                self.assertEqual(command[index + 1:], [mac_guest._SYSTEMD_BOOTSTRAP, unit, route[-2], *args])
                self.assertNotIn(CWD[1], mac_guest._SYSTEMD_BOOTSTRAP)
        # A failed systemd job must never be resubmitted outside the service.
        self.assertEqual(self.invoke(["--systemd-user", *PROBE], response(b"", 5)), (5, None))
        self.assertEqual(self.run_lima.call_count, 2)

    def test_no_user_service_for_start_control_commands_or_explicit_quota_paths(self):
        for args in (PROBE[:-1], [*PROBE, *QUOTA], [*DISPATCH, *CHECK], [*DISPATCH, *DB, "status"],
                     [*DISPATCH, *DB, "start", *CWD, "--codex", "/opt/bin/codex"],
                     [*DISPATCH, *CHECK[:-2], "--portable"], [*DISPATCH, *CHECK[:-2], "--systemd-user"]):
            with self.subTest(args=args):
                self.assertEqual(self.invoke(["--systemd-user", *args]), (2, None))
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

    def test_valid_failures_keep_the_result_even_if_checks_passed_or_never_started(self):
        for args, details in (
                (CHECK, {**FAILED, "reason": "timeout", "count": 0}),
                (RETRY, {"stage": "failed", "error": "test_failed", "checks": FAILED}),
                (RETRY, {"stage": "failed", "error": "checkout_changed", "checks": PASSED}),
                (RETRY, {"stage": "failed", "error": "checkout_changed"}),
                (MERGE, {"stage": "failed", "error": "merge_rejected", "checks": None}),
                (MERGE, {"stage": "failed", "error": "publish_rejected", "checks": PASSED}),
                (MERGE, {"stage": "failed", "error": "test_failed", "checks": FAILED})):
            with self.subTest(details=details):
                body = {**LIMITS, **details}
                code, result = self.invoke([*DISPATCH, *args], response(body, 1))
                self.assertEqual(code, 1)
                self.assertEqual(result, {**body, "host_system": "Darwin", "guest_system": "Linux"})
        # A read-only receipt query succeeds even for a failed operation.
        receipt = {"stage": "failed", "error": "merge_rejected", "checks": None}
        code, result = self.invoke([*DISPATCH, *DB, "integration", "--branch", "trial"], response(receipt))
        self.assertEqual((code, result["stage"]), (0, "failed"))

    def test_service_state_and_pid_must_agree_with_the_request(self):
        for action in ("start", "serve"):
            argv = [*DISPATCH, *DB, action, *CWD, "--codex", "/opt/bin/codex", *QUOTA]
            opposite = "start" if action == "serve" else "serve"
            for body in (LIMITS, SUCCESSES[opposite], {**LIMITS, "state": "starting"}):
                self.assertEqual(self.invoke(argv, response(body)), (4, None))
            self.assertEqual(self.invoke(argv, response(SUCCESSES[action], 255)), (255, None))
            if action == "start":
                for pid in (None, True, 0, 1, -2, "42"):
                    self.assertEqual(self.invoke(argv, response({**SUCCESSES[action], "pid": pid})),
                                     (4, None))

    def test_result_must_match_requested_action_and_real_exit_status(self):
        test_failure = {**LIMITS, **FAILED}
        stage_failure = {**LIMITS, "stage": "failed", "checks": FAILED, "error": "test_failed"}
        for args, action in ((CHECK, "check"), (MERGE, "integrate"), (RETRY, "retry-checks")):
            success = SUCCESSES[action]
            failures = [LIMITS, test_failure, stage_failure]
            if action == "check":
                failures += [{**success, "passed": 1}, {**success, "reason": "timeout"},
                             {**success, "count": 0}, {**success, "skipped": False}]
            else:
                failures += [{**success, "checks": FAILED}, {**success, "checks": None},
                             {**success, "error": "checkout_changed"},
                             SUCCESSES["integrate" if action == "retry-checks" else "retry-checks"]]
            for body in failures:
                with self.subTest(action=action, body=body):
                    self.assertEqual(self.invoke([*DISPATCH, *args], response(body)), (4, None))
            for code in (1, 2, 3, 4, 255):
                with self.subTest(action=action, code=code):
                    self.assertEqual(self.invoke([*DISPATCH, *args], response(success, code)), (code, None))
            failure = test_failure if action == "check" else stage_failure
            self.assertEqual(self.invoke([*DISPATCH, *args], response(failure, 3)), (3, None))

    def test_unconfirmed_or_downgraded_result_never_passes(self):
        for body in (b"private", b"", b"{}\n{}", [], {}, {"passed": True},
                     {**LIMITS, "hard_limits": 1}, {**LIMITS, "limit_mode": "portable"},
                     {**LIMITS, "host_system": "Darwin"}, {**LIMITS, "guest_system": "Linux"},
                     b'{"hard_limits":false,"hard_limits":true,"limit_mode":"linux_cgroup_v2"}'):
            with self.subTest(body=body):
                self.assertEqual(self.invoke([*DISPATCH, *CHECK], response(body)), (4, None))


class UserServiceBootstrap(unittest.TestCase):
    """Run only the fixed bootstrap with simulated procfs, cgroup2 and execv."""

    def setUp(self):
        self.unit = "autshift-" + "a" * 32 + ".service"
        self.path = "/user.slice/user-501.slice/user@501.service/app.slice/" + self.unit
        self.root = PurePosixPath("/sys/fs/cgroup" + self.path)
        self.membership = "0::" + self.path + "/manager\n"
        self.controls = {(1, "cgroup.procs"): "", (2, "cgroup.procs"): str(os.getpid()),
                         (1, "cgroup.controllers"): "pids memory cpu", (1, "cgroup.type"): "domain",
                         (1, "cgroup.subtree_control"): "cpu memory"}
        self.payload = BytesIO()
        self.enterContext(patch.object(sys, "path", sys.path.copy()))
        self.enterContext(patch.object(linux_quota, "_directory", side_effect=lambda path:
                                       nullcontext({self.root: 1, self.root / "manager": 2}[path])))
        self.mount = self.enterContext(patch.object(linux_quota, "_mount_id", return_value=b"71"))
        self.verify_mount = self.enterContext(patch.object(linux_quota, "_check_mount"))
        self.enterContext(patch.object(linux_quota, "_read", side_effect=lambda fd, name: self.controls[fd, name]))
        self.write = self.enterContext(patch.object(linux_quota, "_writer", return_value=nullcontext(self.payload)))
        self.launch = self.enterContext(patch.object(os, "execv"))

    def simulate(self, route=DISPATCH, args=CHECK[:-2]):
        script = route[-2]
        with (patch.object(sys, "argv", ["-c", self.unit, script, *args]),
              patch.object(Path, "resolve", return_value=PurePosixPath(script)),
              patch.object(Path, "read_text", return_value=self.membership)):
            exec(mac_guest._SYSTEMD_BOOTSTRAP, {})

    def test_enables_only_required_controllers_in_own_unit_then_executes(self):
        for route, args in ((DISPATCH, CHECK[:-2]), (PROBE, [])):
            with self.subTest(script=route[-2]):
                self.simulate(route, args)
                self.verify_mount.assert_called_once_with(b"71")
                self.write.assert_called_once_with(1, "cgroup.subtree_control")
                self.assertEqual(self.payload.getvalue(), b"+cpu +memory")
                self.launch.assert_called_once_with("/usr/bin/python3", [
                    "/usr/bin/python3", "-I", "-B", route[-2], *args, "--cgroup-root", str(self.root)])
                self.launch.reset_mock()
                self.write.reset_mock()
                self.verify_mount.reset_mock()
                self.payload.seek(0)
                self.payload.truncate()

    def rejected(self):
        with self.assertRaises(SystemExit) as stopped:
            self.simulate()
        self.assertEqual(stopped.exception.code, 4)
        self.launch.assert_not_called()

    def test_wrong_unit_missing_delegation_or_wrong_membership_prevent_writes(self):
        for value in ("1:cpu:/old", "0::/\n", self.membership.replace(self.unit, "other.service"),
                      "0::/../" + self.unit + "/manager", self.membership * 2, "0::" + self.path):
            with self.subTest(membership=value), patch.object(self, "membership", value):
                self.rejected()
        for fd, name, invalid in ((1, "cgroup.procs", "999"), (2, "cgroup.procs", ""),
                                  (1, "cgroup.type", "threaded"), (1, "cgroup.controllers", "memory"),
                                  (1, "cgroup.controllers", "cpu")):
            with self.subTest(name=name), patch.dict(self.controls, {(fd, name): invalid}):
                self.rejected()
        self.mount.side_effect = [b"71", b"72"]
        self.rejected()
        self.write.assert_not_called()

    def test_denied_write_or_incomplete_readback_never_launches_the_dispatcher(self):
        self.write.side_effect = PermissionError()
        self.rejected()
        self.write.side_effect = None
        self.controls[1, "cgroup.subtree_control"] = "memory"
        self.rejected()


if __name__ == "__main__":
    unittest.main()
