# SPDX-License-Identifier: Apache-2.0
"""Verify resource observations, admission predictions and activity feedback."""

from contextlib import nullcontext
import os
from pathlib import Path
import sqlite3
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch


SCRIPTS = Path(__file__).resolve().parents[1] / "skills/autshift/scripts"
with patch.object(sys, "path", [str(SCRIPTS), *sys.path]):
    import background
    import dispatcher
    import dispatch_queue
    import ledger
    import operations
    import scheduling
    import shift_budget
    import shift_control
    import workload


class ObservationTests(unittest.TestCase):
    def test_child_rss_io_and_delta_use_pid_and_creation_time(self):
        obs = workload.Observation(30)
        obs.cores = 4
        obs.roots["first"] = [None, "root", 30, 30]
        with patch.object(workload, "_members", return_value=["parent", "child"]), \
                patch.object(workload, "_point", side_effect=[
                    ((10, 1), (12, 2 << 20, 0)), ((11, 1), (5, 1 << 20, 0)),
                    ((10, 1), (13, 1 << 20, 1 << 20)), ((11, 2), (60, 7 << 20, 3 << 20))]), \
                patch.object(workload.time, "monotonic", side_effect=[10, 12]):
            obs.sample()
            obs.sample()
        data = obs.report()
        self.assertEqual((data["samples"], data["rss_peak_mib"]), (2, 8))
        self.assertEqual((data["cpu_seconds"], data["cpu_peak_percent"], data["io_mib"]), (1, 12.5, 1))

    def test_cpu_cut_and_restore_are_bounded_by_each_grant(self):
        proc = Mock(pid=None)
        registry = workload.Registry()
        args = SimpleNamespace(cpu_percent=60, _budget=SimpleNamespace(pool=None))

        def execute(args, work):
            with workload.attach(proc, 60, chat=True):
                registry.tick(30)
                self.assertEqual(registry.report()["run"]["live_cpu_percent"], 30)
                registry.tick(60)
                self.assertEqual(registry.report()["run"]["live_cpu_percent"], 60)
                proc.set_cpu_percent.side_effect = OSError("readback")
                registry.tick(15)
                self.assertEqual(registry.report()["run"]["cpu_adjustment"], "failed")
        registry.run(execute, args, {"attempt": "run"})
        self.assertEqual(registry.report(), {})
        registry.tick(60)
        self.assertEqual([c.args[0] for c in proc.set_cpu_percent.call_args_list], [30, 60, 15])

    def test_mixed_admission_periods_cannot_exceed_new_total(self):
        registry = workload.Registry()
        a = registry._live["a"] = workload.Observation(30)
        b = registry._live["b"] = workload.Observation(55)
        registry.tick(30)
        self.assertEqual(a.current_cpu + b.current_cpu, 30)
        registry.tick(85)
        self.assertEqual((a.current_cpu, b.current_cpu), (30, 55))

    def test_pool_permit_released_even_when_worker_aborts(self):
        pool = Mock()
        args = SimpleNamespace(cpu_percent=30, _budget=SimpleNamespace(pool=pool))
        with self.assertRaises(RuntimeError):
            workload.Registry().run(Mock(side_effect=RuntimeError), args, {"attempt": "run"})
        pool.release.assert_called_once_with("run")

    @unittest.skipIf(workload.resources.psutil is None, "optional psutil")
    def test_real_child_is_measured_during_managed_checks(self):
        import process_host
        exe = sys._base_executable if os.name == "nt" else sys.executable
        registry = workload.Registry()
        args = SimpleNamespace(cpu_percent=50, _budget=SimpleNamespace(pool=None))

        def execute(args, work):
            with process_host.limited_process(
                    [exe, "-I", "-B", "-c", "import sys; print('ok',flush=True); sys.stdin.buffer.read()"],
                    Path.cwd(), 50, 256) as proc:
                self.assertEqual(proc.stdout.readline().strip(), b"ok")
                registry.tick(50)
                self.assertGreater(registry.report()["tests"]["rss_peak_mib"], 0)
                proc.stdin.close()
                self.assertEqual(proc.wait(timeout=15), 0)
        registry.run(execute, args, {"attempt": "tests", "checks_only": True})


class HistoryTests(unittest.TestCase):
    def setUp(self):
        db = sqlite3.connect(":memory:")
        self.addCleanup(db.close)
        db.row_factory = sqlite3.Row
        self.store = SimpleNamespace(db=db)
        db.execute("CREATE TABLE dispatch_operations(id INTEGER PRIMARY KEY, attempt TEXT, kind TEXT, state TEXT)")
        workload.setup(self.store)
        self.sig = ("test", None, ("unittest",), None)

    def measure(self, key, ram, cpu, state="passed"):
        expected = workload.estimate(self.store, self.sig)
        self.store.db.execute("INSERT INTO dispatch_operations VALUES (?,?,?,?)", (key, str(key), "test", state))
        workload.start(self.store, key, self.sig, expected)
        obs = workload.Observation(60)
        obs.data.update(samples=3, rss_peak_mib=ram, cpu_peak_percent=cpu)
        with patch.object(workload._context, "scope", (obs, False), create=True):
            workload.finish(self.store, key)
        return expected

    def test_only_prior_successful_similar_work_influences_error(self):
        self.assertIsNone(self.measure(1, 500, 35)["expected_mib"])
        self.measure(2, 8000, 100, "failed")
        self.assertIsNone(self.measure(3, 400, 40)["expected_mib"])
        pred = self.measure(4, 530, 39)
        self.assertEqual(pred, dict(samples=2, expected_mib=500, expected_cpu_percent=40))
        report = workload.report(self.store)
        self.assertEqual((report["scored"], report["mae_mib"], report["mae_cpu_percent"]), (1, 30, 1))
        self.assertEqual(report["recent"][0]["samples"], 3)
        self.assertEqual(report["recent"][0]["predicted_samples"], 2)
        self.assertEqual(workload.estimate(self.store, ("edit", "model", (), "repair"))["samples"], 0)

    def test_peaks_affect_parallel_admission_within_hard_cap(self):
        ids = ("a", "b")
        plan = dict(v=1, plan=1, goal="a", tasks=[dict(id=k, priority=2, resources={},
                    required=["proof"], depends_on=[]) for k in ids])
        pending = [dict(task=k, attempt=k, seq=i, skips=0) for i, k in enumerate(ids)]
        snap = dict(logical_cpus=8, time_utc=operations.stamp(), cpu_busy_percent_samples=[0, 0, 0],
                    memory_mib=dict(available=5000, total=8000))
        limits = dict(cpu_percent=50, jobs=2, cpus=8, memory_mib=1000)
        cold = scheduling.decide(plan, pending, [], snap, **limits)
        self.assertEqual([r["decision"] for r in cold], ["start", "start"])
        warm = scheduling.decide(plan, pending, [], snap, **limits, preferences={"a": {"expected_mib": 900}})
        self.assertEqual([r["decision"] for r in warm], ["start", "wait"])
        self.assertEqual(warm[0]["memory_mib"], 1000)


class ControlTests(unittest.TestCase):
    def test_activity_and_io_do_not_weaken_user_caps(self):
        args = SimpleNamespace(jobs=4, cpu_percent=80, reserve_mib=3000, io_mib_s=100)
        control = shift_control.Control(args)
        control.activity = control._sensor.update("active")
        self.assertEqual(control.effective(), dict(jobs=2, cpu_percent=30, reserve_mib=4096))
        ps = Mock()
        ps.disk_io_counters.side_effect = [SimpleNamespace(read_bytes=n << 20, write_bytes=0)
                                           for n in (0, 110, 200, 260)]
        with patch.object(shift_control.resources, "psutil", ps), \
                patch.object(shift_control.time, "monotonic", side_effect=[1, 2, 3, 4]):
            for expected in [2, 1, 1, 2]:
                control.sample_io()
                self.assertEqual(control.effective()["jobs"], expected)
        control.activity = control._sensor.update("idle")
        self.assertEqual(control.effective(), dict(jobs=4, cpu_percent=80, reserve_mib=3000))

    def test_background_controls_reach_worker_and_ledger(self):
        with patch.object(background, "_path", side_effect=lambda path, **kw: path):
            cmd = background._arguments("db", "codex", "repo", 20, 1024, 60, 10, "a"*32,
                                        jobs=1, adaptive=True, profile="hybrid", activity="idle",
                                        pool_dir="pool", pool_slots=2, wait_reset=600,
                                        model_limit=["demo=limited"], io_mib_s=55)
        with patch.object(sys, "argv", ["dispatcher.py", *cmd[cmd.index("--db"):]]):
            args = dispatcher.cli()
        self.assertEqual((args.model_limit_ids, args.pool_slots, args.wait_reset, args.io_mib_s),
                         ({"demo": "limited"}, 2, 600, 55))
        args.db = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve() / "monitor.db"
        args.cwd = args.db.parent
        with ledger.session(args.db, initialize=True) as db:
            db.apply(dict(v=1, plan=1, goal="one", tasks=[dict(id="one", priority=2,
                     resources={}, required=["review"], depends_on=[])]))
            dispatcher.prepare_queue(db, args)
            dispatch_queue.reserve(db, "worker", adaptive=True)
            dispatch_queue.begin(db, "worker")
            shift_control.setup(db, args.activity)
            shift_control.switch(db, "active")
        control = shift_control.Control(args)
        control.update()
        self.assertTrue(control.activity["reduced"])
        self.assertEqual(control.effective()["cpu_percent"], 20)
        self.assertEqual(control.effective()["jobs"], 1)
