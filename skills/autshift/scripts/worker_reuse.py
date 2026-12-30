# SPDX-License-Identifier: Apache-2.0
"""One supervised App Server per slot. Never replay a model request."""

from contextlib import contextmanager, ExitStack
import os
from pathlib import Path
import stat
import subprocess
import threading


_MAX_REVIEWS = 8


def _key(args):
    """Pin directory and executable identities, including changes at the same path."""
    if getattr(args, "jobs", 1) != 1 or getattr(args, "cgroup_root", None) is not None:
        return None
    cwd = Path(args.cwd).resolve(strict=True)
    exe = Path(args.codex).resolve(strict=True)
    directory, binary = cwd.stat(), exe.stat()
    if not stat.S_ISDIR(directory.st_mode) or not stat.S_ISREG(binary.st_mode):
        raise ValueError("invalid worker directory or executable")
    if not directory.st_ino or not binary.st_ino:
        return None
    affinity = frozenset(os.sched_getaffinity(0)) if hasattr(os, "sched_getaffinity") else None
    return (cwd, directory.st_dev, directory.st_ino, exe, binary.st_dev, binary.st_ino,
            binary.st_size, binary.st_mtime_ns, args.cpu_percent, args.memory_mib,
            getattr(args, "portable", False), affinity)


class _Server:
    def __init__(self, factory, args, key, number):
        self.key = key
        self.number = number
        self.count = 0
        with ExitStack() as stack:
            self.proc, self.client = stack.enter_context(factory(args))
            self.limits = dict(self.proc.limits) if key is not None else None
            self.stack = stack.pop_all()

    def ready(self, args):
        return (self.proc.poll() is None and not self.proc.stdin.closed and not self.proc.stdout.closed
                and self.proc.limits == self.limits
                and self.limits.get("cpu_percent") == args.cpu_percent
                and self.limits.get("memory_mib") == args.memory_mib
                and self.limits.get("limit_mode") != "linux_cgroup_v2")

    def close(self, graceful):
        # A failed RPC may still have a writer blocked in the pipe. In that case
        # let the original process host stop its tree before closing the streams.
        with self.stack:
            if graceful:
                try:
                    self.proc.stdin.close()
                    self.proc.wait(timeout=5)
                except (OSError, ValueError, subprocess.TimeoutExpired):
                    pass


class _Lease:
    def __init__(self, server):
        self.proc, self.client = server.proc, server.client
        self.process_id = server.number
        self.reused = server.count > 0
        self._eligible = server.key is not None and server.count + 1 < _MAX_REVIEWS
        self._keep = False
        self._failed = False

    def abort(self):
        """A failed telemetry RPC can leave a writer holding the pipe lock."""
        self._eligible = self._keep = False
        self._failed = True

    def complete(self, thread, turn, result):
        """A missing or inconclusive release always retires the process."""
        if (not self._eligible or result.get("status") != "completed"
                or result.get("timed_out") or result.get("error")):
            return
        self._eligible = False
        try:
            self.client.release_review(thread, turn)
        except (RuntimeError, ValueError, OSError):
            # The turn already completed. Only the server's reusability is unknown.
            self._failed = True
            return
        self._keep = True


class Workers:
    """Scoped to one serve call. Only idle workers may cross thread boundaries."""

    def __init__(self, worker):
        self._factory = worker
        self._server = None
        self._lock = threading.Lock()
        self._owner = None
        self._number = 0
        self._started = False
        self._open = False

    def __enter__(self):
        if self._started:
            raise RuntimeError("worker pool cannot span dispatcher sessions")
        self._started = self._open = True
        return self

    def __exit__(self, *exc):
        self._open = False
        self.discard()

    def _drop(self, graceful=True):
        old, self._server = self._server, None
        if old is not None:
            old.close(graceful)

    def discard(self):
        """Release the idle process before waiting, checks or an unrelated operation."""
        if self._owner == threading.get_ident():
            raise RuntimeError("close the active lease before discarding its server")
        with self._lock:
            self._drop()

    @contextmanager
    def acquire(self, args, *, reusable):
        if not self._lock.acquire(blocking=False):
            raise RuntimeError("a worker is already leased")
        self._owner = threading.get_ident()
        keep = graceful = False
        try:
            if not self._open or type(reusable) is not bool:
                raise RuntimeError("invalid worker lease")
            key = _key(args) if reusable else None
            server = self._server
            if server and (key is None or key != server.key or not server.ready(args)):
                self._drop()
                server = None
            if server is None:
                self._number += 1
                self._server = server = _Server(self._factory, args, key, self._number)
            else:
                # The factory already performed these checks on first launch.
                server.client.require_chatgpt()
                if server.client.enabled_servers(args.cwd):
                    raise RuntimeError("unexpected worker MCP configuration")
            if key is not None and (not server.ready(args) or key != _key(args)):
                raise RuntimeError("worker changed before use")
            lease = _Lease(server)
            try:
                yield lease
            finally:
                lease._eligible = False
            graceful = not lease._failed
            try:
                keep = lease._keep and server.ready(args) and key == _key(args)
            except (OSError, RuntimeError, ValueError):
                keep = False
            if keep:
                server.count += 1
        finally:
            try:
                if not keep:
                    self._drop(graceful)
            finally:
                self._owner = None
                self._lock.release()
