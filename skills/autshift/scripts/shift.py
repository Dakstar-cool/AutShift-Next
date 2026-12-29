# SPDX-License-Identifier: Apache-2.0
"""Record and reconcile a local AutShift plan. No workers or commands are dispatched."""

import argparse
import json
from pathlib import Path
import sqlite3
import sys

# Isolated mode (-I) omits the script directory. Load the installed siblings only.
sys.path.insert(0, str(Path(__file__).resolve().parent))

import beads_adapter
import ledger
import planning
import sources
import verify


def cli():
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument("--db", type=Path, help="trusted local SQLite file for one project")
    sub = parser.add_subparsers(dest="action", required=True)

    def command(name, help_text, *, candidate=None, attempt=False):
        cmd = sub.add_parser(name, help=help_text, description=help_text, allow_abbrev=False)
        if candidate is not None:
            group = cmd.add_mutually_exclusive_group(required=candidate)
            group.add_argument("--git", type=Path, help="trusted clean checkout root")
            group.add_argument("--candidate", help="independently observed build ID")
        if attempt:
            cmd.add_argument("--attempt", required=True, help="unique attempt ID")
        return cmd

    beads = command("import-beads", "Convert a local Beads export to a draft on stdout")
    beads.add_argument("--input", type=Path, required=True)
    beads.add_argument("--plan", type=int, required=True)
    beads.add_argument("--goal", required=True)

    for name in ("init", "revise"):
        p = command(name, "Apply an approved plan to a new ledger" if name == "init"
                    else "Replace a reconciled plan and reopen its tasks")
        p.add_argument("--plan", type=Path, required=True)
        if name == "revise":
            p.add_argument("--previous", type=int, required=True, help="expected current version")
    plan = command("plan", "Read the current plan or a historical version")
    plan.add_argument("--version", type=int)
    show = command("show", "Reconcile a candidate and recommend a batch", candidate=False)
    show.add_argument("--snapshot", type=Path, help="local resources.py JSON")
    history = command("history", "Read a page of the decision log")
    history.add_argument("--after", type=int, default=0)
    history.add_argument("--limit", type=int, default=100)
    command("assignment", "Read the current verify.py assignment", attempt=True)

    claim = command("claim", "Reserve a task before dispatching", candidate=False, attempt=True)
    claim.add_argument("--task", required=True)
    claim.add_argument("--plan", type=int, required=True, help="expected current plan version")
    claim.add_argument("--owner", required=True)
    start = command("start", "Record an observed start and optionally bind a Codex turn", attempt=True)
    start.add_argument("--thread")
    start.add_argument("--turn")
    finish = command("finish", "Record a terminal event, pending separate verification", attempt=True)
    source = finish.add_mutually_exclusive_group(required=True)
    source.add_argument("--event", type=Path, help="saved App Server turn/completed JSON")
    source.add_argument("--outcome", choices=("completed", "failed", "interrupted"))
    for name in ("handoff", "stop"):
        p = command(name, "Transfer work to a fresh attempt" if name == "handoff"
                    else "Record a confirmed stop without signaling processes",
                    candidate=False if name == "handoff" else None, attempt=True)
        p.add_argument("--stopped", action="store_true", required=True,
                       help="affirm the old writer has stopped or never started")
        if name == "handoff":
            p.add_argument("--from-attempt", required=True)
            p.add_argument("--owner", required=True)
    accept = command("accept", "Check report and trusted evidence for one candidate",
                     candidate=True, attempt=True)
    accept.add_argument("--report", type=Path, required=True)
    accept.add_argument("--evidence", type=Path, required=True)
    accept.add_argument("--after-check", type=int, default=0,
                        help="last_check.seq observed before a new verification")
    args = parser.parse_args()
    if (args.action == "import-beads") != (args.db is None):
        parser.error("provide --db before the command, except for import-beads")
    return args


def run(args):
    action = args.action
    if action == "import-beads":
        return beads_adapter.import_beads(args.input, version=args.plan, goal=args.goal)

    # Read external inputs before taking the writer lock. Recheck attempt binding in finish().
    if action in ("init", "revise"):
        plan = verify.read_document(args.plan, "plan")
        planning.validate_plan(plan)
    if action == "accept":
        report = verify.read_document(args.report, "report")
        evidence = verify.read_document(args.evidence, "evidence")
    if action == "show":
        snapshot = verify.read_json(args.snapshot, "snapshot") if args.snapshot else None
    if action == "finish":
        thread = turn = None
        outcome = args.outcome
        if args.event:
            with ledger.session(args.db, readonly=True) as reader:
                row = reader.current(args.attempt)
                thread, turn = row["thread"], row["turn"]
            if not thread:
                raise ledger.Conflict("this attempt has no bound Codex turn")
            outcome = sources.read_turn(args.event, thread=thread, turn=turn)
    if action in ("show", "accept", "claim", "handoff"):
        candidate = sources.git_candidate(args.git) if args.git else args.candidate
        if candidate is not None:
            verify.identifier(candidate, "candidate")
    proven_ancestor = None
    if action == "accept" and args.git:
        with ledger.session(args.db, readonly=True) as reader:
            integrated = reader.integration_commit(args.attempt)
        if integrated and integrated != candidate:
            import worktrees
            try:
                proven_ancestor = worktrees.confirm_descendant(args.git, integrated, candidate)
            except ValueError:
                raise ledger.Conflict("cannot establish ancestry of the tested commit") from None

    readonly = action in ("show", "history", "assignment", "plan")
    with ledger.session(args.db, initialize=action == "init", readonly=readonly) as store:
        if action in ("init", "revise"):
            return store.apply(plan, getattr(args, "previous", None))
        if action == "plan":
            return store.read_plan(args.version)
        if action == "show":
            return store.show(candidate, snapshot)
        if action == "history":
            return store.history(args.after, args.limit)
        if action == "assignment":
            return store.assignment(store.current(args.attempt))
        if action == "claim":
            return store.claim(args.task, args.plan, args.owner, args.attempt, candidate)
        if action == "start":
            return store.start(args.attempt, args.thread, args.turn)
        if action == "finish":
            return store.finish(args.attempt, outcome, thread, turn)
        if action == "handoff":
            return store.handoff(args.from_attempt, args.owner, args.attempt, candidate)
        if action == "stop":
            return store.stop(args.attempt)
        if action == "accept":
            return store.accept(args.attempt, candidate, report, evidence, args.after_check,
                                proven_ancestor=proven_ancestor)
        raise ValueError("unrecognized command")


def main():
    args = cli()
    try:
        result = run(args)
    except ledger.Conflict as exc:
        print(f"Conflict: {exc}", file=sys.stderr)
        return 3
    except FileExistsError:
        print("Ledger already exists. Inspect it with show before continuing.", file=sys.stderr)
        return 3
    except (ValueError, OverflowError) as exc:
        print(f"Invalid input: {exc}", file=sys.stderr)
        return 2
    except (OSError, sqlite3.Error):
        print("Ledger unavailable. Check the path, permissions, lock and integrity.", file=sys.stderr)
        return 4
    print(json.dumps(result, sort_keys=True))
    return 1 if args.action == "accept" and result["status"] == "incomplete" else 0


if __name__ == "__main__":
    sys.exit(main())
