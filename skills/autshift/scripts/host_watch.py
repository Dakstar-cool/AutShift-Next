# SPDX-License-Identifier: Apache-2.0
"""Observe host load throughout a dispatcher run, including fully occupied slots."""

from datetime import datetime, timezone
import os
from threading import Event, Lock, Thread
from time import monotonic

import resources


_INTERVAL = 2.0
_STALE = 3 * _INTERVAL


def _available_memory():
    try:
        memory = resources.memory_mib()
    except (OSError, ValueError, TypeError, OverflowError):
        return None
    if not isinstance(memory, dict):
        return None
    available, total = memory.get("available"), memory.get("total")
    if type(available) is int and type(total) is int and total > 0 and 0 <= available <= total:
        return available
    return None


class Watch:
    """Keep only the latest readings, lifetime extrema and counts for this run.

    CPU is the mean busy percentage over the sampling interval on CPUs available
    to the process. Memory is the available host RAM at the end of the interval.
    No process attribution, disk writes or calls into the dispatch queue.
    """

    def __init__(self):
        self._stop = Event()
        self._thread = Thread(target=self._run, name="autshift-host-watch", daemon=True)
        self._lock = Lock()
        self._previous_cpus = None
        self._last = None
        self._data = dict(samples=0, sampled_at=None, cpu_busy_percent=None,
                          cpu_peak_percent=None, memory_available_mib=None,
                          memory_min_mib=None, missing_cpu=0, missing_memory=0)

    def __enter__(self):
        self._thread.start()
        return self

    def __exit__(self, *_):
        self._stop.set()
        self._thread.join()

    def _cpu(self):
        # Nonblocking psutil baselines are thread-local. Discard the first
        # interval, including after any change in affinity or CPU count.
        previous, self._previous_cpus = self._previous_cpus, None
        probe = resources.psutil
        if probe is None:
            return None
        try:
            affinity = getattr(os, "sched_getaffinity", None)
            allowed = affinity(0) if affinity else None
            loads = probe.cpu_percent(interval=None, percpu=True)
            if affinity and allowed != affinity(0):
                return None
            cores = allowed if affinity else range(len(loads))
            if not cores or max(cores) >= len(loads):
                return None
            self._previous_cpus = (allowed, len(loads))
            if previous == self._previous_cpus and all(
                    type(loads[i]) in (int, float) and 0 <= loads[i] <= 100 for i in cores):
                return round(sum(loads[i] for i in cores) / len(cores), 2)
        except (OSError, probe.Error, NotImplementedError, ValueError, TypeError, OverflowError):
            return None
        return None

    def _sample(self):
        cpu = self._cpu()
        available = _available_memory()
        now = monotonic()
        with self._lock:
            if self._last is not None and now - self._last > _STALE:
                cpu = None
            self._last = now
            data = self._data
            data["samples"] += 1
            data.update(sampled_at=datetime.now(timezone.utc).isoformat(timespec="milliseconds"),
                        cpu_busy_percent=cpu, memory_available_mib=available)
            if cpu is None:
                data["missing_cpu"] += 1
            elif data["cpu_peak_percent"] is None or cpu > data["cpu_peak_percent"]:
                data["cpu_peak_percent"] = cpu
            if available is None:
                data["missing_memory"] += 1
            elif data["memory_min_mib"] is None or available < data["memory_min_mib"]:
                data["memory_min_mib"] = available

    def _run(self):
        self._cpu()
        delay = 0.1
        while not self._stop.wait(delay):
            self._sample()
            delay = _INTERVAL

    def summary(self):
        """Return a detached JSON-ready snapshot. Missing readings never imply zero."""
        with self._lock:
            stale = self._last is None or monotonic() - self._last > _STALE
            result = dict(self._data, stale=stale)
        if stale:
            result.update(cpu_busy_percent=None, memory_available_mib=None)
        return result
