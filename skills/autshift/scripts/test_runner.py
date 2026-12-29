# SPDX-License-Identifier: Apache-2.0
"""Run operator-selected unittest files in a trusted, quiescent worktree.

The Windows job bounds CPU, memory and process lifetime. It is not a sandbox.
Tests and their imports execute with the operator's permissions.
"""

import importlib.util
import os
from pathlib import Path
import re
import struct
import subprocess
import sys
import time
import unittest

if __name__ == "__main__":
    sys.path.insert(0, str(Path(__file__).resolve().parent))

import winjob


_PATH = re.compile(r"tests/(?:[A-Za-z0-9_-]+/)*test_[A-Za-z0-9_-]+\.py")
_DEVICE = re.compile(r"con|prn|aux|nul|(?:com|lpt)[0-9]", re.I)
_REASONS = ("passed", "no_tests", "all_skipped", "no_passes", "test_failed", "test_error")
_FRAME = struct.Struct("<BII")  # reason index, tests run and skips. Never transport test output.


def validate_tests(tests: list[str]) -> list[str]:
    """Only explicit paths. No discovery patterns, module names or command options."""
    if not isinstance(tests, list) or not 1 <= len(tests) <= 16:
        raise ValueError("specify 1 to 16 unittest files")
    seen = set()
    for name in tests:
        if (not isinstance(name, str) or not _PATH.fullmatch(name)
                or any(_DEVICE.fullmatch(part) for part in name.split("/"))):
            raise ValueError("expected a relative tests/.../test_name.py path")
        if name.lower() in seen:
            raise ValueError("duplicate unittest file")
        seen.add(name.lower())
    return list(tests)


def _check_path(root, name):
    path = root
    for part in name.split("/"):
        path /= part
        if path.is_symlink() or path.is_junction():
            return "unsafe_path"
    if not path.is_file():
        return "missing"
    if path.stat().st_nlink != 1 or not path.resolve(strict=True).is_relative_to(root):
        return "unsafe_path"
    return None


class _Result(unittest.TestResult):
    successes = 0

    def addSuccess(self, test):
        super().addSuccess(test)
        self.successes += 1


def _suite(name, result):
    # Import the exact file, even if an installed package is also named "tests".
    path = Path.cwd() / name
    sys.path[:0] = [str(Path.cwd()), str(path.parent)]
    module_name = name[:-3].replace("/", ".")
    spec = importlib.util.spec_from_file_location(module_name, path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[module_name] = module
    spec.loader.exec_module(module)
    suite = unittest.TestLoader().loadTestsFromModule(module)
    suite.run(result)
    if result.errors:
        return "test_error"
    if not result.wasSuccessful():
        return "test_failed"
    if result.successes:
        return "passed"
    if result.skipped and not result.expectedFailures:
        return "all_skipped"
    return "no_passes" if result.testsRun else "no_tests"


def _worker(name):
    # Preserve the result channel on a non-inheritable descriptor. Redirect the
    # OS handle before importing project code, including native stdout writes.
    output = os.dup(1)
    if os.name == "nt":
        import msvcrt
        msvcrt.setmode(output, os.O_BINARY)
    with open(os.devnull, "wb") as sink:
        os.dup2(sink.fileno(), 1)
    result = _Result()
    try:
        reason = _suite(name, result)
    except unittest.SkipTest:
        reason = "all_skipped"
    except (Exception, SystemExit):
        reason = "test_error"
    payload = _FRAME.pack(_REASONS.index(reason), result.testsRun, len(result.skipped))
    os.write(output, payload)
    os.close(output)
    return 0 if reason == "passed" else 1


def _one(root, name, cpu_percent, memory_mib, deadline):
    argv = [sys.executable, "-I", "-B", str(Path(__file__).resolve()), "--worker", name]
    with winjob.limited_process(argv, root, cpu_percent, memory_mib) as proc:
        proc.stdin.close()
        code = proc.wait(timeout=max(0, deadline - time.monotonic()))
        # A descendant may still hold a pipe open. Do not wait for EOF. Windows
        # pipe descriptors support nonblocking reads in Python 3.12 and later.
        fd = proc.stdout.fileno()
        os.set_blocking(fd, False)
        data = os.read(fd, _FRAME.size + 1)
    if data and len(data) == _FRAME.size:
        index, count, skipped = _FRAME.unpack(data)
        if index < len(_REASONS):
            reason = _REASONS[index]
            if code == 0 and reason == "passed" and count > 0:
                return reason, count, skipped
            if code == 1 and reason != "passed":
                return reason, count, skipped
    return "runner_error", 0, 0


def run(cwd: Path, tests: list[str], cpu_percent: int, memory_mib: int, timeout: int) -> dict:
    """Run one private job per file under a shared deadline. Stop at the first failure."""
    tests = validate_tests(tests)
    if (any(type(n) is not int or n <= 0 for n in (cpu_percent, memory_mib, timeout))
            or cpu_percent > 100 or timeout > 86400):
        raise ValueError("invalid test limits")
    deadline = time.monotonic() + timeout
    count = skipped = 0

    def summary(reason):
        return {"passed": reason == "passed", "count": count, "skipped": skipped, "reason": reason}

    try:
        root = cwd.resolve(strict=True)
        # Validate all paths before executing even the first test.
        for name in tests:
            if issue := _check_path(root, name):
                return summary(issue)
        for name in tests:
            if issue := _check_path(root, name):
                return summary(issue)
            if time.monotonic() >= deadline:
                return summary("timeout")
            reason, ran, ignored = _one(root, name, cpu_percent, memory_mib, deadline)
            count += ran
            skipped += ignored
            if time.monotonic() > deadline:
                return summary("timeout")
            if reason != "passed":
                return summary(reason)
    except subprocess.TimeoutExpired:
        return summary("timeout")
    except (OSError, RuntimeError, ValueError, OverflowError):
        return summary("runner_error")
    return summary("passed")


if __name__ == "__main__":
    if len(sys.argv) != 3 or sys.argv[1] != "--worker":
        sys.exit(2)
    selected = validate_tests([sys.argv[2]])[0]
    if _check_path(Path.cwd().resolve(strict=True), selected):
        sys.exit(2)
    sys.exit(_worker(selected))
