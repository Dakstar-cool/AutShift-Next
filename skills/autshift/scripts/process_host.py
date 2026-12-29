# SPDX-License-Identifier: Apache-2.0
"""Run trusted workers in a Windows job or a supervised POSIX process group.

The caller must obtain consent for POSIX execution without aggregate quotas.
Processes that deliberately leave the POSIX group are outside its scope.
"""

from contextlib import contextmanager, ExitStack
import os
from pathlib import Path
import selectors
import signal
import struct
import subprocess
import sys
import time

if os.name == "nt":
    import winjob


TAIL_BYTES = 256 * 1024
_NOTICE = struct.Struct("!qq")  # One atomic pipe write, separate from worker stdio.


def _readable(fd, timeout):
    with selectors.DefaultSelector() as selector:
        selector.register(fd, selectors.EVENT_READ)
        return bool(selector.select(timeout))


def _affinity(percent):
    """Narrow this helper's inherited Linux CPU set. This is not a time quota."""
    if not sys.platform.startswith("linux") or not hasattr(os, "sched_setaffinity"):
        return 0
    try:
        available = sorted(os.sched_getaffinity(0))
        count = max(1, len(available) * percent // 100)
        start = os.getpid() % len(available)
        os.sched_setaffinity(0, (available + available)[start:start + count])
        return len(os.sched_getaffinity(0))
    except OSError:
        return 0


def _supervise(lifetime, notice, cpu_percent, argv):
    # Only the leader of the new private session may signal its own group.
    # Keep it alive after the worker exits, so its PGID cannot be recycled.
    if os.getpid() != os.getsid(0) or os.getpid() != os.getpgrp():
        return 2
    try:
        count = _affinity(cpu_percent)
        if _readable(lifetime, 0):
            return 1
        worker = subprocess.Popen(argv, close_fds=True, shell=False)
        for fd in (0, 1, 2):
            os.close(fd)
        os.write(notice, _NOTICE.pack(worker.pid, count))
        while worker.poll() is None:
            if _readable(lifetime, 0.025):
                worker.kill()
                worker.wait(timeout=2)
                return 1
        os.write(notice, _NOTICE.pack(worker.returncode, 0))
        _readable(lifetime, None)
    finally:
        # This includes the helper itself. EOF also arrives on abrupt host exit.
        os.killpg(0, signal.SIGKILL)


def _receive(fd, timeout, argv):
    if not _readable(fd, timeout):
        raise subprocess.TimeoutExpired(argv, timeout)
    data = os.read(fd, _NOTICE.size)
    if len(data) != _NOTICE.size:
        raise OSError("worker supervisor exited without a complete status")
    return _NOTICE.unpack(data)


class _PosixWorker:
    def __init__(self, supervisor, notice, argv, cpu_percent, memory_mib):
        self.args = argv
        self.stdin, self.stdout, self.stderr = supervisor.stdin, supervisor.stdout, None
        self._notice = notice
        self.returncode = None
        self.pid, count = _receive(notice, 15, argv)
        self.limits = {
            "cpu_percent": cpu_percent, "memory_mib": memory_mib,
            "cpu_hard_cap": False, "job_memory": False, "kill_on_close": False,
            "cpu_affinity_count": count or None, "memory_enforced": False,
            "cleanup": "supervisor_on_pipe_eof", "scope": "original_process_group",
            "process_group": supervisor.pid,
        }

    def wait(self, timeout=None):
        if self.returncode is None:
            self.returncode, _ = _receive(self._notice, timeout, self.args)
        return self.returncode

    def poll(self):
        try:
            return self.wait(0)
        except subprocess.TimeoutExpired:
            return None


@contextmanager
def limited_process(argv, cwd, cpu_percent, memory_mib, *, merge_stderr=False):
    """Yield a binary stdio worker. No shell, pre-exec callback or global limits."""
    if os.name == "nt":
        with winjob.limited_process(argv, cwd, cpu_percent, memory_mib,
                                    merge_stderr=merge_stderr) as proc:
            yield proc
        return
    if os.name != "posix":
        raise OSError("unsupported process host")
    if (not isinstance(argv, list) or not argv
            or any(not isinstance(arg, str) or "\0" in arg for arg in argv)
            or not os.path.isabs(argv[0])):
        raise ValueError("expected an absolute executable and string arguments")
    if (type(cpu_percent) is not int or not 1 <= cpu_percent <= 100
            or type(memory_mib) is not int or memory_mib <= 0 or type(merge_stderr) is not bool):
        raise ValueError("invalid worker limits or stream option")

    with ExitStack() as host:
        with ExitStack() as child:
            watch, write = os.pipe()
            child.callback(os.close, watch)
            lifetime = host.enter_context(os.fdopen(write, "wb", buffering=0))
            read, send = os.pipe()
            child.callback(os.close, send)
            host.callback(os.close, read)
            helper = [sys.executable, "-I", "-B", "-S", str(Path(__file__).resolve()),
                      "--supervise", str(watch), str(send), str(cpu_percent)]
            supervisor = subprocess.Popen(
                [*helper, *argv], cwd=cwd, start_new_session=True, pass_fds=(watch, send),
                stdin=subprocess.PIPE, stdout=subprocess.PIPE, bufsize=0, shell=False,
                stderr=subprocess.STDOUT if merge_stderr else subprocess.DEVNULL,
            )
        host.callback(supervisor.stdin.close)
        host.callback(supervisor.stdout.close)
        proc = None
        try:
            proc = _PosixWorker(supervisor, read, argv, cpu_percent, memory_mib)
            yield proc
        finally:
            lifetime.close()
            try:
                supervisor.wait(timeout=5)
            except subprocess.TimeoutExpired:
                # The unreaped session leader still owns this group identifier.
                os.killpg(supervisor.pid, signal.SIGKILL)
                supervisor.wait(timeout=5)
            if proc is not None and proc.returncode is None:
                try:
                    proc.poll()
                except OSError:
                    proc.returncode = -signal.SIGKILL


def capture_tail(proc, timeout: float) -> tuple[int, bytes]:
    """Drain a worker's binary output, retaining at most the last 256 KiB.

    Owns stdout exclusively. Call inside limited_process after closing stdin.
    A descendant may keep the pipe open after the root has reported its status.
    """
    deadline = time.monotonic() + timeout
    fd = proc.stdout.fileno()
    os.set_blocking(fd, False)
    tail = bytearray()
    while True:
        code = proc.poll()
        try:
            chunk = os.read(fd, 65536)
        except BlockingIOError:
            chunk = None
        if chunk:
            tail.extend(chunk)
            if len(tail) > TAIL_BYTES:
                del tail[:-TAIL_BYTES]
        elif code is not None:
            return code, bytes(tail)
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise subprocess.TimeoutExpired(proc.args, timeout)
        if not chunk:
            time.sleep(min(0.005, remaining))


if __name__ == "__main__":
    if os.name != "posix" or len(sys.argv) < 6 or sys.argv[1] != "--supervise":
        sys.exit(2)
    sys.exit(_supervise(*map(int, sys.argv[2:5]), sys.argv[5:]))
