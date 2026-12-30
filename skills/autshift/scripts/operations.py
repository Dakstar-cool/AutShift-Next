# SPDX-License-Identifier: Apache-2.0
"""Durable scheduling decisions. Every mutation belongs to the queue transaction."""

from datetime import datetime, timezone
import json
import os
from types import SimpleNamespace

import build_profiles
import forecast
import ledger
import resources
import scheduling
import workload


def setup(store):
    store.db.execute("""CREATE TABLE IF NOT EXISTS dispatch_policy (
        attempt TEXT PRIMARY KEY NOT NULL REFERENCES dispatch_jobs(attempt),
        paused INTEGER NOT NULL DEFAULT 0, priority INTEGER, skips INTEGER NOT NULL DEFAULT 0,
        decision TEXT, usage TEXT, check_cpu INTEGER, check_memory INTEGER
    )""")
    store.db.execute("""CREATE TABLE IF NOT EXISTS dispatch_operations (
        id INTEGER PRIMARY KEY, attempt TEXT NOT NULL REFERENCES dispatch_jobs(attempt),
        kind TEXT NOT NULL, state TEXT NOT NULL, started TEXT NOT NULL, ended TEXT,
        cpu_percent INTEGER NOT NULL, memory_mib INTEGER NOT NULL, limit_mode TEXT NOT NULL,
        reserve_mib INTEGER NOT NULL, details TEXT
    )""")
    store.db.execute("""CREATE UNIQUE INDEX IF NOT EXISTS one_operation_per_attempt
                       ON dispatch_operations(attempt) WHERE ended IS NULL""")
    forecast.setup(store)


def available(store):
    return bool(store.db.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='dispatch_policy'").fetchone())


def control(store, row, action, priority=None):
    if not available(store):
        setup(store)
    key = row["attempt"]
    edit = store.edit(key)
    boundary = edit and row["state"] in ("starting", "running") and (
        edit["stage"] == "waiting" and edit["snapshot"] or
        edit["stage"] in ("editing", "checking") and store.db.execute(
            "SELECT 1 FROM dispatch_operations WHERE attempt=? AND kind='edit' AND ended IS NULL",
            (key,)).fetchone())
    if row["state"] != "queued" and not boundary:
        raise ledger.Conflict("no pending operation to control")
    store.db.execute("INSERT OR IGNORE INTO dispatch_policy(attempt) VALUES(?)", (key,))
    if action == "priority":
        if type(priority) is not int or not 0 <= priority <= 4:
            raise ValueError("use priority 0..4")
        store.db.execute("UPDATE dispatch_policy SET priority=? WHERE attempt=?", (priority, key))
    elif action in ("pause", "resume"):
        store.db.execute("UPDATE dispatch_policy SET paused=? WHERE attempt=?", (action == "pause", key))
    else:
        raise ValueError("unknown control")
    store.log("operation_" + action, key, priority=priority)
    return describe(store, key)


def describe(store, key):
    policy = store.db.execute("SELECT * FROM dispatch_policy WHERE attempt=?", (key,)).fetchone()
    result = dict(policy) if policy else {"attempt": key, "paused": False, "priority": None, "skips": 0}
    result["paused"] = bool(result["paused"])
    for field in ("decision", "usage"):
        result[field] = json.loads(result[field]) if result.get(field) else None
    result["operations"] = [dict(op) | {"details": json.loads(op["details"]) if op["details"] else None}
                            for op in store.db.execute(
        "SELECT * FROM dispatch_operations WHERE attempt=? ORDER BY id", (key,))]
    forecast.annotate(store, key, result["operations"], result["decision"])
    if samples := workload.history(store, key):
        result["resources"] = samples
    return result


def stamp():
    return datetime.now(timezone.utc).isoformat()


def finish(store, attempt, state, details=None):
    if not available(store):
        return
    active = store.db.execute("""SELECT id,started,attempt,kind FROM dispatch_operations
                                 WHERE attempt=? AND ended IS NULL""", (attempt,)).fetchone()
    if not active:
        return
    ended = stamp()
    store.db.execute("""UPDATE dispatch_operations SET state=?,ended=?,details=? WHERE id=?""",
                     (state, ended, ledger.encode(details), active["id"]))
    observed = forecast.finish(store, active, ended)
    workload.finish(store, active["id"])
    if observed:
        row = store.db.execute("SELECT decision FROM dispatch_policy WHERE attempt=?", (attempt,)).fetchone()
        if row and row["decision"]:
            decision = json.loads(row["decision"])
            decision["forecast"] = observed
            decision["phase"] = observed["phase"]
            store.db.execute("UPDATE dispatch_policy SET decision=? WHERE attempt=?",
                             (ledger.encode(decision), attempt))


def snapshot(args, gpu):
    # No SQLite locks while measuring the host or invoking the GPU utility.
    locations = [("source", args.cwd)]
    if args.db is not None:
        locations.append(("worktrees", args.db.parent))
    samples = resources.cpu_samples(interval=0.1, affinity=True)
    volumes, unknown = resources.volume_summary(locations)
    return {"time_utc": stamp(), "logical_cpus": os.cpu_count(),
            "cpu_busy_percent_samples": samples, "memory_mib": resources.memory_mib(),
            "volumes": volumes, "unknown_locations": unknown,
            "nvidia": resources.nvidia_snapshot() if gpu else None}


def _kind(edit):
    if not edit:
        return "review"
    if edit["stage"] == "queued":
        return "edit"
    return forecast.check_kind(build_profiles.parse(spec).kind for spec in json.loads(edit["tests"]))


def retry_budget(args, repo, item, limits):
    """Recheck a stopped adaptive batch before spending its previous reservation."""
    with ledger.session(args.db, readonly=True) as store:
        if store.db.execute("""SELECT 1 FROM dispatch_jobs j LEFT JOIN edits e ON e.attempt=j.attempt
                WHERE j.attempt<>? AND j.state IN ('starting','running','uncertain')
                AND (e.snapshot IS NULL OR e.stage NOT IN ('waiting','checking'))""",
                (item["attempt"],)).fetchone():
            raise ledger.Conflict("reconcile other workers before retrying checks")
        plan = store.plan
        needs = store.tasks()[item["task"]]["resources"].copy()
    settings = item["schedule"]
    if settings["check_cpu"]:
        needs["cpu"] = settings["check_cpu"]
    if settings["check_memory"]:
        needs["memory_mib"] = settings["check_memory"]
    tasks = [spec | {"resources": needs} if spec["id"] == item["task"] else spec
             for spec in plan["tasks"]]
    sample = snapshot(SimpleNamespace(db=args.db, cwd=repo), "vram_mib" in needs)
    cpus = len(os.sched_getaffinity(0)) if hasattr(os, "sched_getaffinity") else os.cpu_count() or 1
    pending = dict(task=item["task"], attempt=item["attempt"], seq=1, skips=0)
    choice, = scheduling.decide(plan | {"tasks": tasks}, [pending], [], sample, jobs=1, cpus=cpus,
                                cpu_percent=limits["cpu_percent"], memory_mib=limits["memory_mib"],
                                reserve_mib=limits["reserve_mib"])
    if choice["decision"] != "start":
        raise ledger.Conflict("retry deferred, check current CPU, memory, disk and GPU capacity")
    return choice


def next_operation(store, args, readings):
    """Reserve one operation in the caller's write transaction."""
    active = [dict(r) for r in store.db.execute(
        """SELECT a.task,o.cpu_percent,o.memory_mib,o.kind,o.started FROM dispatch_operations o
           JOIN attempts a ON a.id=o.attempt WHERE o.ended IS NULL""")]
    for op in active:
        # Concurrent admissions can share the same host sample.
        op["unsampled"] = op["started"] >= (readings or {}).get("time_utc", "")
    busy = sum(op["kind"] in ("test", "build-test") for op in active)
    budget = getattr(args, "_budget", None)
    account = budget.account() if budget else None
    gate = (budget.probe_wait or account["gate"]) if budget else None
    limits = budget.control.effective() if budget else dict(
        cpu_percent=args.cpu_percent, jobs=args.jobs, reserve_mib=getattr(args, "reserve_mib", None) or 1024)
    serial = set()
    if gate == "codex_serial" and len(active) == busy:
        gate = None
    waiting = []
    kinds = {}
    signatures = {}
    blocked = {}
    overrides = {}
    rows = store.db.execute(
        f"""SELECT j.attempt,j.seq,j.state,j.model,a.task,p.priority,p.paused,p.check_cpu,p.check_memory,
                  coalesce(p.skips,0) AS skips,e.stage,e.tests,{forecast.phase_sql(store)} AS phase
           FROM dispatch_jobs j JOIN attempts a ON a.id=j.attempt
           LEFT JOIN dispatch_policy p ON p.attempt=j.attempt
           LEFT JOIN edits e ON e.attempt=j.attempt
           WHERE j.state='queued' OR (j.state='running' AND e.stage='waiting') ORDER BY j.seq""")
    for item in rows:
        key = item["attempt"]
        edit = item if item["stage"] is not None else None
        kind = kinds[key] = _kind(edit)
        signatures[key] = forecast.signature(kind, item["model"], item["tests"], phase=item["phase"])
        model_gate = budget.model_gate(item["model"]) if budget and kind in ("review", "edit") else None
        if model_gate == "codex_model_serial" and len(active) == busy:
            serial.add(key)
            model_gate = None
        if item["paused"]:
            blocked[key] = "paused"
        elif edit and not args.allow_edits:
            blocked[key] = "edits_disabled"
        elif kind in ("test", "build-test") and busy >= args.check_jobs:
            blocked[key] = "check_jobs"
        elif kind in ("review", "edit") and (gate or model_gate):
            blocked[key] = gate or model_gate
        else:
            waiting.append(dict(item) | {"kind": kind})
    if not waiting and not blocked:
        return None
    # Check minima can exceed those of a lightweight coding turn.
    for row in store.db.execute(
        """SELECT a.task,p.check_cpu,p.check_memory FROM dispatch_policy p
           JOIN attempts a ON a.id=p.attempt JOIN edits e ON e.attempt=p.attempt
           WHERE a.plan=? AND a.state='running' AND e.stage IN ('checking','waiting')""",
            (store.version,)):
        overrides[row["task"]] = {resource: row[field] for resource, field in
                                   (("cpu", "check_cpu"), ("memory_mib", "check_memory")) if row[field]}
    tasks = [t | {"resources": t["resources"] | overrides.get(t["id"], {})}
             for t in store.plan["tasks"]]
    cpus = len(os.sched_getaffinity(0)) if hasattr(os, "sched_getaffinity") else os.cpu_count() or 1
    peaks = {}
    if budget:
        estimates = {sig: workload.estimate(store, sig) for sig in set(signatures.values())}
        peaks = {key: estimates[sig] for key, sig in signatures.items()}
    # A refused shared permit must not occupy the only local slot. Re-rank
    # without that candidate before persisting any decisions or starting a job.
    while True:
        choices = scheduling.decide(store.plan | {"tasks": tasks}, waiting, active, readings, **limits,
                                    memory_mib=args.memory_mib, cpus=cpus, preferences=peaks,
                                    check_jobs=min(limits["jobs"], args.check_jobs))
        first = next((r["attempt"] for r in choices if r["decision"] == "start"), None)
        if not budget or not budget.pool or first is None or kinds[first] not in ("review", "edit"):
            break
        reason = budget.pool.acquire(first, account["remaining_percent"],
                                     serial=first in serial or account["gate"] == "codex_serial")
        if not reason:
            break
        blocked[first] = reason
        waiting = [r for r in waiting if r["attempt"] != first]
    choices.extend({"attempt": key, "decision": "wait", "reasons": [reason]}
                   for key, reason in blocked.items())
    started = stamp()
    predictions = forecast.predict(store, signatures, started)
    chosen = None
    for decision in choices:
        key = decision["attempt"]
        decision["kind"] = kinds[key]
        decision["forecast"] = predictions[key]
        decision["phase"] = predictions[key]["phase"]
        if budget:
            decision["resources"] = peaks[key]
        if decision["decision"] == "start":
            if chosen is None:
                chosen = decision
            else:
                decision = dict(decision, decision="wait", reasons=["next_dispatch"])
        store.db.execute("""INSERT INTO dispatch_policy(attempt,decision) VALUES(?,?)
                            ON CONFLICT(attempt) DO UPDATE SET decision=excluded.decision
                            WHERE decision IS NOT excluded.decision""", (key, ledger.encode(decision)))
    if chosen:
        key = chosen["attempt"]
        store.db.executemany("UPDATE dispatch_policy SET skips=skips+1 WHERE attempt=?",
                             [(item["attempt"],) for item in waiting if item["attempt"] != key])
        store.db.execute("UPDATE dispatch_policy SET skips=0 WHERE attempt=?", (key,))
        mode = ("linux_cgroup_v2" if getattr(args, "cgroup_root", None) else
                "windows_job" if os.name == "nt" else "portable")
        operation = store.db.execute("""INSERT INTO dispatch_operations
            (attempt,kind,state,started,cpu_percent,memory_mib,limit_mode,reserve_mib)
            VALUES(?,?,'running',?,?,?,?,?)""",
            (key, chosen["kind"], started, chosen["cpu_percent"], chosen["memory_mib"], mode,
             limits["reserve_mib"]))
        if budget:
            workload.start(store, operation.lastrowid, signatures[key], peaks[key])
        forecast.record(store, operation.lastrowid, chosen["forecast"])
        store.log("operation_start", key, decision=chosen)
    return chosen
