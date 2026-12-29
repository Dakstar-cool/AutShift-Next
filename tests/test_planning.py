# SPDX-License-Identifier: Apache-2.0
"""Use a fixed clock and synthetic readings in the resources.py format."""

from copy import deepcopy
from datetime import datetime, timedelta, timezone
from pathlib import Path
import sys
import unittest
from unittest.mock import patch


SCRIPTS = Path(__file__).resolve().parents[1] / "skills/autshift/scripts"
with patch.object(sys, "path", [str(SCRIPTS), *sys.path]):
    from planning import recommend, validate_plan


NOW = datetime(2026, 12, 29, 12, tzinfo=timezone.utc)


def task(key, deps=(), priority=2, **resources):
    return dict(id=key, required=["review"], depends_on=list(deps),
                priority=priority, resources=resources)


def plan(*tasks):
    return dict(v=1, plan=1, goal=tasks[0]["id"], tasks=list(tasks))


def snapshot():
    return {
        "time_utc": NOW.isoformat(), "logical_cpus": 8,
        "cpu_busy_percent_samples": [0.0, 25.0, 12.5],
        "memory_mib": {"available": 4096, "total": 8192},
        "volumes": [{"volume": "vol", "roles": ["project", "temp"],
                     "free_mib": 4096, "total_mib": 12288}],
        "unknown_locations": [],
        "nvidia": [{"busy_percent": 20, "free_mib": 2048, "total_mib": 4096}],
    }


def decisions(data, readings=None, **states):
    current = {item["id"]: "open" for item in data["tasks"]}
    rows = recommend(data, current | states, readings, now=NOW)
    return [(row["task"], row["decision"]) for row in rows]


class PlanTests(unittest.TestCase):
    def test_strict_schema_identifiers_and_integers(self):
        for change in (dict(v=True), dict(plan=False), dict(plan=0), dict(plan=2**53),
                       dict(goal="unknown"), dict(tasks=[]), dict(extra=1)):
            with self.subTest(change=change), self.assertRaises(ValueError):
                validate_plan(plan(task("A")) | change)
        for change in (dict(id="bad id"), dict(required=[]), dict(required=["a", "a"]),
                       dict(required=[{}]), dict(depends_on="B"), dict(priority=True),
                       dict(priority=-1), dict(priority=5), dict(resources=[]),
                       dict(resources={"cpu": 0}), dict(resources={"memory_mib": 0.1}),
                       dict(resources={"disk_mib": True}), dict(resources={"vram_mib": 2**53}),
                       dict(resources={"power": 1}), dict(command="untrusted")):
            data = plan(task("A"))
            data["tasks"][0].update(change)
            with self.subTest(change=change), self.assertRaises(ValueError):
                validate_plan(data)
        for obj in (plan(task("A")), task("A")):
            for key in obj:
                partial = obj.copy()
                del partial[key]
                data = partial if "tasks" in obj else plan(task("A")) | {"tasks": [partial]}
                with self.subTest(missing=key), self.assertRaises(ValueError):
                    validate_plan(data)

    def test_invalid_graphs_do_not_echo_identifiers(self):
        for data in (plan(task("A"), task("A")), plan(task("A", ["secret"])),
                     plan(task("A", ["B", "B"]), task("B")), plan(task("A", ["A"])),
                     plan(task("A"), task("B", ["secret"]), task("secret", ["B"]))):
            with self.subTest(data=data), self.assertRaises(ValueError) as error:
                validate_plan(data)
            self.assertNotIn("secret", str(error.exception))

    def test_long_chain_and_limit(self):
        data = plan(*(task(str(i), [str(i + 1)] if i < 499 else []) for i in range(500)))
        self.assertIsNone(validate_plan(data))
        self.assertEqual(decisions(data), [("499", "start")])
        data["tasks"].append(task("extra"))
        with self.assertRaises(ValueError):
            validate_plan(data)

    def test_state_map_and_clock(self):
        data = plan(task("T"))
        for states in ({}, {"T": "open", "extra": "open"}, {"T": []}, {"T": "done"}):
            with self.subTest(states=states), self.assertRaises(ValueError):
                recommend(data, states)
        with self.assertRaises(ValueError):
            recommend(data, {"T": "open"}, now=NOW.replace(tzinfo=None))

    def test_goal_ancestors_then_ascending_priority_then_input_order(self):
        data = plan(task("goal", ["join"]), task("other", priority=0),
                    task("join", ["Z", "A", "B"]), task("Z", priority=4),
                    task("A", priority=4), task("B", priority=1))
        states = {item["id"]: "open" for item in data["tasks"]}
        states.update(Z="failed", B="interrupted")
        before = deepcopy((data, states))
        rows = recommend(data, states)
        self.assertEqual([(r["task"], r["for_goal"]) for r in rows],
                         [("B", True), ("Z", True), ("A", True), ("other", False)])
        self.assertEqual((data, states), before)

    def test_all_ancestors_must_be_verified(self):
        data = plan(task("goal", ["B"]), task("B", ["A"]), task("A"))
        for state in ("assigned", "running", "review"):
            self.assertEqual(decisions(data, A=state, B="verified"), [])
        self.assertEqual(decisions(data, A="verified", B="verified"), [("goal", "start")])


class CapacityTests(unittest.TestCase):
    def test_freshness_boundary_and_missing_clock(self):
        data = plan(task("build", cpu=1), task("read"))
        for stamp, issue in [(None, "snapshot_time_unknown"), ("invalid", "snapshot_time_unknown"),
                             ("2026-12-29T12:00", "snapshot_time_unknown"),
                             ((NOW + timedelta(seconds=1)).isoformat(), "snapshot_future"),
                             ((NOW - timedelta(seconds=31)).isoformat(), "snapshot_stale")]:
            readings = snapshot() | {"time_utc": stamp}
            rows = recommend(data, {"build": "open", "read": "open"}, readings, now=NOW)
            self.assertEqual(rows[0], dict(task="build", for_goal=True,
                                           decision="inspect", reasons=[issue]))
            self.assertEqual(rows[1]["decision"], "start")
        readings = snapshot() | {"time_utc": (NOW - timedelta(seconds=30)).isoformat()}
        self.assertEqual(decisions(data, readings)[0], ("build", "start"))
        self.assertEqual(decisions(data)[0], ("build", "inspect"))

    def test_unknown_measurements_are_local_to_each_request(self):
        data = plan(task("build", cpu=1, memory_mib=1, vram_mib=1), task("copy", disk_mib=1))
        readings = snapshot()
        readings.update(cpu_busy_percent_samples=[0, True, 0], memory_mib=None)
        del readings["nvidia"]
        rows = recommend(data, {"build": "open", "copy": "open"}, readings, now=NOW)
        self.assertEqual(rows[0]["reasons"], ["unknown_cpu", "unknown_memory_mib", "unknown_vram_mib"])
        self.assertEqual(rows[1]["decision"], "start")
        readings["unknown_locations"] = ["extra-1"]
        self.assertEqual(decisions(data, readings)[1], ("copy", "inspect"))

    def test_assigned_and_new_starts_consume_capacity_once(self):
        data = plan(task("first", cpu=2, memory_mib=2048), task("assigned", cpu=2),
                    task("running", cpu=3, memory_mib=4096), task("next", cpu=2),
                    task("last", cpu=1, memory_mib=1024))
        readings = snapshot()
        before = deepcopy(readings)
        self.assertEqual(decisions(data, readings, assigned="assigned", running="running"),
                         [("first", "start"), ("next", "wait"), ("last", "start")])
        self.assertEqual(readings, before)

    def test_no_partial_reservation_and_no_pooling_disks_or_gpus(self):
        data = plan(task("A", disk_mib=1025, memory_mib=2000), task("B", vram_mib=1537),
                    task("C", disk_mib=1024, memory_mib=3072, vram_mib=1536),
                    task("D", memory_mib=1), task("E", vram_mib=1))
        readings = snapshot()
        readings["volumes"].append(dict(volume="cache", roles=["extra-1"],
                                         free_mib=2048, total_mib=8192))
        readings["nvidia"].append(readings["nvidia"][0].copy())
        self.assertEqual(decisions(data, readings), [("A", "wait"), ("B", "wait"),
                         ("C", "start"), ("D", "wait"), ("E", "wait")])

    def test_no_free_vram_is_distinct_from_unknown_vram(self):
        data = plan(task("gpu", vram_mib=1))
        for cards in (None, [], [None], [{"free_mib": 4096, "total_mib": 1024}]):
            self.assertEqual(decisions(data, snapshot() | {"nvidia": cards}), [("gpu", "inspect")])
        readings = snapshot()
        readings["nvidia"][0]["free_mib"] = 0
        self.assertEqual(decisions(data, readings), [("gpu", "wait")])
