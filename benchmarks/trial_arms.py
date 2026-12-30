# SPDX-License-Identifier: Apache-2.0
"""One sequential Codex run or one fresh AutShift queue. Only disposable repositories."""

from datetime import datetime
import math
import os
from pathlib import Path
import subprocess
import threading
import time

import account_budget
import dispatcher
import edit_jobs
import ledger
import plain_codex
import shift_budget
import trial_meter
import trial_suite as corpus


class QuotaHold(Exception):
    pass


def git(repo, *args):
    env = {k: v for k, v in os.environ.items() if not k.upper().startswith("GIT_")}
    env.update(GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_NOSYSTEM="1", GIT_ALLOW_PROTOCOL="",
               GIT_TERMINAL_PROMPT="0", GIT_AUTHOR_DATE="2001-01-01T00:00:00Z",
               GIT_COMMITTER_DATE="2001-01-01T00:00:00Z")
    return subprocess.run(
        ["git", "-c", "core.hooksPath=" + os.devnull, "-c", "core.autocrlf=false",
         "-c", "user.name=Trials", "-c", "user.email=trials@example.invalid", *args],
        cwd=repo, env=env, stdin=subprocess.DEVNULL, capture_output=True, check=True, timeout=30,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0)).stdout


def prepare(repo, suite):
    corpus.materialize(repo, suite.seed)
    git(repo, "init", "-q", "-b", "main")
    git(repo, "add", ".")
    git(repo, "commit", "-qm", "seed")
    return git(repo, "rev-parse", "HEAD").decode("ascii").strip()


def prompt(task):
    return edit_jobs.edit_prompt({"paths": ledger.encode([task.file]), "tests": ledger.encode([task.check])},
                                 task.prompt)


def available(reading, model, reserve):
    limits = [reading]
    specific = getattr(reading, "by_limit_id", {}).get(model)
    if specific is not None:
        limits.append(specific)
    return all(v["known"] and v["allowed"] and v["remaining_percent"] > reserve for v in limits)


def minimum(row, value):
    if value is not None:
        old = row["quota_min_pct"]
        row["quota_min_pct"] = value if old is None else min(old, value)


def plain_file(repo, suite, task, base):
    """Reject extra, missing, staged or out-of-scope edits before executing edited code."""
    if git(repo, "rev-parse", "HEAD").decode("ascii").strip() != base:
        raise ValueError("unexpected commit")
    git(repo, "diff", "--cached", "--exit-code", "--quiet", base)
    if git(repo, "ls-files", "--others", "-z"):
        raise ValueError("unexpected files")
    for name, value in suite.seed.items():
        if name != task.file and corpus.read_file(repo, name) != value:
            raise ValueError("out of scope")
    return corpus.read_file(repo, task.file)


def plain(repo, suite, args, row, deadline):
    """One checkout, one direct fresh process per task, no broker, queue, worktrees or repairs."""
    changes, samples, passed = {}, [], []
    ready = time.perf_counter()
    row["settings"] = dict(jobs=1, codex_reserve_percent=50)
    row["wait_s"] = 0

    def before_turn(client):
        reading = account_budget.read_client(client)
        minimum(row, reading["remaining_percent"])
        if not available(reading, args.model, 50):
            raise QuotaHold
        if time.perf_counter() >= deadline:
            raise TimeoutError
        row["attempts"] += 1

    for task in suite.tasks:
        remaining = deadline - time.perf_counter()
        if remaining <= 0:
            row["status"] = "timeout"
            break
        row["wait_s"] += time.perf_counter() - ready
        try:
            event = plain_codex.run(args.codex, repo, prompt(task), args.model, args.effort,
                                    min(args.timeout, math.ceil(remaining)), before_turn=before_turn)
        except QuotaHold:
            row["status"] = "quota"
            break
        samples.append(event["usage"])
        row["usage"] = trial_meter.usage(samples)
        value = plain_file(repo, suite, task, row["base"])
        if (event["status"] == "completed" and value != suite.seed[task.file]
                and corpus.checks(repo, [task.check])["passed"]):
            changes[task.file] = value
            passed.append(task)
        # Each independent turn starts from the same tracked bytes. Only this
        # disposable file, already checked for links, may have changed.
        if plain_file(repo, suite, task, row["base"]) != value:
            raise ValueError("unstable output")
        (repo / task.file).write_bytes(suite.seed[task.file])
    if not passed or time.perf_counter() >= deadline:
        return {}, []
    for name, value in changes.items():
        (repo / name).write_bytes(value)
    if not corpus.checks(repo, [t.check for t in passed])["passed"]:
        row["integration_failed"] = True
        return {}, []
    for name, value in (suite.seed | changes).items():
        if corpus.read_file(repo, name) != value:
            raise ValueError("unstable integration")
    git(repo, "add", "--", *changes)
    git(repo, "commit", "-qm", "joint result")
    return changes, passed


def wait_time(schedules, ready):
    total = 0
    for schedule in schedules:
        queued = ready
        for op in schedule.get("operations", []):
            total += max(0, datetime.fromisoformat(op["started"]).timestamp() - queued)
            if not op["ended"]:
                return None
            queued = datetime.fromisoformat(op["ended"]).timestamp()
    return total


def flags(args):
    return ["--portable"] if args.portable else []


def shift(repo, suite, args, row, deadline):
    db = repo.parent / "queue.db"

    def parse(*parts):
        return dispatcher.cli(["--db", str(db), *map(str, parts)])

    def send(*parts):
        return dispatcher.run(parse(*parts))

    ready = time.time()
    with ledger.session(db, initialize=True) as store:
        store.apply(dict(v=1, plan=1, goal=suite.tasks[0].id, tasks=[
            dict(id=t.id, priority=2, resources={"memory_mib": 512}, depends_on=[], required=["proof"])
            for t in suite.tasks]))
    for task in suite.tasks:
        brief = repo.parent / (task.id + ".txt")
        brief.write_bytes(task.prompt.encode())
        receipt = send("submit-edit", "--task", task.id, "--attempt", task.id, "--plan", 1,
                       "--model", args.model, "--effort", args.effort, "--cwd", repo,
                       "--allow-file", task.file, "--prompt-file", brief, "--check", task.check)
        if receipt["revision"] != row["base"]:
            raise ValueError("inconsistent assignment")
    activity = "active" if row["arm"] == "hybrid" else "idle"
    config = parse("serve", "--cwd", repo, "--codex", args.codex, "--profile", row["arm"],
                   "--activity", activity, "--check-jobs", 1, "--drain", "--idle", 45,
                   "--timeout", args.timeout, "--allow-edits", *flags(args))
    row["settings"] = dict(shift_budget.settings(config), activity=activity)
    remaining = deadline - time.perf_counter()
    if remaining <= 0:
        raise TimeoutError
    # Graceful boundary: do not schedule the next operation after the cutoff.
    timer = threading.Timer(remaining, send, args=("shutdown",))
    timer.start()
    try:
        completed = dispatcher.run(config)
    finally:
        timer.cancel()
        timer.join()
    state = send("status")
    capacity = state["capacity"]
    minimum(row, capacity.get("quota_min_pct"))
    row["exit_reason"] = completed["exit_reason"]
    schedules, passed, samples = [], [], []
    for task in suite.tasks:
        job = send("result", "--attempt", task.id)
        schedule = job["schedule"]
        schedules.append(schedule)
        if job["turn"]:
            samples.append(schedule["usage"])
            row["attempts"] += 1
        if job["edit"]["stage"] == "passed" and job["model"] == args.model:
            passed.append(task)
    row["usage"] = trial_meter.usage(samples)
    row["wait_s"] = wait_time(schedules, ready)
    if state["recovery_needed"] or any(j["state"] == "uncertain" for j in state["jobs"]):
        raise RuntimeError("unconfirmed shift operation")
    if completed["exit_reason"] != "empty":
        reasons = {s for j in state["jobs"] for s in (j.get("decision") or {}).get("reasons", [])}
        row["status"] = "quota" if any(r.startswith("codex_") for r in reasons) else "blocked"
    if not passed or time.perf_counter() >= deadline:
        return {}, []
    result = send("integrate", "--branch", "trial", "--cpu-percent", config.cpu_percent,
                  "--memory-mib", config.memory_mib, "--timeout", 45, *flags(args),
                  *(a for task in passed for a in ("--attempt", task.id)))
    if result["stage"] != "integrated":
        row["integration_failed"] = True
        return {}, []
    # Read committed blobs, never a worker's mutable output or answer.
    return {t.file: git(repo, "show", result["candidate"] + ":" + t.file) for t in passed}, passed
