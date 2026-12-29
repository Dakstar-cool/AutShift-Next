# SPDX-License-Identifier: Apache-2.0
"""Bounded edit assignments, with a durable distinction between a reply and tested code."""

import json
from pathlib import Path
import uuid

import dispatch_queue as queue
import ledger
import operations
import process_host
import repair
import test_runner
import worktrees


DDL = (
    """CREATE TABLE edits (
        attempt TEXT PRIMARY KEY NOT NULL REFERENCES dispatch_jobs(attempt),
        revision TEXT NOT NULL, worktree TEXT NOT NULL UNIQUE,
        paths TEXT NOT NULL, tests TEXT NOT NULL, stage TEXT NOT NULL,
        snapshot TEXT, files TEXT, checks TEXT, error TEXT, integration TEXT
    )""",
    """CREATE TABLE integrations (
        branch TEXT PRIMARY KEY NOT NULL COLLATE NOCASE,
        revision TEXT NOT NULL, attempts TEXT NOT NULL, tests TEXT NOT NULL,
        worktree TEXT NOT NULL UNIQUE, stage TEXT NOT NULL,
        candidate TEXT, checks TEXT, error TEXT
    )""",
    "DROP INDEX one_active_worker",
)


def enable(store):
    """Call under the dispatcher lock, or before the first assignment on an idle v2 ledger."""
    service = queue.service(store)
    if store.db.execute("PRAGMA user_version").fetchone()[0] == ledger.TEAM_SCHEMA:
        return
    if service["pid"] is not None:
        raise ledger.Conflict("stop the previous dispatcher before upgrading to parallel jobs")
    for stmt in DDL:
        store.db.execute(stmt)
    store.db.execute(f"PRAGMA user_version={ledger.TEAM_SCHEMA}")
    store.log("enable_parallel")


def submit(store, args, prompt, revision):
    enable(store)
    paths = worktrees.validate_paths(args.allow_file)
    tests = test_runner.validate_tests(args.test, test_jobs=getattr(args, "test_jobs", 1))
    if len(paths) > 64:
        raise ValueError("specify at most 64 exact files")
    claimed = queue.submit(store, args.task, args.plan, args.attempt, revision, prompt,
                           model=args.model)
    cpu, memory = getattr(args, "check_cpu", None), getattr(args, "check_memory_mib", None)
    if cpu is not None or memory is not None:
        needs = store.tasks()[args.task]["resources"]
        for value, name in ((cpu, "cpu"), (memory, "memory_mib")):
            if value is not None and not (type(value) is int and needs.get(name, 1) <= value <= 2**30):
                raise ValueError("check minima must meet plan requirements")
        store.db.execute("INSERT INTO dispatch_policy(attempt,check_cpu,check_memory) VALUES(?,?,?)",
                         (args.attempt, cpu, memory))
    phase = getattr(args, "phase", "development")
    if phase not in ("development", "repair"):
        raise ValueError("use development or repair for the edit phase")
    store.db.execute("""CREATE TABLE IF NOT EXISTS edit_phases (
        attempt TEXT PRIMARY KEY NOT NULL REFERENCES dispatch_jobs(attempt),
        phase TEXT NOT NULL CHECK(phase IN ('development','repair'))
    )""")
    store.db.execute("INSERT INTO edit_phases VALUES(?,?)", (args.attempt, phase))
    maximum = getattr(args, "max_repairs", 0)
    if maximum:
        if any((parent / ".git").exists() for parent in args.db.parents):
            raise ValueError("store the repair ledger outside existing Git checkouts")
        repair.authorize(store, args.attempt, maximum, getattr(args, "repair_brief", prompt), paths, tests)
    # Opaque names avoid user-controlled path components and Windows device names.
    target = args.db.parent / ("as-w-" + uuid.uuid4().hex)
    store.db.execute(
        """INSERT INTO edits(attempt,revision,worktree,paths,tests,stage)
           VALUES(?,?,?,?,?,'queued')""", (args.attempt, revision, str(target),
                                          ledger.encode(paths), ledger.encode(tests)))
    store.log("edit_requested", args.attempt, revision=revision, paths=paths, tests=tests, phase=phase)
    return claimed | {"revision": revision, "worktree": str(target), "paths": paths,
                      "tests": tests, "phase": phase}


def edit_prompt(edit, text, compact=False):
    """Render the exact instructions used for a worker, without touching its worktree."""
    if compact:
        return (
            "Work only in this isolated Git worktree. Edit only " + edit["paths"] +
            " on disk. No commit, staging, Git metadata changes, other worktrees, installs, "
            "network or tests. The coordinator will run " + edit["tests"] +
            " afterward. Briefly report changes and blockers.\n\n" + text)
    return (
        "Work only in this isolated Git worktree. Modify only these exact relative files: "
        + edit["paths"] + ". Make the requested changes on disk. Do not commit, stage, "
        "use other worktrees, modify Git metadata, install dependencies, access the network, "
        "or run tests. After this turn the coordinator runs the approved tests separately: "
        + edit["tests"] + ". Briefly report what changed and any blockers.\n\n" + text)


def prepare(args, work):
    edit = work["edit"]
    target = Path(edit["worktree"])
    if work.get("seeds"):
        worktrees.create_repair(args.cwd, target, edit["revision"], work["seeds"][-1],
                                json.loads(edit["paths"]))
    else:
        worktrees.create(args.cwd, target, edit["revision"])
    with ledger.session(args.db) as store:
        store.log("worktree_ready", work["attempt"], revision=edit["revision"])
    return target, edit_prompt(edit, work["prompt"], compact=work.get("compact", False))


def check(args, work, result):
    """The Codex job has closed. Test only a validated Git snapshot, then recheck it."""
    edit = work["edit"]
    attempt = work["attempt"]
    target = Path(edit["worktree"])
    if result["status"] != "completed":
        return {"stage": result["status"]}
    with ledger.session(args.db) as store:
        store.db.execute("UPDATE dispatch_jobs SET answer=? WHERE attempt=?",
                         (result.get("text", ""), attempt))
        store.db.execute("UPDATE edits SET stage='checking' WHERE attempt=?", (attempt,))
        if not getattr(args, "adaptive", False):
            store.log("worker_checks_started", attempt)
    try:
        snap = worktrees.snapshot(args.cwd, target, edit["revision"], json.loads(edit["paths"]))
        if any(worktrees.same_tree(args.cwd, snap["commit"], seed) for seed in work.get("seeds", [])):
            return {"stage": "failed", "error": "repeated_snapshot",
                    "snapshot": snap["commit"], "files": snap["files"]}
    except (ValueError, OSError):
        return {"stage": "failed", "error": "snapshot_rejected"}
    with ledger.session(args.db) as store:
        store.db.execute("UPDATE edits SET snapshot=?,files=? WHERE attempt=?",
                         (snap["commit"], ledger.encode(snap["files"]), attempt))
        store.log("worker_snapshot", attempt, **snap)
        if getattr(args, "adaptive", False):
            operations.finish(store, attempt, "completed")
            store.db.execute("UPDATE edits SET stage='waiting' WHERE attempt=?", (attempt,))
            store.log("checks_queued", attempt)
            return {"stage": "waiting"}
    return _test(args.cwd, target, edit["revision"], snap, json.loads(edit["tests"]),
                 args.cpu_percent, args.memory_mib, args.timeout, getattr(args, "cgroup_root", None),
                 diagnose=work.get("diagnose", False), test_jobs=work.get("test_jobs", 1))


def _test(repo, target, revision, snap, tests, cpu, memory, timeout, cgroup_root=None, *,
          diagnose=False, test_jobs=1):
    outcome = {"stage": "failed", "snapshot": snap["commit"], "files": snap["files"]}
    try:
        checks = test_runner.run(target, tests, cpu, memory, timeout, cgroup_root=cgroup_root,
                                 **test_runner.job_options(test_jobs),
                                 **({"identify_failure": True} if diagnose else {}))
        outcome["checks"] = checks
        if (checks["passed"] or diagnose and checks["reason"] == "test_failed") and (
                worktrees.base(target) != snap["commit"] or worktrees.base(repo) != revision):
            outcome["error"] = "checkout_changed"
        elif not checks["passed"]:
            outcome["error"] = checks["reason"]
        else:
            outcome["stage"] = "passed"
    except (ValueError, OSError):
        outcome["error"] = "checkout_changed"
    return outcome


def run_saved(args, work):
    """Run one approved batch only after a new capacity decision."""
    edit = work["edit"]
    key = work["attempt"]
    target, revision = Path(edit["worktree"]), edit["revision"]
    snap = {"commit": edit["snapshot"], "files": json.loads(edit["files"])}
    try:
        worktrees.verify_saved(args.cwd, target, revision, snap["commit"])
        outcome = _test(args.cwd, target, revision, snap, json.loads(edit["tests"]),
                        args.cpu_percent, args.memory_mib, args.timeout, getattr(args, "cgroup_root", None),
                        diagnose=work.get("diagnose", False), test_jobs=work.get("test_jobs", 1))
    except (ValueError, OSError):
        outcome = {"stage": "failed", "error": "checkout_changed",
                   "snapshot": snap["commit"], "files": snap["files"]}
    with ledger.session(args.db) as store:
        item = queue.job(store, key)
        queue.finish(store, key, item["thread"], item["turn"], "completed", item["answer"])
        operations.finish(store, key, outcome["stage"], outcome.get("checks"))
        record(store, key, outcome)


def retry(args):
    """Caller confirms all former writers stopped and holds the service lock."""
    with ledger.session(args.db, readonly=True) as store:
        item = queue.show(store, args.attempt)
        edit = item.get("edit")
        repo = Path(queue.service(store)["cwd"])
        if (not edit or edit["stage"] != "checking" or not edit["snapshot"]
                or item["state"] not in ("running", "uncertain") or item["answer"] is None):
            raise ledger.Conflict("expected an interrupted test batch with a saved snapshot")
    target = Path(edit["worktree"])
    if worktrees.base(target) != edit["snapshot"] or worktrees.base(repo) != edit["revision"]:
        raise ledger.Conflict("checkouts changed after the interruption")
    root = getattr(args, "cgroup_root", None)
    # The chat's OS receipt and the later check reservation can have different caps.
    history = item.get("schedule", {}).get("operations", [])
    limits = next((op for op in reversed(history) if op["kind"] in ("test", "build-test")), item["limits"])
    if limits.get("limit_mode") == "linux_cgroup_v2" and root is None:
        raise ledger.Conflict("this snapshot requires a verified Linux cgroup")
    if history:
        limits = operations.retry_budget(args, repo, item, limits)
    test_jobs = (item.get("execution") or {}).get("test_jobs", 1)
    if test_jobs > 1:
        test_runner.validate_jobs(edit["tests"], test_jobs, limits["cpu_percent"], limits["memory_mib"])
    process_host.preflight(root, limits["cpu_percent"], limits["memory_mib"])
    snap = {"commit": edit["snapshot"], "files": edit["files"]}
    outcome = _test(repo, target, edit["revision"], snap, edit["tests"],
                    limits["cpu_percent"], limits["memory_mib"], args.timeout, root, test_jobs=test_jobs)
    with ledger.session(args.db) as store:
        queue.finish(store, args.attempt, item["thread"], item["turn"], "completed", item["answer"])
        store.db.execute("UPDATE dispatcher SET pid=NULL,shutdown=1,error=NULL")
        operations.finish(store, args.attempt, "interrupted")
        store.log("worker_checks_retried", args.attempt, cpu_percent=limits["cpu_percent"],
                  memory_mib=limits["memory_mib"])
        record(store, args.attempt, outcome)
    return outcome


def record(store, attempt, outcome):
    stage, error = outcome["stage"], outcome.get("error")
    store.db.execute(
        """UPDATE edits SET stage=?,snapshot=?,files=?,checks=?,error=? WHERE attempt=?""",
        (stage, outcome.get("snapshot"), ledger.encode(outcome.get("files")),
         ledger.encode(outcome.get("checks")), error, attempt))
    store.log("edit_finished", attempt, **outcome)
    if repair.after_checks(store, attempt, outcome):
        return
    if error:
        store.db.execute("UPDATE dispatcher SET shutdown=1,error=?", (error,))
