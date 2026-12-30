# SPDX-License-Identifier: Apache-2.0
"""Exercise quota routing with temporary ledgers and no delegated permissions."""

from contextlib import nullcontext, redirect_stderr, redirect_stdout
from io import BytesIO, StringIO
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch


SCRIPTS = Path(__file__).resolve().parents[1] / "skills/autshift/scripts"
with patch.object(sys, "path", [str(SCRIPTS), *sys.path]):
    import background
    import build_profiles
    import codex_api
    import dispatcher as cli
    import dispatch_queue as queue
    import edit_jobs
    import integration
    import ledger
    import linux_quota
    import process_host
    import test_runner
    import worktrees


MODE = "linux_cgroup_v2"


class QuotaDispatch(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.repo = root / "checkout"
        self.repo.mkdir()
        self.db = root / "queue.db"
        self.domain = root / "delegated group"
        self.quota = ["--cgroup-root", str(self.domain)]
        self.worker = ["--cwd", str(self.repo), "--codex", str(root / "codex"), *self.quota]
        self.home = root / "codex-home"
        self.home.mkdir()
        simulated = SimpleNamespace(name="posix", environ={"CODEX_HOME": str(self.home)})
        self.enterContext(patch.object(cli, "os", simulated))
        self.enterContext(patch.object(sys, "platform", "linux"))
        self.spawn = self.enterContext(patch.object(process_host, "limited_process"))
        self.proc = self.spawn.return_value.__enter__.return_value
        self.proc.wait.return_value = 0

    def initialize(self, resources=None):
        plan = {"v": 1, "plan": 1, "goal": "api", "tasks": [
            {"id": "api", "priority": 1, "resources": resources or {}, "required": ["review"], "depends_on": []}]}
        with ledger.session(self.db, initialize=True) as store:
            store.apply(plan)
            queue.setup(store, self.repo)

    def argv(self, *args):
        db = [] if args[0] == "check" else ["--db", str(self.db)]
        return patch.object(sys, "argv", ["dispatcher.py", *db, *args])

    def invoke(self, *args, expected=0):
        out, err = StringIO(), StringIO()
        with self.argv(*args), redirect_stdout(out), redirect_stderr(err):
            try:
                status = cli.main()
            except SystemExit as exc:
                status = exc.code
        self.assertEqual(status, expected, err.getvalue())
        if expected:
            self.assertTrue(err.getvalue())
            self.assertEqual(out.getvalue(), "")
            return
        data = json.loads(out.getvalue())
        self.assertEqual(data["limit_mode"], MODE)
        self.assertIs(data["hard_limits"], True)
        return data

    def test_platform_and_mode_must_agree_before_preflight(self):
        self.db.touch()
        check = ["check", "--cwd", str(self.repo), "--test", "go"]
        for system, platform in (("nt", "win32"), ("posix", "darwin"), ("posix", "linux")):
            with (self.subTest(platform=platform), patch.object(cli.os, "name", system),
                  patch.object(sys, "platform", platform)):
                for args in (check, ["serve", *self.worker[:-2]], ["start", *self.worker[:-2]],
                             ["integrate", "--branch", "trial", "--attempt", "edit"],
                             ["retry-checks", "--attempt", "edit", "--stopped"]):
                    self.invoke(*args, *self.quota, "--portable", expected=2)
                    if platform != "linux":
                        self.invoke(*args, *self.quota, expected=2)
        for bad in (Path("relative"), self.domain / ".." / "outside"):
            self.invoke(*check, "--cgroup-root", str(bad), expected=2)
        self.spawn.assert_not_called()
        self.assertEqual(self.db.stat().st_size, 0)

    def test_check_passes_the_same_quota_to_preflight_unittest_and_native_test(self):
        tests = self.repo / "tests"
        tests.mkdir()
        (tests / "test_api.py").touch()
        (tests / "api.mjs").touch()
        frame = test_runner._FRAME.pack(0, 1, 0)
        pipes = SimpleNamespace(set_blocking=Mock(), read=Mock(return_value=frame))
        with (patch.object(test_runner, "os", pipes),
              patch.object(build_profiles, "_tool", return_value="/usr/bin/node"),
              patch.object(process_host, "capture_tail", return_value=(0, b"1 0 0"))):
            result = self.invoke("check", "--cwd", str(self.repo), *self.quota,
                                 "--test", "tests/test_api.py", "--check", "node:tests/api.mjs",
                                 "--cpu-percent", "37", "--memory-mib", "543")
        self.assertTrue(result["passed"])
        self.assertEqual(result["count"], 2)
        preflight, unit, native = self.spawn.call_args_list
        self.assertIn("-S", preflight.args[0])
        self.assertIn("--worker", unit.args[0])
        self.assertEqual(native.args[0][0], "/usr/bin/node")
        self.assertIs(native.kwargs["merge_stderr"], True)
        for invocation in (preflight, unit, native):
            self.assertEqual(invocation.kwargs["cgroup_root"], self.domain)
            self.assertEqual(invocation.args[2:], (37, 543))

    def test_start_keeps_root_in_serve_and_in_both_worker_launches(self):
        self.initialize()
        (self.home / "config.toml").write_bytes(b"[mcp_servers.local]\nenabled=true\n")

        def ready(argv, **kwargs):
            with ledger.session(self.db) as store:
                queue.begin(store, argv[argv.index("--token") + 1])
            return Mock()

        with (patch.object(background, "os", SimpleNamespace(name="posix")),
              patch.object(background, "_posix_path", side_effect=lambda path, **kw: str(path)),
              patch.object(subprocess, "Popen", side_effect=ready) as launch):
            result = self.invoke("start", *self.worker, "--jobs", "2",
                                 "--cpu-percent", "41", "--memory-mib", "1025")
        self.assertEqual(result["state"], "started")
        self.assertEqual(self.spawn.call_args.args[2:], (20, 512))
        launch.assert_called_once()
        self.assertTrue(launch.call_args.kwargs["start_new_session"])
        argv = launch.call_args.args[0]
        self.assertNotIn("--portable", argv)
        with patch.object(sys, "argv", argv[3:]):
            args = cli.cli()
        self.assertEqual((args.action, args.cgroup_root), ("serve", self.domain))
        with patch.object(codex_api, "Client") as client:
            client.return_value.enabled_servers.side_effect = [["docs"], []]
            with cli.worker(args) as (proc, _):
                self.assertIs(proc, self.proc)
        self.assertEqual(self.spawn.call_count, 3)
        first, retry = self.spawn.call_args_list[1:]
        for invocation in (first, retry):
            self.assertIn("mcp_servers.local.enabled=false", invocation.args[0])
        self.assertNotIn("mcp_servers.docs.enabled=false", first.args[0])
        self.assertIn("mcp_servers.docs.enabled=false", retry.args[0])
        for invocation in self.spawn.call_args_list:
            self.assertEqual(invocation.kwargs["cgroup_root"], self.domain)

    def test_declared_cpu_is_checked_against_the_available_cpu_set(self):
        self.initialize({"cpu": 1})
        edit = SimpleNamespace(db=self.db, task="api", attempt="edit", plan=1, model=None,
                               allow_file=["api.py"], test=["tests/test_api.py"])
        with ledger.session(self.db) as store:
            edit_jobs.submit(store, edit, "update", "a" * 40)
            queue.reserve(store, "service")
            queue.begin(store, "service")
            with (patch.object(queue.os, "cpu_count", return_value=8),
                  patch.object(queue.os, "sched_getaffinity", create=True, return_value={1, 3})):
                with self.assertRaisesRegex(ledger.Conflict, "declared task requirements"):
                    queue.take(store, "service", 49, 512, 1, True)
                self.assertEqual(queue.take(store, "service", 50, 512, 1, True)["attempt"], "edit")

    def test_interrupted_edit_retry_and_joint_checks_keep_the_delegation(self):
        self.initialize()
        base, snapshot, candidate = "a" * 40, "b" * 40, "c" * 40
        edit = SimpleNamespace(db=self.db, task="api", attempt="edit", plan=1, model=None,
                               allow_file=["api.py"], test=["tests/test_api.py"])
        with ledger.session(self.db) as store:
            edit_jobs.submit(store, edit, "update", base)
            queue.reserve(store, "service")
            queue.begin(store, "service")
            work = queue.take(store, "service", 17, 512, 1, True)
            limits = {"cpu_percent": 17, "memory_mib": 512, "limit_mode": MODE}
            queue.opened(store, "edit", "thread", limits, "model")
            queue.bind(store, "edit", "thread", "turn")
        target = Path(work["edit"]["worktree"])
        with self.argv("serve", *self.worker, "--cpu-percent", "17", "--memory-mib", "512"):
            args = cli.cli()
        snap = {"commit": snapshot, "files": ["api.py"]}
        with (patch.object(worktrees, "snapshot", return_value=snap),
              patch.object(test_runner, "run", side_effect=KeyboardInterrupt) as interrupted,
              self.assertRaises(KeyboardInterrupt)):
            edit_jobs.check(args, work, {"status": "completed", "text": "finished"})
        self.assertEqual(interrupted.call_args.kwargs["cgroup_root"], self.domain)
        with ledger.session(self.db) as store:
            queue.uncertain(store, "edit", "checks/KeyboardInterrupt")
        retry = ["retry-checks", "--attempt", "edit", "--stopped", "--timeout", "8"]
        with (patch.object(worktrees, "base", side_effect=lambda path: snapshot if path == target else base),
              patch.object(test_runner, "run", return_value={"passed": True}) as run):
            self.invoke(*retry, "--portable", expected=3)
            run.assert_not_called()
            # A startup timeout must leave the interrupted snapshot retryable.
            with patch.object(self.proc, "wait", side_effect=subprocess.TimeoutExpired("probe", 10)):
                self.invoke(*retry, *self.quota, expected=4)
            self.assertEqual(self.spawn.call_args.args[2:], (17, 512))
            self.assertEqual(self.spawn.call_args.kwargs["cgroup_root"], self.domain)
            run.assert_not_called()
            self.assertEqual(self.invoke(*retry, *self.quota)["stage"], "passed")
            run.assert_called_once_with(target, edit.test, 17, 512, 8, cgroup_root=self.domain)
            with (patch.object(worktrees, "branch_exists", return_value=False) as exists,
                  patch.object(worktrees, "branch_head", return_value=candidate) as read_ref,
                  patch.object(worktrees, "integrate", return_value=candidate),
                  patch.object(worktrees, "publish") as publish):
                result = self.invoke("integrate", "--branch", "trial", "--attempt", "edit", *self.quota)
            exists.assert_called_once()
            read_ref.assert_called_once()
            self.assertEqual(result["stage"], "integrated")
            self.assertEqual(run.call_count, 2)
            self.assertEqual(run.call_args.kwargs["cgroup_root"], self.domain)
            self.assertEqual(run.call_args.args[0], Path(result["worktree"]))
            publish.assert_called_once()


class GateTests(unittest.TestCase):
    def test_early_exit_is_not_a_membership_confirmation(self):
        quota, gate = Mock(), Mock()
        with (patch.object(process_host, "_receive", return_value=(125, 0)),
              self.assertRaisesRegex(OSError, "bootstrap")):
            process_host._PosixWorker(Mock(), -1, ["unused"], 25, 128, quota, gate)
        quota.verify.assert_not_called()
        gate.write.assert_not_called()

    def test_rejected_membership_never_writes_to_the_exec_gate(self):
        quota = linux_quota._Quota(Path.cwd(), -1, 25000, 128 << 20)
        gate = Mock()
        pid = os.getpid() + 1
        with (patch.object(process_host, "_receive", return_value=(pid, -1)),
              patch.object(linux_quota, "_read", return_value=""),
              patch.object(linux_quota, "_writer", return_value=BytesIO()),
              patch.object(quota, "verify", side_effect=PermissionError) as verify,
              self.assertRaises(PermissionError)):
            process_host._PosixWorker(Mock(), -1, ["unused"], 25, 128, quota, gate)
        verify.assert_called_once_with(pid)
        gate.write.assert_not_called()

    @unittest.skipUnless(sys.platform == "linux", "real Linux session, simulated controls")
    def test_failed_verification_stops_a_real_waiting_process_before_exec(self):
        # Replace only the kernel control files with ordinary, private files.
        root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        fd = os.open(root, os.O_RDONLY | os.O_DIRECTORY)
        self.addCleanup(os.close, fd)
        for name, value in {"cgroup.type": "domain", "cgroup.kill": "", "cpu.max": "",
                            "memory.max": "", "memory.swap.max": "", "memory.oom.group": "",
                            "cpu.stat": "usage_usec 0\nnr_throttled 0", "memory.events": "oom_kill 0"}.items():
            (root / name).write_text(value, encoding="ascii")
        argv = [sys.executable, "-I", "-B", "-S", "-c", "open('ran', 'x').close()"]
        self.enterContext(patch.object(linux_quota, "_leaf", return_value=nullcontext((root, fd))))
        original = linux_quota._Quota.verify

        def reject(quota, pid):
            # Give an incorrectly ungated worker time to create the marker.
            time.sleep(0.25)
            (root / "memory.max").write_text("max", encoding="ascii")
            original(quota, pid)

        (root / "cgroup.procs").touch()
        with (patch.object(linux_quota._Quota, "verify", autospec=True, side_effect=reject) as verify,
              self.assertRaisesRegex(OSError, "verification failed"),
              process_host.limited_process(argv, root, 25, 128, cgroup_root=root)):
            self.fail("unverified worker was released")
        verify.assert_called_once()
        self.assertFalse((root / "ran").exists())
        (root / "cgroup.procs").write_bytes(b"")
        with process_host.limited_process(argv, root, 25, 128, cgroup_root=root) as proc:
            self.assertEqual(proc.wait(timeout=10), 0)
        self.assertTrue((root / "ran").is_file())
