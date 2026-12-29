# SPDX-License-Identifier: Apache-2.0
"""Use real, short-lived Python children and temporary, private working directories."""

import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch


SCRIPTS = Path(__file__).resolve().parents[1] / "skills/autshift/scripts"
with patch.object(sys, "path", [str(SCRIPTS), *sys.path]):
    import process_host as host


def command(code, *args):
    return [sys.executable, "-I", "-B", "-c", code, *args]


class HostTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.cwd = Path(temp.name)

    def test_binary_stdio_limits_and_real_worker_identity(self):
        code = """
import json, os, sys
data = sys.stdin.buffer.read()
sys.stderr.write("discard this")
print(json.dumps([os.getpid(), data.hex(), sys.argv[1], os.getcwd()]))
"""
        argv = command(code, "single argument ; * $HOME")
        if os.name == "nt":
            # A venv launcher has a different PID from the interpreter it spawns.
            argv[0] = sys._base_executable
        with host.limited_process(argv, self.cwd, 32, 192) as proc:
            self.assertIsNone(proc.poll())
            proc.stdin.write(b"\x00\xff\x1a")
            proc.stdin.close()
            self.assertEqual(proc.wait(timeout=10), 0)
            pid, hex_data, arg, cwd = json.loads(proc.stdout.read())
            self.assertEqual((pid, hex_data, arg), (proc.pid, "00ff1a", argv[-1]))
            self.assertTrue(self.cwd.samefile(cwd))
            self.assertEqual(proc.limits["cpu_percent"], 32)
            self.assertEqual(proc.limits["memory_mib"], 192)
            for flag in ("cpu_hard_cap", "job_memory", "kill_on_close"):
                self.assertIs(proc.limits[flag], os.name == "nt")
        self.assertTrue(proc.stdin.closed and proc.stdout.closed)
        self.assertEqual(proc.poll(), 0)

    def test_merged_output_uses_one_bounded_binary_tail(self):
        code = """
import sys
sys.stderr.buffer.write(b"begin" + b"A" * (768 * 1024))
sys.stderr.buffer.flush()
sys.stdout.buffer.write(b"B" * 511)
sys.stdout.buffer.flush()
sys.stderr.buffer.write(b"\\xff")
sys.exit(17)
"""
        with host.limited_process(command(code), self.cwd, 40, 128, merge_stderr=True) as proc:
            proc.stdin.close()
            code, tail = host.capture_tail(proc, timeout=10)
            self.assertEqual(code, 17)
            self.assertEqual(len(tail), 256 * 1024)
            self.assertEqual(tail, b"A" * (256 * 1024 - 512) + b"B" * 511 + b"\xff")

    @unittest.skipUnless(os.name == "posix", "POSIX signal disposition")
    def test_inherited_ignored_sigchld_does_not_mask_failure(self):
        helper = """
import signal, sys
from pathlib import Path
sys.path.insert(0, sys.argv[1])
import process_host
signal.signal(signal.SIGCHLD, signal.SIG_IGN)
with process_host.limited_process([sys.executable, "-I", "-B", "-c", "raise SystemExit(43)"],
                                  Path.cwd(), 25, 128) as proc:
    proc.stdin.close()
    sys.exit(proc.wait(timeout=10))
"""
        child = subprocess.run(command(helper, str(SCRIPTS)), cwd=self.cwd, timeout=20)
        self.assertEqual(child.returncode, 43)

    def test_deadline_interrupts_a_silent_process(self):
        with self.assertRaises(subprocess.TimeoutExpired):
            with host.limited_process(command("import time; time.sleep(20)"), self.cwd, 25, 128) as proc:
                proc.stdin.close()
                host.capture_tail(proc, timeout=0.1)
        self.assertIsNotNone(proc.poll())
        self.assertTrue(proc.stdout.closed)

    def test_invalid_inputs_and_launch_failure(self):
        for argv, cpu, memory, merge in (
            (["python"], 30, 128, False), ([None], 30, 128, False),
            (command("pass"), 0, 128, False), (command("pass"), 30, True, False),
            (command("pass"), 30, 128, 1),
        ):
            with self.subTest(argv=argv), self.assertRaises(ValueError):
                with host.limited_process(argv, self.cwd, cpu, memory, merge_stderr=merge):
                    self.fail("unexpected launch")
        with self.assertRaises(OSError):
            with host.limited_process([str(self.cwd / "missing.exe")], self.cwd, 30, 128):
                self.fail("missing executable started")


_HOLD_LOCK = """
import fcntl, time
with open("worker.lock", "w") as lock:
    fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    print("locked", flush=True)
    time.sleep(20)
"""


@unittest.skipUnless(os.name == "posix", "requires POSIX sessions and file locks")
class GroupTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.cwd = Path(temp.name)

    def locked(self):
        import fcntl
        with (self.cwd / "worker.lock").open("rb") as stream:
            try:
                fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                return True
            return False

    def assert_released(self):
        deadline = time.monotonic() + 3
        while self.locked() and time.monotonic() < deadline:
            time.sleep(0.01)
        self.assertFalse(self.locked())

    def test_descendant_with_open_pipe_cannot_delay_cleanup(self):
        code = """
import os, subprocess, sys
print(os.getsid(0), os.getpgrp(), flush=True)
subprocess.Popen([sys.executable, "-I", "-B", "-c", sys.argv[1]])
"""
        with host.limited_process(command(code, _HOLD_LOCK), self.cwd, 25, 128) as proc:
            proc.stdin.close()
            self.assertEqual(proc.wait(timeout=5), 0)
            group = proc.limits["process_group"]
            self.assertNotEqual(group, os.getpgrp())
            self.assertEqual(proc.stdout.readline().strip(), f"{group} {group}".encode())
            self.assertEqual(proc.stdout.readline(), b"locked\n")
            self.assertEqual(host.capture_tail(proc, timeout=5), (0, b""))
            self.assertTrue(self.locked())
        self.assert_released()

    def test_abrupt_host_exit_signals_the_supervisor(self):
        code = """
import os, sys
sys.path.insert(0, sys.argv[1])
import process_host
ctx = process_host.limited_process([sys.executable, "-I", "-B", "-c", sys.argv[2]],
                                   os.getcwd(), 25, 128)
proc = ctx.__enter__()
assert proc.stdout.readline() == b"locked\\n"
os._exit(0)
"""
        subprocess.run(command(code, str(SCRIPTS), _HOLD_LOCK), cwd=self.cwd, check=True,
                       stdin=subprocess.DEVNULL, capture_output=True, timeout=10)
        self.assert_released()

    @unittest.skipUnless(hasattr(os, "sched_getaffinity"), "Linux CPU affinity")
    def test_cpu_set_is_local_to_the_worker_session(self):
        original = os.sched_getaffinity(0)
        code = "import os; print(len(os.sched_getaffinity(0)))"
        with host.limited_process(command(code), self.cwd, 25, 128) as proc:
            proc.stdin.close()
            code, tail = host.capture_tail(proc, timeout=5)
            self.assertEqual(code, 0)
            self.assertEqual(int(tail), proc.limits["cpu_affinity_count"] or len(original))
        self.assertEqual(os.sched_getaffinity(0), original)
