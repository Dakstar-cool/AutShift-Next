# SPDX-License-Identifier: Apache-2.0
"""Read a saved Codex notification or observe HEAD in a trusted Git checkout."""

import os
from pathlib import Path
import re
import shutil
import subprocess

import verify


def read_turn(path: Path, *, thread: str, turn: str) -> str:
    """Return a terminal execution status. This never accepts the worker's work."""
    verify.identifier(thread, "thread")
    verify.identifier(turn, "turn")
    event = verify.read_json(path, "turn notification")

    if (not isinstance(event, dict) or event.get("method") != "turn/completed"
            or event.get("jsonrpc", "2.0") != "2.0" or {"id", "error", "result"} & event.keys()):
        raise ValueError("expected a turn/completed notification")
    params = event.get("params")
    if not isinstance(params, dict) or not isinstance(params.get("turn"), dict):
        raise ValueError("invalid turn notification payload")
    item = params["turn"]
    if params.get("threadId") != thread or item.get("id") != turn:
        raise ValueError("notification does not match the assigned thread and turn")
    status = item.get("status")
    if status not in ("completed", "failed", "interrupted"):
        raise ValueError("expected a terminal turn status")
    error = item.get("error")
    if params.get("error") is not None or (status == "completed" and error is not None):
        raise ValueError("inconsistent turn notification error")
    if error is not None and (not isinstance(error, dict) or not isinstance(error.get("message"), str)):
        raise ValueError("invalid turn error")
    return status


def git_candidate(path: Path) -> str:
    """Observe a clean checkout without locking out later edits."""
    git = shutil.which("git")
    if not git:
        raise ValueError("Git is unavailable")
    try:
        root = path.resolve(strict=True)
        if not (root / ".git").exists():
            raise ValueError("expected a Git checkout root")
    except (OSError, RuntimeError):
        raise ValueError("cannot locate Git checkout") from None

    # Do not let inherited repository selectors, trace files or config redirect these reads.
    env = {k: v for k, v in os.environ.items() if not k.upper().startswith("GIT_")}
    env.update(GIT_OPTIONAL_LOCKS="0", GIT_NO_LAZY_FETCH="1", GIT_NO_REPLACE_OBJECTS="1",
               GIT_ALLOW_PROTOCOL="", GIT_TERMINAL_PROMPT="0", GIT_CONFIG_NOSYSTEM="1",
               GIT_CONFIG_GLOBAL=os.devnull)
    base = [os.path.abspath(git), "-C", str(root), "-c", "core.fsmonitor=false",
            "-c", "core.untrackedCache=false", "-c", "core.hooksPath=" + os.devnull]

    def run(*args, missing_ok=False):
        try:
            proc = subprocess.run([*base, *args], env=env, stdin=subprocess.DEVNULL,
                                  capture_output=True, timeout=15, shell=False)
        except (OSError, subprocess.SubprocessError):
            raise ValueError("Git inspection unavailable or timed out") from None
        if proc.stderr or (proc.returncode and not (missing_ok and proc.returncode == 1)):
            raise ValueError("cannot verify Git checkout")
        return proc.stdout

    def head():
        oid = run("rev-parse", "--verify", "HEAD^{commit}").strip()
        if not re.fullmatch(rb"[0-9a-f]{40}(?:[0-9a-f]{24})?", oid):
            raise ValueError("invalid Git commit identifier")
        return oid.decode("ascii")

    if run("rev-parse", "--show-prefix").strip():
        raise ValueError("expected a Git checkout root")
    if run("config", "--name-only", "--get-regexp", r"^filter\..*\.(clean|process)$", missing_ok=True):
        raise ValueError("Git clean filters are unsupported")
    before = head()
    tracked = run("ls-files", "--cached", "-v", "-z")
    if any(entry[:1] == b"S" or entry[:1].islower() for entry in tracked.split(b"\0")):
        raise ValueError("Git index hides tracked paths")
    if run("status", "--porcelain=v1", "-z", "--untracked-files=all", "--ignore-submodules=none"):
        raise ValueError("Git checkout is not clean")
    if head() != before:
        raise ValueError("Git HEAD changed during inspection")
    return before
