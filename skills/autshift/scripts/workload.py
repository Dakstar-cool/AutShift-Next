# SPDX-License-Identifier: Apache-2.0
"""Operation-scoped process trees. Never sample unrelated processes or store command lines."""

from contextlib import contextmanager
import json
import math
import os
from threading import RLock, local
import time

import resources


_context = local()


def _process(pid):
    ps = resources.psutil
    if ps is None or type(pid) is not int or pid < 1:
        return None
    try:
        return ps.Process(pid)
    except (OSError, ps.Error, ValueError):
        return None


def _members(root):
    """Keep psutil's original process identity, including creation time, across samples."""
    ps = resources.psutil
    if root is None or ps is None:
        return
    try:
        if not root.is_running():
            return
        yield root
        yield from root.children(recursive=True)
    except (ps.Error, OSError, NotImplementedError):
        return


def _point(process):
    ps = resources.psutil
    try:
        if not process.is_running():
            return None
        key = process.pid, process.create_time()
        with process.oneshot():
            times = process.cpu_times()
            rss = process.memory_info().rss
            try:
                io = process.io_counters()
                count = io.read_bytes + io.write_bytes
            except (ps.Error, AttributeError, OSError, NotImplementedError):
                count = None
        if process.is_running():
            return key, (times.user + times.system, rss, count)
    except (ps.Error, OSError, NotImplementedError):
        pass
    return None


class Observation:
    """One review, edit or group of checks. Parallel roots contribute to the same sample."""

    def __init__(self, total_cpu):
        self.lock = RLock()
        self.roots = {}
        self.previous = {}
        self.last = None
        self.cpu = 0.0
        self.bytes = None
        self.total_cpu = total_cpu
        self.current_cpu = total_cpu
        self.cores = len(os.sched_getaffinity(0)) if hasattr(os, "sched_getaffinity") else os.cpu_count() or 1
        self.data = dict(samples=0, rss_peak_mib=None, cpu_peak_percent=None, cpu_seconds=None,
                         io_mib=None, live_cpu_percent=None, cpu_adjustment=None)

    def adjust(self, percent):
        with self.lock:
            self.current_cpu = min(self.total_cpu, max(1, percent))
            for entry in self.roots.values():
                proc, _, original, current = entry
                target = max(1, original * self.current_cpu // self.total_cpu)
                if target == current:
                    continue
                try:
                    changed = getattr(proc, "set_cpu_percent", lambda p: False)(target)
                except (OSError, ValueError):
                    self.data["cpu_adjustment"] = "failed"
                    continue
                if changed:
                    entry[3] = target
                    self.data["cpu_adjustment"] = "applied"
                else:
                    self.data["cpu_adjustment"] = "unavailable"
            self.data["live_cpu_percent"] = sum(row[3] for row in self.roots.values()) or None

    @contextmanager
    def bind(self, proc, percent):
        with self.lock:
            self.roots[id(proc)] = [proc, _process(getattr(proc, "pid", None)), percent, percent]
            self.adjust(self.current_cpu)
            self.sample()
        try:
            yield proc
        finally:
            with self.lock:
                self.sample()
                self.roots.pop(id(proc))
                # The process host owns shutdown. Never touch its handles beyond this point.
                self.adjust(self.current_cpu)
                if not self.roots:
                    self.previous = {}
                    self.last = None

    def sample(self):
        with self.lock:
            now = time.monotonic()
            values = {}
            for _, root, _, _ in self.roots.values():
                for child in _members(root):
                    if pair := _point(child):
                        values[pair[0]] = pair[1]
            if not values:
                return
            self.data["samples"] += 1
            rss = sum(item[1] for item in values.values()) / 2**20
            self.data["rss_peak_mib"] = max(self.data["rss_peak_mib"] or 0, round(rss, 3))
            matched = values.keys() & self.previous.keys()
            if matched and self.last is not None and now > self.last:
                delta = sum(max(0, values[k][0] - self.previous[k][0]) for k in matched)
                self.cpu += delta
                self.data["cpu_seconds"] = round(self.cpu, 6)
                load = min(100, delta * 100 / ((now - self.last) * self.cores))
                self.data["cpu_peak_percent"] = max(self.data["cpu_peak_percent"] or 0, round(load, 2))
                for k in matched:
                    new, old = values[k][2], self.previous[k][2]
                    if new is not None and old is not None:
                        self.bytes = (self.bytes or 0) + max(0, new - old)
                if self.bytes is not None:
                    self.data["io_mib"] = round(self.bytes / 2**20, 3)
            self.last, self.previous = now, values

    def report(self):
        with self.lock:
            return dict(self.data)


@contextmanager
def attach(proc, percent, *, chat=False):
    scope = getattr(_context, "scope", None)
    if scope is not None and scope[1] == chat:
        with scope[0].bind(proc, percent):
            yield proc
    else:
        yield proc


class Registry:
    def __init__(self):
        self._lock = RLock()
        self._live = {}

    def run(self, fn, args, work):
        budget = args._budget
        key = work["attempt"]
        obs = Observation(args.cpu_percent)
        try:
            with self._lock:
                self._live[key] = obs
            _context.scope = obs, not work.get("checks_only")
            return fn(args, work)
        finally:
            _context.scope = None
            with self._lock:
                self._live.pop(key, None)
            if budget.pool is not None and not work.get("checks_only"):
                budget.pool.release(key)

    def tick(self, ceiling):
        with self._lock:
            active = list(self._live.values())
        # A returning user may find both older small grants and newer large grants.
        # Rebalance their sum, independent of the mode at each admission.
        total = sum(obs.total_cpu for obs in active)
        remaining = min(ceiling, total)
        for i, obs in enumerate(active):
            part = max(1, remaining * obs.total_cpu // total)
            part = min(part, remaining - (len(active) - i - 1))
            obs.adjust(part)
            obs.sample()
            remaining -= part
            total -= obs.total_cpu

    def report(self):
        with self._lock:
            return {key: obs.report() for key, obs in self._live.items()}


def setup(store):
    store.db.execute("""CREATE TABLE IF NOT EXISTS dispatch_peaks (
        operation INTEGER PRIMARY KEY REFERENCES dispatch_operations(id),
        signature TEXT NOT NULL, estimate TEXT NOT NULL, actual TEXT)""")
    store.db.execute("""CREATE INDEX IF NOT EXISTS peak_history ON dispatch_peaks(signature,operation DESC)""")


def _present(store):
    return store.db.execute("SELECT 1 FROM sqlite_master WHERE name='dispatch_peaks' AND type='table'").fetchone()


def _signature(signature):
    return json.dumps(signature, separators=(",", ":"))


def estimate(store, signature):
    """Conservative nearest-rank p90. Learn only from completed, measured operations."""
    rows = []
    if _present(store):
        rows = [json.loads(row[0]) for row in store.db.execute("""
            SELECT p.actual FROM dispatch_peaks p JOIN dispatch_operations o ON o.id=p.operation
            WHERE p.signature=? AND p.actual IS NOT NULL AND o.state IN ('completed','passed')
            ORDER BY p.operation DESC LIMIT 31""", (_signature(signature),))]

    def peak(field):
        values = sorted(r[field] for r in rows if r[field] is not None)
        return values[math.ceil(0.9 * len(values)) - 1] if len(values) >= 2 else None
    return dict(expected_mib=peak("rss_peak_mib"), expected_cpu_percent=peak("cpu_peak_percent"),
                samples=sum(bool(r["samples"]) for r in rows))


def start(store, operation, signature, prediction):
    setup(store)
    store.db.execute("INSERT INTO dispatch_peaks(operation,signature,estimate) VALUES(?,?,?)",
                     (operation, _signature(signature), json.dumps(prediction)))


def finish(store, operation):
    if scope := getattr(_context, "scope", None):
        store.db.execute("UPDATE dispatch_peaks SET actual=? WHERE operation=?",
                         (json.dumps(scope[0].report(), allow_nan=False), operation))


def history(store, attempt=None):
    if not _present(store):
        return []
    where, params = ("WHERE o.attempt=?", (attempt,)) if attempt else ("", ())
    result = []
    for r in store.db.execute(f"""SELECT p.*,o.attempt,o.kind,o.state FROM dispatch_peaks p
            JOIN dispatch_operations o ON o.id=p.operation {where} ORDER BY p.operation DESC LIMIT 100""", params):
        prediction = json.loads(r["estimate"])
        prediction["predicted_samples"] = prediction.pop("samples")
        result.append(dict(operation=r["operation"], attempt=r["attempt"], kind=r["kind"], state=r["state"],
                           **prediction, **json.loads(r["actual"] or "{}")))
    return result


def report(store):
    rows = history(store)
    if not rows:
        return None

    def score(metric, predicted):
        errors = [abs(r[metric] - r[predicted]) for r in rows
                  if r.get(metric) is not None and r[predicted] is not None and r["state"] in ("passed", "completed")]
        return len(errors), round(sum(errors) / len(errors), 3) if errors else None
    scored, ram = score("rss_peak_mib", "expected_mib")
    count, cpu = score("cpu_peak_percent", "expected_cpu_percent")
    return dict(recorded=len(rows), scored=scored, cpu_scored=count, mae_mib=ram, mae_cpu_percent=cpu,
                recent=rows[:20])
