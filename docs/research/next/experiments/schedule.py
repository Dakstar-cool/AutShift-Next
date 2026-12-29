"""Synthetic non-preemptive schedule. No subprocesses, host readings or project data."""
from graphlib import TopologicalSorter
from itertools import permutations
from statistics import median

# Duration in minutes, incremental (CPU slots, GiB RAM, GiB VRAM, devices), predecessors.
jobs = {
    "ml": (40, (3, 7, 6, 0), ()),
    "notes": (6, (1, 1, 0, 0), ()),
    "api": (8, (2, 3, 0, 0), ()),
    "build": (16, (5, 9, 0, 0), ("api",)),
    "test": (9, (2, 3, 0, 1), ("build",)),
    "package": (5, (2, 3, 0, 0), ("test",)),
}
topo = list(TopologicalSorter({k: v[2] for k, v in jobs.items()}).static_order())
path = {"package"}
for k in reversed(topo):
    if k in path:
        path.update(jobs[k][2])


def simulate(order, rule, ram=12, ml_duration=40):
    cap = (6, ram, 8, 1)
    durations = {k: v[0] for k, v in jobs.items()} | {"ml": ml_duration}
    # Release times are integer here. Jump to the next completion.
    pending = list(order)
    running, done, starts = {}, {}, {}
    t = 0

    def fits(active):
        return all(sum(jobs[k][1][i] for k in active) <= c for i, c in enumerate(cap))

    while pending or running:
        for k in list(running):
            if running[k] == t:
                done[k] = running.pop(k)
        ready = [k for k in pending if set(jobs[k][2]) <= done.keys()]
        if rule != "fifo":
            ready.sort(key=lambda k: k not in path)
        for k in ready:
            if rule == "serial" and running:
                break
            if not fits([*running, k]):
                continue
            if rule == "reserve" and k not in path:
                # Single next release job in this chain. No reservation after the last.
                active = next((p for p in running if p in path), None)
                if active:
                    at = running[active]
                    future = [p for p in pending if p in path and active in jobs[p][2]]
                    survivors = [p for p in running if running[p] > at]
                    if t + durations[k] > at and future and not fits([*survivors, k, future[0]]):
                        continue
            pending.remove(k)
            starts[k] = t
            running[k] = t + durations[k]
            assert fits(running)
        if running:
            t = min(running.values())
        elif pending:
            raise ValueError("unschedulable")
    assert all(starts[k] >= done[p] for k in jobs for p in jobs[k][2])
    return done["package"], max(done.values()), starts["ml"], starts


if __name__ == "__main__":
    for d in (6, 15, 40):
        for rule in ("serial", "fifo", "priority", "reserve"):
            row = simulate(jobs, rule, ml_duration=d)
            sample = [simulate(order, rule, ml_duration=d)[0] for order in permutations(jobs)]
            print(d, rule, row, "release min/median/max", min(sample), median(sample), max(sample))
    assert simulate(jobs, "reserve")[:3] == (38, 64, 24)
    assert simulate(jobs, "priority")[0] > simulate(jobs, "reserve")[0]
    assert simulate(jobs, "reserve", ml_duration=6)[2] == 0
    assert simulate(jobs, "serial")[1] == sum(v[0] for v in jobs.values())
