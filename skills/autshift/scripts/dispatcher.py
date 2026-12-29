# SPDX-License-Identifier: Apache-2.0
"""Run explicitly queued, read-only Codex workers in bounded Windows jobs."""

import argparse
from contextlib import contextmanager
import json
import os
from pathlib import Path
import re
import sqlite3
import subprocess
import sys
import time
import uuid

sys.path.insert(0, str(Path(__file__).resolve().parent))

import dispatch_queue as queue
import ledger


def cli():
    p = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    p.add_argument("--db", type=Path, required=True, help="trusted, local shift.py ledger")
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

    submit = command("submit", "Claim and queue one approved task", attempt=True, prompt=True, cwd=True)
    submit.add_argument("--plan", type=int, required=True)
    submit.add_argument("--task", required=True)
    submit.add_argument("--candidate", help="confirmed build for prerequisites")
    submit.add_argument("--resume-from", help="last completed attempt in an owned chat")
    submit.add_argument("--model", help="visible Codex model, otherwise use the catalog default")
    for action, mode in (("serve", "in this console"), ("start", "in the background")):
        worker = command(action, f"Process the queue {mode} on Windows", cwd=True)
        worker.add_argument("--codex", type=Path, required=True, help="absolute path to codex.exe")
        worker.add_argument("--cpu-percent", type=int, default=25)
        worker.add_argument("--memory-mib", type=int, default=2048)
        worker.add_argument("--timeout", type=int, default=300, help="seconds per turn")
        worker.add_argument("--idle", type=int, default=60, help="exit after N idle seconds")
        if action == "serve":
            worker.add_argument("--token", help=argparse.SUPPRESS)
    command("status", "List jobs for the current plan")
    command("result", "Read one stored outcome and answer", attempt=True)
    command("interrupt", "Cancel a queued job or request turn/interrupt", attempt=True)
    command("steer", "Send additional instructions to a running turn", attempt=True, prompt=True)
    command("shutdown", "Drain the current turn and leave pending jobs queued")
    recover = command("recover", "Release an unresolved job after confirming it stopped", attempt=True)
    recover.add_argument("--stopped", action="store_true", required=True)
    return p.parse_args()


def prompt_file(path):
    if not path.is_file():
        raise ValueError("expected a regular prompt file")
    with path.open("rb") as stream:
        raw = stream.read(65537)
    if len(raw) > 65536:
        raise ValueError("prompt exceeds 64 KiB")
    prompt = raw.decode("utf-8-sig").strip()
    if not prompt or "\0" in prompt:
        raise ValueError("expected nonempty text without NUL")
    return prompt


def check_worker(args):
    if os.name != "nt":
        raise ValueError("worker execution requires Windows Job Objects")
    if not args.codex.is_absolute():
        raise ValueError("provide the absolute path to the native codex.exe")
    args.codex = args.codex.resolve(strict=True)
    if not args.codex.is_file() or args.codex.name.lower() != "codex.exe":
        raise ValueError("expected a trusted codex.exe")
    if args.codex.is_relative_to(args.cwd):
        raise ValueError("use an installed codex.exe outside the project")
    if not (1 <= args.cpu_percent <= 100 and 1 <= args.memory_mib <= 2**30
            and 1 <= args.timeout <= 86400 and 1 <= args.idle <= 86400):
        raise ValueError("invalid limits; CPU 1..100, positive MiB, seconds 1..86400")


def server_args(exe):
    argv = [str(exe), "app-server", "--listen", "stdio://"]
    for feature in ("apps", "plugins", "hooks", "multi_agent", "memories"):
        argv.extend(("--disable", feature))
    for override in ('web_search="disabled"', 'model_provider="openai"', 'mcp_servers={}',
                     'approval_policy="never"', 'sandbox_mode="read-only"'):
        argv.extend(("-c", override))
    return argv


@contextmanager
def worker(args):
    """Codex merges config layers. Disable each configured MCP server by name."""
    import codex_api
    import winjob

    argv = server_args(args.codex)
    for retry in (False, True):
        with winjob.limited_process(argv, str(args.cwd),
                                    args.cpu_percent, args.memory_mib) as proc:
            client = codex_api.Client(proc)
            client.require_chatgpt()
            enabled = client.enabled_servers(args.cwd)
            if not enabled:
                yield proc, client
                return
            if retry or any(not re.fullmatch(r"[a-zA-Z0-9_-]+", key) for key in enabled):
                raise RuntimeError("worker MCP configuration could not be isolated")
            for key in enabled:
                argv.extend(("-c", f"mcp_servers.{key}.enabled=false"))
            proc.stdin.close()
            proc.wait(timeout=5)


def execute(args, work):
    """Reserve before sending. Any ambiguous start or transport failure requires review."""
    attempt = work["attempt"]
    stage = "bootstrap"
    try:
        with worker(args) as (proc, client):
            stage = "model"
            model = client.catalog_model(work["model"])
            stage = "thread"
            thread = client.open(str(args.cwd), work["thread"], model=model)
            if work["thread"]:
                history = client.read(thread)
                turns = history["turns"]
                if (history["status"]["type"] != "idle" or not turns
                        or turns[-1]["id"] != work["turn"] or turns[-1]["status"] != "completed"):
                    raise ledger.Conflict("chat changed since the recorded completion")
            with ledger.session(args.db) as store:
                if not queue.opened(store, attempt, thread, proc.limits, model):
                    return
            stage = "start"
            turn = client.start(thread, work["prompt"])
            with ledger.session(args.db) as store:
                queue.bind(store, attempt, thread, turn)
            stage = "wait"
            result = client.wait(thread, turn, args.timeout,
                                 lambda: queue.consume(args.db, attempt),
                                 lambda action: queue.acknowledge(args.db, attempt, action))
            stage = "close"
            proc.stdin.close()
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                pass  # The private Job Object closes the remaining child tree on scope exit.
        with ledger.session(args.db) as store:
            queue.finish(store, attempt, thread, turn, result["status"], result["text"],
                         result.get("error"))
    except (Exception, KeyboardInterrupt) as exc:
        # Never put server errors, private paths or prompts in the shared history.
        error = f"{stage}/{type(exc).__name__}"
        if isinstance(exc, OSError) and getattr(exc, "winerror", None):
            error += f"/{exc.winerror}"
        with ledger.session(args.db) as store:
            queue.uncertain(store, attempt, error)
        raise RuntimeError(f"unresolved dispatch ({error}); inspect status before recovery") from None


def serve(args):
    token = args.token or uuid.uuid4().hex
    with queue.exclusive(args.db):
        with ledger.session(args.db) as store:
            queue.setup(store, args.cwd)
            if not args.token:
                queue.reserve(store, token)
            queue.begin(store, token)
        try:
            deadline = time.monotonic() + args.idle
            while True:
                with ledger.session(args.db) as store:
                    work = queue.take(store, token, args.cpu_percent, args.memory_mib)
                if work == "shutdown":
                    break
                if work:
                    execute(args, work)
                    deadline = time.monotonic() + args.idle
                elif time.monotonic() >= deadline:
                    break
                else:
                    time.sleep(0.35)
        except ledger.Conflict as exc:
            with ledger.session(args.db) as store:
                store.db.execute("UPDATE dispatcher SET error=?", (str(exc),))
            raise
        finally:
            with ledger.session(args.db) as store:
                store.db.execute("UPDATE dispatcher SET pid=NULL WHERE token=?", (token,))
                store.log("dispatcher_exit")
    return {"state": "stopped"}


def launch(args):
    import background
    token = uuid.uuid4().hex
    with queue.exclusive(args.db), ledger.session(args.db) as store:
        queue.setup(store, args.cwd)
        queue.reserve(store, token)
    host = background.launch(str(args.db), str(args.codex), str(args.cwd),
                             args.cpu_percent, args.memory_mib, args.timeout, args.idle, token)
    deadline = time.monotonic() + 12
    while time.monotonic() < deadline:
        with ledger.session(args.db, readonly=True) as store:
            info = queue.service(store)
        if info["token"] == token and info["pid"] is not None:
            return {"state": "started", "pid": info["pid"]}
        if host.poll() is not None:
            raise RuntimeError(f"dispatcher exited ({host.returncode}); inspect status")
        time.sleep(0.1)
    raise RuntimeError("startup unconfirmed; inspect status before retrying")


def run(args):
    action = args.action
    args.db = args.db.resolve(strict=True)
    if hasattr(args, "cwd"):
        args.cwd = args.cwd.resolve(strict=True)
        if not args.cwd.is_dir() or args.db.is_relative_to(args.cwd):
            raise ValueError("provide a trusted working directory with the ledger outside it")
    if action in ("start", "serve"):
        check_worker(args)
        return serve(args) if action == "serve" else launch(args)
    if action == "recover":
        with queue.exclusive(args.db), ledger.session(args.db) as store:
            return queue.recover(store, args.attempt)
    if action == "status":
        with ledger.session(args.db, readonly=True) as store:
            status = queue.show(store)
        try:
            with queue.exclusive(args.db):
                status["active"] = False
        except ledger.Conflict:
            status["active"] = True
        status["recovery_needed"] = any(
            row["state"] == "uncertain" or
            (not status["active"] and row["state"] in ("starting", "running"))
            for row in status["jobs"])
        return status
    if hasattr(args, "prompt_file"):
        prompt = prompt_file(args.prompt_file)
    with ledger.session(args.db, readonly=action == "result") as store:
        if action == "submit":
            queue.setup(store, args.cwd)
            return queue.submit(store, args.task, args.plan, args.attempt, args.candidate,
                                prompt, args.resume_from, args.model)
        if action == "result":
            return queue.show(store, args.attempt)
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
    except (OSError, sqlite3.Error):
        print("Check ledger, installation, lock and file permissions.", file=sys.stderr)
        return 4
    print(json.dumps(result, sort_keys=True))
    return 0


if __name__ == "__main__":
    sys.exit(main())
