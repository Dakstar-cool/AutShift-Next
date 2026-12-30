# SPDX-License-Identifier: Apache-2.0
"""Cooperate on a Codex budget in a trusted, dedicated local directory.

An OS lock protects the short admission decision. Each participant and each
running turn holds a separate lock until it leaves. Unlocked markers left by
an interrupted dispatcher have no authority. Their names contain only random
IDs, declared ceilings/reserves and the single-turn flag.
"""

from contextlib import contextmanager
import errno
import os
from pathlib import Path
import re
import stat
from threading import Lock
import time
import uuid


_LOCAL = Lock()
_HELD = set()
_MARKER = re.compile(r"\.as-budget-(?:pool-([1-8])-([0-9]{1,3})|turn-([01]))-[0-9a-f]{32}")


class _Busy(Exception):
    pass


def _lock(stream):
    info = os.fstat(stream.fileno())
    if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
        raise OSError("invalid budget lock")
    try:
        if os.name == "nt":
            import msvcrt
            stream.seek(0)
            msvcrt.locking(stream.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl
            fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError as exc:
        if exc.errno not in (errno.EACCES, errno.EAGAIN, errno.EDEADLK):
            raise
        return False
    return True


@contextmanager
def _guard(directory, timeout=0):
    # Serialize registration and directory scans, never a model turn. Queue
    # admission is nonblocking even if another local thread is in this section.
    deadline = time.monotonic() + timeout
    if not _LOCAL.acquire(timeout=timeout):
        raise _Busy
    try:
        path = directory / ".as-budget.lock"
        if path.is_symlink():
            raise OSError("invalid budget lock")
        with path.open("a+b") as guard:
            while not _lock(guard):
                if time.monotonic() >= deadline:
                    raise _Busy
                time.sleep(0.005)
            yield
    finally:
        _LOCAL.release()


def _hold(directory, kind):
    path = directory / f".as-budget-{kind}-{uuid.uuid4().hex}"
    stream = path.open("x+b")
    try:
        if not _lock(stream):
            raise _Busy
        _HELD.add(path)
        return stream
    except BaseException:
        stream.close()
        raise


def _drop(stream):
    _HELD.discard(Path(stream.name))
    stream.close()


def _live(path):
    if path in _HELD:
        return True
    if path.is_symlink():
        raise OSError("invalid budget marker")
    with path.open("r+b") as stream:
        if not _lock(stream):
            return True
    # Always under the directory guard. Marker names are never reused.
    path.unlink()
    return False


def _snapshot(directory):
    slots, reserve, active = 8, 0, 0
    # Finish enumeration before removing stale entries. Missing local markers
    # mean the directory was altered while the dispatcher still held a lock.
    markers = {path: match for path in directory.iterdir() if (match := _MARKER.fullmatch(path.name))}
    if any(path.parent == directory and path not in markers for path in _HELD):
        raise OSError("shared budget marker missing")
    for path, match in markers.items():
        if not _live(path):
            continue
        count, margin, serial = match.groups()
        if count:
            slots = min(slots, int(count))
            reserve = max(reserve, int(margin))
        else:
            active += 1
            if serial == "1":
                slots = 1
    return dict(slots=slots, active=active, reserve_percent=reserve)


class Pool:
    """Share one account on one host. The caller supplies fresh account readings."""

    def __init__(self, directory: Path, slots: int, reserve: int):
        if (type(slots) is not int or not 1 <= slots <= 8
                or type(reserve) is not int or not 0 <= reserve <= 100):
            raise ValueError("use 1..8 shared slots and 0..100 percent reserve")
        if (not isinstance(directory, Path) or not directory.is_absolute()
                or directory.is_symlink() or directory.is_junction() or not directory.is_dir()):
            raise ValueError("use an existing trusted local budget directory")
        self._directory = directory.resolve(strict=True)
        self._kind = f"pool-{slots}-{reserve}"
        self._member = None
        self._turns = {}

    def __enter__(self):
        try:
            with _guard(self._directory, timeout=1):
                if self._member is not None:
                    raise RuntimeError("shared pool already registered")
                self._member = _hold(self._directory, self._kind)
        except _Busy:
            raise OSError("shared budget registration busy") from None
        return self

    def __exit__(self, *_):
        with _LOCAL:
            for stream in self._turns.values():
                _drop(stream)
            self._turns.clear()
            _drop(self._member)
            self._member = None
        # If a peer is deciding now, its next scan can clean up instead.
        try:
            with _guard(self._directory):
                _snapshot(self._directory)
        except (_Busy, OSError):
            pass

    def acquire(self, attempt: str, remaining: int, serial: bool = False) -> str | None:
        if type(remaining) is not int or not 0 <= remaining <= 100 or type(serial) is not bool:
            return "shared_stale"
        try:
            with _guard(self._directory):
                if self._member is None:
                    return "shared_stale"
                if attempt in self._turns:
                    return "shared_busy"
                state = _snapshot(self._directory)
                if remaining <= state["reserve_percent"]:
                    return "shared_reserve"
                serial = serial or remaining <= state["reserve_percent"] + 10
                if state["active"] >= (1 if serial else state["slots"]):
                    return "shared_busy"
                self._turns[attempt] = _hold(self._directory, f"turn-{int(serial)}")
        except _Busy:
            return "shared_busy"
        except OSError:
            return "shared_stale"
        return None

    def release(self, attempt: str):
        # Closing is sufficient. Never wait for another process or remove a
        # directory entry under a concurrent scan.
        with _LOCAL:
            stream = self._turns.pop(attempt, None)
            if stream is not None:
                _drop(stream)

    def summary(self):
        try:
            with _guard(self._directory, timeout=0.05):
                if self._member is not None:
                    return _snapshot(self._directory)
        except (_Busy, OSError):
            pass
        return dict(slots=None, active=None, reserve_percent=None)
