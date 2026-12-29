# SPDX-License-Identifier: Apache-2.0
"""Read a saved Codex notification or observe HEAD in a trusted Git checkout."""

from contextvars import ContextVar
import os
from pathlib import Path
import re
import shutil
import subprocess

import verify


WORKTREE_DRIVERS = r"^(filter\..*\.(smudge|clean|process)|merge\..*\.driver)$"
_EDIT_CONFIG = WORKTREE_DRIVERS + r"|^core\.(repositoryformatversion|worktree)$"
_ROOT_KEYS = {b"core.repositoryformatversion", b"core.worktree"}
_OID = rb"[0-9a-f]{40}(?:[0-9a-f]{24})?"
# Accept only an entire clean porcelain v2 response. In particular a path that
# looks like a header is still part of a separate, non-header status record.
_CLEAN_STATUS = re.compile(
    rb"# branch\.oid (" + _OID + rb")\0# branch\.head [^\x00-\x20\x7f]+\0"
    rb"(?:# branch\.upstream [^\x00-\x20\x7f]+\0"
    rb"(?:# branch\.ab (?:\+[0-9]+ -[0-9]+|\+\? -\?)\0)?)?")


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


# A single combined cycle can see the same local config from several checkouts.
# Never reuse the contents of any file based on timestamp, size or inode alone.
_EDIT_INPUTS = _EDIT_CONFIG + r"|^(include|includeif|extensions)\."
_CONFIG_CACHE = ContextVar("edit_config", default=None)


def _small_file(path, limit):
    if path.is_symlink() or not path.is_file() or path.stat().st_size > limit:
        return None
    with path.open("rb") as stream:
        data = stream.read(limit + 1)
    return data if len(data) <= limit else None


def _config_snapshot(root):
    """Recognize plain main checkouts and Git's standard detached layout only."""
    try:
        marker = root / ".git"
        if marker.is_dir():
            common = marker
        else:
            pointer = _small_file(marker, 32768)
            if not pointer or not pointer.startswith(b"gitdir: "):
                return None
            raw = pointer[8:].rstrip(b"\r\n")
            if b"\n" in raw or b"\r" in raw:
                return None
            admin = Path(raw.decode("utf-8"))
            if (not admin.is_absolute() or admin.parent.name != "worktrees"
                    or admin.resolve(strict=True) != admin
                    or _small_file(admin / "commondir", 64) not in (b"../..\n", b"../..\r\n")):
                return None
            common = admin.parent.parent
        if (common.name != ".git" or common.resolve(strict=True) != common
                or os.path.lexists(common / "commondir")):
            return None
        data = _small_file(common / "config", 65536)
        return (common, data) if data else None
    except (OSError, RuntimeError, ValueError):
        return None


def _edit_config(root, run):
    cache = _CONFIG_CACHE.get()
    snapshot = _config_snapshot(root) if cache is not None else None
    if snapshot and cache.get("verified") == snapshot:
        return b"core.repositoryformatversion\0"
    # Ask Git itself to identify included files (even inactive conditional
    # includes) and worktree-specific settings. Never cache those layouts.
    keys = run("config", "--null", "--name-only", "--get-regexp",
               _EDIT_INPUTS if snapshot else _EDIT_CONFIG, missing_ok=True)
    if snapshot and keys == b"core.repositoryformatversion\0" and snapshot == _config_snapshot(root):
        cache["verified"] = snapshot
    if keys:
        if not keys.endswith(b"\0"):
            raise ValueError("unconfirmed Git configuration")
        names = [name for name in keys[:-1].split(b"\0")
                 if not name.startswith((b"include.", b"includeif.", b"extensions."))]
        if not set(names) <= _ROOT_KEYS:
            raise ValueError("external Git filters or merge drivers are unsupported")
        return b"".join(name + b"\0" for name in names)
    return keys


def git_candidate(path: Path, *, for_edit=False) -> str:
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
                                  capture_output=True, timeout=15, shell=False,
                                  creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        except (OSError, subprocess.SubprocessError):
            raise ValueError("Git inspection unavailable or timed out") from None
        if proc.stderr or (proc.returncode and not (missing_ok and proc.returncode == 1)):
            raise ValueError("cannot verify Git checkout")
        return proc.stdout

    def head(*options):
        output = run("rev-parse", *options, "--verify", "HEAD^{commit}").splitlines()
        if options and (not output or output.pop(0)):
            raise ValueError("expected a Git checkout root")
        if "--show-toplevel" in options:
            if not output or Path(os.fsdecode(output.pop(0))) != root:
                raise ValueError("Git selected another working directory")
        if len(output) != 1 or not re.fullmatch(_OID, output[0]):
            raise ValueError("invalid Git commit identifier")
        return output[0].decode("ascii")

    status = ("-z", "--untracked-files=all", "--ignore-submodules=none")
    if for_edit:
        # Never let a broken .git fall through to a containing repository. A
        # path-list separator in the ceiling needs an explicit root check.
        ceiling = str(root.parent)
        if os.pathsep not in ceiling:
            env["GIT_CEILING_DIRECTORIES"] = ceiling
        keys = _edit_config(root, run)
        # A normal local config identifies both a main checkout and a linked
        # worktree. Check an unusual or redirected root before touching files.
        prior = None
        if keys != b"core.repositoryformatversion\0" or os.pathsep in ceiling:
            prior = head("--show-prefix", "--show-toplevel")
        clean = _CLEAN_STATUS.fullmatch(run("status", "--porcelain=v2", "--branch",
                                            "--no-ahead-behind", "--no-show-stash", *status))
        if not clean:
            raise ValueError("Git checkout is not clean or has no confirmed HEAD")
        before = clean[1].decode("ascii")
        if prior is not None and prior != before:
            raise ValueError("Git HEAD changed during inspection")
    else:
        before = head("--show-prefix")
        if run("config", "--name-only", "--get-regexp", r"^filter\..*\.(clean|process)$", missing_ok=True):
            raise ValueError("Git clean filters are unsupported")
    tracked = run("ls-files", "--cached", "-v", "-z")
    entries = tracked.split(b"\0")
    # With --cached -v an ordinary visible stage-zero entry starts with H.
    # Reject S, lowercase tags, unmerged paths and malformed output.
    if entries.pop() or any(not entry.startswith(b"H ") or len(entry) < 3 for entry in entries):
        raise ValueError("Git index hides tracked paths")
    if not for_edit and run("status", "--porcelain=v1", *status):
        raise ValueError("Git checkout is not clean")
    # Keep a separate commit-type and checkout-root check after the index read.
    after = head("--show-prefix") if for_edit else head()
    if after != before:
        raise ValueError("Git HEAD changed during inspection")
    return before
