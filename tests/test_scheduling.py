# SPDX-License-Identifier: Apache-2.0
"""Deterministic queue ranking and admission without workers, telemetry or SQLite."""

from copy import deepcopy
from datetime import datetime, timedelta, timezone
from pathlib import Path
import sys
import unittest
from unittest.mock import patch


SCRIPTS = Path(__file__).resolve().parents[1] / "skills/autshift/scripts"
with patch.object(sys, "path", [str(SCRIPTS), *sys.path]):
    import scheduling


NOW = datetime(2026, 12, 29, 12, tzinfo=timezone.utc)


def task(key, deps=(), priority=2, **resources):
    return dict(id=key, required=["review"], depends_on=list(deps),
                priority=priority, resources=resources)


def plan(*tasks):
    return dict(v=1, plan=1, goal=tasks[0]["id"], tasks=list(tasks))


def queued(key, seq, skips=0, priority=None):
    return dict(task=key, attempt="run-" + key, seq=seq, skips=skips, priority=priority)


def active(key, cpu=10, memory=512):
    return dict(task=key, cpu_percent=cpu, memory_mib=memory)


def snapshot(cpus=12, busy=0, available=8192):
    return {
        "time_utc": NOW.isoformat(), "logical_cpus": cpus,
        "cpu_busy_percent_samples": [0.0, busy, 0.0],
        "memory_mib": {"available": available, "total": 16384},
        "volumes": [{"volume": "vol", "roles": ["project", "temp"],
                     "free_mib": 2000, "total_mib": 8192}],
        "unknown_locations": [],
        "nvidia": [{"busy_percent": 20, "free_mib": 2048, "total_mib": 4096}],
    }


def decide(data, waiting, running=None, **options):
    defaults = dict(cpu_percent=25, memory_mib=2048, jobs=2, cpus=12, now=NOW, snapshot=snapshot())
    return scheduling.decide(data, waiting, [] if running is None else running, **(defaults | options))


class RankingTests(unittest.TestCase):
    def test_longest_path_inheritance_and_off_goal_priority(self):
        data = plan(task("goal", ["long", "short", "merge"]),
                    task("short", priority=4), task("merge", ["long"], priority=4),
                    task("long", priority=4), task("other", priority=0))
        waiting = [queued("other", 1), queued("short", 2), queued("long", 3)]
        rows = decide(data, waiting, jobs=3, cpu_percent=30, memory_mib=1800)
        self.assertEqual([(r["attempt"], r["for_goal"], r["depth"], r["priority"]) for r in rows],
                         [("run-long", True, 2, 2), ("run-short", True, 1, 2),
                          ("run-other", False, 0, 0)])
        self.assertEqual([(r["cpu_percent"], r["memory_mib"]) for r in rows],
                         [(15, 772), (10, 600), (5, 428)])

    def test_operator_override_and_fifo_ties(self):
        data = plan(task("goal", ["a", "b", "c"], priority=1),
                    task("a"), task("b"), task("c"))
        waiting = [queued("a", 4), queued("b", 3), queued("c", 2, priority=4)]
        self.assertEqual([r["attempt"] for r in decide(data, waiting)], ["run-b", "run-a", "run-c"])
        waiting[-1]["priority"] = 0
        rows = decide(data, waiting, jobs=1)
        self.assertEqual((rows[0]["attempt"], rows[0]["priority"]), ("run-c", 0))
        self.assertIn("jobs_full", rows[1]["reasons"])

    def test_visible_pending_prerequisites_block_even_through_missing_intermediate(self):
        data = plan(task("goal", ["join"]), task("join", ["first"]), task("first"))
        rows = decide(data, [queued("goal", 1), queued("first", 2)])
        self.assertEqual([r["decision"] for r in rows], ["start", "wait"])
        self.assertIn("dependency_pending", rows[1]["reasons"])
        rows = decide(data, [queued("goal", 1)], [active("first")])
        self.assertEqual(rows[0]["reasons"], ["dependency_pending"])

    def test_bounded_bypass_then_fifo_including_off_goal_work(self):
        data = plan(task("goal", priority=0), task("old", priority=4), task("older", priority=4))
        age = scheduling.AGING_SKIPS
        pending = [queued("goal", 3), queued("old", 2, age - 1), queued("older", 1, age - 1)]
        self.assertEqual(decide(data, pending, jobs=1)[0]["attempt"], "run-goal")
        for item in pending[1:]:
            item["skips"] += 1
        rows = decide(data, pending, jobs=1)
        self.assertEqual([r["attempt"] for r in rows], ["run-older", "run-old", "run-goal"])
        self.assertEqual(rows[0]["decision"], "start")

    def test_aged_large_job_gets_space_to_drain_without_blocking_impossible_work(self):
        data = plan(task("large", memory_mib=1024), task("running"), task("small"))
        waiting = [queued("large", 1), queued("small", 2)]
        running = [active("running")]
        def choices(active_jobs):
            return [r["decision"] for r in decide(data, waiting, active_jobs, memory_mib=1024)]
        self.assertEqual(choices(running), ["wait", "start"])
        waiting[0]["skips"] = scheduling.AGING_SKIPS
        self.assertEqual(choices(running), ["wait", "wait"])
        self.assertEqual(choices([]), ["start", "wait"])
        data["tasks"][0]["resources"]["memory_mib"] = 1025
        self.assertEqual(choices(running), ["wait", "start"])
        data["tasks"][0]["resources"] = {"disk_mib": 977}
        self.assertEqual(choices(running), ["wait", "start"])

    def test_long_chain_uses_iterative_graph_traversal(self):
        data = plan(*(task(str(i), [str(i + 1)] if i < 499 else []) for i in range(500)))
        self.assertEqual(decide(data, [queued("499", 1)])[0]["depth"], 499)


class BudgetTests(unittest.TestCase):
    def test_small_host_two_workers_preserve_headroom_and_minima(self):
        data = plan(task("build", memory_mib=512), task("lint", memory_mib=512))
        waiting = [queued("build", 1), queued("lint", 2)]
        rows = decide(data, waiting, snapshot=snapshot(available=2500))
        self.assertEqual([(r["cpu_percent"], r["memory_mib"]) for r in rows], [(17, 814), (8, 662)])
        self.assertTrue(all(r["decision"] == "start" and not r["reasons"] for r in rows))

    def test_active_caps_not_subtracted_twice_from_live_measurements(self):
        data = plan(task("first"), task("second", cpu=1, memory_mib=512))
        active_jobs = [active("first", 12, 1000)]
        row, = decide(data, [queued("second", 2)], active_jobs,
                      snapshot=snapshot(busy=80, available=1800))
        self.assertEqual((row["cpu_percent"], row["memory_mib"]), (11, 776))
        row, = decide(data, [queued("second", 2)], active_jobs)
        self.assertEqual((row["cpu_percent"], row["memory_mib"]), (13, 1048))
        row, = decide(data, [queued("second", 2)], active_jobs, jobs=1)
        self.assertEqual((row["decision"], row["cpu_percent"], row["memory_mib"]), ("wait", 0, 0))
        self.assertIn("jobs_full", row["reasons"])

    def test_same_sample_is_not_spent_twice(self):
        data = plan(task("goal", ["a", "b"]), task("a"), task("b"))
        waiting = [queued("a", 1), queued("b", 2)]
        options = dict(cpu_percent=100, memory_mib=8192, snapshot=snapshot(busy=50, available=3072))
        first, second = decide(data, waiting, **options)
        self.assertEqual((first["memory_mib"], second["memory_mib"]), (1024, 1024))
        running = [active("a", first["cpu_percent"], first["memory_mib"]) | {"unsampled": True}]
        remaining, = decide(data, waiting[1:], running, **options)
        self.assertEqual(remaining, second)
        self.assertEqual(first["cpu_percent"] + remaining["cpu_percent"], 41)
        running[0]["unsampled"] = False
        fresh, = decide(data, waiting[1:], running, **options)
        self.assertEqual((fresh["cpu_percent"], fresh["memory_mib"]), (41, 2048))

    def test_check_slots_include_running_and_new_batches_without_holding_spare_capacity(self):
        data = plan(task("first"), task("second"), task("code"))
        waiting = [queued("first", 1) | {"kind": "test"},
                   queued("second", 2) | {"kind": "build-test"}]
        first, second = decide(data, waiting, check_jobs=1)
        self.assertEqual((first["cpu_percent"], first["memory_mib"]), (25, 2048))
        self.assertEqual((second["decision"], second["reasons"]), ("wait", ["check_jobs"]))
        waiting[1]["skips"] = scheduling.AGING_SKIPS
        running = [active("first") | {"kind": "test"}]
        held, coding = decide(data, waiting[1:] + [queued("code", 3)], running, check_jobs=1)
        self.assertEqual(held["reasons"], ["check_jobs"])
        self.assertEqual((coding["decision"], coding["cpu_percent"], coding["memory_mib"]),
                         ("start", 15, 1536))
        both = decide(data, waiting, check_jobs=2)
        self.assertEqual([row["decision"] for row in both], ["start", "start"])

    def test_requested_cores_round_up_and_unfit_head_does_not_consume_capacity(self):
        data = plan(task("large", cpu=2, memory_mib=1200), task("small", cpu=1))
        waiting = [queued("large", 1), queued("small", 2)]
        first, second = decide(data, waiting, cpu_percent=16, memory_mib=1100)
        self.assertEqual(first["reasons"], ["insufficient_cpu", "insufficient_memory_mib"])
        self.assertEqual((second["decision"], second["cpu_percent"], second["memory_mib"]),
                         ("start", 16, 1100))
        first, second = decide(data, waiting, cpu_percent=26, memory_mib=1456)
        self.assertEqual((first["cpu_percent"], second["cpu_percent"]), (17, 9))
        self.assertEqual((first["memory_mib"], second["memory_mib"]), (1200, 256))

    def test_small_cpu_sets_preserve_fractional_capacity(self):
        data = plan(task("a"))
        for cores, busy, expected in ((1, 0, 100), (1, 99, 1), (2, 57, 43), (2, 100, 0)):
            with self.subTest(cores=cores, busy=busy):
                row, = decide(data, [queued("a", 1)], cpus=cores, cpu_percent=100,
                              snapshot=snapshot(cpus=cores, busy=busy))
                self.assertEqual(row["cpu_percent"], expected)
                self.assertEqual(row["decision"], "start" if expected else "wait")
        row, = decide(data, [queued("a", 1)], memory_mib=255)
        self.assertEqual(row["reasons"], ["insufficient_memory_mib"])

    def test_disk_and_gpu_are_accounted_without_pooling_or_partial_reservations(self):
        data = plan(task("first", disk_mib=720, vram_mib=1024), task("next", disk_mib=1, vram_mib=1),
                    task("active", disk_mib=256, vram_mib=512))
        readings = snapshot()
        readings["nvidia"].append(readings["nvidia"][0].copy())
        readings["volumes"].append(dict(total_mib=8192, free_mib=8000))
        waiting = [queued("first", 1), queued("next", 2)]
        running = [active("active")]
        before = deepcopy((data, waiting, running, readings))
        first, second = decide(data, waiting, running, jobs=3, snapshot=readings)
        self.assertEqual(first["decision"], "start")
        self.assertEqual(second["reasons"], ["insufficient_disk_mib", "insufficient_vram_mib"])
        self.assertEqual(before, (data, waiting, running, readings))

    def test_clock_and_required_telemetry_fail_closed_even_for_default_requests(self):
        data = plan(task("a"))
        for change, expected in (
            (None, "snapshot_missing"), ({"time_utc": "invalid"}, "snapshot_time_unknown"),
            ({"time_utc": (NOW - timedelta(seconds=31)).isoformat()}, "snapshot_stale"),
            ({"time_utc": (NOW + timedelta(seconds=1)).isoformat()}, "snapshot_future"),
            ({"memory_mib": None}, "unknown_memory_mib"),
            ({"cpu_busy_percent_samples": [0, False, 0]}, "unknown_cpu"),
        ):
            readings = None if change is None else snapshot() | change
            with self.subTest(expected=expected):
                row, = decide(data, [queued("a", 1)], snapshot=readings)
                self.assertEqual((row["decision"], row["reasons"]), ("inspect", [expected]))
                self.assertEqual((row["cpu_percent"], row["memory_mib"]), (0, 0))

    def test_missing_optional_telemetry_is_local_to_the_request(self):
        data = plan(task("gpu", vram_mib=1, disk_mib=1), task("plain"))
        waiting = [queued("gpu", 1, scheduling.AGING_SKIPS), queued("plain", 2)]
        readings = snapshot() | {"nvidia": None, "unknown_locations": ["temp"]}
        first, second = decide(data, waiting, snapshot=readings)
        self.assertEqual(first["decision"], "inspect")
        self.assertEqual(first["reasons"], ["unknown_disk_mib", "unknown_vram_mib"])
        self.assertEqual(second["decision"], "start")

    def test_integer_shares_never_exceed_caps_or_slots(self):
        data = plan(*(task(str(i), priority=i % 5) for i in range(8)))
        waiting = [queued(str(i), i) for i in range(8)]
        for slots in (1, 3, 8):
            for cpu in (1, 5, 27, 100):
                for memory in (100, 256, 1500, 7000):
                    rows = decide(data, waiting, jobs=slots, cpu_percent=cpu, memory_mib=memory)
                    starts = [r for r in rows if r["decision"] == "start"]
                    self.assertEqual(len(starts), min(slots, cpu, memory // 256))
                    self.assertLessEqual(sum(r["cpu_percent"] for r in starts), min(cpu, 91))
                    self.assertLessEqual(sum(r["memory_mib"] for r in starts), memory)
                    self.assertTrue(all(r["cpu_percent"] >= 1 and r["memory_mib"] >= 256 for r in starts))

    def test_invalid_budget_rows_and_duplicate_reservations_are_rejected(self):
        data = plan(task("a"), task("b"))
        for options in (dict(cpu_percent=True), dict(cpu_percent=101), dict(cpus=0), dict(jobs=9),
                        dict(check_jobs=0), dict(check_jobs=3), dict(check_jobs=True),
                        dict(memory_mib=-1), dict(now=NOW.replace(tzinfo=None))):
            with self.assertRaises(ValueError):
                decide(data, [queued("a", 1)], **options)
        for row in (queued("other", 1), queued("a", 1, -1), queued("a", 1, priority=True),
                    queued("a", 1, priority=5), queued("a", False), {}):
            with self.assertRaises(ValueError):
                decide(data, [row])
        with self.assertRaises(ValueError):
            decide(data, [queued("a", 1)], [active("a")])
        with self.assertRaises(ValueError):
            decide(data, [queued("a", 1)], [active("b", cpu=0)])
        with self.assertRaises(ValueError):
            decide(data, [queued("a", 1), queued("b", 2) | {"attempt": "run-a"}])
        self.assertEqual(decide(data, []), [])
