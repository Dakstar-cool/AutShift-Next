# SPDX-License-Identifier: Apache-2.0
"""Dispatch Codex reviews and approved edits, or run trusted checks directly."""

import argparse
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from contextlib import contextmanager, nullcontext
from copy import copy
import json
import os
from pathlib import Path
import re
import sqlite3
import stat
import subprocess
import sys
import time
import uuid

sys.path.insert(0, str(Path(__file__).resolve().parent))

import dispatch_queue as queue
import edit_jobs
import ledger
import operations
import routing
import shift_budget
import shift_control
import test_runner
import worker_reuse
import worktrees
import workload


def portable(cmd):
    mode = cmd.add_mutually_exclusive_group()
    mode.add_argument("--portable", action="store_true",
                      help="accept POSIX process groups without hard CPU or memory limits")
    mode.add_argument("--cgroup-root", type=Path,
                      help="Linux only: absolute, delegated cgroup v2 domain with CPU and memory")


def limits(cmd):
    portable(cmd)
    cmd.add_argument("--cpu-percent", type=int, default=25, help="total CPU budget across slots")
    cmd.add_argument("--memory-mib", type=int, default=2048, help="total memory budget across slots")
    cmd.add_argument("--timeout", type=int, default=300, help="seconds per turn or test batch")


def checks(cmd, *, required=True):
    cmd.add_argument("--test-jobs", type=int, choices=range(1, 5), default=1,
                     help="run this many independent unittest files concurrently within the batch budget")
    cmd.add_argument("--check", "--test", dest="test", metavar="SPEC", action="append",
                     required=required, default=[],
                     help="repeat for trusted checks such as tests/test_case.py, pytest:tests/foo.py, "
                          "node:tests/order.test.mjs, gradle:test, ctest, go or cargo")


def task_options(cmd):
    cmd.add_argument("--task", required=True)
    cmd.add_argument("--model", help="visible Codex model, otherwise use the catalog default")
    cmd.add_argument("--effort", choices=routing.EFFORTS,
                     help="auto assesses task complexity, or request a supported level explicitly")
    cmd.add_argument("--context-file", action="append", metavar="PATH", help="attach approved UTF-8 source")
    cmd.add_argument("--context-lines", action="append", metavar="PATH:START-END",
                     help="select exact lines, 1-based inclusive, repeatable")
    cmd.add_argument("--context-symbol", action="append", metavar="PATH:SYMBOL",
                     help="select a Python definition, repeatable")


def edit_options(edit):
    edit.add_argument("--compact", action="store_true", help="shorten the standard edit instructions")
    edit.add_argument("--allow-file", action="append", required=True, help="exact editable path, repeatable")
    checks(edit)
    edit.add_argument("--phase", choices=("development", "repair"), default="development",
                      help="duration history for this edit, independent of automatic repair permission")


def with_context(args, prompt):
    selections = {kind: getattr(args, "context_" + option, None)
                  for kind, option in (("files", "file"), ("lines", "lines"), ("symbols", "symbol"))}
    if not any(selections.values()):
        return prompt, None
    import brief_context
    return brief_context.prepare(args.cwd, prompt, **selections)


def cli(argv=None):
    p = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    p.add_argument("--db", type=Path, help="trusted local ledger, required except for check and capacity")
    sub = p.add_subparsers(dest="action", required=True)

    def command(name, help_text, *, attempt=False, prompt=False, cwd=False):
        cmd = sub.add_parser(name, help=help_text, description=help_text, allow_abbrev=False)
        if cwd:
            cmd.add_argument("--cwd", type=Path, required=True, help="trusted worker directory")
        if attempt:
            cmd.add_argument("--attempt", required=True, help="unique attempt ID")
        if prompt:
            cmd.add_argument("--prompt-file", type=Path, required=True, help="UTF-8, max 64 KiB")
        return cmd

    check = command("check", "Run trusted checks as this user without opening a ledger", cwd=True)
    checks(check)
    limits(check)
    submit = command("submit", "Claim a read-only task", attempt=True, prompt=True, cwd=True)
    edit = command("submit-edit", "Claim a task in a new Git worktree",
                   attempt=True, prompt=True, cwd=True)
    for cmd in (submit, edit):
        cmd.add_argument("--plan", type=int, required=True)
        task_options(cmd)
    submit.add_argument("--candidate", help="confirmed build for prerequisites")
    submit.add_argument("--resume-from", help="last completed attempt in an owned chat")
    edit_options(edit)
    edit.add_argument("--max-repairs", type=int, choices=range(4), default=0,
                      help="additional fresh edit attempts after test_failed (default 0)")
    edit.add_argument("--repair-file", type=Path,
                      help="trusted UTF-8 repair brief, replaces the original brief for retries")
    edit.add_argument("--check-cpu", type=int, help="adaptive minimum logical CPUs during checks")
    edit.add_argument("--check-memory-mib", type=int, help="adaptive minimum MiB during checks")
    integrate = command("integrate", "Retest selected edits together and create a local branch")
    integrate.add_argument("--attempt", action="append", required=True)
    checks(integrate, required=False)
    limits(integrate)
    for cmd in (integrate, command("integration", "Read a local integration receipt"),
                command("recover-integration", "Reconcile a stopped integration with the Git ref")):
        cmd.add_argument("--branch", required=True, help="name below autshift/")
    for action, help_text in (("serve", "Process the queue in this console"),
                              ("start", "Process the queue in the background"),
                              ("capacity", "Inspect host and Codex quotas without starting a chat")):
        worker = command(action, help_text, cwd=True)
        worker.add_argument("--codex", type=Path, required=True,
                            help="absolute path to installed codex.exe, codex or codex.js")
        limits(worker)
        worker.set_defaults(cpu_percent=None)
        worker.add_argument("--profile", choices=shift_budget.PROFILES, required=action == "capacity",
                            help="enable live host monitoring and Codex account reserve")
        worker.add_argument("--codex-reserve-percent", type=int, help="raise the profile's account reserve")
        worker.add_argument("--reserve-mib", type=int, help="host memory margin in adaptive mode (default 1024)")
        worker.add_argument("--jobs", type=int, help="1..8 concurrent slots, defaults to 1 without a profile")
        if action == "capacity":
            continue
        worker.add_argument("--activity", choices=shift_control.MODES, help="override user presence, default auto")
        worker.add_argument("--pool-dir", type=Path, help="trusted local directory shared by cooperating dispatchers")
        worker.add_argument("--pool-slots", type=int, help="cap concurrent Codex turns across the shared pool")
        worker.add_argument("--model-limit", action="append", metavar="MODEL=LIMIT_ID")
        worker.add_argument("--wait-reset", type=int, metavar="SECONDS", help="stay alive for a known Codex reset")
        worker.add_argument("--io-mib-s", type=int, help="serialize operations above this host disk throughput")
        worker.add_argument("--execution", choices=routing.MODES, default="orchestrated",
                            help="auto runs one independent --drain task synchronously")
        worker.add_argument("--reuse-process", action="store_true",
                            help="share a server across fresh read-only chats in a single slot")
        worker.add_argument("--adaptive", action="store_true", help="schedule operations using live capacity")
        worker.add_argument("--check-jobs", type=int, help="concurrent check batches in adaptive mode (default 1)")
        worker.add_argument("--usage", action="store_true", help="record first-turn token counts if available")
        worker.add_argument("--allow-edits", action="store_true",
                            help="enable isolated edits and run approved tests as this user")
        worker.add_argument("--drain", action="store_true",
                            help="exit as soon as the queue empties, keeping --idle for deferred work")
        worker.add_argument("--idle", type=int, default=60, help="exit after N idle seconds")
        if action == "serve":
            worker.add_argument("--token", help=argparse.SUPPRESS)
    command("forecast", "Summarize measured operation times and forecast accuracy")
    command("status", "List jobs for the current plan")
    command("dashboard", "Write a self-contained HTML overview to stdout")
    command("activity", "Set user presence for this run").add_argument("--mode", required=True,
                                                                       choices=shift_control.MODES)
    command("result", "Read one stored outcome and answer", attempt=True)
    command("interrupt", "Cancel a queued job or request turn/interrupt", attempt=True)
    command("steer", "Send additional instructions to a running turn", attempt=True, prompt=True)
    command("pause", "Hold the next queued operation at a safe boundary", attempt=True)
    command("resume", "Release a paused operation", attempt=True)
    priority = command("priority", "Set an adaptive priority override", attempt=True)
    priority.add_argument("--level", required=True, type=int, choices=range(5))
    command("shutdown", "Drain the current turn and leave pending jobs queued")
    recover = command("recover", "Release an unresolved job after confirming it stopped", attempt=True)
    recover.add_argument("--stopped", action="store_true", required=True)
    retry = command("retry-checks", "Rerun interrupted tests on the same saved snapshot", attempt=True)
    retry.add_argument("--stopped", action="store_true", required=True)
    retry.add_argument("--timeout", type=int, default=300)
    portable(retry)
    args = p.parse_args(argv)
    if args.action not in ("check", "capacity") and args.db is None:
        p.error("--db is required except for check and capacity")
    if hasattr(args, "profile"):
        try:
            shift_budget.configure(args)
            shift_control.options(args)
        except ValueError as exc:
            p.error(str(exc))
    return args


def prompt_file(path):
    if not path.is_file():
        raise ValueError("expected a regular prompt file")
    with path.open("rb") as stream:
        raw = stream.read(65537)
    if len(raw) > 65536:
        raise ValueError("prompt exceeds 64 KiB")
    prompt = raw.decode("utf-8-sig")
    if not prompt.strip() or "\0" in prompt:
        raise ValueError("expected nonempty text without NUL")
    return prompt


def quota_options(args):
    root = getattr(args, "cgroup_root", None)
    return {"cgroup_root": root} if root is not None else {}


def check_platform(args):
    portable = getattr(args, "portable", False)
    if quota_options(args):
        if portable or os.name != "posix" or sys.platform != "linux":
            raise ValueError("--cgroup-root requires Linux, without --portable")
        if not args.cgroup_root.is_absolute() or ".." in args.cgroup_root.parts:
            raise ValueError("use an absolute delegated Linux cgroup v2 directory")
        return
    if os.name == "nt":
        if portable:
            raise ValueError("--portable is only available on Linux and macOS")
    elif os.name == "posix" and sys.platform in ("linux", "darwin"):
        if portable is not True:
            raise ValueError("use --cgroup-root on Linux or explicitly accept weaker POSIX limits with --portable")
    else:
        raise ValueError("execution requires Windows, Linux or macOS")


def execution_result(args, result):
    mode = "windows_job" if os.name == "nt" else "linux_cgroup_v2" if quota_options(args) else "portable"
    return {**result, "limit_mode": mode, "hard_limits": mode != "portable"}


def check_limits(args):
    check_platform(args)
    jobs = getattr(args, "jobs", 1)
    if not (1 <= jobs <= 8 and jobs <= args.cpu_percent <= 100
            and jobs <= args.memory_mib <= 2**30 and 1 <= args.timeout <= 86400
            and 1 <= getattr(args, "idle", 1) <= 86400):
        raise ValueError("use 1..8 slots with positive CPU and MiB each, CPU up to 100 and seconds 1..86400")
    if quota_options(args):
        import process_host
        process_host.preflight(args.cgroup_root, args.cpu_percent // jobs, args.memory_mib // jobs)


def check_worker(args):
    import background
    check_limits(args)
    shift_control.pool_path(args)
    if getattr(args, "reuse_process", False) and (args.jobs != 1 or quota_options(args)):
        raise ValueError("--reuse-process requires --jobs 1 without --cgroup-root")
    if getattr(args, "execution", None) == "direct" and not args.drain:
        raise ValueError("--execution direct requires --drain")
    if getattr(args, "adaptive", False):
        if getattr(args, "check_jobs", None) is None:
            args.check_jobs = 1
        if not 1 <= args.check_jobs <= args.jobs:
            raise ValueError("--check-jobs must be within 1..jobs")
        margin = getattr(args, "reserve_mib", None)
        if margin is not None and not 256 <= margin <= 2**30:
            raise ValueError("--reserve-mib requires at least 256 MiB")
        if operations.resources.psutil is None:
            raise ValueError("--adaptive requires psutil in the dispatcher Python environment")
    elif getattr(args, "check_jobs", None) is not None or getattr(args, "reserve_mib", None) is not None:
        raise ValueError("--check-jobs and --reserve-mib require --adaptive")
    if os.name == "nt":
        args.codex = Path(background._path(str(args.codex), name="codex.exe"))
    else:
        args.codex = Path(background._posix_path(args.codex, codex=True))
    if args.codex.is_relative_to(args.cwd):
        raise ValueError("use an installed Codex executable outside the project")


def server_args(exe):
    argv = [str(exe), "app-server", "--listen", "stdio://"]
    for feature in ("apps", "plugins", "hooks", "multi_agent", "memories"):
        argv.extend(("--disable", feature))
    for override in ('web_search="disabled"', 'model_provider="openai"', 'mcp_servers={}',
                     'approval_policy="never"', 'sandbox_mode="read-only"'):
        argv.extend(("-c", override))
    return argv


def _mcp_hints(cwd):
    """Use only the names of enabled servers in a small user config as disable hints.

    Never use a project file as a hint source. The effective config/read is
    mandatory even if no hints can be read or every hint appears to match.
    """
    import tomllib

    try:
        root = Path(os.environ["CODEX_HOME"]) if "CODEX_HOME" in os.environ else Path.home() / ".codex"
        if not root.is_absolute() or root.is_symlink() or root.is_junction():
            return ()
        path = root / "config.toml"
        info = path.lstat()
        if (not stat.S_ISREG(info.st_mode) or info.st_size > 1024 * 1024
                or path.resolve(strict=True).is_relative_to(Path(cwd).resolve(strict=True))):
            return ()
        with path.open("rb") as stream:
            raw = stream.read(1024 * 1024 + 1)
        if len(raw) > 1024 * 1024:
            return ()
        servers = tomllib.loads(raw.decode("utf-8-sig")).get("mcp_servers")
    except (OSError, RuntimeError, ValueError, OverflowError):
        return ()
    if not isinstance(servers, dict) or len(servers) > 64:
        return ()
    return tuple(name for name, cfg in servers.items()
                 if isinstance(cfg, dict) and cfg.get("enabled") is not False
                 and re.fullmatch(r"[a-zA-Z0-9_-]{1,128}", name))


@contextmanager
def worker(args):
    """Codex merges config layers. Disable each configured MCP server by name."""
    import codex_api
    import process_host

    disabled = set(_mcp_hints(args.cwd))
    for retry in (False, True):
        argv = server_args(args.codex)
        for key in sorted(disabled):
            argv.extend(("-c", f"mcp_servers.{key}.enabled=false"))
        with process_host.limited_process(argv, str(args.cwd),
                                          args.cpu_percent, args.memory_mib, **quota_options(args)) as proc:
            client = codex_api.Client(proc)
            client.require_chatgpt()
            enabled = client.enabled_servers(args.cwd)
            if not enabled:
                proc.autshift_key = uuid.uuid4().hex
                proc.autshift_starts = 1 + int(retry)
                yield proc, client
                return
            if retry or any(not re.fullmatch(r"[a-zA-Z0-9_-]+", key) for key in enabled):
                raise RuntimeError("worker MCP configuration could not be isolated")
            # Config layers can add more servers. Preserve every earlier
            # override on the one permitted restart, before opening a chat.
            disabled.update(enabled)
            proc.stdin.close()
            proc.wait(timeout=5)


def execute(args, work):
    """Reserve before sending. Any ambiguous start or transport failure requires review."""
    attempt = work["attempt"]
    stage = "bootstrap"
    try:
        shared = getattr(args, "_workers", None)
        reusable = shared is not None and not (work.get("edit") or work.get("thread") or work.get("checks_only"))
        if shared is not None and not reusable:
            shared.discard()
        if work.get("checks_only"):
            stage = "checks"
            return edit_jobs.run_saved(args, work)
        preparing = time.perf_counter_ns()
        launch_args = copy(args)
        prompt = work["prompt"]
        if work.get("edit"):
            stage = "worktree"
            launch_args.cwd, prompt = edit_jobs.prepare(args, work)
            stage = "bootstrap"
        starting = time.perf_counter_ns()
        with (nullcontext(shared) if shared else worker_reuse.Workers(worker)) as workers, \
                workers.acquire(launch_args, reusable=reusable) as lease, \
                (workload.attach(lease.proc, args.cpu_percent, chat=True)
                 if getattr(args, "_budget", None) else nullcontext()):
            proc, client = lease.proc, lease.client
            stage = "model"
            level = work.get("effort")
            if level == "auto":
                import effort_policy
                model, selection = effort_policy.resolve(client, work["model"], work["recommendation"])
                work["effort_decision"] = selection
                level = selection["selected"]
            else:
                model = client.catalog_model(work["model"], **({"effort": level} if level else {}))
            effort = {"effort": level} if level else {}
            opening = time.perf_counter_ns()
            stage = "thread"
            thread = client.open(str(launch_args.cwd), work["thread"], model=model,
                                 writable=bool(work.get("edit")))
            if not work.get("edit") and not work["thread"]:
                client.require_fresh(thread)
            if work["thread"]:
                history = client.read(thread)
                turns = history["turns"]
                if (history["status"]["type"] != "idle" or not turns
                        or turns[-1]["id"] != work["turn"] or turns[-1]["status"] != "completed"):
                    raise ledger.Conflict("chat changed since the recorded completion")
            with ledger.session(args.db) as store:
                if not queue.opened(store, attempt, thread, proc.limits, model):
                    return
                decision = getattr(args, "_decision", dict(route="orchestrated", reason="explicit"))
                routing.record(store, attempt, decision, lease, prompt, work)
            stage = "start"
            measure = getattr(args, "usage", False) and not work["thread"]
            sending = time.perf_counter_ns()
            turn = client.start(thread, prompt, **effort, **({"collect_usage": True} if measure else {}))
            with ledger.session(args.db) as store:
                queue.bind(store, attempt, thread, turn)
            stage = "wait"
            with queue.control_reader(args.db, attempt) as control:
                result = client.wait(thread, turn, args.timeout, control,
                                     lambda action: queue.acknowledge(args.db, attempt, action))
            answered = time.perf_counter_ns()
            if work.get("diagnose") and result["status"] == "completed" and result.get("timed_out"):
                import repair
                with ledger.session(args.db) as store:
                    repair.close(store, attempt, "turn_timeout")
                    store.log("repair_stopped", attempt, reason="turn_timeout")
            if measure:
                usage = client.usage(thread, turn)
                if usage is not None:
                    with ledger.session(args.db) as store:
                        store.db.execute("""INSERT INTO dispatch_policy(attempt,usage) VALUES(?,?)
                                            ON CONFLICT(attempt) DO UPDATE SET usage=excluded.usage""",
                                         (attempt, ledger.encode(usage)))
            stage = "close"
            budget = getattr(args, "_budget", None)
            if budget is not None and not budget.after_turn(client, result):
                lease.abort()
            elif reusable:
                with ledger.session(args.db, readonly=True) as store:
                    clean = queue.job(store, attempt)["delivery"] is None and not queue.service(store)["shutdown"]
                if clean:
                    lease.complete(thread, turn, result)
        timing = routing.timing(preparing, starting, opening, sending, answered, time.perf_counter_ns())
        stage = "checks"
        outcome = edit_jobs.check(args, work, result) if work.get("edit") else None
        with ledger.session(args.db) as store:
            routing.record_timing(store, attempt, timing)
            if outcome and outcome["stage"] == "waiting":
                return
            operations.finish(store, attempt, outcome["stage"] if outcome else result["status"])
            queue.finish(store, attempt, thread, turn, result["status"], result["text"],
                         result.get("error"))
            if outcome:
                edit_jobs.record(store, attempt, outcome)
            if result.get("timed_out") and getattr(args, "cycle", False):
                store.db.execute("UPDATE dispatcher SET shutdown=1,error='turn_timeout'")
            # A late steer may have arrived while the client released the chat.
            retire = reusable and queue.job(store, attempt)["delivery"] is not None
        if retire:
            shared.discard()
    except (Exception, KeyboardInterrupt) as exc:
        # Never put server errors, private paths or prompts in the shared history.
        error = f"{stage}/{type(exc).__name__}"
        if isinstance(exc, OSError) and getattr(exc, "winerror", None):
            error += f"/{exc.winerror}"
        with ledger.session(args.db) as store:
            queue.uncertain(store, attempt, error)
        raise RuntimeError(f"unresolved dispatch ({error}); inspect status before recovery") from None


def dispatch_loop(args, token):
    slots = getattr(args, "jobs", 1)
    per_job = copy(args)
    per_job.cpu_percent //= slots
    per_job.memory_mib //= slots
    adaptive = getattr(args, "adaptive", False)
    budget = getattr(args, "_budget", None)
    pending = set()
    readings = None
    refresh_at = 0
    drain = getattr(args, "drain", False)
    draining = False
    deadline = time.monotonic() + args.idle
    with ThreadPoolExecutor(max_workers=slots, thread_name_prefix="autshift") as pool:
        while True:
            if budget:
                budget.publish()
                if budget.reset.until is not None:
                    with ledger.session(args.db, readonly=True) as store:
                        if queue.service(store)["shutdown"]:
                            return "shutdown"
                        parked = budget.reset.parked(store)
                    if parked:
                        time.sleep(max(0, min(2, budget.reset.until - time.time(),
                                              budget.reset.end - time.monotonic())))
                        continue
                    # The time alone never opens the gate. Require a fresh service response.
                    budget.invalidate()
                    refresh_at = 0
                    deadline = time.monotonic() + args.idle
            while not draining and len(pending) < slots:
                if adaptive and time.monotonic() >= refresh_at:
                    with ledger.session(args.db, readonly=True) as store:
                        if queue.service(store)["shutdown"]:
                            draining = True
                            break
                        ready = store.db.execute("""
                            SELECT 1 FROM dispatch_jobs j LEFT JOIN edits e ON e.attempt=j.attempt
                            WHERE j.state='queued' OR e.stage='waiting' LIMIT 1""").fetchone()
                        needs_chat = budget and ready and store.db.execute("""
                            SELECT 1 FROM dispatch_jobs j LEFT JOIN dispatch_policy p ON p.attempt=j.attempt
                            LEFT JOIN edits e ON e.attempt=j.attempt
                            WHERE j.state='queued' AND coalesce(p.paused,0)=0
                            AND (e.attempt IS NULL OR ?) LIMIT 1""", (args.allow_edits,)).fetchone()
                        gpu = any("vram_mib" in t["resources"] for t in store.plan["tasks"])
                    if not ready:
                        if drain and not pending:
                            return "empty"
                        break
                    readings = (budget.sample(gpu, bool(needs_chat), not pending)
                                if budget else operations.snapshot(args, gpu))
                    refresh_at = time.monotonic() + 1
                with ledger.session(args.db) as store:
                    work = queue.take(store, token, per_job.cpu_percent, per_job.memory_mib,
                                      slots, getattr(args, "allow_edits", False),
                                      adaptive=args if adaptive else None, readings=readings,
                                      **quota_options(args))
                    empty = work is None and drain and not pending and not queue.outstanding(store)
                    if budget and work is None and not pending and not empty:
                        budget.reset.defer(store, budget)
                if work == "shutdown":
                    draining = True
                    break
                if work is None:
                    if empty:
                        return "empty"
                    break
                assigned = copy(per_job)
                if adaptive:
                    assigned.cpu_percent = work["cpu_percent"]
                    assigned.memory_mib = work["memory_mib"]
                if budget:
                    budget.reset.started()
                    pending.add(pool.submit(budget.registry.run, execute, assigned, work))
                else:
                    pending.add(pool.submit(execute, assigned, work))
            if pending:
                done, pending = wait(pending, timeout=0.35, return_when=FIRST_COMPLETED)
                if done:
                    refresh_at = 0
                for future in done:
                    future.result()
                deadline = time.monotonic() + args.idle
            elif draining:
                return "shutdown"
            elif budget and budget.reset.until is not None:
                if getattr(args, "_workers", None) is not None:
                    args._workers.discard()
                continue
            elif (remaining := deadline - time.monotonic()) <= 0:
                return "idle"
            else:
                if getattr(args, "_workers", None) is not None:
                    args._workers.discard()
                time.sleep(min(0.35, remaining))


def prepare_queue(store, args):
    queue.setup(store, args.cwd)
    if getattr(args, "jobs", 1) > 1 or getattr(args, "allow_edits", False) or getattr(args, "adaptive", False):
        edit_jobs.enable(store)


def _dispatch(args, token, single):
    if single is not None:
        execute(args, single)
        with ledger.session(args.db, readonly=True) as store:
            if queue.service(store)["shutdown"]:
                return "shutdown"
            if not queue.outstanding(store):
                return "empty"
        if args.execution == "direct":
            return "pending"
        args._decision = dict(route="orchestrated", reason="new_arrivals")
    if getattr(args, "reuse_process", False):
        with worker_reuse.Workers(worker) as args._workers:
            return dispatch_loop(args, token)
    return dispatch_loop(args, token)


def serve(args):
    with queue.exclusive(args.db):
        return serve_locked(args)


def serve_locked(args):
    """Run under the service lock, including when a single coordinator owns the cycle."""
    args = copy(args)
    token = args.token or uuid.uuid4().hex
    with ledger.session(args.db) as store:
        prepare_queue(store, args)
        if not args.token:
            queue.reserve(store, token, adaptive=getattr(args, "adaptive", False))
        queue.begin(store, token)
        args._decision = routing.choose(store, args)
        single = None
        if args._decision["route"] == "direct":
            single = queue.take(store, token, args.cpu_percent, args.memory_mib,
                                allow_edits=getattr(args, "allow_edits", False), **quota_options(args))
            if not isinstance(single, dict):
                raise ledger.Conflict("task no longer ready for direct execution")
            if getattr(args, "cycle", False) and (single["attempt"] != args.attempt or not single["edit"]):
                raise ledger.Conflict("cycle assignment changed before launch")
    reason = "error"
    try:
        with shift_budget.monitor(args) if getattr(args, "profile", None) else nullcontext():
            reason = _dispatch(args, token, single)
    except ledger.Conflict as exc:
        with ledger.session(args.db) as store:
            store.db.execute("UPDATE dispatcher SET error=?", (str(exc),))
        raise
    finally:
        with ledger.session(args.db) as store:
            store.db.execute("UPDATE dispatcher SET pid=NULL WHERE token=?", (token,))
            store.log("dispatcher_exit", reason=reason)
    response = {"state": "stopped"}
    if getattr(args, "drain", False):
        response["exit_reason"] = reason
    if getattr(args, "execution", "orchestrated") != "orchestrated":
        response["execution"] = args._decision
    return response


def launch(args):
    import background
    token = uuid.uuid4().hex
    with queue.exclusive(args.db), ledger.session(args.db) as store:
        prepare_queue(store, args)
        queue.reserve(store, token, adaptive=getattr(args, "adaptive", False))
        if getattr(args, "execution", None) == "direct":
            routing.choose(store, args)
        after = store.db.execute("SELECT coalesce(max(seq),0) FROM events").fetchone()[0]
    host = background.launch(str(args.db), str(args.codex), str(args.cwd),
                             args.cpu_percent, args.memory_mib, args.timeout, args.idle, token,
                             args.jobs, args.allow_edits, portable=getattr(args, "portable", False),
                             **quota_options(args),
                             **({"execution": args.execution} if getattr(args, "execution", "orchestrated")
                                != "orchestrated" else {}),
                             **{k: getattr(args, k) for k in ("adaptive", "check_jobs", "usage", "reserve_mib",
                                                             "drain", "reuse_process", "profile",
                                                             "codex_reserve_percent", "activity", "pool_dir",
                                                             "pool_slots", "model_limit", "wait_reset", "io_mib_s")
                                if getattr(args, k, None)})
    deadline = time.monotonic() + 12
    while time.monotonic() < deadline:
        with ledger.session(args.db, readonly=True) as store:
            info = queue.service(store)
        if info["token"] == token and info["pid"] is not None:
            return {"state": "started", "pid": info["pid"]}
        if host.poll() is not None:
            # A finite empty batch may exit before the first readiness poll.
            # Reopen the ledger after exit so an earlier read cannot miss its receipt.
            if getattr(args, "drain", False) and host.returncode == 0:
                with ledger.session(args.db, readonly=True) as store:
                    info = queue.service(store)
                    row = store.db.execute("""SELECT details FROM events WHERE seq>?
                        AND action='dispatcher_exit' ORDER BY seq DESC LIMIT 1""", (after,)).fetchone()
                    if row and info["token"] == token and info["pid"] is None:
                        return {"state": "stopped", "exit_reason": json.loads(row[0])["reason"]}
            raise RuntimeError(f"dispatcher exited ({host.returncode}); inspect status")
        time.sleep(0.1)
    raise RuntimeError("startup unconfirmed; inspect status before retrying")


def run(args):
    action = args.action
    if action == "capacity":
        args.cwd = args.cwd.resolve(strict=True)
        if not args.cwd.is_dir():
            raise ValueError("provide a trusted working directory")
        check_worker(args)
        return execution_result(args, shift_budget.preview(args))
    if action == "check":
        check_limits(args)
        if not args.cwd.is_dir():
            raise ValueError("provide a trusted working directory")
        args.cwd = args.cwd.resolve(strict=True)
        return execution_result(args, test_runner.run(args.cwd, args.test, args.cpu_percent,
                                                args.memory_mib, args.timeout, **quota_options(args),
                                                **test_runner.job_options(getattr(args, "test_jobs", 1))))
    args.db = args.db.resolve(strict=True)
    if hasattr(args, "cwd"):
        args.cwd = args.cwd.resolve(strict=True)
        if not args.cwd.is_dir() or args.db.is_relative_to(args.cwd):
            raise ValueError("provide a trusted working directory with the ledger outside it")
    if action in ("start", "serve"):
        check_worker(args)
        return execution_result(args, serve(args) if action == "serve" else launch(args))
    if action in ("integrate", "integration", "recover-integration"):
        import integration
        if action == "integrate":
            check_limits(args)
            return execution_result(args, integration.run(args))
        return integration.run(args)
    if action == "recover":
        with queue.exclusive(args.db), ledger.session(args.db) as store:
            return queue.recover(store, args.attempt)
    if action == "retry-checks":
        check_platform(args)
        if not 1 <= args.timeout <= 86400:
            raise ValueError("use a timeout of 1..86400 seconds")
        with queue.exclusive(args.db):
            return execution_result(args, edit_jobs.retry(args))
    if action == "forecast":
        import forecast
        with ledger.session(args.db, readonly=True) as store:
            return forecast.report(store)
    if action == "activity":
        with ledger.session(args.db) as store:
            return shift_control.switch(store, args.mode)
    if action in ("status", "dashboard"):
        with ledger.session(args.db, readonly=True) as store:
            status = queue.show(store)
            if report := shift_budget.status(store):
                status["capacity"] = report
            if peaks := workload.report(store):
                status["resources"] = peaks
            if action == "dashboard":
                import forecast
                forecasts = forecast.report(store)
        try:
            with queue.exclusive(args.db):
                status["active"] = False
        except ledger.Conflict:
            status["active"] = True
        status["recovery_needed"] = bool(not status["active"] and status["pending_integrations"]) or any(
            row["state"] == "uncertain" or
            (not status["active"] and row["state"] in ("starting", "running")
             and row.get("edit_stage") != "waiting")
            for row in status["jobs"])
        if action == "dashboard":
            import dashboard
            return dashboard.render(status, forecasts)
        return status
    if hasattr(args, "prompt_file"):
        prompt = prompt_file(args.prompt_file)
    if action == "submit-edit":
        if getattr(args, "repair_file", None) is not None:
            if not args.max_repairs:
                raise ValueError("--repair-file requires --max-repairs 1..3")
            args.repair_brief = prompt_file(args.repair_file)
        revision = worktrees.base(args.cwd)
    if action in ("submit", "submit-edit"):
        original = prompt
        prompt, context = with_context(args, prompt)
        if context and action == "submit-edit" and not getattr(args, "repair_file", None):
            args.repair_brief = original  # Old excerpts may contradict a newer repair snapshot.
    with ledger.session(args.db, readonly=action == "result") as store:
        if action in ("submit", "submit-edit"):
            queue.setup(store, args.cwd)
            if action == "submit-edit":
                result = edit_jobs.submit(store, args, prompt, revision)
            else:
                result = queue.submit(store, args.task, args.plan, args.attempt, args.candidate,
                                      prompt, args.resume_from, args.model)
            routing.configure(store, args.attempt, getattr(args, "compact", False), context,
                              getattr(args, "effort", None), getattr(args, "test_jobs", 1))
            if context:
                result["context"] = context
            return result
        if action == "result":
            return queue.show(store, args.attempt)
        if action in ("pause", "resume", "priority"):
            return operations.control(store, queue.job(store, args.attempt), action, getattr(args, "level", None))
        if action in ("interrupt", "steer"):
            return queue.request(store, args.attempt, prompt if action == "steer" else None)
        if action == "shutdown":
            queue.service(store)
            store.db.execute("UPDATE dispatcher SET shutdown=1")
            store.log("dispatcher_shutdown_requested")
            return {"state": "draining"}
        raise ValueError("unknown dispatcher action")


def main():
    args = cli()
    try:
        result = run(args)
    except ledger.Conflict as exc:
        print(f"Conflict: {exc}", file=sys.stderr)
        return 3
    except ValueError as exc:
        print(f"Invalid input: {exc}", file=sys.stderr)
        return 2
    except RuntimeError as exc:
        print(f"Dispatch error: {exc}", file=sys.stderr)
        return 4
    except (OSError, sqlite3.Error, subprocess.SubprocessError):
        print("Check ledger, installation, lock and file permissions.", file=sys.stderr)
        return 4
    if args.action == "dashboard":
        sys.stdout.buffer.write(result.encode("utf-8"))
        return 0
    print(json.dumps(result, sort_keys=True))
    if args.action == "check":
        return 0 if result["passed"] else 1
    if args.action == "retry-checks":
        return 0 if result["stage"] == "passed" else 1
    return 1 if args.action == "integrate" and result["stage"] != "integrated" else 0


if __name__ == "__main__":
    sys.exit(main())
