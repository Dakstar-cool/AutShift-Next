# SPDX-License-Identifier: Apache-2.0
"""Profile controls. Change CPU ceilings in place and reserve RAM only at admission."""

import json
import os
from pathlib import Path
import re
import time

import ledger
import resources
import user_activity


MODES = ("auto", "idle", "active")


def options(args):
    profile = getattr(args, "profile", None)
    if not profile and any(getattr(args, key, None) is not None for key in
                           ("activity", "pool_dir", "pool_slots", "wait_reset", "io_mib_s", "model_limit")):
        raise ValueError("shift controls require --profile")
    if getattr(args, "pool_slots", None) is not None and not args.pool_dir:
        raise ValueError("--pool-slots requires --pool-dir")
    for key, maximum in (("pool_slots", 8), ("wait_reset", 604800), ("io_mib_s", 2**20)):
        value = getattr(args, key, None)
        if value is not None and not 1 <= value <= maximum:
            raise ValueError(f"--{key.replace('_', '-')} must be within 1..{maximum}")
    args.model_limit_ids = {}
    for item in getattr(args, "model_limit", None) or ():
        if not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9._-]{0,127}=[a-zA-Z0-9][a-zA-Z0-9._-]{0,127}", item):
            raise ValueError("use --model-limit MODEL=LIMIT_ID")
        model, key = item.split("=")
        if model in args.model_limit_ids:
            raise ValueError("duplicate model mapping")
        args.model_limit_ids[model] = key


def pool_path(args):
    if getattr(args, "pool_dir", None):
        path = Path(args.pool_dir)
        if (not path.is_absolute() or path.is_symlink() or path.is_junction()
                or os.name == "nt" and str(path).startswith("\\\\")):
            raise ValueError("use an absolute local pool directory")
        path = path.resolve(strict=True)
        if not path.is_dir() or path.is_relative_to(args.cwd):
            raise ValueError("use a trusted pool directory outside the project")
        args.pool_dir = path


def setup(store, mode):
    store.db.execute("""CREATE TABLE IF NOT EXISTS dispatch_presence (
        singleton INTEGER PRIMARY KEY CHECK(singleton=1), token TEXT NOT NULL, mode TEXT NOT NULL)""")
    store.db.execute("INSERT OR REPLACE INTO dispatch_presence SELECT 1,token,? FROM dispatcher",
                     (mode or "auto",))


def switch(store, mode):
    if mode not in MODES:
        raise ValueError("invalid user activity mode")
    if not store.db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='dispatch_presence'").fetchone():
        raise ledger.Conflict("no active shift profile")
    if not store.db.execute("""UPDATE dispatch_presence SET mode=? WHERE token IN
            (SELECT token FROM dispatcher WHERE pid IS NOT NULL AND shutdown=0)""", (mode,)).rowcount:
        raise ledger.Conflict("no active shift profile")
    store.log("activity_override", mode=mode)
    return {"requested": mode}


class Control:
    def __init__(self, args):
        self.args = args
        self._sensor = user_activity.Activity()
        self.activity = dict(state="unknown", mode=getattr(args, "activity", None) or "auto", reduced=False)
        self._disk = None
        self.disk_mib_s = None
        self.io_pressure = False

    def update(self):
        with ledger.session(self.args.db, readonly=True) as store:
            mode = store.db.execute("SELECT mode FROM dispatch_presence JOIN dispatcher USING(token)").fetchone()
        if mode:
            self.activity = self._sensor.update(mode[0])
        self.sample_io()

    def sample_io(self):
        ps = resources.psutil
        self.disk_mib_s = None
        if ps is None:
            return
        try:
            disk = ps.disk_io_counters()
        except (OSError, ps.Error, NotImplementedError, RuntimeError):
            disk = None
        if disk is None:
            self._disk = None
            self.io_pressure = False
            return
        now = time.monotonic()
        total = disk.read_bytes + disk.write_bytes
        old, self._disk = self._disk, (now, total)
        if old is not None and now > old[0] and total >= old[1]:
            self.disk_mib_s = round((total - old[1]) / (now - old[0]) / 2**20, 2)
            cap = getattr(self.args, "io_mib_s", None)
            if cap:
                # Require 20% headroom before restoring concurrency.
                self.io_pressure = self.disk_mib_s >= cap * (0.8 if self.io_pressure else 1)

    def effective(self):
        args = self.args
        reduced = self.activity["reduced"]
        return dict(cpu_percent=min(args.cpu_percent, 30) if reduced else args.cpu_percent,
                    jobs=min(args.jobs, 1 if self.io_pressure else 2 if reduced else args.jobs),
                    reserve_mib=max(args.reserve_mib, 4096) if reduced else args.reserve_mib)


class ResetWait:
    """Wait only for a known reset, using a monotonic upper bound across failed rechecks."""

    def __init__(self, limit):
        self.limit = limit or 0
        self.until = None
        self.end = None
        self._queue = None

    @staticmethod
    def queue(store):
        return tuple(tuple(r) for r in store.db.execute("""
            SELECT j.seq, j.state, p.paused, p.priority, e.stage FROM dispatch_jobs j
            LEFT JOIN dispatch_policy p ON p.attempt=j.attempt LEFT JOIN edits e ON e.attempt=j.attempt
            WHERE j.state='queued' OR e.stage='waiting' ORDER BY j.seq"""))

    def started(self):
        self.until = self.end = self._queue = None

    def defer(self, store, budget):
        if not self.limit:
            return
        report = budget.account()
        times = []
        # Local checks, CPU waits and peer reservations can clear before an account
        # reset. Keep polling them normally rather than parking the entire queue.
        rows = store.db.execute("""SELECT j.model,p.decision FROM dispatch_jobs j
            LEFT JOIN dispatch_policy p ON j.attempt=p.attempt LEFT JOIN edits e ON e.attempt=j.attempt
            WHERE (j.state='queued' OR e.stage='waiting') AND coalesce(p.paused,0)=0""")
        for model, decision in rows:
            reasons = json.loads(decision)["reasons"] if decision else []
            if any(reason in ("codex_model_reserve", "codex_model_denied") for reason in reasons):
                if reset := budget.model_recheck_at(model):
                    times.append(reset)
                else:
                    return
            elif any(reason in ("codex_reserve", "codex_denied") for reason in reasons):
                times.extend(w["resets_at"] for w in report["windows"] if w["resets_at"] is not None
                             and w["remaining_percent"] == report["remaining_percent"])
            elif "edits_disabled" not in reasons:
                return
        now, wall = time.monotonic(), time.time()
        target = min((t for t in times if t > wall), default=None)
        if target is None:
            return
        if self.end is None:
            self.end = now + self.limit
        if now + (target - wall) > self.end:
            return
        self.until = target
        self._queue = self.queue(store)

    def parked(self, store):
        if self.until is None:
            return False
        if time.time() >= self.until or time.monotonic() >= self.end or self.queue(store) != self._queue:
            self.until = None
            return False
        return True
