# SPDX-License-Identifier: Apache-2.0
"""Choose a dispatch path under the ledger lock. Store counts, never source excerpts."""

import json

import ledger


MODES = ("orchestrated", "auto", "direct")
EFFORTS = ("auto", "low", "medium", "high")


def setup(store):
    store.db.execute("""CREATE TABLE IF NOT EXISTS dispatch_execution (
        attempt TEXT PRIMARY KEY NOT NULL REFERENCES dispatch_jobs(attempt),
        compact INTEGER NOT NULL DEFAULT 0 CHECK(compact IN (0,1)),
        context TEXT, receipt TEXT, effort TEXT,
        test_jobs INTEGER NOT NULL DEFAULT 1 CHECK(test_jobs BETWEEN 1 AND 4)
    )""")
    columns = {row[1] for row in store.db.execute("PRAGMA table_info(dispatch_execution)")}
    if "effort" not in columns:
        store.db.execute("ALTER TABLE dispatch_execution ADD COLUMN effort TEXT")
    if "test_jobs" not in columns:
        store.db.execute("""ALTER TABLE dispatch_execution ADD COLUMN
                            test_jobs INTEGER NOT NULL DEFAULT 1 CHECK(test_jobs BETWEEN 1 AND 4)""")


def configure(store, attempt, compact, context, effort=None, test_jobs=1):
    if effort is not None and effort not in EFFORTS:
        raise ValueError("invalid reasoning effort")
    if type(test_jobs) is not int or not 1 <= test_jobs <= 4:
        raise ValueError("use 1..4 independent test processes")
    if compact or context or effort or test_jobs != 1:
        store.db.execute("""INSERT INTO dispatch_execution(attempt,compact,context,effort,test_jobs)
                            VALUES(?,?,?,?,?)""", (attempt, int(compact),
                                                   ledger.encode(context) if context else None, effort, test_jobs))


def options(store, attempt):
    row = store.db.execute("SELECT compact,context,effort,test_jobs FROM dispatch_execution WHERE attempt=?",
                           (attempt,)).fetchone()
    if not row:
        return {}
    context = json.loads(row["context"]) if row["context"] else None
    return {"compact": bool(row["compact"]), "effort": row["effort"], "context": context,
            "test_jobs": row["test_jobs"], "saved_bytes": context["saved_bytes"] if context else 0}


def describe(store, attempt):
    if not store.db.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='dispatch_execution'").fetchone():
        return None
    row = store.db.execute("SELECT * FROM dispatch_execution WHERE attempt=?", (attempt,)).fetchone()
    if not row:
        return None
    receipt = json.loads(row["receipt"]) if row["receipt"] else {}
    if "effort" in row.keys() and row["effort"] is not None:
        receipt["effort"] = row["effort"]
    if "test_jobs" in row.keys() and row["test_jobs"] != 1:
        receipt["test_jobs"] = row["test_jobs"]
    return dict(compact=bool(row["compact"]), context=json.loads(row["context"]) if row["context"] else None,
                **receipt)


def record(store, attempt, decision, lease, prompt, work):
    proc = lease.proc
    pid = getattr(proc, "pid", None)
    label = getattr(proc, "autshift_key", None)
    launches = getattr(proc, "autshift_starts", 1)
    sent = len(prompt.encode("utf-8"))
    saved = work.get("saved_bytes", 0)
    if work.get("compact"):
        import edit_jobs
        saved += len(edit_jobs.edit_prompt(work["edit"], work["prompt"]).encode("utf-8")) - sent
    receipt = dict(**decision, reused=lease.reused, process_id=label if isinstance(label, str) else None,
                   pid=pid if type(pid) is int else None,
                   launches=0 if lease.reused else launches if type(launches) is int else 1,
                   sent_bytes=sent, full_bytes=sent + saved)
    if work.get("effort_decision"):
        receipt["effort_decision"] = work["effort_decision"]
    store.db.execute("""INSERT INTO dispatch_execution(attempt,receipt) VALUES(?,?)
                        ON CONFLICT(attempt) DO UPDATE SET receipt=excluded.receipt""",
                     (attempt, ledger.encode(receipt)))


def timing(preparing, starting, opening, sending, answered, closed):
    """Elapsed milliseconds from dispatch through worker release, excluding tests."""
    marks = (preparing, starting, opening, sending, answered, closed)
    fields = ("worktree", "startup", "thread", "turn", "close")
    return {key: round((end - begin) / 1e6, 3) for key, begin, end in zip(fields, marks, marks[1:])}


def record_timing(store, attempt, elapsed):
    row = store.db.execute("SELECT receipt FROM dispatch_execution WHERE attempt=?", (attempt,)).fetchone()
    receipt = json.loads(row["receipt"])
    receipt["timing_ms"] = elapsed
    store.db.execute("UPDATE dispatch_execution SET receipt=? WHERE attempt=?", (ledger.encode(receipt), attempt))


def _reason(store, args):
    if not getattr(args, "drain", False):
        return "persistent_service"
    if getattr(args, "adaptive", False):
        return "adaptive"
    if getattr(args, "jobs", 1) != 1:
        return "parallel"
    rows = store.db.execute("""
        SELECT j.attempt,j.resume_from,a.task,p.paused,p.check_cpu,p.check_memory,p.priority,
               r.maximum FROM dispatch_jobs j JOIN attempts a ON a.id=j.attempt
        LEFT JOIN dispatch_policy p ON p.attempt=j.attempt
        LEFT JOIN edit_repairs r ON r.attempt=j.attempt WHERE j.state='queued' LIMIT 2""").fetchall()
    if len(rows) != 1:
        return "batch" if rows else "empty"
    row = rows[0]
    if row["paused"] or any(row[k] is not None for k in ("check_cpu", "check_memory", "priority")):
        return "operation_policy"
    if row["resume_from"]:
        return "continuation"
    if row["maximum"]:
        return "repair_series"
    task = store.tasks()[row["task"]]
    if task["depends_on"]:
        return "dependencies"
    if {"vram_mib", "disk_mib"}.intersection(task["resources"]):
        return "resource_requirements"
    return "single_task"


def choose(store, args):
    """Call after reserve and before taking work, within the same transaction."""
    mode = getattr(args, "execution", "orchestrated")
    if mode not in MODES:
        raise ValueError("invalid execution mode")
    reason = "explicit" if mode == "orchestrated" else _reason(store, args)
    if mode == "direct" and reason != "single_task":
        raise ledger.Conflict(f"direct execution requires one independent finite task ({reason})")
    return dict(route="direct" if reason == "single_task" else "orchestrated", reason=reason)
