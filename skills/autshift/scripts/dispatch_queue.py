# SPDX-License-Identifier: Apache-2.0
"""Durable, explicit Codex jobs. Never hold a SQLite transaction across an RPC."""

from contextlib import contextmanager
import json
import os
from pathlib import Path

import effort_policy
import forecast
import ledger
import operations
import repair
import routing
import test_runner
import verify


DDL = (
    """CREATE TABLE dispatcher (
        singleton INTEGER PRIMARY KEY CHECK(singleton=1), cwd TEXT NOT NULL,
        token TEXT, pid INTEGER, shutdown INTEGER NOT NULL DEFAULT 0, error TEXT
    )""",
    """CREATE TABLE dispatch_jobs (
        seq INTEGER PRIMARY KEY,
        attempt TEXT NOT NULL UNIQUE REFERENCES attempts(id),
        prompt TEXT, candidate TEXT, resume_from TEXT REFERENCES dispatch_jobs(attempt),
        state TEXT NOT NULL CHECK(state IN ('queued','starting','running','uncertain',
                                           'completed','interrupted','failed','cancelled')),
        thread TEXT, model TEXT, control TEXT, delivery TEXT, limits TEXT, answer TEXT, error TEXT
    )""",
    """CREATE UNIQUE INDEX one_active_worker ON dispatch_jobs((1))
       WHERE state IN ('starting','running','uncertain')""",
)


@contextmanager
def exclusive(path):
    """Hold an OS file lock for the service lifetime. A process exit releases it."""
    # The local database and its directory are trusted. Never delete or replace a live lock.
    path = path.resolve(strict=True)
    if path.stat().st_nlink != 1:
        raise ValueError("use a ledger without hard links")
    with Path(str(path) + ".dispatch.lock").open("a+b") as lock:
        try:
            if os.name == "nt":
                import msvcrt
                lock.seek(0)
                msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            raise ledger.Conflict("dispatcher lock unavailable") from None
        yield


def setup(store, cwd):
    """Upgrade on explicit use only. Bind each queue to one operator-approved checkout."""
    db = store.db
    if db.execute("PRAGMA user_version").fetchone()[0] == ledger.SCHEMA:
        for stmt in DDL:
            db.execute(stmt)
        db.execute("INSERT INTO dispatcher(singleton,cwd) VALUES (1,?)", (str(cwd),))
        db.execute(f"PRAGMA user_version={ledger.DISPATCH_SCHEMA}")
    if Path(service(store)["cwd"]) != cwd:
        raise ledger.Conflict("ledger bound to a different working directory")
    operations.setup(store)
    repair.setup(store)
    routing.setup(store)


def service(store):
    if store.db.execute("PRAGMA user_version").fetchone()[0] < ledger.DISPATCH_SCHEMA:
        raise ledger.Conflict("queue not initialized; submit a task or start the dispatcher")
    return store.db.execute("SELECT * FROM dispatcher WHERE singleton=1").fetchone()


def job(store, attempt):
    service(store)
    row = store.db.execute(
        """SELECT j.*,a.turn,a.task,a.plan FROM dispatch_jobs j
           JOIN attempts a ON a.id=j.attempt WHERE j.attempt=?""", (attempt,)
    ).fetchone()
    if not row:
        raise ledger.Conflict("unknown queued attempt")
    return row


def submit(store, task, version, attempt, candidate, prompt, resume_from=None, model=None):
    service(store)
    if candidate is not None:
        verify.identifier(candidate, "candidate")
    if model is not None:
        verify.identifier(model, "model")
    if resume_from is not None:
        parent = previous(store, resume_from)
        if store.db.execute(
            """SELECT 1 FROM dispatch_jobs WHERE resume_from=?
               AND state IN ('queued','starting','running','uncertain')""", (resume_from,)
        ).fetchone():
            raise ledger.Conflict("this continuation is already scheduled")
        model = model or parent["model"]
    claimed = store.claim(task, version, "codex", attempt, candidate)
    store.db.execute(
        """INSERT INTO dispatch_jobs(attempt,prompt,candidate,resume_from,model,state)
           VALUES(?,?,?,?,?,'queued')""", (attempt, prompt, candidate, resume_from, model))
    store.log("enqueue", attempt, resume_from=resume_from, candidate=candidate)
    return {"state": "queued", "assignment": claimed["assignment"]}


def previous(store, attempt):
    row = job(store, attempt)
    if store.edit(attempt):
        raise ledger.Conflict("editing threads cannot be reused")
    current = store.current(attempt)
    if (row["state"] != "completed" or not row["thread"] or not row["turn"]
            or current["stopped"] or current["state"] not in ("review", "verified")):
        raise ledger.Conflict("resume requires a completed job in this queue")
    if store.db.execute("SELECT 1 FROM attempts WHERE thread=? AND state='running'",
                        (row["thread"],)).fetchone():
        raise ledger.Conflict("chat already in use")
    last = store.db.execute(
        "SELECT attempt FROM dispatch_jobs WHERE thread=? ORDER BY seq DESC LIMIT 1",
        (row["thread"],)).fetchone()
    if last["attempt"] != attempt:
        raise ledger.Conflict("resume requires the last completed turn in this chat")
    return row


def pending_integrations(store):
    if store.db.execute("PRAGMA user_version").fetchone()[0] != ledger.TEAM_SCHEMA:
        return []
    return [dict(row) for row in store.db.execute(
        "SELECT branch,stage FROM integrations WHERE stage NOT IN ('failed','integrated')")]


def outstanding(store):
    """Deferred work and saved snapshots still belong to a finite batch."""
    return store.db.execute("""SELECT 1 FROM dispatch_jobs
        WHERE state IN ('queued','starting','running','uncertain') LIMIT 1""").fetchone() is not None


def reserve(store, token, *, adaptive=False):
    if pending_integrations(store):
        raise ledger.Conflict("recover the interrupted integration before restarting")
    unresolved = "SELECT 1 FROM dispatch_jobs j WHERE j.state IN ('starting','running','uncertain')"
    if adaptive:
        unresolved += """ AND NOT (j.state='running' AND EXISTS (
            SELECT 1 FROM edits e WHERE e.attempt=j.attempt AND e.stage='waiting'
            AND e.snapshot IS NOT NULL AND j.answer IS NOT NULL))"""
    if store.db.execute(unresolved).fetchone():
        raise ledger.Conflict("recover the unresolved attempt before restarting")
    store.db.execute("UPDATE dispatcher SET token=?,pid=NULL,shutdown=0,error=NULL", (token,))


def begin(store, token):
    info = service(store)
    if info["token"] != token or info["shutdown"] or info["pid"] is not None:
        raise ledger.Conflict("dispatcher startup cancelled or superseded")
    store.db.execute("UPDATE dispatcher SET pid=?", (os.getpid(),))
    store.log("dispatcher_start", pid=os.getpid())


def check_budget(need, cpu_percent, memory_mib):
    """Apply the same admission rule before initialization and again before dispatch."""
    cpus = len(os.sched_getaffinity(0)) if hasattr(os, "sched_getaffinity") else os.cpu_count() or 1
    if (need.get("memory_mib", 0) > memory_mib
            or need.get("cpu", 0) * 100 > cpu_percent * cpus):
        raise ledger.Conflict("configured caps are below the declared task requirements")


def take(store, token, cpu_percent, memory_mib, jobs=1, allow_edits=False, *,
         adaptive=None, readings=None, cgroup_root=None):
    info = service(store)
    if info["token"] != token or info["shutdown"]:
        return "shutdown"
    active = store.db.execute(
        "SELECT state FROM dispatch_jobs WHERE state IN ('starting','running','uncertain')"
    ).fetchall()
    if any(item["state"] == "uncertain" for item in active):
        return "shutdown"
    if adaptive is not None:
        decision = operations.next_operation(store, adaptive, readings)
        if not decision:
            return None
        row = job(store, decision["attempt"])
        cpu_percent, memory_mib = decision["cpu_percent"], decision["memory_mib"]
        if decision["kind"] in ("build-test", "test"):
            edit = store.edit(row["attempt"])
            if (row["state"] != "running" or edit["stage"] != "waiting"
                    or not edit["snapshot"] or row["answer"] is None or not allow_edits):
                raise ledger.Conflict("expected an approved saved snapshot")
            store.check_dependencies(row["task"], row["candidate"])
            limits = json.loads(row["limits"])
            if limits.get("limit_mode") == "linux_cgroup_v2" and not getattr(adaptive, "cgroup_root", None):
                raise ledger.Conflict("this snapshot requires a verified Linux cgroup")
            test_jobs = routing.options(store, row["attempt"]).get("test_jobs", 1)
            if test_jobs > 1:
                test_runner.validate_jobs(json.loads(edit["tests"]), test_jobs, cpu_percent, memory_mib)
            store.db.execute("UPDATE edits SET stage='checking' WHERE attempt=?", (row["attempt"],))
            store.log("worker_checks_started", row["attempt"])
            return {"attempt": row["attempt"], "edit": dict(edit), "checks_only": True,
                    "test_jobs": test_jobs,
                    "diagnose": repair.describe(store, row["attempt"]) is not None,
                    "cpu_percent": cpu_percent, "memory_mib": memory_mib}
    else:
        if len(active) >= jobs:
            return None
        row = store.db.execute(
            """SELECT j.* FROM dispatch_jobs j LEFT JOIN dispatch_policy p ON p.attempt=j.attempt
               WHERE j.state='queued' AND coalesce(p.paused,0)=0 ORDER BY seq LIMIT 1""").fetchone()
        if row and store.db.execute(
            """SELECT 1 FROM dispatch_policy WHERE attempt=? AND
               (check_cpu IS NOT NULL OR check_memory IS NOT NULL OR priority IS NOT NULL)""",
            (row["attempt"],)).fetchone():
            raise ledger.Conflict("use --adaptive for operation requirements and priority overrides")
        if row:
            store.db.execute("UPDATE dispatch_policy SET decision=NULL WHERE attempt=?", (row["attempt"],))
    if not row:
        return None
    attempt = row["attempt"]
    current = store.current(attempt)
    if current["state"] != "assigned":
        raise ledger.Conflict("assignment changed")
    task = current["task"]
    store.check_dependencies(task, row["candidate"])
    task_info = store.tasks()[task]
    need = task_info["resources"]
    if adaptive is None and ("disk_mib" in need or "vram_mib" in need):
        raise ledger.Conflict("disk or GPU requirements require manual dispatch")
    check_budget(need, cpu_percent, memory_mib)
    parent = previous(store, row["resume_from"]) if row["resume_from"] else None
    edit = store.edit(attempt)
    options = routing.options(store, attempt)
    series = repair.describe(store, attempt) if edit else None
    if options.get("effort") == "auto":
        generation = series["generation"] if series else 0
        # The generated repair message also contains a check path and boilerplate.
        brief = row["prompt"]
        if generation:
            brief = store.db.execute("SELECT brief FROM edit_repairs WHERE attempt=?", (attempt,)).fetchone()[0]
        options["recommendation"] = effort_policy.recommend(
            brief, context=options.get("context"), edit=edit, task=task_info,
            phase=forecast.phase_for(store, attempt) if edit else None,
            generation=generation, continued=bool(parent))
    if edit:
        if not allow_edits:
            raise ledger.Conflict("editing requires explicit --allow-edits at launch")
        if options.get("test_jobs", 1) > 1 and adaptive is None:
            test_runner.validate_jobs(json.loads(edit["tests"]), options["test_jobs"], cpu_percent, memory_mib)
        store.db.execute("UPDATE edits SET stage='editing' WHERE attempt=?", (attempt,))
    store.db.execute("UPDATE dispatch_jobs SET state='starting' WHERE attempt=?", (attempt,))
    store.log("dispatch", attempt, cpu_percent=cpu_percent, memory_mib=memory_mib)
    return {"attempt": attempt, "prompt": row["prompt"], "model": row["model"],
            "cpu_percent": cpu_percent, "memory_mib": memory_mib,
            "edit": dict(edit) if edit else None,
            **options,
            "diagnose": bool(series),
            "seeds": repair.sources(store, attempt, cgroup_root, adaptive=adaptive is not None)
            if edit else [],
            "thread": parent["thread"] if parent else None,
            "turn": parent["turn"] if parent else None}


def opened(store, attempt, thread, limits, model):
    verify.identifier(thread, "thread")
    row = job(store, attempt)
    if row["state"] != "starting":
        raise ledger.Conflict("job no longer starting")
    if row["resume_from"]:
        if previous(store, row["resume_from"])["thread"] != thread:
            raise ledger.Conflict("unexpected chat")
    elif store.db.execute("""SELECT 1 FROM attempts WHERE thread=?
                             UNION ALL SELECT 1 FROM dispatch_jobs WHERE thread=?""",
                          (thread, thread)).fetchone():
        raise ledger.Conflict("expected a fresh chat")
    store.db.execute("UPDATE dispatch_jobs SET thread=?,limits=?,model=? WHERE attempt=?",
                     (thread, ledger.encode(limits), model, attempt))
    store.log("worker_open", attempt, thread=thread, limits=limits, model=model)
    series = repair.describe(store, attempt) if service(store)["shutdown"] else None
    if row["control"] or (series and series["parent"]):
        cancel(store, attempt)
        return False
    return True


def bind(store, attempt, thread, turn):
    row = job(store, attempt)
    if row["state"] != "starting" or row["thread"] != thread:
        raise ledger.Conflict("unexpected worker")
    store.start(attempt, thread, turn, dispatched=True)
    store.db.execute("UPDATE dispatch_jobs SET state='running',prompt=NULL WHERE attempt=?",
                     (attempt,))


def finish(store, attempt, thread, turn, outcome, text, error=None):
    store.finish(attempt, outcome, thread, turn, dispatched=True)
    store.db.execute("""UPDATE dispatch_jobs SET state=?,answer=?,error=?,control=NULL,
                        delivery=CASE WHEN control IS NULL THEN delivery ELSE 'unconfirmed' END
                        WHERE attempt=?""", (outcome, text, error, attempt))
    if outcome == "failed":
        store.db.execute("UPDATE dispatcher SET shutdown=1,error=?", (error or "turn failed",))


def uncertain(store, attempt, error):
    repair.close(store, attempt, "uncertain")
    operations.finish(store, attempt, "uncertain")
    store.db.execute(
        """UPDATE dispatch_jobs SET state='uncertain',error=? WHERE attempt=?
           AND state IN ('starting','running')""", (error, attempt))
    store.db.execute("UPDATE dispatcher SET shutdown=1,error=?", (error,))
    store.log("dispatch_uncertain", attempt, error=error)


def cancel(store, attempt):
    operations.finish(store, attempt, "cancelled")
    repair.close(store, attempt, "cancelled")
    if store.edit(attempt):
        store.db.execute("UPDATE edits SET stage='cancelled' WHERE attempt=?", (attempt,))
    store.db.execute(
        """UPDATE dispatch_jobs SET state='cancelled',prompt=NULL,control=NULL,
           delivery=CASE WHEN control IS NULL THEN delivery ELSE 'cancelled' END WHERE attempt=?""",
        (attempt,))
    store.stop(attempt)


def request(store, attempt, instruction=None):
    row = job(store, attempt)
    edit = store.edit(attempt)
    if edit and edit["stage"] == "waiting" and instruction is None and row["state"] == "running":
        cancel(store, attempt)
        return {"state": "cancelled"}
    if edit and edit["stage"] in ("checking", "waiting"):
        raise ledger.Conflict("the turn has ended; local checks are in progress")
    if row["state"] == "queued" and instruction is None:
        cancel(store, attempt)
        return {"state": "cancelled"}
    if row["state"] != "running" and not (row["state"] == "starting" and instruction is None):
        raise ledger.Conflict("expected an active turn")
    if row["delivery"] == "interrupt_ack" or row["control"]:
        raise ledger.Conflict("control already pending")
    control = {"steer": instruction} if instruction is not None else "interrupt"
    store.db.execute("UPDATE dispatch_jobs SET control=?,delivery='pending' WHERE attempt=?",
                     (ledger.encode(control), attempt))
    store.log("steer_requested" if instruction is not None else "interrupt_requested", attempt)
    return {"state": "requested"}


@contextmanager
def control_reader(path, attempt):
    """Reuse a read-only connection for one turn, with no transaction between polls."""
    with ledger.session(path, readonly=True) as store:
        store.db.commit()  # Release the session's initial snapshot before waiting for control.

        def poll():
            row = store.db.execute("SELECT delivery FROM dispatch_jobs WHERE attempt=?", (attempt,)).fetchone()
            if row is None:
                raise ledger.Conflict("unknown queued attempt")
            if row["delivery"] == "pending":
                return _claim_control(path, attempt)
            return None

        yield poll


def consume(path, attempt):
    with control_reader(path, attempt) as poll:
        return poll()


def _claim_control(path, attempt):
    with ledger.session(path) as store:
        row = job(store, attempt)
        if row["delivery"] != "pending":
            return None
        store.db.execute("UPDATE dispatch_jobs SET delivery='sending' WHERE attempt=?", (attempt,))
        return json.loads(row["control"])


def acknowledge(path, attempt, action):
    with ledger.session(path) as store:
        row = job(store, attempt)
        expected = "interrupt" if row["control"] == ledger.encode("interrupt") else "steer"
        if row["delivery"] != "sending" or action != expected:
            raise ledger.Conflict("mismatched control acknowledgement")
        store.db.execute("UPDATE dispatch_jobs SET control=NULL,delivery=? WHERE attempt=?",
                         (action + "_ack", attempt))
        store.log(action + "_ack", attempt)


def recover(store, attempt):
    row = job(store, attempt)
    if row["state"] not in ("starting", "running", "uncertain"):
        raise ledger.Conflict("expected an unresolved job")
    cancel(store, attempt)
    store.db.execute("UPDATE dispatcher SET pid=NULL,shutdown=1")
    store.log("dispatch_recovered", attempt)
    return {"attempt": attempt, "state": "cancelled"}


def show(store, attempt=None):
    info = service(store)
    if attempt is not None:
        row = job(store, attempt)
        data = {k: row[k] for k in ("attempt", "plan", "task", "state", "thread", "turn",
                                    "resume_from", "answer", "error", "delivery", "model")}
        if execution := routing.describe(store, attempt):
            data["execution"] = execution
        data["limits"] = json.loads(row["limits"]) if row["limits"] else None
        edit = store.edit(attempt)
        if edit:
            data["edit"] = dict(edit)
            data["edit"]["phase"] = forecast.phase_for(store, attempt)
            for name in ("paths", "tests", "files", "checks"):
                if edit[name] is not None:
                    data["edit"][name] = json.loads(edit[name])
        if edit and (series := repair.describe(store, attempt)):
            data["repair"] = series
        if operations.available(store):
            data["schedule"] = operations.describe(store, attempt)
        return data
    rows = store.db.execute(
        """SELECT j.attempt,a.task,j.state,j.error,j.thread,a.turn,j.delivery
           FROM dispatch_jobs j JOIN attempts a ON a.id=j.attempt
           WHERE a.plan=? ORDER BY j.seq""", (store.version,))
    jobs = [dict(row) for row in rows]
    if store.db.execute("PRAGMA user_version").fetchone()[0] == ledger.TEAM_SCHEMA:
        phase = forecast.phase_sql(store)
        stages = {row["attempt"]: row for row in store.db.execute(f"""
            SELECT j.attempt,e.stage,{phase} AS phase FROM dispatch_jobs j
            JOIN edits e ON e.attempt=j.attempt JOIN attempts a ON a.id=j.attempt
            WHERE a.plan=?""", (store.version,))}
        for item in jobs:
            stage = stages.get(item["attempt"])
            item["edit_stage"] = stage["stage"] if stage else None
            if stage:
                item["phase"] = stage["phase"]
    if repair.available(store):
        links = {r["attempt"]: r for r in store.db.execute(
            """SELECT r.attempt,r.root,r.generation,r.maximum,r.reason FROM edit_repairs r
               JOIN attempts a ON a.id=r.attempt WHERE a.plan=?""", (store.version,))}
        for item in jobs:
            if entry := links.get(item["attempt"]):
                item.update(repair_root=entry["root"], repair_number=entry["generation"],
                            max_repairs=entry["maximum"], repair_reason=entry["reason"])
    if operations.available(store):
        policies = {r["attempt"]: r for r in store.db.execute(
            "SELECT p.* FROM dispatch_policy p JOIN attempts a ON a.id=p.attempt WHERE a.plan=?",
            (store.version,))}
        for item in jobs:
            if policy := policies.get(item["attempt"]):
                decision = json.loads(policy["decision"]) if policy["decision"] else None
                item.update(paused=bool(policy["paused"]), priority=policy["priority"],
                            decision=forecast.annotate_decision(decision, item.get("phase")))
    return {"pid": info["pid"], "draining": bool(info["shutdown"]), "error": info["error"],
            "jobs": jobs, "pending_integrations": pending_integrations(store)}
