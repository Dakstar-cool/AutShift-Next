# SPDX-License-Identifier: Apache-2.0
"""Rank queued attempts and divide the currently available dispatch budget.

The ledger still owns dependency verification and counts skips on actual starts.
Disk and GPU figures are scheduling estimates, never OS-enforced reservations.
"""

from datetime import datetime, timezone
from math import ceil

import planning
import verify


MIN_CPU_PERCENT = 1
MIN_MEMORY_MIB = 256
AGING_SKIPS = 8
_OPTIONAL = ("disk_mib", "vram_mib")
_CHECKS = ("test", "build-test")


def _validate(tasks, waiting, active):
    seen, attempts = set(), set()
    for rows in (waiting, active):
        if not isinstance(rows, list):
            raise ValueError("expected lists of queued and active attempts")
        for item in rows:
            task = item.get("task") if isinstance(item, dict) else None
            if not isinstance(task, str) or task not in tasks or task in seen:
                raise ValueError("unknown or duplicate dispatch task")
            seen.add(task)
    for item in waiting:
        attempt = verify.identifier(item.get("attempt"), "attempt")
        priority = item.get("priority")
        if (attempt in attempts or not planning._integer(item.get("seq"))
                or not planning._integer(item.get("skips"))
                or priority is not None and not planning._integer(priority, 0, 4)):
            raise ValueError("invalid queued attempt")
        attempts.add(attempt)
    for item in active:
        if (not planning._integer(item.get("cpu_percent"), 1, 100)
                or not planning._integer(item.get("memory_mib"), 1, 2**30)):
            raise ValueError("invalid active reservation")
    return seen


def _rank(tasks, order, goal, waiting, pending):
    # A missing dependency is for the ledger to verify. A dependency known to
    # be queued or executing here cannot yet have completed.
    blocked = set()
    for task in order:
        if any(dep in pending or dep in blocked for dep in tasks[task]["depends_on"]):
            blocked.add(task)
    overrides = {w["task"]: w["priority"] for w in waiting if w.get("priority") is not None}
    priorities = {key: overrides.get(key, task["priority"]) for key, task in tasks.items()}
    depth = {goal: 0}
    for task in reversed(order):
        for dep in tasks[task]["depends_on"]:
            if task in depth:
                depth[dep] = max(depth.get(dep, 0), depth[task] + 1)
            if dep not in overrides:
                priorities[dep] = min(priorities[dep], priorities[task])

    ranked = []
    for item in waiting:
        key = item["task"]
        row = dict(attempt=item["attempt"], for_goal=key in depth, depth=depth.get(key, 0),
                   priority=priorities[key], cpu_percent=0, memory_mib=0)
        # Aged work is FIFO regardless of priority, including off-goal work.
        rank = ((0, 0, 0, 0) if item["skips"] >= AGING_SKIPS else
                (1, key not in depth, priorities[key], -row["depth"]))
        ranked.append((rank, item["seq"], item["attempt"], key, row))
    return sorted(ranked), blocked


def _available(snapshot, now, tasks, active, cpu_percent, memory_mib, cpus, reserve_mib):
    free, issue = planning._capacity(snapshot, now)
    if issue:
        return {}, {}, issue
    free["memory_mib"] = planning._free(snapshot.get("memory_mib"), "available", "total", reserve_mib)
    if free.get("cpu") is not None:
        # Preserve fractional idle CPU. A whole spare core on a single-core
        # machine would prevent even a 1% worker from starting.
        usable = min(cpus, snapshot["logical_cpus"])
        idle = usable * (100 - max(snapshot["cpu_busy_percent_samples"]))
        spare = 100 if usable > 2 else 0
        free["cpu"] = max(0, int((idle - spare) // cpus))
    after_drain = free.copy()
    for resource, limit, field in (("cpu", cpu_percent, "cpu_percent"),
                                   ("memory_mib", memory_mib, "memory_mib")):
        if free.get(resource) is not None:
            used = sum(item[field] for item in active)
            # Only reservations granted after sampling are missing from the
            # measurement. Every active ceiling still counts against the cap.
            new = sum(item[field] for item in active if item.get("unsampled") is True)
            after_drain[resource] = min(limit, free[resource] + used - new)
            free[resource] = max(0, min(free[resource] - new, limit - used))
    for item in active:
        needs = tasks[item["task"]]["resources"]
        planning._reserve(free, {k: needs[k] for k in _OPTIONAL if k in needs})
    return free, after_drain, None


def _minimum(resources, cpus):
    return {
        "cpu": max(MIN_CPU_PERCENT, (resources.get("cpu", 0) * 100 + cpus - 1) // cpus),
        "memory_mib": max(MIN_MEMORY_MIB, resources.get("memory_mib", 0)),
        **{name: resources[name] for name in _OPTIONAL if name in resources},
    }


def _share(starts, free):
    # Equal ranks get equal weights. Distribute whole-unit rounding remainders
    # in queue order so recalculations are deterministic.
    tiers = sorted({rank for rank, _ in starts})
    weights = [len(tiers) - tiers.index(rank) for rank, _ in starts]
    for key, field in (("cpu", "cpu_percent"), ("memory_mib", "memory_mib")):
        extra = [free[key] * weight // sum(weights) for weight in weights]
        remainder = free[key] - sum(extra)
        for index, (_, row) in enumerate(starts):
            row[field] += extra[index] + (index < remainder)


def decide(plan, waiting, active, snapshot, *, cpu_percent, memory_mib, jobs, cpus,
           now=None, check_jobs=None, reserve_mib=1024, preferences=None) -> list[dict]:
    """Return one ranked decision per waiting attempt, without reserving or mutating state."""
    tasks, order = planning._graph(plan)
    pending = _validate(tasks, waiting, active)
    if now is None:
        now = datetime.now(timezone.utc)
    if (not planning._integer(cpu_percent, 1, 100) or not planning._integer(memory_mib, 1, 2**30)
            or not planning._integer(jobs, 1, 8) or not planning._integer(cpus, 1)
            or check_jobs is not None and not planning._integer(check_jobs, 1, jobs)
            or not planning._integer(reserve_mib, 256, 2**30)
            or not isinstance(now, datetime) or now.utcoffset() is None):
        raise ValueError("invalid dispatch budget or clock")
    ranked, blocked = _rank(tasks, order, plan["goal"], waiting, pending)
    free, drained, clock_issue = _available(snapshot, now, tasks, active,
                                             cpu_percent, memory_mib, cpus, reserve_mib)
    checks = {item["task"] for item in waiting if item.get("kind") in _CHECKS}
    busy = sum(item.get("kind") in _CHECKS for item in active)
    results, starts = [], []
    for rank, _, _, key, row in ranked:
        results.append(row)
        needs = _minimum(tasks[key]["resources"], cpus)
        unknown = ([clock_issue] if clock_issue else
                   ["unknown_" + k for k in needs if free.get(k) is None])
        reasons = []
        if key in blocked:
            reasons.append("dependency_pending")
        if len(active) + len(starts) >= jobs:
            reasons.append("jobs_full")
        if key in checks and check_jobs is not None and busy >= check_jobs:
            reasons.append("check_jobs")
        short = ["insufficient_" + k for k, n in needs.items()
                 if free.get(k) is not None and n > free[k]]
        if unknown or reasons or short:
            row.update(decision="inspect" if unknown else "wait", reasons=unknown + reasons + short)
            # Backfill around a large job until it ages. Then preserve enough
            # space for it as running workers drain. An impossible or unknown
            # request must never freeze the rest of the queue.
            if (not rank[0] and active and not unknown and not reasons
                    and all(n <= drained[k] for k, n in needs.items())):
                planning._reserve(free, needs)
            continue
        # When available, reserve observed peaks before sharing surplus across lower-ranked jobs.
        # Predictions never prevent the first eligible task from fitting within its explicit caps.
        prediction = (preferences or {}).get(row["attempt"], {})
        for field, metric in (("cpu", "expected_cpu_percent"), ("memory_mib", "expected_mib")):
            value = prediction.get(metric)
            if value is not None:
                needs[field] = max(needs[field], min(free[field], ceil(value)))
        planning._reserve(free, needs)
        busy += key in checks
        row.update(decision="start", reasons=[], cpu_percent=needs["cpu"], memory_mib=needs["memory_mib"])
        starts.append((rank, row))
    if starts:
        _share(starts, free)
    return results
