# SPDX-License-Identifier: Apache-2.0
"""Run trusted workers in a Windows job, a Linux cgroup or a POSIX group.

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
import threading
import time

if os.name == "nt":
    import winjob

if __name__ != "__main__":
    import workload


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


def _gated_exec(gate, membership, notice, argv):
    # This interpreter starts with -I -S, before any project code or site hooks.
    # On a rejected attachment, host crash or timeout the pipe closes without a byte.
    # A reused PID can never migrate an unrelated process.
    pid = os.getpid()
    data = str(pid).encode("ascii")
    if os.write(membership, data) != len(data):
        return 125
    os.close(membership)
    os.write(notice, _NOTICE.pack(pid, -1))
    os.close(notice)
    if os.read(gate, 1) != b"G":
        return 125
    os.close(gate)
    os.execv(argv[0], argv)


def _supervise(lifetime, notice, cpu_percent, gate, cleanup, membership, argv):
    # Only the leader of the new private session may signal its own group.
    # Keep it alive after the worker exits, so its PGID cannot be recycled.
    if os.getpid() != os.getsid(0) or os.getpid() != os.getpgrp():
        return 2
    try:
        signal.signal(signal.SIGCHLD, signal.SIG_DFL)
        if _readable(lifetime, 0):
            return 1
        if gate >= 0:
            bootstrap = [sys.executable, "-I", "-B", "-S", str(Path(__file__).resolve()),
                         "--enter", str(gate), str(membership), str(notice)]
            worker = subprocess.Popen([*bootstrap, *argv], pass_fds=(gate, membership, notice), shell=False)
            os.close(gate)
            os.close(membership)
        else:
            count = _affinity(cpu_percent)
            worker = subprocess.Popen(argv, close_fds=True, shell=False)
            os.write(notice, _NOTICE.pack(worker.pid, count))
        for fd in (0, 1, 2):
            os.close(fd)
        while worker.poll() is None:
            if _readable(lifetime, 0.025):
                worker.kill()
                worker.wait(timeout=2)
                return 1
        os.write(notice, _NOTICE.pack(worker.returncode, 0))
        _readable(lifetime, None)
    finally:
        # This includes the helper itself. EOF also arrives on abrupt host exit.
        try:
            if cleanup >= 0:
                # Descendants may have entered a different session.
                os.write(cleanup, b"1")
        finally:
            os.killpg(0, signal.SIGKILL)


def _receive(fd, timeout, argv):
    if not _readable(fd, timeout):
        raise subprocess.TimeoutExpired(argv, timeout)
    data = os.read(fd, _NOTICE.size)
    if len(data) != _NOTICE.size:
        raise OSError("worker supervisor exited without a complete status")
    return _NOTICE.unpack(data)


class _PosixWorker:
    def __init__(self, supervisor, notice, argv, cpu_percent, memory_mib, quota, gate):
        self.args = argv
        self.stdin, self.stdout, self.stderr = supervisor.stdin, supervisor.stdout, None
        self._notice = notice
        self.returncode = None
        self.pid, count = _receive(notice, 15, argv)
        if (quota is not None and count != -1) or self.pid <= 1:
            raise OSError("worker bootstrap failed")
        self._quota = quota
        self._control_lock = threading.Lock()
        self._cpu_ceiling = cpu_percent
        self._cpu_initial_us = None
        self.limits = {
            "cpu_percent": cpu_percent, "memory_mib": memory_mib,
            "cpu_hard_cap": False, "job_memory": False, "kill_on_close": False,
            "cpu_affinity_count": count if count > 0 else None, "memory_enforced": False,
            "cleanup": "supervisor_on_pipe_eof", "scope": "original_process_group",
            "process_group": supervisor.pid,
        }
        if quota is not None:
            quota.verify(self.pid)
            self._cpu_initial_us = quota.limits["cpu_quota_us"]
            self.limits.update(quota.limits, limit_mode="linux_cgroup_v2",
                               scope="cgroup_v2", cleanup="cgroup.kill", swap_max_bytes=0)
            if gate.write(b"G") != 1:
                raise OSError("could not authorize verified worker")
            gate.close()

    def set_cpu_percent(self, percent):
        """Adjust a running cgroup only, preserving the original affinity basis."""
        if type(percent) is not int or not 1 <= percent <= self._cpu_ceiling:
            raise ValueError("CPU percentage must be within the initial allocation")
        with self._control_lock:
            if self._cpu_initial_us is None or self.returncode is not None:
                return False
            # The supervisor's status pipe belongs to wait(). Check liveness
            # through cgroup membership instead of racing it for the exit code.
            cpu = self._cpu_initial_us * percent // self._cpu_ceiling
            return self._quota.set_cpu_quota(self.pid, cpu)

    def _stop_control(self):
        with self._control_lock:
            self._cpu_initial_us = None

    def stats(self):
        return self._quota.stats() if self._quota is not None else {}

    def wait(self, timeout=None):
        if self.returncode is None:
            self.returncode, _ = _receive(self._notice, timeout, self.args)
            if self._quota is not None and not self.returncode and self.stats()["oom_kill"]:
                self.returncode = -signal.SIGKILL
        return self.returncode

    def poll(self):
        try:
            return self.wait(0)
        except subprocess.TimeoutExpired:
            return None


@contextmanager
def limited_process(argv, cwd, cpu_percent, memory_mib, *, merge_stderr=False, cgroup_root=None):
    """Yield a binary stdio worker. No shell, pre-exec callback or global limits."""
    with _supervised(argv, cwd, cpu_percent, memory_mib, merge_stderr=merge_stderr,
                     cgroup_root=cgroup_root) as proc, workload.attach(proc, cpu_percent):
        yield proc


@contextmanager
def _supervised(argv, cwd, cpu_percent, memory_mib, *, merge_stderr=False, cgroup_root=None):
    if cgroup_root is not None and sys.platform != "linux":
        raise OSError("Linux cgroups are unavailable on this system")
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
        quota = gate = None
        with ExitStack() as child:
            watch, write = os.pipe()
            child.callback(os.close, watch)
            lifetime = host.enter_context(os.fdopen(write, "wb", buffering=0))
            read, send = os.pipe()
            child.callback(os.close, send)
            host.callback(os.close, read)
            passed = [watch, send]
            gate_fd = cleanup = membership = -1
            if cgroup_root is not None:
                import linux_quota
                quota = host.enter_context(linux_quota.group(cgroup_root, cpu_percent, memory_mib))
                cleanup = child.enter_context(quota.open_kill()).fileno()
                membership = child.enter_context(quota.open_membership()).fileno()
                gate_fd, release = os.pipe()
                child.callback(os.close, gate_fd)
                gate = host.enter_context(os.fdopen(release, "wb", buffering=0))
                passed.extend((gate_fd, cleanup, membership))
            helper = [sys.executable, "-I", "-B", "-S", str(Path(__file__).resolve()),
                      "--supervise", str(watch), str(send), str(cpu_percent), str(gate_fd),
                      str(cleanup), str(membership)]
            supervisor = subprocess.Popen(
                [*helper, *argv], cwd=cwd, start_new_session=True, pass_fds=passed,
                stdin=subprocess.PIPE, stdout=subprocess.PIPE, bufsize=0, shell=False,
                stderr=subprocess.STDOUT if merge_stderr else subprocess.DEVNULL,
            )
        host.callback(supervisor.stdin.close)
        host.callback(supervisor.stdout.close)
        proc = None
        try:
            proc = _PosixWorker(supervisor, read, argv, cpu_percent, memory_mib, quota, gate)
            yield proc
        finally:
            if proc is not None:
                proc._stop_control()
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


def preflight(root, cpu_percent, memory_mib):
    """Test actual migration permissions before reserving work or retrying."""
    if root is None:
        return
    try:
        with limited_process([sys.executable, "-I", "-B", "-S", "-c", "pass"],
                             Path.cwd(), cpu_percent, memory_mib, cgroup_root=root) as probe:
            probe.stdin.close()
            if probe.wait(timeout=10) != 0:
                raise RuntimeError("Linux quota preflight failed")
    except (OSError, subprocess.SubprocessError):
        raise RuntimeError("cannot verify delegated cgroup v2 limits or process migration") from None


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
    if os.name == "posix" and len(sys.argv) >= 6 and sys.argv[1] == "--enter":
        sys.exit(_gated_exec(*map(int, sys.argv[2:5]), sys.argv[5:]))
    if os.name == "posix" and len(sys.argv) >= 9 and sys.argv[1] == "--supervise":
        sys.exit(_supervise(*map(int, sys.argv[2:8]), sys.argv[8:]))
    sys.exit(2)
