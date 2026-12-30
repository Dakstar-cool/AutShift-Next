# SPDX-License-Identifier: Apache-2.0
"""Opt-in shift profiles and read-only account gates for new model turns."""

from contextlib import contextmanager
from copy import copy
from dataclasses import dataclass
from datetime import datetime, timezone
import json
import os
from threading import Lock
import time

import ledger
import operations
import scheduling


@dataclass(frozen=True)
class Profile:
    cpu_percent: int
    reserve_mib: int
    jobs: int
    codex_reserve_percent: int


PROFILES = {
    "night": Profile(85, 2048, 4, 20),
    "autonomous": Profile(60, 3072, 3, 30),
    "hybrid": Profile(30, 4096, 2, 50),
}


def configure(args):
    """Profiles are ceilings on work and floors on reserves. Never weaken a user limit."""
    profile = PROFILES.get(args.profile)
    if not profile:
        if args.codex_reserve_percent is not None:
            raise ValueError("--codex-reserve-percent requires --profile")
        args.cpu_percent = 25 if args.cpu_percent is None else args.cpu_percent
        args.jobs = 1 if args.jobs is None else args.jobs
        return
    for key in ("cpu_percent", "jobs", "reserve_mib", "codex_reserve_percent"):
        bound = getattr(profile, key)
        value = getattr(args, key)
        if value is None:
            setattr(args, key, bound)
        elif ((key in ("cpu_percent", "jobs") and value > bound)
              or (key in ("reserve_mib", "codex_reserve_percent") and value < bound)):
            raise ValueError(f"--{key.replace('_', '-')} conflicts with the {args.profile} profile")
    if args.codex_reserve_percent > 100:
        raise ValueError("--codex-reserve-percent must be at most 100")
    args.adaptive = True
    args.usage = True


def settings(args):
    return {k: getattr(args, k) for k in ("profile", "memory_mib", "cpu_percent", "jobs",
                                          "reserve_mib", "codex_reserve_percent")}


def usable(args, snapshot):
    """Apply the same reserve and affinity rules to the standalone read-only probe."""
    cpus = len(os.sched_getaffinity(0)) if hasattr(os, "sched_getaffinity") else os.cpu_count() or 1
    free, _, _ = scheduling._available(snapshot, datetime.now(timezone.utc), {}, [],
                                      args.cpu_percent, args.memory_mib, cpus, args.reserve_mib)
    return {"cpu_percent": free.get("cpu"), "memory_mib": free.get("memory_mib")}


def _hold(capacity):
    """Explain why there is no room even for the quota probe."""
    for key, threshold, name in (("cpu_percent", scheduling.MIN_CPU_PERCENT, "cpu"),
                                 ("memory_mib", scheduling.MIN_MEMORY_MIB, "memory_mib")):
        if capacity[key] is None:
            return "unknown_" + name
        if capacity[key] < threshold:
            return "insufficient_" + name
    return None


def _limited_snapshot(snapshot, host):
    """A recent host sample can only reduce the capacity measured at admission."""
    samples = snapshot.get("cpu_busy_percent_samples")
    memory = snapshot.get("memory_mib")
    if samples and host.get("cpu_busy_percent") is not None:
        snapshot["cpu_busy_percent_samples"] = [max(samples[0], host["cpu_busy_percent"]), *samples[1:]]
    if memory and host.get("memory_available_mib") is not None:
        snapshot["memory_mib"] = dict(memory, available=min(memory["available"], host["memory_available_mib"]))
    return snapshot


class Budget:
    """The scheduler owns the probe. Workers may publish a newer observation after a turn."""

    def __init__(self, args, watch):
        self.args = args
        self.watch = watch
        self._lock = Lock()
        self._last = None
        self._next_write = 0
        self._baseline = None
        self._rate = None
        self._requested = 0
        self.probe_wait = None

    def _record(self, data, requested):
        now = time.time()
        with self._lock:
            if requested < self._requested:
                return
            self._requested = requested
            self._last = (data, time.monotonic(), int(now))
            self._rate = None
            if not data["known"]:
                self._baseline = None
                return
            windows = tuple((w["duration_mins"], w["resets_at"]) for w in data["windows"])
            remaining = data["remaining_percent"]
            if (not self._baseline or self._baseline[0] != windows or self._baseline[1] < remaining
                    or any(reset is None for _, reset in windows)):
                self._baseline = windows, remaining, requested
            elapsed = requested - self._baseline[2]
            if elapsed >= 60:
                self._rate = round((self._baseline[1] - remaining) * 3600 / elapsed, 2)

    def account(self):
        """Return a consistent public snapshot. A reset always requires a new reading."""
        with self._lock:
            if self._last is None:
                return dict(known=False, allowed=False, gate="codex_unmeasured", refresh_due=True,
                            remaining_percent=None, windows=[], reason=None, sampled_at=None,
                            percentage_points_per_hour=None)
            data, measured, at = self._last
            stale = (time.monotonic() - measured >= (60 if data["known"] else 30)
                     or any(w["resets_at"] is not None and w["resets_at"] <= time.time()
                            for w in data["windows"]))
            left = data["remaining_percent"]
            reserve = self.args.codex_reserve_percent
            if stale:
                gate = "codex_stale"
            elif not data["known"]:
                gate = "codex_unknown"
            elif not data["allowed"]:
                gate = "codex_denied"
            elif left <= reserve:
                gate = "codex_reserve"
            elif left <= reserve + 10:
                gate = "codex_serial"
            else:
                gate = None
            return dict(data, sampled_at=at, gate=gate, refresh_due=stale,
                        percentage_points_per_hour=self._rate)

    def after_turn(self, client, result):
        import account_budget
        requested = time.monotonic()
        data = account_budget.read_client(client)
        if result.get("error") in ("usageLimitExceeded", "sessionBudgetExceeded"):
            data = dict(data, allowed=False, reason="turn_limit")
        self._record(data, requested)
        return data["known"]

    def sample(self, gpu, needs_chat, idle):
        import account_budget
        args = self.args
        snap = operations.snapshot(args, gpu)
        self.probe_wait = None
        if idle and needs_chat and self.account()["refresh_due"]:
            capacity = usable(args, _limited_snapshot(snap, self.watch.summary()))
            self.probe_wait = _hold(capacity)
            if not self.probe_wait:
                if getattr(args, "_workers", None) is not None:
                    args._workers.discard()
                probe = copy(args)
                probe.cpu_percent = capacity["cpu_percent"]
                probe.memory_mib = capacity["memory_mib"]
                requested = time.monotonic()
                self._record(account_budget.read(probe), requested)
                # The round trip can take seconds. Never admit using stale host data.
                snap = operations.snapshot(args, gpu)
        return _limited_snapshot(snap, self.watch.summary())

    def report(self):
        return dict(settings(self.args), host=self.watch.summary(), account=self.account(), probe_wait=self.probe_wait,
                    updated_at=operations.stamp())

    def publish(self, *, force=False):
        if not force and time.monotonic() < self._next_write:
            return
        report = self.report()
        with ledger.session(self.args.db) as store:
            store.db.execute("""INSERT OR REPLACE INTO dispatch_capacity(singleton,token,report)
                                SELECT 1,token,? FROM dispatcher""", (ledger.encode(report),))
        self._next_write = time.monotonic() + 2


@contextmanager
def monitor(args):
    import host_watch
    with ledger.session(args.db) as store:
        store.db.execute("""CREATE TABLE IF NOT EXISTS dispatch_capacity(
            singleton INTEGER PRIMARY KEY CHECK(singleton=1), token TEXT NOT NULL, report TEXT NOT NULL)""")
    with host_watch.Watch() as watch:
        args._budget = Budget(args, watch)
        try:
            yield
        finally:
            args._budget.publish(force=True)


def status(store):
    if store.db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='dispatch_capacity'").fetchone():
        row = store.db.execute("SELECT report FROM dispatch_capacity JOIN dispatcher USING(token)").fetchone()
        if row:
            report = json.loads(row["report"])
            now = time.time()
            reported = datetime.fromisoformat(report["updated_at"]).timestamp()
            report["age_seconds"] = max(0, int(now - reported))
            host = report["host"]
            if host.get("sampled_at") and not 0 <= now - datetime.fromisoformat(host["sampled_at"]).timestamp() <= 6:
                host.update(stale=True, cpu_busy_percent=None, memory_available_mib=None)
            account = report["account"]
            if account.get("sampled_at") and (
                    not 0 <= now - account["sampled_at"] < (60 if account["known"] else 30)
                    or any(w["resets_at"] is not None and w["resets_at"] <= now for w in account["windows"])):
                account.update(refresh_due=True, gate="codex_stale")
            return report


def preview(args):
    """Explicit one-shot inspection. No shift, thread, turn or ledger is created."""
    import account_budget
    requested = time.monotonic()
    budget = Budget(args, None)
    budget._record(account_budget.read(args), requested)
    snap = operations.snapshot(args, False)
    available = usable(args, snap)
    return dict(settings(args), account=budget.account(), host=snap, available=available,
                host_hold=_hold(available))
