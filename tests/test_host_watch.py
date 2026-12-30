# SPDX-License-Identifier: Apache-2.0
"""Host telemetry is independent of task admissions and optional site packages."""

import json
from pathlib import Path
import sys
from threading import Event
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch


SCRIPTS = Path(__file__).resolve().parents[1] / "skills/autshift/scripts"
with patch.object(sys, "path", [str(SCRIPTS), *sys.path]):
    import host_watch


class WatchTests(unittest.TestCase):
    def setUp(self):
        self.cpu = Mock(return_value=[20, 90, 40])
        self.memory = Mock(return_value=SimpleNamespace(available=500 << 20, total=1000 << 20))
        probe = SimpleNamespace(cpu_percent=self.cpu, virtual_memory=self.memory, Error=OSError)
        self.enterContext(patch.object(host_watch.resources, "psutil", probe))
        self.affinity = self.enterContext(patch.object(
            host_watch.os, "sched_getaffinity", create=True, return_value={0, 2}))
        self.watch = host_watch.Watch()

    def test_baseline_and_available_cores(self):
        empty = self.watch.summary()
        self.assertTrue(empty["stale"])
        self.assertEqual(empty["samples"], 0)
        self.assertIsNone(empty["sampled_at"])
        self.assertIsNone(empty["cpu_busy_percent"])
        self.assertIsNone(self.watch._cpu())
        self.watch._sample()
        result = self.watch.summary()
        self.cpu.assert_called_with(interval=None, percpu=True)
        self.assertEqual(result["cpu_busy_percent"], 30)
        self.assertEqual(result["memory_available_mib"], 500)
        self.assertFalse(result["stale"])
        self.assertTrue(result["sampled_at"].endswith("+00:00"))
        result["samples"] = -1
        self.assertEqual(self.watch.summary()["samples"], 1)

    def test_affinity_change_and_cpu_hotplug_discard_baseline(self):
        self.watch._cpu()
        self.affinity.return_value = {1}
        self.assertIsNone(self.watch._cpu())
        self.assertEqual(self.watch._cpu(), 90)
        self.cpu.return_value = [0, 25]
        self.assertIsNone(self.watch._cpu())
        self.assertEqual(self.watch._cpu(), 25)
        self.affinity.side_effect = [{1}, {0}, {0}, {0}]
        self.assertIsNone(self.watch._cpu())
        self.assertIsNone(self.watch._cpu())

    def test_all_cores_when_affinity_unavailable(self):
        with patch.object(host_watch.os, "sched_getaffinity", None):
            self.watch._cpu()
            self.assertEqual(self.watch._cpu(), 50)

    def test_errors_remain_distinguishable_from_zero_and_recover(self):
        self.watch._cpu()
        self.watch._sample()
        self.cpu.side_effect = OSError("sensor offline")
        self.memory.return_value.available = 0
        self.watch._sample()
        result = self.watch.summary()
        self.assertIsNone(result["cpu_busy_percent"])
        self.assertEqual(result["memory_available_mib"], 0)
        self.cpu.side_effect = None
        self.cpu.return_value = [0, 1, 0]
        self.memory.side_effect = OSError("sensor offline")
        self.watch._sample()
        self.watch._sample()
        result = self.watch.summary()
        self.assertEqual(result["cpu_busy_percent"], 0)
        self.assertIsNone(result["memory_available_mib"])
        self.assertEqual(result["cpu_peak_percent"], 30)
        self.assertEqual(result["memory_min_mib"], 0)
        self.assertEqual(result["missing_cpu"], 2)
        self.assertEqual(result["missing_memory"], 2)
        self.assertEqual(result["samples"], 4)

    def test_invalid_readings_do_not_poison_extrema(self):
        self.watch._cpu()
        self.cpu.return_value = [float("nan"), 0, 10]
        self.memory.return_value.available = 1001 << 20
        self.watch._sample()
        result = self.watch.summary()
        self.assertIsNone(result["cpu_peak_percent"])
        self.assertIsNone(result["memory_min_mib"])
        json.dumps(result, allow_nan=False)

    def test_stale_data_retains_extrema_but_cannot_supply_current_readings(self):
        with patch.object(host_watch, "monotonic", return_value=0) as clock:
            self.watch._cpu()
            self.watch._sample()
            clock.return_value = 7
            result = self.watch.summary()
            self.assertTrue(result["stale"])
            self.assertIsNone(result["cpu_busy_percent"])
            self.assertIsNone(result["memory_available_mib"])
            self.assertEqual(result["cpu_peak_percent"], 30)
            self.assertEqual(result["memory_min_mib"], 500)
            self.watch._sample()
            self.assertIsNone(self.watch.summary()["cpu_busy_percent"])
            clock.return_value = 9
            self.watch._sample()
            self.assertEqual(self.watch.summary()["cpu_busy_percent"], 30)

    def test_missing_psutil(self):
        with patch.object(host_watch.resources, "psutil", None):
            self.watch._sample()
        result = self.watch.summary()
        self.assertEqual(result["missing_cpu"], 1)
        self.assertEqual(result["missing_memory"], 1)
        self.assertIsNone(result["memory_available_mib"])

    def test_watch_runs_independently_and_stops_on_exception(self):
        done = Event()
        sample = self.watch._sample

        def capture():
            sample()
            if self.watch.summary()["samples"] >= 2:
                done.set()

        with patch.object(self.watch, "_sample", capture), patch.object(host_watch, "_INTERVAL", 0.02):
            with self.assertRaisesRegex(RuntimeError, "worker error"):
                with self.watch as watch:
                    self.assertTrue(done.wait(5))
                    self.assertEqual(watch.summary()["cpu_busy_percent"], 30)
                    raise RuntimeError("worker error")
        self.assertFalse(self.watch._thread.is_alive())
