# SPDX-License-Identifier: Apache-2.0
"""Use one disposable cgroup v2 leaf under an operator-delegated domain.

The caller places a waiting process in the leaf and verifies it before exec.
These are resource controls for trusted workers, not an isolation boundary.
"""

from contextlib import contextmanager
import errno
import os
from pathlib import Path
import sys
import time
import uuid


_PERIOD = 100_000
_CPU = {"usage_usec", "user_usec", "system_usec", "nr_periods", "nr_throttled",
        "throttled_usec", "nr_bursts", "burst_usec"}
_MEMORY = {"low", "high", "max", "oom", "oom_kill", "oom_group_kill", "sock_throttled"}


def _mount_id(fd):
    with Path(f"/proc/self/fdinfo/{fd}").open("rb") as info:
        for line in info:
            key, _, value = line.partition(b":")
            if key == b"mnt_id" and value.strip().isdigit():
                return value.strip()
    raise OSError("cannot identify quota mount")


def _check_mount(mount_id):
    # Match the actual open directory, including bind mounts and namespaces.
    with Path("/proc/self/mountinfo").open("rb") as mounts:
        for line in mounts:
            fields, _, kind = line.partition(b" - ")
            if fields.partition(b" ")[0] == mount_id and kind.startswith(b"cgroup2 "):
                return
    raise OSError("expected a cgroup v2 mount")


@contextmanager
def _directory(path):
    flags = os.O_PATH | os.O_DIRECTORY | os.O_NOFOLLOW
    fd = os.open("/", flags)
    try:
        for component in path.parts[1:]:
            child = os.open(component, flags, dir_fd=fd)
            os.close(fd)
            fd = child
        yield fd
    finally:
        os.close(fd)


def _read(fd, name):
    raw = os.open(name, os.O_RDONLY | os.O_NOFOLLOW, dir_fd=fd)
    with os.fdopen(raw, "rb") as stream:
        value = stream.read(65537)
    if len(value) > 65536 or not value.isascii():
        raise OSError("invalid cgroup control contents")
    return value.decode("ascii").strip()


def _writer(fd, name):
    raw = os.open(name, os.O_WRONLY | os.O_NOFOLLOW, dir_fd=fd)
    return os.fdopen(raw, "wb", buffering=0)


def _send(stream, value):
    payload = value.encode("ascii")
    if stream.write(payload) != len(payload):
        raise OSError("incomplete cgroup control write")


def _check_parent(fd):
    if (_read(fd, "cgroup.type") != "domain" or _read(fd, "cgroup.procs")
            or not {"cpu", "memory"} <= set(_read(fd, "cgroup.subtree_control").split())):
        raise OSError("need an empty delegated domain with CPU and memory already enabled")


def _remove(parent, name, identity):
    # Kernel teardown after cgroup.kill can outlive the write. Never descend
    # into another group or unlink a replacement at the original name.
    deadline = time.monotonic() + 5
    while True:
        if not os.path.samestat(identity, os.stat(name, dir_fd=parent, follow_symlinks=False)):
            raise OSError("quota leaf replaced")
        try:
            os.rmdir(name, dir_fd=parent)
            return
        except OSError as exc:
            if exc.errno != errno.EBUSY or time.monotonic() >= deadline:
                raise
            time.sleep(0.02)


@contextmanager
def _leaf(parent):
    with _directory(parent) as root:
        mount = _mount_id(root)
        _check_mount(mount)
        _check_parent(root)
        name = "autshift-" + uuid.uuid4().hex
        os.mkdir(name, 0o700, dir_fd=root)
        identity = os.stat(name, dir_fd=root, follow_symlinks=False)
        try:
            fd = os.open(name, os.O_PATH | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=root)
            try:
                if _mount_id(fd) != mount or not os.path.samestat(identity, os.fstat(fd)):
                    raise OSError("unexpected quota leaf")
                yield parent / name, fd
            finally:
                os.close(fd)
        finally:
            _remove(root, name, identity)


def _counters(text, allowed):
    values = {}
    for line in text.splitlines():
        key, _, value = line.partition(" ")
        if key in allowed:
            if key in values or not value.isdecimal():
                raise OSError("invalid quota counter")
            values[key] = int(value)
    return values


class _Quota:
    def __init__(self, path, fd, cpu, memory):
        self.path = path
        self._fd = fd
        self._cpu_ceiling = cpu
        self._controls = {
            "cpu.max": f"{cpu} {_PERIOD}", "memory.max": str(memory),
            "memory.swap.max": "0", "memory.oom.group": "1",
        }
        self.limits = {
            "cpu_hard_cap": True, "memory_enforced": True, "cpu_quota_us": cpu,
            "cpu_period_us": _PERIOD, "memory_max_bytes": memory,
        }

    def _check(self):
        if _read(self._fd, "cgroup.type") != "domain" or any(
                _read(self._fd, key) != value for key, value in self._controls.items()):
            raise OSError("quota control verification failed")

    def open_membership(self):
        """Pass only to the bootstrap, which writes its own PID before exec."""
        if _read(self._fd, "cgroup.procs"):
            raise OSError("expected an empty quota leaf")
        return _writer(self._fd, "cgroup.procs")

    def verify(self, pid: int) -> None:
        """Only the gated process may be present before the caller authorizes exec."""
        if type(pid) is not int or pid <= 0:
            raise ValueError("invalid gated process ID")
        self._check()
        if set(_read(self._fd, "cgroup.procs").split()) != {str(pid)}:
            raise OSError("unexpected quota membership")

    def set_cpu_quota(self, pid, cpu):
        """Adjust the private leaf for a live worker under its control lock."""
        if type(cpu) is not int or not 1000 <= cpu <= self._cpu_ceiling:
            raise ValueError("CPU quota must be within the initial allocation")
        # A running worker may now share its leaf with children.
        if self._fd < 0 or str(pid) not in _read(self._fd, "cgroup.procs").split():
            return False
        value = f"{cpu} {_PERIOD}"
        with _writer(self._fd, "cpu.max") as stream:
            _send(stream, value)
        self._controls["cpu.max"] = value
        self._check()
        return True

    def open_kill(self):
        """Open an independent, unbuffered handle for the EOF supervisor."""
        return _writer(self._fd, "cgroup.kill")

    def kill(self) -> None:
        with self.open_kill() as stream:
            _send(stream, "1")

    def stats(self) -> dict:
        values = _counters(_read(self._fd, "cpu.stat"), _CPU)
        values.update(_counters(_read(self._fd, "memory.events"), _MEMORY))
        if not {"usage_usec", "nr_throttled", "oom_kill"} <= values.keys():
            raise OSError("missing quota counters")
        try:
            peak = _read(self._fd, "memory.peak")
        except FileNotFoundError:
            # Older kernels enforce memory.max without reporting a high-water mark.
            values["memory_peak_bytes"] = None
        else:
            if not peak.isdecimal():
                raise OSError("invalid memory peak")
            values["memory_peak_bytes"] = int(peak)
        return values


@contextmanager
def group(parent: Path, cpu_percent: int, memory_mib: int):
    """Create, set and read back hard limits before exposing the new leaf."""
    if (not isinstance(parent, Path) or not parent.is_absolute() or ".." in parent.parts
            or type(cpu_percent) is not int or not 1 <= cpu_percent <= 100
            or type(memory_mib) is not int or not 0 < memory_mib < 2**43):
        raise ValueError("expected an absolute delegated path and valid quota limits")
    if sys.platform != "linux" or not hasattr(os, "sched_getaffinity"):
        raise OSError("cgroup v2 requires Linux")
    cpus = len(os.sched_getaffinity(0))
    if not cpus:
        raise OSError("no CPUs available")
    cpu = max(1000, cpus * _PERIOD * cpu_percent // 100)
    with _leaf(parent) as (path, fd):
        quota = _Quota(path, fd, cpu, memory_mib * 1024**2)
        with quota.open_membership():
            pass
        with quota.open_kill() as cleanup:
            try:
                for key, value in quota._controls.items():
                    with _writer(fd, key) as stream:
                        _send(stream, value)
                quota._check()
                quota.stats()
                yield quota
            finally:
                quota._fd = -1
                _send(cleanup, "1")
