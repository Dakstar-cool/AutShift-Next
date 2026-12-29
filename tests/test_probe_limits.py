# SPDX-License-Identifier: Apache-2.0
"""Offline tests with simulated counters. Never fork, change affinity or enter a real cgroup."""

from contextlib import contextmanager, redirect_stdout
from io import BytesIO, StringIO
import json
from pathlib import Path
import struct
import subprocess
import sys
import tempfile
import time
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, call, patch


with patch.object(sys, "path", [str(Path(__file__).resolve().parent), *sys.path]):
    import probe_limits as probe


class ProbeTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.affinity = {3, 5, 6, 8}
        self.fake_os = SimpleNamespace(
            sched_getaffinity=lambda pid: self.affinity.copy(),
            sched_setaffinity=Mock(side_effect=lambda pid, cpus: setattr(self, "affinity", set(cpus))),
            geteuid=lambda: 1000)
        self.enterContext(patch.object(probe, "os", self.fake_os))
        self.enterContext(patch.object(sys, "platform", "linux"))
        self.enterContext(patch.object(probe.platform, "machine", return_value="aarch64"))
        self.enterContext(patch.object(probe, "signal", SimpleNamespace(SIGKILL=9)))
        self.enterContext(patch.object(probe, "time", SimpleNamespace(
            monotonic=time.monotonic, sleep=time.sleep,
            monotonic_ns=Mock(side_effect=[0, 2_500_000_000] * 4))))
        self.enterContext(patch.object(probe, "leaf_path", side_effect=lambda root, pid: self.leaf))
        self.enterContext(patch.object(probe.process_host, "limited_process", self.fake_worker))
        self.ready = self.enterContext(patch.object(probe, "select", SimpleNamespace(
            select=Mock(side_effect=lambda streams, *_: (streams, [], [])))))
        self.spawn = self.enterContext(patch.object(subprocess, "Popen", side_effect=AssertionError))
        self.session_exited = Mock(return_value=True)
        self.watch = self.enterContext(patch.object(probe, "watch_session", return_value=self.session_exited))
        self.gates = []
        self.controls = {"cpu.max": "50000 100000", "memory.max": str(80 << 20),
                         "memory.swap.max": "0", "memory.oom.group": "1"}
        self.leader = 411
        self.throttled = 24
        self.oom_kill = 1
        self.peak = 52 << 20
        self.leak = False

    @contextmanager
    def fake_worker(self, argv, cwd, cpu, memory, *, cgroup_root):
        self.assertEqual((cgroup_root, cpu, memory), (self.root, 25, 80))
        self.assertEqual(argv[:5], [sys.executable, "-I", "-B", "-S", "-c"])
        compile(argv[5], "probe_load", "exec")
        mode, count, size = argv[-3], int(argv[-2]), int(argv[-1])
        self.assertEqual(size, 42 << 20)
        directory = tempfile.TemporaryDirectory(dir=self.root)
        self.addCleanup(directory.cleanup)
        self.leaf = Path(directory.name)
        for key, value in self.controls.items():
            (self.leaf / key).write_text(value, encoding="ascii")
        procs = self.leaf / "cgroup.procs"
        procs.write_text(str(self.leader), encoding="ascii")

        def release(token):
            self.gates.append((mode, token))
            if token == b"F":
                procs.write_text(" ".join(str(411 + i) for i in range(count + 1)), encoding="ascii")
            elif token == b"G":
                if mode != "cpu":
                    procs.write_text("412" if mode == "session" else "", encoding="ascii")
                if mode in ("single", "joint"):
                    (cwd / "sample-0").write_text(str(size), encoding="ascii")
            return 1

        proc = Mock(pid=411, limits={"cpu_quota_us": 50_000, "cpu_period_us": 100_000,
                                    "memory_max_bytes": 80 << 20, "cpu_hard_cap": True,
                                    "memory_enforced": True})
        proc.stdin.write.side_effect = release
        proc.wait.return_value = -9 if mode == "joint" else 0
        proc.stats.side_effect = [
            {"usage_usec": 5_000, "nr_throttled": 1, "oom_kill": 0},
            {"usage_usec": 1_209_000, "nr_throttled": self.throttled + 1,
             "oom_kill": self.oom_kill if mode == "joint" else 0, "memory_peak_bytes": self.peak},
            {"usage_usec": 1_445_252, "nr_throttled": self.throttled + 6,
             "oom_kill": 0, "memory_peak_bytes": self.peak},
        ]
        if mode == "cpu":
            proc.stdout = BytesIO(b"".join(struct.pack("!QQ", pid, sample)
                                         for sample in (0, 400_000) for pid in (413, 414, 412)))
            def close_barrier():
                self.assertEqual(proc.stats.call_count, 2)
                self.assertEqual(proc.stdout.read(), b"")
                procs.write_bytes(b"")
            proc.stdin.close.side_effect = close_barrier
        try:
            yield proc
        finally:
            if not self.leak:
                directory.cleanup()

    def run_probe(self):
        out = StringIO()
        with redirect_stdout(out):
            code = probe.main(["--cgroup-root", str(self.root)])
        self.spawn.assert_not_called()
        self.assertEqual(self.affinity, {3, 5, 6, 8})
        self.assertNotIn(str(self.root), out.getvalue())
        data = json.loads(out.getvalue())
        self.assertEqual(code, 0 if data["passed"] else 1)
        return data

    def test_verified_counters_and_cleanup_for_all_workloads(self):
        data = self.run_probe()
        self.assertTrue(data["passed"], data)
        self.assertEqual((data["limit_mode"], data["hard_limits"]), ("linux_cgroup_v2", True))
        self.assertEqual((data["arch"], data["unprivileged"], data["cpus"]), ("arm64", True, 2))
        self.assertEqual(self.fake_os.sched_setaffinity.call_args_list, [call(0, {3, 5}), call(0, {3, 5, 6, 8})])
        self.assertEqual(self.gates, [(mode, token) for mode in ("cpu", "single", "joint", "session")
                                     for token in (b"F", b"G")])
        self.assertEqual(data["cpu"]["usage_usec"], 1_204_000)
        self.assertEqual(data["cpu"]["teardown_cpu_usec"], 236_252)
        self.assertEqual(data["cpu"]["accounting_gap_usec"], 4_000)
        self.assertEqual(data["cpu"]["nr_throttled"], 24)
        self.assertEqual(data["cpu"]["child_cpu_usec"], [400_000] * 3)
        self.assertEqual((data["single"]["oom_kill"], data["joint"]["oom_kill"]), (0, 1))
        self.assertTrue(data["session"]["setsid_child_exited"])
        self.watch.assert_called_once()
        self.session_exited.assert_called_once_with()
        self.assertFalse(list(self.root.iterdir()))

    def test_unavailable_peak_is_not_an_enforcement_failure(self):
        self.peak = None
        data = self.run_probe()
        self.assertTrue(data["passed"])
        self.assertIsNone(data["joint"]["memory_peak_bytes"])

    def test_reject_misconfigured_controls_before_first_gate(self):
        for key in self.controls:
            with self.subTest(key=key), patch.dict(self.controls, {key: "max"}):
                self.assertEqual(self.run_probe()["failed_stage"], "cpu")
        self.assertFalse(self.gates)

    def test_quota_member_mismatch_stops_work_before_first_gate(self):
        self.leader = 777
        self.assertEqual(self.run_probe()["failed_stage"], "cpu")
        self.assertFalse(self.gates)

    def test_cpu_must_show_real_throttling_and_reconcile_child_usage(self):
        self.throttled = 0
        self.assertEqual(self.run_probe()["failed_stage"], "cpu")
        data = dict(elapsed_usec=2_500_000, cpu_quota_us=50_000, cpu_period_us=100_000, nr_throttled=24)
        for usage, samples in ((1_200_000, [400_000, 400_000, 0]), (1_200_000, [100_000] * 3),
                               (2_400_000, [800_000] * 3)):
            with self.subTest(samples=samples), self.assertRaises(RuntimeError):
                probe.check_cpu(dict(data, usage_usec=usage), samples)

    def test_cpu_packets_are_exactly_once_and_bound_to_group_members(self):
        packet = struct.Struct("!QQ").pack
        one, two = packet(11, 120), packet(12, 150)
        class ShortRead(BytesIO):
            def read(self, size=-1):
                return super().read(min(3, size))
        self.assertEqual(probe.cpu_packets(ShortRead(two + one), {11, 12}, ready=False), [120, 150])
        for bad in (one, one + one, one + two[:-1], one + packet(13, 1), one + packet(12, 0)):
            with self.subTest(bad=bad), self.assertRaises(RuntimeError):
                probe.cpu_packets(BytesIO(bad), {11, 12}, ready=False)
        with self.assertRaises(RuntimeError):
            probe.cpu_packets(BytesIO(one), {11}, ready=True)
        self.ready.select.side_effect = lambda *_: ([], [], [])
        with self.assertRaises(RuntimeError):
            probe.cpu_packets(BytesIO(one), {11}, ready=False)

    def test_sigkill_without_oom_counter_is_not_a_pass(self):
        self.oom_kill = 0
        data = self.run_probe()
        self.assertEqual(data["failed_stage"], "joint")
        self.assertEqual((data["joint"]["exit_code"], data["joint"]["oom_kill"]), (-9, 0))

    def test_leftover_leaf_or_detached_session_is_a_failure(self):
        self.leak = True
        self.assertEqual(self.run_probe()["failed_stage"], "cpu")
        self.leak = False
        self.session_exited.return_value = False
        with patch.object(probe.time, "monotonic_ns", side_effect=[0, 2_500_000_000] * 4):
            self.assertEqual(self.run_probe()["failed_stage"], "session")

    def test_non_linux_never_changes_affinity_or_starts_load(self):
        with patch.object(sys, "platform", "darwin"):
            self.assertEqual(self.run_probe()["failed_stage"], "platform")
        self.fake_os.sched_setaffinity.assert_not_called()
        self.assertFalse(self.gates)


if __name__ == "__main__":
    unittest.main()
