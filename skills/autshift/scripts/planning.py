# SPDX-License-Identifier: Apache-2.0
"""Validate a task graph and recommend one batch without dispatching anything."""

from datetime import datetime, timedelta, timezone
from graphlib import CycleError, TopologicalSorter

import verify


RESOURCES = ("cpu", "memory_mib", "disk_mib", "vram_mib")
READY = ("open", "failed", "interrupted")
STATES = READY + ("assigned", "running", "review", "verified")


def _integer(value, minimum=0, maximum=2**53 - 1):
    return type(value) is int and minimum <= value <= maximum


def _graph(data):
    verify.fields(data, {"v", "plan", "goal", "tasks"}, "plan")
    if not _integer(data["v"], 1, 1) or not _integer(data["plan"], 1):
        raise verify.InvalidInput("expected version 1 and a positive safe plan number")
    tasks = verify.array(data["tasks"], "tasks")
    if not 1 <= len(tasks) <= 500:
        raise verify.InvalidInput("expected 1 to 500 tasks")
    index = {}
    for task in tasks:
        verify.fields(task, {"id", "required", "depends_on", "priority", "resources"}, "task")
        key = verify.identifier(task["id"], "task")
        if key in index:
            raise verify.InvalidInput("duplicate task identifier")
        index[key] = task
        for field in ("required", "depends_on"):
            items = verify.array(task[field], field)
            if len({verify.identifier(item, field) for item in items}) != len(items):
                raise verify.InvalidInput(f"duplicate identifier in {field}")
        if not task["required"] or not _integer(task["priority"], 0, 4):
            raise verify.InvalidInput("expected required criteria and a priority from 0 to 4")
        needs = task["resources"]
        if not isinstance(needs, dict) or any(
            name not in RESOURCES or not _integer(value, 1) for name, value in needs.items()
        ):
            raise verify.InvalidInput("invalid task resources")

    if verify.identifier(data["goal"], "goal") not in index:
        raise verify.InvalidInput("goal must name a task")
    edges = {key: task["depends_on"] for key, task in index.items()}
    if any(dep not in index for deps in edges.values() for dep in deps):
        raise verify.InvalidInput("unknown task dependency")
    try:
        order = tuple(TopologicalSorter(edges).static_order())
    except CycleError:
        raise verify.InvalidInput("task dependencies contain a cycle") from None
    return index, order


def validate_plan(data: dict) -> None:
    """Raise ValueError on an invalid plan without echoing any user data."""
    _graph(data)


def _free(record, free_key, total_key, reserve):
    if isinstance(record, dict):
        free, total = record.get(free_key), record.get(total_key)
        if _integer(total, 1) and _integer(free, 0, total):
            return max(0, free - reserve)
    return None


def _capacity(snapshot, now):
    if not isinstance(snapshot, dict):
        return {}, "snapshot_missing"
    try:
        observed = datetime.fromisoformat(snapshot["time_utc"])
        age = now - observed
    except (KeyError, TypeError, ValueError, OverflowError):
        return {}, "snapshot_time_unknown"
    if age < timedelta(0):
        return {}, "snapshot_future"
    if age > timedelta(seconds=30):
        return {}, "snapshot_stale"

    capacity = {}
    cpus = snapshot.get("logical_cpus")
    samples = snapshot.get("cpu_busy_percent_samples")
    if (_integer(cpus, 1) and isinstance(samples, list) and len(samples) == 3
            and all(type(x) in (int, float) and 0 <= x <= 100 for x in samples)):
        idle = int(cpus * (100 - max(samples)) / 100)
        capacity["cpu"] = max(0, idle - 1)

    capacity["memory_mib"] = _free(snapshot.get("memory_mib"), "available", "total", 1024)
    volumes = snapshot.get("volumes")
    if isinstance(volumes, list) and volumes and snapshot.get("unknown_locations") == []:
        disk = [_free(v, "free_mib", "total_mib", 1024) for v in volumes]
        if None not in disk:
            capacity["disk_mib"] = min(disk)
    cards = snapshot.get("nvidia")
    if isinstance(cards, list) and cards:
        # A job must fit on one card. Never pool memory across devices.
        free = [_free(card, "free_mib", "total_mib", 512) for card in cards]
        capacity["vram_mib"] = max((value for value in free if value is not None), default=None)
    return capacity, None


def _reserve(capacity, needs):
    for name, amount in needs.items():
        if capacity.get(name) is not None:
            capacity[name] = max(0, capacity[name] - amount)


def recommend(plan: dict, states: dict[str, str], snapshot: dict | None = None,
              *, now: datetime | None = None) -> list[dict]:
    """Return ready tasks in stable priority order, without modifying inputs."""
    tasks, order = _graph(plan)
    if (not isinstance(states, dict) or states.keys() != tasks.keys()
            or any(state not in STATES for state in states.values())):
        raise verify.InvalidInput("expected one known state per task")
    if now is None:
        now = datetime.now(timezone.utc)
    if not isinstance(now, datetime) or now.utcoffset() is None:
        raise verify.InvalidInput("expected a timezone-aware current time")
    capacity, clock_issue = _capacity(snapshot, now)
    complete = set()
    ready = set()
    for key in order:
        if states[key] == "assigned":
            _reserve(capacity, tasks[key]["resources"])
        # Even a verified intermediate task cannot hide an unverified ancestor.
        if all(dep in complete for dep in tasks[key]["depends_on"]):
            if states[key] == "verified":
                complete.add(key)
            elif states[key] in READY:
                ready.add(key)

    goal_path = {plan["goal"]}
    for key in reversed(order):
        if key in goal_path:
            goal_path.update(tasks[key]["depends_on"])
    ranked = sorted((key for key in tasks if key in ready),
                    key=lambda key: (key not in goal_path, tasks[key]["priority"]))
    results = []
    for key in ranked:
        needs = tasks[key]["resources"]
        unknown, short = [], []
        if clock_issue and needs:
            unknown.append(clock_issue)
        else:
            for name in RESOURCES:
                if name not in needs:
                    continue
                if capacity.get(name) is None:
                    unknown.append("unknown_" + name)
                elif needs[name] > capacity[name]:
                    short.append("insufficient_" + name)
        decision = "inspect" if unknown else "wait" if short else "start"
        if decision == "start":
            _reserve(capacity, needs)
        results.append({"task": key, "for_goal": key in goal_path,
                        "decision": decision, "reasons": unknown + short})
    return results
