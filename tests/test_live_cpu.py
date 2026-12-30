# SPDX-License-Identifier: Apache-2.0
"""Use --cgroup-root PATH for an explicitly delegated real Linux test."""

import argparse
from contextlib import contextmanager
import io
import os
from pathlib import Path
import sys
import unittest
from unittest.mock import Mock, patch


SCRIPTS = Path(__file__).resolve().parents[1] / "skills/autshift/scripts"
with patch.object(sys, "path", [str(SCRIPTS), *sys.path]):
    import linux_quota
    import process_host
    import winjob


CGROUP_ROOT = None


class LiveCpuTests(unittest.TestCase):
    def test_native_worker_cpu_changes_preserve_launch_budget(self):
        code = """
import sys
sys.stdin.buffer.read()
if sys.platform == "win32":
    import ctypes as c
    info = (c.c_uint32 * 2)()
    assert c.windll.kernel32.QueryInformationJobObject(None, 15, c.byref(info), 8, None)
    assert list(info) == [5, 1200], list(info)
"""
        executable = sys._base_executable if os.name == "nt" else sys.executable
        argv = [executable, "-I", "-B", "-S", "-c", code]
        with (patch.object(sys, "path", [str(SCRIPTS), *sys.path]),
              process_host.limited_process(argv, Path.cwd(), 25, 192, merge_stderr=True,
                                           cgroup_root=CGROUP_ROOT) as proc):
            initial = dict(proc.limits)
            for bad in (True, 0, -1, 26, 11.5, None):
                with self.subTest(percent=bad), self.assertRaises(ValueError):
                    proc.set_cpu_percent(bad)
            for percent in (8, 25, 12):
                self.assertIs(proc.set_cpu_percent(percent), os.name == "nt" or CGROUP_ROOT is not None)
                self.assertEqual(proc.limits, initial)
                if CGROUP_ROOT is not None:
                    leaf = proc._quota.path
                    quota = initial["cpu_quota_us"] * percent // 25
                    self.assertEqual((leaf / "cpu.max").read_text().strip(), f"{quota} 100000")
                    self.assertEqual(int((leaf / "memory.max").read_text()), 192 << 20)
            proc.stdin.close()
            self.assertEqual(proc.wait(timeout=15), 0, proc.stdout.read())
            self.assertFalse(proc.set_cpu_percent(8))
        self.assertFalse(proc.set_cpu_percent(8))

    def test_windows_verification_failure_and_exit(self):
        api, info = Mock(), Mock()
        proc = winjob._Worker(api, info, [], None, None, {"cpu_percent": 23, "memory_mib": 192}, 71)
        with (patch.object(proc, "poll", return_value=None),
              patch.object(winjob, "_verify", side_effect=OSError("readback")) as check):
            with self.assertRaisesRegex(OSError, "readback"):
                proc.set_cpu_percent(10)
            check.assert_called_once_with(api, 71, info.process, 10, 192)
        proc._stop_control()
        self.assertFalse(proc.set_cpu_percent(20))
        api.SetInformationJobObject.assert_called_once()
        self.assertEqual(api.SetInformationJobObject.call_args.args[:2], (71, winjob.CPU_CLASS))


class CgroupCpuTests(unittest.TestCase):
    def setUp(self):
        quota = linux_quota._Quota(Path.cwd(), 71, 150000, 192 << 20)
        self.controls = quota._controls | {"cgroup.type": "domain", "cgroup.procs": "303"}
        self.writes = []
        self.enterContext(patch.object(linux_quota, "_read", side_effect=lambda fd, k: self.controls[k]))
        self.enterContext(patch.object(linux_quota, "_writer", self.writer))
        with patch.object(process_host, "_receive", return_value=(303, -1)):
            self.proc = process_host._PosixWorker(Mock(), -1, [], 25, 192, quota, io.BytesIO())

    @contextmanager
    def writer(self, fd, key):
        self.assertEqual(fd, 71)
        with io.BytesIO() as stream:
            yield stream
            self.controls[key] = stream.getvalue().decode("ascii")
            self.writes.append((key, self.controls[key]))

    def test_running_group_with_children_uses_original_cpu_count(self):
        self.controls["cgroup.procs"] = "303\n315"
        for percent in (1, 16, 25):
            self.assertTrue(self.proc.set_cpu_percent(percent))
        self.assertEqual(self.writes, [("cpu.max", f"{value} 100000") for value in (6000, 96000, 150000)])
        self.assertEqual(self.proc.limits["cpu_quota_us"], 150000)

    def test_exit_and_teardown_prevent_writes(self):
        self.controls["cgroup.procs"] = "3030"
        self.assertFalse(self.proc.set_cpu_percent(15))
        self.controls["cgroup.procs"] = "303"
        self.proc._stop_control()
        self.assertFalse(self.proc.set_cpu_percent(15))
        self.assertEqual(self.writes, [])

    def test_unconfirmed_write_is_an_error(self):
        with patch.object(linux_quota, "_writer", return_value=io.BytesIO()):
            with self.assertRaisesRegex(OSError, "verification"):
                self.proc.set_cpu_percent(10)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--cgroup-root", type=Path)
    CGROUP_ROOT = parser.parse_args().cgroup_root
    unittest.main(argv=[sys.argv[0]], verbosity=2)
