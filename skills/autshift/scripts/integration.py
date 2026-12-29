# SPDX-License-Identifier: Apache-2.0
"""Combine immutable worker snapshots under a fresh local ref after joint checks."""

import json
from pathlib import Path
import uuid

import dispatch_queue as queue
import ledger
import test_runner
import worktrees


def _receipt(store, branch):
    row = store.db.execute("SELECT * FROM integrations WHERE branch=?", (branch,)).fetchone()
    if not row:
        raise ledger.Conflict("unknown integration")
    data = dict(row)
    for name in ("attempts", "tests", "checks"):
        if data[name]:
            data[name] = json.loads(data[name])
    return data


def _reserve(args, repo, revision):
    attempts = args.attempt
    if not 1 <= len(attempts) <= 16 or len(set(attempts)) != len(attempts):
        raise ValueError("specify 1..16 distinct edit attempts")
    if worktrees.branch_head(repo, args.branch) is not None:
        raise ledger.Conflict("integration branch already exists")
    commits, tests = [], []
    target = args.db.parent / ("as-i-" + uuid.uuid4().hex)
    with ledger.session(args.db) as store:
        if getattr(args, "cycle", False) and (
                queue.service(store)["shutdown"] or queue.outstanding(store)):
            raise ledger.Conflict("cycle stopped before integration")
        if queue.pending_integrations(store):
            raise ledger.Conflict("recover the interrupted integration first")
        if store.db.execute("SELECT 1 FROM integrations WHERE branch=?", (args.branch,)).fetchone():
            raise ledger.Conflict("integration name is already recorded; inspect its receipt")
        if store.db.execute(
            "SELECT 1 FROM dispatch_jobs WHERE state IN ('starting','running','uncertain')"
        ).fetchone():
            raise ledger.Conflict("reconcile unfinished jobs before integration")
        # Invalidate a background launch that has not acquired its lifetime lock yet.
        store.db.execute("UPDATE dispatcher SET shutdown=1")
        for attempt in attempts:
            current = store.current(attempt)
            edit = store.edit(attempt)
            if (not edit or current["stopped"] or current["state"] != "review"
                    or current["outcome"] != "completed" or edit["stage"] != "passed"
                    or edit["revision"] != revision or not edit["snapshot"]):
                raise ledger.Conflict("need current tested edits on the same clean base")
            store.check_dependencies(current["task"], revision)
            commits.append(edit["snapshot"])
            tests.extend(json.loads(edit["tests"]))
        # A legacy path and its explicit unittest alias denote the same check.
        unique = dict.fromkeys(name.removeprefix("unittest:") for name in tests + args.test)
        tests = test_runner.validate_tests(list(unique))
        if getattr(args, "test_jobs", 1) > 1:
            test_runner.validate_jobs(tests, args.test_jobs, args.cpu_percent, args.memory_mib)
        store.db.execute(
            """INSERT INTO integrations(branch,revision,attempts,tests,worktree,stage)
               VALUES(?,?,?,?,?,'building')""",
            (args.branch, revision, ledger.encode(attempts), ledger.encode(tests), str(target)))
        store.db.executemany("UPDATE edits SET stage='integrating',integration=? WHERE attempt=?",
                             [(args.branch, key) for key in attempts])
        store.log("integration_started", branch=args.branch, revision=revision, attempts=attempts)
    return target, commits, tests


def _finish(store, branch, error=None):
    data = _receipt(store, branch)
    stage = "failed" if error else "integrated"
    store.db.execute("UPDATE integrations SET stage=?,error=? WHERE branch=?", (stage, error, branch))
    for attempt in data["attempts"]:
        store.db.execute("UPDATE edits SET stage=?,integration=? WHERE attempt=?",
                         ("passed" if error else stage, None if error else data["branch"], attempt))
    store.log("integration_" + stage, branch=branch, candidate=data["candidate"], error=error)
    return _receipt(store, branch)


def _reconcile(db, repo, branch, failure="interrupted"):
    """Read the ref after an ambiguous return. Never retry a write on recovery."""
    with ledger.session(db, readonly=True) as store:
        receipt = _receipt(store, branch)
    if receipt["stage"] in ("failed", "integrated"):
        return receipt
    actual = worktrees.branch_head(repo, receipt["branch"])
    if (receipt["stage"] == "publishing" and receipt["candidate"] and receipt["checks"]["passed"]
            and actual == receipt["candidate"]):
        error = None
    else:
        error = "ref_conflict" if actual else failure
    with ledger.session(db) as store:
        return _finish(store, branch, error)


def integrate_locked(args, repo):
    """Build and publish while the calling coordinator holds the service lock."""
    revision = worktrees.base(repo)
    target, commits, tests = _reserve(args, repo, revision)
    branch = args.branch
    failure = "merge_rejected"
    try:
        candidate = worktrees.integrate(repo, target, revision, commits, reserved=True)
        failure = "test_runner_error"
        with ledger.session(args.db) as store:
            store.db.execute("UPDATE integrations SET stage='checking',candidate=? WHERE branch=?",
                             (candidate, branch))
        checks = test_runner.run(target, tests, args.cpu_percent, args.memory_mib, args.timeout,
                                 cgroup_root=getattr(args, "cgroup_root", None),
                                 **test_runner.job_options(getattr(args, "test_jobs", 1)))
        with ledger.session(args.db) as store:
            store.db.execute("UPDATE integrations SET checks=? WHERE branch=?",
                             (ledger.encode(checks), branch))
            if not checks["passed"]:
                return _finish(store, branch, checks["reason"])
            # Persist intent before touching refs. Git rechecks the detached candidate
            # then verifies source HEAD and creates the branch in a ref transaction.
            store.db.execute("UPDATE integrations SET stage='publishing' WHERE branch=?", (branch,))
        failure = "publish_rejected"
        worktrees.publish(repo, target, revision, candidate, branch)
    except (ValueError, OSError):
        return _reconcile(args.db, repo, branch, failure)
    return _reconcile(args.db, repo, branch, "missing_ref")


def run(args):
    with ledger.session(args.db, readonly=True) as store:
        if store.db.execute("PRAGMA user_version").fetchone()[0] != ledger.TEAM_SCHEMA:
            raise ledger.Conflict("submit edit jobs before integrating")
        repo = Path(queue.service(store)["cwd"])
        if args.action == "integration":
            return _receipt(store, args.branch)
    with queue.exclusive(args.db):
        if args.action == "recover-integration":
            return _reconcile(args.db, repo, args.branch)
        return integrate_locked(args, repo)
