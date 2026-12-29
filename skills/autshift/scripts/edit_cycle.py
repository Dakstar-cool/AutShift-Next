# SPDX-License-Identifier: Apache-2.0
"""Run one approved edit and retest it on a new local branch with one coordinator."""

import argparse
from contextlib import closing, ExitStack
from copy import copy
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import time
import uuid

if __name__ == "__main__":
    sys.path.insert(0, str(Path(__file__).resolve().parent))

import build_profiles
import dispatcher
import dispatch_queue as queue
import edit_jobs
import integration
import ledger
import planning
import routing
import test_runner
import verify
import worktrees


def cli(argv=None):
    p = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    p.add_argument("--db", type=Path, required=True, help="new private ledger outside the checkout")
    p.add_argument("--plan-file", type=Path, required=True, help="approved shift.py plan JSON")
    p.add_argument("--attempt", required=True, help="new attempt for an independent task")
    p.add_argument("--cwd", type=Path, required=True, help="trusted clean checkout")
    p.add_argument("--codex", type=Path, required=True, help="absolute installed Codex path")
    p.add_argument("--allow-edits", action="store_true", required=True,
                   help="allow one isolated edit, trusted tests and integration")
    p.add_argument("--branch", required=True, help="new local name below autshift/")
    p.add_argument("--prompt-file", type=Path, required=True, help="UTF-8, max 64 KiB")
    p.add_argument("--usage", action="store_true", help="record first-turn tokens when available")
    dispatcher.task_options(p)
    dispatcher.edit_options(p)
    dispatcher.limits(p)
    return p.parse_args(argv)


def _prepare(args):
    if args.allow_edits is not True:
        raise ValueError("the edit cycle requires explicit --allow-edits")
    args.cwd = args.cwd.resolve(strict=True)
    args.db = args.db.parent.resolve(strict=True) / args.db.name
    if not args.cwd.is_dir() or args.db.is_relative_to(args.cwd):
        raise ValueError("use a trusted checkout and an external ledger")
    if os.path.lexists(args.db):
        raise ledger.Conflict("ledger already exists, inspect it with dispatcher.py status before continuing")
    args.jobs, args.execution, args.drain, args.cycle = 1, "direct", True, True
    args.token = uuid.uuid4().hex
    dispatcher.check_worker(args)
    plan = verify.read_document(args.plan_file, "plan")
    planning.validate_plan(plan)
    args.plan = plan["plan"]
    task = next((t for t in plan["tasks"] if t["id"] == args.task), None)
    if not task or task["depends_on"] or {"disk_mib", "vram_mib"}.intersection(task["resources"]):
        raise ValueError("expected an independent task eligible for direct dispatch")
    queue.check_budget(task["resources"], args.cpu_percent, args.memory_mib)
    verify.identifier(args.attempt, "attempt")
    if args.model is not None:
        verify.identifier(args.model, "model")
    if len(worktrees.validate_paths(args.allow_file)) > 64:
        raise ValueError("specify at most 64 exact files")
    tests = test_runner.validate_tests(args.test)
    test_runner.validate_jobs(tests, args.test_jobs, args.cpu_percent, args.memory_mib)
    inputs = {path.casefold() for spec in tests for path in build_profiles.parse(spec).inputs}
    if any(path.casefold() in inputs for path in args.allow_file):
        raise ValueError("use separate edit and integration steps to change an approved check input")
    prompt = dispatcher.prompt_file(args.prompt_file)
    revision = worktrees.base(args.cwd)
    if worktrees.branch_head(args.cwd, args.branch) is not None:
        raise ledger.Conflict("integration branch already exists")
    prompt, context = dispatcher.with_context(args, prompt)
    return plan, revision, prompt, context


@worktrees.inspection_scope()
def run(args):
    """Keep process isolation for the worker and each test. No retries on uncertain outcomes."""
    args = copy(args)
    start = time.perf_counter_ns()
    plan, revision, prompt, context = _prepare(args)
    with ExitStack() as guard:
        # Exclusive file creation prevents an accidental second invocation from
        # ever operating on an existing queue, including after a lost response.
        with ledger.session(args.db, initialize=True) as store:
            guard.enter_context(queue.exclusive(args.db))
            store.apply(plan)
            queue.setup(store, args.cwd)
            edit_jobs.submit(store, args, prompt, revision)
            routing.configure(store, args.attempt, args.compact, context, args.effort, args.test_jobs)
            queue.reserve(store, args.token)
            # Close both handles before releasing the service lock. Ordinary CLI
            # requests and recovery still open their own independent connections.
            args.db = guard.enter_context(closing(ledger.CycleLedger(args.db)))
        queued = time.perf_counter_ns()
        service = dispatcher.execution_result(args, dispatcher.serve_locked(args))
        with ledger.session(args.db, readonly=True) as store:
            result = queue.show(store, args.attempt)
        checked = time.perf_counter_ns()
        receipt = None
        if (service["exit_reason"] == "empty" and result["state"] == "completed"
                and result["edit"]["stage"] == "passed" and result["delivery"] is None):
            # The integration transaction revalidates the attempt and any late
            # shutdown. The ordinary recovery and create-only ref protocol apply.
            joint = copy(args)
            joint.attempt, joint.test = [args.attempt], []
            dispatcher.check_limits(joint)
            receipt = dispatcher.execution_result(joint, integration.integrate_locked(joint, args.cwd))
        end = time.perf_counter_ns()
    return dict(result=result, integration=receipt, service=service,
                timing_ms=dict(prepare=round((queued - start) / 1e6, 3),
                               edit_and_check=round((checked - queued) / 1e6, 3),
                               integration=round((end - checked) / 1e6, 3)))


def main():
    args = cli()
    try:
        outcome = run(args)
    except (ledger.Conflict, FileExistsError) as exc:
        print(str(exc) if isinstance(exc, ledger.Conflict) else "Ledger exists, inspect its status.", file=sys.stderr)
        return 3
    except (ValueError, OverflowError) as exc:
        print(f"Invalid input: {exc}", file=sys.stderr)
        return 2
    except RuntimeError as exc:
        print(f"Dispatch error: {exc}", file=sys.stderr)
        return 4
    except (OSError, sqlite3.Error, subprocess.SubprocessError):
        print("Check ledger, installation and permissions before recovery.", file=sys.stderr)
        return 4
    print(json.dumps(outcome, sort_keys=True))
    return 0 if (outcome["integration"] or {}).get("stage") == "integrated" else 1


if __name__ == "__main__":
    sys.exit(main())
