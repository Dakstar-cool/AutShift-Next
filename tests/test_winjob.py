# SPDX-License-Identifier: Apache-2.0
"""Windows integration tests using only short-lived, test-owned Python workers."""

import ctypes
from ctypes import wintypes
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch


SCRIPTS = Path(__file__).resolve().parents[1] / "skills/autshift/scripts"
with patch.object(sys, "path", [str(SCRIPTS), *sys.path]):
    import winjob


def worker(code, *args):
    return [sys.executable, "-I", "-B", "-c", code, *args]


# Commit virtual memory without touching the pages. A successful allocation in
# the parent leaves too little room for the same request in a second process.
ALLOCATE = """
import ctypes as c
api = c.WinDLL("kernel32", use_last_error=True)
api.VirtualAlloc.restype = c.c_void_p
ptr = api.VirtualAlloc(None, 80 << 20, 0x3000, 4)
"""


@unittest.skipUnless(sys.platform == "win32", "requires Windows Job Objects")
class WindowsJobTests(unittest.TestCase):
    def test_strict_executable_and_integer_limits(self):
        for argv, cpu, memory in [
            ([], 25, 128), (["python.exe"], 25, 128), ([r"C:\file.cmd"], 25, 128),
            (worker("pass\0"), 25, 128), (worker("pass"), True, 128),
            (worker("pass"), 0, 128), (worker("pass"), 101, 128),
            (worker("pass"), 50, False), (worker("pass"), 50, 0),
            (worker("pass"), 50, 1 << 64),
        ]:
            with self.subTest(argv=argv, cpu=cpu, memory=memory), self.assertRaises(ValueError):
                with winjob.limited_process(argv, Path.cwd(), cpu, memory):
                    self.fail("invalid inputs launched a worker")

    def test_worker_observes_hard_cap_and_binary_streams_without_console(self):
        code = """
import ctypes, sys
k = ctypes.windll.kernel32
cpu = (ctypes.c_uint32 * 2)()
assert k.QueryInformationJobObject(None, 15, ctypes.byref(cpu), 8, None)
assert list(cpu) == [0x1 | 0x4, 2300]
assert not k.GetConsoleWindow()
assert sys.argv[1:] == ["space in arg", "non-ascii Ω"]
sys.stderr.write("discard this")
sys.stdout.buffer.write(sys.stdin.buffer.read())
"""
        argv = worker(code, "space in arg", "non-ascii Ω")
        # A Windows venv launcher can put Python in a nested job. The NULL
        # handle above queries only the immediate job, so start Python directly.
        argv[0] = sys._base_executable
        payload = b"\x00\xff\r\n\x1a"
        with winjob.limited_process(argv, Path.cwd(), 23, 128) as proc:
            self.assertEqual(proc.limits, dict(cpu_percent=23, memory_mib=128,
                             cpu_hard_cap=True, job_memory=True, kill_on_close=True))
            self.assertIsNone(proc.stderr)
            self.assertIsNone(proc.poll())
            with self.assertRaises(subprocess.TimeoutExpired):
                proc.wait(timeout=0.005)
            proc.stdin.write(payload)
            proc.stdin.close()
            self.assertEqual(proc.wait(timeout=10), 0)
            self.assertEqual(proc.stdout.read(), payload)
        self.assertEqual(proc.poll(), 0)
        self.assertTrue(proc.stdout.closed)

    def test_interpreter_behind_launcher_remains_in_the_verified_job(self):
        code = "import os,sys; print(os.getpid(), flush=True); sys.stdin.buffer.read()"
        with patch.object(winjob, "_verify", wraps=winjob._verify) as verify, \
                winjob.limited_process(worker(code), Path.cwd(), 23, 192) as proc:
            api, job = verify.call_args.args[:2]
            pid = int(proc.stdout.readline())
            api.OpenProcess.restype = wintypes.HANDLE
            handle = api.OpenProcess(0x1000, False, pid)  # PROCESS_QUERY_LIMITED_INFORMATION
            self.assertTrue(handle)
            try:
                member = wintypes.BOOL()
                api.IsProcessInJob(handle, job, ctypes.byref(member))
                self.assertTrue(member.value)
            finally:
                api.CloseHandle(handle)
            proc.stdin.close()
            self.assertEqual(proc.wait(timeout=10), 0)

    def test_aggregate_commit_limit_denies_child_until_parent_releases_memory(self):
        child = ALLOCATE + "print('allowed' if ptr else 'denied')"
        code = ALLOCATE + """
import subprocess, sys
assert ptr
def probe():
    return subprocess.check_output(
        [sys.executable, "-I", "-B", "-c", sys.argv[1]],
        creationflags=subprocess.CREATE_NO_WINDOW, timeout=10).strip()
while_held = probe()
assert api.VirtualFree(c.c_void_p(ptr), 0, 0x8000)
print(while_held.decode(), probe().decode())
"""
        with winjob.limited_process(worker(code, child), Path.cwd(), 40, 128) as proc:
            self.assertEqual(proc.wait(timeout=25), 0)
            self.assertEqual(proc.stdout.read().strip(), b"denied allowed")

    def test_last_handle_closes_after_root_exit_and_kills_its_descendant(self):
        code = """
import subprocess, sys
child = subprocess.Popen(
    [sys.executable, "-I", "-B", "-c", "import time; time.sleep(20)"],
    stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
    creationflags=subprocess.CREATE_NO_WINDOW)
print(child.pid)
"""
        api = ctypes.WinDLL("kernel32", use_last_error=True)
        api.OpenProcess.restype = wintypes.HANDLE
        api.WaitForSingleObject.argtypes = [wintypes.HANDLE, wintypes.DWORD]
        api.CloseHandle.argtypes = [wintypes.HANDLE]
        with winjob.limited_process(worker(code), Path.cwd(), 40, 128) as proc:
            self.assertEqual(proc.wait(timeout=10), 0)
            # Only SYNCHRONIZE access to the child created by this test.
            handle = api.OpenProcess(0x100000, False, int(proc.stdout.read()))
            self.assertTrue(handle)
            self.addCleanup(api.CloseHandle, handle)
            self.assertEqual(api.WaitForSingleObject(handle, 0), 258)
        self.assertEqual(api.WaitForSingleObject(handle, 5000), 0)

    def test_verification_failure_never_runs_the_worker(self):
        with tempfile.TemporaryDirectory() as root:
            marker = Path(root) / "unexpected.txt"
            argv = worker("from pathlib import Path; Path('unexpected.txt').touch()")
            with patch.object(winjob, "_verify", side_effect=OSError("unconfirmed")):
                with self.assertRaisesRegex(OSError, "unconfirmed"):
                    with winjob.limited_process(argv, root, 40, 128):
                        self.fail("unverified worker escaped")
            self.assertFalse(marker.exists())

    def test_exception_in_caller_stops_live_worker(self):
        with self.assertRaisesRegex(RuntimeError, "aborted"):
            with winjob.limited_process(worker("import time; time.sleep(20)"),
                                         Path.cwd(), 40, 128) as proc:
                proc.stdin.write(b"pending request")
                raise RuntimeError("aborted")
        self.assertIsNotNone(proc.poll())
        self.assertTrue(proc.stdin.closed and proc.stdout.closed)
