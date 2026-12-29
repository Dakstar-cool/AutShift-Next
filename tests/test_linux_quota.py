# SPDX-License-Identifier: Apache-2.0
"""Verify cgroup policy with in-memory controls. No real cgroup is modified."""

from contextlib import contextmanager, nullcontext
import errno
import io
import json
import os
from pathlib import Path
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, call, patch


SCRIPTS = Path(__file__).resolve().parents[1] / "skills/autshift/scripts"
with patch.object(sys, "path", [str(SCRIPTS), *sys.path]):
    import linux_quota as quota


class QuotaTests(unittest.TestCase):
    def setUp(self):
        self.parent = Path.cwd() / "private delegation"
        self.controls = {
            "cgroup.type": "domain", "cgroup.procs": "",
            "cpu.stat": "usage_usec 125\nnr_throttled 4\nthrottled_usec 73\nfuture 5",
            "memory.events": "low 0\noom 2\noom_kill 1\noom_group_kill 1",
            "memory.peak": "5242880",
        }
        self.writes = []
        self.blocked = None

    @contextmanager
    def writer(self, fd, name):
        self.assertEqual(fd, 71)
        if self.blocked == name:
            raise PermissionError("missing control")
        with io.BytesIO() as stream:
            try:
                yield stream
            finally:
                payload = stream.getvalue().decode("ascii")
                if payload:
                    self.writes.append((name, payload))
                    self.controls[name] = payload

    @contextmanager
    def simulated(self, cpu=25, memory=64, cores=6):
        leaf = nullcontext((self.parent / "leaf", 71))
        affinity = set(range(cores))
        with (patch.object(quota.sys, "platform", "linux"),
              patch.object(quota.os, "sched_getaffinity", create=True, return_value=affinity),
              patch.object(quota, "_leaf", return_value=leaf),
              patch.object(quota, "_read", side_effect=lambda fd, name: self.controls[name]),
              patch.object(quota, "_writer", self.writer),
              quota.group(self.parent, cpu, memory) as group):
            yield group

    def test_exact_limits_membership_and_anonymous_statistics(self):
        with self.simulated() as group:
            self.assertEqual(group.path, self.parent / "leaf")
            self.assertEqual(self.writes, [
                ("cpu.max", "150000 100000"), ("memory.max", "67108864"),
                ("memory.swap.max", "0"), ("memory.oom.group", "1"),
            ])
            self.controls["cgroup.procs"] = "303"
            group.verify(303)
            self.assertEqual(group.limits, {
                "cpu_hard_cap": True, "memory_enforced": True, "cpu_quota_us": 150000,
                "cpu_period_us": 100000, "memory_max_bytes": 64 * 1024**2,
            })
            self.assertEqual(group.stats(), {
                "usage_usec": 125, "nr_throttled": 4, "throttled_usec": 73,
                "low": 0, "oom": 2, "oom_kill": 1, "oom_group_kill": 1,
                "memory_peak_bytes": 5242880,
            })
            self.assertNotIn("private delegation", json.dumps([group.limits, group.stats()]))
        self.assertEqual(self.writes[-1], ("cgroup.kill", "1"))

    def test_cpu_floor_and_full_affinity(self):
        for cores, percent, expected in ((1, 1, 1000), (3, 100, 300000)):
            with self.subTest(percent=percent), self.simulated(cpu=percent, cores=cores) as group:
                self.assertEqual(group.limits["cpu_quota_us"], expected)
        with self.assertRaises(OSError), self.simulated(cores=0):
            self.fail("no CPU available")

    def test_invalid_inputs_are_rejected_before_creation(self):
        for parent, cpu, memory in (
            (Path("relative"), 10, 64), (self.parent / "..", 10, 64),
            (self.parent, True, 64), (self.parent, 0, 64), (self.parent, 101, 64),
            (self.parent, 10, False), (self.parent, 10, 0), (self.parent, 10, 2**43),
        ):
            with self.subTest(cpu=cpu, memory=memory), self.assertRaises(ValueError):
                with quota.group(parent, cpu, memory):
                    self.fail("invalid inputs")
        with patch.object(quota.sys, "platform", "darwin"), self.assertRaises(OSError):
            with quota.group(self.parent, 10, 64):
                self.fail("unsupported platform")

    def test_verify_requires_only_the_gated_pid_and_all_original_controls(self):
        with self.simulated() as group:
            for pid in (True, 0, -1):
                with self.assertRaises(ValueError):
                    group.verify(pid)
            for members in ("", "3030", "303\n304"):
                self.controls["cgroup.procs"] = members
                with self.assertRaises(OSError):
                    group.verify(303)
            self.controls["cgroup.procs"] = "303"
            for key in ("cpu.max", "memory.max", "memory.swap.max", "memory.oom.group", "cgroup.type"):
                with self.subTest(key=key), patch.dict(self.controls, {key: "changed"}):
                    with self.assertRaises(OSError):
                        group.verify(303)

    def test_attach_moves_exactly_one_waiting_child_then_checks_membership_and_limits(self):
        with self.simulated() as group, patch.object(quota.os, "getpid", return_value=202):
            for pid in (True, 0, 1, -1, 202):
                with self.assertRaises(ValueError):
                    group.attach(pid)
            group.attach(303)
            self.assertEqual(self.writes[-1], ("cgroup.procs", "303"))
            with self.assertRaises(OSError):
                group.attach(404)
            self.assertEqual(self.controls["cgroup.procs"], "303")
            self.controls["cgroup.procs"] = ""
            self.controls["memory.max"] = "max"
            with self.assertRaises(OSError):
                group.attach(404)
            self.assertEqual(self.writes[-1], ("cgroup.procs", "404"))

    def test_absent_peak_counter_is_unknown_and_access_errors_propagate(self):
        with self.simulated() as group:
            def read(fd, name):
                if name == "memory.peak":
                    raise missing
                return self.controls[name]

            with patch.object(quota, "_read", side_effect=read):
                missing = FileNotFoundError()
                self.assertIsNone(group.stats()["memory_peak_bytes"])
                self.assertTrue(group.limits["memory_enforced"])
                missing = PermissionError()
                with self.assertRaises(PermissionError):
                    group.stats()

    def test_unavailable_controls_and_bad_counters_prevent_launch(self):
        for key in ("cgroup.kill", "cgroup.procs", "cpu.max", "memory.max",
                    "memory.swap.max", "memory.oom.group"):
            self.blocked = key
            with self.subTest(key=key), self.assertRaises(OSError), self.simulated():
                self.fail("unavailable control")
        self.blocked = None
        for key, value in (("cpu.stat", "usage_usec 5"), ("memory.events", "oom_kill -1"),
                           ("memory.peak", "max"), ("cgroup.procs", "303")):
            with (self.subTest(key=key), patch.dict(self.controls, {key: value}),
                  self.assertRaises(OSError), self.simulated()):
                self.fail("invalid initial state")

    def test_kill_handle_is_independent_and_cleanup_also_runs_after_failure(self):
        with self.assertRaisesRegex(RuntimeError, "worker failed"):
            with self.simulated() as group:
                with group.open_kill() as supervisor:
                    self.assertEqual(supervisor.write(b"1"), 1)
                group.kill()
                raise RuntimeError("worker failed")
        self.assertEqual(self.writes[-3:], [("cgroup.kill", "1")] * 3)

    def test_parent_needs_both_controllers_and_no_internal_processes(self):
        parent = {"cgroup.type": "domain", "cgroup.procs": "", "cgroup.subtree_control": "cpu memory"}
        with patch.object(quota, "_read", side_effect=lambda fd, name: parent[name]):
            quota._check_parent(1)
            for field, value in (("cgroup.subtree_control", "cpu io"),
                                 ("cgroup.subtree_control", "memory cpuset"),
                                 ("cgroup.type", "threaded"), ("cgroup.procs", "42")):
                with patch.dict(parent, {field: value}), self.assertRaises(OSError):
                    quota._check_parent(1)

    def test_mount_id_must_match_the_actual_filesystem_type(self):
        info = b"pos:\t0\nmnt_id:\t61\nino:\t1\n"
        mounts = (b"6 1 0:1 / /elsewhere rw - cgroup2 cgroup rw\n"
                  b"61 1 0:2 / /delegation rw shared:1 - tmpfs cgroup2 rw\n")
        with patch.object(Path, "open", side_effect=[io.BytesIO(info), io.BytesIO(mounts),
                                                     io.BytesIO(mounts)]):
            mount = quota._mount_id(71)
            self.assertEqual(mount, b"61")
            with self.assertRaises(OSError):
                quota._check_mount(mount)
            quota._check_mount(b"6")

    def test_cleanup_retries_busy_leaf_and_refuses_replacement(self):
        identity = SimpleNamespace(st_dev=1, st_ino=5)
        changed = SimpleNamespace(st_dev=1, st_ino=6)
        fake = SimpleNamespace(path=os.path, stat=Mock(return_value=identity),
                               rmdir=Mock(side_effect=[OSError(errno.EBUSY, "busy"), None]))
        with patch.object(quota, "os", fake), patch.object(quota.time, "sleep"):
            quota._remove(32, "leaf", identity)
            self.assertEqual(fake.rmdir.call_args_list, [call("leaf", dir_fd=32)] * 2)
            fake.stat.return_value = changed
            with self.assertRaises(OSError):
                quota._remove(32, "leaf", identity)
            self.assertEqual(fake.rmdir.call_count, 2)

    def test_cleanup_owns_only_a_successfully_created_leaf(self):
        identity = SimpleNamespace(st_dev=1, st_ino=5)
        fake = SimpleNamespace(path=os.path, O_PATH=1, O_DIRECTORY=2, O_NOFOLLOW=4,
                               open=Mock(return_value=71), close=Mock(), mkdir=Mock(), rmdir=Mock(),
                               stat=Mock(return_value=identity), fstat=Mock(return_value=identity))
        with (patch.object(quota, "os", fake),
              patch.object(quota, "_directory", side_effect=lambda path: nullcontext(32)),
              patch.object(quota, "_mount_id", return_value=b"20"),
              patch.object(quota, "_check_mount"), patch.object(quota, "_check_parent")):
            with self.assertRaises(RuntimeError):
                with quota._leaf(self.parent) as (path, fd):
                    self.assertEqual((path.parent, fd), (self.parent, 71))
                    self.assertRegex(path.name, r"^autshift-[0-9a-f]{32}$")
                    raise RuntimeError("interrupted")
            fake.mkdir.assert_called_once_with(path.name, 0o700, dir_fd=32)
            fake.close.assert_called_once_with(71)
            fake.rmdir.assert_called_once_with(path.name, dir_fd=32)
            fake.mkdir.side_effect = FileExistsError()
            with self.assertRaises(FileExistsError), quota._leaf(self.parent):
                self.fail("attempted to reuse a quota leaf")
            self.assertEqual(fake.rmdir.call_count, 1)

    @unittest.skipUnless(sys.platform == "linux", "requires Linux procfs")
    def test_real_ordinary_files_and_symlinks_are_rejected_without_writes(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp).resolve()
            fake = root / "fake"
            fake.mkdir()
            (fake / "cgroup.type").write_text("domain")
            (fake / "cgroup.procs").touch()
            (fake / "cgroup.subtree_control").write_text("cpu memory")
            link = root / "link"
            link.symlink_to(fake, target_is_directory=True)
            for path in (fake, link):
                with self.subTest(path=path), patch.object(quota.os, "mkdir") as create:
                    with self.assertRaises(OSError), quota.group(path, 10, 32):
                        self.fail("ordinary directory accepted")
                    create.assert_not_called()
